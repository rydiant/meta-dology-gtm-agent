"""Orchestrate deterministic qualification of a stored company record."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Iterable

from .company import evaluate_company_rules
from .decisions import decide_qualification
from .evidence import index_reviewed_facts
from .explanation import collect_evidence
from .project import evaluate_project_rules
from .rules import load_rules, validate_rules

OUTCOMES = {"Qualified", "Disqualified", "Needs Review"}


def rules_fingerprint(rules: dict[str, Any]) -> str:
    canonical = json.dumps(rules, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def input_fingerprint(company: dict[str, Any], projects: Iterable[dict[str, Any]], evidence: Iterable[dict[str, Any]]) -> str:
    """Bind a decision to the exact stored facts and evidence reviewed."""
    company_fields = ("id", "company_name", "company_website", "company_location", "business_classification")
    project_fields = (
        "id", "company_id", "project_name", "project_type", "project_location", "project_stage",
        "project_value_usd", "project_status", "development_involvement",
    )
    evidence_fields = (
        "id", "company_id", "project_id", "source_url", "source_title", "claim_supported", "evidence_type", "date_accessed",
    )
    snapshot = {
        "company": {key: company.get(key) for key in company_fields},
        "projects": [{key: row.get(key) for key in project_fields} for row in sorted(projects, key=lambda item: str(item.get("id")))],
        "evidence": [{key: row.get(key) for key in evidence_fields} for row in sorted(evidence, key=lambda item: str(item.get("id")))],
    }
    canonical = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _timestamp(value: str | datetime | None) -> str:
    current = value or datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(current.replace("Z", "+00:00")) if isinstance(current, str) else current
    if parsed.tzinfo is None:
        raise ValueError("evaluated_at must include a timezone.")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def evaluate_qualification(
    company: dict[str, Any],
    projects: Iterable[dict[str, Any]],
    evidence: Iterable[dict[str, Any]],
    reviewed_facts: Iterable[dict[str, Any]],
    *,
    rules: dict[str, Any] | None = None,
    evaluated_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Evaluate caller-supplied structured facts tied to saved source records.

    Raw prose, including AI-generated summaries, is never evaluated as a fact.
    Caller review flags are untrusted and cannot finalize a decision.
    """
    if not isinstance(company, dict) or not isinstance(company.get("id"), str) or not isinstance(company.get("company_name"), str) or not company["company_name"].strip():
        raise ValueError("A stored company record with id and company_name is required.")
    rules = validate_rules(rules) if rules is not None else load_rules()
    try:
        evidence, projects, reviewed_facts = list(evidence), list(projects), list(reviewed_facts)
    except TypeError as error:
        raise ValueError("Evidence, projects, and reviewed facts must be iterable records.") from error
    if any(not isinstance(item, dict) for item in evidence + projects + reviewed_facts):
        raise ValueError("Evidence, projects, and reviewed facts must contain object records.")
    facts = index_reviewed_facts(evidence, reviewed_facts, company["id"])

    company_rules, missing, conflicting = evaluate_company_rules(facts, company["id"])
    project_results: list[dict[str, Any]] = []
    for project in projects:
        project_id = project.get("id")
        if project.get("company_id") != company["id"] or not isinstance(project_id, str):
            continue
        rule_results, project_missing, project_conflicts = evaluate_project_rules(project, facts, rules)
        project_results.append({
            "project_id": project_id,
            "project_name": project.get("project_name"),
            "rule_results": rule_results,
        })
        missing.extend(project_missing)
        conflicting.extend(project_conflicts)
    if not project_results or not any(
        all(result["state"] == "satisfied" for result in item["rule_results"].values())
        for item in project_results
    ):
        missing.append("At least one documented relevant project meeting all hard requirements")

    rule_results = {**company_rules, "projects": project_results}
    proposed_status, qualifying_project_ids = decide_qualification(company_rules, project_results)
    if any(row.get("company_id") == company["id"] and row.get("evidence_type") == "offline_source_capture"
           for row in evidence):
        # Captures need their own trusted review. Legacy assertions cannot promote
        # a company whose evaluation now includes pending capture revisions.
        proposed_status, qualifying_project_ids = "Needs Review", []
        missing.append("Current source captures require independent verification before determining a qualification outcome.")
    status = "Needs Review"
    missing.append("Authenticated human review and run-specific authorization are not implemented; caller assertions cannot finalize this outcome.")
    evidence_ids, evidence_urls = collect_evidence(rule_results)
    return {
        "company_id": company["id"],
        "company_name": company["company_name"],
        "qualification_status": status,
        "provisional_rule_outcome": proposed_status,
        "qualification_reason": (
            f"Provisional rule assessment: {proposed_status}. Final status remains Needs Review because "
            "caller-supplied review flags are unauthenticated and cannot authorize qualification."
        ),
        "rule_results": rule_results,
        "qualifying_project_ids": qualifying_project_ids,
        "evidence_ids": evidence_ids,
        "evidence_urls": evidence_urls,
        "missing_information": sorted(set(missing)),
        "conflicting_information": sorted(set(conflicting)),
        "evaluated_at": _timestamp(evaluated_at),
        "rules_version": rules["rules_version"],
        "rules_fingerprint": rules_fingerprint(rules),
        "input_fingerprint": input_fingerprint(company, projects, evidence),
        "eligible_for_contact_discovery": False,
        "assessment_trust": "untrusted_caller_assertions",
    }


def evaluate_company(
    company_id: str,
    *,
    db_path: str,
    reviewed_facts: Iterable[dict[str, Any]] = (),
    rules: dict[str, Any] | None = None,
    evaluated_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Read one company and its saved evidence without changing any data."""
    from ..database import connect_database

    with connect_database(db_path) as connection:
        row = connection.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if row is None:
            raise ValueError("Company not found.")
        company = dict(row)
        projects = [dict(item) for item in connection.execute("SELECT * FROM projects WHERE company_id = ? ORDER BY id", (company_id,))]
        evidence = [dict(item) for item in connection.execute("SELECT * FROM source_evidence WHERE company_id = ? ORDER BY id", (company_id,))]
    return evaluate_qualification(company, projects, evidence, reviewed_facts, rules=rules, evaluated_at=evaluated_at)
