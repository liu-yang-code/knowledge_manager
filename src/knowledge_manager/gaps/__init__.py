"""Knowledge gap capture, aggregation, and remediation task workflow."""

from knowledge_manager.gaps.service import (
    create_knowledge_task,
    get_knowledge_gap,
    list_knowledge_gaps,
    list_knowledge_tasks,
    record_qa_gap_if_needed,
    should_record_gap,
    update_knowledge_task,
)

__all__ = [
    "create_knowledge_task",
    "get_knowledge_gap",
    "list_knowledge_gaps",
    "list_knowledge_tasks",
    "record_qa_gap_if_needed",
    "should_record_gap",
    "update_knowledge_task",
]
