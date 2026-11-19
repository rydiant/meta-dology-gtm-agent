from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.contacts import FixturePeopleProvider, discover_contacts
from gtm_engine.database import SCHEMA_PATH, connect_database, initialize_database
from gtm_engine.qualification import (
    AuthenticatedReviewer,
    ReviewerRole,
    QualificationReviewService,
    ReviewAuthorizationDenied,
    StaleReviewRequest,
    can_discover_contacts,
    evaluate_qualification,
    persist_qualification,
)
from gtm_engine.qualification.review_console import render_review_console, _source_link
from gtm_engine.qualification.persistence import QualificationPersistenceRejected
from gtm_engine.qualification.review import _has_current_qualified_decision
from gtm_engine.repository import (
    add_source_evidence,
    create_company,
    create_contact,
    create_project,
    get_company,
    record_enrichment_attempt,
)


AS_OF = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)


class SyntheticReviewerAuthenticator:
    """Test-only fake authenticated session for isolated temporary databases."""

    def __init__(self, *, allow: bool = True):
        self.allow = allow
        self.viewed: set[tuple[str, str]] = set()
        self.calls: list[tuple[str, str, str]] = []

    def mark_packet_viewed(self, packet: dict) -> None:
        request = packet["request"]
        self.viewed.add((request["id"], packet["authorization_fingerprint"]))

    def mark_decision_packet_viewed(self, packet: dict) -> None:
        decision = packet["decision"]
        self.viewed.add((decision["id"], packet["snapshot_fingerprint"]))

    def authorize(self, *, operation: str, resource_id: str, snapshot_fingerprint: str):
        self.calls.append((operation, resource_id, snapshot_fingerprint))
        if not self.allow or (resource_id, snapshot_fingerprint) not in self.viewed:
            return None
        return AuthenticatedReviewer("synthetic-test:reviewer-001", frozenset({ReviewerRole.REVIEWER, ReviewerRole.ADMIN}))


class QualificationReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "review.db"
        initialize_database(self.db)
        self.company = create_company(
            "Synthetic Northstar Development LLC", company_website="northstar.example.test",
            company_location="Austin, TX", db_path=self.db,
        )
        self.project = create_project(
            self.company["id"], "Synthetic Northstar Tower", project_type="Multifamily",
            project_location="Austin, TX", project_stage="Construction",
            project_value_usd=8_000_000, project_status="Active",
            development_involvement="Direct developer", db_path=self.db,
        )
        self.evidence_ids: dict[str, str] = {}
        for fact in (
            "us_business_presence", "eligible_prospect_entity", "direct_development_involvement",
            "project_developer_identity", "project_direct_development_involvement", "project_stage",
            "project_current_status", "project_total_development_value_usd",
        ):
            project_id = self.project["id"] if fact.startswith("project_") else None
            row = add_source_evidence(
                self.company["id"], f"https://synthetic.example.test/{fact}",
                f"Synthetic reviewed source for {fact}.", "Synthetic public source",
                "2026-11-16T10:00:00Z", project_id=project_id, db_path=self.db,
            )
            self.evidence_ids[fact] = row["id"]
        self.facts = [
            {"fact": "us_business_presence", "value": True, "evidence_id": self.evidence_ids["us_business_presence"], "reviewed": True},
            {"fact": "eligible_prospect_entity", "value": "eligible", "evidence_id": self.evidence_ids["eligible_prospect_entity"], "reviewed": True},
            {"fact": "direct_development_involvement", "value": "direct", "evidence_id": self.evidence_ids["direct_development_involvement"], "reviewed": True},
            {"fact": "project_developer_identity", "value": True, "entity_id": self.project["id"], "evidence_id": self.evidence_ids["project_developer_identity"], "reviewed": True},
            {"fact": "direct_development_involvement", "value": "direct", "entity_id": self.project["id"], "evidence_id": self.evidence_ids["project_direct_development_involvement"], "reviewed": True},
            {"fact": "project_stage", "value": "Construction", "current": True, "entity_id": self.project["id"], "evidence_id": self.evidence_ids["project_stage"], "reviewed": True},
            {"fact": "project_current_status", "value": True, "current": True, "entity_id": self.project["id"], "evidence_id": self.evidence_ids["project_current_status"], "reviewed": True},
            {"fact": "project_total_development_value_usd", "value": 8_000_000, "value_type": "total_development_cost", "currency": "USD", "original_amount": 8_000_000, "original_currency": "USD", "entity_id": self.project["id"], "evidence_id": self.evidence_ids["project_total_development_value_usd"], "reviewed": True},
        ]
        self.auth = SyntheticReviewerAuthenticator()
        self.service = QualificationReviewService(self.db)
        # Private test-only injection; never exposed through a production function or request.
        self.service._authenticator = self.auth

    def tearDown(self):
        self.temp.cleanup()

    def submit(self, *, facts=None, key="request-1", service=None):
        return (service or self.service).submit_review_request(
            self.company["id"], self.facts if facts is None else facts,
            idempotency_key=key,
        )

    def view(self, request_id):
        packet = self.service.get_review_packet(request_id)
        self.auth.mark_packet_viewed(packet)
        return packet

    def test_authorized_reviewer_approves_one_independently_qualifying_project(self):
        request = self.submit()
        packet = self.view(request["id"])
        self.assertEqual(packet["assessment"]["provisional_rule_outcome"], "Qualified")
        self.assertEqual(len(packet["projects"]), 1)
        self.assertEqual(len(packet["source_evidence"]), len(self.evidence_ids))
        decision = self.service.approve(request["id"])
        self.assertEqual(decision["event_type"], "Approved")
        self.assertEqual(decision["final_status"], "Qualified")
        self.assertEqual(decision["reviewer_identity_ref"], "synthetic-test:reviewer-001")
        self.assertEqual(decision["rules_version"], request["rules_version"])
        self.assertEqual(decision["rules_fingerprint"], request["rules_fingerprint"])
        self.assertEqual(decision["evidence_fingerprint"], request["evidence_fingerprint"])
        self.assertEqual(json.loads(decision["project_ids_json"]), [self.project["id"]])
        self.assertEqual(json.loads(decision["evidence_ids_json"]), json.loads(request["evidence_ids_json"]))
        self.assertEqual(self.auth.calls[-1], ("approve_qualification", request["id"], packet["authorization_fingerprint"]))
        self.assertEqual(get_company(self.company["id"], db_path=self.db)["qualification_status"], "Qualified")
        self.assertTrue(_has_current_qualified_decision(self.company["id"], db_path=self.db))

    def test_production_default_authenticator_denies_and_caller_cannot_inject_identity(self):
        request = self.submit()
        production = QualificationReviewService(self.db)
        with self.assertRaises(ReviewAuthorizationDenied):
            production.approve(request["id"])
        with self.assertRaises(TypeError):
            production.approve(request["id"], authorized=True, reviewer_id="human@example.test")
        with self.assertRaises(TypeError):
            QualificationReviewService(self.db, authenticator=self.auth)
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db))
        self.assertIsNone(get_company(self.company["id"], db_path=self.db)["qualification_status"])
        with connect_database(self.db) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE qualification_review_requests SET review_status = 'Approved' WHERE id = ?", (request["id"],))

    def test_replayed_or_cross_request_authorization_is_denied(self):
        first = self.submit(key="review-one")
        self.view(first["id"])
        self.service.approve(first["id"])
        with self.assertRaisesRegex(ValueError, "not pending"):
            self.service.approve(first["id"])
        second_company = create_company("Synthetic Different Prospect LLC", db_path=self.db)
        second = self.service.submit_review_request(second_company["id"], [], idempotency_key="review-two")
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.approve(second["id"])
        self.assertEqual(get_company(second_company["id"], db_path=self.db)["qualification_status"], None)

    def test_decision_timestamps_cannot_be_supplied_by_callers(self):
        with self.assertRaises(TypeError):
            self.service.submit_review_request(self.company["id"], self.facts, idempotency_key="caller-time", now=AS_OF)
        request = self.submit(key="caller-time-approval")
        self.view(request["id"])
        with self.assertRaises(TypeError):
            self.service.approve(request["id"], now=AS_OF)

    def test_unauthorized_reviewer_is_denied(self):
        request = self.submit()
        self.view(request["id"])
        self.auth.allow = False
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.approve(request["id"])
        self.assertEqual(self.service.decision_history(self.company["id"]), [])

    def test_agent_role_cannot_approve_or_manage_review(self):
        request = self.submit(key="agent-role")
        self.view(request["id"])
        self.auth.authorize = lambda **kwargs: AuthenticatedReviewer(
            "synthetic-test:agent", frozenset({ReviewerRole.AGENT})
        )
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.approve(request["id"])
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.reject(request["id"], reason="synthetic")
        self.assertEqual(self.service.decision_history(self.company["id"]), [])

    def test_reviewer_role_cannot_invalidate_active_decision(self):
        request = self.submit(key="reviewer-invalidation")
        self.view(request["id"])
        self.service.approve(request["id"])
        self.auth.authorize = lambda **kwargs: AuthenticatedReviewer(
            "synthetic-test:reviewer-only", frozenset({ReviewerRole.REVIEWER})
        )
        with self.assertRaises(ReviewAuthorizationDenied):
            self.service.invalidate_active_decision(self.company["id"], reason="not permitted")
        self.assertTrue(_has_current_qualified_decision(self.company["id"], db_path=self.db))

    def test_offline_review_report_is_escaped_read_only_and_shows_stale_state(self):
        with connect_database(self.db) as connection:
            connection.execute("UPDATE companies SET company_name = ? WHERE id = ?", ("<script>alert(1)</script>", self.company["id"]))
        request = self.submit(key="offline-report")
        with connect_database(self.db) as connection:
            connection.execute("UPDATE companies SET company_location = ? WHERE id = ?", ("changed", self.company["id"]))
        page = render_review_console(self.service)
        self.assertIn("READ ONLY", page)
        self.assertIn("disabled", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn("STALE — new review required", page)
        self.assertIn(request["evidence_fingerprint"], page)
        self.assertIn("accessed 2026-11-16T10:00:00Z", page)

    def test_review_report_withholds_credentials_and_does_not_link_unsafe_schemes(self):
        self.assertNotIn("user:pass", _source_link("https://user:pass@source.example.test/private"))
        self.assertIn("withheld", _source_link("https://user:pass@source.example.test/private"))
        self.assertNotIn("href=", _source_link("javascript:alert(1)"))
        with connect_database(self.db) as connection:
            row = connection.execute("SELECT id FROM source_evidence LIMIT 1").fetchone()
            connection.execute("UPDATE source_evidence SET source_url = ? WHERE id = ?",
                               ("https://user:pass@synthetic.example.test/private", row[0]))
        request = self.submit(key="credential-url-report")
        packet = self.service.get_review_packet(request["id"])
        self.auth.mark_packet_viewed(packet)
        page = render_review_console(self.service)
        self.assertNotIn("user:pass", page)
        self.assertIn("[source URL withheld: embedded credentials]", page)

    def test_ai_forged_approval_fields_cannot_finalize_a_proposal(self):
        request = self.service.submit_review_request(
            self.company["id"], [{**self.facts[0], "authorized": True, "reviewer_id": "forged"}],
            idempotency_key="forged-fields",
        )
        with self.assertRaises(ReviewAuthorizationDenied):
            QualificationReviewService(self.db).approve(request["id"])
        self.assertEqual(request["review_status"], "Pending Review")
        self.assertIsNone(get_company(self.company["id"], db_path=self.db)["qualification_status"])

    def test_submission_recomputes_assessment_instead_of_accepting_forged_result(self):
        with self.assertRaises(TypeError):
            self.service.submit_review_request(
                self.company["id"], self.facts, idempotency_key="forged-result",
                result={"qualification_status": "Qualified"}, authorized=True,
            )
        request = self.submit()
        self.assertEqual(request["proposed_status"], "Qualified")
        self.assertEqual(json.loads(request["proposed_assessment_json"])["qualification_status"], "Needs Review")

    def test_evidence_change_after_proposal_blocks_approval(self):
        request = self.submit()
        self.view(request["id"])
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_value_usd = 9_000_000 WHERE id = ?", (self.project["id"],))
        with self.assertRaises(StaleReviewRequest):
            self.service.approve(request["id"])
        self.assertEqual(self.service.decision_history(self.company["id"]), [])

    def test_evidence_project_relationship_change_after_proposal_blocks_approval(self):
        request = self.submit()
        self.view(request["id"])
        evidence_id = self.evidence_ids["project_stage"]
        with connect_database(self.db) as connection:
            connection.execute("UPDATE source_evidence SET project_id = NULL WHERE id = ?", (evidence_id,))
        with self.assertRaises(StaleReviewRequest):
            self.service.approve(request["id"])

    def test_evidence_change_after_approval_invalidates_synthetic_eligibility(self):
        request = self.submit()
        self.view(request["id"])
        self.service.approve(request["id"])
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_status = 'Completed' WHERE id = ?", (self.project["id"],))
        self.assertFalse(_has_current_qualified_decision(self.company["id"], db_path=self.db))
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db))

    def test_source_evidence_change_after_approval_invalidates_synthetic_eligibility(self):
        request = self.submit()
        self.view(request["id"])
        self.service.approve(request["id"])
        evidence_id = self.evidence_ids["project_stage"]
        with connect_database(self.db) as connection:
            connection.execute("UPDATE source_evidence SET claim_supported = 'Changed source claim.' WHERE id = ?", (evidence_id,))
        self.assertFalse(_has_current_qualified_decision(self.company["id"], db_path=self.db))

    def test_rules_change_after_proposal_blocks_approval(self):
        rules_path = self.root / "rules.json"
        rules = json.loads((Path(__file__).resolve().parents[1] / "config" / "qualification-rules.json").read_text())
        rules_path.write_text(json.dumps(rules), encoding="utf-8")
        service = QualificationReviewService(self.db, rules_path=rules_path)
        service._authenticator = self.auth
        request = self.submit(service=service)
        self.view(request["id"])
        rules["rules_version"] = "1.0.1"
        rules_path.write_text(json.dumps(rules), encoding="utf-8")
        with self.assertRaises(StaleReviewRequest):
            service.approve(request["id"])

    def test_missing_project_value_cannot_be_approved(self):
        facts = [item for item in self.facts if item["fact"] != "project_total_development_value_usd"]
        request = self.submit(facts=facts, key="missing-value")
        self.view(request["id"])
        self.assertEqual(request["proposed_status"], "Needs Review")
        with self.assertRaisesRegex(ValueError, "Needs Review"):
            self.service.approve(request["id"])

    def test_incorrect_project_developer_identity_cannot_qualify(self):
        facts = [dict(item) for item in self.facts]
        next(item for item in facts if item["fact"] == "project_developer_identity")["value"] = False
        request = self.submit(facts=facts, key="wrong-developer")
        self.view(request["id"])
        self.assertEqual(request["proposed_status"], "Needs Review")
        with self.assertRaisesRegex(ValueError, "Needs Review"):
            self.service.approve(request["id"])

    def test_missing_project_developer_identity_requires_review(self):
        facts = [item for item in self.facts if item["fact"] != "project_developer_identity"]
        request = self.submit(facts=facts, key="missing-project-owner")
        self.assertEqual(request["proposed_status"], "Needs Review")
        self.view(request["id"])
        with self.assertRaisesRegex(ValueError, "Needs Review"):
            self.service.approve(request["id"])

    def test_multiple_independently_qualifying_projects_are_accepted(self):
        second = create_project(
            self.company["id"], "Synthetic Northstar Phase Two", project_type="Mixed-use",
            project_location="Austin, TX", project_stage="Construction",
            project_value_usd=12_000_000, project_status="Active",
            development_involvement="Direct developer", db_path=self.db,
        )
        facts = [dict(item) for item in self.facts]
        specs = (
            ("project_developer_identity", True, {}),
            ("direct_development_involvement", "direct", {}),
            ("project_stage", "Construction", {"current": True}),
            ("project_current_status", True, {"current": True}),
            ("project_total_development_value_usd", 12_000_000, {
                "value_type": "total_development_cost", "currency": "USD",
                "original_amount": 12_000_000, "original_currency": "USD",
            }),
        )
        for fact_name, value, metadata in specs:
            evidence = add_source_evidence(
                self.company["id"], f"https://synthetic.example.test/phase-two/{fact_name}",
                f"Synthetic evidence for second project's {fact_name}.", "Synthetic public source",
                "2026-11-16T10:00:00Z", project_id=second["id"], db_path=self.db,
            )
            facts.append({"fact": fact_name, "value": value, "entity_id": second["id"],
                          "evidence_id": evidence["id"], "reviewed": True, **metadata})
        request = self.submit(facts=facts, key="two-qualifying-projects")
        self.view(request["id"])
        assessment = json.loads(request["proposed_assessment_json"])
        self.assertEqual(set(assessment["qualifying_project_ids"]), {self.project["id"], second["id"]})
        decision = self.service.approve(request["id"])
        self.assertEqual(set(json.loads(decision["project_ids_json"])), {self.project["id"], second["id"]})
        self.assertTrue(_has_current_qualified_decision(self.company["id"], db_path=self.db))

    def test_different_projects_cannot_combine_to_satisfy_one_project(self):
        second = create_project(
            self.company["id"], "Synthetic Incomplete Annex", project_type="Multifamily",
            project_location="Austin, TX", project_stage="Construction",
            project_value_usd=8_000_000, project_status="Active", db_path=self.db,
        )
        first_project_facts = [item for item in self.facts if item.get("entity_id") == self.project["id"]
                               and item["fact"] != "project_total_development_value_usd"]
        second_evidence = add_source_evidence(
            self.company["id"], "https://synthetic.example.test/annex/value",
            "Synthetic value evidence for the annex only.", "Synthetic public source",
            "2026-11-16T10:00:00Z", project_id=second["id"], db_path=self.db,
        )
        split_facts = [item for item in self.facts if item.get("entity_id") is None]
        split_facts += first_project_facts
        split_facts.append({"fact": "project_total_development_value_usd", "value": 8_000_000,
                            "value_type": "total_development_cost", "currency": "USD",
                            "original_amount": 8_000_000, "original_currency": "USD",
                            "entity_id": second["id"], "evidence_id": second_evidence["id"], "reviewed": True})
        request = self.submit(facts=split_facts, key="split-project-facts")
        assessment = json.loads(request["proposed_assessment_json"])
        self.assertEqual(request["proposed_status"], "Needs Review")
        self.assertEqual(assessment["qualifying_project_ids"], [])

    def test_conflicting_project_value_and_stage_cannot_be_approved(self):
        facts = [dict(item) for item in self.facts]
        value = next(item for item in facts if item["fact"] == "project_total_development_value_usd")
        facts.append({**value, "value": 9_000_000, "original_amount": 9_000_000})
        stage = next(item for item in facts if item["fact"] == "project_stage")
        facts.append({**stage, "value": "Planning"})
        request = self.submit(facts=facts, key="conflicting-project-facts")
        self.view(request["id"])
        self.assertEqual(request["proposed_status"], "Needs Review")
        with self.assertRaisesRegex(ValueError, "Needs Review"):
            self.service.approve(request["id"])

    def test_needs_review_cannot_be_promoted_using_caller_status(self):
        request = self.submit(facts=[], key="needs-review")
        self.view(request["id"])
        with self.assertRaises(TypeError):
            self.service.approve(request["id"], final_status="Qualified")
        with self.assertRaisesRegex(ValueError, "Needs Review"):
            self.service.approve(request["id"])

    def test_duplicate_submission_is_idempotent_but_conflicting_reuse_is_rejected(self):
        first = self.submit()
        again = self.submit()
        self.assertEqual(first["id"], again["id"])
        changed = [dict(item) for item in self.facts]
        changed[0]["value"] = False
        with self.assertRaisesRegex(ValueError, "different proposal snapshot"):
            self.submit(facts=changed)

    def test_concurrent_approval_has_exactly_one_winner(self):
        request = self.submit()
        self.view(request["id"])
        def attempt():
            try:
                return self.service.approve(request["id"])["id"]
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sum(item is not None for item in outcomes), 1)
        self.assertEqual(len([item for item in self.service.decision_history(self.company["id"]) if item["event_type"] == "Approved"]), 1)

    def test_new_decision_supersedes_prior_without_erasing_history(self):
        first = self.submit(key="first")
        self.view(first["id"])
        first_decision = self.service.approve(first["id"])
        second = self.submit(key="second")
        self.view(second["id"])
        second_decision = self.service.approve(second["id"])
        history = self.service.decision_history(self.company["id"])
        self.assertEqual(len(history), 3)
        self.assertEqual([row["event_type"] for row in history].count("Approved"), 2)
        self.assertEqual([row["event_type"] for row in history].count("Superseded"), 1)
        self.assertEqual(second_decision["prior_decision_id"], first_decision["id"])
        self.assertEqual(self.service.get_review_packet(first["id"])["request"]["review_status"], "Superseded")
        self.assertTrue(_has_current_qualified_decision(self.company["id"], db_path=self.db))
        with connect_database(self.db) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO qualification_active_decisions(company_id, decision_id, activated_at) VALUES (?, ?, '2026-11-16T10:00:00Z')",
                    (self.company["id"], first_decision["id"]),
                )

    def test_rejection_is_authenticated_and_does_not_promote_company(self):
        request = self.submit()
        self.view(request["id"])
        rejected = self.service.reject(request["id"], reason="Synthetic reviewer rejected this proposal.")
        self.assertEqual(rejected["event_type"], "Rejected")
        self.assertEqual(self.service.get_review_packet(request["id"])["request"]["review_status"], "Rejected")
        self.assertIsNone(get_company(self.company["id"], db_path=self.db)["qualification_status"])

    def test_request_more_evidence_preserves_pending_state_without_promotion(self):
        request = self.submit()
        self.view(request["id"])
        updated = self.service.request_more_evidence(request["id"], requested_information=["Provide a current project status source."])
        self.assertEqual(updated["review_status"], "Pending Review")
        self.assertIn("Evidence Requested", [item["event_type"] for item in self.service.get_review_packet(request["id"])["events"]])
        self.assertIsNone(get_company(self.company["id"], db_path=self.db)["qualification_status"])

    def test_decision_and_review_event_history_is_append_only(self):
        request = self.submit()
        self.view(request["id"])
        decision = self.service.approve(request["id"])
        with connect_database(self.db) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE qualification_decisions SET final_status = 'Disqualified' WHERE id = ?", (decision["id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM qualification_decisions WHERE id = ?", (decision["id"],))
            event_id = connection.execute("SELECT id FROM qualification_review_events WHERE request_id = ? LIMIT 1", (request["id"],)).fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM qualification_review_events WHERE id = ?", (event_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE qualification_review_requests SET proposed_assessment_json = '{}' WHERE id = ?", (request["id"],))

    def test_transaction_rolls_back_decision_when_company_update_fails(self):
        request = self.submit()
        self.view(request["id"])
        with connect_database(self.db) as connection:
            connection.execute("CREATE TRIGGER fail_qualification_update BEFORE UPDATE OF qualification_status ON companies BEGIN SELECT RAISE(ABORT, 'synthetic rollback'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.service.approve(request["id"])
        self.assertEqual(self.service.decision_history(self.company["id"]), [])
        self.assertEqual(self.service.get_review_packet(request["id"])["request"]["review_status"], "Pending Review")

    def test_v1_migration_preserves_company_project_and_evidence_ids(self):
        legacy = self.root / "legacy.db"
        connection = sqlite3.connect(legacy)
        connection.execute("PRAGMA foreign_keys = ON")
        schema = SCHEMA_PATH.read_text(encoding="utf-8")
        connection.executescript(f"BEGIN IMMEDIATE;\n{schema}\nPRAGMA user_version=1;\nCOMMIT;")
        connection.close()
        old_company = create_company("Legacy Synthetic Developer", db_path=legacy)
        old_project = create_project(old_company["id"], "Legacy Project", db_path=legacy)
        old_evidence = {"id": str(uuid.uuid4())}
        with connect_database(legacy) as connection:
            connection.execute(
                """INSERT INTO source_evidence
                   (id, company_id, project_id, source_url, claim_supported, evidence_type, date_accessed, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (old_evidence["id"], old_company["id"], old_project["id"], "https://legacy.example.test",
                 "Legacy evidence", "Synthetic", "2026-11-16T10:00:00Z", "2026-11-16T10:00:00Z"),
            )
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(connection.execute("SELECT id FROM companies").fetchone()[0], old_company["id"])
            self.assertEqual(connection.execute("SELECT id FROM projects").fetchone()[0], old_project["id"])
            self.assertEqual(connection.execute("SELECT id FROM source_evidence").fetchone()[0], old_evidence["id"])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO qualification_review_requests(id,company_id,idempotency_key,review_status,proposed_status,proposed_facts_json,proposed_assessment_json,facts_fingerprint,rules_version,rules_fingerprint,evidence_fingerprint,project_ids_json,evidence_ids_json,company_snapshot_json,created_at,updated_at) VALUES('bad','missing','k','Pending Review','Qualified','[]','{}','f','1','f','f','[]','[]','{}','now','now')")

    def test_repeated_schema_initialization_is_idempotent(self):
        initialize_database(self.db)
        initialize_database(self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(connection.execute("SELECT count(*) FROM companies").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='qualification_decisions'").fetchone()[0], 1)

    def test_review_decisions_and_events_cannot_cross_company_boundaries(self):
        request = self.submit()
        other = create_company("Synthetic Unrelated Company LLC", db_path=self.db)
        with connect_database(self.db) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO qualification_review_events(id,request_id,company_id,event_type,details_json,created_at) VALUES('bad-event',?,?, 'Rejected','{}','2026-11-16T10:00:00Z')",
                    (request["id"], other["id"]),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """INSERT INTO qualification_decisions(
                           id,request_id,company_id,event_type,final_status,reviewer_identity_ref,decided_at,
                           rules_version,rules_fingerprint,evidence_fingerprint,project_ids_json,evidence_ids_json,
                           decision_reasons_json
                       ) VALUES('bad-decision',?,?,'Rejected','Rejected','synthetic:reviewer','2026-11-16T10:00:00Z',
                                '1.0.0','rules','evidence','[]','[]','{}')""",
                    (request["id"], other["id"]),
                )

    def test_incomplete_migration_rolls_back_and_can_be_retried(self):
        legacy = self.root / "incomplete.db"
        connection = sqlite3.connect(legacy)
        connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
        connection.execute("CREATE TABLE qualification_decisions(id TEXT PRIMARY KEY)")
        connection.commit()
        connection.close()
        with self.assertRaises(sqlite3.OperationalError):
            initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='qualification_review_requests'").fetchone()[0], 0)
            connection.execute("DROP TABLE qualification_decisions")
        initialize_database(legacy)
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='qualification_review_requests'").fetchone()[0], 1)

    def test_production_contact_writes_and_qualification_persistence_stay_disabled(self):
        with self.assertRaises(QualificationPersistenceRejected):
            persist_qualification({"qualification_status": "Qualified"}, db_path=self.db)
        with self.assertRaises(PermissionError):
            create_contact(self.company["id"], full_name="Synthetic Person", db_path=self.db)
        with self.assertRaises(PermissionError):
            add_source_evidence(self.company["id"], "https://synthetic.example.test/person", "Synthetic person evidence", "identity", "2026-11-16T10:00:00Z", contact_id="forged-contact", db_path=self.db)
        with self.assertRaises(PermissionError):
            record_enrichment_attempt(self.company["id"], "Synthetic", "contact_lookup", "Failed", contact_id="forged-contact", db_path=self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)

    def test_forged_qualified_column_and_json_do_not_authorize_contacts(self):
        with connect_database(self.db) as connection:
            connection.execute("UPDATE companies SET qualification_status='Qualified', qualification_reason=? WHERE id=?",
                               ('{"authorized":true}', self.company["id"]))
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db))
        self.assertFalse(_has_current_qualified_decision(self.company["id"], db_path=self.db))

    def test_invalidation_removes_active_eligibility_and_preserves_history(self):
        request = self.submit()
        self.view(request["id"])
        approved = self.service.approve(request["id"])
        self.auth.mark_decision_packet_viewed(self.service.get_active_decision_packet(self.company["id"]))
        invalidated = self.service.invalidate_active_decision(self.company["id"], reason="Synthetic evidence was withdrawn.")
        self.assertEqual(invalidated["event_type"], "Invalidated")
        self.assertEqual(invalidated["prior_decision_id"], approved["id"])
        self.assertFalse(_has_current_qualified_decision(self.company["id"], db_path=self.db))
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db))
        self.assertEqual(len(self.service.decision_history(self.company["id"])), 2)

    def test_contact_discovery_allows_authorized_synthetic_only_under_test_gate(self):
        request = self.submit()
        self.view(request["id"])
        self.service.approve(request["id"])
        person_url = "https://www.linkedin.com/in/synthetic-northstar-reviewer"
        person_evidence = []
        for kind in ("identity", "employment", "responsibilities"):
            person_evidence.append({
                "evidence_type": kind,
                "source_url": f"https://synthetic.example.test/contact/{kind}",
                "claim_supported": f"Synthetic evidence for {kind}.",
                "source_accessed_at": "2026-11-16T10:00:00Z",
                "published_at": "2026-11-16",
                "full_name": "Synthetic Reviewer",
                "profile_url": person_url,
                "job_title": "VP of Development",
                "company_name": self.company["company_name"],
                "company_domain": "northstar.example.test",
                "employer_relation": "exact",
                "employment_status": "current",
                "responsibilities": "Leads real estate development projects and development strategy.",
            })
        provider = FixturePeopleProvider([{
            "full_name": "Synthetic Reviewer", "job_title": "VP of Development",
            "company_name": self.company["company_name"], "company_website": "northstar.example.test",
            "linkedin_url": person_url, "email": "must-ignore@example.test", "phone": "555-0100",
        }])
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=lambda cid, *, db_path, rules=None: _has_current_qualified_decision(cid, db_path=db_path)):
            result = discover_contacts({"company_id": self.company["id"]}, db_path=self.db, provider=provider,
                                       evidence_by_profile={"linkedin.com/in/synthetic-northstar-reviewer": person_evidence}, today=AS_OF.date())
        self.assertEqual(provider.calls, 1)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["candidates"]), 1)
        self.assertNotIn("email_address", result["candidates"][0])

    def test_changed_or_revoked_approval_cannot_advance_synthetic_gate(self):
        request = self.submit()
        self.view(request["id"])
        self.service.approve(request["id"])
        self.auth.mark_decision_packet_viewed(self.service.get_active_decision_packet(self.company["id"]))
        self.service.invalidate_active_decision(self.company["id"], reason="Synthetic revocation.")
        provider = FixturePeopleProvider([])
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=lambda cid, *, db_path, rules=None: _has_current_qualified_decision(cid, db_path=db_path)):
            result = discover_contacts({"company_id": self.company["id"]}, db_path=self.db, provider=provider)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(provider.calls, 0)

    def test_existing_pilot_company_is_read_only_and_cannot_be_approved_from_insufficient_evidence(self):
        pilot = Path(__file__).resolve().parents[1] / "data" / "company_discovery_pilot.db"
        if not pilot.exists():
            self.skipTest("Local ignored pilot database is unavailable in this environment.")
        connection = sqlite3.connect(f"file:{pilot.resolve()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute("SELECT id FROM companies ORDER BY id LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            company_row = connection.execute("SELECT * FROM companies WHERE id = ?", (row[0],)).fetchone()
            company = dict(company_row)
            project_rows = connection.execute("SELECT * FROM projects WHERE company_id = ?", (row[0],)).fetchall()
            evidence_rows = connection.execute("SELECT * FROM source_evidence WHERE company_id = ?", (row[0],)).fetchall()
            result = evaluate_qualification(company, [dict(item) for item in project_rows],
                                            [dict(item) for item in evidence_rows], [],
                                            evaluated_at=AS_OF)
            self.assertEqual(result["qualification_status"], "Needs Review")
            self.assertEqual(result["provisional_rule_outcome"], "Needs Review")
            self.assertFalse(can_discover_contacts(row[0], db_path=pilot))
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
