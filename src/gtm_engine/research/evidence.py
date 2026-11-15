"""Evidence checks for valid URLs, UTC access times, and traceable claims."""

import re

from .models import ProjectResearchRecord
from .validation import validate_record


def evidence_problems(record: ProjectResearchRecord) -> list[str]:
    return validate_record(record)


def evidence_supports_project(record: ProjectResearchRecord) -> bool:
    if not record.evidence or not record.project_name or not record.developer_company_name:
        return False
    claims = [item.claim_supported.casefold() for item in record.evidence]
    company = record.developer_company_name.casefold()
    project = record.project_name.casefold()
    names_linked = any(company in claim and project in claim for claim in claims)
    development_terms = ("develop", "development", "redevelop", "construction", "built")
    direct_role_supported = any(company in claim and any(term in claim for term in development_terms) for claim in claims)
    return names_linked and direct_role_supported


def detect_source_conflicts(record: ProjectResearchRecord) -> tuple[str, ...]:
    """Detect explicit disagreements in normalized source-reported stage/value facts."""
    conflicts: list[str] = []
    stages = {
        _normalize_stage(item.reported_project_stage)
        for item in record.evidence if item.reported_project_stage and item.reported_project_stage.strip()
    }
    if record.project_stage and stages and _normalize_stage(record.project_stage) not in stages:
        conflicts.append("The normalized project stage conflicts with source-reported stage information.")
    if len(stages) > 1:
        conflicts.append("Sources report different project stages.")

    amounts: dict[tuple[str, str], set[float]] = {}
    observations = [item.reported_value_metadata for item in record.evidence if item.reported_value_metadata]
    if record.value_metadata:
        observations.append(record.value_metadata)
    for item in observations:
        amount = item.get("amount")
        currency = item.get("currency")
        value_type = item.get("value_type")
        if (isinstance(amount, (int, float)) and not isinstance(amount, bool)
                and isinstance(currency, str) and isinstance(value_type, str)):
            key = (currency.casefold().strip(), value_type.casefold().strip())
            amounts.setdefault(key, set()).add(float(amount))
    if any(len(values) > 1 for values in amounts.values()):
        conflicts.append("Sources report different amounts for the same currency and value type.")
    return tuple(conflicts)


def _normalize_fact(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def _normalize_stage(value: str) -> str:
    normalized = _normalize_fact(value)
    aliases = {
        "under construction": "construction",
        "pre development": "predevelopment",
        "pre development phase": "predevelopment",
    }
    return aliases.get(normalized, normalized)
