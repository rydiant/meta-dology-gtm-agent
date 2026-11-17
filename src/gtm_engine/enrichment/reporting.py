"""Aggregate non-sensitive attempt metrics for human review."""

from __future__ import annotations

from typing import Any


def summarize_run(run_id: str, *, status: str, stop_reason: str | None,
                  records: dict[str, Any]) -> dict[str, Any]:
    run = records["run"]
    attempts = records["attempts"]
    candidates = records["candidates"]
    events = records["events"]
    return {
        "run_id": run_id,
        "contact_id": run["contact_id"],
        "company_id": run["company_id"],
        "status": status,
        "stop_reason": stop_reason,
        "provider_invocations": len(attempts),
        "providers_used": [attempt["provider_id"] for attempt in attempts],
        "attempts": attempts,
        "candidates": candidates,
        "events": events,
        "skipped_provider_count": sum(event["event_type"].startswith("Skipped") for event in events),
        "estimated_spend_usd": sum(attempt["estimated_cost_usd"] for attempt in attempts),
        "actual_spend_usd": run["actual_spend_usd"],
        "deliverable": False,
        "qualification_status_changed": False,
    }
