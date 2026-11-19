"""Evidence capture and migration regressions on disposable fictional databases."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import MIGRATIONS_DIR, connect_database, initialize_database
from gtm_engine.database_admin import inspect_database
from gtm_engine.evidence_capture import (
    DocumentedValue, EvidenceVerificationDenied, ProjectClaims, SourceCapture, StaleEvidenceError,
    assess_evidence, capture_history, capture_source, verify_evidence,
)
from gtm_engine.qualification import (
    QualificationReviewService, ReviewAuthorizationDenied, can_discover_contacts, evaluate_company,
)
from gtm_engine.repository import add_source_evidence, create_company, create_project


class EvidenceCaptureTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.db = Path(storage.name) / "evidence.db"
        initialize_database(self.db)
        self.company = create_company("Fictional North Development LLC", db_path=self.db)
        self.company_id = self.company["id"]
        self.project = create_project(self.company_id, "Fictional North Garden", db_path=self.db)
        self.project_id = self.project["id"]
        self.capture = SourceCapture(
            company_id=self.company_id, company_name=self.company["company_name"],
            project_id=self.project_id,
            project=ProjectClaims(
                self.project["project_name"], developer_relationship="direct developer",
                documented_value=DocumentedValue(6_100_000, "USD", "total_development_cost"),
                stage="construction", status="active", stage_status_as_of="2025-03-05",
            ),
            source_type="municipal filing", source_url="https://records.example.test/north?document=17",
            final_url="https://records.example.test/archive/17", source_title="Fictional Project Filing",
            publisher="Fictional City", source_identifier="case-17", excerpt_locator="page 2",
            excerpt="Fictional North Development LLC is the developer. Total development cost is USD 6,100,000.",
            published_at="2025-03-06", retrieved_at="2025-03-07T01:02:03.543210Z",
            artifact_ref="fictional_17",
        )

    def save(self, source=None, **kwargs):
        return capture_source(source or self.capture, db_path=self.db, source_bytes=b"fictional filing", **kwargs)

    def assessment(self, **kwargs):
        return assess_evidence(self.company_id, project_id=self.project_id, db_path=self.db, **kwargs)

    def assert_counts(self, citations, revisions):
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM source_evidence").fetchone()[0], citations)
            self.assertEqual(connection.execute("SELECT count(*) FROM evidence_capture_revisions").fetchone()[0], revisions)

    def test_complete_capture_preserves_citation_and_source_details(self):
        row = self.save()
        with connect_database(self.db) as connection:
            citation = connection.execute("SELECT * FROM source_evidence WHERE id=?", (row["evidence_id"],)).fetchone()
        self.assertEqual((citation["company_id"], citation["project_id"]), (self.company_id, self.project_id))
        self.assertEqual(citation["source_url"], self.capture.source_url)
        self.assertEqual(citation["published_at"], self.capture.published_at)
        self.assertEqual(citation["date_accessed"], self.capture.retrieved_at)
        self.assertEqual(citation["claim_supported"], self.capture.excerpt)
        content = row["content"]
        self.assertEqual(content["project"]["documented_value"],
                         {"amount": "6100000", "currency": "USD", "basis": "total_development_cost"})
        self.assertEqual(content["publisher"], self.capture.publisher)
        self.assertEqual(content["final_url"], self.capture.final_url)
        self.assertEqual(content["source_sha256"], hashlib.sha256(b"fictional filing").hexdigest())
        self.assertEqual(self.assessment()["revisions"], [row])
        self.assertEqual(row["verification_status"], "Pending Review")
        self.assertFalse(row["independently_verified"])

    def test_company_level_capture_keeps_project_null(self):
        row = self.save(replace(self.capture, project_id=None, project=None,
                                us_business_presence=True, eligible_prospect_entity=True))
        result = assess_evidence(self.company_id, db_path=self.db)
        self.assertIsNone(row["content"]["project_id"])
        self.assertEqual(result["revisions"], [row])
        self.assertEqual(result["verification_status"], "Pending Review")

    def test_missing_project_value_preserves_null_and_holds_review(self):
        capture = replace(self.capture, project=replace(self.capture.project, documented_value=None))
        row = self.save(capture)
        self.assertIsNone(row["content"]["project"]["documented_value"])
        self.assertEqual(row["verification_status"], "Needs Review")
        self.assertIn("documented_value_missing", self.assessment()["issues"])
        with connect_database(self.db) as connection:
            self.assertIsNone(connection.execute("SELECT project_value_usd FROM projects").fetchone()[0])
        result = evaluate_company(self.company_id, db_path=self.db)
        self.assertEqual(result["provisional_rule_outcome"], "Needs Review")

    def test_non_usd_and_missing_source_bytes_remain_in_review(self):
        capture = replace(self.capture, artifact_ref=None,
                          project=replace(self.capture.project, documented_value=DocumentedValue(7_000_000, "CAD", "cost")))
        row = capture_source(capture, db_path=self.db)
        self.assertEqual(row["content"]["project"]["documented_value"]["currency"], "CAD")
        self.assertEqual(self.assessment()["issues"], ["documented_usd_value_missing", "source_artifact_missing"])

    def test_conflicting_current_sources_are_retained_but_cannot_advance(self):
        first = self.save()
        second = self.save(replace(
            self.capture, source_identifier="case-18",
            project=replace(self.capture.project, documented_value=DocumentedValue(4_900_000, "USD", "total_development_cost"),
                            stage="completed", status="inactive"),
        ))
        result = self.assessment()
        self.assertEqual(result["verification_status"], "Needs Review")
        self.assertEqual(result["issues"], ["documented_value_conflict", "stage_conflict", "status_conflict"])
        self.assertEqual({row["evidence_id"] for row in result["revisions"]}, {first["evidence_id"], second["evidence_id"]})
        self.assertFalse(result["independently_verified"])
        self.assertFalse(can_discover_contacts(self.company_id, db_path=self.db))

    def test_mismatched_entities_and_unsafe_metadata_fail_before_writes(self):
        other = create_company("Fictional Other Development Inc.", db_path=self.db)
        for candidate, message in (
            (replace(self.capture, company_id=other["id"], company_name=other["company_name"]), "does not belong"),
            (replace(self.capture, company_name=other["company_name"]), "legal identity"),
            (replace(self.capture, project=replace(self.capture.project, project_name="Different project")), "project identity"),
            (replace(self.capture, final_url="https://records.example.test/?access_token=dummy"), "credential-free"),
            (replace(self.capture, final_url="https://records.example.test/#token=dummy"), "credential-free"),
            (replace(self.capture, retrieved_at="2025-03-07T01:00:00"), "UTC timestamp"),
            (replace(self.capture, excerpt="   "), "nonempty"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.save(candidate)
        self.assert_counts(0, 0)

    def test_concurrent_duplicate_captures_return_one_revision(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: self.save(), range(2)))
        self.assertEqual(results[0], results[1])
        duplicate = self.save(replace(self.capture, retrieved_at="2025-03-08T00:00:00Z"))
        self.assertEqual(duplicate, results[0])
        self.assert_counts(1, 1)

    def test_newer_duplicate_prevents_an_older_changed_capture(self):
        first = self.save()
        snapshot = self.assessment()["snapshot_fingerprint"]
        self.assertEqual(self.save(replace(self.capture, retrieved_at="2025-03-09T00:00:00Z")), first)
        older_change = replace(self.capture, retrieved_at="2025-03-08T00:00:00Z", excerpt="Older changed source.")
        with self.assertRaises(StaleEvidenceError):
            self.save(older_change, expected_previous_id=first["evidence_id"])
        self.assertEqual(self.assessment(expected_fingerprint=snapshot)["revisions"], [first])
        newer_change = replace(older_change, retrieved_at="2025-03-10T00:00:00Z")
        self.save(newer_change, expected_previous_id=first["evidence_id"])
        with connect_database(self.db) as connection:
            observations = connection.execute("SELECT * FROM evidence_capture_observations").fetchall()
            self.assertEqual([tuple(row) for row in observations],
                             [(first["evidence_id"], "2025-03-09T00:00:00.000000Z")])
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM evidence_capture_observations WHERE evidence_id=?", (first["evidence_id"],))
        self.assert_counts(2, 2)

    def test_competing_revisions_cannot_both_append_to_one_predecessor(self):
        first = self.save()

        def try_revision(index):
            capture = replace(self.capture, retrieved_at=f"2025-03-0{index}T00:00:00Z",
                              excerpt=f"Revision {index} from a fictional source.")
            try:
                return self.save(capture, expected_previous_id=first["evidence_id"])
            except StaleEvidenceError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            committed = [row for row in workers.map(try_revision, (8, 9)) if row is not None]
        self.assertEqual(len(committed), 1)
        self.assertEqual(capture_history(first["evidence_id"], db_path=self.db), [first, committed[0]])
        self.assert_counts(2, 2)

    def test_same_named_projects_need_a_unique_supported_location(self):
        first = self.save()
        snapshot = self.assessment()["snapshot_fingerprint"]
        other = create_project(self.company_id, self.project["project_name"], project_location="Fictional West District",
                               db_path=self.db)
        with self.assertRaisesRegex(ValueError, "project identity is ambiguous"):
            self.save(replace(self.capture, project_id=other["id"]))
        self.assertIn("stored_entity_identity_changed", self.assessment()["issues"])
        with self.assertRaises(StaleEvidenceError):
            self.assessment(expected_fingerprint=snapshot)
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_location=? WHERE id=?",
                               ("Fictional East District", self.project_id))
        located = replace(self.capture, project_id=other["id"],
                          project=replace(self.capture.project, project_location="Fictional West District"))
        self.assertEqual(self.save(located)["content"]["project_id"], other["id"])
        self.assertEqual(capture_history(first["evidence_id"], db_path=self.db), [first])

    def test_duplicate_legal_names_cannot_cross_company_scope(self):
        other = create_company(
            self.company["company_name"], company_website="https://different.example.test", db_path=self.db,
        )
        ambiguous = replace(self.capture, company_id=other["id"], project_id=None, project=None)
        with self.assertRaisesRegex(ValueError, "company name is ambiguous"):
            self.save(ambiguous)
        self.assert_counts(0, 0)

    def test_unknown_publication_date_is_null_and_a_later_date_changes_fingerprint(self):
        initial = self.save(replace(self.capture, published_at=None))
        self.assertIsNone(initial["content"]["published_at"])
        with connect_database(self.db) as connection:
            citation = connection.execute("SELECT published_at FROM source_evidence WHERE id=?",
                                          (initial["evidence_id"],)).fetchone()
        self.assertIsNone(citation[0])
        updated = self.save(replace(self.capture, retrieved_at="2025-03-08T00:00:00Z"),
                            expected_previous_id=initial["evidence_id"])
        self.assertNotEqual(updated["content_fingerprint"], initial["content_fingerprint"])

    def test_revisions_bind_legacy_review_packet_and_stale_capture_cannot_replay(self):
        first = self.save()
        original = self.assessment()
        service = QualificationReviewService(self.db)
        request = service.submit_review_request(self.company_id, (), idempotency_key="fictional-first-review")
        self.assertTrue(service.get_review_packet(request["id"])["snapshot_matches_current_records"])
        revised_capture = replace(self.capture, excerpt="Corrected fictional filing excerpt.",
                                  retrieved_at="2025-03-08T00:00:00Z")
        revised = self.save(revised_capture, expected_previous_id=first["evidence_id"])
        self.assertNotEqual(first["content_fingerprint"], revised["content_fingerprint"])
        self.assertEqual(revised["previous_evidence_id"], first["evidence_id"])
        self.assertEqual(capture_history(first["evidence_id"], db_path=self.db), [first, revised])
        self.assertEqual(self.assessment()["revisions"], [revised])
        self.assertFalse(service.get_review_packet(request["id"])["snapshot_matches_current_records"])
        with self.assertRaises(StaleEvidenceError):
            verify_evidence(self.company_id, project_id=self.project_id, db_path=self.db,
                            expected_fingerprint=original["snapshot_fingerprint"])
        with self.assertRaises(StaleEvidenceError):
            self.save(self.capture, expected_previous_id=revised["evidence_id"])
        with self.assertRaises(StaleEvidenceError):
            self.save(replace(self.capture, retrieved_at="2025-03-09T00:00:00Z"),
                      expected_previous_id=first["evidence_id"])
        reverted = self.save(replace(self.capture, retrieved_at="2025-03-09T00:00:00Z"),
                             expected_previous_id=revised["evidence_id"])
        self.assertEqual(reverted["content_fingerprint"], first["content_fingerprint"])
        self.assertNotEqual(original["snapshot_fingerprint"], self.assessment()["snapshot_fingerprint"])
        self.assert_counts(3, 3)

    def test_saved_project_change_also_stales_assessment(self):
        self.save()
        snapshot = self.assessment()["snapshot_fingerprint"]
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_name=? WHERE id=?", ("Renamed Project", self.project_id))
        with self.assertRaises(StaleEvidenceError):
            self.assessment(expected_fingerprint=snapshot)
        self.assertIn("stored_entity_identity_changed", self.assessment()["issues"])

    def test_revision_insert_failure_rolls_back_both_records(self):
        first = self.save()
        with connect_database(self.db) as connection:
            connection.execute("""CREATE TRIGGER test_capture_failure BEFORE INSERT ON evidence_capture_revisions
                                  BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        corrected = replace(self.capture, excerpt="Corrected excerpt.", retrieved_at="2025-03-08T00:00:00Z")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected failure"):
            self.save(corrected, expected_previous_id=first["evidence_id"])
        self.assert_counts(1, 1)
        self.assertEqual(self.assessment()["revisions"], [first])

    def test_capture_cannot_be_promoted_or_used_as_a_legacy_attestation(self):
        row = self.save()
        snapshot = self.assessment()["snapshot_fingerprint"]
        with self.assertRaises(EvidenceVerificationDenied):
            verify_evidence(self.company_id, project_id=self.project_id, db_path=self.db, expected_fingerprint=snapshot)
        with self.assertRaises(TypeError):
            verify_evidence(self.company_id, project_id=self.project_id, db_path=self.db,
                            expected_fingerprint=snapshot, authorized=True)
        fake_facts = [{"evidence_id": row["evidence_id"], "entity_id": self.project_id,
                       "fact": "project_developer_identity", "value": True, "reviewed": True}]
        result = evaluate_company(self.company_id, db_path=self.db, reviewed_facts=fake_facts)
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["provisional_rule_outcome"], "Needs Review")
        self.assertNotIn(row["evidence_id"], result["evidence_ids"])
        service = QualificationReviewService(self.db)
        request = service.submit_review_request(self.company_id, fake_facts, idempotency_key="fake-approval")
        with self.assertRaises(ReviewAuthorizationDenied):
            service.approve(request["id"])
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM qualification_decisions").fetchone()[0], 0)
            self.assertIsNone(connection.execute("SELECT qualification_status FROM companies").fetchone()[0])

    def test_legacy_provisional_fit_cannot_override_a_pending_capture(self):
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_stage='construction' WHERE id=?", (self.project_id,))
        company_source = add_source_evidence(
            self.company_id, "https://legacy.example.test/company", "Fictional company facts.",
            "company_discovery", "2025-03-07T00:00:00Z", db_path=self.db,
        )
        project_source = add_source_evidence(
            self.company_id, "https://legacy.example.test/project", "Fictional project facts.",
            "project_research", "2025-03-07T00:00:00Z", project_id=self.project_id, db_path=self.db,
        )
        facts = [
            {"fact": fact, "value": value, "reviewed": True, "entity_id": self.company_id,
             "evidence_id": company_source["id"]}
            for fact, value in (
                ("us_business_presence", True), ("eligible_prospect_entity", "independent developer"),
                ("direct_development_involvement", "direct"),
            )
        ]
        facts.extend(
            {"fact": fact, "value": value, "reviewed": True, "entity_id": self.project_id,
             "evidence_id": project_source["id"], "current": True, "currency": "USD",
             "value_type": "total_development_cost"}
            for fact, value in (
                ("project_developer_identity", True), ("project_stage", "construction"),
                ("project_current_status", True), ("direct_development_involvement", "direct"),
                ("project_total_development_value_usd", 6_100_000),
            )
        )
        before = evaluate_company(self.company_id, db_path=self.db, reviewed_facts=facts)
        self.assertEqual(before["provisional_rule_outcome"], "Qualified")
        self.save()
        after = evaluate_company(self.company_id, db_path=self.db, reviewed_facts=facts)
        self.assertEqual(after["provisional_rule_outcome"], "Needs Review")
        self.assertEqual(after["qualifying_project_ids"], [])
        self.assertFalse(after["eligible_for_contact_discovery"])

    def test_revision_and_citation_guards_reject_update_delete_and_replace(self):
        revision = self.save()
        evidence_id = revision["evidence_id"]
        with connect_database(self.db) as connection:
            for sql in (
                "UPDATE evidence_capture_revisions SET verification_status='Verified' WHERE evidence_id=?",
                "DELETE FROM evidence_capture_revisions WHERE evidence_id=?",
                "INSERT OR REPLACE INTO evidence_capture_revisions SELECT * FROM evidence_capture_revisions WHERE evidence_id=?",
                "UPDATE source_evidence SET date_accessed='2025-01-01T00:00:00Z' WHERE id=?",
                "DELETE FROM source_evidence WHERE id=?",
                "INSERT OR REPLACE INTO source_evidence SELECT * FROM source_evidence WHERE id=?",
            ):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(sql, (evidence_id,))
        self.assertEqual(self.assessment()["revisions"], [revision])


