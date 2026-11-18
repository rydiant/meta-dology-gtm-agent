"""Offline tests for the local SQLite persistence layer."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import connect_database, initialize_database
from gtm_engine import repository as repository_module
from gtm_engine.repository import (
    add_source_evidence,
    create_company,
    create_contact,
    create_project,
    create_workflow_run,
    create_workflow_step,
    find_company_candidates,
    find_incomplete_workflow_steps,
    get_company,
    get_project,
    get_workflow_run,
    get_workflow_step,
    record_enrichment_attempt,
    recover_stale_workflows,
    resume_workflow,
    save_workflow_step_checkpoint,
)


class DatabaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.db_path = Path(self.temp_dir.name) / "test_gtm_engine.db"
        initialize_database(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def company(self, name: str = "Fictional Northstar Development LLC", **kwargs: object) -> dict:
        return create_company(name, db_path=self.db_path, **kwargs)


class SchemaAndPersistenceTests(DatabaseTestCase):
    def test_initialization_rolls_back_partial_schema_on_error(self) -> None:
        bad_schema = Path(self.temp_dir.name) / "broken_schema.sql"
        bad_schema.write_text(
            "CREATE TABLE should_rollback (id TEXT PRIMARY KEY);\nINVALID SQL;\n",
            encoding="utf-8",
        )
        broken_db = Path(self.temp_dir.name) / "broken.db"
        with patch("gtm_engine.database.SCHEMA_PATH", bad_schema):
            with self.assertRaises(sqlite3.OperationalError):
                initialize_database(broken_db)
        with connect_database(broken_db) as connection:
            found = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'should_rollback'"
            ).fetchone()
            self.assertIsNone(found)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_schema_script_cannot_commit_partial_initialization(self) -> None:
        script = self.db_path.with_name("premature_commit.sql")
        script.write_text("CREATE TABLE partial(id INTEGER); COMMIT;", encoding="utf-8")
        untouched = self.db_path.with_name("uninitialized.db")
        with patch("gtm_engine.database.SCHEMA_PATH", script), self.assertRaises(sqlite3.DatabaseError):
            initialize_database(untouched)
        with connect_database(untouched) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_schema WHERE name='partial'").fetchone())

    def test_initialization_reports_lock_timeout_without_changing_schema(self) -> None:
        @contextmanager
        def short_wait(path):
            with connect_database(path) as connection:
                connection.execute("PRAGMA busy_timeout=25")
                yield connection

        with connect_database(self.db_path) as held:
            held.execute("BEGIN IMMEDIATE")
            with patch("gtm_engine.database.connect_database", short_wait):
                with self.assertRaisesRegex(sqlite3.OperationalError, "SQLite migration lock") as error:
                    initialize_database(self.db_path)
            self.assertEqual(error.exception.__cause__.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            self.assertEqual(held.execute("PRAGMA user_version").fetchone()[0], 10)

    def test_initialization_and_reinitialization_preserve_records(self) -> None:
        company = self.company()
        initialize_database(self.db_path)
        self.assertEqual(get_company(company["id"], db_path=self.db_path)["company_name"], company["company_name"])

    def test_two_processes_initialize_the_same_v7_database(self) -> None:
        legacy = self.db_path.with_name("legacy.db")
        with patch("gtm_engine.database.SCHEMA_VERSION", 7):
            initialize_database(legacy)
        company = create_company("Fictional Migration Fixture", db_path=legacy)
        child = """
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from gtm_engine import database

db, marker = map(Path, sys.argv[1:])
connect = database.connect_database

@contextmanager
def observed_connection(path):
    with connect(path) as connection:
        def observe(sql):
            if sql.strip().rstrip(";") == "BEGIN IMMEDIATE":
                marker.touch()
        connection.set_trace_callback(observe)
        yield connection

with patch.object(database, "connect_database", observed_connection):
    database.initialize_database(db)
