"""Offline persistence, migration, recovery, and cancellation tests."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import SCHEMA_PATH, connect_database, initialize_database
from gtm_engine.repository import create_workflow_step, resume_workflow as resume_legacy_workflow
from gtm_engine.workflow import (
    ExecutionMode,
    StageId,
    WorkflowPersistenceError,
    get_workflow_status,
    make_workflow_request,
    persist_workflow_plan,
    request_workflow_stop,
    resume_workflow,
    save_safe_checkpoint,
)
from gtm_engine.workflow.cli import main


class WorkflowPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db = self.root / "synthetic.db"
        initialize_database(self.db)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def create(self, key: str | None = None) -> dict:
        return persist_workflow_plan(
            self.db, make_workflow_request(geography="Pacific Northwest", target_company_count=5),
            idempotency_key=key,
        )

    def _tamper_stage_state(self, workflow_id: str, stage: StageId, state: str) -> None:
        with connect_database(self.db) as connection:
            connection.execute(
                "UPDATE workflow_stage_checkpoints SET stage_status = ?, started_at = CURRENT_TIMESTAMP WHERE workflow_run_id = ? AND stage_id = ?",
                (state, workflow_id, stage.value),
            )

    def test_create_persists_a_plan_with_nine_pending_stages_and_no_company_id(self):
        result = self.create()
        self.assertEqual(result["state"], "Pending")
        self.assertEqual(result["workflow_name"], "gtm_orchestrator")
        self.assertIsNone(result["company_id"])
        self.assertFalse(result["execution_performed"])
        self.assertEqual(len(result["stages"]), 9)
        self.assertTrue(all(stage["state"] == "Pending" for stage in result["stages"]))
        self.assertEqual(result["stages"][0]["stage_id"], "company_discovery")
        with connect_database(self.db) as connection:
            stored = connection.execute("SELECT company_id FROM workflow_runs WHERE id = ?", (result["workflow_id"],)).fetchone()
            self.assertIsNone(stored["company_id"])

    def test_legacy_repository_cannot_attach_or_resume_company_steps_for_orchestrator(self):
        created = self.create()
        workflow_id = created["workflow_id"]
        with self.assertRaisesRegex(ValueError, "workflow_stage_checkpoints"):
            create_workflow_step(workflow_id, "synthetic-company", "legacy", 0, db_path=self.db)

        result = resume_legacy_workflow(workflow_id, db_path=self.db)
        self.assertFalse(result["can_resume"])
        self.assertEqual(result["reason"], "workflow_level_checkpoint_store_required")
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_steps WHERE workflow_run_id=?", (workflow_id,)).fetchone()[0], 0)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO workflow_steps (id,workflow_run_id,company_id,step_name,step_order,updated_at) VALUES ('forged-step',?,'synthetic-company','forged',0,'2026-01-01T00:00:00Z')",
                    (workflow_id,),
                )

    def test_partial_plan_write_rolls_back_run_control_and_stage_rows(self):
        with connect_database(self.db) as connection:
            connection.execute(
                "CREATE TRIGGER fail_synthetic_stage BEFORE INSERT ON workflow_stage_checkpoints "
                "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
            )
        with self.assertRaises(WorkflowPersistenceError) as raised:
            self.create()
        self.assertEqual(raised.exception.code, "workflow_integrity_error")
        with connect_database(self.db) as connection:
            for table in ("workflow_runs", "workflow_orchestration", "workflow_stage_checkpoints"):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_status_round_trip_includes_rules_and_safe_checkpoint_fingerprints(self):
        created = self.create()
        loaded = get_workflow_status(self.db, created["workflow_id"])
        self.assertEqual(loaded["request"]["target_company_count"], 5)
        self.assertEqual(len(loaded["rules_fingerprint"]), 64)
        self.assertEqual(len(loaded["plan_fingerprint"]), 64)
        self.assertEqual(loaded["safe_checkpoint_kind"], "persisted_plan")
        self.assertFalse(loaded["execution_performed"])

    def test_safe_checkpoint_is_allowlisted_and_never_accepts_stage_output(self):
        created = self.create()
        saved = save_safe_checkpoint(self.db, created["workflow_id"], StageId.COMPANY_DISCOVERY)
        checkpoint = saved["stages"][0]["checkpoint"]
        self.assertEqual(checkpoint["kind"], "validated_plan_input")
        self.assertFalse(checkpoint["execution_performed"])
        self.assertNotIn("output", checkpoint)
        with self.assertRaises(TypeError):
            save_safe_checkpoint(self.db, created["workflow_id"], StageId.COMPANY_DISCOVERY, output={})

    def test_same_idempotency_key_returns_existing_run_only_for_same_request(self):
        first = self.create("pilot-plan-1")
        second = self.create("pilot-plan-1")
        self.assertEqual(first["workflow_id"], second["workflow_id"])
        with self.assertRaises(WorkflowPersistenceError) as raised:
            persist_workflow_plan(
                self.db, make_workflow_request(geography="Texas", target_company_count=5),
                idempotency_key="pilot-plan-1",
            )
        self.assertEqual(raised.exception.code, "idempotency_conflict")

    def test_invalid_idempotency_key_is_rejected(self):
        with self.assertRaises(WorkflowPersistenceError):
            self.create("contains spaces")

    def test_production_mode_cannot_be_persisted_or_activated(self):
        request = make_workflow_request(target_company_count=2, execution_mode=ExecutionMode.PRODUCTION)
        with self.assertRaises(WorkflowPersistenceError) as raised:
            persist_workflow_plan(self.db, request)
        self.assertEqual(raised.exception.code, "execution_mode_not_supported")
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0], 0)

    def test_safe_resume_validates_checkpoint_but_does_not_execute_stages(self):
        created = self.create()
        with patch("gtm_engine.workflow.adapters.ProductionStageAdapter.execute", side_effect=AssertionError("adapter invoked")):
            result = resume_workflow(self.db, created["workflow_id"])
        self.assertFalse(result["resume"]["resumed"])
        self.assertEqual(result["resume"]["code"], "unsupported_resume_operation")
        self.assertTrue(all(stage["state"] == "Pending" for stage in result["stages"]))
        self.assertEqual(result["resume_attempts"], 1)

    def test_resume_rejects_caller_supplied_authorization_flags(self):
        created = self.create()
        with self.assertRaises(TypeError):
            resume_workflow(self.db, created["workflow_id"], authorized=True)

    def test_changed_rules_fingerprint_requires_review(self):
        config_root = self.root / "alternate-repository"
        (config_root / "config").mkdir(parents=True)
        original = Path(__file__).resolve().parents[1] / "config" / "qualification-rules.json"
        config_copy = config_root / "config" / "qualification-rules.json"
        shutil.copyfile(original, config_copy)
        request = make_workflow_request(target_company_count=5)
        with patch("gtm_engine.workflow.persistence.REPOSITORY_ROOT", config_root):
            created = persist_workflow_plan(self.db, request)
            changed = json.loads(config_copy.read_text(encoding="utf-8"))
            changed["rules_version"] = "synthetic-new-version"
            config_copy.write_text(json.dumps(changed), encoding="utf-8")
            resumed = resume_workflow(self.db, created["workflow_id"])
        self.assertFalse(resumed["resume"]["resumed"])
        self.assertEqual(resumed["resume"]["code"], "stale_configuration")
        self.assertEqual(resumed["state"], "Needs Review")

    def test_interrupted_processing_requires_reconciliation_without_retry(self):
        created = self.create()
        self._tamper_stage_state(created["workflow_id"], StageId.COMPANY_DISCOVERY, "Processing")
        resumed = resume_workflow(self.db, created["workflow_id"])
        self.assertEqual(resumed["resume"]["code"], "interrupted_processing_requires_reconciliation")
        self.assertEqual(resumed["stages"][0]["state"], "Processing")
        self.assertEqual(resumed["state"], "Needs Review")

    def test_stage_completion_is_blocked_even_for_a_forged_persisted_record(self):
        created = self.create()
        with connect_database(self.db) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE workflow_stage_checkpoints SET stage_status='Completed', completed_at=CURRENT_TIMESTAMP WHERE workflow_run_id=? AND stage_id=?",
                (created["workflow_id"], StageId.COMPANY_DISCOVERY.value),
            )
        self.assertEqual(get_workflow_status(self.db, created["workflow_id"])["stages"][0]["state"], "Pending")

    def test_orchestrator_workflow_cannot_be_marked_completed_and_stage_transitions_are_guarded(self):
        created = self.create()
        with connect_database(self.db) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE workflow_runs SET workflow_status='Completed' WHERE id=?", (created["workflow_id"],))
            connection.execute(
                "UPDATE workflow_stage_checkpoints SET stage_status='Processing' WHERE workflow_run_id=? AND stage_id=?",
                (created["workflow_id"], StageId.COMPANY_DISCOVERY.value),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE workflow_stage_checkpoints SET stage_status='Pending' WHERE workflow_run_id=? AND stage_id=?",
                    (created["workflow_id"], StageId.COMPANY_DISCOVERY.value),
                )

    def test_cancellation_flag_cannot_be_cleared(self):
        created = self.create()
        request_workflow_stop(self.db, created["workflow_id"])
        with connect_database(self.db) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE workflow_orchestration SET cancellation_requested=0, cancellation_requested_at=NULL WHERE workflow_run_id=?",
                (created["workflow_id"],),
            )

    def test_cancelled_workflow_rejects_any_new_stage_claim(self):
        created = self.create()
        request_workflow_stop(self.db, created["workflow_id"])
        with connect_database(self.db) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE workflow_stage_checkpoints SET stage_status='Processing',started_at=CURRENT_TIMESTAMP "
                "WHERE workflow_run_id=? AND stage_id=?",
                (created["workflow_id"], StageId.COMPANY_DISCOVERY.value),
            )
        status = get_workflow_status(self.db, created["workflow_id"])
        self.assertTrue(status["cancellation_requested"])
        self.assertEqual(status["stages"][0]["state"], "Pending")

    def test_database_lock_contention_fails_safely_without_creating_a_run(self):
        blocker = sqlite3.connect(self.db, timeout=0)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(WorkflowPersistenceError) as raised:
                self.create()
            self.assertEqual(raised.exception.code, "database_busy")
        finally:
            blocker.rollback()
            blocker.close()
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0], 0)

    def test_corrupt_checkpoint_is_rejected(self):
        created = self.create()
        with connect_database(self.db) as connection:
            connection.execute(
                "UPDATE workflow_stage_checkpoints SET checkpoint_json = ? WHERE workflow_run_id = ? AND stage_id = ?",
                (json.dumps({"kind": "forged", "plan_fingerprint": "0" * 64}), created["workflow_id"], StageId.COMPANY_DISCOVERY.value),
            )
        with self.assertRaises(WorkflowPersistenceError) as raised:
            get_workflow_status(self.db, created["workflow_id"])
        self.assertEqual(raised.exception.code, "corrupt_checkpoint")

    def test_status_redacts_secrets_in_structured_errors_and_rejects_raw_provider_payloads(self):
        created = self.create()
        with connect_database(self.db) as connection:
            connection.execute(
                "UPDATE workflow_orchestration SET error_json=? WHERE workflow_run_id=?",
                (json.dumps({"code": "safe_error", "message": "token=private-token person@example.test"}), created["workflow_id"]),
            )
        status = get_workflow_status(self.db, created["workflow_id"])
        self.assertNotIn("private-token", status["error"]["message"])
        self.assertNotIn("person@example.test", status["error"]["message"])
        with connect_database(self.db) as connection:
            connection.execute(
                "UPDATE workflow_orchestration SET error_json=? WHERE workflow_run_id=?",
                (json.dumps({"provider_response": {"token": "private-token"}}), created["workflow_id"]),
            )
        with self.assertRaises(WorkflowPersistenceError) as raised:
            get_workflow_status(self.db, created["workflow_id"])
        self.assertEqual(raised.exception.code, "corrupt_checkpoint")

    def test_stop_is_idempotent_and_preserves_pending_checkpoints(self):
        created = self.create()
        first = request_workflow_stop(self.db, created["workflow_id"])
        second = request_workflow_stop(self.db, created["workflow_id"])
        self.assertEqual(first["state"], "Cancelled")
        self.assertFalse(first["stop"]["already_requested"])
        self.assertTrue(second["stop"]["already_requested"])
        self.assertTrue(all(stage["state"] == "Pending" for stage in second["stages"]))
        self.assertEqual(resume_workflow(self.db, created["workflow_id"])["resume"]["code"], "cancellation_requested")

    def test_stop_during_processing_does_not_complete_or_reset_stage(self):
        created = self.create()
        self._tamper_stage_state(created["workflow_id"], StageId.COMPANY_DISCOVERY, "Processing")
        stopped = request_workflow_stop(self.db, created["workflow_id"])
        self.assertEqual(stopped["state"], "Cancelled")
        self.assertEqual(stopped["stages"][0]["state"], "Processing")
        self.assertEqual(stopped["stages"][1]["state"], "Pending")

    def test_invalid_and_missing_workflow_ids_are_structured(self):
        for workflow_id, code in (("not-a-uuid", "invalid_workflow_id"),
                                  ("d9f85022-d4b7-4bd1-9f61-c6ff92fa0181", "workflow_not_found")):
            with self.subTest(workflow_id=workflow_id), self.assertRaises(WorkflowPersistenceError) as raised:
                get_workflow_status(self.db, workflow_id)
            self.assertEqual(raised.exception.code, code)

    def test_protected_pilot_database_is_never_opened_for_writes(self):
        pilot = Path(__file__).resolve().parents[1] / "data" / "company_discovery_pilot.db"
        with self.assertRaises(WorkflowPersistenceError) as raised:
            persist_workflow_plan(pilot, make_workflow_request(target_company_count=1))
        self.assertEqual(raised.exception.code, "protected_database")

    def test_concurrent_resume_calls_serialize_without_duplicate_stage_execution(self):
        created = self.create()
        barrier = threading.Barrier(3)
        results: list[dict] = []
        failures: list[BaseException] = []

        def resume_once() -> None:
            try:
                barrier.wait()
                results.append(resume_workflow(self.db, created["workflow_id"]))
            except BaseException as error:
                failures.append(error)

        workers = [threading.Thread(target=resume_once) for _ in range(2)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=10)
        self.assertFalse(failures)
        self.assertEqual(len(results), 2)
        self.assertEqual(get_workflow_status(self.db, created["workflow_id"])["resume_attempts"], 2)
        self.assertTrue(all(result["resume"]["code"] == "unsupported_resume_operation" for result in results))

    def test_concurrent_create_requests_with_same_idempotency_key_create_one_workflow(self):
        barrier = threading.Barrier(5)
        request = make_workflow_request(target_company_count=7)
        results: list[dict] = []
        failures: list[BaseException] = []

        def create_once() -> None:
            try:
                barrier.wait()
                results.append(persist_workflow_plan(self.db, request, idempotency_key="concurrent-same-plan"))
            except BaseException as error:
                failures.append(error)

        workers = [threading.Thread(target=create_once) for _ in range(4)]
        for worker in workers:
            worker.start()
        barrier.wait()
        for worker in workers:
            worker.join(timeout=10)
        self.assertFalse(failures)
        self.assertEqual(len(results), 4)
        self.assertEqual(len({result["workflow_id"] for result in results}), 1)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_runs").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_stage_checkpoints").fetchone()[0], 9)

    def test_concurrent_stop_and_resume_never_starts_work_after_cancellation(self):
        created = self.create()
        barrier = threading.Barrier(3)
        results: dict[str, dict] = {}
        failures: list[BaseException] = []

        def stop_once() -> None:
            try:
                barrier.wait()
                results["stop"] = request_workflow_stop(self.db, created["workflow_id"])
            except BaseException as error:
                failures.append(error)

        def resume_once() -> None:
            try:
                barrier.wait()
                results["resume"] = resume_workflow(self.db, created["workflow_id"])
            except BaseException as error:
                failures.append(error)

        with patch("gtm_engine.workflow.adapters.ProductionStageAdapter.execute", side_effect=AssertionError("adapter invoked")):
            workers = [threading.Thread(target=stop_once), threading.Thread(target=resume_once)]
            for worker in workers:
                worker.start()
            barrier.wait()
            for worker in workers:
                worker.join(timeout=10)
        self.assertFalse(failures)
        final = get_workflow_status(self.db, created["workflow_id"])
        self.assertEqual(final["state"], "Cancelled")
        self.assertTrue(all(stage["state"] == "Pending" for stage in final["stages"]))
        if results["resume"]["resume"]["code"] == "unsupported_resume_operation":
            self.assertTrue(results["stop"]["stop"]["requested"])
        else:
            self.assertEqual(results["resume"]["resume"]["code"], "cancellation_requested")


class WorkflowMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db = self.root / "legacy.db"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _apply_through_v5(self) -> None:
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            connection.execute("PRAGMA user_version = 1")
            for version in range(2, 6):
                migration = next((Path(__file__).resolve().parents[1] / "src" / "gtm_engine" / "migrations").glob(f"{version:04d}_*.sql"))
                connection.executescript(
                    f"BEGIN IMMEDIATE;\n{migration.read_text(encoding='utf-8')}\nPRAGMA user_version = {version};\nCOMMIT;"
                )
            connection.commit()

    def test_migration_v1_through_v7_preserves_company_project_and_evidence_ids(self):
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            now = "2026-01-01T00:00:00Z"
            connection.execute(
                "INSERT INTO companies (id, company_name, normalized_name, created_at, updated_at) VALUES ('co-synthetic','Synthetic Co','synthetic co',?,?)",
                (now, now),
            )
            connection.execute(
                "INSERT INTO projects (id, company_id, project_name, created_at, updated_at) VALUES ('pr-synthetic','co-synthetic','Synthetic Project',?,?)",
                (now, now),
            )
            connection.execute(
                "INSERT INTO source_evidence (id, company_id, project_id, source_url, claim_supported, evidence_type, date_accessed, created_at) VALUES ('ev-synthetic','co-synthetic','pr-synthetic','https://example.test/source','Synthetic claim','company_page',?,?)",
                (now, now),
            )
            connection.execute("PRAGMA user_version=1")
            connection.commit()
        initialize_database(self.db)
        initialize_database(self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            for table, record_id in (("companies", "co-synthetic"), ("projects", "pr-synthetic"), ("source_evidence", "ev-synthetic")):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table} WHERE id=?", (record_id,)).fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_stage_checkpoints").fetchone()[0], 0)

    def test_migration_v5_to_v7_is_idempotent_and_preserves_prior_workflow_rows(self):
        self._apply_through_v5()
        with closing(sqlite3.connect(self.db)) as connection:
            now = "2026-01-01T00:00:00Z"
            connection.execute(
                "INSERT INTO workflow_runs (id, workflow_name, workflow_status, started_at, updated_at) VALUES ('old-run','legacy','Pending',?,?)",
                (now, now),
            )
            connection.execute("PRAGMA user_version=5")
            connection.commit()
        initialize_database(self.db)
        initialize_database(self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            row = connection.execute("SELECT workflow_name, company_id FROM workflow_runs WHERE id='old-run'").fetchone()
            self.assertEqual(row["workflow_name"], "legacy")
            self.assertIsNone(row["company_id"])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_migration_v6_to_v7_preserves_existing_workflow_history(self):
        self._apply_through_v5()
        migration6 = next((Path(__file__).resolve().parents[1] / "src" / "gtm_engine" / "migrations").glob("0006_*.sql"))
        now = "2026-01-01T00:00:00Z"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(f"BEGIN IMMEDIATE;\n{migration6.read_text(encoding='utf-8')}\nPRAGMA user_version=6;\nCOMMIT;")
            connection.execute(
                "INSERT INTO companies(id,company_name,normalized_name,created_at,updated_at) VALUES('co-v6','V6 Synthetic Co','v6 synthetic co',?,?)",
                (now, now),
            )
            connection.execute(
                "INSERT INTO workflow_runs(id,workflow_name,workflow_status,started_at,updated_at) VALUES('v6-run','legacy','Pending',?,?)",
                (now, now),
            )
            connection.execute(
                "INSERT INTO workflow_steps(id,workflow_run_id,company_id,step_name,step_order,updated_at) VALUES('v6-step','v6-run','co-v6','legacy-step',0,?)",
                (now,),
            )
            connection.execute("PRAGMA user_version=6")
            connection.commit()
        sample = self.root / "shape.db"
        initialize_database(sample)
        plan = persist_workflow_plan(sample, make_workflow_request(target_company_count=1))
        with connect_database(self.db) as connection:
            connection.execute("ATTACH DATABASE ? AS sample", (str(sample),))
            for table in ("workflow_runs", "workflow_orchestration", "workflow_stage_checkpoints"):
                connection.execute(f"INSERT INTO main.{table} SELECT * FROM sample.{table}")
        initialize_database(self.db)
        self.assertEqual(get_workflow_status(self.db, plan["workflow_id"]), plan)
        initialize_database(self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_runs WHERE id='v6-run'").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM workflow_steps WHERE id='v6-step'").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v5_migration_preserves_existing_company_project_contact_and_phase_history(self):
        self._apply_through_v5()
        stamp = "2026-01-01T00:00:00Z"
        rules_hash = "a" * 64
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute(
                "INSERT INTO companies(id,company_name,normalized_name,created_at,updated_at) VALUES('preserve-co','Preservation Synthetic','preservation synthetic',?,?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO projects(id,company_id,project_name,created_at,updated_at) VALUES('preserve-project','preserve-co','Synthetic Project',?,?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO contacts(id,company_id,full_name,created_at,updated_at) VALUES('preserve-contact','preserve-co','Synthetic Contact',?,?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO source_evidence(id,company_id,project_id,source_url,claim_supported,evidence_type,date_accessed,created_at) VALUES('preserve-evidence','preserve-co','preserve-project','https://example.test/preserve','Synthetic source claim','project_page',?,?)",
                (stamp, stamp),
            )
            connection.execute(
                """INSERT INTO qualification_review_requests(
                     id,company_id,idempotency_key,review_status,proposed_status,proposed_facts_json,
                     proposed_assessment_json,facts_fingerprint,rules_version,rules_fingerprint,
                     evidence_fingerprint,project_ids_json,evidence_ids_json,company_snapshot_json,created_at,updated_at
                   ) VALUES('preserve-review','preserve-co','preserve-key','Pending Review','Needs Review',
                     '{}','{}',?,?,?,?,'["preserve-project"]','["preserve-evidence"]','{}',?,?)""",
                (rules_hash, "1", rules_hash, rules_hash, stamp, stamp),
            )
            connection.execute(
                "INSERT INTO qualification_review_events(id,request_id,company_id,event_type,details_json,created_at) VALUES('preserve-event','preserve-review','preserve-co','Proposed','{}',?)",
                (stamp,),
            )
            connection.execute(
                """INSERT INTO qualification_decisions(
                     id,request_id,company_id,event_type,final_status,reviewer_identity_ref,decided_at,
                     rules_version,rules_fingerprint,evidence_fingerprint,project_ids_json,evidence_ids_json,decision_reasons_json
                   ) VALUES('preserve-decision','preserve-review','preserve-co','Rejected','Rejected',
                     'synthetic:reviewer',?,'1',?,?, '["preserve-project"]','["preserve-evidence"]','{}')""",
                (stamp, rules_hash, rules_hash),
            )
            connection.execute("UPDATE qualification_review_requests SET review_status='Rejected',updated_at=? WHERE id='preserve-review'", (stamp,))
            connection.execute(
                "INSERT INTO qualification_review_events(id,request_id,company_id,event_type,details_json,created_at) VALUES('preserve-rejected-event','preserve-review','preserve-co','Rejected','{}',?)",
                (stamp,),
            )
            connection.execute(
                """INSERT INTO email_enrichment_runs(
                     id,contact_id,company_id,authorization_ref,scope_fingerprint,status,approved_limit_usd,
                     per_call_limit_usd,max_attempts,reserved_usd,actual_spend_usd,created_at,updated_at
                   ) VALUES('preserve-enrichment','preserve-contact','preserve-co','synthetic:test',?,'Failed',0,0,1,0,0,?,?)""",
                (rules_hash, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_attempts(
                     id,run_id,contact_id,company_id,attempt_number,provider_id,tool_id,input_fingerprint,
                     attempt_status,response_status,error_code,estimated_cost_usd,actual_cost_usd,started_at,completed_at
                   ) VALUES('preserve-attempt','preserve-enrichment','preserve-contact','preserve-co',1,
                     'synthetic-provider','synthetic-tool',?,'Candidate','candidate',NULL,0,0,?,?)""",
                (rules_hash, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_candidates(
                     id,attempt_id,contact_id,company_id,email_address,review_status,provider_email_status,
                     match_reason,provenance_json,created_at
                   ) VALUES('preserve-candidate','preserve-attempt','preserve-contact','preserve-co',
                     'synthetic@example.test','Needs Review','unknown','synthetic fixture','{}',?)""",
                (stamp,),
            )
            connection.execute(
                """INSERT INTO email_verification_requests(
                     id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                     input_fingerprint,evidence_fingerprint,status,created_at
                   ) VALUES('preserve-verification-request','preserve-candidate','preserve-contact','preserve-co',
                     'synthetic-provider','synthetic-tool',?,?,?,'Running',?)""",
                ("b" * 64, rules_hash, rules_hash, stamp),
            )
            connection.execute(
                """INSERT INTO email_verification_records(
                     id,request_id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                     input_fingerprint,policy_version,verification_status,provider_classification_json,
                     raw_response_json,verification_evidence_json,evidence_fingerprint,identity_match_status,
                     decision_status,eligible_for_policy_approval,estimated_cost_usd,actual_cost_usd,created_at
                   ) VALUES('preserve-verification','preserve-verification-request','preserve-candidate',
                     'preserve-contact','preserve-co','synthetic-provider','synthetic-tool',?,?, 'v1','Unknown',
                     NULL,NULL,'[]',?,'Needs Review','Needs Review',0,0,0,?)""",
                ("b" * 64, rules_hash, rules_hash, stamp),
            )
            connection.execute(
                "INSERT INTO data_quality_runs(id,policy_version,source_fingerprint,evaluated_at,record_count) VALUES('preserve-qa-run','synthetic-policy',?,?,1)",
                (rules_hash, stamp),
            )
            connection.execute(
                """INSERT INTO data_quality_results(
                     id,run_id,entity_type,entity_id,company_id,status,issue_codes_json,source_ids_json,
                     snapshot_fingerprint,created_at
                   ) VALUES('preserve-qa-result','preserve-qa-run','company','preserve-co','preserve-co',
                     'NEEDS_REVIEW','[]','["preserve-evidence"]',?,?)""",
                (rules_hash, stamp),
            )
            connection.execute(
                "INSERT INTO workflow_runs(id,workflow_name,workflow_status,started_at,updated_at) VALUES('preserve-old-run','legacy-workflow','Pending',?,?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO workflow_steps(id,workflow_run_id,company_id,step_name,step_order,updated_at) VALUES('preserve-old-step','preserve-old-run','preserve-co','legacy-step',0,?)",
                (stamp,),
            )
            tables = (
                "companies", "projects", "contacts", "source_evidence", "qualification_decisions",
                "qualification_review_events", "email_enrichment_attempts", "email_enrichment_candidates",
                "email_verification_records", "data_quality_runs", "data_quality_results", "workflow_runs", "workflow_steps",
            )
            before = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables}
            connection.commit()

        initialize_database(self.db)
        with connect_database(self.db) as connection:
            after = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables}
            self.assertEqual(after, before)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_failed_v6_migration_still_rolls_back_before_v7(self):
        self._apply_through_v5()
        broken = self.root / "broken"
        broken.mkdir()
        (broken / "0006_workflow_persistence.sql").write_text("CREATE TABLE partial(id); INVALID SQL;", encoding="utf-8")
        with patch("gtm_engine.database.MIGRATIONS_DIR", broken), self.assertRaises(sqlite3.Error):
            initialize_database(self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_schema WHERE name='partial'").fetchone())
        initialize_database(self.db)

    def test_failed_v7_migration_rolls_back_then_can_be_retried(self):
        self._apply_through_v5()
        migration6 = next((Path(__file__).resolve().parents[1] / "src" / "gtm_engine" / "migrations").glob("0006_*.sql"))
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(f"BEGIN IMMEDIATE;\n{migration6.read_text(encoding='utf-8')}\nPRAGMA user_version=6;\nCOMMIT;")
        broken = self.root / "broken-migrations"
        broken.mkdir()
        (broken / "0007_trusted_stage_receipts.sql").write_text(
            "CREATE TABLE migration_partial (id TEXT);\nTHIS IS INVALID SQL;\n", encoding="utf-8"
        )
        with patch("gtm_engine.database.MIGRATIONS_DIR", broken), self.assertRaises(sqlite3.Error):
            initialize_database(self.db)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='migration_partial'").fetchone())
        initialize_database(self.db)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)


class WorkflowPersistenceCliTests(unittest.TestCase):
    def test_create_status_resume_stop_cli_round_trip(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "cli.db"
            initialize_database(db)
            output = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(output):
                code = main(["status", "bad-id", "--database", str(db)])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["errors"][0]["category"], "invalid_request")
            output = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(output):
                code = main(["status", "d9f85022-d4b7-4bd1-9f61-c6ff92fa0181", "--database", str(db)])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["errors"][0]["category"], "missing_required_stage_input")
            output = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(output):
                code = main(["create-plan", "--database", str(db), "--target-count", "5", "--idempotency-key", "cli-plan"])
            self.assertEqual(code, 0)
            created = json.loads(output.getvalue())
            workflow_id = created["workflow_id"]
            output = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(output):
                code = main(["status", workflow_id, "--database", str(db)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["state"], "Pending")
            output = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(output):
                code = main(["resume", workflow_id, "--database", str(db)])
            self.assertEqual(code, 4)
            self.assertEqual(json.loads(output.getvalue())["resume"]["code"], "unsupported_resume_operation")
            output = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(output):
                code = main(["stop", workflow_id, "--database", str(db)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["state"], "Cancelled")


if __name__ == "__main__":
    unittest.main()
