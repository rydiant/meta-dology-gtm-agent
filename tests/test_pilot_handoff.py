"""Fictional offline handoff tests. No production gate patching or real provider calls."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.contacts import FixturePeopleProvider, discover_contacts
from gtm_engine.database import connect_database, initialize_database
from gtm_engine.evidence_capture import DocumentedValue, ProjectClaims, SourceCapture, capture_source
from gtm_engine.qualification.authentication import ReviewerRole
from gtm_engine.qualification.pilot_review import PilotReviewService
from gtm_engine.qualification.rules import load_rules
from gtm_engine.workflow import (
    StageId, WorkflowPersistenceError, execute_workflow_stage, get_workflow_status, request_workflow_stop,
)
from gtm_engine.workflow.pilot_handoff import PilotHandoffService

import test_contact_discovery
import test_pilot_review
import test_workflow_execution


WORKER = """
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, "tests")
from test_pilot_review import FictionalAuthority
from gtm_engine.contacts import FixturePeopleProvider
from gtm_engine.database import connect_database
from gtm_engine.qualification.authentication import ReviewerRole
from gtm_engine.qualification.pilot_review_auth import ReviewerGrant
from gtm_engine.workflow import WorkflowPersistenceError
from gtm_engine.workflow import pilot_handoff as handoff

path, handoff_id, approval, request_id, action, *barrier = sys.argv[1:]
service = handoff.PilotHandoffService(path)
service._provider = FixturePeopleProvider([])
authority = FictionalAuthority()
service._review._authority = authority
packet = service._review.get_request(request_id)["packet"]
with connect_database(path) as connection:
    event = connection.execute("SELECT * FROM pilot_review_events WHERE id=?", (approval,)).fetchone()
authority.grants[event["command_fingerprint"]] = ReviewerGrant(
    event["issuer"], event["subject"], event["audience"], ReviewerRole(event["reviewer_role"]),
    event["grant_id"], event["valid_from"], event["valid_until"],
)
authority.verified[packet["evidence_fingerprint"]] = event["evidence_verification_ref"]
if action == "concurrent":
    marker, release = map(Path, barrier)
    marker.touch()
    deadline = time.monotonic() + 8
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.015)
    if not release.exists():
        raise RuntimeError("claim barrier timed out")
    try:
        print(service.claim(handoff_id, claimant="synthetic-worker")["status"])
    except WorkflowPersistenceError as error:
        print(error.code)
elif action == "before_claim_commit":
    summary = handoff._summary
    def crash(connection, row):
        if row["status"] == "Claimed":
            os._exit(71)
        return summary(connection, row)
    with patch.object(handoff, "_summary", crash):
        service.claim(handoff_id, claimant="synthetic-worker")
elif action == "after_claim_commit":
    service.claim(handoff_id, claimant="synthetic-worker")
    os._exit(72)
elif action == "after_dispatch":
    token = service.claim(handoff_id, claimant="synthetic-worker")["claim_token"]
    def crash(*args):
        if service._provider.calls != 1 or args[-1]["status"] != "completed":
            raise RuntimeError("fixture discovery did not execute")
        os._exit(73)
    with patch.object(service, "_persist", crash):
        service.dispatch(handoff_id, claim_token=token, evidence_by_profile={})
