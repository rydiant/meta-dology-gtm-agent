"""Fail-closed contact writes with revalidation and transactional evidence links."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from ..database import connect_database
from ..repository import _insert_contact_with_evidence, create_contact_with_evidence, get_company
from .evidence import validate_contact_evidence
from .normalization import normalize_identity, normalize_profile_url


class ContactPersistenceBlocked(PermissionError):
    """The qualification gate denied contact persistence."""


def persist_contact_candidate(
    candidate: dict[str, Any],
    *,
    db_path: str | Path,
    today: date | None = None,
) -> dict[str, Any]:
    if not isinstance(candidate, dict) or not isinstance(candidate.get("company_id"), str):
        raise ValueError("A contact candidate with an existing company_id is required.")
    company_id = candidate["company_id"]
    from ..qualification.persistence import can_discover_contacts

    if not can_discover_contacts(company_id, db_path=db_path):
        raise ContactPersistenceBlocked("Contact persistence is blocked by the qualification eligibility gate.")
    company = get_company(company_id, db_path=db_path)
    if company is None:
        raise ValueError("The candidate company does not exist.")
    validated, db_evidence = _prepare_candidate(candidate, company, today)
    try:
        saved = create_contact_with_evidence(
            company_id,
            full_name=validated.get("full_name"),
            job_title=validated.get("job_title"),
            linkedin_url=validated.get("profile_url"),
            email_address=None,
            evidence=db_evidence,
            db_path=db_path,
        )
    except PermissionError as error:
        raise ContactPersistenceBlocked(str(error)) from error
    with connect_database(db_path) as connection:
        return _contact_result(connection, company_id, saved["id"], validated, db_evidence)


def _persist_contact_candidate(connection, candidate, company):
    """Persist a candidate inside the handoff's authorized transaction."""
    validated, db_evidence = _prepare_candidate(candidate, company, None)
    saved = _insert_contact_with_evidence(
        connection, company["id"], full_name=validated.get("full_name"), job_title=validated.get("job_title"),
        linkedin_url=validated.get("profile_url"), evidence=db_evidence,
    )
    return _contact_result(connection, company["id"], saved["id"], validated, db_evidence)


def _prepare_candidate(candidate, company, today):
    if candidate.get("company_id") != company["id"]:
        raise ValueError("Candidate company ID does not match the stored company.")
    if normalize_identity(candidate.get("company_name")) != normalize_identity(company["company_name"]):
        raise ValueError("Candidate company identity does not match the stored company.")
    if normalize_profile_url(candidate.get("profile_url")) is None:
        raise ValueError("A valid public profile URL is required.")
    reviewed = dict(candidate)
    reviewed["company_id"] = company["id"]
    reviewed["company_name"] = company["company_name"]
    reviewed["company_domain"] = company.get("normalized_domain")
    validated = validate_contact_evidence(
        reviewed, list(candidate.get("evidence", [])),
        allowed_personas=["priority_1", "priority_2", "priority_3", "priority_4"], today=today,
    )
    if validated["research_status"] != "Accepted":
        raise ValueError("Only an evidence-backed, persona-matched contact can be persisted.")
    db_evidence = [
        {
            "source_url": item["source_url"],
            "source_title": item.get("source_title"),
            "claim_supported": item["claim_supported"],
            "evidence_type": f"contact_{item['evidence_type']}",
            "date_accessed": item["source_accessed_at"],
            "published_at": item.get("published_at"),
            "evidence_metadata": _evidence_metadata(item),
        }
        for item in validated["evidence"]
    ]
    return validated, db_evidence


def _contact_result(connection, company_id, contact_id, validated, db_evidence):
    readback = connection.execute("SELECT * FROM contacts WHERE id = ? AND company_id = ?", (contact_id, company_id)).fetchone()
    evidence_rows = [dict(row) for row in connection.execute(
        "SELECT * FROM source_evidence WHERE contact_id = ? AND company_id = ? ORDER BY id", (contact_id, company_id)
    )]
    if readback is None or len(evidence_rows) != len(db_evidence):
        raise RuntimeError("Contact and evidence readback did not match the committed record.")
    return {
        "contact": dict(readback),
        "evidence": evidence_rows,
        "research_record": validated,
        "metadata_persisted": ["full_name", "job_title", "profile_url", "source_evidence URLs, access timestamps, publication dates, and allowlisted evidence facts"],
        "metadata_not_persisted": ["first_name", "last_name", "seniority", "job_function", "research_status", "relevance_reason", "missing_information", "conflicting_information"],
    }


def _evidence_metadata(item: dict[str, Any]) -> dict[str, Any]:
    """Persist only facts used to validate person, employer, role, and email association."""
    allowed = {
        "full_name", "profile_url", "employment_status", "employer_relation",
        "company_name", "company_domain", "job_title", "responsibilities", "email_sha256",
    }
    return {key: item[key] for key in allowed if key in item and item[key] is not None}
