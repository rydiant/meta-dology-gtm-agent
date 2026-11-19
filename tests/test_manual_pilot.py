"""Phase 11 file-only tests, using fictional evidence and temporary directories."""

import csv
import json
import tempfile
import unittest
from pathlib import Path

from gtm_engine import manual_pilot as pilot


class ManualPilotTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.directory = Path(sandbox.name).resolve()
        website = "https://fictional.example.test"
        self.row = dict.fromkeys(pilot.INPUT_FIELDS, "")
        self.row.update(
            record_id="test-1", company_name="Fictional Developer LLC", company_website=website,
            us_presence="yes", us_presence_url=website + "/registry", entity_type="independent developer",
            entity_url=website + "/company", project_name="Fictional Block", developer_name="Fictional Developer LLC",
            developer_relationship="direct", developer_url=website + "/developer", project_stage="construction",
            project_status="active", activity_url=website + "/latest-permit", project_value_usd="5000000",
            value_basis="total_development_cost", value_url=website + "/public-cost", researched_at_utc="2025-02-01T12:00:00Z",
            decision_maker_name="Fictional Reviewer Contact", decision_maker_title="VP of Development",
            decision_maker_company="Fictional Developer LLC", decision_maker_url=website + "/team",
            candidate_email="fictional-person@fictional.example.test",
        )

    def write_input(self, *records):
        with (self.directory / "research.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=pilot.INPUT_FIELDS)
            writer.writeheader()
            writer.writerows(records or [self.row])

    def assess(self):
        self.write_input()
        return pilot.assess(self.directory, "research.csv")[0]

    def command(self, *args):
        return pilot.main(["--private-dir", str(self.directory), *args, "--input", "research.csv"])

    def review(self, record, decision):
        return self.command("review", "--record-id", record["record_id"], "--snapshot", record["snapshot"],
                            "--reviewer", "Fictional Reviewer", "--decision", decision, "--reason", "Fictional check.")

    def evidence(self, **overrides):
        self.row["email_verification_file"] = "verification.json"
        address = self.row["candidate_email"]
        report = {
            "email": address, "result": "Valid", "verifier": "Fictional Verifier",
            "checked_at_utc": "2025-02-01T13:00:00Z", "evidence_url": "https://verifier.example.test/report",
            "evidence_excerpt": f"Address: {address}\nResult: Valid",
            **overrides,
        }
        (self.directory / "verification.json").write_text(json.dumps(report), encoding="utf-8")

    def test_documented_five_million_qualifies_for_manual_review_only(self):
        result = self.assess()
        self.assertEqual(result["qualification_status"], "Qualified")
        self.assertEqual(result["activity_url"], self.row["activity_url"])
        self.assertEqual(result["researched_at_utc"], self.row["researched_at_utc"])
        self.assertIn("NO PRODUCTION AUTHORIZATION", result["scope"])

    def test_missing_and_below_threshold_projects_do_not_qualify(self):
        for value in ("", "4999999.99"):
            with self.subTest(value=value):
                self.row["project_value_usd"] = value
                self.assertEqual(self.assess()["qualification_status"], "Needs Review")

    def test_sourced_excluded_company_is_disqualified(self):
        self.row["entity_type"] = "subsidiary"
        self.assertEqual(self.assess()["qualification_status"], "Disqualified")
        self.row["entity_url"] = ""
        self.assertEqual(self.assess()["qualification_status"], "Needs Review")

    def test_wrong_developer_and_missing_relationship_stay_in_review(self):
        self.row["developer_name"] = "Different Legal Entity"
        self.assertEqual(self.assess()["qualification_status"], "Needs Review")
        self.row["developer_name"] = self.row["company_name"]
        self.row["developer_relationship"] = ""
        self.assertEqual(self.assess()["qualification_status"], "Needs Review")

    def test_missing_or_credential_bearing_source_does_not_support_value(self):
        for evidence in ("", "https://fictional.example.test/cost?access_token=test-only"):
            with self.subTest(evidence=evidence):
                self.row["value_url"] = evidence
                result = self.assess()
                self.assertEqual(result["qualification_status"], "Needs Review")
                self.assertEqual(result["value_url"], "")

    def test_duplicate_name_or_domain_holds_every_matching_row(self):
        first = self.row
        for second in (
            dict(first, record_id="test-2", company_name="  fictional developer LLC  ", company_website=""),
            dict(first, record_id="test-2", company_name="Fictional Affiliate LLC", company_website="https://www.fictional.example.test"),
        ):
            self.write_input(first, second)
            rows = pilot.assess(self.directory, "research.csv")
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(item["qualification_status"] == "Needs Review" for item in rows))
            self.assertTrue(all("Duplicate company" in item["qualification_reasons"] for item in rows))

    def test_missing_contact_is_separate_from_company_qualification(self):
        self.row["decision_maker_name"] = ""
        result = self.assess()
        self.assertEqual(result["qualification_status"], "Qualified")
        self.assertEqual(result["decision_maker_status"], "Needs Review")

    def test_email_proof_requires_exact_address_and_supporting_excerpt(self):
        self.assertEqual(self.assess()["email_verification_status"], "Unverified")
        self.evidence(email="different@fictional.example.test")
        self.assertEqual(self.assess()["email_verification_status"], "Unverified")
        for excerpt in (f'Address: {self.row["candidate_email"]}\nResult: Invalid',
                        f'Address: other-{self.row["candidate_email"]}\nResult: Valid',
                        f'Address: {self.row["candidate_email"]}\nResult: Valid\nResult: Invalid'):
            with self.subTest(excerpt=excerpt):
                self.evidence(evidence_excerpt=excerpt)
                self.assertEqual(self.assess()["email_verification_status"], "Unverified")
        self.evidence()
        report = self.assess()
        self.assertEqual(report["email_verification_status"], "Valid (evidence supplied)")
        self.assertEqual(len(report["email_evidence_sha256"]), 64)

    def test_conflicting_research_is_held(self):
        self.row["uncertainty_notes"] = "Two sources give different project costs."
        self.assertEqual(self.assess()["qualification_status"], "Needs Review")

    def test_assess_cli_protects_formula_cells(self):
        self.row["decision_maker_title"] = '=HYPERLINK("https://fictional.example.test")'
        self.write_input()
        self.assertEqual(self.command("assess"), 0)
        with (self.directory / "review.csv").open(encoding="utf-8-sig", newline="") as handle:
            output = next(csv.DictReader(handle))
        self.assertTrue(output["decision_maker_title"].startswith("'="))

    def test_reprocessing_rejects_old_snapshot_and_preserves_review_history(self):
        original = self.assess()
        with self.assertRaises(SystemExit):
            self.review(original, "Accepted")
        self.assertFalse((self.directory / "review_log.jsonl").exists())
        self.assertEqual(self.review(original, "Needs Review"), 0)
        self.evidence()
        revised = self.assess()
        self.assertNotEqual(revised["snapshot"], original["snapshot"])
        with self.assertRaises(SystemExit):
            self.review(original, "Accepted")
        self.assertEqual(self.command("assess"), 0)
        self.assertEqual(self.review(revised, "Accepted"), 0)
        records = [json.loads(line) for line in (self.directory / "review_log.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["decision"] for row in records], ["Needs Review", "Accepted"])
        self.assertEqual([row["snapshot"] for row in records], [original["snapshot"], revised["snapshot"]])
        self.assertTrue(all(row["scope"] == "manual_pilot_only" and row["reviewed_at_utc"] for row in records))

    def test_repository_source_directory_and_input_path_escape_are_rejected(self):
        with self.assertRaises(ValueError):
            pilot._private_directory(pilot.REPOSITORY / "docs")
        with self.assertRaises(ValueError):
            pilot.assess(self.directory, "../research.csv")

    def test_template_contains_only_the_csv_contract(self):
        template = pilot.REPOSITORY / "docs" / "phase-11-input-template.csv"
        self.assertEqual(template.read_text(encoding="utf-8").splitlines(), [",".join(pilot.INPUT_FIELDS)])
