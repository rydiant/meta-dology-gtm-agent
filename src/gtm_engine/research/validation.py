"""Input, URL, evidence-time, and record validation."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .models import ProjectResearchInput, ProjectResearchRecord

_VALUE_METADATA_KEYS = {
    "amount", "currency", "value_type", "usd_exchange_rate", "exchange_rate_date",
}
_VALUE_TYPES = {
    "development_cost", "total_development_cost", "total_project_cost",
    "purchase_price", "financing_amount", "valuation", "construction_contract_value",
}
_EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_CREDENTIAL_RE = re.compile(
    r"(?i)\b(?:api[_-]?key|access[_-]?token|password|secret|authorization|bearer)\s*[:=]\s*\S+"
    r"|\bsk-[A-Z0-9_-]{16,}\b|\bgh[pousr]_[A-Z0-9]{20,}\b|\bAKIA[A-Z0-9]{16}\b"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)


def contains_sensitive_data(value: Any) -> bool:
    return isinstance(value, str) and bool(_EMAIL_RE.search(value) or _CREDENTIAL_RE.search(value))


def validate_research_input(value: ProjectResearchInput) -> None:
    if not isinstance(value, ProjectResearchInput):
        raise TypeError("request must be a ProjectResearchInput")
    if not isinstance(value.company_id, str) or not value.company_id.strip():
        raise ValueError("company_id is required")
    if not isinstance(value.company_name, str) or not value.company_name.strip():
        raise ValueError("company_name is required")
    if value.company_website is not None and not valid_http_url(value.company_website):
        raise ValueError("company_website must be an HTTP(S) URL or null")
    if isinstance(value.target_count, bool) or not isinstance(value.target_count, int) or value.target_count <= 0:
        raise ValueError("target_count must be a positive integer")
    for field_name in ("project_types", "project_stages"):
        items = getattr(value, field_name)
        if not isinstance(items, tuple) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise ValueError(f"{field_name} must be a tuple of non-empty strings")
        if any(contains_sensitive_data(item) for item in items):
            raise ValueError(f"{field_name} must not contain credentials or personal email addresses")
    if (contains_sensitive_data(value.company_name) or contains_sensitive_data(value.company_website)
            or contains_sensitive_data(value.geography)):
        raise ValueError("company identity fields must not contain credentials or personal email addresses")


def valid_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        _ = parsed.port
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return False
        protected = {"apikey", "accesstoken", "token", "key", "password", "secret", "auth", "authorization", "credential", "email"}
        for key, query_value in parse_qsl(parsed.query, keep_blank_values=True):
            normalized = re.sub(r"[^a-z]", "", key.casefold())
            if normalized in protected or re.search(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", query_value):
                return False
        return True
    except ValueError:
        return False


def valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def validate_record(record: ProjectResearchRecord) -> list[str]:
    """Return problems instead of guessing; caller routes any problem to review."""
    problems: list[str] = []
    if record.normalization_issues:
        problems.extend(record.normalization_issues)
    if record.research_status not in {"verified", "needs_review", "historical"}:
        problems.append("research_status must be verified, historical, or needs_review")
    if record.project_name is not None and (not isinstance(record.project_name, str) or not record.project_name.strip()):
        problems.append("project_name must be a non-empty string or null")
    persisted_text = (
        record.project_name, record.project_location, record.project_type, record.project_stage,
        record.project_status, record.development_involvement, record.developer_company_name,
    )
    if any(contains_sensitive_data(item) for item in persisted_text):
        problems.append("project fields contain credentials or personal contact information")
    output_text = (*record.missing_information, *record.conflicting_information, *record.notes,
                   *record.normalization_issues)
    if any(contains_sensitive_data(item) for item in output_text):
        problems.append("research notes contain credentials or personal contact information")
    if record.project_value_usd is not None and (
        isinstance(record.project_value_usd, bool)
        or not isinstance(record.project_value_usd, (int, float))
        or not math.isfinite(record.project_value_usd)
        or record.project_value_usd < 0
    ):
        problems.append("project_value_usd must be finite, nonnegative, or null")
    metadata = record.value_metadata
    if metadata is not None:
        if not isinstance(metadata, dict):
            problems.append("value_metadata must be an object or null")
        else:
            unexpected = set(metadata) - _VALUE_METADATA_KEYS
            if unexpected:
                problems.append("value_metadata contains unsupported fields")
            amount = metadata.get("amount")
            if amount is not None and (
                isinstance(amount, bool) or not isinstance(amount, (int, float))
                or not math.isfinite(amount) or amount < 0
            ):
                problems.append("reported monetary amount must be finite and nonnegative or null")
            for key in ("currency", "value_type"):
                item = metadata.get(key)
                if item is not None and (not isinstance(item, str) or not item.strip()):
                    problems.append(f"value_metadata {key} must be a non-empty string or null")
            currency = metadata.get("currency")
            if currency is not None and (not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency)):
                problems.append("value_metadata currency must be a three-letter currency code")
            value_type = metadata.get("value_type")
            if value_type is not None and (not isinstance(value_type, str) or value_type.casefold() not in _VALUE_TYPES):
                problems.append("value_metadata value_type is unsupported")
            rate = metadata.get("usd_exchange_rate")
            if rate is not None and (
                isinstance(rate, bool) or not isinstance(rate, (int, float))
                or not math.isfinite(rate) or rate <= 0
            ):
                problems.append("usd_exchange_rate must be finite and positive")
            rate_date = metadata.get("exchange_rate_date")
            if rate_date is not None:
                try:
                    date.fromisoformat(rate_date)
                except (TypeError, ValueError):
                    problems.append("exchange_rate_date must be an ISO date")
            if any(contains_sensitive_data(value) for value in metadata.values()):
                problems.append("value_metadata contains credentials or personal contact information")
    for evidence in record.evidence:
        if not valid_http_url(evidence.source_url):
            problems.append("evidence source_url must be a credential-free HTTP(S) URL")
        if not valid_utc_timestamp(evidence.accessed_at):
            problems.append("evidence accessed_at must be UTC ISO 8601")
        if evidence.published_at is not None and not isinstance(evidence.published_at, str):
            problems.append("published_at must be a source-reported string or null")
        if not isinstance(evidence.claim_supported, str) or not evidence.claim_supported.strip():
            problems.append("claim_supported must be non-empty")
        if contains_sensitive_data(evidence.source_title) or contains_sensitive_data(evidence.published_at) or contains_sensitive_data(evidence.claim_supported):
            problems.append("evidence metadata contains credentials or personal contact information")
        if contains_sensitive_data(evidence.reported_project_stage):
            problems.append("source-reported stage contains credentials or personal contact information")
        if evidence.reported_project_stage is not None and not isinstance(evidence.reported_project_stage, str):
            problems.append("reported_project_stage must be source text or null")
        if evidence.reported_value_metadata is not None and not isinstance(evidence.reported_value_metadata, dict):
            problems.append("reported_value_metadata must be an object or null")
        elif evidence.reported_value_metadata is not None:
            observed = evidence.reported_value_metadata
            if set(observed) - _VALUE_METADATA_KEYS:
                problems.append("source-reported value metadata contains unsupported fields")
            amount = observed.get("amount")
            if amount is not None and (
                isinstance(amount, bool) or not isinstance(amount, (int, float))
                or not math.isfinite(amount) or amount < 0
            ):
                problems.append("source-reported monetary amount must be finite and nonnegative or null")
            for key in ("currency", "value_type"):
                item = observed.get(key)
                if item is not None and (not isinstance(item, str) or not item.strip()):
                    problems.append(f"source-reported monetary {key} must be text or null")
            currency = observed.get("currency")
            if currency is not None and (not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency)):
                problems.append("source-reported currency must be a three-letter code")
            value_type = observed.get("value_type")
            if value_type is not None and (not isinstance(value_type, str) or value_type.casefold() not in _VALUE_TYPES):
                problems.append("source-reported value_type is unsupported")
            if any(contains_sensitive_data(v) for v in observed.values()):
                problems.append("source-reported value metadata contains credentials or personal contact information")
    if record.research_status == "verified":
        if not record.project_name:
            problems.append("verified projects require a supported project name")
        if not record.developer_company_id or not record.developer_company_name:
            problems.append("verified projects require an exact developer identity")
        if not record.development_involvement:
            problems.append("verified projects require evidence-backed direct involvement")
        if not record.evidence:
            problems.append("verified projects require source evidence")
        if record.conflicting_information:
            problems.append("conflicting information requires needs_review")
    return problems
