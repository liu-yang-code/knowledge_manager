"""LangGraph StateGraph builder with explicit approval interrupt node (ADR 007)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy.orm import Session, sessionmaker

from knowledge_manager.agent import repository as repo
from knowledge_manager.agent.models import AgentAuditLog, Approval
from knowledge_manager.agent.state import AgentState, trim_agent_messages
from knowledge_manager.agent.tools import ToolRegistry, compute_tool_call_key
from knowledge_manager.iam import Principal
from knowledge_manager.infrastructure.llm import ChatModelFactory, ModelSpec
from knowledge_manager.infrastructure.text_norm import truncate_to_chars
from knowledge_manager.knowledge import DocumentScope

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "你是一个受权限控制的企业知识库助手。"
    "只允许基于工具返回的授权证据作答，禁止编造来源。"
    "对于写入类操作（如 test_write），系统会自动发起审批；若审批被拒绝，请礼貌说明未能执行。"
)


@dataclass(frozen=True, slots=True)
class AgentRuntimeContext:
    """Per-execution dependencies injected into graph nodes without serializing them into state."""

    session_factory: sessionmaker[Session]
    principal: Principal
    scope: DocumentScope
    model_spec: ModelSpec
    registry: ToolRegistry
    run_id: UUID
    initial_prompt: str
    max_iterations: int = 10
    run_token_budget: int = 200000
    max_context_tokens: int = 200000
    keep_recent_tokens: int = 20000
    max_output_tokens: int = 4096
    tool_output_max_chars: int = 24000
    repeat_hint_rounds: int = 3
    repeat_stop_rounds: int = 6
    approval_ttl_hours: int = 24


def _append_audit(
    session_factory: sessionmaker[Session],
    *,
    run_id: UUID,
    node_name: str,
    event_type: str,
    detail_json: dict[str, Any] | None = None,
) -> None:
    with session_factory() as session:
        session.add(
            AgentAuditLog(
                id=uuid4(),
                agent_run_id=run_id,
                node_name=node_name[:64],
                event_type=event_type[:64],
                detail_json=dict(detail_json or {}),
                created_at=datetime.now(UTC),
            )
        )
        session.commit()


def _extract_tool_call_dict(ai_msg: AIMessage) -> dict[str, Any] | None:
    calls = getattr(ai_msg, "tool_calls", None) or []
    if not calls:
        return None
    first = calls[0]
    if isinstance(first, dict):
        name = str(first.get("name") or "")
        args = first.get("args") if isinstance(first.get("args"), dict) else {}
        call_id = str(first.get("id") or uuid4())
    else:
        name = str(getattr(first, "name", "") or "")
        raw_args = getattr(first, "args", None)
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        call_id = str(getattr(first, "id", None) or uuid4())
    key = compute_tool_call_key(name, args, call_id=call_id)
    return {"id": call_id, "name": name, "args": args, "tool_call_key": key}


def build_agent_state_graph(
    *,
    container: Any,
    checkpointer: Any,
    runtime_deps: AgentRuntimeContext,
) -> Any:
    """Compile the explicit 7-node LangGraph workflow with durable checkpointer."""

    def prepare_node(state: AgentState) -> dict[str, Any]:
        _append_audit(
            runtime_deps.session_factory,
            run_id=runtime_deps.run_id,
            node_name="prepare",
            event_type="entered",
        )
        existing_msgs = list(state.get("messages") or [])
        updates: dict[str, Any] = {
            "iterations": int(state.get("iterations", 0)),
            "input_tokens": int(state.get("input_tokens", 0)),
            "output_tokens": int(state.get("output_tokens", 0)),
            "repeat_call_tracker": dict(state.get("repeat_call_tracker") or {}),
            "needs_reconciliation": bool(state.get("needs_reconciliation", False)),
        }
        if not existing_msgs:
            updates["messages"] = [
                SystemMessage(content=_SYSTEM_PROMPT),
                HumanMessage(content=runtime_deps.initial_prompt),
            ]
        return updates

    def model_node(state: AgentState) -> dict[str, Any]:
        iterations = int(state.get("iterations", 0))
        in_tok = int(state.get("input_tokens", 0))
        out_tok = int(state.get("output_tokens", 0))
        if iterations >= runtime_deps.max_iterations:
            return {
                "error_code": "UPSTREAM_MODEL_ERROR",
                "final_result": state.get("final_result") or "已达到最大推理步数限制，任务提前终止。",
                "pending_tool_call": None,
            }
        if (in_tok + out_tok) >= runtime_deps.run_token_budget:
            return {
                "error_code": "RATE_LIMITED",
                "final_result": state.get("final_result") or "已达到单次运行 Token 预算上限，任务提前终止。",
                "pending_tool_call": None,
            }

        trimmed = trim_agent_messages(
            list(state.get("messages") or []),
            max_context_tokens=runtime_deps.max_context_tokens,
            keep_recent_tokens=runtime_deps.keep_recent_tokens,
        )
        chat_model = container.llm_factory.load_chat_model(
            runtime_deps.model_spec,
            max_output_tokens=runtime_deps.max_output_tokens,
            streaming=False,
            purpose="agent",
        )
        lc_tools = runtime_deps.registry.build_langchain_tools()
        bound_model = chat_model.bind_tools(lc_tools) if hasattr(chat_model, "bind_tools") else chat_model
        ai_msg = bound_model.invoke(trimmed)
        if not isinstance(ai_msg, AIMessage):
            ai_msg = AIMessage(content=str(getattr(ai_msg, "content", ai_msg)))

        add_in, add_out = ChatModelFactory.extract_usage(ai_msg)
        new_in = in_tok + int(add_in or 0)
        new_out = out_tok + int(add_out or 0)
        next_iter = iterations + 1

        pending_call = _extract_tool_call_dict(ai_msg)
        tracker = dict(state.get("repeat_call_tracker") or {})
        extra_msgs: list[Any] = [ai_msg]

        if pending_call is not None:
            sig = compute_tool_call_key(pending_call["name"], pending_call["args"], call_id="sig")
            count = tracker.get(sig, 0) + 1
            tracker[sig] = count
            if count >= runtime_deps.repeat_stop_rounds:
                _append_audit(
                    runtime_deps.session_factory,
                    run_id=runtime_deps.run_id,
                    node_name="model",
                    event_type="loop_stopped",
                    detail_json={"tool": pending_call["name"], "repeat_count": count},
                )
                return {
                    "messages": extra_msgs,
                    "iterations": next_iter,
                    "input_tokens": new_in,
                    "output_tokens": new_out,
                    "repeat_call_tracker": tracker,
                    "pending_tool_call": None,
                    "error_code": "UPSTREAM_MODEL_ERROR",
                    "final_result": "检测到重复工具调用超过止损阈值，任务已终止。",
                }
            if count == runtime_deps.repeat_hint_rounds:
                extra_msgs.append(
                    HumanMessage(content="提示：检测到你已多次重复相同参数的工具调用，请尝试调整参数或直接基于已有信息总结。")
                )
            return {
                "messages": extra_msgs,
                "iterations": next_iter,
                "input_tokens": new_in,
                "output_tokens": new_out,
                "repeat_call_tracker": tracker,
                "pending_tool_call": pending_call,
                "last_approval_decision": None,
            }

        content_text = ai_msg.content if isinstance(ai_msg.content, str) else str(ai_msg.content)
        return {
            "messages": extra_msgs,
            "iterations": next_iter,
            "input_tokens": new_in,
            "output_tokens": new_out,
            "repeat_call_tracker": tracker,
            "pending_tool_call": None,
            "final_result": content_text,
        }

    def policy_guard_node(state: AgentState) -> dict[str, Any]:
        call = state.get("pending_tool_call")
        if not call:
            return {"pending_tool_call": None}
        tool_name = str(call.get("name") or "")
        meta = runtime_deps.registry.get_metadata(tool_name)
        if meta is None:
            return {
                "messages": [ToolMessage(content=f"Error: tool '{tool_name}' is not allowed.", tool_call_id=str(call.get("id")))],
                "pending_tool_call": None,
            }
        try:
            validated_args = runtime_deps.registry.validate_args(tool_name, call.get("args") or {})
        except Exception as exc:
            return {
                "messages": [ToolMessage(content=f"Error: invalid arguments for '{tool_name}': {type(exc).__name__}", tool_call_id=str(call.get("id")))],
                "pending_tool_call": None,
            }
        updated_call = dict(call)
        updated_call["args"] = validated_args
        updated_call["risk"] = meta.risk
        updated_call["requires_approval"] = meta.requires_approval
        _append_audit(
            runtime_deps.session_factory,
            run_id=runtime_deps.run_id,
            node_name="policy_guard",
            event_type="checked",
            detail_json={"tool": tool_name, "risk": meta.risk, "requires_approval": meta.requires_approval},
        )
        return {"pending_tool_call": updated_call}

    def request_approval_node(state: AgentState) -> dict[str, Any]:
        call = state.get("pending_tool_call") or {}
        tool_name = str(call.get("name") or "unknown")
        args = dict(call.get("args") or {})
        tool_call_key = str(call.get("tool_call_key") or compute_tool_call_key(tool_name, args, call_id=str(call.get("id") or "")))
        risk = str(call.get("risk") or "write")
        summary = truncate_to_chars(
            f"操作 {tool_name}，参数：{args}",
            500,
        )
        now = datetime.now(UTC)
        with runtime_deps.session_factory() as session:
            existing = repo.get_approval_by_key(
                session,
                agent_run_id=runtime_deps.run_id,
                tool_call_key=tool_call_key,
            )
            if existing is None:
                existing = Approval(
                    id=uuid4(),
                    agent_run_id=runtime_deps.run_id,
                    tool_call_key=tool_call_key,
                    operation=tool_name[:160],
                    risk=risk if risk in {"write", "destructive"} else "write",
                    target_summary=summary,
                    payload_json=args,
                    status="pending",
                    decided_by=None,
                    decision_reason=None,
                    expires_at=now + timedelta(hours=runtime_deps.approval_ttl_hours),
                    decided_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(existing)
                session.commit()
            approval_id = str(existing.id)
            existing_status = existing.status
            existing_reason = existing.decision_reason
        updated_call = dict(call)
        updated_call["tool_call_key"] = tool_call_key
        out: dict[str, Any] = {
            "pending_tool_call": updated_call,
            "pending_approval_id": approval_id,
        }
        if existing_status in {"approved", "rejected"}:
            out["last_approval_decision"] = {
                "decision": "approve" if existing_status == "approved" else "reject",
                "reason": existing_reason,
            }
        return out

    def await_approval_node(state: AgentState) -> dict[str, Any]:
        call = state.get("pending_tool_call") or {}
        approval_id_raw = state.get("pending_approval_id")
        prior = state.get("last_approval_decision")
        if isinstance(prior, dict) and prior.get("decision") in {"approve", "reject"}:
            decision = prior
        else:
            decision_from_db: dict[str, Any] | None = None
            if approval_id_raw:
                with runtime_deps.session_factory() as session:
                    row = repo.get_approval_by_id(session, UUID(str(approval_id_raw)))
                    if row is not None and row.status in {"approved", "rejected"}:
                        decision_from_db = {
                            "decision": "approve" if row.status == "approved" else "reject",
                            "reason": row.decision_reason,
                        }
                    elif row is not None and row.status == "expired":
                        decision_from_db = {"decision": "reject", "reason": "approval expired"}
            if decision_from_db is not None:
                decision = decision_from_db
            else:
                payload = {
                    "approval_id": approval_id_raw,
                    "run_id": str(runtime_deps.run_id),
                    "operation": str(call.get("name") or "unknown"),
                    "risk": str(call.get("risk") or "write"),
                    "target_summary": truncate_to_chars(str(call.get("args") or {}), 300),
                }
                resumed = interrupt(payload)
                if isinstance(resumed, dict):
                    decision = resumed
                else:
                    decision = {"decision": "approve" if str(resumed) == "approve" else "reject"}

        if str(decision.get("decision")) != "approve":
            reason = str(decision.get("reason") or "Rejected by approver")
            return {
                "last_approval_decision": decision,
                "messages": [
                    ToolMessage(
                        content=f"Tool execution rejected: {reason}",
                        tool_call_id=str(call.get("id")),
                    )
                ],
                "pending_tool_call": None,
                "pending_approval_id": None,
            }
        return {"last_approval_decision": decision}

    def tools_node(state: AgentState) -> dict[str, Any]:
        call = state.get("pending_tool_call") or {}
        tool_name = str(call.get("name") or "")
        args = dict(call.get("args") or {})
        tool_call_key = str(call.get("tool_call_key") or compute_tool_call_key(tool_name, args, call_id=str(call.get("id") or "")))
        output, needs_reconcile = runtime_deps.registry.execute(
            tool_name,
            args,
            session_factory=runtime_deps.session_factory,
            container=container,
            principal=runtime_deps.principal,
            scope=runtime_deps.scope,
            run_id=runtime_deps.run_id,
            tool_call_key=tool_call_key,
            max_chars=runtime_deps.tool_output_max_chars,
        )
        _append_audit(
            runtime_deps.session_factory,
            run_id=runtime_deps.run_id,
            node_name="tools",
            event_type="executed",
            detail_json={"tool": tool_name, "needs_reconciliation": needs_reconcile},
        )
        return {
            "messages": [ToolMessage(content=output, tool_call_id=str(call.get("id")))],
            "pending_tool_call": None,
            "pending_approval_id": None,
            "last_approval_decision": None,
            "needs_reconciliation": bool(state.get("needs_reconciliation", False)) or needs_reconcile,
        }

    def finalize_node(state: AgentState) -> dict[str, Any]:
        _append_audit(
            runtime_deps.session_factory,
            run_id=runtime_deps.run_id,
            node_name="finalize",
            event_type="completed" if not state.get("error_code") else "failed",
            detail_json={"error_code": state.get("error_code")},
        )
        return {}

    def route_after_model(state: AgentState) -> Literal["policy_guard", "finalize"]:
        if state.get("error_code") or not state.get("pending_tool_call"):
            return "finalize"
        return "policy_guard"

    def route_after_policy(state: AgentState) -> Literal["request_approval", "tools", "model"]:
        call = state.get("pending_tool_call")
        if not call:
            return "model"
        if call.get("requires_approval"):
            return "request_approval"
        return "tools"

    def route_after_approval(state: AgentState) -> Literal["tools", "model"]:
        decision = state.get("last_approval_decision") or {}
        if str(decision.get("decision")) == "approve" and state.get("pending_tool_call"):
            return "tools"
        return "model"

    builder = StateGraph(AgentState)
    builder.add_node("prepare", prepare_node)
    builder.add_node("model", model_node)
    builder.add_node("policy_guard", policy_guard_node)
    builder.add_node("request_approval", request_approval_node)
    builder.add_node("await_approval", await_approval_node)
    builder.add_node("tools", tools_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "model")
    builder.add_conditional_edges("model", route_after_model, {"policy_guard": "policy_guard", "finalize": "finalize"})
    builder.add_conditional_edges(
        "policy_guard",
        route_after_policy,
        {"request_approval": "request_approval", "tools": "tools", "model": "model"},
    )
    builder.add_edge("request_approval", "await_approval")
    builder.add_conditional_edges("await_approval", route_after_approval, {"tools": "tools", "model": "model"})
    builder.add_edge("tools", "model")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)
