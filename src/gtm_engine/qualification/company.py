"""Evaluate mandatory company-level identity and development facts."""

from __future__ import annotations

from typing import Any

from .evidence import SATISFIED, UNKNOWN, VIOLATED, make_rule


def evaluate_company_rules(facts: dict[str, list[dict[str, Any]]], company_id: str) -> tuple[dict[str, dict[str, Any]], list[str], list[str]]:
    missing: list[str] = []
    conflicts: list[str] = []

    company_facts = {
        key: [item for item in items if item.get("entity_id") == company_id]
        for key, items in facts.items()
    }

    us_values = [item.get("value") for item in company_facts.get("us_business_presence", []) if item.get("reviewed_asserted")]
    us_refs = company_facts.get("us_business_presence", [])
    if not us_values:
        us = make_rule(UNKNOWN, "Verified US business presence is not established.")
        missing.append("Verified US business presence")
    elif any(type(value) is not bool for value in us_values):
        us = make_rule(UNKNOWN, "Reviewed evidence does not provide a verified US-presence decision.", us_refs)
        missing.append("Verified US business presence")
    elif len(set(us_values)) > 1:
        us = make_rule(UNKNOWN, "Reviewed evidence conflicts about company business presence.", us_refs)
        conflicts.append("Conflicting evidence about company business presence.")
    elif us_values[0] is True:
        us = make_rule(SATISFIED, "Caller-asserted US presence appears supported; authenticated human review is still required.", us_refs)
    else:
        us = make_rule(VIOLATED, "Caller-asserted evidence indicates non-US presence; authenticated human review is still required.", us_refs)

    entity_values = [item.get("value") for item in company_facts.get("eligible_prospect_entity", []) if item.get("reviewed_asserted")]
    entity_refs = company_facts.get("eligible_prospect_entity", [])
    if not entity_values:
        entity = make_rule(UNKNOWN, "Prospect legal-entity eligibility is not established.")
        missing.append("Prospect legal-entity type (parent company, subsidiary, or joint venture)")
    elif len({str(value).casefold() for value in entity_values}) > 1:
        entity = make_rule(UNKNOWN, "Reviewed evidence conflicts about the prospect legal entity.", entity_refs)
        conflicts.append("Conflicting evidence about prospect legal-entity type.")
    elif str(entity_values[0]).casefold() in {"subsidiary", "joint venture", "non-developer"}:
        entity = make_rule(VIOLATED, "Caller-asserted entity type is excluded by the authoritative ICP; human verification is required.", entity_refs)
    elif str(entity_values[0]).casefold() in {"eligible", "independent developer", "parent company"}:
        entity = make_rule(SATISFIED, "Caller-asserted eligible prospect entity; authenticated human verification is required.", entity_refs)
    else:
        entity = make_rule(UNKNOWN, "Reviewed evidence does not establish eligible prospect-entity status.", entity_refs)
        missing.append("Prospect legal-entity eligibility")

    direct_values = [item.get("value") for item in company_facts.get("direct_development_involvement", []) if item.get("reviewed_asserted")]
    direct_refs = company_facts.get("direct_development_involvement", [])
    normalized_direct = {str(value).casefold() for value in direct_values}
    if not direct_values:
        direct = make_rule(UNKNOWN, "Direct company development involvement is not verified.")
        missing.append("Evidence that the company directly develops or redevelops real estate")
    elif len(normalized_direct) > 1:
        direct = make_rule(UNKNOWN, "Reviewed evidence conflicts about direct development involvement.", direct_refs)
        conflicts.append("Conflicting evidence about direct development involvement.")
    elif normalized_direct & {"passive", "none", "non-developer"}:
        direct = make_rule(VIOLATED, "Caller-asserted evidence indicates no direct development involvement; human verification is required.", direct_refs)
    elif normalized_direct & {"direct", "developer", "redeveloper"}:
        direct = make_rule(SATISFIED, "Caller-asserted direct development involvement; authenticated human verification is required.", direct_refs)
    else:
        direct = make_rule(UNKNOWN, "Evidence does not establish direct development involvement.", direct_refs)
        missing.append("Evidence that the company directly develops or redevelops real estate")

    return {
        "us_business_presence": us,
        "eligible_prospect_entity": entity,
        "direct_development_involvement": direct,
    }, missing, conflicts
