"""Load versioned rules while enforcing business-context invariants."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_RULES_PATH = Path(__file__).resolve().parents[3] / "config" / "qualification-rules.json"
REQUIRED_STAGES = {"planning", "pre-development", "redevelopment", "construction"}
REQUIRED_EXCLUSIONS = {"subsidiary", "joint venture"}
REQUIRED_VALUE_TYPES = {"development_cost", "total_development_cost", "total_project_cost"}
MINIMUM_VALUE_USD = 5_000_000


def validate_rules(rules: dict[str, Any]) -> dict[str, Any]:
    """Reject configuration that weakens or silently changes approved ICP rules."""
    if not isinstance(rules, dict):
        raise ValueError("Qualification rules must be a JSON object.")
    if set(rules) != {
        "rules_version", "geography", "minimum_project_value_usd", "qualifying_value_types",
        "eligible_current_project_stages", "excluded_prospect_entity_types", "employee_count_preference",
    }:
        raise ValueError("Qualification configuration has missing or unexpected fields.")
    if not isinstance(rules.get("rules_version"), str) or not rules["rules_version"].strip():
        raise ValueError("rules_version is required.")
    geography = rules.get("geography")
    if not isinstance(geography, dict) or set(geography) != {"qualifying_company_presence", "all_us_states_eligible"} or geography.get("qualifying_company_presence") != "United States":
        raise ValueError("Rules must require a verified United States business presence.")
    if geography.get("all_us_states_eligible") is not True:
        raise ValueError("All US states must remain eligible.")
    if rules.get("minimum_project_value_usd") != MINIMUM_VALUE_USD:
        raise ValueError("The authoritative project value threshold is USD 5,000,000.")
    value_types = rules.get("qualifying_value_types")
    if not isinstance(value_types, list) or any(not isinstance(item, str) for item in value_types) or set(value_types) != REQUIRED_VALUE_TYPES:
        raise ValueError("Qualifying value types must match the existing project-research evidence policy.")
    stages = rules.get("eligible_current_project_stages")
    if not isinstance(stages, list) or any(not isinstance(item, str) for item in stages) or {item.casefold() for item in stages} != REQUIRED_STAGES:
        raise ValueError("Eligible stages must match docs/business-context.md exactly.")
    exclusions = rules.get("excluded_prospect_entity_types")
    if not isinstance(exclusions, list) or any(not isinstance(item, str) for item in exclusions) or {item.casefold() for item in exclusions} != REQUIRED_EXCLUSIONS:
        raise ValueError("Subsidiaries and joint ventures must remain excluded prospect entities.")
    preference = rules.get("employee_count_preference")
    if (
        not isinstance(preference, dict)
        or set(preference) != {"minimum", "maximum", "is_hard_requirement"}
        or preference.get("minimum") != 20
        or preference.get("maximum") != 100
        or preference.get("is_hard_requirement") is not False
    ):
        raise ValueError("Employee count 20–100 must remain a non-mandatory preference.")
    return rules


def load_rules(path: str | Path | None = None) -> dict[str, Any]:
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    try:
        rules = json.loads(rules_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Could not load qualification rules: {rules_path}") from error
    return validate_rules(rules)
