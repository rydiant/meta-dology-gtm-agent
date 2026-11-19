"""Offline execution boundaries for the first three GTM workflow stages.

This module accepts validated evidence inputs, calls the existing stage
services itself, and persists their results. It has no provider, adapter,
StageOutput, reviewer, or authorization injection point.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..discovery.pilot import PilotEvidence, PilotRecord, build_pilot_report, persist_pilot_report
from ..qualification.engine import evaluate_company
from ..qualification.rules import load_rules
from ..research.models import ProjectResearchInput
from ..research.persistence import persist_reviewed_projects
from ..research.service import research_projects
from ..research.validation import contains_sensitive_data
from .coordinator import REPOSITORY_ROOT, STAGE_DEPENDENCIES, STAGE_ORDER, make_workflow_request
from .models import ExecutionMode, StageId, TargetGeography
from .persistence import (
    WorkflowPersistenceError,
    _canonical_json,
    _connect_existing,
    _database_file,
    _snapshot_ids,
    _configuration_snapshot,
    _load_locked,
    _snapshot_fingerprint,
    _utc_now,
    _validate_workflow_id,
    get_workflow_status,
)

_SUPPORTED_STAGES = {
    StageId.COMPANY_DISCOVERY,
    StageId.PROJECT_RESEARCH,
    StageId.ICP_QUALIFICATION,
}
_SERVICE_NAMES = {
    StageId.COMPANY_DISCOVERY: "company_discovery_pilot",
    StageId.PROJECT_RESEARCH: "project_research",
    StageId.ICP_QUALIFICATION: "provisional_icp_qualification",
}


class _OfflineRecordsProvider:
    """Local request-scoped input adapter; never performs I/O or retries."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def search_projects(self, request: ProjectResearchInput) -> list[dict[str, Any]]:
        return list(self._rows[:request.target_count])


def _current_request(orchestration: sqlite3.Row) -> dict[str, Any]:
    request_json = json.loads(orchestration["request_json"])
    request = make_workflow_request(
        geography=request_json["geography"],
        target_company_count=request_json["target_company_count"],
        icp_config=request_json["icp_config"],
        execution_mode=ExecutionMode(request_json["execution_mode"]),
        project_types=tuple(request_json["project_types"]),
    )
    config_path, rules_fingerprint = _configuration_snapshot(request)
    if config_path != orchestration["rules_config_path"] or rules_fingerprint != orchestration["rules_fingerprint"]:
        raise WorkflowPersistenceError("stale_configuration", "ICP rules changed after the plan was created; stage execution requires a new plan.")
    return request_json


