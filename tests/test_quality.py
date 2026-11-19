"""Offline data-quality tests; all records and authorization are synthetic."""

from __future__ import annotations

import json
import hashlib
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import connect_database, initialize_database
from gtm_engine.quality.deduplication import company_duplicate_flags, contact_duplicate_flags
from gtm_engine.quality.engine import assess_company, assess_database, export_ready_queue
from gtm_engine.quality.normalization import normalize_domain, normalize_name, normalize_profile
from gtm_engine.quality.persistence import persist_quality_run
from gtm_engine.repository import add_source_evidence, create_company, create_project

STAMP = "2026-11-18T12:00:00Z"
URL = "https://source.example.test/record"


class QualityBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "qa.db"
        initialize_database(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def company(self, name="Synthetic Developer LLC", domain="synthetic.example.test", status=None):
        return create_company(name, company_website=f"https://{domain}/", company_location="United States",
                              business_classification="Real estate development company",
                              qualification_status=status, db_path=self.db)

    def add_company_fact(self, company, *, us=True, direct="direct", entity="independent developer"):
        return add_source_evidence(
            company["id"], URL, "Company identity and direct development involvement.",
            "company_discovery", STAMP, published_at="2026-11-01",
            evidence_metadata={"us_business_presence": us, "direct_development_involvement": direct,
                               "prospect_entity_type": entity}, db_path=self.db)

    def add_project(self, company, *, value=6_000_000, stage="construction", metadata=True, published=True):
        project = create_project(company["id"], "Synthetic River Project", project_type="Multifamily",
                                 project_location="Synthetic, TX", project_stage=stage, project_value_usd=value,
                                 project_status="Active construction", development_involvement="Direct developer",
                                 db_path=self.db)
        if metadata:
            facts = {"amount": value, "currency": "USD", "value_type": "total_project_cost",
                     "current_status": True, "development_involvement": "direct"}
            add_source_evidence(company["id"], URL, "Company directly develops the current project.",
                                "project_research", STAMP, project_id=project["id"],
                                published_at="2026-11-01" if published else None,
                                evidence_metadata=facts, db_path=self.db)
        return project


class DomainNormalizationTests(QualityBase):
    def test_domain_case_scheme_www_and_trailing_slash(self):
        self.assertEqual(normalize_domain("HTTPS://WWW.Example.test/path/"), "example.test")

    def test_domain_url_scheme_and_plain_host_match(self):
        self.assertEqual(normalize_domain("http://example.test/"), normalize_domain("example.test"))

    def test_domain_trailing_dot_is_removed(self):
        self.assertEqual(normalize_domain("example.test."), "example.test")

    def test_domain_idn_normalizes_to_ascii(self):
        self.assertEqual(normalize_domain("bücher.example"), "xn--bcher-kva.example")

    def test_parent_and_subdomain_remain_distinct(self):
        self.assertNotEqual(normalize_domain("example.test"), normalize_domain("dev.example.test"))

    def test_domain_rejects_userinfo(self):
        self.assertIsNone(normalize_domain("https://user:password@example.test"))

    def test_name_normalization_is_unicode_and_whitespace_stable(self):
        self.assertEqual(normalize_name("  Synthe\u0301tic   LLC "), normalize_name("Synthétic LLC"))

    def test_profile_normalization_ignores_scheme_www_and_trailing_slash(self):
        self.assertEqual(normalize_profile("https://www.linkedin.com/in/synthetic/"),
                         normalize_profile("http://linkedin.com/in/synthetic"))


class CompanyDeduplicationTests(QualityBase):
    def test_same_name_and_domain_is_possible_without_identity_evidence(self):
        rows = [{"id": "a", "company_name": "Acme LLC", "company_website": "https://acme.test"},
                {"id": "b", "company_name": "Acme LLC", "company_website": "acme.test/"}]
        self.assertEqual(company_duplicate_flags(rows)["a"][0], "Possible Duplicate / Needs Review")

    def test_same_domain_different_names_is_possible_only(self):
        rows = [{"id": "a", "company_name": "Acme LLC", "company_website": "acme.test"},
                {"id": "b", "company_name": "Acme Development LLC", "company_website": "www.acme.test"}]
        self.assertEqual(company_duplicate_flags(rows)["b"][0], "Possible Duplicate / Needs Review")

    def test_different_company_names_and_domains_are_unique(self):
        rows = [{"id": "a", "company_name": "Acme", "company_website": "acme.test"},
                {"id": "b", "company_name": "Acmé", "company_website": "other.test"}]
        self.assertEqual(company_duplicate_flags(rows), {})

    def test_explicit_same_legal_entity_evidence_confirms_duplicate(self):
        rows = [{"id": "a", "company_name": "Acme LLC", "company_website": "acme.test"},
                {"id": "b", "company_name": "Acme LLC", "company_website": "acme.test"}]
        rel = [{"company_id": "a", "related_company_id": "b", "same_legal_entity": True}]
        self.assertEqual(company_duplicate_flags(rows, rel)["a"][0], "Confirmed Duplicate")

    def test_identity_evidence_only_confirms_the_entities_it_links(self):
        rows = [{"id": ident, "company_name": "Acme LLC", "company_website": "acme.test"}
                for ident in ("a", "b", "c")]
        rel = [{"company_id": "a", "related_company_id": "b", "same_legal_entity": True}]
        flags = company_duplicate_flags(rows, rel)
        self.assertEqual(flags["a"][0], "Confirmed Duplicate")
        self.assertEqual(flags["b"][0], "Confirmed Duplicate")
        self.assertEqual(flags["c"][0], "Possible Duplicate / Needs Review")

    def test_documented_subsidiary_relationship_remains_review(self):
        rows = [{"id": "a", "company_name": "Acme LLC", "company_website": "acme.test"},
                {"id": "b", "company_name": "Acme LLC", "company_website": "acme.test"}]
        rel = [{"company_id": "a", "related_company_id": "b", "same_legal_entity": False,
                "relationship": "subsidiary"}]
        self.assertEqual(company_duplicate_flags(rows, rel)["a"][0], "Possible Duplicate / Needs Review")

    def test_company_duplicate_flags_do_not_mutate_or_merge_rows(self):
        rows = [{"id": "a", "company_name": "Acme", "company_website": "acme.test"},
                {"id": "b", "company_name": "Acme", "company_website": "acme.test"}]
        before = json.dumps(rows, sort_keys=True)
        company_duplicate_flags(rows)
        self.assertEqual(json.dumps(rows, sort_keys=True), before)

    def test_company_ids_are_preserved(self):
        rows = [{"id": "original-id", "company_name": "Acme", "company_website": "acme.test"}]
        self.assertNotIn("original-id", company_duplicate_flags(rows))


class ContactDeduplicationTests(QualityBase):
    def test_same_company_name_and_profile_is_confirmed_duplicate(self):
        rows = [{"id": "a", "company_id": "co", "full_name": "Alex Smith", "linkedin_url": "https://linkedin.com/in/a"},
                {"id": "b", "company_id": "co", "full_name": "Alex Smith", "linkedin_url": "https://www.linkedin.com/in/a/"}]
        self.assertEqual(contact_duplicate_flags(rows)["a"][0], "Confirmed Duplicate")

    def test_same_name_different_profiles_is_possible_duplicate(self):
        rows = [{"id": "a", "company_id": "co", "full_name": "Alex Smith", "linkedin_url": "https://linkedin.com/in/a"},
                {"id": "b", "company_id": "co", "full_name": "Alex Smith", "linkedin_url": "https://linkedin.com/in/b"}]
        self.assertEqual(contact_duplicate_flags(rows)["a"][0], "Possible Duplicate / Needs Review")

    def test_cross_company_same_identity_is_not_merged(self):
        rows = [{"id": "a", "company_id": "co1", "full_name": "Alex Smith", "linkedin_url": "https://linkedin.com/in/a"},
                {"id": "b", "company_id": "co2", "full_name": "Alex Smith", "linkedin_url": "https://linkedin.com/in/a"}]
        self.assertEqual(contact_duplicate_flags(rows), {})

    def test_same_name_without_profile_is_only_possible_duplicate(self):
        rows = [{"id": "a", "company_id": "co", "full_name": "Alex Smith"},
                {"id": "b", "company_id": "co", "full_name": "Alex Smith"}]
        self.assertEqual(contact_duplicate_flags(rows)["b"][0], "Possible Duplicate / Needs Review")

    def test_caller_supplied_verified_email_cannot_confirm_duplicate(self):
        rows = [{"id": "a", "company_id": "co", "full_name": "Alex Smith", "verified_email": "alex@company.test"},
                {"id": "b", "company_id": "co", "full_name": "Alex Smith", "verified_email": "alex@company.test"}]
        self.assertEqual(contact_duplicate_flags(rows)["a"][0], "Possible Duplicate / Needs Review")

    def test_distinct_names_are_not_duplicates(self):
        rows = [{"id": "a", "company_id": "co", "full_name": "Alex Smith"},
                {"id": "b", "company_id": "co", "full_name": "Alex Jones"}]
        self.assertEqual(contact_duplicate_flags(rows), {})


class QualityEvaluationTests(QualityBase):
    def test_missing_domain_is_reported(self):
        c = create_company("No Website LLC", db_path=self.db)
        report = assess_database(db_path=self.db)
        self.assertIn("MISSING_COMPANY_DOMAIN", {i.code for i in report.records[0].issues})

    def test_missing_company_evidence_is_reported(self):
        c = self.company()
        report = assess_database(db_path=self.db)
        self.assertIn("MISSING_COMPANY_EVIDENCE", {i.code for i in report.records[0].issues})

    def test_missing_company_discovery_source_is_reported(self):
        c = self.company()
        add_source_evidence(c["id"], URL, "Generic company source.", "company_identity", STAMP, db_path=self.db)
        company, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("MISSING_DISCOVERY_PROVENANCE", {i.code for i in company.issues})

    def test_missing_project_value_is_review(self):
        c = self.company()
        self.add_company_fact(c)
        p = self.add_project(c, value=None)
        company, projects, contacts = assess_company(c["id"], db_path=self.db)
        self.assertEqual(projects[0].status, "NEEDS_REVIEW")
        self.assertIn("MISSING_PROJECT_VALUE", {i.code for i in projects[0].issues})

    def test_project_below_five_million_is_not_eligible(self):
        c = self.company()
        p = self.add_project(c, value=4_999_999, metadata=False)
        _, projects, _ = assess_company(c["id"], db_path=self.db)
        self.assertEqual(projects[0].status, "NOT_ELIGIBLE")

    def test_qualifying_project_value_and_stage_pass_project_checks(self):
        c = self.company()
        self.add_project(c)
        _, projects, _ = assess_company(c["id"], db_path=self.db)
        self.assertEqual(projects[0].status, "EXPORT_READY")

    def test_evidence_linked_to_different_project_does_not_transfer(self):
        c = self.company()
        first = create_project(c["id"], "Unresearched Project", db_path=self.db)
        second = self.add_project(c)
        _, projects, _ = assess_company(c["id"], db_path=self.db)
        first_record = next(item for item in projects if item.entity_id == first["id"])
        self.assertIn("PROJECT_EVIDENCE_MISSING", {i.code for i in first_record.issues})

    def test_undated_current_stage_evidence_is_review(self):
        c = self.company()
        self.add_project(c, published=False)
        _, projects, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("PROJECT_STATUS_UNVERIFIED", {i.code for i in projects[0].issues})

    def test_missing_qualification_approval_blocks_company(self):
        c = self.company(status="Qualified")
        company, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("QUALIFICATION_NOT_APPROVED", {i.code for i in company.issues})
        self.assertEqual(company.status, "NEEDS_REVIEW")

    def test_raw_disqualified_label_does_not_fake_authoritative_decision(self):
        c = self.company(status="Disqualified")
        company, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertEqual(company.status, "NEEDS_REVIEW")

    def test_company_us_presence_requires_source_backed_fact(self):
        c = self.company()
        self.add_company_fact(c, us=False)
        company, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("US_PRESENCE_UNVERIFIED", {i.code for i in company.issues})

    def test_subsidiary_company_is_ineligible_when_source_backed(self):
        c = self.company()
        self.add_company_fact(c, entity="subsidiary")
        company, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("EXCLUDED_PROSPECT_ENTITY", {i.code for i in company.issues})
        self.assertEqual(company.status, "NOT_ELIGIBLE")

    def test_stored_project_value_without_value_evidence_is_review(self):
        c = self.company()
        p = self.add_project(c, metadata=False)
        _, projects, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("PROJECT_VALUE_EVIDENCE_UNSUPPORTED", {i.code for i in projects[0].issues})

    def test_missing_publication_date_is_not_filled_from_retrieval(self):
        c = self.company()
        self.add_project(c, published=False)
        _, projects, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("PROJECT_SOURCE_UNDATED", {i.code for i in projects[0].issues})

    def test_production_gate_keeps_company_out_of_export_queue(self):
        c = self.company(status="Qualified")
        self.add_company_fact(c)
        self.add_project(c)
        with patch("gtm_engine.quality.engine._has_current_qualified_decision", return_value=True):
            company, _, _ = assess_company(c["id"], db_path=self.db)
            self.assertEqual(company.status, "NEEDS_REVIEW")
            self.assertIn("PRODUCTION_AUTHORIZATION_UNAVAILABLE", {i.code for i in company.issues})

    def test_export_ready_queue_recomputes_and_returns_none_by_default(self):
        c = self.company(status="Qualified")
        self.add_company_fact(c)
        self.add_project(c)
        self.assertEqual(export_ready_queue(db_path=self.db), ())

    def test_changed_source_evidence_changes_snapshot_fingerprint(self):
        c = self.company()
        self.add_company_fact(c)
        first, _, _ = assess_company(c["id"], db_path=self.db)
        add_source_evidence(c["id"], "https://source.example.test/second", "Additional company source.",
                            "company_identity", STAMP, db_path=self.db)
        second, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertNotEqual(first.snapshot_fingerprint, second.snapshot_fingerprint)

    def test_timestamps_are_not_fabricated(self):
        c = self.company()
        add_source_evidence(c["id"], URL, "Company claim.", "company_identity", "unknown", db_path=self.db)
        company, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertIn("RESEARCH_TIMESTAMP_MISSING", {i.code for i in company.issues})

    def test_reason_codes_are_deterministic_and_stable(self):
        c = self.company()
        first, _, _ = assess_company(c["id"], db_path=self.db)
        second, _, _ = assess_company(c["id"], db_path=self.db)
        self.assertEqual([i.code for i in first.issues], [i.code for i in second.issues])

    def test_persistence_is_idempotent_for_unchanged_daily_snapshot(self):
        c = self.company()
        first = persist_quality_run(db_path=self.db)
        second = persist_quality_run(db_path=self.db)
        self.assertEqual(first.run_id, second.run_id)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM data_quality_runs").fetchone()[0], 1)

    def test_persisted_results_reject_updates(self):
        c = self.company()
        run = persist_quality_run(db_path=self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            with connect_database(self.db) as connection:
                connection.execute("UPDATE data_quality_runs SET record_count=0 WHERE id=?", (run.run_id,))

    def test_persisted_results_reject_deletes(self):
        c = self.company()
        run = persist_quality_run(db_path=self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            with connect_database(self.db) as connection:
                connection.execute("DELETE FROM data_quality_results WHERE run_id=?", (run.run_id,))

    def test_persistence_stores_project_and_contact_entity_references(self):
        c = self.company()
        self.add_project(c)
        run = persist_quality_run(db_path=self.db)
        with connect_database(self.db) as connection:
            row = connection.execute(
                "SELECT entity_type,entity_id,project_id FROM data_quality_results WHERE run_id=? AND entity_type='project'",
                (run.run_id,),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["entity_id"], row["project_id"])

    def test_forged_caller_approval_arguments_are_not_accepted(self):
        with self.assertRaises(TypeError):
            persist_quality_run(db_path=self.db, authorized=True)

    def test_unknown_company_raises_without_writing(self):
        with self.assertRaises(ValueError):
            assess_company("missing", db_path=self.db)


class SyntheticPilotTests(QualityBase):
    def test_five_company_pilot_keeps_approval_mock_test_only(self):
        ready = self.company("Ready Synthetic Dev LLC", "ready.example.test", "Qualified")
        self.add_company_fact(ready)
        self.add_project(ready)
        missing_project = self.company("No Project Synthetic LLC", "no-project.example.test")
        duplicate_one = self.company("Duplicate Synthetic LLC", "duplicate.example.test")
        duplicate_two = self.company("Duplicate Synthetic LLC", "duplicate.example.test")
        email_company = self.company("Email Review Synthetic LLC", "email-review.example.test")
        stamp = STAMP
        contact_id = "synthetic-contact"
        unverified_contact_id = "synthetic-unverified-contact"
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO contacts(id,company_id,full_name,job_title,linkedin_url,email_address,
                       email_verification_status,created_at,updated_at)
                   VALUES(?,?,?,?,?,NULL,'Unknown',?,?)""",
                (contact_id, email_company["id"], "Synthetic Executive", "VP of Development",
                 "https://linkedin.com/in/synthetic-executive", stamp, stamp),
            )
            connection.execute(
                """INSERT INTO contacts(id,company_id,full_name,job_title,linkedin_url,email_address,
                       email_verification_status,created_at,updated_at)
                   VALUES(?,?,?,?,?,NULL,'Unknown',?,?)""",
                (unverified_contact_id, missing_project["id"], "Unverified Synthetic Executive",
                 "Director of Development", "https://linkedin.com/in/unverified-synthetic", stamp, stamp),
            )
            run_id, attempt_id = "synthetic-enrichment-run", "synthetic-enrichment-attempt"
            connection.execute(
                """INSERT INTO email_enrichment_runs
                   (id,contact_id,company_id,authorization_ref,scope_fingerprint,status,approved_limit_usd,
                    per_call_limit_usd,max_attempts,created_at,updated_at)
                   VALUES(?,?,?,'synthetic-test','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                          'Completed',0,0,1,?,?)""",
                (run_id, contact_id, email_company["id"], stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_attempts
                   (id,run_id,contact_id,company_id,attempt_number,provider_id,tool_id,input_fingerprint,
                    attempt_status,estimated_cost_usd,started_at,completed_at)
                   VALUES(?,?,?,?,1,'synthetic','synthetic_tool',
                          'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
                          'Candidate',0,?,?)""",
                (attempt_id, run_id, contact_id, email_company["id"], stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_candidates
                   (id,attempt_id,contact_id,company_id,email_address,review_status,provider_email_status,
                    match_reason,provenance_json,created_at)
                   VALUES(?,?,?,?,'person@gmail.com','Needs Review','unknown','synthetic invalid domain',
                          ?,?)""",
                ("synthetic-email-candidate", attempt_id, contact_id, email_company["id"],
                 json.dumps({"provider_id": "synthetic", "tool_id": "synthetic_tool",
                             "input_fingerprint": "b" * 64}), stamp),
            )
            ready_contact_id = "synthetic-ready-contact"
            ready_run_id, ready_attempt_id, ready_candidate_id = "ready-run", "ready-attempt", "ready-candidate"
            connection.execute(
                """INSERT INTO contacts(id,company_id,full_name,job_title,linkedin_url,email_address,
                       email_verification_status,created_at,updated_at)
                   VALUES(?,?,?,?,?,NULL,'Unknown',?,?)""",
                (ready_contact_id, ready["id"], "Ready Synthetic Person", "VP of Development",
                 "https://linkedin.com/in/ready-synthetic-person", stamp, stamp),
            )
            person_email = "person@ready.example.test"
            evidence_facts = [
                ("contact_identity", {"full_name": "Ready Synthetic Person", "profile_url": "https://linkedin.com/in/ready-synthetic-person"}),
                ("contact_employment", {"employment_status": "current", "employer_relation": "exact",
                 "company_name": ready["company_name"], "company_domain": "ready.example.test", "job_title": "VP of Development"}),
                ("contact_responsibilities", {"job_title": "VP of Development", "responsibilities": "Leads real estate development projects"}),
                ("contact_email_ownership", {"email_sha256": hashlib.sha256(person_email.encode()).hexdigest(),
                 "full_name": "Ready Synthetic Person", "company_name": ready["company_name"],
                 "company_domain": "ready.example.test", "employer_relation": "exact"}),
            ]
            for index, (kind, facts) in enumerate(evidence_facts):
                connection.execute(
                    """INSERT INTO source_evidence(id,company_id,contact_id,source_url,claim_supported,
                           evidence_type,date_accessed,created_at,published_at,evidence_metadata_json)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (f"ready-contact-evidence-{index}", ready["id"], ready_contact_id,
                     f"https://source.example.test/person-{index}", "Current synthetic evidence claim.",
                     kind, stamp, stamp, "2026-11-01", json.dumps(facts, sort_keys=True)),
                )
            connection.execute(
                """INSERT INTO email_enrichment_runs
                   (id,contact_id,company_id,authorization_ref,scope_fingerprint,status,approved_limit_usd,
                    per_call_limit_usd,max_attempts,created_at,updated_at)
                   VALUES(?,?,?,'synthetic-test','cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
                          'Completed',0,0,1,?,?)""",
                (ready_run_id, ready_contact_id, ready["id"], stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_attempts
                   (id,run_id,contact_id,company_id,attempt_number,provider_id,tool_id,input_fingerprint,
                    attempt_status,estimated_cost_usd,started_at,completed_at)
                   VALUES(?,?,?,?,1,'synthetic','synthetic_tool',
                          'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd',
                          'Candidate',0,?,?)""",
                (ready_attempt_id, ready_run_id, ready_contact_id, ready["id"], stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_candidates
                   (id,attempt_id,contact_id,company_id,email_address,review_status,provider_email_status,
                    match_reason,provenance_json,created_at)
                   VALUES(?,?,?,?,'person@ready.example.test','Needs Review','unknown','synthetic review',
                          ?,?)""",
                (ready_candidate_id, ready_attempt_id, ready_contact_id, ready["id"],
                 json.dumps({"provider_id": "synthetic", "tool_id": "synthetic_tool",
                             "input_fingerprint": "d" * 64}), stamp),
            )
        from gtm_engine.verification.eligibility import load_candidate_context
        ready_context = load_candidate_context(ready_candidate_id, db_path=self.db)
        self.assertIsNotNone(ready_context)
        evidence_fingerprint = ready_context["identity_assessment"].evidence_fingerprint
        request_id = "ready-verification-request"
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO email_verification_requests
                   (id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                    input_fingerprint,evidence_fingerprint,status,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'Running',?)""",
                (request_id, ready_candidate_id, ready_contact_id, ready["id"], "synthetic_verifier",
                 "synthetic_verify_email", "e" * 64, "f" * 64, evidence_fingerprint, stamp),
            )
            connection.execute(
                """INSERT INTO email_verification_records
                   (id,request_id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                    input_fingerprint,policy_version,verification_status,provider_classification_json,
                    raw_response_json,verification_evidence_json,evidence_fingerprint,identity_match_status,
                    decision_status,eligible_for_policy_approval,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'synthetic-policy','Valid','{}',NULL,?,?,'Matched',
                          'Eligible for Policy Approval',1,?)""",
                ("ready-verification-record", request_id, ready_candidate_id, ready_contact_id, ready["id"],
                 "synthetic_verifier", "synthetic_verify_email", "e" * 64, "f" * 64,
                 json.dumps({"synthetic": True}), evidence_fingerprint, stamp),
            )
            connection.execute(
                "UPDATE email_verification_requests SET status='Completed',completed_at=? WHERE id=?",
                (stamp, request_id),
            )
        # Test-only mocks cannot be selected by production entry points.
        with patch("gtm_engine.quality.engine._has_current_qualified_decision", return_value=True), \
             patch("gtm_engine.quality.engine.can_discover_contacts", return_value=True), \
             patch("gtm_engine.quality.engine._has_trusted_email_approval", return_value=True):
            report = assess_database(db_path=self.db)
        self.pilot_report = report
        companies = [row for row in report.records if row.entity_type == "company"]
        contacts = [row for row in report.records if row.entity_type == "contact"]
        projects = [row for row in report.records if row.entity_type == "project"]
        self.assertEqual(len(companies), 5)
        self.assertEqual(len(contacts), 3)
        self.assertEqual(len(projects), 1)
        self.assertEqual(sum(row.status == "EXPORT_READY" for row in companies), 1)
        self.assertEqual(sum(row.status == "EXPORT_READY" for row in contacts), 1, [(row.entity_id, [issue.code for issue in row.issues]) for row in contacts])
        self.assertEqual(sum(row.status == "NEEDS_REVIEW" for row in contacts), 1)
        self.assertEqual(sum(row.status == "NOT_ELIGIBLE" for row in contacts), 1)
        self.assertEqual(sum(any(issue.code == "POSSIBLE_DUPLICATE_COMPANY" for issue in row.issues) for row in companies), 2)
        invalid_contact = next(row for row in contacts if row.entity_id == contact_id)
        self.assertIn("EMAIL_DOMAIN_MISMATCH", {i.code for i in invalid_contact.issues})
        ready_assessment = next(row for row in assess_company(ready["id"], db_path=self.db)[2]
                                if row.entity_id == ready_contact_id)
        self.assertIn("EMAIL_IDENTITY_UNAPPROVED", {i.code for i in ready_assessment.issues})
        self.assertEqual(export_ready_queue(db_path=self.db), ())


class QualityMigrationTests(QualityBase):
    def test_v1_to_v5_migration_preserves_company_record(self):
        legacy = self.db.parent / "legacy-v1.db"
        connection = sqlite3.connect(legacy)
        try:
            from gtm_engine.database import SCHEMA_PATH
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
        finally:
            connection.close()
        company = create_company("Legacy Synthetic LLC", company_website="legacy.example.test", db_path=legacy)
        initialize_database(legacy)
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
            self.assertEqual(connection.execute("SELECT id FROM companies").fetchone()[0], company["id"])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v4_to_v5_migration_creates_quality_tables(self):
        legacy = self.db.parent / "legacy-v4.db"
        connection = sqlite3.connect(legacy)
        try:
            from gtm_engine.database import SCHEMA_PATH, MIGRATIONS_DIR
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
            for version in (2, 3, 4):
                sql = next(MIGRATIONS_DIR.glob(f"{version:04d}_*.sql")).read_text(encoding="utf-8")
                connection.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;")
        finally:
            connection.close()
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"data_quality_runs", "data_quality_results"}.issubset(tables))
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)

    def test_v5_migration_failure_rolls_back_and_retries(self):
        legacy = self.db.parent / "legacy-v4-failure.db"
        connection = sqlite3.connect(legacy)
        try:
            from gtm_engine.database import SCHEMA_PATH, MIGRATIONS_DIR
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
            for version in (2, 3, 4):
                sql = next(MIGRATIONS_DIR.glob(f"{version:04d}_*.sql")).read_text(encoding="utf-8")
                connection.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;")
        finally:
            connection.close()
        bad = self.db.parent / "bad-migrations"
        bad.mkdir()
        (bad / "0005_data_quality.sql").write_text("CREATE TABLE partial_v5(id); INVALID SQL;", encoding="utf-8")
        from gtm_engine.database import MIGRATIONS_DIR
        shutil.copyfile(MIGRATIONS_DIR / "0006_workflow_persistence.sql", bad / "0006_workflow_persistence.sql")
        with patch("gtm_engine.database.MIGRATIONS_DIR", bad):
            with self.assertRaises(sqlite3.OperationalError):
                initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='partial_v5'").fetchone())
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)

    def test_foreign_keys_are_enabled_for_quality_results(self):
        company = self.company()
        run = persist_quality_run(db_path=self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertGreater(connection.execute("SELECT count(*) FROM data_quality_results WHERE run_id=?", (run.run_id,)).fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
