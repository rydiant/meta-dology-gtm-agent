"""Build consistent explanations and evidence lists for qualification results."""

from __future__ import annotations

from typing import Any


def collect_evidence(rule_results: dict[str, Any]) -> tuple[list[str], list[str]]:
    refs: list[dict[str, Any]] = []
    for value in rule_results.values():
        if isinstance(value, dict) and "evidence" in value:
            refs.extend(value.get("evidence", []))
        elif isinstance(value, list):
            for project in value:
                for rule in project.get("rule_results", {}).values():
                    refs.extend(rule.get("evidence", []))
    unique = {item["evidence_id"]: item for item in refs if item.get("evidence_id")}
    return sorted(unique), sorted({item["source_url"] for item in unique.values()})
