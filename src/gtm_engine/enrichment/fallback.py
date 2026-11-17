"""Explicit no-hidden-fallback decisions for waterfall outcomes."""

from __future__ import annotations

from .models import EmailCandidate


def should_try_next_provider(*, response_status: str, candidate: EmailCandidate | None,
                             cost_reconciled: bool) -> tuple[bool, str]:
    if not cost_reconciled:
        return False, "cost_unreconciled"
    if response_status in {"rate_limited", "unavailable"}:
        return False, response_status
    if response_status == "success" and candidate and candidate.email_address and candidate.identity_confirmed:
        return False, "candidate_needs_human_review"
    if candidate and candidate.review_status == "Rejected":
        return True, "candidate_rejected"
    if response_status in {"no_result", "failed", "timed_out"}:
        return True, response_status
    if response_status == "success" and candidate and not candidate.identity_confirmed:
        return True, "provider_identity_ambiguous"
    return response_status == "success", "no_usable_candidate"
