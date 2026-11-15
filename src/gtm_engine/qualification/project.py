"""Evaluate all hard project requirements for one and the same project."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import Any

from .evidence import SATISFIED, UNKNOWN, VIOLATED, fact_state, make_rule


def canonical_stage(value: Any) -> str:
    text = " ".join(str(value or "").casefold().replace("_", " ").split())
    return {"under construction": "construction", "predevelopment": "pre-development", "pre development": "pre-development"}.get(text, text)


def value_signature(item: dict[str, Any]) -> str:
    amount = item.get("value")
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        try:
            amount = format(Decimal(str(amount)).normalize(), "f")
        except InvalidOperation:
            pass
    return json.dumps(
        [amount, item.get("currency"), item.get("value_type"), item.get("original_amount"),
         item.get("original_currency"), item.get("exchange_rate"), item.get("exchange_rate_date")],
        sort_keys=True,
    )


def evaluate_project_rules(
    project: dict[str, Any], facts: dict[str, list[dict[str, Any]]], rules: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], list[str], list[str]]:
    project_id = project["id"]
    missing: list[str] = []
    conflicts: list[str] = []

    def p_rule(fact: str, expected: Any, description: str) -> dict[str, Any]:
        state, refs, problems = fact_state(fact, expected, facts, entity_id=project_id)
        if state == UNKNOWN:
            missing.append(f"{project.get('project_name') or project_id}: {description}")
        conflicts.extend(problems)
        return make_rule(state, f"Provisional caller assertion: {description}; authenticated human verification is required." if state != UNKNOWN else f"Not established: {description}.", refs)

    if not isinstance(project.get("project_name"), str) or not project["project_name"].strip():
        identity = make_rule(UNKNOWN, "A named, documented project identity is not established.")
        missing.append(f"{project_id}: named project identity")
    else:
        identity = p_rule("project_developer_identity", True, "Developer identity matches the prospect")

    stage = project.get("project_stage")
    stage_facts = [item for item in facts.get("project_stage", []) if item.get("entity_id") == project_id and item.get("current")]
    if stage_facts and len({canonical_stage(item.get("value")) for item in stage_facts}) > 1:
        current_stage = make_rule(UNKNOWN, "Current project stage evidence conflicts.", stage_facts)
        conflicts.append(f"{project.get('project_name')}: conflicting current stages.")
    elif stage_facts and stage and canonical_stage(stage_facts[0].get("value")) == canonical_stage(stage):
        if canonical_stage(stage) in {canonical_stage(item) for item in rules["eligible_current_project_stages"]}:
            current_stage = make_rule(SATISFIED, "Caller-asserted current eligible project stage; authenticated human verification is required.", stage_facts)
        else:
            current_stage = make_rule(VIOLATED, "Caller-asserted current project stage is outside the eligible stages; authenticated human verification is required.", stage_facts)
    else:
        current_stage = make_rule(UNKNOWN, "Current eligible project stage is not established.")
        missing.append(f"{project.get('project_name')}: verified current project stage")

    status_facts = [item for item in facts.get("project_current_status", []) if item.get("entity_id") == project_id and item.get("current")]
    if not status_facts:
        current_status = make_rule(UNKNOWN, "Current active project status is not established.")
        missing.append(f"{project.get('project_name')}: verified current active status")
    elif len({str(item.get("value")).casefold() for item in status_facts}) > 1:
        current_status = make_rule(UNKNOWN, "Current project status evidence conflicts.", status_facts)
        conflicts.append(f"{project.get('project_name')}: conflicting current statuses.")
    elif status_facts[0].get("value") is True:
        current_status = make_rule(SATISFIED, "Caller-asserted current active status; authenticated human verification is required.", status_facts)
    elif status_facts[0].get("value") is False:
        current_status = make_rule(VIOLATED, "Caller-asserted inactive status; authenticated human verification is required.", status_facts)
    else:
        current_status = make_rule(UNKNOWN, "Current project status is not established.", status_facts)
        missing.append(f"{project.get('project_name')}: verified current active status")

    value_facts = [item for item in facts.get("project_total_development_value_usd", []) if item.get("entity_id") == project_id]
    if not value_facts:
        project_value = make_rule(UNKNOWN, "Documented qualifying project value is missing.")
        missing.append(f"{project.get('project_name')}: documented development or total project cost in USD")
    elif len({value_signature(item) for item in value_facts}) > 1:
        project_value = make_rule(UNKNOWN, "Reviewed project value evidence conflicts.", value_facts)
        conflicts.append(f"{project.get('project_name')}: conflicting project values.")
    else:
        item = value_facts[0]
        amount = item.get("value")
        converted = item.get("original_currency") not in (None, "USD")
        conversion_supported = (
            not converted
            or (
                isinstance(item.get("original_amount"), (int, float))
                and not isinstance(item.get("original_amount"), bool)
                and isinstance(item.get("exchange_rate"), (int, float))
                and not isinstance(item.get("exchange_rate"), bool)
                and item.get("exchange_rate") > 0
                and isinstance(item.get("exchange_rate_date"), str)
                and bool(item["exchange_rate_date"].strip())
            )
        )
        if item.get("value_type") not in rules["qualifying_value_types"] or item.get("currency") != "USD" or isinstance(amount, bool) or not isinstance(amount, (int, float)) or not conversion_supported:
            project_value = make_rule(UNKNOWN, "Reported amount does not establish an allowed development or total project cost in USD.", value_facts)
            missing.append(f"{project.get('project_name')}: qualifying value type, currency, and conversion provenance")
        elif project.get("project_value_usd") is not None and project["project_value_usd"] != amount:
            project_value = make_rule(UNKNOWN, "Stored project value conflicts with caller-asserted source value.", value_facts)
            conflicts.append(f"{project.get('project_name')}: stored and reviewed project values differ.")
        elif amount < rules["minimum_project_value_usd"]:
            project_value = make_rule(VIOLATED, "Caller-asserted documented project value is below USD 5,000,000; human verification is required.", value_facts)
        else:
            project_value = make_rule(SATISFIED, "Caller-asserted documented project value meets USD 5,000,000 minimum; human verification is required.", value_facts)

    direct_role = p_rule("direct_development_involvement", "direct", "Direct development role on this project")
    result = {
        "developer_identity": identity,
        "current_project_stage": current_stage,
        "current_project_status": current_status,
        "qualifying_project_value": project_value,
        "direct_development_involvement": direct_role,
    }
    return result, missing, conflicts
