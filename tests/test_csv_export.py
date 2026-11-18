"""Offline CSV-export tests; all records use fictional identities and disposable databases."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.contacts.evidence import EMPLOYMENT_FRESHNESS_DAYS
from gtm_engine.database import connect_database, initialize_database
from gtm_engine.export import EXPORT_FILES, ExportSnapshotChanged, export_csvs
from gtm_engine.export.csv_utils import safe_cell
from gtm_engine.export.service import _read_only_connection
from gtm_engine.quality.engine import assess_database, export_ready_queue
from gtm_engine.repository import add_source_evidence, create_company, create_contact, create_project
from gtm_engine.verification.eligibility import load_candidate_context


def stamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class CsvExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "synthetic-export.db"
        self.out = self.root / "out"
        initialize_database(self.db)
        self.when = stamp()
        self.today = datetime.now(timezone.utc).date().isoformat()

    def tearDown(self):
        self.temp.cleanup()

    def company(self, name="Northstar Development LLC", domain="northstar.example.test", *, qualification_status="Qualified"):
        return create_company(name, company_website=f"https://{domain}/", company_location="Synthetic City, TX, US",
                              business_classification="Real estate development company",
                              qualification_status=qualification_status, db_path=self.db)

    def add_company_evidence(self, company):
        return add_source_evidence(
            company["id"], "https://sources.example.test/northstar/company", "Synthetic US developer identity.",
            "company_discovery", self.when, published_at=self.today,
            evidence_metadata={"us_business_presence": True, "direct_development_involvement": "direct",
                               "prospect_entity_type": "independent developer"}, db_path=self.db,
        )

    def add_project(self, company, *, name="Riverfront Residences", value=6_000_000, evidence=True):
        project = create_project(
            company["id"], name, project_type="Multifamily", project_location="Synthetic City, TX",
            project_stage="construction", project_value_usd=value, project_status="Active construction",
            development_involvement="Direct developer", db_path=self.db,
        )
        if evidence:
            add_source_evidence(
                company["id"], f"https://sources.example.test/projects/{project['id']}",
                "Synthetic source documents the named project, value, stage, and direct role.",
                "project_research", self.when, project_id=project["id"], published_at=self.today,
                evidence_metadata={"amount": value, "currency": "USD", "value_type": "total_project_cost",
                                   "current_status": True, "development_involvement": "direct"}, db_path=self.db,
            )
        return project

    def add_qualification_decision(self, company, projects):
        request_id, decision_id = str(uuid.uuid4()), str(uuid.uuid4())
        evidence_ids = [row[0] for row in self._query(
            "SELECT id FROM source_evidence WHERE company_id=? ORDER BY id", (company["id"],))]
        project_ids = [item["id"] for item in projects]
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO qualification_review_requests(
                   id,company_id,idempotency_key,review_status,proposed_status,proposed_facts_json,
                   proposed_assessment_json,facts_fingerprint,rules_version,rules_fingerprint,
                   evidence_fingerprint,project_ids_json,evidence_ids_json,company_snapshot_json,created_at,updated_at
                   ) VALUES(?,?,?,'Pending Review','Qualified','{}','{}',?,'synthetic-rules-v1',?,?,?,?,'{}',?,?)""",
                (request_id, company["id"], request_id, "a" * 64, "b" * 64, "c" * 64,
                 json.dumps(project_ids), json.dumps(evidence_ids), self.when, self.when),
            )
            connection.execute(
                """INSERT INTO qualification_decisions(
                   id,request_id,company_id,event_type,final_status,reviewer_identity_ref,decided_at,
                   rules_version,rules_fingerprint,evidence_fingerprint,project_ids_json,evidence_ids_json,
                   decision_reasons_json,prior_decision_id
                   ) VALUES(?,?,?,'Approved','Qualified','synthetic-test-reviewer',?,'synthetic-rules-v1',?,?, ?, ?, '[]',NULL)""",
                (decision_id, request_id, company["id"], self.when, "b" * 64, "c" * 64,
                 json.dumps(project_ids), json.dumps(evidence_ids)),
            )
            connection.execute(
                "UPDATE qualification_review_requests SET review_status='Approved',updated_at=? WHERE id=?",
                (self.when, request_id),
            )
            connection.execute(
                "INSERT INTO qualification_active_decisions(company_id,decision_id,activated_at) VALUES(?,?,?)",
                (company["id"], decision_id, self.when),
            )

    def _query(self, sql, params=()):
        with connect_database(self.db) as connection:
            return connection.execute(sql, params).fetchall()

    def add_contact_and_candidate(self, company, *, verification_status="Valid", identity_approved=True,
                                  email="ada@northstar.example.test", provenance=True, legacy_attempt=False,
                                  actual_cost=0.006):
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            contact = create_contact(company["id"], full_name="Ada Lovelace", job_title="VP of Development",
                                     linkedin_url="https://www.linkedin.com/in/ada-lovelace", db_path=self.db)
            common = {"full_name": "Ada Lovelace", "company_name": company["company_name"],
                      "company_domain": company["normalized_domain"], "job_title": "VP of Development",
                      "employer_relation": "exact"}
            facts = [
                ("contact_identity", {"full_name": "Ada Lovelace", "profile_url": contact["linkedin_url"]}),
                ("contact_employment", {**common, "employment_status": "current"}),
                ("contact_responsibilities", {"job_title": "VP of Development",
                                               "responsibilities": "Leads real estate development projects."}),
                ("contact_email_ownership", {**common, "employment_status": "current",
                    "email_sha256": hashlib.sha256(email.casefold().encode()).hexdigest()}),
            ]
            evidence_ids = []
            for index, (kind, metadata) in enumerate(facts):
                row = add_source_evidence(
                    company["id"], f"https://sources.example.test/people/ada/{index}",
                    "Synthetic source supports this person and employer fact.", kind, self.when,
                    contact_id=contact["id"], published_at=self.today, evidence_metadata=metadata, db_path=self.db,
                )
                evidence_ids.append(row["id"])
        run_id, attempt_id, candidate_id = (str(uuid.uuid4()) for _ in range(3))
        input_hash = "d" * 64
        provenance_json = json.dumps({"provider_id": "synthetic-provider", "tool_id": "synthetic-email-tool",
                                      "input_fingerprint": input_hash}) if provenance else "{}"
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO email_enrichment_runs(id,contact_id,company_id,authorization_ref,scope_fingerprint,
                   status,approved_limit_usd,per_call_limit_usd,max_attempts,created_at,updated_at)
                   VALUES(?,?,?,'test-only',?,'Completed',0.1,0.1,1,?,?)""",
                (run_id, contact["id"], company["id"], "e" * 64, self.when, self.when),
            )
            connection.execute(
                """INSERT INTO email_enrichment_attempts(id,run_id,contact_id,company_id,attempt_number,
                   provider_id,tool_id,input_fingerprint,attempt_status,estimated_cost_usd,actual_cost_usd,
                   started_at,completed_at,error_code) VALUES(?,?,?, ?,1,'synthetic-provider','synthetic-email-tool',
                   ?,'Candidate',0.02,?,?,?,NULL)""",
                (attempt_id, run_id, contact["id"], company["id"], input_hash, actual_cost, self.when, self.when),
            )
            connection.execute(
                """INSERT INTO email_enrichment_candidates(id,attempt_id,contact_id,company_id,email_address,
                   review_status,provider_email_status,match_reason,provenance_json,created_at)
                   VALUES(?,?,?, ?,?,'Needs Review','unknown','synthetic fixture',?,?)""",
                (candidate_id, attempt_id, contact["id"], company["id"], email, provenance_json, self.when),
            )
        context = load_candidate_context(candidate_id, db_path=self.db)
        evidence_fp = context["identity_assessment"].evidence_fingerprint
        request_id, verification_id = str(uuid.uuid4()), str(uuid.uuid4())
        normalized = verification_status
        eligible = int(normalized == "Valid" and identity_approved)
        identity = "Matched" if identity_approved else "Needs Review"
        decision = "Eligible for Policy Approval" if eligible else ("Rejected" if normalized == "Invalid" else "Needs Review")
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO email_verification_requests(id,candidate_id,contact_id,company_id,provider_id,
                   tool_id,idempotency_key,input_fingerprint,evidence_fingerprint,status,created_at)
                   VALUES(?,?,?,?,'synthetic-verifier','synthetic-verify-tool',?,?,?,'Running',?)""",
                (request_id, candidate_id, contact["id"], company["id"], "f" * 64, "a" * 64, evidence_fp, self.when),
            )
            connection.execute(
                """INSERT INTO email_verification_records(id,request_id,candidate_id,contact_id,company_id,
                   provider_id,tool_id,idempotency_key,input_fingerprint,policy_version,verification_status,
                   provider_classification_json,raw_response_json,verification_evidence_json,evidence_fingerprint,
                   identity_match_status,decision_status,eligible_for_policy_approval,error_code,estimated_cost_usd,
                   actual_cost_usd,created_at) VALUES(?,?,?,?,?,'synthetic-verifier','synthetic-verify-tool',?, ?,
                   'synthetic-policy-v1',?,'{}',NULL,?,?,?, ?, ?,NULL,0.01,0.01,?)""",
                (verification_id, request_id, candidate_id, contact["id"], company["id"], "f" * 64,
                 "a" * 64, normalized, json.dumps({"evidence_ids": evidence_ids}), evidence_fp,
                 identity, decision, eligible, self.when),
            )
            connection.execute("UPDATE email_verification_requests SET status='Completed',completed_at=? WHERE id=?",
                               (self.when, request_id))
        if legacy_attempt:
            with connect_database(self.db) as connection:
                connection.execute(
                    """INSERT INTO enrichment_attempts(id,company_id,contact_id,provider_name,enrichment_type,
                       attempt_status,started_at,completed_at,cost_usd,error_details)
                       VALUES(?,?,?,'legacy-synthetic-provider','email_lookup','Completed',?,?,0.0,NULL)""",
                    (str(uuid.uuid4()), company["id"], contact["id"], self.when, self.when),
                )
        return contact, candidate_id

    def authorize_only_for_test(self):
        stack = ExitStack()
        stack.enter_context(patch("gtm_engine.quality.engine._has_current_qualified_decision", return_value=True))
        stack.enter_context(patch("gtm_engine.quality.engine.can_discover_contacts", return_value=True))
        stack.enter_context(patch("gtm_engine.quality.engine._has_trusted_email_approval", return_value=True))
        return stack

    def make_ready_company(self, name="Northstar Development LLC", domain="northstar.example.test", *,
                           project_values=(6_000_000,), formula_name=False):
        if formula_name:
            name = "=Northstar, \"Synthe\u0301tic\"\nLabs LLC"
        company = self.company(name, domain)
        self.add_company_evidence(company)
        projects = [self.add_project(company, name=f"Riverfront Phase {index + 1}", value=value)
                    for index, value in enumerate(project_values)]
        self.add_qualification_decision(company, projects)
        return company, projects

    def read_csv(self, path):
        with open(path, "r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    def test_all_four_exports_with_test_authorized_synthetic_records(self):
        company, projects = self.make_ready_company()
        self.add_contact_and_candidate(company, legacy_attempt=True, actual_cost=None)
        with self.authorize_only_for_test():
            result = export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(result.row_counts, {
            "qualified_companies.csv": 1, "verified_contacts.csv": 1,
            "needs_review.csv": 0, "enrichment_attempts.csv": 2,
        })
        company_row = self.read_csv(self.out / "qualified_companies.csv")[0]
        self.assertEqual(company_row["qualification_status"], "Qualified")
        self.assertEqual(company_row["project_value_usd"], "6000000.0")
        self.assertIn(projects[0]["id"], company_row["project_evidence_urls_json"])
        contact_row = self.read_csv(self.out / "verified_contacts.csv")[0]
        self.assertEqual(contact_row["work_email"], "ada@northstar.example.test")
        attempts = self.read_csv(self.out / "enrichment_attempts.csv")
        phase7 = next(item for item in attempts if item["record_system"] == "email_enrichment_attempts")
        self.assertEqual(phase7["estimated_cost_usd"], "0.02")
        self.assertEqual(phase7["actual_cost_usd"], "")
        legacy = next(item for item in attempts if item["record_system"] == "legacy_enrichment_attempts")
        self.assertEqual(legacy["legacy_recorded_cost_usd"], "0.0")
        self.assertEqual(legacy["actual_cost_usd"], "")

    def test_read_only_connection_opens_windows_drive_path(self):
        # Create the disposable database on the workspace drive (often D: on
        # Windows); the default temp directory may be on C: and miss this case.
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            db_path = Path(directory) / "windows-drive-export.db"
            initialize_database(db_path)
            connection = _read_only_connection(db_path)
            try:
                self.assertEqual(connection.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute("INSERT INTO companies(id, company_name) VALUES('x','x')")
            finally:
                connection.close()

    def test_current_production_authorization_keeps_completed_files_empty(self):
        company, _ = self.make_ready_company()
        self.add_contact_and_candidate(company)
        result = export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(result.row_counts["qualified_companies.csv"], 0)
        self.assertEqual(result.row_counts["verified_contacts.csv"], 0)
        self.assertEqual(result.row_counts["enrichment_attempts.csv"], 0)
        self.assertGreater(result.row_counts["needs_review.csv"], 0)

    def test_raw_qualified_status_without_authoritative_decision_is_not_exported(self):
        company = self.company(qualification_status="Qualified")
        self.add_company_evidence(company)
        self.add_project(company)
        result = export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(result.row_counts["qualified_companies.csv"], 0)

    def test_missing_project_and_value_stay_in_review(self):
        company = self.company()
        self.add_company_evidence(company)
        self.add_project(company, value=None, evidence=False)
        result = export_csvs(db_path=self.db, output_dir=self.out)
        rows = self.read_csv(self.out / "needs_review.csv")
        self.assertGreater(result.row_counts["needs_review.csv"], 0)
        self.assertIn("NO_INDEPENDENTLY_QUALIFYING_PROJECT", " ".join(row["issue_codes_json"] for row in rows))
        self.assertEqual(result.row_counts["qualified_companies.csv"], 0)

    def test_invalid_project_source_is_separated_from_confirmed_policy_failure(self):
        company = self.company()
        self.add_company_evidence(company)
        project = self.add_project(company, evidence=False)
        add_source_evidence(
            company["id"], "javascript:alert(1)", "Synthetic invalid project source.",
            "project_research", self.when, project_id=project["id"], published_at=self.today,
            evidence_metadata={"amount": 6_000_000, "currency": "USD", "value_type": "total_project_cost",
                               "current_status": True, "development_involvement": "direct"}, db_path=self.db,
        )
        export_csvs(db_path=self.db, output_dir=self.out)
        rows = self.read_csv(self.out / "needs_review.csv")
        project_row = next(row for row in rows if row["record_type"] == "project")
        self.assertEqual(project_row["qa_decision"], "NOT_ELIGIBLE")
        self.assertEqual(project_row["classification"], "evidence_integrity_or_validation_failure")

    def test_multiple_projects_select_highest_qualifying_value_without_merging_evidence(self):
        company, projects = self.make_ready_company(project_values=(6_000_000, 9_000_000))
        with self.authorize_only_for_test():
            export_csvs(db_path=self.db, output_dir=self.out)
        row = self.read_csv(self.out / "qualified_companies.csv")[0]
        self.assertEqual(row["project_name"], "Riverfront Phase 2")
        self.assertEqual(json.loads(row["project_evidence_urls_json"]),
                         [f"https://sources.example.test/projects/{projects[1]['id']}"])

    def test_valid_email_without_identity_ownership_approval_stays_review(self):
        company, _ = self.make_ready_company()
        self.add_contact_and_candidate(company)
        with patch("gtm_engine.quality.engine._has_current_qualified_decision", return_value=True), \
             patch("gtm_engine.quality.engine.can_discover_contacts", return_value=True), \
             patch("gtm_engine.quality.engine._has_trusted_email_approval", return_value=False):
            result = export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(result.row_counts["verified_contacts.csv"], 0)
        rows = self.read_csv(self.out / "needs_review.csv")
        self.assertIn("EMAIL_IDENTITY_UNAPPROVED", " ".join(row["issue_codes_json"] for row in rows))

    def test_invalid_risky_and_unknown_verification_results_are_not_exported(self):
        for status in ("Invalid", "Risky", "Unknown"):
            with self.subTest(status=status):
                self.tearDown()
                self.setUp()
                company, _ = self.make_ready_company()
                self.add_contact_and_candidate(company, verification_status=status)
                with self.authorize_only_for_test():
                    result = export_csvs(db_path=self.db, output_dir=self.out)
                self.assertEqual(result.row_counts["verified_contacts.csv"], 0)

    def test_stale_employment_blocks_export_of_previously_eligible_contact(self):
        company, _ = self.make_ready_company()
        contact, _ = self.add_contact_and_candidate(company)
        with self.authorize_only_for_test():
            original = export_csvs(db_path=self.db, output_dir=self.out)
            self.assertEqual(original.row_counts["verified_contacts.csv"], 1)

            stale_date = datetime.now(timezone.utc).date() - timedelta(days=EMPLOYMENT_FRESHNESS_DAYS + 1)
            with connect_database(self.db) as connection:
                connection.execute(
                    "UPDATE source_evidence SET published_at=? WHERE contact_id=? AND evidence_type='contact_employment'",
                    (stale_date.isoformat(), contact["id"]),
                )

            result = export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(result.row_counts["verified_contacts.csv"], 0)
        self.assertEqual(self.read_csv(self.out / "verified_contacts.csv"), [])
        review = self.read_csv(self.out / "needs_review.csv")
        self.assertTrue(any("CONTACT_EMPLOYMENT_UNVERIFIED" in json.loads(row["issue_codes_json"]) for row in review))

    def test_missing_candidate_provenance_routes_contact_to_review(self):
        company, _ = self.make_ready_company()
        self.add_contact_and_candidate(company, provenance=False)
        with self.authorize_only_for_test():
            result = export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(result.row_counts["verified_contacts.csv"], 0)
        review = self.read_csv(self.out / "needs_review.csv")
        self.assertIn("MISSING_PROVIDER_PROVENANCE", " ".join(row["issue_codes_json"] for row in review))

    def test_changed_source_snapshot_aborts_without_writing_files(self):
        company, _ = self.make_ready_company()
        contact_patches = self.authorize_only_for_test()
        with contact_patches:
            initial = assess_database(db_path=self.db)
            queue = export_ready_queue(db_path=self.db)
        add_source_evidence(company["id"], "https://sources.example.test/northstar/extra",
                            "Additional synthetic source changes the source snapshot.", "company_discovery",
                            self.when, published_at=self.today,
                            evidence_metadata={"us_business_presence": True}, db_path=self.db)
        with self.authorize_only_for_test():
            changed = assess_database(db_path=self.db)
        with patch("gtm_engine.export.service.assess_database", side_effect=[initial, changed]), \
             patch("gtm_engine.export.service.export_ready_queue", return_value=queue), \
             self.authorize_only_for_test():
            with self.assertRaises(ExportSnapshotChanged):
                export_csvs(db_path=self.db, output_dir=self.out)
        self.assertFalse(self.out.exists())

    def test_deterministic_row_order_and_no_duplicate_completed_companies(self):
        a, _ = self.make_ready_company("Bravo Development LLC", "bravo.example.test")
        b, _ = self.make_ready_company("Alpha Development LLC", "alpha.example.test")
        with self.authorize_only_for_test():
            export_csvs(db_path=self.db, output_dir=self.out)
            first = (self.out / "qualified_companies.csv").read_bytes()
            export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(first, (self.out / "qualified_companies.csv").read_bytes())
        rows = self.read_csv(self.out / "qualified_companies.csv")
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["company_domain"] for row in rows}), 2)
        self.assertEqual([row["company_name"] for row in rows], ["Alpha Development LLC", "Bravo Development LLC"])

    def test_headers_exist_for_zero_row_exports_and_bom_is_present(self):
        result = export_csvs(db_path=self.db, output_dir=self.out)
        for filename, headers in EXPORT_FILES.items():
            content = (self.out / filename).read_bytes()
            self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
            with open(self.out / filename, "r", encoding="utf-8-sig", newline="") as handle:
                parsed = list(csv.reader(handle))
            self.assertEqual(parsed, [list(headers)])
            self.assertEqual(result.row_counts[filename], 0)

    def test_formula_injection_is_escaped_for_all_text_cells(self):
        for value in ("=1+1", "  +SUM(A1:A2)", "\t@evil", "-2+3"):
            self.assertTrue(safe_cell(value).startswith("'"))
        self.assertEqual(safe_cell("Northstar, LLC"), "Northstar, LLC")

    def test_formula_company_name_and_csv_quotes_newlines_unicode_round_trip(self):
        company, _ = self.make_ready_company(formula_name=True)
        with self.authorize_only_for_test():
            export_csvs(db_path=self.db, output_dir=self.out)
        row = self.read_csv(self.out / "qualified_companies.csv")[0]
        self.assertEqual(row["company_name"], "'=Northstar, \"Synthétic\"\nLabs LLC")

    def test_atomic_failure_preserves_previous_file_and_cleans_temporary_files(self):
        self.out.mkdir()
        target = self.out / "qualified_companies.csv"
        target.write_bytes(b"previous complete export")
        import gtm_engine.export.service as service
        with patch.object(service.os, "replace", side_effect=OSError("simulated write failure")):
            with self.assertRaises(OSError):
                service._atomic_write(self.out, {name: b"new\r\n" for name in EXPORT_FILES})
        self.assertEqual(target.read_bytes(), b"previous complete export")
        self.assertEqual(list(self.out.glob("*.tmp")), [])

    def test_late_publication_failure_leaves_an_independently_replaced_review_file(self):
        import gtm_engine.export.service as service

        export_csvs(db_path=self.db, output_dir=self.out)
        review_file = self.out / "needs_review.csv"
        attempt_file = self.out / "enrichment_attempts.csv"
        old_review, old_attempts = review_file.read_bytes(), attempt_file.read_bytes()
        self.company("Synthetic Export Review Company", qualification_status=None)
        replace_file = service.os.replace
        replaced = []

        def fail_last_replace(source, target):
            filename = Path(target).name
            if filename == attempt_file.name:
                raise OSError("synthetic late publication failure")
            replace_file(source, target)
            replaced.append(filename)

        with patch.object(service.os, "replace", side_effect=fail_last_replace):
            with self.assertRaisesRegex(OSError, "late publication failure"):
                export_csvs(db_path=self.db, output_dir=self.out)

        self.assertEqual(replaced, ["qualified_companies.csv", "verified_contacts.csv", "needs_review.csv"])
        self.assertNotEqual(review_file.read_bytes(), old_review)
        self.assertEqual(self.read_csv(review_file)[0]["company_name"], "Synthetic Export Review Company")
        self.assertEqual(attempt_file.read_bytes(), old_attempts)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), sorted(EXPORT_FILES))
        self.assertEqual(export_csvs(db_path=self.db, output_dir=self.out).row_counts["needs_review.csv"], 1)

    def test_in_repository_output_cannot_escape_ignored_exports_directory(self):
        forbidden = Path(__file__).resolve().parents[1] / "docs" / "should-not-create"
        with self.assertRaises(ValueError):
            export_csvs(db_path=self.db, output_dir=forbidden)
        self.assertFalse(forbidden.exists())

    def test_no_database_writes_during_export(self):
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        export_csvs(db_path=self.db, output_dir=self.out)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
