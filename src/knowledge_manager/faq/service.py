"""FAQ resolution (live source verification), mining, candidate review, and entry CRUD."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from knowledge_manager.config import RuntimeConfig
from knowledge_manager.errors import (
    BusinessValidationError,
    ErrorCode,
    ResourceNotFoundError,
    RevisionMismatchError,
)
from knowledge_manager.faq import cache as faq_cache
from knowledge_manager.faq import repository as repo
from knowledge_manager.faq.models import FaqCandidate, FaqCluster, FaqEntry, FaqMiningJob
from knowledge_manager.iam import Principal, filter_readable_document_ids
from knowledge_manager.idempotency import (
    claim_idempotency_key,
    complete_idempotency_key,
    compute_request_fingerprint,
)
from knowledge_manager.infrastructure.embedding import EmbeddingClient
from knowledge_manager.infrastructure.redis import RedisClient
from knowledge_manager.infrastructure.text_norm import normalize_question_text
from knowledge_manager.knowledge import resolve_read_scope
from knowledge_manager.knowledge.models import Chunk, Document, KnowledgeBase
from knowledge_manager.knowledge.repository import ensure_utc
from knowledge_manager.outbox import enqueue_outbox
from knowledge_manager.pagination import PageResult, compute_filter_hash, decode_cursor, slice_page_rows


@dataclass(frozen=True, slots=True)
class FaqMatchResult:
    faq_id: UUID
    question: str
    answer: str
    sources: list[dict[str, Any]]
    has_restricted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "faq_id": self.faq_id,
            "question": self.question,
            "answer": self.answer,
            "sources": self.sources,
            "has_restricted": self.has_restricted,
        }


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _compact_locator(ch: Chunk) -> dict[str, Any]:
    loc: dict[str, Any] = {}
    if ch.page is not None and ch.page >= 1:
        loc["page"] = ch.page
    if ch.section is not None:
        loc["section"] = ch.section
    if ch.start_offset is not None and ch.start_offset >= 0:
        loc["start_offset"] = ch.start_offset
    if ch.end_offset is not None and ch.end_offset >= 0:
        loc["end_offset"] = ch.end_offset
    return loc


def _build_citation_for_doc(
    session: Session,
    *,
    doc: Document,
    preferred_chunk_id: UUID | None = None,
) -> dict[str, Any] | None:
    if doc.active_generation is None:
        return None
    chunk: Chunk | None = None
    if preferred_chunk_id is not None:
        cand = session.get(Chunk, preferred_chunk_id)
        if cand is not None and cand.document_id == doc.id and cand.generation == doc.active_generation:
            chunk = cand
    if chunk is None:
        chunk = session.execute(
            select(Chunk)
            .where(Chunk.document_id == doc.id, Chunk.generation == doc.active_generation)
            .order_by(Chunk.ordinal.asc(), Chunk.id.asc())
            .limit(1)
        ).scalar_one_or_none()
    if chunk is None:
        return None
    cit: dict[str, Any] = {
        "document_id": str(doc.id),
        "knowledge_base_id": str(doc.knowledge_base_id),
        "chunk_id": str(chunk.id),
        "generation": int(doc.active_generation),
        "title": doc.title[:160],
        "excerpt": chunk.content[:320],
        "locator": _compact_locator(chunk),
    }
    if chunk.asset_id is not None:
        cit["asset_id"] = str(chunk.asset_id)
    return cit


def _verify_all_faq_sources(
    session: Session,
    *,
    faq: FaqEntry,
    principal: Principal,
    scope_mode: Literal["all_readable", "selection"],
    selected_kb_ids: Sequence[UUID],
) -> tuple[bool, list[dict[str, Any]], bool]:
    """Verify ALL sources of an FAQ are enabled, active generation matches, in scope, and readable."""
    sources = repo.list_sources_for_faq(session, faq.id)
    if not sources:
        return True, [], False

    scope = resolve_read_scope(
        session,
        principal=principal,
        scope_mode=scope_mode,
        selected_kb_ids=selected_kb_ids,
    )
    if scope.empty:
        return False, [], True

    doc_ids = [s.document_id for s in sources]
    docs_by_id = {
        d.id: d
        for d in session.execute(
            select(Document)
            .join(KnowledgeBase, KnowledgeBase.id == Document.knowledge_base_id)
            .where(
                Document.id.in_(doc_ids),
                Document.deleted_at.is_(None),
                Document.enabled.is_(True),
                KnowledgeBase.deleted_at.is_(None),
                KnowledgeBase.enabled.is_(True),
            )
        ).scalars().all()
    }
    readable_ids = filter_readable_document_ids(session, doc_ids, principal)

    citations: list[dict[str, Any]] = []
    has_restricted = False
    for src in sources:
        doc = docs_by_id.get(src.document_id)
        if doc is None or doc.active_generation != src.generation:
            return False, [], False
        if doc.knowledge_base_id not in scope.knowledge_base_ids:
            return False, [], False
        if src.document_id not in readable_ids:
            has_restricted = True
            continue
        cit = _build_citation_for_doc(session, doc=doc, preferred_chunk_id=src.chunk_id)
        if cit is None:
            return False, [], False
        citations.append(cit)

    if has_restricted:
        return False, [], True
    return True, citations, False


def _get_effective_faq_settings(session: Session, settings: RuntimeConfig) -> tuple[bool, int, float, int, float]:
    try:
        from knowledge_manager.analytics.service import get_runtime_settings

        rt = get_runtime_settings(session, settings=settings)
        return (
            bool(rt["faq_cache_enabled"]),
            int(settings.faq.cache_ttl_seconds),
            float(rt["faq_match_similarity"]),
            int(rt["faq_min_frequency"]),
            float(rt["faq_cluster_similarity"]),
        )
    except Exception:
        return (
            bool(settings.faq.cache_enabled),
            int(settings.faq.cache_ttl_seconds),
            float(settings.faq.match_similarity),
            int(settings.faq.min_cluster_frequency),
            float(settings.faq.cluster_similarity),
        )


def resolve_faq(
    session: Session,
    *,
    embedding_client: EmbeddingClient,
    redis_client: RedisClient | None,
    settings: RuntimeConfig,
    principal: Principal,
    question: str,
    scope_mode: Literal["all_readable", "selection"] = "all_readable",
    selected_kb_ids: Sequence[UUID] = (),
) -> dict[str, Any] | None:
    """Resolve an exact or semantically matched published FAQ after verifying ALL sources live."""
    cache_enabled, ttl_seconds, match_similarity, _, _ = _get_effective_faq_settings(session, settings)
    if not cache_enabled:
        return None

    norm = normalize_question_text(question)
    if not norm:
        return None

    matched_faq: FaqEntry | None = None
    if redis_client is not None:
        cached = faq_cache.get_cached_faq_entry(redis_client, normalized_question=norm)
        if cached is not None:
            cand = repo.get_faq_by_id(session, cached.faq_id)
            if cand is not None and cand.status == "published" and cand.publish_version == cached.publish_version:
                matched_faq = cand

    if matched_faq is None:
        matched_faq = repo.get_published_faq_by_norm(session, norm)

    if matched_faq is None:
        published = repo.list_published_faqs(session)
        candidates_with_vec = [f for f in published if (f.question_vector or {}).get("vec")]
        if candidates_with_vec:
            q_vec, _ = embedding_client.embed_query(norm)
            best_score = -1.0
            best_faq: FaqEntry | None = None
            for f in candidates_with_vec:
                vec = f.question_vector.get("vec") or []
                sim = _cosine_similarity(q_vec, vec)
                if sim >= match_similarity and sim > best_score:
                    best_score = sim
                    best_faq = f
            matched_faq = best_faq

    if matched_faq is None:
        return None

    ok, citations, _ = _verify_all_faq_sources(
        session,
        faq=matched_faq,
        principal=principal,
        scope_mode=scope_mode,
        selected_kb_ids=selected_kb_ids,
    )
    if not ok:
        return None

    if redis_client is not None:
        sources = repo.list_sources_for_faq(session, matched_faq.id)
        faq_cache.set_cached_faq_entry(
            redis_client,
            normalized_question=matched_faq.normalized_question,
            payload=faq_cache.CachedFaqPayload(
                faq_id=matched_faq.id,
                answer=matched_faq.answer,
                publish_version=matched_faq.publish_version,
                source_document_ids=tuple(s.document_id for s in sources),
            ),
            ttl_seconds=ttl_seconds,
        )

    return FaqMatchResult(
        faq_id=matched_faq.id,
        question=matched_faq.question,
        answer=matched_faq.answer,
        sources=citations,
        has_restricted=False,
    ).to_dict()


def trigger_faq_mining(
    session: Session,
    *,
    actor_id: UUID,
    idempotency_key: str,
    request_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    fingerprint = compute_request_fingerprint({"action": "mineFaq"})
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="mineFaq",
        target_key="global",
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed and claim.result is not None:
        return dict(claim.result)

    current = now or datetime.now(UTC)
    job = FaqMiningJob(
        id=uuid4(),
        status="queued",
        error_code=None,
        created_by=actor_id,
        created_at=current,
        updated_at=current,
        finished_at=None,
    )
    session.add(job)
    session.flush()
    enqueue_outbox(
        session,
        topic="faq.mine",
        subject_id=job.id,
        operation_key=f"faq_mine:{job.id}",
        request_id=request_id,
        payload_ids={"job_id": str(job.id)},
        now=current,
    )
    result = {"job_id": str(job.id), "status": "queued"}
    complete_idempotency_key(
        session,
        actor_id=actor_id,
        operation="mineFaq",
        target_key="global",
        request_key=idempotency_key,
        http_status=202,
        result_reference=result,
        now=current,
    )
    return result


def get_faq_mining_job(session: Session, *, job_id: UUID) -> dict[str, Any]:
    job = repo.get_mining_job(session, job_id)
    if job is None:
        raise ResourceNotFoundError("FAQ mining job not found")
    return {
        "id": str(job.id),
        "status": job.status,
        "error_code": job.error_code,
    }


def mine_faq_candidates(
    session: Session,
    *,
    embedding_client: EmbeddingClient,
    settings: RuntimeConfig,
    job_id: UUID | None = None,
    window_days: int | None = None,
    min_frequency: int | None = None,
    cluster_similarity: float | None = None,
    now: datetime | None = None,
) -> UUID:
    """Cluster de-identified frequent questions and generate/refresh FAQ candidates."""
    current = now or datetime.now(UTC)
    job = repo.get_mining_job(session, job_id) if job_id is not None else None
    if job is None:
        job = FaqMiningJob(
            id=job_id or uuid4(),
            status="running",
            error_code=None,
            created_by=None,
            created_at=current,
            updated_at=current,
            finished_at=None,
        )
        session.add(job)
    else:
        job.status = "running"
        job.updated_at = current
    session.flush()

    _, _, _, rt_min_freq, rt_cluster_sim = _get_effective_faq_settings(session, settings)
    eff_window = window_days if window_days is not None else settings.faq.window_days
    eff_min_freq = min_frequency if min_frequency is not None else rt_min_freq
    eff_sim = cluster_similarity if cluster_similarity is not None else rt_cluster_sim

    try:
        from knowledge_manager.analytics.service import get_deidentified_high_freq_questions

        samples = get_deidentified_high_freq_questions(
            session, window_days=eff_window, limit=200, now=current
        )
    except Exception:
        samples = []

    if samples:
        texts = [str(s["representative_question"]) for s in samples]
        batch = embedding_client.embed_texts(texts, priority="batch")
        vecs = batch.vectors
    else:
        vecs = []

    clusters: list[dict[str, Any]] = []
    for sample, vec in zip(samples, vecs):
        norm = str(sample["normalized_question"])
        freq = int(sample.get("frequency", 1))
        best_idx: int | None = None
        best_sim = -1.0
        for idx, cl in enumerate(clusters):
            sim = _cosine_similarity(vec, cl["vec"])
            if sim >= eff_sim and sim > best_sim:
                best_sim = sim
                best_idx = idx
        if best_idx is not None:
            clusters[best_idx]["frequency"] += freq
        else:
            clusters.append(
                {
                    "normalized_question": norm,
                    "representative_question": str(sample["representative_question"]),
                    "frequency": freq,
                    "vec": vec,
                    "confidence": min(0.95, 0.5 + 0.05 * freq),
                }
            )

    for cl_data in clusters:
        if cl_data["frequency"] < eff_min_freq:
            continue
        existing_cl = repo.find_existing_cluster_by_norm(session, cl_data["normalized_question"])
        if existing_cl is None:
            existing_cl = FaqCluster(
                id=uuid4(),
                job_id=job.id,
                normalized_question=cl_data["normalized_question"],
                representative_question=cl_data["representative_question"],
                frequency=cl_data["frequency"],
                confidence=float(cl_data["confidence"]),
                centroid_vector={"vec": cl_data["vec"]},
                sample_source_doc_ids={"doc_ids": []},
                created_at=current,
                updated_at=current,
            )
            session.add(existing_cl)
            session.flush()
        else:
            existing_cl.job_id = job.id
            existing_cl.frequency = max(existing_cl.frequency, cl_data["frequency"])
            existing_cl.confidence = float(cl_data["confidence"])
            existing_cl.updated_at = current

        pending_cand = session.execute(
            select(FaqCandidate).where(
                FaqCandidate.normalized_question == cl_data["normalized_question"],
                FaqCandidate.status == "pending",
            )
        ).scalar_one_or_none()
        if pending_cand is None:
            session.add(
                FaqCandidate(
                    id=uuid4(),
                    cluster_id=existing_cl.id,
                    normalized_question=cl_data["normalized_question"],
                    question=cl_data["representative_question"],
                    suggested_answer="",
                    frequency=cl_data["frequency"],
                    confidence=float(cl_data["confidence"]),
                    status="pending",
                    rejection_reason=None,
                    source_doc_ids={"doc_ids": []},
                    version=1,
                    reviewed_by=None,
                    reviewed_at=None,
                    created_at=current,
                    updated_at=current,
                )
            )
        else:
            pending_cand.frequency = max(pending_cand.frequency, cl_data["frequency"])
            pending_cand.confidence = float(cl_data["confidence"])
            pending_cand.updated_at = current

    job.status = "completed"
    job.updated_at = current
    job.finished_at = current
    session.flush()
    return job.id


def _serialize_candidate(session: Session, cand: FaqCandidate) -> dict[str, Any]:
    doc_ids = [UUID(str(x)) for x in (cand.source_doc_ids or {}).get("doc_ids", [])]
    sources: list[dict[str, Any]] = []
    if doc_ids:
        docs = session.execute(
            select(Document).where(Document.id.in_(doc_ids), Document.deleted_at.is_(None))
        ).scalars().all()
        for doc in docs:
            cit = _build_citation_for_doc(session, doc=doc)
            if cit is not None:
                sources.append(cit)
    return {
        "id": str(cand.id),
        "question": cand.question,
        "suggested_answer": cand.suggested_answer,
        "frequency": cand.frequency,
        "confidence": float(cand.confidence),
        "status": cand.status,
        "sources": sources,
        "version": cand.version,
    }


def _serialize_faq_entry(session: Session, entry: FaqEntry) -> dict[str, Any]:
    sources = repo.list_sources_for_faq(session, entry.id)
    return {
        "id": str(entry.id),
        "question": entry.question,
        "answer": entry.answer,
        "source_document_ids": [str(s.document_id) for s in sources],
        "status": entry.status,
        "version": entry.version,
    }


def list_faq_candidates(
    session: Session,
    *,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    fhash = compute_filter_hash({"resource": "faq_candidates", "status": status or "all"})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        ts_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ts, c_id = datetime.fromisoformat(ts_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_candidates_rows(
        session, status=status, cursor_created_at=c_ts, cursor_id=c_id, limit=limit
    )
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    return PageResult(
        items=[_serialize_candidate(session, r) for r in page.items],
        next_cursor=page.next_cursor,
    )


def _resolve_source_specs(session: Session, doc_ids: Sequence[UUID]) -> list[tuple[UUID, int, UUID | None]]:
    unique_ids = list(dict.fromkeys(doc_ids))
    if not unique_ids:
        return []
    docs = {
        d.id: d
        for d in session.execute(
            select(Document).where(Document.id.in_(unique_ids), Document.deleted_at.is_(None))
        ).scalars().all()
    }
    specs: list[tuple[UUID, int, UUID | None]] = []
    for doc_id in unique_ids:
        doc = docs.get(doc_id)
        if doc is None or doc.active_generation is None:
            raise BusinessValidationError(
                f"Source document {doc_id} is missing or has no published generation",
                code=ErrorCode.VALIDATION_ERROR,
            )
        ch = session.execute(
            select(Chunk.id)
            .where(Chunk.document_id == doc.id, Chunk.generation == doc.active_generation)
            .order_by(Chunk.ordinal.asc(), Chunk.id.asc())
            .limit(1)
        ).scalar_one_or_none()
        specs.append((doc.id, int(doc.active_generation), ch))
    return specs


def review_faq_candidate(
    session: Session,
    *,
    embedding_client: EmbeddingClient | None = None,
    redis_client: RedisClient | None = None,
    actor_id: UUID,
    candidate_id: UUID,
    expected_version: int,
    decision: Literal["publish", "reject"],
    question: str | None = None,
    answer: str | None = None,
    source_document_ids: Sequence[UUID] | None = None,
    reason: str | None = None,
    idempotency_key: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    cand = repo.get_candidate_by_id(session, candidate_id)
    if cand is None:
        raise ResourceNotFoundError("FAQ candidate not found")

    fingerprint = compute_request_fingerprint(
        {
            "candidate_id": str(candidate_id),
            "expected_version": expected_version,
            "decision": decision,
            "question": question,
            "answer": answer,
            "source_document_ids": [str(x) for x in (source_document_ids or [])],
            "reason": reason,
        }
    )
    claim = claim_idempotency_key(
        session,
        actor_id=actor_id,
        operation="reviewFaq",
        target_key=str(candidate_id),
        request_key=idempotency_key,
        request_fingerprint=fingerprint,
        now=now,
    )
    if claim.replayed:
        return _serialize_candidate(session, cand)

    if cand.version != expected_version:
        raise RevisionMismatchError("FAQ candidate version mismatch")
    if cand.status != "pending":
        raise BusinessValidationError(
            "FAQ candidate has already been reviewed",
            code=ErrorCode.RESOURCE_IN_USE,
        )

    current = now or datetime.now(UTC)
    if decision == "reject":
        cand.status = "rejected"
        cand.rejection_reason = reason[:300] if reason else None
        cand.reviewed_by = actor_id
        cand.reviewed_at = current
        cand.version += 1
        cand.updated_at = current
        session.flush()
    else:
        final_q = (question or cand.question).strip()
        final_a = (answer if answer is not None else cand.suggested_answer).strip()
        if not final_q or not final_a:
            raise BusinessValidationError("Publishing FAQ requires both question and answer")
        doc_ids = list(
            source_document_ids
            if source_document_ids is not None
            else [UUID(str(x)) for x in (cand.source_doc_ids or {}).get("doc_ids", [])]
        )
        source_specs = _resolve_source_specs(session, doc_ids)
        norm = normalize_question_text(final_q)
        vec: list[float] = []
        if embedding_client is not None:
            vec, _ = embedding_client.embed_query(norm)

        entry = repo.get_faq_by_norm(session, norm)
        if entry is None:
            entry = FaqEntry(
                id=uuid4(),
                candidate_id=cand.id,
                normalized_question=norm,
                question=final_q,
                answer=final_a,
                question_vector={"vec": vec} if vec else {},
                status="published",
                publish_version=1,
                version=1,
                created_at=current,
                updated_at=current,
            )
            session.add(entry)
            session.flush()
        else:
            entry.question = final_q
            entry.answer = final_a
            if vec:
                entry.question_vector = {"vec": vec}
            entry.status = "published"
            entry.publish_version += 1
            entry.version += 1
            entry.updated_at = current
            session.flush()

        repo.replace_faq_sources(session, faq_id=entry.id, sources=source_specs, now=current)
        cand.status = "published"
        cand.question = final_q
        cand.suggested_answer = final_a
        cand.source_doc_ids = {"doc_ids": [str(x[0]) for x in source_specs]}
        cand.reviewed_by = actor_id
        cand.reviewed_at = current
        cand.version += 1
        cand.updated_at = current
        session.flush()
        faq_cache.invalidate_faq_cache(redis_client, normalized_question=norm)

    res = _serialize_candidate(session, cand)
    complete_idempotency_key(
        session,
        actor_id=actor_id,
        operation="reviewFaq",
        target_key=str(candidate_id),
        request_key=idempotency_key,
        http_status=200,
        result_reference={"candidate_id": str(cand.id), "status": cand.status},
        now=current,
    )
    return res


def list_faqs(
    session: Session,
    *,
    q: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> PageResult[dict[str, Any]]:
    norm_q = q.strip() if (q is not None and q.strip()) else None
    fhash = compute_filter_hash({"resource": "faqs", "q": norm_q or "", "status": status or "all"})
    c_ts: datetime | None = None
    c_id: UUID | None = None
    if cursor:
        ts_raw, id_raw = decode_cursor(cursor, fhash, 2)
        try:
            c_ts, c_id = datetime.fromisoformat(ts_raw), UUID(id_raw)
        except ValueError as exc:
            raise BusinessValidationError("Invalid cursor values") from exc
    rows = repo.list_faq_rows(
        session,
        q=norm_q,
        status=status,
        cursor_created_at=c_ts,
        cursor_id=c_id,
        limit=limit,
    )
    page = slice_page_rows(rows, limit, lambda r: (r.created_at, r.id), fhash)
    return PageResult(
        items=[_serialize_faq_entry(session, r) for r in page.items],
        next_cursor=page.next_cursor,
    )


def get_faq(session: Session, *, faq_id: UUID) -> dict[str, Any]:
    entry = repo.get_faq_by_id(session, faq_id)
    if entry is None:
        raise ResourceNotFoundError("FAQ entry not found")
    return _serialize_faq_entry(session, entry)


def update_faq(
    session: Session,
    *,
    embedding_client: EmbeddingClient | None = None,
    redis_client: RedisClient | None = None,
    faq_id: UUID,
    expected_version: int,
    question: str | None = None,
    answer: str | None = None,
    source_document_ids: Sequence[UUID] | None = None,
    status: Literal["published", "offline"] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    entry = repo.get_faq_by_id(session, faq_id)
    if entry is None:
        raise ResourceNotFoundError("FAQ entry not found")
    if entry.version != expected_version:
        raise RevisionMismatchError("FAQ version mismatch")

    current = now or datetime.now(UTC)
    old_norm = entry.normalized_question
    if question is not None:
        entry.question = question.strip()
        entry.normalized_question = normalize_question_text(entry.question)
        if embedding_client is not None:
            vec, _ = embedding_client.embed_query(entry.normalized_question)
            entry.question_vector = {"vec": vec}
    if answer is not None:
        entry.answer = answer.strip()
    if status is not None:
        entry.status = status
    if source_document_ids is not None:
        specs = _resolve_source_specs(session, source_document_ids)
        repo.replace_faq_sources(session, faq_id=entry.id, sources=specs, now=current)

    entry.publish_version += 1
    entry.version += 1
    entry.updated_at = current
    session.flush()
    faq_cache.invalidate_faq_cache(redis_client, normalized_question=old_norm)
    if entry.normalized_question != old_norm:
        faq_cache.invalidate_faq_cache(redis_client, normalized_question=entry.normalized_question)
    return _serialize_faq_entry(session, entry)


def invalidate_faq_cache(redis_client: RedisClient | None, *, normalized_question: str | None = None) -> int:
    return faq_cache.invalidate_faq_cache(redis_client, normalized_question=normalized_question)
