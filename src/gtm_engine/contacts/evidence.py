"""Validate source-linked identity, employer, and role evidence deterministically."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from .normalization import normalize_identity, normalize_profile_url
from .personas import function_from_role, match_persona
from .validation import parse_iso_date, valid_http_url

EMPLOYMENT_FRESHNESS_DAYS = 365
EVIDENCE_KINDS = {"identity", "employment", "responsibilities"}


def _utc_timestamp(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _domain(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        raw = value.strip()
        parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").casefold().rstrip(".")
        return host[4:] if host.startswith("www.") else host or None
    except ValueError:
        return None


def validate_contact_evidence(
    candidate: dict[str, Any],
    records: list[dict[str, Any]],
    *,
    allowed_personas: list[str],
    today: date | None = None,
) -> dict[str, Any]:
    today = today or datetime.now(timezone.utc).date()
    missing: set[str] = set()
    conflicts: set[str] = set()
    confirmed_mismatch = False
    valid: list[dict[str, Any]] = []
    if not isinstance(records, list):
        records = []
    for row in records:
        if not isinstance(row, dict) or row.get("evidence_type") not in EVIDENCE_KINDS:
            continue
        accessed = row.get("source_accessed_at") or row.get("accessed_at")
        normalized_access = _utc_timestamp(accessed)
        if not valid_http_url(row.get("source_url")) or not isinstance(row.get("claim_supported"), str) or not row["claim_supported"].strip() or normalized_access is None:
            continue
        valid.append({**row, "source_accessed_at": normalized_access})

    kinds = {item["evidence_type"] for item in valid}
    for kind in EVIDENCE_KINDS:
        if kind not in kinds:
            missing.add(f"source-backed {kind} evidence")

    identity_rows = [item for item in valid if item["evidence_type"] == "identity"]
    if not identity_rows:
        missing.add("source-backed identity evidence")
    elif any(
        normalize_identity(item.get("full_name")) != normalize_identity(candidate.get("full_name"))
        or normalize_profile_url(item.get("profile_url")) != normalize_profile_url(candidate.get("profile_url"))
        for item in identity_rows
    ):
        conflicts.add("Identity evidence conflicts with the candidate name or profile URL.")

    employment_rows = [item for item in valid if item["evidence_type"] == "employment"]
    exact_company_name = normalize_identity(candidate.get("company_name"))
    exact_company_domain = _domain(candidate.get("company_domain"))
    statuses = {str(item.get("employment_status", "")).casefold() for item in employment_rows if item.get("employment_status")}
    if len(statuses) > 1:
        conflicts.add("Employment sources conflict about current or former status.")
    if not statuses:
        missing.add("verified current employment status")
    elif statuses != {"current"}:
        if "former" in statuses or "past" in statuses:
            conflicts.add("The source reports prior employment rather than current employment.")
            if len(statuses) == 1:
                confirmed_mismatch = True
        else:
            missing.add("verified current employment status")
    employment_dates = [parse_iso_date(item.get("published_at")) for item in employment_rows]
    if not employment_dates or any(day is None for day in employment_dates):
        missing.add("dated employment evidence; an access date alone does not establish current employment")
    else:
        current_dates = [day for day in employment_dates if day is not None]
        if any(day > today for day in current_dates):
            conflicts.add("Employment evidence publication date is in the future.")
        if (today - max(current_dates)).days > EMPLOYMENT_FRESHNESS_DAYS:
            missing.add(f"employment evidence published within {EMPLOYMENT_FRESHNESS_DAYS} days")
        candidate["employment_evidence_date"] = max(current_dates).isoformat()
    relations: set[str] = set()
    employer_matches: list[bool] = []
    for item in employment_rows:
        relation = str(item.get("employer_relation", "")).casefold()
        relations.add(relation)
        if relation in {"parent", "subsidiary", "joint_venture", "jv"}:
            conflicts.add("Employment is associated with a parent, subsidiary, or joint venture rather than the exact company entity.")
        elif relation != "exact":
            missing.add("verified exact legal-entity employment association")
        evidence_company_name = item.get("company_name")
        evidence_company_domain = item.get("company_domain")
        if not evidence_company_name or not evidence_company_domain:
            missing.add("employment evidence tied to the exact company name and domain")
        else:
            employer_match = normalize_identity(evidence_company_name) == exact_company_name and _domain(evidence_company_domain) == exact_company_domain
            employer_matches.append(employer_match)
            if not employer_match:
                conflicts.add("Employment evidence names a different company or domain.")
        evidence_title = normalize_identity(item.get("job_title"))
        if not evidence_title:
            missing.add("source-backed current job title")
        elif evidence_title != normalize_identity(candidate.get("job_title")):
            conflicts.add("Employment evidence title conflicts with the candidate title.")
    if employment_rows and all(relation in {"parent", "subsidiary", "joint_venture", "jv"} for relation in relations):
        confirmed_mismatch = True
    if employer_matches and not any(employer_matches):
        confirmed_mismatch = True

    responsibility_rows = [item for item in valid if item["evidence_type"] == "responsibilities"]
    responsibilities = " ".join(str(item.get("responsibilities", "")) for item in responsibility_rows).strip()
    if not responsibilities:
        missing.add("source-backed responsibilities relevant to real estate development")
    for item in responsibility_rows:
        role_title = normalize_identity(item.get("job_title"))
        if not role_title:
            missing.add("role evidence tied to the reported job title")
        elif role_title != normalize_identity(candidate.get("job_title")):
            conflicts.add("Responsibility evidence title conflicts with the candidate title.")
    persona = match_persona(candidate.get("job_title"), responsibilities, allowed_personas)
    if persona["match"] is False:
        candidate["research_status"] = "Rejected"
        candidate["relevance_reason"] = str(persona["reason"])
    elif persona["match"] is None:
        missing.add(str(persona["reason"]))
    else:
        candidate["relevance_reason"] = str(persona["reason"])
        candidate["persona_priority"] = persona["priority"]
        candidate["job_function"] = function_from_role(str(persona["priority"]), responsibilities)
    if candidate.get("reported_employer_name") and normalize_identity(candidate["reported_employer_name"]) != exact_company_name:
        conflicts.add("Provider-reported employer name does not match the exact saved company entity.")
    if candidate.get("reported_employer_domain") and _domain(candidate["reported_employer_domain"]) != exact_company_domain:
        conflicts.add("Provider-reported employer domain does not match the saved company domain.")
    if not candidate.get("reported_employer_name") or not candidate.get("reported_employer_domain"):
        missing.add("provider-reported employer name and domain")
    if not candidate.get("full_name"):
        missing.add("full name")
    if not candidate.get("profile_url") or not valid_http_url(candidate.get("profile_url")):
        missing.add("valid public profile URL")
    if not candidate.get("job_title"):
        missing.add("job title")

    candidate["source_urls"] = sorted({item["source_url"] for item in valid})
    candidate["source_accessed_at"] = max((item["source_accessed_at"] for item in valid), default=None)
    candidate["evidence"] = valid
    candidate["employment_status"] = "Current" if statuses == {"current"} else ("Former" if len(statuses) == 1 and ("former" in statuses or "past" in statuses) else None)
    candidate["missing_information"] = sorted(missing)
    candidate["conflicting_information"] = sorted(conflicts)
    if confirmed_mismatch:
        candidate["research_status"] = "Rejected"
    elif conflicts and candidate["research_status"] != "Rejected":
        candidate["research_status"] = "Needs Review"
    elif candidate["research_status"] != "Rejected":
        candidate["research_status"] = "Accepted" if not missing else "Needs Review"
    return candidate
