from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import connect_database, initialize_database
from gtm_engine.evidence_capture import DocumentedValue, ProjectClaims, SourceCapture, capture_source
from gtm_engine.qualification.authentication import ReviewerRole
from gtm_engine.qualification.persistence import can_discover_contacts
from gtm_engine.qualification.pilot_review import PilotReviewService
from gtm_engine.qualification.pilot_review_auth import ReviewerGrant
from gtm_engine.qualification.review import QualificationReviewService, ReviewAuthorizationDenied, StaleReviewRequest, _has_current_qualified_decision
from gtm_engine.qualification.rules import load_rules
from gtm_engine.repository import create_company, create_project
import test_qualification_review
import test_workflow_execution


def timestamp(offset):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat(timespec="microseconds").replace("+00:00", "Z")


class FictionalAuthority:
    issuer = "https://issuer.example.test"
    audience = "synthetic-review"

    def __init__(self):
        self.grants = {}
        self.revoked = set()
        self.verified = {}

    def allow(self, digest, **overrides):
        grant = replace(ReviewerGrant(
            self.issuer, "synthetic-subject", self.audience, ReviewerRole.REVIEWER,
            f"synthetic-grant-{len(self.grants) + 1}", timestamp(-60), timestamp(600),
        ), **overrides)
        self.grants[digest] = grant
        return grant

    def authorize(self, *, command_fingerprint):
        return self.grants.get(command_fingerprint)

    def grant_is_current(self, grant, *, command_fingerprint):
        return self.grants.get(command_fingerprint) == grant and grant.grant_id not in self.revoked

    def current_verification_ref(self, *, evidence_fingerprint):
        return self.verified.get(evidence_fingerprint)


class PilotReviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "review.db"
        initialize_database(self.db)
        self.company = create_company("Fictional North LLC", db_path=self.db)
        self.company_id = self.company["id"]
        self.project = create_project(self.company_id, "Fictional North District", project_stage="construction",
                                      project_status="active", db_path=self.db)
        self.project_id = self.project["id"]
        self.company_source = SourceCapture(
            self.company_id, self.company["company_name"], "https://records.example.test/company", "registry",
            "Company registry", "Fictional Registry", "company", "page 1", "Fictional eligible developer with a US presence.",
            "2025-03-07T00:00:00Z", artifact_ref="company", us_business_presence=True, eligible_prospect_entity=True,
        )
        self.project_source = replace(
            self.company_source, source_url="https://records.example.test/project", source_identifier="project",
            excerpt="Fictional documented active development with total cost of USD 6,000,000.", artifact_ref="project",
            project_id=self.project_id, project=ProjectClaims(
                self.project["project_name"], developer_relationship="direct developer",
                documented_value=DocumentedValue(6_000_000, "USD", "total_development_cost"),
                stage="construction", status="active", stage_status_as_of="2025-03-07",
            ),
        )
        self.service = PilotReviewService(self.db)
        self.authority = FictionalAuthority()
        self.service._authority = self.authority
        self.company_capture = self.capture(self.company_source)
        self.project_capture = self.capture(self.project_source)

    def capture(self, source, **kwargs):
        return capture_source(source, db_path=self.db, source_bytes=b"fictional document", **kwargs)

    def submit(self, key="request"):
        return self.service.submit(self.company_id, project_ids=[self.project_id], request_key=key)

    def allow(self, request, decision="Approved", reason="Synthetic review decision.", **kwargs):
        digest = self.service.decision_challenge(request["id"], decision=decision, reason=reason)
        return self.authority.allow(digest, **kwargs)

    def verified(self, request):
        return self.authority.verified.setdefault(request["packet"]["evidence_fingerprint"], f"fictional-{uuid4()}")

    def approve(self, request):
        self.verified(request)
        self.allow(request)
        return self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")

    def eligible(self, event):
        return self.service.has_current_approval(self.company_id, approval_id=event["id"])

    def test_persists_actual_evidence_rules_identity_and_decision(self):
        request = self.submit()
        self.assertEqual(self.submit()["id"], request["id"])
        packet = self.service.get_request(request["id"])
        self.assertEqual(packet["status"], "Pending Review")
        self.assertTrue(packet["packet_current"])
        self.assertEqual(packet["packet"]["proposed_outcome"], "Qualified")
        self.assertEqual({r["evidence_id"] for r in packet["evidence"]},
                         {self.company_capture["evidence_id"], self.project_capture["evidence_id"]})
        event = self.approve(request)
        self.assertTrue(self.eligible(event))
        self.assertEqual((event["subject"], event["reviewer_role"], event["revision"]),
                         ("synthetic-subject", "Reviewer", 1))
        self.assertEqual(self.service.get_request(request["id"])["decision"], event)
        with connect_database(self.db) as connection:
            self.assertIsNone(connection.execute("SELECT qualification_status FROM companies").fetchone()[0])
        self.assertFalse(can_discover_contacts(self.company_id, db_path=self.db))

    def test_production_refuses_the_exact_test_decision_and_forged_arguments(self):
        request = self.submit()
        event = self.approve(request)
        normal = PilotReviewService(self.db)
        self.assertFalse(normal.has_current_approval(self.company_id, approval_id=event["id"]))
        second = self.submit("second")
        with self.assertRaises(ReviewAuthorizationDenied):
            normal.decide(second["id"], decision="Approved", reason="Forged approval.")
        with self.assertRaises(TypeError):
            normal.decide(second["id"], decision="Approved", reason="Forged approval.", reviewer="forged", approved=True)

    def test_forged_role_issuer_audience_and_expired_grants_are_denied(self):
        request = self.submit()
        self.verified(request)
        for claims in (
            {"role": ReviewerRole.AGENT}, {"role": "Admin"}, {"issuer": "https://wrong.example.test"},
            {"audience": "wrong-service"}, {"valid_until": timestamp(-1)}, {"valid_from": timestamp(60)},
        ):
            with self.subTest(claims=claims), self.assertRaises(ReviewAuthorizationDenied):
                self.allow(request, **claims)
                self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        grant = self.allow(request)
        self.authority.revoked.add(grant.grant_id)
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.assertEqual(self.service.get_request(request["id"])["status"], "Pending Review")

    def test_missing_verification_blocks_approval_but_allows_needs_review(self):
        request = self.submit()
        self.allow(request)
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.allow(request, "Needs Review")
        event = self.service.decide(request["id"], decision="Needs Review", reason="Synthetic review decision.")
        self.assertFalse(self.eligible(event))

    def test_conflicting_captures_cannot_qualify_even_with_fictional_verification(self):
        self.capture(replace(self.project_source, source_identifier="contrary",
                             project=replace(self.project_source.project, stage="planning")))
        request = self.submit()
        self.verified(request)
        self.allow(request)
        self.assertEqual(request["packet"]["proposed_outcome"], "Needs Review")
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")

    def test_project_evidence_revision_stales_pending_and_approved_decisions(self):
        request = self.submit()
        event = self.approve(request)
        pending = self.submit("concurrent-pending")
        self.allow(pending)
        self.capture(replace(self.project_source, retrieved_at="2025-03-08T00:00:00Z", excerpt="Fictional amendment."),
                     expected_previous_id=self.project_capture["evidence_id"])
        self.assertFalse(self.eligible(event))
        self.assertFalse(self.service.get_request(request["id"])["packet_current"])
        with self.assertRaises(StaleReviewRequest):
            self.service.decide(pending["id"], decision="Approved", reason="Synthetic review decision.")

    def test_changed_rules_stale_pending_and_existing_approval(self):
        request = self.submit()
        approval = self.approve(request)
        pending = self.submit("pending")
        self.allow(pending)
        self.verified(pending)
        changed = {**load_rules(), "rules_version": "fictional-next-version"}
        with patch("gtm_engine.qualification.pilot_review.load_rules", return_value=changed):
            self.assertFalse(self.eligible(approval))
            with self.assertRaises(StaleReviewRequest):
                self.service.decide(pending["id"], decision="Approved", reason="Synthetic review decision.")

    def test_unrelated_project_and_duplicate_observation_do_not_stale_approval(self):
        approval = self.approve(self.submit())
        self.capture(replace(self.project_source, retrieved_at="2025-03-08T00:00:00Z"))
        other = create_project(self.company_id, "Fictional Different Project", db_path=self.db)
        self.capture(replace(self.project_source, project_id=other["id"], project=ProjectClaims(other["project_name"])))
        self.assertTrue(self.eligible(approval))

    def test_wrong_project_or_workflow_is_rejected(self):
        other = create_company("Fictional Other LLC", db_path=self.db)
        foreign_project = create_project(other["id"], "Fictional Foreign", db_path=self.db)
        with self.assertRaises(ValueError):
            self.service.submit(self.company_id, project_ids=[foreign_project["id"]], request_key="wrong")
        with self.assertRaises(StaleReviewRequest):
            self.service.submit(self.company_id, project_ids=[self.project_id], request_key="wrong",
                                workflow_id="nonexistent-workflow")

    def test_optional_workflow_receipt_is_bound_and_cancellation_stales_it(self):
        from gtm_engine.workflow import request_workflow_stop

        fixture = test_workflow_execution.OfflineStageExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        _, company, _ = fixture.run_through_qualification()
        with connect_database(fixture.db) as connection:
            project = connection.execute("SELECT id FROM projects WHERE company_id=?", (company,)).fetchone()[0]
        service = PilotReviewService(fixture.db)
        workflow = fixture.plan["workflow_id"]
        request = service.submit(company, project_ids=[project], request_key="workflow", workflow_id=workflow)
        self.assertEqual(request["packet"]["workflow"]["id"], workflow)
        self.assertTrue(service.get_request(request["id"])["packet_current"])
        request_workflow_stop(fixture.db, workflow)
        self.assertFalse(service.get_request(request["id"])["packet_current"])

    def test_concurrent_approvals_commit_only_one_and_cannot_replay(self):
        request, other = self.submit(), self.submit("parallel")
        for candidate in (request, other):
            self.verified(candidate)
            self.allow(candidate)

        def decide(candidate):
            try:
                return self.service.decide(candidate["id"], decision="Approved", reason="Synthetic review decision.")
            except StaleReviewRequest:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(decide, (request, other)))
        self.assertEqual(sum(event is not None for event in results), 1)
        self.assertIsNone(decide(request))
        self.assertIsNone(decide(other))

    def test_reason_and_grant_are_bound_to_one_command(self):
        request = self.submit()
        self.verified(request)
        grant = self.allow(request)
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.decide(request["id"], decision="Approved", reason="Changed reason.")
        self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        second = self.submit("second")
        self.allow(second, grant_id=grant.grant_id)
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.decide(second["id"], decision="Approved", reason="Synthetic review decision.")

    def test_reverification_cannot_restore_a_previous_approval(self):
        request = self.submit()
        event = self.approve(request)
        fingerprint = request["packet"]["evidence_fingerprint"]
        self.assertEqual(event["evidence_verification_ref"], self.authority.verified.pop(fingerprint))
        self.assertFalse(self.eligible(event))
        fresh_reference = self.verified(request)
        self.assertNotEqual(fresh_reference, event["evidence_verification_ref"])
        self.assertFalse(self.eligible(event))
        fresh = self.approve(self.submit("new-review"))
        self.assertTrue(self.eligible(fresh))
        self.assertEqual(fresh["evidence_verification_ref"], fresh_reference)

    def test_changed_verification_invalidates_acknowledgement_and_inflight_decision(self):
        request = self.submit()
        original = self.verified(request)
        self.allow(request)
        self.authority.verified.pop(request["packet"]["evidence_fingerprint"])
        fresh = self.verified(request)
        self.assertNotEqual(fresh, original)
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.allow(request)
        with patch.object(self.authority, "current_verification_ref", side_effect=[fresh, "fictional-replacement"]):
            with self.assertRaises(ReviewAuthorizationDenied):
                self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.assertEqual(self.service.get_request(request["id"])["status"], "Pending Review")

    def test_boolean_source_authority_result_cannot_authorize_approval(self):
        request = self.submit()
        with patch.object(self.authority, "current_verification_ref", return_value=True):
            self.allow(request)
            with self.assertRaises(ReviewAuthorizationDenied):
                self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.assertEqual(self.service.get_request(request["id"])["status"], "Pending Review")

    def test_revocation_requires_admin_preserves_history_and_blocks_approval(self):
        request = self.submit()
        approved = self.approve(request)
        digest = self.service.revocation_challenge(approved["id"], reason="Fictional revocation.")
        self.authority.allow(digest)
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.revoke(approved["id"], reason="Fictional revocation.")
        self.authority.allow(digest, role=ReviewerRole.ADMIN)
        revoked = self.service.revoke(approved["id"], reason="Fictional revocation.")
        self.assertEqual((revoked["revision"], revoked["revokes_id"]), (2, approved["id"]))
        self.assertFalse(self.eligible(approved))
        self.assertEqual(self.service.get_request(request["id"])["status"], "Revoked")
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM pilot_review_events").fetchone()[0], 2)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM pilot_review_events WHERE id=?", (revoked["id"],))

    def test_approval_requires_live_trusted_grant_and_can_be_superseded(self):
        approval = self.approve(self.submit())
        self.authority.revoked.add(approval["grant_id"])
        self.assertFalse(self.eligible(approval))
        self.authority.revoked.clear()
        second = self.submit("rejection")
        self.allow(second, "Rejected")
        self.service.decide(second["id"], decision="Rejected", reason="Synthetic review decision.")
        self.assertFalse(self.eligible(approval))

    def test_failed_insert_rolls_back_and_same_acknowledgement_can_reconcile(self):
        request = self.submit()
        self.verified(request)
        self.allow(request)
        with connect_database(self.db) as connection:
            connection.execute("""CREATE TRIGGER fictional_abort AFTER INSERT ON pilot_review_events
                                  BEGIN SELECT RAISE(ABORT, 'fictional interruption'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.assertEqual(self.service.get_request(request["id"])["status"], "Pending Review")
        with connect_database(self.db) as connection:
            connection.execute("DROP TRIGGER fictional_abort")
        event = self.service.decide(request["id"], decision="Approved", reason="Synthetic review decision.")
        self.assertEqual(event["revision"], 1)

    def test_legacy_approval_cannot_bypass_pilot_review(self):
        fixture = test_qualification_review.QualificationReviewTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        first = fixture.submit()
        fixture.view(first["id"])
        fixture.service.approve(first["id"])
        second = fixture.submit(key="second")
        fixture.view(second["id"])
        self.assertTrue(_has_current_qualified_decision(fixture.company["id"], db_path=fixture.db))
        PilotReviewService(fixture.db).submit(
            fixture.company["id"], project_ids=[fixture.project["id"]], request_key="pilot",
        )
        self.assertFalse(_has_current_qualified_decision(fixture.company["id"], db_path=fixture.db))
        with self.assertRaises(ReviewAuthorizationDenied):
            fixture.service.approve(second["id"])
        self.assertFalse(can_discover_contacts(fixture.company["id"], db_path=fixture.db))

    def test_v9_to_v10_upgrade_preserves_captures_and_original_ledger(self):
        legacy = self.db.with_name("legacy.db")
        with patch("gtm_engine.database.SCHEMA_VERSION", 9):
            initialize_database(legacy)
        company = create_company("Fictional V9 LLC", db_path=legacy)
        source = replace(self.company_source, company_id=company["id"], company_name=company["company_name"])
        capture = capture_source(source, db_path=legacy, source_bytes=b"fictional")
        initialize_database(legacy)
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("SELECT evidence_id FROM evidence_capture_revisions").fetchone()[0],
                             capture["evidence_id"])
