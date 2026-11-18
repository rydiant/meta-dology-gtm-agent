"""Offline decision-maker discovery tests using synthetic people and companies."""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.contacts import (
    ContactPersistenceBlocked,
    FixturePeopleProvider,
    discover_contacts,
    persist_contact_candidate,
    validate_request,
)
from gtm_engine.contacts.deduplication import partition_duplicates
from gtm_engine.contacts.evidence import validate_contact_evidence
from gtm_engine.contacts.normalization import normalize_provider_match
from gtm_engine.contacts.personas import match_persona
from gtm_engine.database import connect_database, initialize_database
from gtm_engine.repository import add_source_evidence, create_company, create_contact, create_contact_with_evidence, get_company, record_enrichment_attempt


AS_OF = date(2026, 11, 16)
ALL_PERSONAS = ["priority_1", "priority_2", "priority_3", "priority_4"]


def source(kind: str, name: str, title: str, company: str, domain: str, *, day: date = AS_OF,
           relation: str = "exact", status: str = "current", profile: str = "https://www.linkedin.com/in/ada-northstar",
           responsibilities: str = "Leads real estate development projects and development strategy.") -> dict:
    item = {
        "evidence_type": kind,
        "source_url": f"https://sources.example.test/{kind}",
        "source_title": f"Synthetic {kind} source",
        "claim_supported": f"Synthetic source supports the {kind} review for {name}.",
        "source_accessed_at": "2026-11-16T10:00:00Z",
        "published_at": day.isoformat(),
        "full_name": name,
        "profile_url": profile,
        "job_title": title,
        "company_name": company,
        "company_domain": domain,
        "employer_relation": relation,
        "employment_status": status,
        "responsibilities": responsibilities,
    }
    return item


class ContactTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.db_path = Path(self.temp.name) / "synthetic_contacts.db"
        initialize_database(self.db_path)
        self.company = create_company(
            "Northstar Development LLC", company_website="northstar.example.test",
            company_location="Austin, TX", qualification_status="Qualified", db_path=self.db_path,
        )
        self.profile = "https://www.linkedin.com/in/ada-northstar"
        self.row = {
            "firstName": "Ada", "lastName": "Northstar", "full_name": "Ada Northstar",
            "job_title": "VP of Development", "company_name": "Northstar Development LLC",
            "job_company_website": "northstar.example.test", "linkedin_url": self.profile,
            "email": "do-not-retain@example.test", "phone": "+1-555-0100",
        }
        self.evidence = [
            source("identity", "Ada Northstar", "VP of Development", self.company["company_name"], "northstar.example.test", profile=self.profile),
            source("employment", "Ada Northstar", "VP of Development", self.company["company_name"], "northstar.example.test", profile=self.profile),
            source("responsibilities", "Ada Northstar", "VP of Development", self.company["company_name"], "northstar.example.test", profile=self.profile),
        ]

    def tearDown(self):
        self.temp.cleanup()

    def evidence_map(self, rows=None):
        return {"linkedin.com/in/ada-northstar": rows if rows is not None else [dict(item) for item in self.evidence]}

    def mock_trusted_gate(self, company_id, *, db_path, rules=None):
        row = get_company(company_id, db_path=db_path)
        return bool(row and row["qualification_status"] == "Qualified")


class RequestValidationTests(ContactTestCase):
    def test_defaults_to_all_personas_and_three_contacts(self):
        request = validate_request({"company_id": self.company["id"]})
        self.assertEqual(request["max_contacts_per_company"], 3)
        self.assertEqual(request["target_personas"], ALL_PERSONAS)

    def test_rejects_caller_company_names_and_authorization_booleans(self):
        for item in (
            {"company_id": self.company["id"], "company_name": self.company["company_name"]},
            {"company_id": self.company["id"], "authorized": True},
            {"company_id": self.company["id"], "reviewed": True},
        ):
            with self.assertRaises(ValueError):
                validate_request(item)

    def test_rejects_missing_company_id_and_unknown_persona(self):
        with self.assertRaises(ValueError):
            validate_request({})
        with self.assertRaises(ValueError):
            validate_request({"company_id": self.company["id"], "target_personas": ["any executive"]})

    def test_contact_limit_is_bounded_to_one_through_three(self):
        for count in (0, 4, True, "3"):
            with self.assertRaises(ValueError):
                validate_request({"company_id": self.company["id"], "max_contacts_per_company": count})


