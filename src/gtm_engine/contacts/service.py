"""Qualification-gated people discovery and deterministic review routing."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from ..database import connect_database
from ..repository import get_company
from .deduplication import partition_duplicates
from .evidence import validate_contact_evidence
from .normalization import normalize_profile_url, normalize_provider_match
from .providers import DisabledPeopleProvider, PeopleProvider, ProviderUnavailable
from .validation import validate_request


def discover_contacts(
    request: dict[str, Any],
    *,
    db_path: str | Path,
    provider: PeopleProvider | None = None,
    evidence_by_profile: dict[str, list[dict[str, Any]]] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Discover potential contacts only after consulting the stored qualification gate.

    `evidence_by_profile` is a separate source-review input; provider rows never
    supply accepted evidence. No authorization Boolean or caller company name is
    accepted. The default provider is disabled.
    """
    normalized = validate_request(request)
    company = get_company(normalized["company_id"], db_path=db_path)
    if company is None:
        raise ValueError("The requested company_id does not exist in SQLite.")
    from ..qualification.persistence import can_discover_contacts

    if not can_discover_contacts(company["id"], db_path=db_path):
        return {
            "company_id": company["id"], "company_name": company["company_name"],
            "status": "blocked", "blocked_reason": "Qualification eligibility gate denied contact discovery.",
            "candidates": [], "review_items": [], "rejected": [], "duplicates": [],
            "provider_invoked": False,
        }
    with connect_database(db_path) as connection:
        return _discover_company(connection, normalized, company, provider or DisabledPeopleProvider(),
                                 evidence_by_profile, today)


def _discover_company(connection, normalized, company, active_provider, evidence_by_profile, today=None):
    """Execute the shared contact discovery and evidence validation after the owning gate."""
    try:
        raw_rows = active_provider.search_people(company, normalized)
    except ProviderUnavailable as error:
        return {"company_id": company["id"], "company_name": company["company_name"],
                "status": "unavailable", "errors": [str(error)], "candidates": [],
                "review_items": [], "rejected": [], "duplicates": [], "provider_invoked": False}
    except Exception as error:
        return {"company_id": company["id"], "company_name": company["company_name"],
                "status": "error", "errors": [{"code": "provider_failure", "message": type(error).__name__}],
                "candidates": [], "review_items": [], "rejected": [], "duplicates": [], "provider_invoked": True}
    if not isinstance(raw_rows, list) or any(not isinstance(row, dict) for row in raw_rows):
        return {"company_id": company["id"], "company_name": company["company_name"],
                "status": "error", "errors": [{"code": "invalid_provider_response", "message": "Provider must return a list of objects."}],
                "candidates": [], "review_items": [], "rejected": [], "duplicates": [], "provider_invoked": True}
    domain = company.get("normalized_domain")
    evidence_map = evidence_by_profile or {}
    reviewed: list[dict[str, Any]] = []
    for row in raw_rows:
        candidate = normalize_provider_match(row, company, domain)
        profile = normalize_profile_url(candidate.get("profile_url"))
        independent_evidence = evidence_map.get(profile, []) if profile else []
        validate_contact_evidence(candidate, independent_evidence, allowed_personas=normalized["target_personas"], today=today)
        reviewed.append(candidate)
    existing = [dict(row) for row in connection.execute(
        "SELECT id, company_id, full_name, linkedin_url FROM contacts WHERE company_id = ?", (company["id"],)
    )]
    unique, duplicates = partition_duplicates(reviewed, existing)
    accepted = [item for item in unique if item["research_status"] == "Accepted"]
    accepted.sort(key=lambda item: (int(str(item.get("persona_priority", "priority_9")).split("_")[-1]), item.get("full_name") or ""))
    maximum = normalized["max_contacts_per_company"]
    over_limit = accepted[maximum:]
    accepted = accepted[:maximum]
    return {
        "company_id": company["id"], "company_name": company["company_name"],
        "status": "completed", "provider_invoked": True,
        "candidates": accepted,
        "review_items": [item for item in unique if item["research_status"] == "Needs Review"],
        "rejected": [item for item in unique if item["research_status"] == "Rejected"],
        "duplicates": duplicates,
        "provider_results_received": len(raw_rows),
        "verified_matches_not_returned_due_to_limit": len(over_limit),
    }
