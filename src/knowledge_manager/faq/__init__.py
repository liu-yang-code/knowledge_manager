"""FAQ self-learning mining, candidate review, live-source verification, and Redis cache."""

from knowledge_manager.faq.service import (
    FaqMatchResult,
    get_faq,
    get_faq_mining_job,
    invalidate_faq_cache,
    list_faq_candidates,
    list_faqs,
    mine_faq_candidates,
    resolve_faq,
    review_faq_candidate,
    trigger_faq_mining,
    update_faq,
)

__all__ = [
    "FaqMatchResult",
    "get_faq",
    "get_faq_mining_job",
    "invalidate_faq_cache",
    "list_faq_candidates",
    "list_faqs",
    "mine_faq_candidates",
    "resolve_faq",
    "review_faq_candidate",
    "trigger_faq_mining",
    "update_faq",
]