class PersonaMatchingTests(ContactTestCase):
    def test_priority_one_vp_and_priority_two_director_match_responsibilities(self):
        for title, priority in (("VP of Development", "priority_1"), ("Director of Development", "priority_2")):
            result = match_persona(title, "Leads real estate development projects.", ALL_PERSONAS)
            self.assertTrue(result["match"])
            self.assertEqual(result["priority"], priority)

    def test_president_and_founder_require_active_development_responsibility(self):
        active = match_persona("Founder", "Founder leads the development business.", ALL_PERSONAS)
        unclear = match_persona("Founder", "Founder has prior development experience, but the current responsibilities are unclear.", ALL_PERSONAS)
        self.assertTrue(active["match"])
        self.assertIsNone(unclear["match"])

    def test_senior_capital_markets_role_matches_only_when_relevant(self):
        match = match_persona("Senior VP, Capital Markets", "Leads development financing and capital for development projects.", ALL_PERSONAS)
        unrelated = match_persona("Analyst, Capital Markets", "Leads development financing.", ALL_PERSONAS)
        self.assertTrue(match["match"])
        self.assertFalse(unrelated["match"])

    def test_unrelated_it_hr_and_marketing_executives_are_rejected(self):
        for title in ("Chief Information Officer", "VP of Human Resources", "Chief Marketing Officer"):
            result = match_persona(title, "Oversees company operations.", ALL_PERSONAS)
            self.assertFalse(result["match"])

    def test_role_without_responsibility_evidence_requires_review(self):
        result = match_persona("VP of Development", None, ALL_PERSONAS)
        self.assertIsNone(result["match"])


