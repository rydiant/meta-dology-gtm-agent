"""Offline tests for the observed Deepline discovery response contract."""

import csv
import json
import tempfile
import unittest
from pathlib import Path

from gtm_engine import deepline_pilot_input as adapter, manual_pilot


def discovery_capture(*rows):
    return {
        "tool_id": adapter.TOOL_ID,
        "captured_at_utc": "2025-04-01T12:00:00Z",
        "receipt": {
            "status": "completed", "job_id": "synthetic-search-job",
            "toolResponse": {"rawV2": {"rows": list(rows), "row_count_returned": len(rows), "truncated": False}},
        },
    }


class DeeplinePilotInputTests(unittest.TestCase):
    def setUp(self):
        self.company = {
            "company_name": "Fictional Developer LLC", "domain": "www.fictional.example.test",
            "location": "Texas, United States", "industry": "Real Estate", "employee_count": 50,
            "project_name": "Unsupported project", "project_value_usd": "9000000",
        }

    def test_maps_exact_phase_11_columns_without_promoting_provider_facts(self):
        row = adapter.candidate_rows(discovery_capture(self.company))[0]
        self.assertEqual(tuple(row), manual_pilot.INPUT_FIELDS)
        self.assertEqual(row["company_website"], "https://fictional.example.test")
        for key in ("us_presence", "entity_type", "project_name", "project_value_usd",
                    "activity_url", "decision_maker_name", "candidate_email"):
            self.assertEqual(row[key], "")

    def test_rejects_partial_or_wrong_tool_response(self):
        capture = discovery_capture(self.company)
        capture["receipt"]["toolResponse"]["rawV2"]["truncated"] = True
        with self.assertRaisesRegex(ValueError, "complete rawV2"):
            adapter.candidate_rows(capture)
        capture["tool_id"] = "unrelated_tool"
        with self.assertRaisesRegex(ValueError, "company search capture"):
            adapter.candidate_rows(capture)

    def test_duplicate_domains_and_formula_names_are_rejected(self):
        duplicate = dict(self.company, domain="FICTIONAL.example.test")
        with self.assertRaisesRegex(ValueError, "Duplicate company"):
            adapter.candidate_rows(discovery_capture(self.company, duplicate))
        with self.assertRaisesRegex(ValueError, "unsafe name"):
            adapter.candidate_rows(discovery_capture(dict(self.company, company_name=" =1+1 ")))

    def test_cli_handoff_preserves_review_and_does_not_overwrite_corrections(self):
        with tempfile.TemporaryDirectory() as location:
            directory = Path(location)
            (directory / "capture.json").write_text(json.dumps(discovery_capture(self.company)), encoding="utf-8")
            args = ["--private-dir", location, "--input", "capture.json"]
            self.assertEqual(adapter.main(args), 0)
            result = manual_pilot.assess(directory, "deepline-research.csv")[0]
            self.assertEqual(result["qualification_status"], "Needs Review")
            self.assertIn("documented development or total project cost", result["qualification_reasons"])
            output = directory / "deepline-research.csv"
            with output.open(encoding="utf-8", newline="") as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 1)
            updated = output.read_bytes() + b"operator correction"
            output.write_bytes(updated)
            with self.assertRaises(SystemExit):
                adapter.main(args)
            self.assertEqual(output.read_bytes(), updated)
