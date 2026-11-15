"""Normalize provider-shaped rows without inferring unsupported facts."""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from .models import ProjectResearchRecord, ResearchEvidence
from .validation import valid_http_url


def normalize_project_record(raw: dict[str, Any]) -> ProjectResearchRecord:
    if not isinstance(raw, dict):
        raise TypeError("project row must be an object")
    normalization_issues: list[str] = []
    evidence: list[ResearchEvidence] = []
    raw_evidence = raw.get("evidence", [])
    if raw_evidence is None:
        raw_evidence = []
    if not isinstance(raw_evidence, (list, tuple)):
        raw_evidence = []
        normalization_issues.append("Evidence payload was not an array; evidence was not accepted.")
    for item in raw_evidence:
        if not isinstance(item, dict):
            normalization_issues.append("A malformed evidence entry was not accepted.")
            continue
        url = item.get("source_url")
        if not valid_http_url(url):
            normalization_issues.append("An evidence entry had an invalid or sensitive source URL and was not accepted.")
            continue
        published_at = item.get("published_at")
        if published_at is not None and not isinstance(published_at, str):
            normalization_issues.append("A source publication date had an invalid type and was not retained as a date.")
            published_at = None
        reported_stage = item.get("reported_project_stage")
        if reported_stage is not None and (not isinstance(reported_stage, str) or not reported_stage.strip()):
            normalization_issues.append("A source-reported stage had an invalid type and was not retained.")
            reported_stage = None
        reported_value = item.get("reported_value_metadata")
        if reported_value is not None and not isinstance(reported_value, dict):
            normalization_issues.append("A source-reported monetary fact was malformed and was not accepted.")
            reported_value = None
        evidence.append(ResearchEvidence(
            source_url=url,
            source_title=item.get("source_title") if isinstance(item.get("source_title"), str) else None,
            published_at=published_at,
            accessed_at=item.get("accessed_at") if isinstance(item.get("accessed_at"), str) else "",
            claim_supported=item.get("claim_supported") if isinstance(item.get("claim_supported"), str) else "",
            reported_project_stage=reported_stage,
            reported_value_metadata=reported_value,
        ))
    raw_value_metadata = raw.get("value_metadata")
    value_metadata = raw_value_metadata if isinstance(raw_value_metadata, dict) else None
    if raw_value_metadata is not None and value_metadata is None:
        normalization_issues.append("Monetary metadata was malformed and was not accepted.")
    value_usd = None
    if value_metadata:
        amount = value_metadata.get("amount")
        currency = value_metadata.get("currency")
        value_type = value_metadata.get("value_type")
        allowed = {"development_cost", "total_development_cost", "total_project_cost"}
        if isinstance(amount, (int, float)) and not isinstance(amount, bool) and math.isfinite(amount) and currency == "USD" and value_type in allowed:
            value_usd = float(amount)
        rate = value_metadata.get("usd_exchange_rate")
        rate_date = value_metadata.get("exchange_rate_date")
        valid_rate_date = False
        if isinstance(rate_date, str):
            try:
                date.fromisoformat(rate_date)
                valid_rate_date = True
            except ValueError:
                valid_rate_date = False
        if (currency != "USD" and isinstance(rate, (int, float)) and not isinstance(rate, bool)
                and math.isfinite(rate) and rate > 0 and valid_rate_date):
            value_usd = (float(amount) * float(rate)
                         if isinstance(amount, (int, float)) and not isinstance(amount, bool)
                         and math.isfinite(amount) and value_type in allowed else None)
    supplied_value = raw.get("project_value_usd")
    if supplied_value is not None and (
        value_usd is None or isinstance(supplied_value, bool)
        or not isinstance(supplied_value, (int, float)) or not math.isfinite(supplied_value)
        or not math.isclose(float(supplied_value), value_usd, rel_tol=1e-9, abs_tol=0.01)
    ):
        normalization_issues.append("A project_value_usd field was not supported by matching amount, currency, value type, and conversion metadata.")
    list_fields: dict[str, tuple[str, ...]] = {}
    for field_name in ("missing_information", "conflicting_information", "notes"):
        values = raw.get(field_name, [])
        if not isinstance(values, (list, tuple)):
            normalization_issues.append(f"{field_name} was malformed and was not accepted as a list.")
            values = []
        if any(not isinstance(value, str) for value in values):
            normalization_issues.append(f"{field_name} contained non-text values that were not accepted.")
        list_fields[field_name] = tuple(value for value in values if isinstance(value, str))
    return ProjectResearchRecord(
        project_name=_string_or_none(raw.get("project_name")),
        project_location=_string_or_none(raw.get("project_location")),
        project_type=_string_or_none(raw.get("project_type")),
        project_stage=_string_or_none(raw.get("project_stage")),
        project_status=_string_or_none(raw.get("project_status")),
        project_value_usd=value_usd,
        development_involvement=_string_or_none(raw.get("development_involvement")),
        developer_company_id=_string_or_none(raw.get("developer_company_id")),
        developer_company_name=_string_or_none(raw.get("developer_company_name")),
        research_status=raw.get("research_status") if raw.get("research_status") in {"verified", "needs_review", "historical"} else "needs_review",
        evidence=tuple(evidence),
        missing_information=list_fields["missing_information"],
        conflicting_information=list_fields["conflicting_information"],
        value_metadata=value_metadata,
        notes=list_fields["notes"],
        # Provider payloads cannot self-assert that a person reviewed a record.
        reviewed=False,
        normalization_issues=tuple(normalization_issues),
    )


def _string_or_none(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
