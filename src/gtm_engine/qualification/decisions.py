"""Resolve company-level outcomes without interpreting missing evidence as failure."""

from __future__ import annotations

from typing import Any

from .evidence import SATISFIED, VIOLATED


def decide_qualification(company_rules: dict[str, dict[str, Any]], project_results: list[dict[str, Any]]) -> tuple[str, list[str]]:
    company_violation = any(rule["state"] == VIOLATED for rule in company_rules.values())
    company_satisfied = all(rule["state"] == SATISFIED for rule in company_rules.values())
    qualifying = [
        item["project_id"] for item in project_results
        if all(rule["state"] == SATISFIED for rule in item["rule_results"].values())
    ]
    if company_violation:
        return "Disqualified", qualifying
    if company_satisfied and qualifying:
        return "Qualified", qualifying
    return "Needs Review", qualifying
