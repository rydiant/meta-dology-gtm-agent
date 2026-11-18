"""Source-backed person, employer, and address-to-person consistency checks."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from typing import Any

from ..contacts.normalization import normalize_profile_url
from ..contacts.validation import valid_http_url
from ..enrichment.validation import normalize_domain, normalize_email, normalize_person_name
from .models import IdentityAssessment

EMPLOYMENT_FRESHNESS_DAYS = 365


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(row.get("evidence_metadata_json") or "null")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _published_date(row: dict[str, Any]) -> date | None:
    value = row.get("published_at")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def evaluate_identity(context: dict[str, Any], *, today: date | None = None) -> IdentityAssessment:
    today = today or datetime.now(timezone.utc).date()
    candidate_email = normalize_email(context.get("email_address"))
    company_domain = normalize_domain(context.get("normalized_domain"))
    full_name = normalize_person_name(context.get("full_name"))
    profile = normalize_profile_url(context.get("linkedin_url"))
    company_name = normalize_person_name(context.get("company_name"))
    rows = [dict(row) for row in context.get("evidence", [])]
    valid_rows = [row for row in rows if valid_http_url(row.get("source_url")) and row.get("contact_id") == context.get("contact_id") and row.get("company_id") == context.get("company_id")]
    ids = sorted(row["id"] for row in valid_rows if isinstance(row.get("id"), str))
    snapshot = []
    for row in sorted(valid_rows, key=lambda item: item.get("id", "")):
        snapshot.append({key: row.get(key) for key in ("id", "source_url", "claim_supported", "evidence_type", "published_at", "evidence_metadata_json")})
    fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    reasons: set[str] = set()
    base_mismatch = False
    email_mismatch = False

    identity_rows = [row for row in valid_rows if row.get("evidence_type") == "contact_identity"]
    employment_rows = [row for row in valid_rows if row.get("evidence_type") == "contact_employment"]
    responsibility_rows = [row for row in valid_rows if row.get("evidence_type") == "contact_responsibilities"]
    ownership_rows = [row for row in valid_rows if row.get("evidence_type") == "contact_email_ownership"]

    if not candidate_email or not company_domain or candidate_email.rsplit("@", 1)[-1] != company_domain:
        base_mismatch = True
        reasons.add("candidate_email_domain_does_not_match_stored_company_domain")
    if not full_name or not profile:
        reasons.add("stored_contact_name_or_profile_missing")
    if identity_rows:
        if not any(normalize_person_name(_metadata(row).get("full_name")) == full_name
                   and normalize_profile_url(_metadata(row).get("profile_url")) == profile for row in identity_rows):
            base_mismatch = True
            reasons.add("identity_evidence_conflicts_with_stored_contact")
    else:
        reasons.add("source_backed_contact_identity_missing")

    fresh_employment = False
    for row in employment_rows:
        facts = _metadata(row)
        employer_domain = normalize_domain(facts.get("company_domain"))
        employer_name = normalize_person_name(facts.get("company_name"))
        title_matches = normalize_person_name(facts.get("job_title")) == normalize_person_name(context.get("job_title"))
        pub = _published_date(row)
        current = str(facts.get("employment_status", "")).casefold() == "current"
        exact_relation = str(facts.get("employer_relation", "")).casefold() == "exact"
        if ((employer_domain and employer_domain != company_domain)
                or (employer_name and employer_name != company_name)
                or (facts.get("employment_status") and not current)
                or (facts.get("employer_relation") and not exact_relation)
                or (facts.get("job_title") and not title_matches)):
            base_mismatch = True
            reasons.add("employment_evidence_conflicts_with_contact_or_company")
            continue
        if current and exact_relation and employer_domain == company_domain and employer_name == company_name and title_matches and pub:
            age = (today - pub).days
            if 0 <= age <= EMPLOYMENT_FRESHNESS_DAYS:
                fresh_employment = True
            elif age > EMPLOYMENT_FRESHNESS_DAYS:
                reasons.add("employment_evidence_stale")
            else:
                reasons.add("employment_publication_date_is_in_the_future")
    if not employment_rows:
        reasons.add("source_backed_current_employment_missing")
    elif not fresh_employment and not any("employment_evidence_stale" in item or "future" in item for item in reasons):
        reasons.add("employment_evidence_incomplete_or_unstructured")

    has_responsibilities = any(
        normalize_person_name(_metadata(row).get("job_title")) == normalize_person_name(context.get("job_title"))
        and isinstance(_metadata(row).get("responsibilities"), str)
        and bool(_metadata(row).get("responsibilities", "").strip())
        for row in responsibility_rows
    )
    if not has_responsibilities:
        reasons.add("source_backed_role_responsibilities_missing")

    email_hash = hashlib.sha256((candidate_email or "").encode()).hexdigest() if candidate_email else None
    email_supported = False
    for row in ownership_rows:
        facts = _metadata(row)
        pub = _published_date(row)
        employer_domain = normalize_domain(facts.get("company_domain"))
        explicit_conflict = (
            (facts.get("email_sha256") is not None and facts.get("email_sha256") != email_hash)
            or (facts.get("full_name") is not None and normalize_person_name(facts.get("full_name")) != full_name)
            or (facts.get("company_name") is not None and normalize_person_name(facts.get("company_name")) != company_name)
            or (employer_domain is not None and employer_domain != company_domain)
            or (facts.get("employer_relation") is not None and str(facts.get("employer_relation")).casefold() != "exact")
        )
        if explicit_conflict:
            email_mismatch = True
            reasons.add("email_ownership_evidence_conflicts_with_candidate_or_company")
            continue
        exact = (facts.get("email_sha256") == email_hash
                 and normalize_person_name(facts.get("full_name")) == full_name
                 and employer_domain == company_domain
                 and normalize_person_name(facts.get("company_name")) == company_name
                 and str(facts.get("employer_relation", "")).casefold() == "exact"
                 and pub is not None and 0 <= (today - pub).days <= EMPLOYMENT_FRESHNESS_DAYS)
        if exact:
            email_supported = True
    if not email_supported:
        reasons.add("independent_source_linking_email_to_person_missing_or_unverified")

    base_match = bool(full_name and profile and fresh_employment and has_responsibilities and not base_mismatch)
    can_verify = base_match
    if base_mismatch or email_mismatch:
        status = "Mismatch"
    elif base_match and email_supported:
        status = "Matched"
    else:
        status = "Needs Review"
    return IdentityAssessment(status, tuple(sorted(reasons)), tuple(ids), fingerprint, can_verify)
