"""Reviewed-fact attestation validation and three-valued evidence helpers."""

from __future__ import annotations

import json
from typing import Any, Iterable

from ..research.validation import contains_sensitive_data, valid_http_url, valid_utc_timestamp

SATISFIED = "satisfied"
VIOLATED = "violated"
UNKNOWN = "unknown"
FACTS = {
    "us_business_presence", "eligible_prospect_entity", "direct_development_involvement",
    "project_developer_identity", "project_stage", "project_current_status",
    "project_total_development_value_usd",
}


def make_rule(state: str, explanation: str, evidence: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "state": state,
        "explanation": explanation,
        "evidence": evidence or [],
        "assessment_basis": "untrusted caller assertions; not a final qualification",
    }


def index_reviewed_facts(
    evidence: Iterable[dict[str, Any]], reviewed_facts: Iterable[dict[str, Any]], company_id: str
) -> dict[str, list[dict[str, Any]]]:
    sources: dict[str, dict[str, Any]] = {}
    duplicate_ids: set[str] = set()
    for row in evidence:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        if (
            row.get("company_id") != company_id
            or row.get("evidence_type") == "offline_source_capture"
            or not valid_http_url(row.get("source_url"))
            or not isinstance(row.get("claim_supported"), str)
            or not row["claim_supported"].strip()
            or not valid_utc_timestamp(row.get("date_accessed"))
            or contains_sensitive_data(row.get("source_title"))
            or contains_sensitive_data(row.get("claim_supported"))
        ):
            continue
        if row["id"] in sources:
            duplicate_ids.add(row["id"])
        else:
            sources[row["id"]] = row
    for duplicate_id in duplicate_ids:
        sources.pop(duplicate_id, None)
    index: dict[str, list[dict[str, Any]]] = {}
    for item in reviewed_facts:
        if not isinstance(item, dict):
            continue
        fact = item.get("fact")
        source = sources.get(item.get("evidence_id"))
        if fact not in FACTS or source is None or item.get("reviewed") is not True:
            continue
        if item.get("entity_id") not in (None, company_id, source.get("project_id")):
            continue
        index.setdefault(fact, []).append({
            "evidence_id": source["id"],
            "source_url": source["source_url"],
            "claim_supported": source["claim_supported"],
            "accessed_at": source["date_accessed"],
            "entity_id": item.get("entity_id") or company_id,
            "value": item.get("value"),
            "verified": False,
            "reviewed_asserted": True,
            "assessment_basis": "caller-supplied Boolean; reviewer identity is unauthenticated",
            "current": item.get("current") is True,
            "value_type": item.get("value_type"),
            "currency": item.get("currency"),
            "original_amount": item.get("original_amount"),
            "original_currency": item.get("original_currency"),
            "exchange_rate": item.get("exchange_rate"),
            "exchange_rate_date": item.get("exchange_rate_date"),
        })
    return index


def fact_state(
    fact: str,
    expected: Any,
    attestations: dict[str, list[dict[str, Any]]],
    *,
    entity_id: str | None = None,
    current: bool = False,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    matched = [
        item for item in attestations.get(fact, [])
        if item.get("reviewed_asserted") is True
        and (entity_id is None or item.get("entity_id") == entity_id)
        and (not current or item.get("current") is True)
    ]
    if not matched or expected is None:
        return UNKNOWN, [], []
    values = {json.dumps(item.get("value"), sort_keys=True) for item in matched}
    if len(values) > 1:
        return UNKNOWN, matched, [f"Conflicting reviewed evidence for {fact}."]
    if matched[0].get("value") != expected:
        return UNKNOWN, matched, [f"Reviewed evidence for {fact} does not match the stored fact."]
    return SATISFIED, matched, []