"""


class HandoffTests(unittest.TestCase):
    def setUp(self):
        workflow = test_workflow_execution.OfflineStageExecutionTests()
        workflow.setUp()
        self.addCleanup(workflow.tearDown)
        self.db, self.workflow = workflow.db, workflow.plan["workflow_id"]
        self.name = workflow.company_record().company_name
        self.company = workflow.run_discovery()["stage_receipts"][0]["record_ids"][0]
        research = execute_workflow_stage(
            self.db, self.workflow, StageId.PROJECT_RESEARCH,
            project_records_by_company={self.company: [workflow.verified_project(self.company, self.name)]},
        )
        self.project = research["stage_receipts"][1]["record_ids"][0]
        self.source = SourceCapture(
            self.company, self.name, "https://sources.example.test/company", "registry",
            "Fictional registry", "Fictional publisher", "company", "page 1", "Fictional US developer.",
            "2025-03-07T00:00:00Z", artifact_ref="fictional-company",
            us_business_presence=True, eligible_prospect_entity=True,
        )
        self.project_source = replace(
            self.source, source_url="https://sources.example.test/project", source_identifier="project",
            excerpt="Fictional active planning and USD 20,000,000 development cost.", artifact_ref="fictional-project",
            project_id=self.project, project=ProjectClaims(
                "Synthetic River Residences", developer_relationship="direct developer", stage="planning", status="active",
                documented_value=DocumentedValue(20_000_000, "USD", "total_project_cost"), stage_status_as_of="2025-03-07",
            ),
        )
        capture_source(self.source, db_path=self.db, source_bytes=b"fictional company")
        self.capture = capture_source(self.project_source, db_path=self.db, source_bytes=b"fictional project")
        status = execute_workflow_stage(
            self.db, self.workflow, StageId.ICP_QUALIFICATION, qualification_facts_by_company={self.company: []},
        )
        self.assertEqual(status["stage_receipts"][2]["outcome_status"], "Needs Review")
        review = PilotReviewService(self.db)
        self.authority = test_pilot_review.FictionalAuthority()
        review._authority = self.authority
        self.review = review
        self.request = review.submit(
            self.company, project_ids=[self.project], request_key="fictional-review", workflow_id=self.workflow,
        )
        self.verification = self.request["packet"]["evidence_fingerprint"]
        self.authority.verified[self.verification] = "fictional-verification"
        reason = "Fictional qualifying evidence reviewed."
        self.authority.allow(review.decision_challenge(self.request["id"], decision="Approved", reason=reason))
        self.approval = review.decide(self.request["id"], decision="Approved", reason=reason)["id"]
        self.service = PilotHandoffService(self.db)
        self.service._review = review
        name, title, domain = "Fictional Ada Pilot", "VP of Development", "synthetic-development.example.test"
        profile = "https://www.linkedin.com/in/fictional-pilot-fixture"
        self.provider = FixturePeopleProvider([{
            "full_name": name, "job_title": title, "company_name": self.name, "job_company_website": domain,
            "linkedin_url": profile,
        }])
        self.service._provider = self.provider
        self.evidence = {"linkedin.com/in/fictional-pilot-fixture": [
            test_contact_discovery.source(
                kind, name, title, self.name, domain, profile=profile, day=datetime.now(timezone.utc).date(),
            )
            for kind in ("identity", "employment", "responsibilities")
        ]}

    def create(self, key="handoff"):
        return self.service.create(self.workflow, self.company, approval_id=self.approval, idempotency_key=key)

    def claim(self):
        return self.service.claim(self.create()["id"], claimant="synthetic operator")

    def dispatch(self, claim):
        return self.service.dispatch(claim["id"], claim_token=claim["claim_token"], evidence_by_profile=self.evidence)

    def assert_no_contacts(self):
        with connect_database(self.db) as connection:
            for query in ("SELECT count(*) FROM contacts", "SELECT count(*) FROM pilot_handoff_contacts",
                          "SELECT count(*) FROM source_evidence WHERE contact_id IS NOT NULL"):
                self.assertEqual(connection.execute(query).fetchone()[0], 0)

    def run_worker(self, handoff_id, action, *args):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        return subprocess.Popen(
            [sys.executable, "-B", "-c", WORKER, str(self.db), handoff_id, self.approval,
             self.request["id"], action, *map(str, args)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def test_real_fixture_contact_and_checkpoint_commit_together(self):
        claim = self.claim()
        result = self.dispatch(claim)
        self.assertEqual((result["status"], result["attempt_count"], result["result"]["saved_contacts"]),
                         ("Completed", 1, 1))
        self.assertEqual(self.provider.calls, 1)
        with connect_database(self.db) as connection:
            contact = connection.execute("SELECT * FROM contacts WHERE id=?", (result["contact_ids"][0],)).fetchone()
            self.assertEqual(contact["company_id"], self.company)
            self.assertIsNone(contact["email_address"])
            self.assertEqual(connection.execute("SELECT count(*) FROM source_evidence WHERE contact_id=?",
                                               (contact["id"],)).fetchone()[0], 3)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        status = get_workflow_status(self.db, self.workflow)
        self.assertEqual(status["pilot_handoff_checkpoints"][0]["status"], "Completed")
        self.assertEqual([stage["state"] for stage in status["stages"][3:5]], ["Pending", "Pending"])
        self.assertNotIn("claim_token_hash", self.service.get(claim["id"]))
        self.assertEqual(self.dispatch(claim), result)
        self.assertEqual(self.provider.calls, 1)

    def test_normal_services_deny_the_same_synthetic_approval(self):
        normal = PilotHandoffService(self.db)
        with self.assertRaises(WorkflowPersistenceError):
            normal.create(self.workflow, self.company, approval_id=self.approval, idempotency_key="blocked")
        normal._provider = FixturePeopleProvider([])
        with self.assertRaisesRegex(WorkflowPersistenceError, "current workflow-scoped approval"):
            normal.create(self.workflow, self.company, approval_id=self.approval, idempotency_key="blocked")
        result = discover_contacts({"company_id": self.company}, db_path=self.db, provider=self.provider)
        self.assertFalse(result["provider_invoked"])
        with self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(self.db, self.workflow, StageId.CONTACT_DISCOVERY)
        self.assert_no_contacts()

    def test_idempotency_wrong_scope_and_direct_mutation(self):
        first = self.create()
        self.assertEqual(self.create(), first)
        with self.assertRaises(WorkflowPersistenceError):
            self.service.create("different-workflow", self.company, approval_id=self.approval, idempotency_key="wrong")
        with self.assertRaises(WorkflowPersistenceError):
            self.create("other-key")
        with connect_database(self.db) as connection, self.assertRaises(sqlite3.OperationalError):
            connection.execute("UPDATE pilot_handoffs SET status='Completed' WHERE id=?", (first["id"],))

    def test_review_revoked_after_creation(self):
        handoff = self.create()
        reason = "Fictional approval withdrawn."
        digest = self.review.revocation_challenge(self.approval, reason=reason)
        self.authority.allow(digest, role=ReviewerRole.ADMIN)
        self.review.revoke(self.approval, reason=reason)
        result = self.service.claim(handoff["id"], claimant="synthetic operator")
        self.assertEqual((result["status"], result["attempt_count"]), ("Revoked", 0))

    def test_changed_evidence_before_claim(self):
        handoff = self.create()
        capture_source(replace(self.project_source, retrieved_at="2025-03-08T00:00:00Z", excerpt="Fictional revision."),
                       source_bytes=b"fictional revised project", expected_previous_id=self.capture["evidence_id"],
                       db_path=self.db)
        self.assertEqual(self.service.claim(handoff["id"], claimant="synthetic operator")["status"], "Revoked")

    def test_changed_rules_before_dispatch(self):
        claim = self.claim()
        changed = {**load_rules(), "rules_version": "fictional-new-rules"}
        with patch("gtm_engine.qualification.pilot_review.load_rules", return_value=changed):
            self.assertEqual(self.dispatch(claim)["status"], "Revoked")
        self.assertEqual(self.provider.calls, 0)

    def test_withdrawn_verification_before_persistence(self):
        claim = self.claim()
        save = self.service._persist

        def withdraw(*args):
            self.authority.verified.pop(self.verification)
            return save(*args)

        with patch.object(self.service, "_persist", withdraw):
            self.assertEqual(self.dispatch(claim)["status"], "Requires Reconciliation")
        self.assertEqual(self.provider.calls, 1)
        self.assert_no_contacts()

    def test_cancellation_during_handoff(self):
        claim = self.claim()
        save = self.service._persist

        def cancel(*args):
            request_workflow_stop(self.db, self.workflow)
            return save(*args)

        with patch.object(self.service, "_persist", cancel):
            result = self.dispatch(claim)
        self.assertEqual(result["status"], "Requires Reconciliation")
        self.assert_no_contacts()

    def test_stale_workflow_receipt_prevents_claim(self):
        handoff = self.create()
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_stage='Construction' WHERE id=?", (self.project,))
        self.assertEqual(self.service.claim(handoff["id"], claimant="synthetic operator")["status"], "Revoked")

    def test_domain_must_match_the_approved_company_website(self):
        handoff = self.create()
        with connect_database(self.db) as connection:
            connection.execute("UPDATE companies SET normalized_domain='different.example.test' WHERE id=?", (self.company,))
        self.assertEqual(self.service.claim(handoff["id"], claimant="synthetic operator")["status"], "Revoked")

    def test_contact_checkpoint_failure_rolls_back_contact_and_linked_evidence(self):
        claim = self.claim()
        with connect_database(self.db) as connection:
            connection.execute("""CREATE TRIGGER synthetic_link_failure AFTER INSERT ON pilot_handoff_contacts
                                  BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "synthetic rollback"):
            self.dispatch(claim)
        self.assertEqual(self.service.get(claim["id"])["status"], "Requires Reconciliation")
        self.assert_no_contacts()

    def test_authorization_lost_during_completion_write_rolls_back_all_results(self):
        claim = self.claim()
        with connect_database(self.db) as connection:
            connection.execute("""CREATE TRIGGER synthetic_scope_change AFTER UPDATE OF status ON pilot_handoffs
                                  WHEN NEW.status='Completed'
                                  BEGIN UPDATE projects SET project_stage='Construction'
                                        WHERE company_id=NEW.company_id; END""")
        with self.assertRaises(WorkflowPersistenceError) as error:
            self.dispatch(claim)
        self.assertEqual(error.exception.code, "handoff_authorization_lost")
        row = self.service.get(claim["id"])
        self.assertEqual((row["status"], row["attempt_count"]), ("Requires Reconciliation", 1))
        self.assertTrue(self.review.has_current_approval(self.company, approval_id=self.approval))
        self.assert_no_contacts()

    def test_lost_acknowledgement_returns_completed_result_without_redispatch(self):
        claim = self.claim()
        persist = self.service._persist

        def lose_acknowledgement(*args):
            persist(*args)
            raise RuntimeError("synthetic lost acknowledgement")

        with patch.object(self.service, "_persist", lose_acknowledgement):
            with self.assertRaisesRegex(RuntimeError, "lost acknowledgement"):
                self.dispatch(claim)
        result = self.dispatch(claim)
        self.assertEqual((result["status"], result["attempt_count"], result["result"]["saved_contacts"]),
                         ("Completed", 1, 1))
        self.assertEqual(self.provider.calls, 1)
        self.authority.verified.pop(self.verification)
        with self.assertRaises(WorkflowPersistenceError) as error:
            self.dispatch(claim)
        self.assertEqual(error.exception.code, "handoff_approval_denied")
        self.assertEqual(self.service.get(claim["id"]), result)
        self.assertEqual(self.provider.calls, 1)

    def test_separate_processes_claim_once(self):
        handoff = self.create()
        folder = self.db.parent
        markers = [folder / "ready-1", folder / "ready-2"]
        release = folder / "release"
        with ExitStack() as stack:
            workers = [stack.enter_context(self.run_worker(handoff["id"], "concurrent", marker, release))
                       for marker in markers]
            limit = time.monotonic() + 5
            while not all(marker.exists() for marker in markers) and time.monotonic() < limit:
                time.sleep(0.02)
            release.touch()
            self.assertTrue(all(marker.exists() for marker in markers))
            statuses = []
            for worker in workers:
                out, err = worker.communicate(timeout=15)
                self.assertEqual(worker.returncode, 0, err)
                statuses.append(out.strip())
        self.assertCountEqual(statuses, ["Claimed", "handoff_not_claimable"])
        self.assertEqual(self.service.get(handoff["id"])["attempt_count"], 1)

    def test_crash_before_claim_commit_rolls_back_claim(self):
        handoff = self.create()
        self.assert_worker_exit(handoff, "before_claim_commit", 71)
        row = self.service.recover(handoff["id"])
        self.assertEqual((row["status"], row["attempt_count"]), ("Authorized", 0))

    def test_crash_after_claim_commit_quarantines_without_replay(self):
        handoff = self.create()
        self.assert_worker_exit(handoff, "after_claim_commit", 72)
        row = self.service.recover(handoff["id"])
        self.assertEqual((row["status"], row["attempt_count"]), ("Requires Reconciliation", 1))
        self.assertEqual(self.create()["status"], "Requires Reconciliation")
        with self.assertRaises(WorkflowPersistenceError):
            self.service.claim(handoff["id"], claimant="second synthetic operator")

    def test_crash_after_actual_fixture_dispatch_quarantines_without_replay(self):
        handoff = self.create()
        self.assert_worker_exit(handoff, "after_dispatch", 73)
        self.assertIsNotNone(self.service.get(handoff["id"])["dispatch_started_at"])
        self.assertEqual(self.service.recover(handoff["id"])["status"], "Requires Reconciliation")
        with self.assertRaises(WorkflowPersistenceError):
            self.service.claim(handoff["id"], claimant="retry")
        self.assert_no_contacts()

    def assert_worker_exit(self, handoff, action, code):
        with self.run_worker(handoff["id"], action) as worker:
            _, err = worker.communicate(timeout=15)
            self.assertEqual(worker.returncode, code, err)


class HandoffMigrationTests(unittest.TestCase):
    def test_v10_upgrade_repeats_and_rolls_back_premature_commit(self):
        from gtm_engine.database import MIGRATIONS_DIR

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "previous.db"
            with patch("gtm_engine.database.SCHEMA_VERSION", 10):
                initialize_database(db)
            script = next(MIGRATIONS_DIR.glob("0011_*.sql"))
            (root / script.name).write_text(script.read_text(encoding="utf-8") + "\nCOMMIT;", encoding="utf-8")
            with patch("gtm_engine.database.MIGRATIONS_DIR", root), self.assertRaises(sqlite3.DatabaseError):
                initialize_database(db)
            with connect_database(db) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
                self.assertIsNone(connection.execute(
                    "SELECT name FROM sqlite_schema WHERE name='pilot_handoffs'"
                ).fetchone())
            initialize_database(db)
            initialize_database(db)
            with connect_database(db) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