class EvidenceMigrationTests(unittest.TestCase):
    def test_v8_upgrade_rollback_reinitialization_and_legacy_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "v8.db"
            with patch("gtm_engine.database.SCHEMA_VERSION", 8):
                initialize_database(database)
            company = create_company("Fictional Legacy Development LLC", db_path=database)
            citation = add_source_evidence(company["id"], "https://legacy.example.test/source", "Fictional citation.",
                                           "company_discovery", "2025-03-07T00:00:00Z", db_path=database)
            original = next(MIGRATIONS_DIR.glob("0009_*.sql"))
            (root / original.name).write_text(original.read_text(encoding="utf-8") + "\nINVALID SQL;", encoding="utf-8")
            with patch("gtm_engine.database.MIGRATIONS_DIR", root), self.assertRaises(sqlite3.OperationalError):
                initialize_database(database)
            with connect_database(database) as connection:
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 8)
                self.assertIsNone(connection.execute(
                    "SELECT name FROM sqlite_schema WHERE name GLOB 'evidence_capture_*'"
                ).fetchone())
            initialize_database(database)
            initialize_database(database)
            report = inspect_database(database)
            self.assertTrue(report["valid"])
            self.assertEqual(report["schema_version"], 11)
            with connect_database(database) as connection:
                self.assertEqual(dict(connection.execute("SELECT * FROM source_evidence WHERE id=?",
                                                         (citation["id"],)).fetchone()), citation)
                connection.execute("DROP TRIGGER evidence_capture_no_update")
            self.assertFalse(inspect_database(database)["valid"])
            with self.assertRaisesRegex(RuntimeError, "missing required evidence capture"):
                initialize_database(database)


if __name__ == "__main__":
    unittest.main()