def _claim_stage(database_path: str | Path, workflow_id: str, stage_id: StageId, supplied_company_ids: set[str]) -> dict[str, Any]:
    if stage_id not in _SUPPORTED_STAGES:
        raise WorkflowPersistenceError("stage_not_supported", "Only Company Discovery, Project Research, and provisional ICP evaluation are enabled offline.")
    connection = _connect_existing(database_path)
    try:
        # A reader can see the committed claim while the worker holds its write lock.
        busy = connection.execute("SELECT workflow_status FROM workflow_runs WHERE id=?", (workflow_id,)).fetchone()
        if busy and busy[0] == "Processing":
            raise WorkflowPersistenceError("workflow_not_executable", "An existing claim requires completion or reconciliation.")
        connection.execute("BEGIN IMMEDIATE")
        run, orchestration, stages = _load_locked(connection, workflow_id)
        if orchestration["cancellation_requested"]:
            raise WorkflowPersistenceError("cancellation_requested", "Cancelled workflows cannot claim or execute another stage.")
        if run["workflow_status"] != "Pending":
            raise WorkflowPersistenceError("workflow_not_executable", "Workflow is not in a claimable Pending state.")
        request_json = _current_request(orchestration)
        stage_index = STAGE_ORDER.index(stage_id)
        stage = stages[stage_index]
        for dependency in STAGE_DEPENDENCIES[stage_id]:
            dep = next(row for row in stages if row["stage_id"] == dependency.value)
            receipt = connection.execute(
                "SELECT 1 FROM workflow_stage_execution_receipts WHERE workflow_run_id=? AND stage_id=? AND outcome_status='Completed'",
                (workflow_id, dependency.value),
            ).fetchone()
            if dep["stage_status"] != "Completed" or receipt is None:
                raise WorkflowPersistenceError("stage_dependency_not_completed", "The required upstream stage has no completed service receipt.")
        if stage["stage_status"] != "Pending":
            raise WorkflowPersistenceError("stage_not_claimable", "Stage is already claimed, completed, cancelled, or awaiting review.")
        if supplied_company_ids:
            known = {row["id"] for row in _discovered_companies(connection, workflow_id)}
            if supplied_company_ids - known:
                raise WorkflowPersistenceError("invalid_stage_inputs", "Inputs reference a company outside this workflow.")
        now = _utc_now()
        connection.execute(
            "UPDATE workflow_stage_checkpoints SET stage_status='Processing', attempt_count=attempt_count+1, started_at=?, updated_at=? WHERE workflow_run_id=? AND stage_id=?",
            (now, now, workflow_id, stage_id.value),
        )
        connection.execute(
            "UPDATE workflow_runs SET workflow_status='Processing', current_step=?, attempt_count=attempt_count+1, updated_at=?, completed_at=NULL, last_error=NULL WHERE id=?",
            (stage_id.value, now, workflow_id),
        )
        connection.execute("UPDATE workflow_orchestration SET updated_at=? WHERE workflow_run_id=?", (now, workflow_id))
        connection.commit()
        return request_json
    except WorkflowPersistenceError:
        connection.rollback()
        raise
    except sqlite3.IntegrityError as error:
        connection.rollback()
        raise WorkflowPersistenceError("stage_claim_conflict", "A database constraint rejected the stage claim.") from error
    except sqlite3.OperationalError as error:
        connection.rollback()
        if (getattr(error, "sqlite_errorcode", 0) & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        raise WorkflowPersistenceError("database_busy", "Could not atomically claim the workflow stage.") from error
    finally:
        connection.close()


@dataclass
class _ServiceResult:
    status: str
    details: dict[str, Any]
    company_ids: list[str]
    record_ids: list[str]
    evidence_ids: list[str]


def _make_receipt(connection, workflow_id, stage_id, result):
    service_name = _SERVICE_NAMES[stage_id]
    outcome_status = result.status
    company_ids, record_ids, evidence_ids = result.company_ids, result.record_ids, result.evidence_ids
    separate_pilot_evidence = connection.execute("PRAGMA user_version").fetchone()[0] >= 11
    snapshot_project_ids, snapshot_evidence_ids = _snapshot_ids(
        connection, stage_id.value, company_ids, qualification_inputs_only=True,
        exclude_pilot_captures=separate_pilot_evidence,
    )
    snapshot_fingerprint = _snapshot_fingerprint(
        connection, company_ids, snapshot_project_ids, snapshot_evidence_ids, qualification_inputs_only=True,
    )
    outcome = {
        **result.details,
        "source_trust": "caller_supplied_offline",
        "source_urls_fetched": False,
        "snapshot_scope": "workflow_inputs" if separate_pilot_evidence else "qualification_inputs",
        "stage_id": stage_id.value,
        "service_name": service_name,
        "record_ids": record_ids,
        "evidence_ids": evidence_ids,
        "snapshot_company_ids": company_ids,
        "snapshot_project_ids": snapshot_project_ids,
        "snapshot_evidence_ids": snapshot_evidence_ids,
        "snapshot_fingerprint": snapshot_fingerprint,
    }
    now = _utc_now()
    return (workflow_id, stage_id.value, outcome_status, service_name, _canonical_json(outcome),
               _canonical_json(record_ids), _canonical_json(evidence_ids), _canonical_json(company_ids),
               _canonical_json(snapshot_project_ids), _canonical_json(snapshot_evidence_ids), snapshot_fingerprint, now)


def _record_result(connection, workflow_id, stage_id, orchestration, result, receipt):
    outcome_status = result.status
    snapshot_fingerprint, now = receipt[-2:]
    connection.execute(
        """INSERT INTO workflow_stage_execution_receipts(
             workflow_run_id,stage_id,outcome_status,service_name,outcome_json,record_ids_json,
             evidence_ids_json,snapshot_company_ids_json,snapshot_project_ids_json,
             snapshot_evidence_ids_json,snapshot_fingerprint,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        receipt,
    )
    checkpoint = {
        "kind": "service_result", "plan_fingerprint": orchestration["plan_fingerprint"],
        "dependencies": [item.value for item in STAGE_DEPENDENCIES[stage_id]],
        "execution_performed": True, "outcome_status": outcome_status,
        "snapshot_fingerprint": snapshot_fingerprint,
    }
    error_json = None if outcome_status == "Completed" else _canonical_json({
        "code": result.details.get("code", "evidence_requires_review"),
        "message": result.details.get("message", "Stage output is incomplete and requires review."),
        "stages": [stage_id.value],
    })
    connection.execute(
        "UPDATE workflow_stage_checkpoints SET stage_status=?, checkpoint_json=?, error_json=?, completed_at=?, updated_at=? WHERE workflow_run_id=? AND stage_id=?",
        (outcome_status, _canonical_json(checkpoint), error_json,
         now if outcome_status == "Completed" else None, now, workflow_id, stage_id.value),
    )
    next_pending = STAGE_ORDER[STAGE_ORDER.index(stage_id) + 1].value
    workflow_status = "Pending" if outcome_status == "Completed" and stage_id != StageId.ICP_QUALIFICATION else "Needs Review"
    connection.execute(
        "UPDATE workflow_runs SET workflow_status=?, current_step=?, updated_at=?, completed_at=NULL, last_error=? WHERE id=?",
        (workflow_status, next_pending if outcome_status == "Completed" else stage_id.value,
         now, None if outcome_status == "Completed" else error_json, workflow_id),
    )
    connection.execute("UPDATE workflow_orchestration SET updated_at=? WHERE workflow_run_id=?", (now, workflow_id))


def execute_workflow_stage(
    database_path: str | Path,
    workflow_id: str,
    stage_id: StageId,
    *,
    discovery_records: Iterable[PilotRecord] | None = None,
    project_records_by_company: Mapping[str, list[dict[str, Any]]] | None = None,
    qualification_facts_by_company: Mapping[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run one supported offline stage; service outputs are never caller supplied.

    Research bundles are supplied data, not provider calls. Their claimed URLs,
    access times and review markers are validated by the existing services; no
    network request is made and no source is represented as independently fetched.
    """
    workflow_id = _validate_workflow_id(workflow_id)
    if not isinstance(stage_id, StageId):
        raise WorkflowPersistenceError("invalid_stage_id", "A defined workflow stage ID is required.")
    if stage_id not in _SUPPORTED_STAGES:
        from .downstream import _reject_execution

        _reject_execution(database_path, workflow_id, stage_id)
    supplied_company_ids = set()
    if stage_id == StageId.COMPANY_DISCOVERY:
        if discovery_records is None or project_records_by_company is not None or qualification_facts_by_company is not None:
            raise WorkflowPersistenceError("invalid_stage_inputs", "Company Discovery requires only source-linked discovery records.")
        records = list(discovery_records)
        if any(not isinstance(item, PilotRecord) for item in records):
            raise WorkflowPersistenceError("invalid_stage_inputs", "Discovery inputs must use the validated PilotRecord contract.")
        for record in records:
            values = (record.company_name, record.company_website, record.company_location, record.notes)
            if any(contains_sensitive_data(value) for value in values):
                raise WorkflowPersistenceError("sensitive_stage_input", "Discovery input contains credential or personal contact data.")
            for evidence in record.evidence:
                if not isinstance(evidence, PilotEvidence) or any(
                    contains_sensitive_data(value) for value in (evidence.source_url, evidence.supports, evidence.evidence_type, evidence.accessed_at)
                ):
                    raise WorkflowPersistenceError("sensitive_stage_input", "Discovery evidence is malformed or contains credential/personal contact data.")
    elif stage_id == StageId.PROJECT_RESEARCH:
        if not isinstance(project_records_by_company, Mapping) or discovery_records is not None or qualification_facts_by_company is not None:
            raise WorkflowPersistenceError("invalid_stage_inputs", "Project Research requires a company-scoped mapping of source-linked research records.")
        records_by_company = dict(project_records_by_company)
        supplied_company_ids = set(records_by_company)
        if any(not isinstance(key, str) or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
               for key, rows in records_by_company.items()):
            raise WorkflowPersistenceError("invalid_stage_inputs", "Project research inputs must map company IDs to lists of records.")
    else:
        if not isinstance(qualification_facts_by_company, Mapping) or discovery_records is not None or project_records_by_company is not None:
            raise WorkflowPersistenceError("invalid_stage_inputs", "ICP evaluation requires company-scoped reviewed-fact proposals only.")
        facts_by_company = dict(qualification_facts_by_company)
        supplied_company_ids = set(facts_by_company)
        if any(not isinstance(key, str) or not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
               for key, rows in facts_by_company.items()):
            raise WorkflowPersistenceError("invalid_stage_inputs", "Qualification fact proposals must map company IDs to lists of objects.")

    database_path = _database_file(database_path)
    request = _claim_stage(database_path, workflow_id, stage_id, supplied_company_ids)
    with closing(_connect_existing(database_path)) as connection:
        try:
            # The claim survives interruption. Everything produced by the service shares this commit.
            connection.execute("BEGIN IMMEDIATE")
            run, orchestration, stages = _load_locked(connection, workflow_id)
            if orchestration["cancellation_requested"]:
                raise WorkflowPersistenceError("cancellation_requested", "Workflow was stopped before dispatch.")
            if (run["workflow_status"] != "Processing" or run["current_step"] != stage_id.value
                    or stages[STAGE_ORDER.index(stage_id)]["stage_status"] != "Processing"):
                raise WorkflowPersistenceError("stage_claim_lost", "Stage requires reconciliation.")
            _current_request(orchestration)
            if stage_id == StageId.COMPANY_DISCOVERY:
                result = _discover(connection, database_path, request, records)
            else:
                companies = _discovered_companies(connection, workflow_id)
                if stage_id == StageId.PROJECT_RESEARCH:
                    result = _research(connection, database_path, request, companies, records_by_company)
                else:
                    result = _qualify(connection, database_path, request, companies, facts_by_company)
            _current_request(orchestration)
            receipt = _make_receipt(connection, workflow_id, stage_id, result)
            connection.create_function("gtm_receipt_matches", len(receipt), lambda *values: int(values == receipt))
            _record_result(connection, workflow_id, stage_id, orchestration, result, receipt)
            _load_locked(connection, workflow_id)
            connection.commit()
        except WorkflowPersistenceError:
            raise
        except Exception:
            raise WorkflowPersistenceError("stage_execution_interrupted",
                                          "Offline stage did not finalize. Inspect its durable claim before continuing.") from None
        # Closing rolls back any uncommitted work, including on process interruption.
    return get_workflow_status(database_path, workflow_id)


def _within_geography(location, geography):
    if geography == "United States":
        return True
    if not isinstance(location, str):
        return False
    for part in re.split(r"[,;]", location):
        label = re.sub(r"\s+\d{5}(?:-\d{4})?$", "", part.strip())
        try:
            if TargetGeography(label).value == geography:
                return True
        except ValueError:
            continue
    return False


def _discover(connection, path, request, records):
    prior = [dict(row) for row in connection.execute("SELECT company_name,company_website FROM companies")]
    scoped = [replace(row, reviewed=False) if not _within_geography(row.company_location, request["geography"])
              or row.reviewed is not True else row for row in records]
    report = build_pilot_report(scoped, target_count=request["target_company_count"],
                                project_types=request["project_types"], prior_candidates=prior)
    saved = persist_pilot_report(report, path, _transaction=connection)["records"]
    ids = [row["company_id"] for row in saved]
    _, evidence_ids = _snapshot_ids(connection, StageId.COMPANY_DISCOVERY.value, ids)
    complete = (bool(report.candidates) and not report.needs_review and not report.unsupported_or_out_of_scope
                and len(ids) == len(report.candidates) and all(row["verified"] for row in saved))
    return _ServiceResult("Completed" if complete else "Needs Review",
                          {"candidate_count": len(report.candidates), "review_count": len(report.needs_review),
                           "unsupported_count": len(report.unsupported_or_out_of_scope), "notes": report.notes,
                           "code": "discovery_complete" if complete else "discovery_inputs_require_review",
                           "message": "Discovery rows saved." if complete else "Discovery inputs require review.",
                           "duplicate_count": len(report.rejected_duplicates), "saved_count": len(ids)},
                          ids, ids, evidence_ids)


def _discovered_companies(connection, workflow_id):
    return [dict(row) for row in connection.execute(
        """SELECT c.* FROM workflow_stage_execution_receipts r, json_each(r.record_ids_json) ids
           JOIN companies c ON c.id=ids.value WHERE r.workflow_run_id=?
           AND r.stage_id='company_discovery' AND r.outcome_status='Completed' ORDER BY ids.key""", (workflow_id,)
    )]


def _research(connection, path, request, companies, by_company):
    ids = [row["id"] for row in companies]
    project_ids, evidence_ids, error_codes = [], [], []
    review_count = duplicate_count = 0
    for company in companies:
        rows = by_company.get(company["id"], [])
        scoped = [row for row in rows if row.get("reviewed") is True
                  and _within_geography(row.get("project_location"), request["geography"])]
        review_count += len(rows) - len(scoped)
        research_request = ProjectResearchInput(company_id=company["id"], company_name=company["company_name"],
                                               company_website=company["company_website"],
                                               project_types=tuple(request["project_types"]), target_count=max(1, len(scoped)))
        keys = [(r["project_name"], r["project_location"]) for r in scoped
                if isinstance(r.get("project_name"), str) and isinstance(r.get("project_location"), str)]
        report = research_projects(research_request, _OfflineRecordsProvider(scoped), db_path=path, reviewed_project_keys=keys)
        review_count += len(report.needs_review)
        duplicate_count += len(report.duplicates)
        error_codes.extend(error["code"] for error in report.errors)
        verified = [row for row in report.projects if row.research_status == "verified"]
        review_count += len(report.projects) - len(verified)
        if not verified:
            if len(scoped) == len(rows) and not (report.needs_review or report.projects or report.errors):
                review_count += 1
            continue
        saved = persist_reviewed_projects(replace(report, projects=verified), db_path=path, _transaction=connection)["records"]
        if len(saved) != len(verified) or not all(row["read_back"] for row in saved):
            raise WorkflowPersistenceError("stage_readback_failed", "Project persistence could not be confirmed.")
        for row in saved:
            project_ids.append(row["project_id"])
            evidence_ids.extend(item[0] for item in connection.execute(
                "SELECT id FROM source_evidence WHERE project_id=? ORDER BY id", (row["project_id"],)))
    complete = bool(project_ids) and not review_count and not error_codes
    return _ServiceResult("Completed" if complete else "Needs Review",
                          {"project_count": len(project_ids), "saved_count": len(project_ids),
                           "review_count": review_count, "duplicate_count": duplicate_count, "error_codes": error_codes,
                           "errors": [{"code": code, "message": "Research service reported an input error."}
                                      for code in error_codes],
                           "code": "project_research_complete" if complete else "project_research_requires_review",
                           "message": "Reviewed projects saved." if complete else "Project research requires review."},
                          ids, project_ids, evidence_ids)


def _qualify(connection, path, request, companies, by_company):
    ids = [row["id"] for row in companies]
    rules = load_rules(REPOSITORY_ROOT / request["icp_config"])
    results, evidence_ids = [], set()
    for company_id in ids:
        assessment = evaluate_company(company_id, db_path=str(path), reviewed_facts=by_company.get(company_id, []), rules=rules)
        evidence_ids.update(assessment["evidence_ids"])
        results.append({key: assessment[key] for key in (
            "company_id", "qualification_status", "provisional_rule_outcome", "assessment_trust",
            "missing_information", "conflicting_information", "evidence_ids", "rules_version",
            "rules_fingerprint", "input_fingerprint", "qualifying_project_ids", "evidence_urls")})
    complete = bool(results) and all(r["provisional_rule_outcome"] in {"Qualified", "Disqualified"} for r in results)
    return _ServiceResult("Completed" if complete else "Needs Review",
                          {"company_count": len(ids), "qualification_status": "Needs Review",
                           "eligible_for_contact_discovery": False, "final_qualification_persisted": False, "results": results,
                           "code": "provisional_qualification_complete" if complete else "qualification_evidence_requires_review",
                           "message": "Human approval required." if complete else "Qualification evidence requires review."},
                          ids, ids, sorted(evidence_ids))
