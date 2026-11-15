"""Normalize provider matches while ignoring enrichment fields and identities."""

from __future__ import annotations

import re
import unicodedata
from typing import Any
from urllib.parse import urlsplit

from .personas import seniority_from_title
from .validation import valid_http_url


def normalize_identity(value: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def normalize_profile_url(value: str | None) -> str | None:
    if not valid_http_url(value):
        return None
    parsed = urlsplit(value.strip())
    path = re.sub(r"/+", "/", parsed.path).rstrip("/")
    host = (parsed.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    return f"{host}{path.casefold()}"


def normalize_provider_match(raw: dict[str, Any], company: dict[str, Any], company_domain: str | None) -> dict[str, Any]:
    first = raw.get("first_name") or raw.get("firstName")
    last = raw.get("last_name") or raw.get("lastName")
    full = raw.get("full_name") or raw.get("fullName") or raw.get("name")
    if not full and (first or last):
        full = " ".join(str(x).strip() for x in (first, last) if x)
    positions = raw.get("currentPositions")
    position = next((item for item in positions if isinstance(item, dict) and item.get("current") is True), {}) if isinstance(positions, list) else {}
    title = raw.get("job_title") or raw.get("jobTitle") or raw.get("title") or position.get("title")
    employer = raw.get("company_name") or raw.get("company") or raw.get("job_company_name") or raw.get("job_company_website") or position.get("companyName")
    employer_domain = raw.get("company_domain") or raw.get("company_website") or raw.get("job_company_website") or raw.get("website") or position.get("companyDomain")
    profile = raw.get("profile_url") or raw.get("linkedin_url") or raw.get("linkedinUrl") or raw.get("linkedin")
    return {
        "company_id": company["id"],
        "first_name": str(first).strip() if isinstance(first, str) and first.strip() else None,
        "last_name": str(last).strip() if isinstance(last, str) and last.strip() else None,
        "full_name": str(full).strip() if isinstance(full, str) and full.strip() else None,
        "job_title": str(title).strip() if isinstance(title, str) and title.strip() else None,
        "seniority": seniority_from_title(str(title) if isinstance(title, str) else None),
        "job_function": None,
        "company_name": company.get("company_name"),
        "company_website": company.get("company_website"),
        "company_domain": company_domain,
        "profile_url": profile if isinstance(profile, str) else None,
        "reported_employer_name": str(employer).strip() if isinstance(employer, str) and employer.strip() else None,
        "reported_employer_domain": str(employer_domain).strip() if isinstance(employer_domain, str) and employer_domain.strip() else None,
        "employment_status": None,
        "employment_evidence_date": None,
        "source_urls": [],
        "source_accessed_at": None,
        "research_status": "Needs Review",
        "relevance_reason": None,
        "missing_information": [],
        "conflicting_information": [],
        "evidence": [],
    }
