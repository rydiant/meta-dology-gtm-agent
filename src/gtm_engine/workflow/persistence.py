"""Durable, fail-closed storage for non-executing workflow plans.

This module persists plans and operational checkpoints only. It intentionally
has no API for writing Completed stages or supplying StageOutput objects.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..database import SCHEMA_VERSION, validate_schema_guards
from ..qualification.rules import load_rules
from .coordinator import REPOSITORY_ROOT, STAGE_DEPENDENCIES, STAGE_ORDER, make_workflow_request
from .models import ExecutionMode, StageId, WorkflowRequest, sanitize_message

_MIN_WORKFLOW_SCHEMA_VERSION = 8


class WorkflowPersistenceError(RuntimeError):
    """A safe workflow persistence or recovery operation could not proceed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _validate_workflow_id(workflow_id: str) -> str:
    try:
        normalized = str(uuid.UUID(workflow_id))
    except (TypeError, ValueError, AttributeError) as error:
        raise WorkflowPersistenceError("invalid_workflow_id", "Workflow ID must be a UUID.") from error
    if normalized != workflow_id.casefold():
        raise WorkflowPersistenceError("invalid_workflow_id", "Workflow ID must use canonical UUID form.")
    return normalized


def _database_file(path: str | Path) -> Path:
    candidate = Path(path).expanduser()
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise WorkflowPersistenceError("database_unavailable", "The specified workflow database does not exist.") from error
    if not resolved.is_file():
        raise WorkflowPersistenceError("database_unavailable", "The specified workflow database is not a file.")
    pilot_path = (REPOSITORY_ROOT / "data" / "company_discovery_pilot.db").resolve()
    if resolved == pilot_path or (pilot_path.exists() and resolved.samefile(pilot_path)):
        raise WorkflowPersistenceError("protected_database", "Workflow persistence is prohibited on the populated pilot database.")
    return resolved


