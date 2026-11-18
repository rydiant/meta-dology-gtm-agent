"""Synthetic integration tests for trusted offline stage execution."""

from __future__ import annotations

import os
import subprocess
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import connect_database, initialize_database
from gtm_engine.discovery.pilot import PilotEvidence, PilotRecord
from gtm_engine.qualification.persistence import can_discover_contacts
from gtm_engine.workflow import (
    StageId,
    WorkflowPersistenceError,
    execute_workflow_stage,
    get_workflow_status,
    make_workflow_request,
    persist_workflow_plan,
    request_workflow_stop,
    resume_workflow,
)


STAMP = "2026-11-18T00:00:00Z"


class OfflineStageExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Path(self.temp_dir.name) / "synthetic.db"
        initialize_database(self.db)
        self.plan = persist_workflow_plan(
            self.db, make_workflow_request(geography="Texas", target_company_count=2)
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def company_record(self, name: str = "Synthetic Development Co") -> PilotRecord:
        return PilotRecord(
            company_name=name,
            company_website="https://synthetic-development.example.test",
            company_location="Austin, TX 78701",
            reviewed=True,
            evidence=(
                PilotEvidence("https://source.example.test/company", STAMP, f"{name} exists", "existence"),
                PilotEvidence("https://source.example.test/us", STAMP, f"{name} has a US business presence", "us_business_presence"),
                PilotEvidence("https://source.example.test/development", STAMP, f"{name} directly develops real estate", "direct_development"),
                PilotEvidence("https://source.example.test/entity", STAMP, f"{name} is an independent development company", "eligible_entity"),
            ),
        )

    def verified_project(self, company_id: str, company_name: str, *, complete: bool = True) -> dict:
        metadata = {"amount": 20_000_000, "currency": "USD", "value_type": "total_project_cost"}
        return {
            "project_name": "Synthetic River Residences" if complete else None,
            "project_location": "Austin, TX" if complete else None,
            "project_type": "Multifamily" if complete else None,
            "project_stage": "Planning" if complete else None,
            "project_status": "Active" if complete else None,
            "project_value_usd": 20_000_000 if complete else None,
            "development_involvement": "Direct developer" if complete else None,
            "developer_company_id": company_id,
            "developer_company_name": company_name,
            "research_status": "verified",
            "reviewed": True,
            "value_metadata": metadata if complete else None,
            "evidence": [{
                "source_url": "https://source.example.test/synthetic-river",
                "source_title": "Synthetic project report",
                "published_at": "2026-01-01",
                "accessed_at": STAMP,
                "claim_supported": f"{company_name} is directly developing Synthetic River Residences in Austin, TX; the project is active and in planning with a total project cost of USD 20,000,000.",
                "reported_project_stage": "Planning" if complete else None,
                "reported_value_metadata": metadata if complete else None,
            }] if complete else [],
        }

    def run_discovery(self) -> dict:
        return execute_workflow_stage(
            self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY,
            discovery_records=[self.company_record()],
        )

    def run_through_qualification(self):
        discovery = self.run_discovery()
        self.assertEqual(discovery["stages"][0]["state"], "Completed")
        company_id = discovery["stage_receipts"][0]["record_ids"][0]
        with connect_database(self.db) as connection:
            company = connection.execute("SELECT company_name FROM companies WHERE id=?", (company_id,)).fetchone()
        company_name = company["company_name"]
        research = execute_workflow_stage(
            self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH,
            project_records_by_company={company_id: [self.verified_project(company_id, company_name)]},
        )
        self.assertEqual(research["stages"][1]["state"], "Completed")
        project_id = research["stage_receipts"][1]["record_ids"][0]
        evidence_id = research["stage_receipts"][1]["evidence_ids"][0]
        with connect_database(self.db) as connection:
            company_sources = {r["evidence_type"]: r["id"] for r in connection.execute(
                "SELECT id,evidence_type FROM source_evidence WHERE company_id=? AND project_id IS NULL", (company_id,))}
        facts = [
            {"fact": "us_business_presence", "entity_id": company_id, "evidence_id": company_sources["us_business_presence"], "reviewed": True, "value": True},
            {"fact": "eligible_prospect_entity", "entity_id": company_id, "evidence_id": company_sources["eligible_entity"], "reviewed": True, "value": "eligible"},
            {"fact": "direct_development_involvement", "entity_id": company_id, "evidence_id": company_sources["direct_development"], "reviewed": True, "value": "direct"},
            {"fact": "project_developer_identity", "entity_id": project_id, "evidence_id": evidence_id, "reviewed": True, "value": True},
            {"fact": "direct_development_involvement", "entity_id": project_id, "evidence_id": evidence_id, "reviewed": True, "value": "direct"},
            {"fact": "project_stage", "entity_id": project_id, "evidence_id": evidence_id, "reviewed": True, "value": "Planning", "current": True},
            {"fact": "project_current_status", "entity_id": project_id, "evidence_id": evidence_id, "reviewed": True, "value": True, "current": True},
            {"fact": "project_total_development_value_usd", "entity_id": project_id, "evidence_id": evidence_id, "reviewed": True, "value": 20_000_000, "value_type": "total_project_cost", "currency": "USD"},
        ]
        qualification = execute_workflow_stage(
            self.db, self.plan["workflow_id"], StageId.ICP_QUALIFICATION,
            qualification_facts_by_company={company_id: facts},
        )
        return qualification, company_id, facts

    def test_discovery_research_and_provisional_qualification_use_real_service_contracts(self):
        qualification, company_id, _ = self.run_through_qualification()
        self.assertEqual(qualification["stages"][2]["state"], "Completed", qualification["stage_receipts"][2]["outcome"])
        result = qualification["stage_receipts"][2]["outcome"]["results"][0]
        self.assertEqual(result["provisional_rule_outcome"], "Qualified")
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertFalse(qualification["stage_receipts"][2]["outcome"]["final_qualification_persisted"])
        self.assertFalse(can_discover_contacts(company_id, db_path=self.db))
        self.assertEqual(qualification["state"], "Needs Review")
        self.assertTrue(all(s["state"] == "Pending" for s in qualification["stages"][3:]))
        self.assertFalse(qualification["stage_receipts"][0]["outcome"]["source_urls_fetched"])
        with connect_database(self.db) as connection:
            self.assertIsNone(connection.execute("SELECT qualification_status FROM companies WHERE id=?", (company_id,)).fetchone()[0])

    def test_missing_project_evidence_stays_needs_review_and_blocks_qualification(self):
        discovery = self.run_discovery()
        company_id = discovery["stage_receipts"][0]["record_ids"][0]
        company_name = self.company_record().company_name
        research = execute_workflow_stage(
            self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH,
            project_records_by_company={company_id: [self.verified_project(company_id, company_name, complete=False)]},
        )
        self.assertEqual(research["stages"][1]["state"], "Needs Review")
        with self.assertRaises(WorkflowPersistenceError) as error:
            execute_workflow_stage(
                self.db, self.plan["workflow_id"], StageId.ICP_QUALIFICATION,
                qualification_facts_by_company={company_id: []},
            )
        self.assertEqual(error.exception.code, "workflow_not_executable")
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM projects WHERE company_id=?", (company_id,)).fetchone()[0], 0)

    def test_cancelled_workflow_cannot_claim_discovery(self):
        request_workflow_stop(self.db, self.plan["workflow_id"])
        with self.assertRaises(WorkflowPersistenceError) as error:
            execute_workflow_stage(
                self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY,
                discovery_records=[self.company_record()],
            )
        self.assertEqual(error.exception.code, "cancellation_requested")
        self.assertEqual(get_workflow_status(self.db, self.plan["workflow_id"])["state"], "Cancelled")

    def test_concurrent_stage_claim_executes_service_once(self):
        entered = threading.Event()
        release = threading.Event()
        from gtm_engine.workflow import execution
        original = execution.build_pilot_report
        calls = []

        def slow_build(*args, **kwargs):
            calls.append(1)
            entered.set()
            release.wait(3)
            return original(*args, **kwargs)

        def run():
            return execute_workflow_stage(
                self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY,
                discovery_records=[self.company_record()],
            )

        with patch.object(execution, "build_pilot_report", side_effect=slow_build):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(run)
                self.assertTrue(entered.wait(2))
                second = pool.submit(run)
                with self.assertRaises(WorkflowPersistenceError) as error:
                    second.result(timeout=2)
                self.assertEqual(error.exception.code, "workflow_not_executable")
                release.set()
                self.assertEqual(first.result(timeout=5)["stages"][0]["state"], "Completed")
        self.assertEqual(len(calls), 1)

    def test_stage_output_cannot_be_injected_and_post_result_evidence_change_invalidates_receipt(self):
        with self.assertRaises(TypeError):
            execute_workflow_stage(
                self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY,
                discovery_records=[self.company_record()], output={"fake": "StageOutput"},
            )
        result = self.run_discovery()
        evidence_id = result["stage_receipts"][0]["evidence_ids"][0]
        with connect_database(self.db) as connection:
            connection.execute("UPDATE source_evidence SET claim_supported='tampered' WHERE id=?", (evidence_id,))
        with self.assertRaises(WorkflowPersistenceError) as error:
            get_workflow_status(self.db, self.plan["workflow_id"])
        self.assertEqual(error.exception.code, "corrupt_checkpoint")

    def test_malformed_or_sensitive_website_stays_in_review_without_saved_url(self):
        records = [
            replace(self.company_record("Synthetic Malformed Website"), company_website="https://[malformed"),
            replace(self.company_record("Synthetic Unsafe Website"), company_website="https://reserved.example.test/?token=fixture"),
        ]
        status = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY,
                                        discovery_records=records)
        self.assertEqual(status["stages"][0]["state"], "Needs Review")
        self.assertFalse(status["stage_receipts"][0]["outcome"]["source_urls_fetched"])
        with connect_database(self.db) as connection:
            rows = connection.execute("SELECT company_website, normalized_domain FROM companies").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(None, None), (None, None)])

    def assert_unfinished(self):
        status = get_workflow_status(self.db, self.plan["workflow_id"])
        self.assertEqual(status["stages"][0]["state"], "Processing")
        self.assertEqual(status["stage_receipts"], [])
        with connect_database(self.db) as connection:
            for table in ("companies", "source_evidence"):
                self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        resumed = resume_workflow(self.db, self.plan["workflow_id"])
        self.assertEqual(resumed["resume"]["code"], "interrupted_processing_requires_reconciliation")
        with self.assertRaises(WorkflowPersistenceError):
            self.run_discovery()

    def test_failure_before_service(self):
        with patch("gtm_engine.workflow.execution.build_pilot_report", side_effect=RuntimeError), self.assertRaises(WorkflowPersistenceError):
            self.run_discovery()
        self.assert_unfinished()

    def test_failure_during_business_write(self):
        with connect_database(self.db) as connection:
            connection.execute("CREATE TRIGGER interrupt BEFORE INSERT ON source_evidence BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(WorkflowPersistenceError):
            self.run_discovery()
        self.assert_unfinished()

    def test_process_exit_after_business_inserts_before_receipt(self):
        # Terminate only the child handling this synthetic database, without Python cleanup.
        child = """
import os, sys
from unittest.mock import patch
from test_workflow_execution import OfflineStageExecutionTests, StageId, execute_workflow_stage
fixture = OfflineStageExecutionTests().company_record()
def interrupt(connection, *args):
    assert connection.execute("SELECT count(*) FROM companies").fetchone()[0] == 1
    assert connection.execute("SELECT count(*) FROM source_evidence").fetchone()[0] == 4
    os._exit(37)
with patch("gtm_engine.workflow.execution._make_receipt", side_effect=interrupt):
    execute_workflow_stage(sys.argv[1], sys.argv[2], StageId.COMPANY_DISCOVERY, discovery_records=[fixture])
"""
        run = subprocess.run([sys.executable, "-c", child, str(self.db), self.plan["workflow_id"]],
                             env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
                             capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 37, run.stderr)
        self.assert_unfinished()

    def test_checkpoint_failure_rolls_back_receipt_and_business_records(self):
        with connect_database(self.db) as connection:
            connection.execute("""CREATE TRIGGER interrupt BEFORE UPDATE ON workflow_stage_checkpoints
                WHEN NEW.stage_status='Completed' AND EXISTS (SELECT 1 FROM workflow_stage_execution_receipts)
                BEGIN SELECT RAISE(ABORT,'fixture'); END""")
        with self.assertRaises(WorkflowPersistenceError):
            self.run_discovery()
        self.assert_unfinished()

    def test_response_lost_after_commit_is_safe_to_read_back(self):
        with patch("gtm_engine.workflow.execution.get_workflow_status", side_effect=OSError), self.assertRaises(OSError):
            self.run_discovery()
        status = get_workflow_status(self.db, self.plan["workflow_id"])
        self.assertEqual(status["stages"][0]["state"], "Completed")
        with self.assertRaises(WorkflowPersistenceError):
            self.run_discovery()
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM companies").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM workflow_stage_execution_receipts").fetchone()[0], 1)

    def test_stop_between_claim_and_dispatch(self):
        from gtm_engine.workflow import execution
        original = execution._claim_stage
        def stop_after_claim(*args):
            request = original(*args)
            request_workflow_stop(self.db, self.plan["workflow_id"])
            return request
        with patch.object(execution, "_claim_stage", side_effect=stop_after_claim), patch.object(execution, "build_pilot_report") as service:
            with self.assertRaisesRegex(WorkflowPersistenceError, "stopped"):
                self.run_discovery()
            service.assert_not_called()
        state = get_workflow_status(self.db, self.plan["workflow_id"])
        self.assertEqual(state["state"], "Cancelled")
        self.assertFalse(state["stage_receipts"])

    def test_stop_during_business_transaction_preserves_result_and_blocks_next_stage(self):
        from gtm_engine.workflow import execution
        original = execution.persist_pilot_report
        started, stopping = threading.Event(), threading.Event()
        def hold_writer(*args, **kwargs):
            saved = original(*args, **kwargs)
            started.set()
            self.assertTrue(stopping.wait(3))
            return saved
        def stop():
            stopping.set()
            return request_workflow_stop(self.db, self.plan["workflow_id"])
        with patch.object(execution, "persist_pilot_report", side_effect=hold_writer), ThreadPoolExecutor(2) as pool:
            worker = pool.submit(self.run_discovery)
            self.assertTrue(started.wait(3))
            stopper = pool.submit(stop)
            worker.result(timeout=8)
            self.assertTrue(stopper.result(timeout=8)["cancellation_requested"])
        status = get_workflow_status(self.db, self.plan["workflow_id"])
        self.assertEqual(status["state"], "Cancelled")
        self.assertEqual(status["stages"][0]["state"], "Completed")
        with self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH, project_records_by_company={})

    def test_new_company_evidence_invalidates_receipt_but_stop_still_works(self):
        company_id = self.run_discovery()["stage_receipts"][0]["record_ids"][0]
        with connect_database(self.db) as connection:
            connection.execute("""INSERT INTO source_evidence
                (id,company_id,source_url,claim_supported,evidence_type,date_accessed,created_at)
                VALUES('new',?,'https://source.example.test/update','Changed company evidence','entity',?,?)""",
                               (company_id, STAMP, STAMP))
        with self.assertRaises(WorkflowPersistenceError):
            resume_workflow(self.db, self.plan["workflow_id"])
        self.assertTrue(request_workflow_stop(self.db, self.plan["workflow_id"])["stop"]["requested"])

    def test_missing_database_and_isolated_protected_path(self):
        from gtm_engine.workflow import persistence
        missing = self.db.with_name("missing.db")
        with self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(missing, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY, discovery_records=[])
        self.assertFalse(missing.exists())
        protected = self.db.parent / "data" / "company_discovery_pilot.db"
        protected.parent.mkdir()
        protected.touch()
        with patch.object(persistence, "REPOSITORY_ROOT", self.db.parent), self.assertRaises(WorkflowPersistenceError) as error:
            execute_workflow_stage(protected, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY, discovery_records=[])
        self.assertEqual(error.exception.code, "protected_database")
        self.assertEqual(protected.stat().st_size, 0)

    def test_partial_multi_company_research_requires_review(self):
        second = replace(self.company_record("Synthetic Second"), company_website="https://second.example.test")
        discovery = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY,
                                           discovery_records=[self.company_record(), second])
        company = discovery["stage_receipts"][0]["record_ids"][0]
        research = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH,
            project_records_by_company={company: [self.verified_project(company, self.company_record().company_name)]})
        self.assertEqual(research["stages"][1]["state"], "Needs Review")
        self.assertEqual(research["stage_receipts"][1]["outcome"]["saved_count"], 1)

    def test_narrow_geography_is_respected(self):
        record = replace(self.company_record(), company_location="Seattle, WA")
        result = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY, discovery_records=[record])
        self.assertEqual(result["stages"][0]["state"], "Needs Review")
        self.assertEqual(result["stage_receipts"][0]["outcome"]["candidate_count"], 0)

    def test_receipt_writer_is_unavailable_to_ordinary_repository_connection(self):
        self.run_discovery()
        with connect_database(self.db) as connection:
            with self.assertRaisesRegex(sqlite3.OperationalError, "gtm_receipt_matches"):
                connection.execute("INSERT INTO workflow_stage_execution_receipts SELECT * FROM workflow_stage_execution_receipts")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE workflow_stage_checkpoints SET checkpoint_json='{}' WHERE stage_status='Completed'")

    def test_unsupported_stages_do_not_claim_or_call_services(self):
        supported = {StageId.COMPANY_DISCOVERY, StageId.PROJECT_RESEARCH, StageId.ICP_QUALIFICATION}
        for stage in set(StageId) - supported:
            with self.subTest(stage=stage), self.assertRaises(WorkflowPersistenceError) as error:
                execute_workflow_stage(self.db, self.plan["workflow_id"], stage)
            self.assertEqual(error.exception.code, "stage_not_supported")
        self.assertTrue(all(s["attempt_count"] == 0 for s in get_workflow_status(self.db, self.plan["workflow_id"])["stages"]))


    def test_legacy_recovery_leaves_orchestrator_claim_for_reconciliation(self):
        from gtm_engine.repository import recover_stale_workflows
        with patch("gtm_engine.workflow.execution.build_pilot_report", side_effect=RuntimeError), self.assertRaises(WorkflowPersistenceError):
            self.run_discovery()
        recover_stale_workflows(db_path=self.db, now=datetime(2099, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(get_workflow_status(self.db, self.plan["workflow_id"])["state"], "Processing")
        self.assert_unfinished()

    def test_conflicting_research_input_and_wrong_company(self):
        company = self.run_discovery()["stage_receipts"][0]["record_ids"][0]
        with self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH,
                                   project_records_by_company={"different-company": []})
        row = self.verified_project(company, self.company_record().company_name)
        row["conflicting_information"] = ["Sources disagree about current construction."]
        result = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH,
                                        project_records_by_company={company: [row]})
        self.assertEqual(result["stages"][1]["state"], "Needs Review")
        self.assertEqual(result["stage_receipts"][1]["record_ids"], [])

    def test_multi_company_write_failure_rolls_back_earlier_project(self):
        from gtm_engine.workflow import execution
        second = replace(self.company_record("Synthetic Second"), company_website="https://second.example.test")
        records = [self.company_record(), second]
        result = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.COMPANY_DISCOVERY, discovery_records=records)
        ids = result["stage_receipts"][0]["record_ids"]
        rows = {company: [self.verified_project(company, record.company_name)] for company, record in zip(ids, records, strict=True)}
        original = execution.persist_reviewed_projects
        def fail_second(report, **kwargs):
            if report.request.company_id == ids[1]:
                raise OSError("synthetic write failure")
            return original(report, **kwargs)
        with patch.object(execution, "persist_reviewed_projects", side_effect=fail_second), self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH, project_records_by_company=rows)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM projects").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM source_evidence WHERE project_id IS NOT NULL").fetchone()[0], 0)
        status = get_workflow_status(self.db, self.plan["workflow_id"])
        self.assertEqual(status["stages"][1]["state"], "Processing")
        self.assertEqual(len(status["stage_receipts"]), 1)

    def test_added_project_invalidates_research_before_qualification(self):
        company = self.run_discovery()["stage_receipts"][0]["record_ids"][0]
        row = self.verified_project(company, self.company_record().company_name)
        execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH, project_records_by_company={company: [row]})
        with connect_database(self.db) as connection:
            connection.execute("INSERT INTO projects(id,company_id,project_name,created_at,updated_at) VALUES('new',?,'Synthetic New',?,?)",
                               (company, STAMP, STAMP))
        with self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.ICP_QUALIFICATION, qualification_facts_by_company={})

    def test_receipt_requires_review_for_missing_qualification_facts(self):
        company = self.run_discovery()["stage_receipts"][0]["record_ids"][0]
        row = self.verified_project(company, self.company_record().company_name)
        execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.PROJECT_RESEARCH, project_records_by_company={company: [row]})
        result = execute_workflow_stage(self.db, self.plan["workflow_id"], StageId.ICP_QUALIFICATION, qualification_facts_by_company={})
        self.assertEqual(result["stages"][2]["state"], "Needs Review")
        self.assertFalse(result["stage_receipts"][2]["outcome"]["eligible_for_contact_discovery"])

if __name__ == "__main__":
    unittest.main()
