"""Small, privacy-safe verification result summaries."""

from typing import Any


def summarize_record(row: dict[str, Any], *, reused: bool = False) -> dict[str, Any]:
    return {
        "status": "duplicate_prevented" if reused else "completed",
        "candidate_id": row["candidate_id"],
        "verification_id": row["id"],
        "verification_status": row["verification_status"],
        "identity_match_status": row["identity_match_status"],
        "decision_status": row["decision_status"],
        "eligible_for_policy_approval": bool(row["eligible_for_policy_approval"]),
        "error_code": row["error_code"],
        "provider_invocations": 0 if reused else 1,
        "outreach_ready": False,
    }


def blocked(reason: str, *, candidate_id: str | None = None) -> dict[str, Any]:
    return {"status": "blocked", "candidate_id": candidate_id, "reason": reason,
            "provider_invocations": 0, "eligible_for_policy_approval": False, "outreach_ready": False}