def _connect_existing(path: str | Path) -> sqlite3.Connection:
    resolved = _database_file(path)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(resolved.as_uri() + "?mode=rw", uri=True, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if not _MIN_WORKFLOW_SCHEMA_VERSION <= version <= SCHEMA_VERSION:
            connection.close()
            raise WorkflowPersistenceError(
                "schema_version_mismatch",
                f"Workflow persistence requires a supported schema at v{_MIN_WORKFLOW_SCHEMA_VERSION} or later. Migrations are separate.",
            )
        if connection.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name='workflow_stage_receipt_writer'").fetchone() is None:
            raise WorkflowPersistenceError("schema_version_mismatch", "This database lacks the reviewed v7 receipt guard.")
        try:
            validate_schema_guards(connection, version)
        except RuntimeError as error:
            raise WorkflowPersistenceError("schema_version_mismatch", str(error)) from error
        return connection
    except WorkflowPersistenceError:
        if connection is not None:
            connection.close()
        raise
    except sqlite3.Error as error:
        if connection is not None:
            connection.close()
        code = "database_busy" if "locked" in str(error).casefold() or "busy" in str(error).casefold() else "database_unavailable"
        raise WorkflowPersistenceError(code, "Could not safely open the workflow database.") from error


def _request_data(request: WorkflowRequest) -> dict[str, Any]:
    return {
        "geography": request.geography.value,
        "target_company_count": request.target_company_count,
        "icp_config": request.icp_config.path,
        "execution_mode": request.execution_mode.value,
        "project_types": list(request.project_types),
    }


def _configuration_snapshot(
    request: WorkflowRequest,
    repository_root: str | Path | None = None,
) -> tuple[str, str]:
    repository_root = Path(repository_root or REPOSITORY_ROOT).resolve()
    if request.execution_mode != ExecutionMode.OFFLINE_DRY_RUN:
        raise WorkflowPersistenceError(
            "execution_mode_not_supported",
            "Only offline dry-run plans can be persisted; stage execution is disabled.",
        )
    try:
        config_path = request.icp_config.resolve(repository_root)
        load_rules(config_path)
        digest = hashlib.sha256(config_path.read_bytes()).hexdigest()
    except (OSError, ValueError, AttributeError) as error:
        raise WorkflowPersistenceError(
            "invalid_icp_configuration",
            "The approved ICP configuration could not be validated.",
        ) from error
    return config_path.relative_to(repository_root).as_posix(), digest


def _plan_fingerprint(request_data: dict[str, Any], rules_fingerprint: str) -> str:
    body = {"request": request_data, "rules_fingerprint": rules_fingerprint,
            "stage_order": [stage.value for stage in STAGE_ORDER]}
    return hashlib.sha256(_canonical_json(body).encode("utf-8")).hexdigest()


def _safe_error(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) - {"code", "message", "stages"}:
            raise ValueError("invalid error shape")
        code = value.get("code")
        message = value.get("message")
        stages = value.get("stages", [])
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", code):
            raise ValueError("invalid error code")
        if not isinstance(message, str) or not isinstance(stages, list):
            raise ValueError("invalid error details")
        if any(item not in {stage.value for stage in STAGE_ORDER} for item in stages):
            raise ValueError("invalid stage reference")
        return {"code": code, "message": sanitize_message(message), **({"stages": stages} if stages else {})}
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise WorkflowPersistenceError("corrupt_checkpoint", "Stored workflow error metadata is invalid.") from error


def persist_workflow_plan(
    database_path: str | Path,
    request: WorkflowRequest,
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Persist an explicitly requested offline plan and nine Pending stages."""
    if not isinstance(request, WorkflowRequest):
        raise WorkflowPersistenceError("invalid_request", "A validated WorkflowRequest is required.")
    if idempotency_key is not None and (
        not isinstance(idempotency_key, str)
        or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key)
    ):
        raise WorkflowPersistenceError("invalid_idempotency_key", "Idempotency key format is invalid.")

    rules_path, rules_fingerprint = _configuration_snapshot(request)
    request_data = _request_data(request)
    request_json = _canonical_json(request_data)
    plan_fingerprint = _plan_fingerprint(request_data, rules_fingerprint)
    connection = _connect_existing(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        if idempotency_key:
            existing = connection.execute(
                """SELECT o.workflow_run_id, o.request_json, o.rules_fingerprint, o.plan_fingerprint
                   FROM workflow_orchestration o WHERE o.idempotency_key = ?""",
                (idempotency_key,),
            ).fetchone()
            if existing:
                if (existing["request_json"] != request_json
                        or existing["rules_fingerprint"] != rules_fingerprint
                        or existing["plan_fingerprint"] != plan_fingerprint):
                    raise WorkflowPersistenceError(
                        "idempotency_conflict",
                        "This idempotency key is already bound to a different workflow request.",
                    )
                connection.commit()
                return get_workflow_status(database_path, existing["workflow_run_id"])

        workflow_id = str(uuid.uuid4())
        now = _utc_now()
        connection.execute(
            """INSERT INTO workflow_runs
               (id, workflow_name, company_id, current_step, workflow_status, attempt_count,
                started_at, updated_at, completed_at, last_error, checkpoint_json)
               VALUES (?, 'gtm_orchestrator', NULL, NULL, 'Pending', 0, ?, ?, NULL, NULL, '{}')""",
            (workflow_id, now, now),
        )
        connection.execute(
            """INSERT INTO workflow_orchestration
               (workflow_run_id, request_json, rules_config_path, rules_fingerprint,
                plan_fingerprint, execution_mode, idempotency_key, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'offline_dry_run', ?, ?, ?)""",
            (workflow_id, request_json, rules_path, rules_fingerprint, plan_fingerprint,
             idempotency_key, now, now),
        )
        plan_checkpoint = {
            "format_version": 1,
            "kind": "persisted_plan",
            "workflow_id": workflow_id,
            "request": request_data,
            "rules_config_path": rules_path,
            "rules_fingerprint": rules_fingerprint,
            "plan_fingerprint": plan_fingerprint,
            "execution_mode": ExecutionMode.OFFLINE_DRY_RUN.value,
            "cancellation_requested": False,
            "resume_attempts": 0,
        }
        connection.execute(
            "UPDATE workflow_runs SET checkpoint_json = ? WHERE id = ?",
            (_canonical_json(plan_checkpoint), workflow_id),
        )
        for order, stage_id in enumerate(STAGE_ORDER):
            stage_checkpoint = {
                "kind": "planned_input",
                "plan_fingerprint": plan_fingerprint,
                "dependencies": [stage.value for stage in STAGE_DEPENDENCIES[stage_id]],
                "execution_performed": False,
            }
            connection.execute(
                """INSERT INTO workflow_stage_checkpoints
                   (workflow_run_id, stage_id, stage_order, stage_status, attempt_count,
                    started_at, updated_at, completed_at, checkpoint_json, error_json)
                   VALUES (?, ?, ?, 'Pending', 0, NULL, ?, NULL, ?, NULL)""",
                (workflow_id, stage_id.value, order, now, _canonical_json(stage_checkpoint)),
            )
        connection.commit()
        return get_workflow_status(database_path, workflow_id)
    except WorkflowPersistenceError:
        connection.rollback()
        raise
    except sqlite3.IntegrityError as error:
        connection.rollback()
        raise WorkflowPersistenceError("workflow_integrity_error", "The workflow plan violated a database integrity constraint.") from error
    except sqlite3.OperationalError as error:
        connection.rollback()
        code = "database_busy" if "locked" in str(error).casefold() or "busy" in str(error).casefold() else "database_operation_failed"
        raise WorkflowPersistenceError(code, "The workflow database operation could not be completed safely.") from error
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _snapshot_ids(connection, stage_id, company_ids, *, qualification_inputs_only=False, exclude_pilot_captures=False):
    """Discovery owns company-level sources. Later stages also depend on project membership."""
    ids = _canonical_json(company_ids)
    scope = "company_id IN (SELECT value FROM json_each(?))"
    if stage_id == StageId.COMPANY_DISCOVERY.value:
        projects = []
        scope += " AND project_id IS NULL"
    else:
        projects = [row[0] for row in connection.execute(f"SELECT id FROM projects WHERE {scope} ORDER BY id", (ids,))]
    if qualification_inputs_only:
        scope += " AND contact_id IS NULL"
    if exclude_pilot_captures:
        scope += " AND evidence_type <> 'offline_source_capture'"
    evidence = [row[0] for row in connection.execute(f"SELECT id FROM source_evidence WHERE {scope} ORDER BY id", (ids,))]
    return projects, evidence


def _snapshot_fingerprint(
    connection: sqlite3.Connection,
    company_ids: list[str],
    project_ids: list[str],
    evidence_ids: list[str],
    *,
    qualification_inputs_only: bool = False,
) -> str:
    """Fingerprint exact persisted company/project/evidence rows for a receipt."""
    groups: list[tuple[str, list[str]]] = [
        ("companies", company_ids), ("projects", project_ids), ("source_evidence", evidence_ids),
    ]
    snapshot: dict[str, list[dict[str, Any]]] = {}
    for table, ids in groups:
        if not isinstance(ids, list) or any(not isinstance(item, str) or not item for item in ids):
            raise WorkflowPersistenceError("invalid_stage_receipt", "Stage receipt references are invalid.")
        if len(set(ids)) != len(ids):
            raise WorkflowPersistenceError("invalid_stage_receipt", "Stage receipt references contain duplicates.")
        rows: list[dict[str, Any]] = []
        for record_id in sorted(ids):
            row = connection.execute(f"SELECT * FROM {table} WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                raise WorkflowPersistenceError("stale_stage_snapshot", "A stage result record is no longer available.")
            record = dict(row)
            if qualification_inputs_only and table == "companies":
                # Later review writes its decision fields and timestamp independently.
                for field in ("qualification_status", "qualification_reason", "updated_at"):
                    del record[field]
            rows.append(record)
        snapshot[table] = rows
    companies = set(company_ids)
    projects = {row["id"]: row for row in snapshot["projects"]}
    if any(row["company_id"] not in companies for row in projects.values()):
        raise WorkflowPersistenceError("invalid_stage_receipt", "A project receipt crosses the company boundary.")
    if any(row["company_id"] not in companies or (row["project_id"] and row["project_id"] not in projects)
           for row in snapshot["source_evidence"]):
        raise WorkflowPersistenceError("invalid_stage_receipt", "Evidence receipt references do not match the company/project snapshot.")
    return hashlib.sha256(_canonical_json(snapshot).encode("utf-8")).hexdigest()


def _load_locked(connection: sqlite3.Connection, workflow_id: str, *, check_sources: bool = True) -> tuple[sqlite3.Row, sqlite3.Row, list[sqlite3.Row]]:
    run = connection.execute("SELECT * FROM workflow_runs WHERE id = ?", (workflow_id,)).fetchone()
    orchestration = connection.execute(
        "SELECT * FROM workflow_orchestration WHERE workflow_run_id = ?", (workflow_id,)
    ).fetchone()
    if run is None or orchestration is None:
        raise WorkflowPersistenceError("workflow_not_found", "No persisted workflow exists for this ID.")
    if (run["workflow_name"] != "gtm_orchestrator" or run["company_id"] is not None
            or run["workflow_status"] not in {"Pending", "Processing", "Needs Review", "Failed"}
            or run["completed_at"] is not None):
        raise WorkflowPersistenceError("corrupt_checkpoint", "Stored workflow run identity or state is invalid.")
    stages = connection.execute(
        "SELECT * FROM workflow_stage_checkpoints WHERE workflow_run_id = ? ORDER BY stage_order",
        (workflow_id,),
    ).fetchall()
    receipts = {
        row["stage_id"]: row for row in connection.execute(
            "SELECT * FROM workflow_stage_execution_receipts WHERE workflow_run_id = ?",
            (workflow_id,),
        ).fetchall()
    }
    if [row["stage_id"] for row in stages] != [stage.value for stage in STAGE_ORDER]:
        raise WorkflowPersistenceError("corrupt_checkpoint", "Workflow stage checkpoint list is incomplete or out of order.")
    try:
        plan = json.loads(run["checkpoint_json"])
        request_data = json.loads(orchestration["request_json"])
        if (not isinstance(plan, dict) or plan.get("workflow_id") != workflow_id
                or plan.get("plan_fingerprint") != orchestration["plan_fingerprint"]
                or not isinstance(request_data, dict)
                or orchestration["plan_fingerprint"] != _plan_fingerprint(request_data, orchestration["rules_fingerprint"])
                or plan.get("request") != request_data
                or plan.get("rules_fingerprint") != orchestration["rules_fingerprint"]
                or plan.get("rules_config_path") != orchestration["rules_config_path"]
                or plan.get("execution_mode") != orchestration["execution_mode"]
                or plan.get("format_version") != 1
                or plan.get("cancellation_requested") is not bool(orchestration["cancellation_requested"])
                or plan.get("resume_attempts") != orchestration["resume_attempts"]):
            raise ValueError("inconsistent plan metadata")
        for order, row in enumerate(stages):
            checkpoint = json.loads(row["checkpoint_json"])
            expected_dependencies = [item.value for item in STAGE_DEPENDENCIES[STAGE_ORDER[order]]]
            if (not isinstance(checkpoint, dict)
                    or row["stage_order"] != order):
                raise ValueError("invalid stage checkpoint")
            if checkpoint.get("kind") in {"planned_input", "validated_plan_input"}:
                if (checkpoint.get("plan_fingerprint") != orchestration["plan_fingerprint"]
                        or checkpoint.get("execution_performed") is not False
                        or checkpoint.get("dependencies") != expected_dependencies
                        or row["stage_status"] not in {"Pending", "Processing", "Needs Review", "Failed"}
                        or row["stage_id"] in receipts):
                    raise ValueError("invalid plan checkpoint")
            elif checkpoint.get("kind") == "service_result":
                receipt = receipts.get(row["stage_id"])
                if (receipt is None or checkpoint.get("plan_fingerprint") != orchestration["plan_fingerprint"]
                        or checkpoint.get("execution_performed") is not True
                        or checkpoint.get("dependencies") != expected_dependencies
                        or checkpoint.get("snapshot_fingerprint") != receipt["snapshot_fingerprint"]
                        or checkpoint.get("outcome_status") != receipt["outcome_status"]
                        or row["stage_status"] != receipt["outcome_status"]):
                    raise ValueError("service result does not match its immutable receipt")
                outcome = json.loads(receipt["outcome_json"])
                if not isinstance(outcome, dict) or outcome.get("snapshot_scope") not in {
                    None, "qualification_inputs", "workflow_inputs",
                }:
                    raise ValueError("invalid snapshot scope")
                qualification_inputs_only = outcome.get("snapshot_scope") is not None
                record_ids = json.loads(receipt["record_ids_json"])
                evidence_ids = json.loads(receipt["evidence_ids_json"])
                company_ids = json.loads(receipt["snapshot_company_ids_json"])
                project_ids = json.loads(receipt["snapshot_project_ids_json"])
                snapshot_evidence_ids = json.loads(receipt["snapshot_evidence_ids_json"])
                if check_sources and (project_ids, snapshot_evidence_ids) != _snapshot_ids(
                    connection, row["stage_id"], company_ids, qualification_inputs_only=qualification_inputs_only,
                    exclude_pilot_captures=outcome.get("snapshot_scope") == "workflow_inputs",
                ):
                    raise ValueError("snapshot membership changed")
                if not set(evidence_ids).issubset(snapshot_evidence_ids):
                    raise ValueError("result evidence missing")
                if row["stage_id"] == "project_research":
                    if not set(record_ids).issubset(project_ids):
                        raise ValueError("result project missing")
                elif record_ids != company_ids:
                    raise ValueError("result company mismatch")
                current_snapshot = _snapshot_fingerprint(
                    connection, company_ids, project_ids, snapshot_evidence_ids,
                    qualification_inputs_only=qualification_inputs_only,
                ) if check_sources else receipt["snapshot_fingerprint"]
                if (not isinstance(outcome, dict) or outcome.get("stage_id") != row["stage_id"]
                        or outcome.get("service_name") != receipt["service_name"]
                        or outcome.get("record_ids") != record_ids
                        or outcome.get("evidence_ids") != evidence_ids
                        or outcome.get("snapshot_fingerprint") != receipt["snapshot_fingerprint"]
                        or outcome.get("snapshot_company_ids") != company_ids
                        or outcome.get("snapshot_project_ids") != project_ids
                        or outcome.get("snapshot_evidence_ids") != snapshot_evidence_ids
                        or current_snapshot != receipt["snapshot_fingerprint"]
                        or (receipt["outcome_status"] == "Completed" and (not record_ids or not evidence_ids))):
                    raise ValueError("invalid service receipt payload")
            else:
                raise ValueError("unknown checkpoint kind")
            _safe_error(row["error_json"])
        _safe_error(orchestration["error_json"])
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise WorkflowPersistenceError("corrupt_checkpoint", "Stored workflow checkpoint metadata is invalid.") from error
    return run, orchestration, stages


def get_workflow_status(database_path: str | Path, workflow_id: str) -> dict[str, Any]:
    normalized_id = _validate_workflow_id(workflow_id)
    connection = _connect_existing(database_path)
    try:
        # Read the run, control row, and stages from one SQLite snapshot so a
        # concurrent resume/stop cannot make individually valid rows appear
        # inconsistent between SELECT statements.
        connection.execute("BEGIN")
        run, orchestration, stages = _load_locked(connection, normalized_id)
        plan = json.loads(run["checkpoint_json"])
        effective_status = "Cancelled" if orchestration["cancellation_requested"] else run["workflow_status"]
        result = {
            "workflow_id": normalized_id,
            "state": effective_status,
            "stored_state": run["workflow_status"],
            "workflow_name": run["workflow_name"],
            "company_id": run["company_id"],
            "persisted": True,
            "execution_performed": bool(connection.execute(
                "SELECT 1 FROM workflow_stage_execution_receipts WHERE workflow_run_id = ? LIMIT 1",
                (normalized_id,),
            ).fetchone()),
            "request": json.loads(orchestration["request_json"]),
            "rules_config_path": orchestration["rules_config_path"],
            "rules_fingerprint": orchestration["rules_fingerprint"],
            "plan_fingerprint": orchestration["plan_fingerprint"],
            "cancellation_requested": bool(orchestration["cancellation_requested"]),
            "resume_attempts": orchestration["resume_attempts"],
            "created_at": orchestration["created_at"],
            "updated_at": orchestration["updated_at"],
            "last_resume_at": orchestration["last_resume_at"],
            "error": _safe_error(orchestration["error_json"]),
            "safe_checkpoint_kind": plan.get("kind"),
            "stages": [
                {"stage_id": row["stage_id"], "stage_order": row["stage_order"],
                 "state": row["stage_status"], "attempt_count": row["attempt_count"],
                 "started_at": row["started_at"], "updated_at": row["updated_at"],
                 "completed_at": row["completed_at"],
                 "checkpoint": json.loads(row["checkpoint_json"]),
                 "error": _safe_error(row["error_json"])}
                for row in stages
            ],
            "stage_receipts": [
                {"stage_id": row["stage_id"], "outcome_status": row["outcome_status"],
                 "service_name": row["service_name"], "record_ids": json.loads(row["record_ids_json"]),
                 "evidence_ids": json.loads(row["evidence_ids_json"]),
                 "snapshot_fingerprint": row["snapshot_fingerprint"],
                 "outcome": json.loads(row["outcome_json"]), "created_at": row["created_at"]}
                for row in connection.execute(
                    "SELECT * FROM workflow_stage_execution_receipts WHERE workflow_run_id = ? ORDER BY rowid",
                    (normalized_id,),
                ).fetchall()
            ],
        }
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 11:
            result["pilot_handoff_checkpoints"] = [dict(row) for row in connection.execute(
                """SELECT id, company_id, approval_id, status, attempt_count, reason,
                          created_at, claimed_at, dispatch_started_at, completed_at
                   FROM pilot_handoffs WHERE workflow_run_id=? ORDER BY company_id""",
                (normalized_id,),
            )]
        connection.commit()
        return result
    except sqlite3.Error as error:
        raise WorkflowPersistenceError("database_read_failed", "Could not safely read workflow status.") from error
    finally:
        connection.close()


def save_safe_checkpoint(database_path: str | Path, workflow_id: str, stage_id: StageId) -> dict[str, Any]:
    """Record plan validation metadata; caller data and outputs are not accepted."""
    normalized_id = _validate_workflow_id(workflow_id)
    if not isinstance(stage_id, StageId):
        raise WorkflowPersistenceError("invalid_stage_id", "A defined workflow stage ID is required.")
    connection = _connect_existing(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        run, orchestration, stages = _load_locked(connection, normalized_id)
        stage = next(row for row in stages if row["stage_id"] == stage_id.value)
        if orchestration["cancellation_requested"]:
            raise WorkflowPersistenceError("cancellation_requested", "No checkpoint may be saved after cancellation.")
        if stage["stage_status"] != "Pending":
            raise WorkflowPersistenceError("unsafe_checkpoint_state", "Only an unstarted Pending stage can receive a safe plan checkpoint.")
        now = _utc_now()
        checkpoint = {"kind": "validated_plan_input", "plan_fingerprint": orchestration["plan_fingerprint"],
                      "dependencies": [item.value for item in STAGE_DEPENDENCIES[stage_id]],
                      "execution_performed": False, "saved_at": now}
        connection.execute(
            "UPDATE workflow_stage_checkpoints SET checkpoint_json = ?, updated_at = ? WHERE workflow_run_id = ? AND stage_id = ?",
            (_canonical_json(checkpoint), now, normalized_id, stage_id.value),
        )
        connection.execute("UPDATE workflow_orchestration SET updated_at = ? WHERE workflow_run_id = ?", (now, normalized_id))
        connection.execute("UPDATE workflow_runs SET updated_at = ? WHERE id = ?", (now, normalized_id))
        connection.commit()
    except WorkflowPersistenceError:
        connection.rollback()
        raise
    except sqlite3.OperationalError as error:
        connection.rollback()
        code = "database_busy" if "locked" in str(error).casefold() or "busy" in str(error).casefold() else "database_operation_failed"
        raise WorkflowPersistenceError(code, "The workflow checkpoint could not be saved safely.") from error
    finally:
        connection.close()
    return get_workflow_status(database_path, normalized_id)


def resume_workflow(database_path: str | Path, workflow_id: str) -> dict[str, Any]:
    """Validate recovery state without executing unsupported stages."""
    normalized_id = _validate_workflow_id(workflow_id)
    connection = _connect_existing(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        run, orchestration, stages = _load_locked(connection, normalized_id)
        if orchestration["cancellation_requested"]:
            connection.commit()
            result = get_workflow_status(database_path, normalized_id)
            result["resume"] = {"resumed": False, "code": "cancellation_requested",
                                "message": "Cancelled workflows cannot resume."}
            return result

        if run["workflow_status"] in {"Needs Review", "Failed", "Completed"}:
            result = get_workflow_status(database_path, normalized_id)
            result["resume"] = {
                "resumed": False,
                "code": "workflow_not_resumable",
                "message": "This workflow is terminal or requires manual review; it cannot be resumed automatically.",
            }
            connection.commit()
            return result

        try:
            request_data = json.loads(orchestration["request_json"])
            request = make_workflow_request(
                geography=request_data["geography"],
                target_company_count=request_data["target_company_count"],
                icp_config=request_data["icp_config"],
                execution_mode=ExecutionMode(request_data["execution_mode"]),
                project_types=tuple(request_data["project_types"]),
            )
            rules_path, current_rules_fingerprint = _configuration_snapshot(request)
            config_current = (
                rules_path == orchestration["rules_config_path"]
                and current_rules_fingerprint == orchestration["rules_fingerprint"]
            )
        except (KeyError, TypeError, ValueError, WorkflowPersistenceError):
            config_current = False
        if not config_current:
            error = {"code": "stale_configuration", "message": "ICP configuration changed or is no longer valid; resume requires review."}
            now = _utc_now()
            connection.execute(
                "UPDATE workflow_orchestration SET error_json = ?, updated_at = ? WHERE workflow_run_id = ?",
                (_canonical_json(error), now, normalized_id),
            )
            connection.execute(
                "UPDATE workflow_runs SET workflow_status = 'Needs Review', last_error = ?, updated_at = ? WHERE id = ?",
                (error["message"], now, normalized_id),
            )
            connection.commit()
            result = get_workflow_status(database_path, normalized_id)
            result["resume"] = {"resumed": False, **error}
            return result

        processing = [row["stage_id"] for row in stages if row["stage_status"] == "Processing"]
        completed = [row["stage_id"] for row in stages if row["stage_status"] == "Completed"]
        untrusted_completed = [stage_id for stage_id in completed if not connection.execute(
            "SELECT 1 FROM workflow_stage_execution_receipts WHERE workflow_run_id = ? AND stage_id = ? AND outcome_status = 'Completed'",
            (normalized_id, stage_id),
        ).fetchone()]
        review_or_failed = [row["stage_id"] for row in stages if row["stage_status"] in {"Needs Review", "Failed"}]
        if processing or untrusted_completed or review_or_failed:
            code = (
                "interrupted_processing_requires_reconciliation" if processing
                else "untrusted_completion_checkpoint" if untrusted_completed
                else "stage_requires_review"
            )
            message = ("An interrupted Processing stage needs explicit side-effect reconciliation; it was not retried."
                       if processing else
                       "A Completed checkpoint has no trusted execution receipt and cannot authorize resume." if untrusted_completed
                       else "A Failed or Needs Review stage requires manual review before any resume.")
            error = {"code": code, "message": message, "stages": processing or untrusted_completed or review_or_failed}
            now = _utc_now()
            connection.execute(
                "UPDATE workflow_orchestration SET error_json = ?, updated_at = ? WHERE workflow_run_id = ?",
                (_canonical_json(error), now, normalized_id),
            )
            connection.execute(
                "UPDATE workflow_runs SET workflow_status = 'Needs Review', last_error = ?, updated_at = ? WHERE id = ?",
                (message, now, normalized_id),
            )
            connection.commit()
            result = get_workflow_status(database_path, normalized_id)
            result["resume"] = {"resumed": False, **error}
            return result

        now = _utc_now()
        plan = json.loads(run["checkpoint_json"])
        next_resume_attempts = orchestration["resume_attempts"] + 1
        plan["resume_attempts"] = next_resume_attempts
        connection.execute(
            """UPDATE workflow_orchestration
               SET resume_attempts = resume_attempts + 1, last_resume_at = ?, updated_at = ?
               WHERE workflow_run_id = ?""",
            (now, now, normalized_id),
        )
        connection.execute(
            "UPDATE workflow_runs SET checkpoint_json = ?, updated_at = ? WHERE id = ?",
            (_canonical_json(plan), now, normalized_id),
        )
        connection.commit()
        result = get_workflow_status(database_path, normalized_id)
        result["resume"] = {
            "resumed": False,
            "code": "unsupported_resume_operation",
            "message": "The checkpoint is valid, but the next stage requires an explicit offline input bundle; no stage was re-run.",
        }
        return result
    except WorkflowPersistenceError:
        connection.rollback()
        raise
    except sqlite3.OperationalError as error:
        connection.rollback()
        code = "database_busy" if "locked" in str(error).casefold() or "busy" in str(error).casefold() else "database_operation_failed"
        raise WorkflowPersistenceError(code, "The workflow could not be resumed safely.") from error
    finally:
        connection.close()


def request_workflow_stop(database_path: str | Path, workflow_id: str) -> dict[str, Any]:
    """Set an idempotent cooperative stop flag without mutating stage results."""
    normalized_id = _validate_workflow_id(workflow_id)
    connection = _connect_existing(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        run, orchestration, _stages = _load_locked(connection, normalized_id, check_sources=False)
        if run["workflow_status"] == "Completed":
            raise WorkflowPersistenceError("workflow_terminal", "A completed workflow cannot be stopped or changed.")
        if orchestration["cancellation_requested"]:
            connection.commit()
            result = _stop_status(database_path, normalized_id)
            result["stop"] = {"requested": True, "already_requested": True}
            return result
        now = _utc_now()
        plan = json.loads(run["checkpoint_json"])
        plan["cancellation_requested"] = True
        plan["cancellation_requested_at"] = now
        connection.execute(
            """UPDATE workflow_orchestration SET cancellation_requested = 1,
               cancellation_requested_at = ?, updated_at = ? WHERE workflow_run_id = ?""",
            (now, now, normalized_id),
        )
        connection.execute(
            "UPDATE workflow_runs SET workflow_status = 'Needs Review', last_error = ?, checkpoint_json = ?, updated_at = ? WHERE id = ?",
            ("Cooperative cancellation requested; no new stage work may start.", _canonical_json(plan), now, normalized_id),
        )
        connection.commit()
        result = _stop_status(database_path, normalized_id)
        result["stop"] = {"requested": True, "already_requested": False}
        return result
    except WorkflowPersistenceError:
        connection.rollback()
        raise
    except sqlite3.OperationalError as error:
        connection.rollback()
        code = "database_busy" if "locked" in str(error).casefold() or "busy" in str(error).casefold() else "database_operation_failed"
        raise WorkflowPersistenceError(code, "The stop request could not be recorded safely.") from error
    finally:
        connection.close()


def _stop_status(database_path, workflow_id):
    try:
        return get_workflow_status(database_path, workflow_id)
    except WorkflowPersistenceError as error:
        if error.code not in {"stale_stage_snapshot", "invalid_stage_receipt", "corrupt_checkpoint"}:
            raise
        return {"workflow_id": workflow_id, "state": "Cancelled", "cancellation_requested": True,
                "error": {"code": error.code, "message": "Stored evidence requires reconciliation."}}