"""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        markers = [legacy.with_name(f"writer-{index}") for index in range(2)]
        with connect_database(legacy) as held, ExitStack() as stack:
            held.execute("BEGIN IMMEDIATE")
            try:
                workers = [
                    stack.enter_context(subprocess.Popen(
                        [sys.executable, "-B", "-c", child, str(legacy), str(marker)],
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )) for marker in markers
                ]
                deadline = time.monotonic() + 4
                while not all(marker.exists() for marker in markers) and time.monotonic() < deadline:
                    time.sleep(0.025)
                self.assertTrue(all(marker.exists() for marker in markers))
            finally:
                held.rollback()
            for worker in workers:
                stdout, stderr = worker.communicate(timeout=12)
                self.assertEqual(worker.returncode, 0, stdout + stderr)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(get_company(company["id"], db_path=legacy), company)

    def test_all_required_tables_exist(self) -> None:
        with connect_database(self.db_path) as connection:
            tables = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )}
        self.assertTrue({
            "companies", "projects", "contacts", "source_evidence", "enrichment_attempts",
            "workflow_runs", "workflow_steps",
        }.issubset(tables))

    def test_foreign_keys_are_enabled_for_every_connection(self) -> None:
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                create_project("missing-company", "Fictional Project", db_path=self.db_path)

    def test_company_round_trip_and_normalized_website(self) -> None:
        company = self.company(company_website="HTTP://WWW.Example.test/about")
        retrieved = get_company(company["id"], db_path=self.db_path)
        self.assertEqual(retrieved["company_website"], "https://example.test")
        self.assertEqual(retrieved["normalized_domain"], "example.test")
        self.assertTrue(retrieved["created_at"].endswith("Z"))
        self.assertEqual(retrieved["created_at"], retrieved["updated_at"])

    def test_duplicate_candidates_are_normalized_but_not_merged(self) -> None:
        first = self.company("Fictional Northstar Development LLC", company_website="www.northstar.test")
        second = self.company("Northstar Development Holdings LLC", company_website="https://northstar.test/")
        candidates = find_company_candidates(company_website="HTTP://WWW.NORTHSTAR.TEST/projects", db_path=self.db_path)
        self.assertEqual({row["id"] for row in candidates}, {first["id"], second["id"]})
        self.assertNotEqual(first["id"], second["id"])

    def test_project_is_associated_and_unknown_values_remain_null(self) -> None:
        company = self.company()
        project = create_project(company["id"], "Fictional Harbor Redevelopment", db_path=self.db_path)
        retrieved = get_project(project["id"], db_path=self.db_path)
        self.assertEqual(retrieved["company_id"], company["id"])
        self.assertIsNone(retrieved["project_value_usd"])
        self.assertIsNone(retrieved["project_stage"])

    def test_contacts_allow_unknown_fields_to_remain_null(self) -> None:
        company = self.company()
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            contact = create_contact(company["id"], db_path=self.db_path)
        self.assertIsNone(contact["full_name"])
        self.assertIsNone(contact["email_address"])
        self.assertEqual(contact["email_verification_status"], "Unknown")

    def test_evidence_links_to_company_and_project(self) -> None:
        company = self.company()
        project = create_project(company["id"], "Fictional Harbor Redevelopment", db_path=self.db_path)
        evidence = add_source_evidence(
            company["id"], "https://example.test/project", "Project is in planning",
            "Company announcement", "2026-11-09", project_id=project["id"], db_path=self.db_path,
        )
        self.assertEqual(evidence["company_id"], company["id"])
        self.assertEqual(evidence["project_id"], project["id"])

    def test_evidence_cannot_reference_another_companys_project(self) -> None:
        first = self.company("Fictional First Development LLC")
        second = self.company("Fictional Second Development LLC")
        project = create_project(first["id"], "Fictional Project", db_path=self.db_path)
        with self.assertRaises(sqlite3.IntegrityError):
            add_source_evidence(
                second["id"], "https://example.test", "Unrelated claim", "Public record",
                "2026-11-09", project_id=project["id"], db_path=self.db_path,
            )

    def test_evidence_cannot_reference_another_companys_contact(self) -> None:
        first = self.company("Fictional First Development LLC")
        second = self.company("Fictional Second Development LLC")
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            contact = create_contact(first["id"], full_name="Synthetic Person", db_path=self.db_path)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            with self.assertRaises(sqlite3.IntegrityError):
                add_source_evidence(
                    second["id"], "https://example.test", "Unrelated claim", "Public record",
                    "2026-11-09", contact_id=contact["id"], db_path=self.db_path,
                )

    def test_company_qualification_status_is_constrained(self) -> None:
        with self.assertRaises(ValueError):
            self.company(qualification_status="Maybe")
        with self.assertRaises(sqlite3.IntegrityError):
            with connect_database(self.db_path) as connection:
                connection.execute(
                    """INSERT INTO companies (id, company_name, normalized_name, qualification_status, created_at, updated_at)
                       VALUES ('synthetic-invalid', 'Invalid Synthetic Co', 'invalid synthetic co', 'Maybe', 't', 't')"""
                )

    def test_project_value_cannot_be_negative(self) -> None:
        company = self.company()
        with self.assertRaises(ValueError):
            create_project(company["id"], "Fictional Project", project_value_usd=-1, db_path=self.db_path)
        with self.assertRaises(ValueError):
            create_project(company["id"], "Fictional Project", project_value_usd=float("inf"), db_path=self.db_path)

    def test_enrichment_attempt_is_data_only_and_cost_is_nonnegative(self) -> None:
        company = self.company()
        attempt = record_enrichment_attempt(
            company["id"], "Synthetic Provider", "contact_lookup", "Needs Review",
            cost_usd=0, error_details="Synthetic test api_key=synthetic-secret contact@example.test", db_path=self.db_path,
        )
        self.assertEqual(attempt["cost_usd"], 0)
        self.assertNotIn("synthetic-secret", attempt["error_details"])
        self.assertNotIn("@", attempt["error_details"])
        self.assertIn("[REDACTED]", attempt["error_details"])
        with self.assertRaises(ValueError):
            record_enrichment_attempt(
                company["id"], "Synthetic Provider", "contact_lookup", "Failed",
                cost_usd=-0.01, db_path=self.db_path,
            )
        with self.assertRaises(ValueError):
            record_enrichment_attempt(
                company["id"], "Synthetic Provider", "contact_lookup", "Failed",
                cost_usd=float("nan"), db_path=self.db_path,
            )

    def test_historical_records_cannot_be_cascade_deleted(self) -> None:
        company = self.company()
        add_source_evidence(
            company["id"], "https://example.test", "Synthetic claim", "Synthetic source",
            "2026-11-09", db_path=self.db_path,
        )
        with self.assertRaises(sqlite3.IntegrityError):
            with connect_database(self.db_path) as connection:
                connection.execute("DELETE FROM companies WHERE id = ?", (company["id"],))


class WorkflowRecoveryTests(DatabaseTestCase):
    start = datetime(2026, 11, 9, 0, 0, tzinfo=timezone.utc)

    def test_workflow_statuses_are_constrained(self) -> None:
        company = self.company()
        with self.assertRaises(sqlite3.IntegrityError):
            with connect_database(self.db_path) as connection:
                connection.execute(
                    """INSERT INTO workflow_runs (id, workflow_name, workflow_status, started_at, updated_at)
                       VALUES ('synthetic-run', 'test', 'Unknown', 't', 't')"""
                )
        run = create_workflow_run("synthetic-workflow", company_id=company["id"], db_path=self.db_path, now=self.start)
        manual_step = create_workflow_step(run["id"], company["id"], "manual-step", 0, db_path=self.db_path, now=self.start)
        self.assertEqual(manual_step["step_status"], "Pending")
        step = create_workflow_step(run["id"], company["id"], "valid-step", 1, recovery_policy="safe", db_path=self.db_path, now=self.start)
        with self.assertRaises(sqlite3.IntegrityError):
            with connect_database(self.db_path) as connection:
                connection.execute("UPDATE workflow_steps SET step_status = 'Unknown' WHERE id = ?", (step["id"],))

    def test_multiple_workflow_runs_preserve_separate_history(self) -> None:
        company = self.company()
        first = create_workflow_run("synthetic-run-one", company_id=company["id"], db_path=self.db_path, now=self.start)
        second = create_workflow_run("synthetic-run-two", company_id=company["id"], db_path=self.db_path, now=self.start)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(get_workflow_run(first["id"], db_path=self.db_path)["workflow_name"], "synthetic-run-one")
        self.assertEqual(get_workflow_run(second["id"], db_path=self.db_path)["workflow_name"], "synthetic-run-two")

    def test_two_workers_cannot_claim_the_same_step(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-concurrent-claim", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "safe_step", 0, recovery_policy="safe", db_path=self.db_path, now=self.start)
        start_barrier = Barrier(2)
        real_connect = repository_module.connect_database

        class DelayedConnection:
            def __init__(self, connection: sqlite3.Connection) -> None:
                self.connection = connection

            def execute(self, sql: str, parameters: object = ()) -> sqlite3.Cursor:
                cursor = self.connection.execute(sql, parameters)
                if "FROM workflow_steps WHERE workflow_run_id = ? AND step_status <> 'Completed'" in sql:
                    time.sleep(0.1)
                return cursor

            def __getattr__(self, name: str) -> object:
                return getattr(self.connection, name)

        @contextmanager
        def delayed_connect(path: str | Path | None = None):
            with real_connect(path) as connection:
                yield DelayedConnection(connection)

        def claim() -> dict:
            start_barrier.wait(timeout=2)
            return resume_workflow(run["id"], db_path=self.db_path, now=self.start + timedelta(seconds=1))

        with patch.object(repository_module, "connect_database", delayed_connect):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: claim(), range(2)))

        self.assertEqual(sum(result["can_resume"] for result in results), 1)
        self.assertEqual(
            sorted(result["reason"] or "claimed" for result in results),
            ["already_processing", "claimed"],
        )
        step = get_workflow_step(run["id"], company["id"], "safe_step", db_path=self.db_path)
        self.assertEqual(step["step_status"], "Processing")
        self.assertEqual(step["attempt_count"], 1)

    def test_company_and_workflow_inputs_are_parameterized(self) -> None:
        payload = "Fictional'); DROP TABLE companies; --"
        company = self.company(payload)
        self.assertEqual(get_company(company["id"], db_path=self.db_path)["company_name"], payload)
        self.assertEqual(find_company_candidates(company_name="' OR 1=1 --", db_path=self.db_path), [])
        with connect_database(self.db_path) as connection:
            self.assertIsNotNone(connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'companies'"
            ).fetchone())

    def test_resume_uses_last_durable_checkpoint_without_repeating_completed_steps(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-research", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "company_research", 0, recovery_policy="safe", db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "project_research", 1, recovery_policy="safe", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "company_research", status="Completed",
            checkpoint_data={"company_id": "synthetic-company-id"}, db_path=self.db_path, now=self.start,
        )
        save_workflow_step_checkpoint(
            run["id"], company["id"], "project_research", status="Processing",
            checkpoint_data={"cursor": 3}, db_path=self.db_path, now=self.start + timedelta(seconds=1),
        )
        recovered = recover_stale_workflows(
            stale_after_seconds=5, now=self.start + timedelta(seconds=10), db_path=self.db_path,
        )
        self.assertEqual(recovered[0]["status"], "Pending")
        resumed = resume_workflow(run["id"], db_path=self.db_path, now=self.start + timedelta(seconds=11))
        self.assertTrue(resumed["can_resume"])
        self.assertEqual(resumed["step"]["step_name"], "project_research")
        self.assertEqual(resumed["step"]["checkpoint_json"], '{"cursor":3}')
        self.assertEqual(get_workflow_step(run["id"], company["id"], "company_research", db_path=self.db_path)["step_status"], "Completed")
        self.assertEqual(get_workflow_step(run["id"], company["id"], "company_research", db_path=self.db_path)["attempt_count"], 0)
        self.assertEqual(get_workflow_step(run["id"], company["id"], "project_research", db_path=self.db_path)["attempt_count"], 2)

    def test_manual_review_recovery_does_not_run_external_side_effects(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-enrichment", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "paid_enrichment", 0, recovery_policy="manual_review", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "paid_enrichment", status="Processing",
            checkpoint_data={"safe_marker": "synthetic"}, db_path=self.db_path, now=self.start,
        )
        recovered = recover_stale_workflows(stale_after_seconds=1, now=self.start + timedelta(seconds=5), db_path=self.db_path)
        self.assertEqual(recovered[0]["status"], "Needs Review")
        resumed = resume_workflow(run["id"], db_path=self.db_path, now=self.start + timedelta(seconds=6))
        self.assertFalse(resumed["can_resume"])
        self.assertEqual(resumed["reason"], "manual_review_required")
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM enrichment_attempts").fetchone()[0], 0)
        self.assertEqual(get_workflow_run(run["id"], db_path=self.db_path)["workflow_status"], "Needs Review")

    def test_stale_run_between_steps_is_detected_and_resumes_next_safe_step(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-between-steps", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "completed_step", 0, recovery_policy="safe", db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "next_safe_step", 1, recovery_policy="safe", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "completed_step", status="Completed",
            checkpoint_data={"durable": True}, db_path=self.db_path, now=self.start,
        )
        recover_stale_workflows(stale_after_seconds=2, now=self.start + timedelta(seconds=5), db_path=self.db_path)
        self.assertEqual(get_workflow_run(run["id"], db_path=self.db_path)["workflow_status"], "Pending")
        resumed = resume_workflow(run["id"], db_path=self.db_path, now=self.start + timedelta(seconds=6))
        self.assertTrue(resumed["can_resume"])
        self.assertEqual(resumed["step"]["step_name"], "next_safe_step")
        self.assertEqual(get_workflow_step(run["id"], company["id"], "completed_step", db_path=self.db_path)["step_status"], "Completed")

    def test_failed_workflow_preserves_completed_checkpoint_and_error(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-failure", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "step_one", 0, recovery_policy="safe", db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "step_two", 1, recovery_policy="safe", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "step_one", status="Completed",
            checkpoint_data={"durable": True}, db_path=self.db_path, now=self.start,
        )
        save_workflow_step_checkpoint(
            run["id"], company["id"], "step_two", status="Failed",
            checkpoint_data={"partial": "retained"}, error="Synthetic failure detail",
            db_path=self.db_path, now=self.start + timedelta(seconds=1),
        )
        self.assertEqual(get_workflow_run(run["id"], db_path=self.db_path)["workflow_status"], "Failed")
        self.assertEqual(get_workflow_run(run["id"], db_path=self.db_path)["last_error"], "Synthetic failure detail")
        self.assertEqual(get_workflow_step(run["id"], company["id"], "step_one", db_path=self.db_path)["step_status"], "Completed")
        self.assertEqual(get_workflow_step(run["id"], company["id"], "step_two", db_path=self.db_path)["checkpoint_json"], '{"partial":"retained"}')
        self.assertEqual(len(find_incomplete_workflow_steps(run["id"], db_path=self.db_path)), 1)

    def test_later_checkpoint_does_not_hide_failed_workflow_status(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-status-preservation", company_id=company["id"], db_path=self.db_path, now=self.start)
        for order, name in enumerate(("completed", "failed", "later")):
            create_workflow_step(run["id"], company["id"], name, order, recovery_policy="safe", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "completed", status="Completed", checkpoint_data={},
            db_path=self.db_path, now=self.start,
        )
        save_workflow_step_checkpoint(
            run["id"], company["id"], "failed", status="Failed", checkpoint_data={}, error="Synthetic failure",
            db_path=self.db_path, now=self.start + timedelta(seconds=1),
        )
        save_workflow_step_checkpoint(
            run["id"], company["id"], "later", status="Completed", checkpoint_data={},
            db_path=self.db_path, now=self.start + timedelta(seconds=2),
        )
        self.assertEqual(get_workflow_run(run["id"], db_path=self.db_path)["workflow_status"], "Failed")

    def test_all_completed_steps_complete_run_transactionally(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-completion", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "only_step", 0, recovery_policy="safe", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "only_step", status="Completed",
            checkpoint_data={"done": True}, db_path=self.db_path, now=self.start + timedelta(seconds=1),
        )
        self.assertEqual(get_workflow_run(run["id"], db_path=self.db_path)["workflow_status"], "Completed")
        self.assertFalse(resume_workflow(run["id"], db_path=self.db_path)["can_resume"])

    def test_incomplete_steps_are_found_without_changing_history(self) -> None:
        company = self.company()
        run = create_workflow_run("synthetic-history", company_id=company["id"], db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "finished", 0, recovery_policy="safe", db_path=self.db_path, now=self.start)
        create_workflow_step(run["id"], company["id"], "unfinished", 1, recovery_policy="safe", db_path=self.db_path, now=self.start)
        save_workflow_step_checkpoint(
            run["id"], company["id"], "finished", status="Completed", checkpoint_data={},
            db_path=self.db_path, now=self.start,
        )
        self.assertEqual([s["step_name"] for s in find_incomplete_workflow_steps(run["id"], db_path=self.db_path)], ["unfinished"])


if __name__ == "__main__":
    unittest.main()
