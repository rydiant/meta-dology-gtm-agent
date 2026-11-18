"""Build the scoped qualification packet from current offline captures."""

from __future__ import annotations

import json
from decimal import Decimal

from ..evidence_capture import _assess_evidence, _entities
from .company import evaluate_company_rules
from .decisions import decide_qualification
from .engine import rules_fingerprint
from .project import canonical_stage, evaluate_project_rules
from .review import _fingerprint, StaleReviewRequest


def _check_workflow(connection, workflow_id, company_id, project_ids, rule_digest):
    from ..workflow.execution import _current_request
    from ..workflow.persistence import _load_locked, WorkflowPersistenceError

    try:
        _, orchestration, _ = _load_locked(connection, workflow_id)
        _current_request(orchestration)
    except (WorkflowPersistenceError, ValueError, TypeError, KeyError) as error:
        raise StaleReviewRequest("Workflow checkpoints are unavailable or stale.") from error
    receipt = connection.execute(
        """SELECT snapshot_company_ids_json, snapshot_project_ids_json, snapshot_fingerprint, outcome_json
           FROM workflow_stage_execution_receipts
           WHERE workflow_run_id=? AND stage_id='icp_qualification'""",
        (workflow_id,),
    ).fetchone()
    if (orchestration["cancellation_requested"] or receipt is None
            or company_id not in json.loads(receipt["snapshot_company_ids_json"])
            or not set(project_ids) <= set(json.loads(receipt["snapshot_project_ids_json"]))
            or not any(item.get("company_id") == company_id and item.get("rules_fingerprint") == rule_digest
                       for item in json.loads(receipt["outcome_json"]).get("results", []))):
        raise StaleReviewRequest("Workflow scope or rules do not match this review.")
    return {"id": workflow_id, "plan": orchestration["plan_fingerprint"], "receipt": receipt["snapshot_fingerprint"]}


def _attest(facts, fact, value, entity_id, **metadata):
    facts.setdefault(fact, []).append({
        "value": value, "entity_id": entity_id, "reviewed_asserted": True, **metadata,
    })


def _project_result(connection, company_id, project_id, revisions, company_facts, rules):
    _, project = _entities(connection, company_id, project_id)
    facts = {}
    for row in revisions:
        claim = row["content"]["project"]
        role = " ".join((claim["developer_relationship"] or "").casefold().split())
        if role in {"direct", "direct developer", "developer", "redeveloper", "direct redeveloper"}:
            _attest(company_facts, "direct_development_involvement", "direct", company_id)
            _attest(facts, "direct_development_involvement", "direct", project_id)
            _attest(facts, "project_developer_identity", True, project_id)
        if claim["stage"] and claim["stage_status_as_of"]:
            stage = canonical_stage(claim["stage"])
            _attest(facts, "project_stage", stage, project_id, current=True)
            project["project_stage"] = project["project_stage"] or stage
        if claim["status"] and claim["stage_status_as_of"]:
            _attest(facts, "project_current_status", claim["status"].strip().casefold() == "active", project_id, current=True)
        value = claim["documented_value"]
        if value and value["currency"] == "USD":
            exact = Decimal(value["amount"])
            amount = int(exact) if exact == exact.to_integral_value() else float(exact)
            if Decimal(str(amount)) == exact:
                _attest(facts, "project_total_development_value_usd", amount, project_id,
                        currency="USD", value_type=value["basis"])
    result, _, _ = evaluate_project_rules(project, facts, rules)
    return {"project_id": project_id, "rule_results": result}


def build_packet(connection, company_id, project_ids, workflow_id, rules):
    """Hash the exact selected 1A scopes. Completeness and ICP fit convey no trust."""
    company = _assess_evidence(connection, company_id, None)
    projects = [_assess_evidence(connection, company_id, project_id) for project_id in project_ids]
    scopes = []
    for scope_id, assessment in zip((None, *project_ids), (company, *projects), strict=True):
        scopes.append({
            "project_id": scope_id,
            "snapshot": assessment["snapshot_fingerprint"], "issues": assessment["issues"],
            "revisions": [{"id": row["evidence_id"], "fingerprint": row["content_fingerprint"]}
                          for row in assessment["revisions"]],
        })
    company_facts = {}
    for row in company["revisions"]:
        content = row["content"]
        for field in ("us_business_presence", "eligible_prospect_entity"):
            value = content[field]
            if value is not None:
                if field == "eligible_prospect_entity":
                    value = "eligible" if value else "non-developer"
                _attest(company_facts, field, value, company_id)
    results = [_project_result(connection, company_id, project_id, assessment["revisions"], company_facts, rules)
               for project_id, assessment in zip(project_ids, projects, strict=True)]
    company_rules, _, _ = evaluate_company_rules(company_facts, company_id)
    outcome, qualifying = decide_qualification(company_rules, results)
    if any(scope["issues"] for scope in scopes):
        outcome, qualifying = "Needs Review", []
    rule_digest = rules_fingerprint(rules)
    workflow = _check_workflow(connection, workflow_id, company_id, project_ids, rule_digest) if workflow_id else None
    return {
        "version": 1, "company_id": company_id, "project_ids": project_ids, "scopes": scopes,
        "evidence_fingerprint": _fingerprint({"company_id": company_id, "scopes": scopes}),
        "rules_version": rules["rules_version"], "rules_fingerprint": rule_digest, "workflow": workflow,
        "company_rules": {name: result["state"] for name, result in company_rules.items()},
        "project_rules": {entry["project_id"]: {name: result["state"] for name, result in entry["rule_results"].items()}
                          for entry in results},
        "proposed_outcome": outcome, "qualifying_project_ids": qualifying if outcome == "Qualified" else [],
    }
