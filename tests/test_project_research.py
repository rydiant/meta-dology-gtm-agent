"""Offline tests for project research safety, evidence, and SQLite persistence."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from dataclasses import replace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import connect_database, initialize_database
from gtm_engine.research.models import ProjectResearchInput
from gtm_engine.research.persistence import PersistenceRejected, persist_reviewed_projects
from gtm_engine.research.providers import DisabledProvider, FixtureProvider, ProviderUnavailable
from gtm_engine.research.service import research_projects
from gtm_engine.research.validation import validate_research_input


NOW = "2026-11-15T21:17:51Z"
COMPANY_ID = "hanover-test"
COMPANY = "Hanover Company"
PROJECT = "Hanover Sugar Land"
URL = "https://www.hanoverco.com/property/hanover-sugar-land/"


def project(**overrides):
    row = {
        "project_name": PROJECT,
        "project_location": "Sugar Land, TX",
        "project_type": "Multifamily",
        "project_stage": "Under construction",
        "project_status": "Under construction as reported on the official project page",
        "project_value_usd": None,
        "development_involvement": "Hanover Company lists and develops the multifamily project in its official portfolio.",
        "developer_company_id": COMPANY_ID,
        "developer_company_name": COMPANY,
        "research_status": "verified",
        "reviewed": True,
        "evidence": [{
            "source_url": URL,
            "source_title": "Hanover Sugar Land - Hanover Company",
            "published_at": None,
            "accessed_at": NOW,
            "claim_supported": "Hanover Company’s official portfolio identifies Hanover Sugar Land in Sugar Land, Texas as a 360-unit multifamily project and reports its status as under construction.",
        }, {
            "source_url": "https://www.hanoverco.com/multifamily/",
            "source_title": "Development Excellence - Hanover Company",
            "published_at": None,
            "accessed_at": NOW,
            "claim_supported": "Hanover Company describes its multifamily development business and its full-cycle development capabilities.",
        }],
        "missing_information": ["Project value is not stated on the reviewed page."],
        "conflicting_information": [],
    }
    row.update(overrides)
    return row


class ProjectResearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.db = Path(self.temp.name) / "research.db"
        initialize_database(self.db)
        with connect_database(self.db) as c:
            c.execute(
                """INSERT INTO companies (id, company_name, company_website, normalized_name,
                   normalized_domain, company_location, business_classification, qualification_status,
                   created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                (COMPANY_ID, COMPANY, "https://hanoverco.com", "hanover company", "hanoverco.com",
                 "Houston, TX", "discovery_candidate", NOW, NOW),
            )
            for i in range(3):
                c.execute(
                    """INSERT INTO source_evidence (id, company_id, source_url, claim_supported,
                       evidence_type, date_accessed, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (f"prior-{i}", COMPANY_ID, f"https://source{i}.example/", "prior company evidence",
                     "company_discovery", NOW, NOW),
                )
        self.request = ProjectResearchInput(COMPANY_ID, COMPANY, "https://hanoverco.com", target_count=2)

    def tearDown(self):
        self.temp.cleanup()

    def run_report(self, rows):
        reviewed = {
            (row["project_name"], row.get("project_location"))
            for row in rows if isinstance(row, dict) and row.get("reviewed") is True
            and row.get("research_status") in {"verified", "historical"} and row.get("project_name")
        }
        return research_projects(self.request, FixtureProvider(rows), db_path=self.db,
                                 reviewed_project_keys=reviewed)

    def test_input_validation_requires_existing_company_fields_and_positive_count(self):
        with self.assertRaises(ValueError):
            validate_research_input(ProjectResearchInput("", COMPANY))
        with self.assertRaises(ValueError):
            validate_research_input(ProjectResearchInput(COMPANY_ID, COMPANY, target_count=0))
        with self.assertRaises(ValueError):
            validate_research_input(ProjectResearchInput(COMPANY_ID, COMPANY, target_count=True))

    def test_nulls_remain_null_and_source_dates_are_separate(self):
        report = self.run_report([project(project_value_usd=None)])
        item = report.projects[0]
        self.assertIsNone(item.project_value_usd)
        self.assertIsNone(item.evidence[0].published_at)
        self.assertEqual(item.evidence[0].accessed_at, NOW)
        self.assertIsNone(report.as_dict()["qualification_status"])

    def test_company_id_and_exact_name_anchor_are_required(self):
        wrong = ProjectResearchInput(COMPANY_ID, "Hanover Group", "https://hanoverco.com")
        result = research_projects(wrong, FixtureProvider([project()]), db_path=self.db)
        self.assertEqual(result.projects, [])
        self.assertEqual(result.errors[0]["code"], "company_identity_mismatch")

    def test_provider_is_not_called_when_company_anchor_is_invalid(self):
        class CountingProvider:
            called = False
            def search_projects(self, request):
                self.called = True
                return [project()]
        provider = CountingProvider()
        request = ProjectResearchInput(COMPANY_ID, "Other company")
        research_projects(request, provider, db_path=self.db)
        self.assertFalse(provider.called)

    def test_mismatched_developer_entity_goes_to_review(self):
        report = self.run_report([project(developer_company_id="other", developer_company_name="Hanover Affiliate")])
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_subsidiary_joint_venture_and_passive_owner_roles_go_to_review(self):
        for role in ("Hanover affiliate subsidiary", "Hanover joint venture participant", "Passive owner only"):
            with self.subTest(role=role):
                report = self.run_report([project(development_involvement=role)])
                self.assertEqual(report.projects, [])
                self.assertEqual(len(report.needs_review), 1)

    def test_source_without_project_developer_relationship_goes_to_review(self):
        report = self.run_report([project(evidence=[{
            "source_url": URL, "source_title": None, "published_at": None,
            "accessed_at": NOW, "claim_supported": "A 360-unit project is under construction."
        }])])
        self.assertEqual(report.projects, [])
        self.assertIn("source claims do not explicitly connect", " ".join(report.needs_review[0].missing_information))

    def test_persistence_rechecks_source_link_instead_of_trusting_service_report(self):
        report = self.run_report([project()])
        good = report.projects[0]
        bad_evidence = replace(good.evidence[0], claim_supported="A building project is under construction.")
        report.projects[0] = replace(good, evidence=(bad_evidence, good.evidence[1]))
        with self.assertRaises(PersistenceRejected):
            persist_reviewed_projects(report, db_path=self.db)
        with connect_database(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM projects").fetchone()[0], 0)

    def test_unreviewed_or_needs_review_records_are_not_promoted(self):
        for raw in (project(reviewed=False), project(research_status="needs_review")):
            with self.subTest(status=raw["research_status"], reviewed=raw["reviewed"]):
                report = self.run_report([raw])
                self.assertEqual(report.projects, [])
                self.assertEqual(len(report.needs_review), 1)

    def test_provider_payload_cannot_self_assert_human_review(self):
        report = research_projects(self.request, FixtureProvider([project(reviewed=True)]), db_path=self.db)
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)
        self.assertFalse(report.needs_review[0].reviewed)

    def test_same_project_name_at_different_locations_stays_in_review(self):
        first = project()
        second = project(project_location="Houston, TX")
        report = self.run_report([first, second])
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 2)
        self.assertTrue(all("different or uncertain location" in " ".join(r.missing_information)
                            for r in report.needs_review))

    def test_malformed_publication_and_monetary_values_are_not_silently_dropped(self):
        bad = project(evidence=[{**project()["evidence"][0], "published_at": 2026}],
                      value_metadata="unknown structure")
        report = self.run_report([bad])
        self.assertEqual(report.projects, [])
        self.assertTrue(report.needs_review[0].normalization_issues)

    def test_unknown_project_value_is_not_inferred(self):
        report = self.run_report([project(project_value_usd=None)])
        self.assertEqual(report.projects[0].project_value_usd, None)

    def test_explicit_filters_are_not_broadened(self):
        request = ProjectResearchInput(COMPANY_ID, COMPANY, "https://hanoverco.com",
                                       geography="California", project_types=("Mixed-use",), target_count=1)
        report = research_projects(request, FixtureProvider([project()]), db_path=self.db)
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)
        self.assertTrue(any("geography" in reason for reason in report.needs_review[0].missing_information))

    def test_source_urls_with_credential_or_email_query_data_are_rejected(self):
        bad = project(evidence=[{"source_url": "https://example.com/page?access_token=not-a-real-token",
                                 "accessed_at": NOW, "claim_supported": "Hanover Company listed Hanover Sugar Land."}])
        report = self.run_report([bad])
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_sensitive_content_in_research_claim_is_blocked(self):
        row = project()
        row["evidence"] = [{**row["evidence"][0],
                             "claim_supported": "Hanover Company lists Hanover Sugar Land; api_key=not-a-real-key"},
                            row["evidence"][1]]
        report = self.run_report([row])
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_conflicting_value_or_stage_facts_require_review(self):
        for field, value in (("conflicting_information", ("Two sources report different project costs.",)),
                             ("conflicting_information", ("Sources report conflicting stages.",))):
            with self.subTest(value=value):
                report = self.run_report([project(**{field: value})])
                self.assertEqual(report.projects, [])
                self.assertEqual(len(report.needs_review), 1)

    def test_source_stage_observations_are_compared_automatically(self):
        raw = project()
        raw["evidence"] = [
            {**raw["evidence"][0], "reported_project_stage": "Under construction"},
            {**raw["evidence"][1], "reported_project_stage": "Pre-development"},
        ]
        report = self.run_report([raw])
        self.assertEqual(report.projects, [])
        self.assertTrue(any("different project stages" in value
                            for value in report.needs_review[0].conflicting_information))

    def test_source_monetary_observations_are_compared_without_conflating_types(self):
        conflicting = project()
        conflicting["evidence"] = [
            {**conflicting["evidence"][0], "reported_value_metadata": {
                "amount": 50_000_000, "currency": "USD", "value_type": "development_cost"}},
            {**conflicting["evidence"][1], "reported_value_metadata": {
                "amount": 55_000_000, "currency": "USD", "value_type": "development_cost"}},
        ]
        report = self.run_report([conflicting])
        self.assertEqual(report.projects, [])
        self.assertTrue(any("different amounts" in value
                            for value in report.needs_review[0].conflicting_information))

        distinct_types = project()
        distinct_types["evidence"] = [
            {**distinct_types["evidence"][0], "reported_value_metadata": {
                "amount": 50_000_000, "currency": "USD", "value_type": "purchase_price"}},
            {**distinct_types["evidence"][1], "reported_value_metadata": {
                "amount": 55_000_000, "currency": "USD", "value_type": "development_cost"}},
        ]
        distinct_report = self.run_report([distinct_types])
        self.assertEqual(len(distinct_report.projects), 1)
        self.assertEqual(distinct_report.projects[0].project_value_usd, None)

    def test_monetary_types_are_not_conflated_or_converted_without_rate_provenance(self):
        purchase = project(value_metadata={"amount": 50_000_000, "currency": "USD", "value_type": "purchase_price"})
        self.assertIsNone(self.run_report([purchase]).projects[0].project_value_usd)
        unsupported_currency = project(value_metadata={"amount": 10_000_000, "currency": "EUR", "value_type": "development_cost"})
        self.assertIsNone(self.run_report([unsupported_currency]).projects[0].project_value_usd)
        converted = project(value_metadata={"amount": 10_000_000, "currency": "EUR", "value_type": "development_cost",
                                            "usd_exchange_rate": 1.1, "exchange_rate_date": "2026-11-01"})
        self.assertEqual(self.run_report([converted]).projects[0].project_value_usd, 11_000_000)

    def test_invalid_monetary_metadata_routes_to_review(self):
        for metadata in ({"amount": -5, "currency": "USD", "value_type": "development_cost"},
                         {"amount": 10, "currency": "EUR", "value_type": "development_cost",
                          "usd_exchange_rate": 1.2, "exchange_rate_date": "not-a-date"}):
            with self.subTest(metadata=metadata):
                report = self.run_report([project(value_metadata=metadata)])
                self.assertEqual(report.projects, [])
                self.assertEqual(len(report.needs_review), 1)

    def test_historical_status_is_separated_from_current_pipeline(self):
        record = project(research_status="historical", project_status="Completed", project_stage="Completed")
        report = self.run_report([record])
        self.assertEqual(report.projects[0].research_status, "historical")
        self.assertNotEqual(report.projects[0].project_status.casefold(), "under construction")

    def test_exact_duplicate_in_batch_is_reported_without_merge(self):
        report = self.run_report([project(), project()])
        self.assertEqual(len(report.projects), 1)
        self.assertEqual(len(report.duplicates), 1)

    def test_invalid_url_and_non_utc_timestamp_route_to_review(self):
        bad = project(evidence=[{"source_url": "javascript:alert(1)", "accessed_at": "2026-11-15T13:17:51+08:00",
                                "claim_supported": "unsupported"}])
        report = self.run_report([bad])
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_malformed_provider_row_is_reported(self):
        report = self.run_report(["bad row"])
        self.assertEqual(report.projects, [])
        self.assertEqual(report.errors[0]["code"], "malformed_project_row")

    def test_disabled_provider_fails_closed(self):
        with self.assertRaises(ProviderUnavailable):
            DisabledProvider().search_projects(self.request)

    def test_unreviewed_project_cannot_be_persisted(self):
        report = self.run_report([project(reviewed=False)])
        self.assertEqual(report.projects, [])
        self.assertEqual(len(report.needs_review), 1)
        self.assertEqual(persist_reviewed_projects(report, db_path=self.db)["saved_count"], 0)
        with connect_database(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM projects").fetchone()[0], 0)

    def test_reviewed_projects_save_transactionally_and_read_back(self):
        report = self.run_report([project()])
        result = persist_reviewed_projects(report, db_path=self.db)
        self.assertEqual(result["saved_count"], 1)
        self.assertTrue(result["records"][0]["read_back"])
        self.assertIsNone(result["records"][0]["qualification_status"])
        with connect_database(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM projects").fetchone()[0], 1)
            self.assertEqual(c.execute("SELECT count(*) FROM source_evidence WHERE company_id = ?", (COMPANY_ID,)).fetchone()[0], 5)
            self.assertTrue(all(r[0] is None for r in c.execute("SELECT qualification_status FROM companies")))

    def test_source_metadata_remains_in_returned_report_and_persisted_claim(self):
        raw = project(project_value_usd=75_000_000, value_metadata={
            "amount": 75_000_000, "currency": "USD", "value_type": "development_cost"
        })
        raw["evidence"] = [
            {**raw["evidence"][0], "published_at": "2026-01-15",
             "reported_project_stage": "Under construction",
             "reported_value_metadata": {"amount": 75_000_000, "currency": "USD",
                                         "value_type": "development_cost"}},
            raw["evidence"][1],
        ]
        report = self.run_report([raw])
        self.assertEqual(report.projects[0].evidence[0].published_at, "2026-01-15")
        self.assertEqual(report.projects[0].evidence[0].reported_project_stage, "Under construction")
        self.assertEqual(report.projects[0].evidence[0].reported_value_metadata["amount"], 75_000_000)
        persist_reviewed_projects(report, db_path=self.db)
        with connect_database(self.db) as c:
            claims = [r[0] for r in c.execute(
                "SELECT claim_supported FROM source_evidence WHERE project_id = (SELECT id FROM projects LIMIT 1)"
            )]
        self.assertTrue(any("Source publication date: 2026-01-15" in claim for claim in claims))
        self.assertTrue(any("Source-reported value metadata" in claim for claim in claims))

    def test_identity_failure_rolls_back_entire_batch(self):
        report = self.run_report([project(), project(project_name="Other project", developer_company_id="not-hanover")])
        report.projects.append(report.needs_review.pop())
        report.projects[1] = type(report.projects[0])(**{
            **report.projects[1].__dict__, "research_status": "verified", "developer_company_id": "not-hanover",
            "reviewed": True, "missing_information": (),
        })
        with self.assertRaises(PersistenceRejected):
            persist_reviewed_projects(report, db_path=self.db)
        with connect_database(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM projects").fetchone()[0], 0)

    def test_existing_project_duplicate_is_not_overwritten(self):
        report = self.run_report([project()])
        persist_reviewed_projects(report, db_path=self.db)
        with self.assertRaises(PersistenceRejected):
            persist_reviewed_projects(report, db_path=self.db)


if __name__ == "__main__":
    unittest.main()