class EvidenceAndDeduplicationTests(ContactTestCase):
    def candidate(self, row=None):
        return normalize_provider_match(row or self.row, self.company, self.company["normalized_domain"])

    def test_provider_match_is_not_accepted_without_separate_evidence(self):
        result = validate_contact_evidence(self.candidate(), [], allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")

    def test_complete_exact_entity_evidence_accepts_candidate(self):
        result = validate_contact_evidence(self.candidate(), self.evidence, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Accepted")
        self.assertEqual(result["employment_status"], "Current")
        self.assertEqual(result["employment_evidence_date"], "2026-11-16")
        self.assertEqual(len(result["source_urls"]), 3)

    def test_missing_profile_is_review(self):
        row = {**self.row, "linkedin_url": None}
        result = validate_contact_evidence(self.candidate(row), self.evidence, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")
        self.assertIn("valid public profile URL", result["missing_information"])

    def test_old_current_position_is_not_assumed_current(self):
        raw = {"full_name": "Ada Northstar", "currentPositions": [{"companyName": self.company["company_name"],
               "companyDomain": "northstar.example.test", "title": "VP of Development", "current": False}]}
        candidate = normalize_provider_match(raw, self.company, self.company["normalized_domain"])
        self.assertIsNone(candidate["reported_employer_name"])
        self.assertIsNone(candidate["job_title"])

    def test_conflicting_identity_sources_require_review(self):
        rows = [dict(x) for x in self.evidence]
        rows.append({**source("identity", "Different Person", "VP of Development", self.company["company_name"],
                              "northstar.example.test", profile=self.profile), "source_url": "https://sources.example.test/identity-conflict"})
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")
        self.assertTrue(result["conflicting_information"])

    def test_undated_employment_is_not_current(self):
        rows = [dict(x) for x in self.evidence]
        rows[1].pop("published_at")
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")
        self.assertIn("dated employment evidence; an access date alone does not establish current employment", result["missing_information"])

    def test_stale_employment_requires_review(self):
        rows = [dict(x) for x in self.evidence]
        rows[1]["published_at"] = (AS_OF - timedelta(days=366)).isoformat()
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")

    def test_former_employment_is_rejected(self):
        rows = [dict(x) for x in self.evidence]
        rows[1]["employment_status"] = "former"
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Rejected")

    def test_missing_employment_status_requires_review(self):
        rows = [dict(x) for x in self.evidence]
        rows[1].pop("employment_status")
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")
        self.assertIn("verified current employment status", result["missing_information"])

    def test_missing_employer_domain_requires_review_not_rejection(self):
        rows = [dict(x) for x in self.evidence]
        rows[1].pop("company_domain")
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")

    def test_parent_subsidiary_and_joint_venture_employment_is_rejected(self):
        for relation in ("parent", "subsidiary", "joint_venture"):
            rows = [dict(x) for x in self.evidence]
            rows[1]["employer_relation"] = relation
            result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
            self.assertEqual(result["research_status"], "Rejected")

    def test_ambiguous_employer_relationship_requires_review(self):
        rows = [dict(x) for x in self.evidence]
        rows[1]["employer_relation"] = "unknown"
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")

    def test_wrong_company_name_or_domain_is_rejected(self):
        for field, value in (("company_name", "Northstar Parent Holdings"), ("company_domain", "parent.example.test")):
            rows = [dict(x) for x in self.evidence]
            rows[1][field] = value
            result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
            self.assertEqual(result["research_status"], "Rejected")

    def test_conflicting_job_titles_require_review(self):
        rows = [dict(x) for x in self.evidence]
        rows[1]["job_title"] = "Chief Marketing Officer"
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")
        self.assertTrue(result["conflicting_information"])

    def test_same_name_distinct_profiles_are_not_merged(self):
        first = {"full_name": "Ada Northstar", "profile_url": "https://linkedin.com/in/ada-one", "research_status": "Accepted"}
        second = {"full_name": "Ada Northstar", "profile_url": "https://linkedin.com/in/ada-two", "research_status": "Accepted"}
        unique, duplicates = partition_duplicates([first, second])
        self.assertEqual(len(unique), 2)
        self.assertEqual(duplicates, [])
        self.assertTrue(all(item["research_status"] == "Needs Review" for item in unique))

    def test_same_profile_url_is_duplicate_and_existing_url_is_not_saved_again(self):
        first = {"full_name": "Ada Northstar", "profile_url": "https://www.linkedin.com/in/ada-northstar/", "source_urls": [], "evidence": [], "research_status": "Accepted"}
        second = {**first, "profile_url": "https://linkedin.com/in/ada-northstar"}
        unique, duplicates = partition_duplicates([first, second])
        self.assertEqual(len(unique), 1)
        self.assertEqual(len(duplicates), 1)
        existing_unique, existing_duplicates = partition_duplicates([dict(first)], [{"linkedin_url": self.profile, "full_name": "Ada Northstar"}])
        self.assertEqual(existing_unique, [])
        self.assertEqual(len(existing_duplicates), 1)

    def test_existing_profile_url_with_conflicting_name_is_review_not_duplicate(self):
        candidate = {"full_name": "Ada Northstar", "profile_url": self.profile, "research_status": "Accepted"}
        unique, duplicates = partition_duplicates([candidate], [{"linkedin_url": self.profile, "full_name": "Another Name"}])
        self.assertEqual(len(unique), 1)
        self.assertEqual(unique[0]["research_status"], "Needs Review")
        self.assertEqual(duplicates, [])

    def test_invalid_and_credential_bearing_sources_are_not_evidence(self):
        rows = [dict(x) for x in self.evidence]
        rows[0]["source_url"] = "https://source.example.test/?access_token=synthetic"
        rows[1]["source_accessed_at"] = "2026-11-16T10:00:00"
        result = validate_contact_evidence(self.candidate(), rows, allowed_personas=ALL_PERSONAS, today=AS_OF)
        self.assertEqual(result["research_status"], "Needs Review")


class GateAndDiscoveryServiceTests(ContactTestCase):
    def test_actual_gate_blocks_qualified_company_before_provider_invocation(self):
        provider = FixturePeopleProvider([self.row])
        report = discover_contacts({"company_id": self.company["id"]}, db_path=self.db_path, provider=provider,
                                   evidence_by_profile=self.evidence_map(), today=AS_OF)
        self.assertEqual(report["status"], "blocked")
        self.assertFalse(report["provider_invoked"])
        self.assertEqual(provider.calls, 0)

    def test_null_needs_review_disqualified_and_forged_qualified_all_block(self):
        provider = FixturePeopleProvider([self.row])
        for status in (None, "Needs Review", "Disqualified", "Qualified"):
            with connect_database(self.db_path) as connection:
                connection.execute("UPDATE companies SET qualification_status = ?, qualification_reason = ? WHERE id = ?",
                                   (status, '{"authorized":true}', self.company["id"]))
            report = discover_contacts({"company_id": self.company["id"]}, db_path=self.db_path, provider=provider)
            self.assertEqual(report["status"], "blocked")
        self.assertEqual(provider.calls, 0)

    def test_provider_self_asserted_evidence_is_ignored(self):
        row = {**self.row, "evidence": self.evidence, "reviewed": True, "authorized": True}
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            report = discover_contacts({"company_id": self.company["id"]}, db_path=self.db_path,
                                       provider=FixturePeopleProvider([row]), today=AS_OF)
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["review_items"][0]["research_status"], "Needs Review")

    def test_mocked_trusted_gate_synthetic_pilot_returns_three_and_routes_others(self):
        rows = []
        evidence_map = {}
        specs = [
            ("Ada Northstar", "VP of Development", "https://www.linkedin.com/in/ada-northstar", "Leads real estate development projects and development strategy."),
            ("Bea Northstar", "Director of Development", "https://www.linkedin.com/in/bea-northstar", "Leads development projects and redevelopment."),
            ("Cal Northstar", "President", "https://www.linkedin.com/in/cal-northstar", "Oversees development projects for the development business."),
            ("Dee Northstar", "Senior VP, Capital Markets", "https://www.linkedin.com/in/dee-northstar", "Leads development financing and capital for development projects."),
            ("Eli Northstar", "Chief Information Officer", "https://www.linkedin.com/in/eli-northstar", "Oversees information technology."),
            ("Fran Northstar", "VP of Development", "https://www.linkedin.com/in/fran-northstar", "Leads real estate development projects."),
        ]
        for full_name, title, profile, responsibilities in specs:
            first, last = full_name.split(" ", 1)
            row = {"full_name": full_name, "first_name": first, "last_name": last, "job_title": title,
                   "company_name": self.company["company_name"], "job_company_website": "northstar.example.test",
                   "linkedin_url": profile, "email": "should-ignore@example.test", "phone": "555-0100"}
            rows.append(row)
            if full_name != "Fran Northstar":
                evidence_map[profile.replace("https://www.", "").rstrip("/")] = [
                    source("identity", full_name, title, self.company["company_name"], "northstar.example.test", profile=profile),
                    source("employment", full_name, title, self.company["company_name"], "northstar.example.test", profile=profile),
                    source("responsibilities", full_name, title, self.company["company_name"], "northstar.example.test", profile=profile, responsibilities=responsibilities),
                ]
        provider = FixturePeopleProvider(rows)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            report = discover_contacts({"company_id": self.company["id"], "max_contacts_per_company": 3},
                                       db_path=self.db_path, provider=provider, evidence_by_profile=evidence_map, today=AS_OF)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(len(report["candidates"]), 3)
        self.assertEqual([item["persona_priority"] for item in report["candidates"]], ["priority_1", "priority_2", "priority_3"])
        self.assertEqual(len(report["rejected"]), 1)
        self.assertEqual(len(report["review_items"]), 1)
        self.assertTrue(all("email" not in item and "phone" not in item for item in report["candidates"]))
        self.assertEqual(report["verified_matches_not_returned_due_to_limit"], 1)

    def test_provider_failure_is_structured_without_retry_or_fallback(self):
        class FailingProvider:
            calls = 0
            def search_people(self, company, request):
                self.calls += 1
                raise RuntimeError("synthetic provider failure")
        provider = FailingProvider()
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            report = discover_contacts({"company_id": self.company["id"]}, db_path=self.db_path, provider=provider)
        self.assertEqual(report["status"], "error")
        self.assertEqual(provider.calls, 1)
        self.assertEqual(report["errors"][0]["message"], "RuntimeError")

    def test_disabled_provider_stays_unavailable_and_does_not_write(self):
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            report = discover_contacts({"company_id": self.company["id"]}, db_path=self.db_path, today=AS_OF)
        self.assertEqual(report["status"], "unavailable")
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)


class ContactPersistenceTests(ContactTestCase):
    def accepted_candidate(self):
        row = normalize_provider_match(self.row, self.company, self.company["normalized_domain"])
        return validate_contact_evidence(row, [dict(x) for x in self.evidence], allowed_personas=ALL_PERSONAS, today=AS_OF)

    def test_real_gate_blocks_persistence_and_direct_repository_calls(self):
        candidate = self.accepted_candidate()
        with self.assertRaises(ContactPersistenceBlocked):
            persist_contact_candidate(candidate, db_path=self.db_path, today=AS_OF)
        with self.assertRaises(PermissionError):
            create_contact(self.company["id"], full_name="Ada Northstar", db_path=self.db_path)
        with self.assertRaises(PermissionError):
            add_source_evidence(self.company["id"], "https://sources.example.test/a", "Synthetic claim.",
                                "contact_identity", "2026-11-16T10:00:00Z", contact_id="synthetic-contact",
                                db_path=self.db_path)
        with self.assertRaises(PermissionError):
            record_enrichment_attempt(self.company["id"], "Synthetic", "contact_lookup", "Failed",
                                      contact_id="synthetic-contact", db_path=self.db_path)
        with self.assertRaises(TypeError):
            create_contact(self.company["id"], full_name="Ada Northstar", authorized=True, db_path=self.db_path)
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)

    def test_mocked_trusted_gate_persists_contact_and_linked_evidence_transactionally(self):
        candidate = self.accepted_candidate()
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            saved = persist_contact_candidate(candidate, db_path=self.db_path, today=AS_OF)
        self.assertEqual(saved["contact"]["full_name"], "Ada Northstar")
        self.assertIsNone(saved["contact"]["email_address"])
        self.assertEqual(len(saved["evidence"]), 3)
        self.assertTrue(all(item["contact_id"] == saved["contact"]["id"] for item in saved["evidence"]))
        self.assertTrue(any("publication dates" in item for item in saved["metadata_persisted"]))
        self.assertEqual(saved["research_record"]["research_status"], "Accepted")
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM source_evidence WHERE contact_id = ?", (saved["contact"]["id"],)).fetchone()[0], 3)
            self.assertEqual(connection.execute("SELECT qualification_status FROM companies WHERE id = ?", (self.company["id"],)).fetchone()[0], "Qualified")

    def test_persistence_revalidates_forged_status_and_incomplete_evidence(self):
        candidate = self.accepted_candidate()
        candidate["evidence"] = []
        candidate["research_status"] = "Accepted"
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            with self.assertRaises(ValueError):
                persist_contact_candidate(candidate, db_path=self.db_path, today=AS_OF)
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)

    def test_repository_transaction_rolls_back_contact_when_evidence_is_invalid(self):
        evidence = [{"source_url": "https://sources.example.test/ok", "claim_supported": "Synthetic source.",
                     "evidence_type": "identity", "date_accessed": "2026-11-16T10:00:00Z"},
                    {"source_url": "javascript:alert(1)", "claim_supported": "Bad source.",
                     "evidence_type": "employment", "date_accessed": "2026-11-16T10:00:00Z"}]
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", side_effect=self.mock_trusted_gate):
            with self.assertRaises(ValueError):
                create_contact_with_evidence(self.company["id"], full_name="Ada Northstar", evidence=evidence, db_path=self.db_path)
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM contacts").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM source_evidence WHERE contact_id IS NOT NULL").fetchone()[0], 0)

    def test_company_gate_false_after_qualification_reset_blocks_and_preserves_existing_state(self):
        candidate = self.accepted_candidate()
        with connect_database(self.db_path) as connection:
            connection.execute("UPDATE companies SET qualification_status = NULL WHERE id = ?", (self.company["id"],))
        with self.assertRaises(ContactPersistenceBlocked):
            persist_contact_candidate(candidate, db_path=self.db_path, today=AS_OF)
        self.assertIsNone(get_company(self.company["id"], db_path=self.db_path)["qualification_status"])


if __name__ == "__main__":
    unittest.main()
