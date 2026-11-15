"""Offline tests for reviewed company discovery and isolated persistence."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import connect_database, initialize_database
from gtm_engine.discovery.pilot import (
    PilotEvidence,
    PilotRecord,
    build_pilot_report,
    persist_pilot_report,
)
from gtm_engine.discovery.deepline import DiscoveryInput, normalize_serper_response


def record(number: int) -> PilotRecord:
    name = f"Synthetic Multifamily Developer {number}"
    url = f"https://developer{number}.example.test/company"
    at = "2026-11-15T05:00:00Z"
    evidence = (
        PilotEvidence(url, at, f"Official page identifies {name}.", "existence"),
        PilotEvidence(url, at, "Official page reports a US office.", "us_business_presence"),
        PilotEvidence(url, at, "Official page describes its direct development work.", "direct_development"),
        PilotEvidence(url, at, "Official evidence supports the company as the prospect entity.", "eligible_entity"),
    )
    return PilotRecord(name, f"https://developer{number}.example.test", f"City {number}, TX", evidence, True)


class DiscoveryPilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.db_path = Path(self.temp_dir.name) / "pilot.db"
        initialize_database(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_five_company_pilot_accepts_only_reviewed_evidence_backed_records(self) -> None:
        report = build_pilot_report([record(i) for i in range(5)], target_count=5)
        self.assertEqual(report.as_dict()["candidate_count"], 5)
        self.assertTrue(all(c["discovery_status"] == "evidence_backed_candidate" for c in report.candidates))

    def test_ten_company_pilot_uses_synthetic_fixture_records(self) -> None:
        report = build_pilot_report([record(i) for i in range(10)], target_count=10)
        self.assertEqual(len(report.candidates), 10)
        self.assertTrue(all("Synthetic" in c["company_name"] for c in report.candidates))

    def test_confirmed_duplicate_within_batch_is_rejected_without_merging(self) -> None:
        first = record(1)
        duplicate = PilotRecord(
            first.company_name, first.company_website, first.company_location,
            first.evidence, True, confirmed_duplicate_of="company-1",
        )
        report = build_pilot_report([first, duplicate], target_count=5)
        self.assertEqual(len(report.candidates), 1)
        self.assertEqual(len(report.rejected_duplicates), 1)

    def test_identity_collision_without_confirmation_goes_to_review(self) -> None:
        first = record(1)
        collision = PilotRecord("Synthetic Multifamily Developer 1 LLC", first.company_website,
                                "Different Entity, TX", first.evidence, True)
        report = build_pilot_report([first, collision], target_count=5)
        self.assertEqual(len(report.candidates), 1)
        self.assertEqual(len(report.needs_review), 1)
        self.assertEqual(report.needs_review[0]["discovery_status"], "needs_review")

    def test_cross_batch_duplicate_is_detected_against_prior_records(self) -> None:
        prior = [{"company_name": record(1).company_name, "company_website": record(1).company_website}]
        report = build_pilot_report([record(1), record(2)], target_count=5, prior_candidates=prior)
        self.assertEqual([c["company_name"] for c in report.candidates], [record(2).company_name])
        self.assertEqual(len(report.needs_review), 1)

    def test_missing_website_is_null_and_does_not_get_invented(self) -> None:
        source = record(1)
        no_site = PilotRecord(source.company_name, None, source.company_location, source.evidence, True)
        report = build_pilot_report([no_site], target_count=1)
        self.assertEqual(len(report.candidates), 1)
        self.assertIsNone(report.candidates[0]["company_website"])
        self.assertIn("not verified", report.candidates[0]["notes"])

    def test_invalid_website_is_sent_to_review(self) -> None:
        source = record(1)
        invalid = PilotRecord(source.company_name, "javascript:alert(1)", source.company_location,
                              source.evidence, True)
        report = build_pilot_report([invalid], target_count=1)
        self.assertEqual(report.candidates, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_records_beyond_target_are_not_dropped_or_counted(self) -> None:
        report = build_pilot_report([record(1), record(2)], target_count=1)
        self.assertEqual(len(report.candidates), 1)
        self.assertEqual(len(report.needs_review), 1)

    def test_missing_or_malformed_evidence_requires_review(self) -> None:
        source = record(1)
        incomplete = PilotRecord(source.company_name, source.company_website, source.company_location,
                                 source.evidence[:2], True)
        report = build_pilot_report([incomplete], target_count=1)
        self.assertEqual(report.candidates, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_missing_eligible_entity_evidence_requires_review(self) -> None:
        source = record(1)
        incomplete = PilotRecord(source.company_name, source.company_website, source.company_location,
                                 source.evidence[:3], True)
        report = build_pilot_report([incomplete], target_count=1)
        self.assertEqual(report.candidates, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_non_utc_evidence_timestamp_requires_review(self) -> None:
        source = record(1)
        evidence = list(source.evidence)
        evidence[0] = PilotEvidence(
            evidence[0].source_url, "2026-11-15T13:00:00+08:00", evidence[0].supports,
            evidence[0].evidence_type,
        )
        record_with_non_utc = PilotRecord(source.company_name, source.company_website,
                                          source.company_location, tuple(evidence), True)
        report = build_pilot_report([record_with_non_utc], target_count=1)
        self.assertEqual(report.candidates, [])
        self.assertEqual(len(report.needs_review), 1)

    def test_search_snippet_never_becomes_an_evidence_backed_candidate(self) -> None:
        raw = {"ok": True, "toolResponse": {"rawV2": {"organic": [{
            "title": "Unverified Example Developer", "link": "https://news.example.test/story",
            "snippet": "Claims to be a developer.",
        }]}}}
        normalized = normalize_serper_response(raw, DiscoveryInput(target_count=1)).as_dict()
        self.assertEqual(normalized["candidates"], [])
        self.assertEqual(normalized["candidate_count"], 0)
        self.assertIsNone(normalized["review_items"][0]["company_name"])
        self.assertEqual(build_pilot_report([
            PilotRecord(None, evidence=(), reviewed=False)
        ], target_count=1).candidates, [])

    def test_persistence_is_read_back_and_does_not_assign_icp_qualification(self) -> None:
        report = build_pilot_report([record(1)], target_count=1)
        result = persist_pilot_report(report, self.db_path)
        self.assertEqual(result["saved_count"], 1)
        self.assertTrue(result["records"][0]["verified"])
        with connect_database(self.db_path) as connection:
            company = connection.execute("SELECT * FROM companies").fetchone()
            evidence = connection.execute("SELECT * FROM source_evidence").fetchall()
        self.assertIsNone(company["qualification_status"])
        self.assertEqual(len(evidence), 4)
        self.assertEqual({row["evidence_type"] for row in evidence}, {
            "existence", "us_business_presence", "direct_development", "eligible_entity"
        })
        self.assertEqual(evidence[0]["date_accessed"], "2026-11-15T05:00:00Z")
        self.assertTrue(all(c["database_persistence_status"] == "saved_and_read_back" for c in report.candidates))

    def test_pilot_b_candidates_and_review_records_persist_without_changing_prior_evidence(self) -> None:
        with connect_database(self.db_path) as connection:
            connection.execute(
                """INSERT INTO companies (id, company_name, normalized_name, created_at, updated_at)
                   VALUES ('pilot-a', 'Pilot A Synthetic Co.', 'pilot a synthetic co.', 'now', 'now')"""
            )
            for index in range(27):
                connection.execute(
                    """INSERT INTO source_evidence (id, company_id, source_url, claim_supported,
                           evidence_type, date_accessed, created_at)
                       VALUES (?, 'pilot-a', ?, 'Prior Pilot A evidence', 'company_discovery', ?, 'now')""",
                    (f"pilot-a-evidence-{index}", f"https://source{index}.example.test/", "2026-11-15T00:00:00Z"),
                )
        complete = record(2)
        uncertain = PilotRecord(
            "Synthetic Uncertain Developer", "https://uncertain.example.test", "Austin, TX",
            (complete.evidence[0],), reviewed=False,
        )
        report = build_pilot_report([complete, uncertain], target_count=1)
        result = persist_pilot_report(report, self.db_path)
        self.assertEqual(result["saved_count"], 2)
        self.assertEqual({r["record_type"] for r in result["records"]},
                         {"discovery_candidate", "discovery_needs_review"})
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM source_evidence WHERE company_id = 'pilot-a'"
            ).fetchone()[0], 27)
            statuses = {
                row["company_name"]: row["business_classification"]
                for row in connection.execute(
                    "SELECT company_name, business_classification FROM companies WHERE id <> 'pilot-a'"
                )
            }
            qualifications = [row[0] for row in connection.execute(
                "SELECT qualification_status FROM companies"
            )]
        self.assertEqual(statuses[complete.company_name], "discovery_candidate")
        self.assertEqual(statuses[uncertain.company_name], "discovery_needs_review")
        self.assertTrue(all(value is None for value in qualifications))

    def test_duplicate_failure_rolls_back_all_records_in_the_batch(self) -> None:
        existing = record(2)
        report = build_pilot_report([record(1)], target_count=1)
        with connect_database(self.db_path) as connection:
            connection.execute(
                """INSERT INTO companies (id, company_name, normalized_name, normalized_domain,
                       created_at, updated_at) VALUES ('existing', ?, ?, ?, 'now', 'now')""",
                (existing.company_name, existing.company_name.casefold(), "developer2.example.test"),
            )
        # Add a colliding record after a valid candidate so the transaction must roll back the first.
        report.candidates.append({
            "company_name": existing.company_name,
            "company_website": existing.company_website,
            "company_location": existing.company_location,
            "evidence": [{"source_url": e.source_url, "accessed_at": e.accessed_at,
                          "supports": e.supports} for e in existing.evidence],
            "discovery_status": "evidence_backed_candidate",
            "database_persistence_status": "not_saved",
        })
        with self.assertRaises(ValueError):
            persist_pilot_report(report, self.db_path)
        with connect_database(self.db_path) as connection:
            names = [r[0] for r in connection.execute("SELECT company_name FROM companies")]
        self.assertEqual(names, [existing.company_name])

    def test_persistence_rejects_candidate_with_missing_evidence_and_rolls_back(self) -> None:
        report = build_pilot_report([record(1)], target_count=1)
        report.candidates[0]["evidence"] = [
            item for item in report.candidates[0]["evidence"]
            if item["evidence_type"] != "eligible_entity"
        ]
        with self.assertRaises(ValueError):
            persist_pilot_report(report, self.db_path)
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 0)

    def test_persistence_rejects_candidate_with_invalid_website_and_rolls_back(self) -> None:
        report = build_pilot_report([record(1)], target_count=1)
        report.candidates[0]["company_website"] = "javascript:alert(1)"
        with self.assertRaises(ValueError):
            persist_pilot_report(report, self.db_path)
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 0)

    def test_persistence_rejects_same_name_different_domain_in_batch(self) -> None:
        report = build_pilot_report([record(1), record(2)], target_count=2)
        report.candidates[1]["company_name"] = report.candidates[0]["company_name"]
        with self.assertRaises(ValueError):
            persist_pilot_report(report, self.db_path)
        with connect_database(self.db_path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companies").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
