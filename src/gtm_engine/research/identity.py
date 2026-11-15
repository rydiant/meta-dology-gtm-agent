"""Guard project attribution against mismatched company entities."""

from __future__ import annotations

import unicodedata
from typing import Any

from .models import ProjectResearchInput, ProjectResearchRecord
from .validation import valid_http_url


def normalize_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def company_anchor_problems(request: ProjectResearchInput, company: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if company.get("id") != request.company_id:
        problems.append("company_id does not match the stored company")
    if normalize_name(company.get("company_name", "")) != normalize_name(request.company_name):
        problems.append("company_name does not exactly match the stored company")
    if request.company_website and company.get("company_website"):
        if _domain(request.company_website) != _domain(company["company_website"]):
            problems.append("company_website does not match the stored company domain")
    return problems


def developer_identity_problems(request: ProjectResearchInput, record: ProjectResearchRecord) -> list[str]:
    problems: list[str] = []
    if record.developer_company_id != request.company_id:
        problems.append("developer_company_id does not match the anchored company")
    if not record.developer_company_name or normalize_name(record.developer_company_name) != normalize_name(request.company_name):
        problems.append("developer company name does not match the anchored company")
    involvement = (record.development_involvement or "").casefold()
    if any(term in involvement for term in ("joint venture", "subsidiary", "affiliate", "passive owner", "lender only", "contractor only")):
        problems.append("relationship suggests an affiliate, joint venture, passive owner, or contractor")
    return problems


def _domain(value: str) -> str | None:
    if not valid_http_url(value):
        return None
    from urllib.parse import urlsplit
    host = (urlsplit(value).hostname or "").casefold().removeprefix("www.")
    return host or None
