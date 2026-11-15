from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gtm_engine.database import initialize_database
from gtm_engine.qualification import (
    can_discover_contacts,
    evaluate_qualification,
    load_rules,
    persist_qualification,
)
from gtm_engine.qualification.persistence import QualificationPersistenceRejected
from gtm_engine.repository import add_source_evidence, create_company, create_project, get_company


class QualificationEngineTests(unittest.TestCase):
    def setUp(self):
        self.company = {"id": "company-1", "company_name": "Synthetic Development Co."}
        self.project = {
            "id": "project-1", "company_id": "company-1", "project_name": "Synthetic Tower",
            "project_stage": "Construction", "project_value_usd": 8_000_000,
        }
        self.evidence = []
        self.facts = []
        self._fact("us_business_presence", True)
        self._fact("eligible_prospect_entity", "eligible")
        self._fact("direct_development_involvement", "direct")
        self._project_fact("project_developer_identity", True)
        self._project_fact("direct_development_involvement", "direct")
        self._project_fact("project_stage", "Construction", current=True)
        self._project_fact("project_current_status", True, current=True)
        self._project_fact(
            "project_total_development_value_usd", 8_000_000,
            value_type="total_development_cost", currency="USD",
            original_amount=8_000_000, original_currency="USD",
        )

    def _evidence_row(self, project_id=None):
        evidence_id = f"evidence-{len(self.evidence) + 1}"
        self.evidence.append({
            "id": evidence_id,
            "company_id": self.company["id"],
            "project_id": project_id,
            "source_url": f"https://example.test/source/{evidence_id}",
            "claim_supported": "Synthetic reviewed source supporting a specific fact.",
            "date_accessed": "2026-11-16T00:00:00Z",
        })
        return evidence_id

    def _fact(self, fact, value):
        evidence_id = self._evidence_row()
        self.facts.append({"evidence_id": evidence_id, "fact": fact, "value": value, "reviewed": True})

    def _project_fact(self, fact, value, **metadata):
        evidence_id = self._evidence_row(self.project["id"])
        self.facts.append({
            "evidence_id": evidence_id, "fact": fact, "value": value,
            "entity_id": self.project["id"], "reviewed": True, **metadata,
        })

    def evaluate(self, *, projects=None, facts=None, company=None, evidence=None):
        return evaluate_qualification(
            company or self.company,
            [self.project] if projects is None else projects,
            self.evidence if evidence is None else evidence,
            self.facts if facts is None else facts,
            evaluated_at="2026-11-16T00:00:00Z",
        )

    def test_complete_caller_attestations_only_propose_qualification(self):
        result = self.evaluate()
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["provisional_rule_outcome"], "Qualified")
        self.assertIn(self.project["id"], result["qualifying_project_ids"])
        self.assertFalse(result["eligible_for_contact_discovery"])
        self.assertEqual(result["assessment_trust"], "untrusted_caller_assertions")

    def test_verified_non_us_company_is_disqualified(self):
        self.facts[0]["value"] = False
        result = self.evaluate()
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["provisional_rule_outcome"], "Disqualified")
        self.assertEqual(result["rule_results"]["us_business_presence"]["state"], "violated")

    def test_passive_property_owner_is_disqualified(self):
        self.facts[2]["value"] = "passive"
        next(f for f in self.facts if f["fact"] == "direct_development_involvement" and f.get("entity_id")) ["value"] = "passive"
        result = self.evaluate()
        self.assertEqual(result["provisional_rule_outcome"], "Disqualified")

    def test_subsidiary_and_joint_venture_are_disqualified(self):
        for entity_type in ("subsidiary", "joint venture"):
            with self.subTest(entity_type=entity_type):
                self.facts[1]["value"] = entity_type
                result = self.evaluate()
                self.assertEqual(result["qualification_status"], "Needs Review")
                self.assertEqual(result["provisional_rule_outcome"], "Disqualified")
        self.facts[1]["value"] = "eligible"

    def test_unknown_subsidiary_or_joint_venture_status_is_not_a_violation(self):
        facts = [fact for fact in self.facts if fact["fact"] != "eligible_prospect_entity"]
        result = self.evaluate(facts=facts)
        self.assertEqual(result["rule_results"]["eligible_prospect_entity"]["state"], "unknown")
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["provisional_rule_outcome"], "Needs Review")

    def test_missing_direct_developer_evidence_requires_review(self):
        result = self.evaluate(facts=[f for f in self.facts if f["fact"] != "direct_development_involvement"])
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["rule_results"]["direct_development_involvement"]["state"], "unknown")

    def test_missing_project_requires_review(self):
        result = self.evaluate(projects=[])
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertIn("At least one documented relevant project meeting all hard requirements", result["missing_information"])

    def test_missing_project_value_requires_review(self):
        facts = [f for f in self.facts if f["fact"] != "project_total_development_value_usd"]
        result = self.evaluate(facts=facts)
        project_rules = result["rule_results"]["projects"][0]["rule_results"]
        self.assertEqual(project_rules["qualifying_project_value"]["state"], "unknown")
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_supported_value_below_threshold_does_not_qualify(self):
        value_fact = next(f for f in self.facts if f["fact"] == "project_total_development_value_usd")
        value_fact["value"] = 4_999_999
        value_fact["original_amount"] = 4_999_999
        self.project["project_value_usd"] = 4_999_999
        result = self.evaluate()
        self.assertEqual(result["rule_results"]["projects"][0]["rule_results"]["qualifying_project_value"]["state"], "violated")
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_supported_value_at_or_above_threshold_qualifies(self):
        value_fact = next(f for f in self.facts if f["fact"] == "project_total_development_value_usd")
        value_fact["value"] = 5_000_000
        value_fact["original_amount"] = 5_000_000
        self.project["project_value_usd"] = 5_000_000
        self.assertEqual(self.evaluate()["provisional_rule_outcome"], "Qualified")

    def test_unsupported_value_type_remains_unknown(self):
        value_fact = next(f for f in self.facts if f["fact"] == "project_total_development_value_usd")
        value_fact["value_type"] = "purchase_price"
        result = self.evaluate()
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["rule_results"]["projects"][0]["rule_results"]["qualifying_project_value"]["state"], "unknown")

    def test_conflicting_project_values_are_reviewed(self):
        self._project_fact(
            "project_total_development_value_usd", 12_000_000,
            value_type="total_development_cost", currency="USD",
            original_amount=12_000_000, original_currency="USD",
        )
        result = self.evaluate()
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertTrue(any("conflicting project values" in item for item in result["conflicting_information"]))

    def test_current_supported_project_stage_satisfies_rule(self):
        result = self.evaluate()
        self.assertEqual(result["rule_results"]["projects"][0]["rule_results"]["current_project_stage"]["state"], "satisfied")

    def test_undated_or_ambiguous_stage_is_unknown(self):
        facts = [f for f in self.facts if f["fact"] != "project_stage"]
        result = self.evaluate(facts=facts)
        self.assertEqual(result["rule_results"]["projects"][0]["rule_results"]["current_project_stage"]["state"], "unknown")
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_completed_historical_project_does_not_qualify(self):
        status = next(f for f in self.facts if f["fact"] == "project_current_status")
        status["value"] = False
        result = self.evaluate()
        self.assertEqual(result["rule_results"]["projects"][0]["rule_results"]["current_project_status"]["state"], "violated")
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_one_fully_qualifying_project_among_multiple_qualifies(self):
        second = {**self.project, "id": "project-2", "project_name": "Other Tower"}
        result = self.evaluate(projects=[self.project, second])
        self.assertEqual(result["qualification_status"], "Needs Review")
        self.assertEqual(result["provisional_rule_outcome"], "Qualified")
        self.assertEqual(result["qualifying_project_ids"], [self.project["id"]])

    def test_insufficiently_researched_project_is_not_disqualified(self):
        result = self.evaluate(facts=[])
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_missing_mandatory_evidence_is_unknown_not_violation(self):
        result = self.evaluate(facts=[])
        self.assertTrue(all(result["rule_results"][name]["state"] == "unknown" for name in (
            "us_business_presence", "eligible_prospect_entity", "direct_development_involvement"
        )))
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_explanation_has_rule_evidence_and_missing_information(self):
        result = self.evaluate(projects=[])
        self.assertTrue(result["qualification_reason"])
        self.assertIn("us_business_presence", result["rule_results"])
        self.assertTrue(result["evidence_urls"])
        self.assertTrue(result["missing_information"])
        self.assertEqual(result["rules_version"], load_rules()["rules_version"])

    def test_non_usd_conversion_requires_original_amount_rate_and_date(self):
        value_fact = next(f for f in self.facts if f["fact"] == "project_total_development_value_usd")
        value_fact.update({"value": 7_000_000, "currency": "USD", "original_amount": 6_000_000,
                           "original_currency": "EUR", "exchange_rate": 1.16, "exchange_rate_date": "2026-11-01"})
        self.project["project_value_usd"] = 7_000_000
        self.assertEqual(self.evaluate()["provisional_rule_outcome"], "Qualified")
        value_fact.pop("exchange_rate_date")
        self.assertEqual(self.evaluate()["qualification_status"], "Needs Review")

    def test_raw_ai_prose_without_reviewed_fact_does_not_qualify(self):
        evidence = [{**row, "claim_supported": "AI says this is a US developer with a $20M active project."} for row in self.evidence]
        result = self.evaluate(facts=[], evidence=evidence)
        self.assertEqual(result["qualification_status"], "Needs Review")

    def test_source_evidence_with_credential_url_or_contact_data_is_not_accepted(self):
        contaminated = [{**row, "source_url": "https://example.test/page?access_token=synthetic"} for row in self.evidence]
        self.assertNotEqual(self.evaluate(evidence=contaminated)["provisional_rule_outcome"], "Qualified")

    def test_cross_company_and_invalid_source_evidence_is_ignored(self):
        foreign = [{**row, "company_id": "another-company"} for row in self.evidence]
        bad_url = [{**row, "source_url": "javascript:alert(1)"} for row in self.evidence]
        for evidence in (foreign, bad_url):
            result = self.evaluate(evidence=evidence)
            self.assertNotEqual(result["provisional_rule_outcome"], "Qualified")

    def test_no_network_api_or_outbound_call_is_made(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("network call")) as call:
            self.evaluate()
            call.assert_not_called()


class QualificationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "qualification.db"
        initialize_database(self.db_path)
        self.company = create_company("Synthetic Development Co.", company_location="Austin, TX", db_path=self.db_path)
        self.project = create_project(
            self.company["id"], "Synthetic Tower", project_stage="Construction",
            project_value_usd=8_000_000, db_path=self.db_path,
        )
        self.evidence_rows = []
        self.attestations = []
        self._attest("us_business_presence", True)
        self._attest("eligible_prospect_entity", "eligible")
        self._attest("direct_development_involvement", "direct")
        self._attest("project_developer_identity", True, project=True)
        self._attest("direct_development_involvement", "direct", project=True)
        self._attest("project_stage", "Construction", project=True, current=True)
        self._attest("project_current_status", True, project=True, current=True)
        self._attest("project_total_development_value_usd", 8_000_000, project=True,
                     value_type="total_development_cost", currency="USD",
                     original_amount=8_000_000, original_currency="USD")
        self.result = evaluate_qualification(
            self.company,
            [{**self.project, "company_id": self.company["id"]}],
            self.evidence_rows,
            self.attestations,
            evaluated_at="2026-11-16T00:00:00Z",
        )

    def tearDown(self):
        self.temp.cleanup()

    def _attest(self, fact, value, project=False, **metadata):
        row = add_source_evidence(
            self.company["id"], f"https://example.test/{len(self.evidence_rows)}",
            "Synthetic reviewed source supports a fact.", "qualification_review",
            "2026-11-16T00:00:00Z", project_id=self.project["id"] if project else None,
            db_path=self.db_path,
        )
        self.evidence_rows.append(row)
        self.attestations.append({
            "evidence_id": row["id"], "fact": fact, "value": value, "reviewed": True,
            **({"entity_id": self.project["id"]} if project else {}), **metadata,
        })

    def test_qualification_write_is_disabled_and_caller_boolean_cannot_authorize(self):
        with self.assertRaises(TypeError):
            persist_qualification(self.result, db_path=self.db_path, authorized=True)
        with self.assertRaises(QualificationPersistenceRejected):
            persist_qualification(self.result, db_path=self.db_path)
        self.assertIsNone(get_company(self.company["id"], db_path=self.db_path)["qualification_status"])

    def test_manually_constructed_qualified_result_without_evidence_cannot_be_saved(self):
        forged = {
            "company_id": self.company["id"], "company_name": self.company["company_name"],
            "qualification_status": "Qualified", "rule_results": {}, "evidence_urls": [],
        }
        with self.assertRaises(QualificationPersistenceRejected):
            persist_qualification(forged, db_path=self.db_path)
        self.assertIsNone(get_company(self.company["id"], db_path=self.db_path)["qualification_status"])

    def test_contact_gate_rejects_null_and_every_persisted_status(self):
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db_path))
        from gtm_engine.database import connect_database
        for status in ("Qualified", "Disqualified", "Needs Review"):
            with connect_database(self.db_path) as connection:
                connection.execute(
                    "UPDATE companies SET qualification_status = ?, qualification_reason = ? WHERE id = ?",
                    (status, '{"eligible_for_contact_discovery":true,"qualification_status":"Qualified"}', self.company["id"]),
                )
            self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db_path))
        changed_rules = {**load_rules(), "rules_version": "2.0.0"}
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db_path, rules=changed_rules))

    def test_stale_or_tampered_reason_json_never_authorizes_advancement(self):
        from gtm_engine.database import connect_database
        with connect_database(self.db_path) as connection:
            connection.execute(
                "UPDATE companies SET qualification_status = 'Qualified', qualification_reason = ? WHERE id = ?",
                ('{"qualification_status":"Qualified","eligible_for_contact_discovery":true,"rules_version":"999","evidence_urls":["https://forged.invalid"]}', self.company["id"]),
            )
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db_path))

    def test_existing_qualification_is_never_overwritten_by_dry_run(self):
        from gtm_engine.database import connect_database
        with connect_database(self.db_path) as connection:
            connection.execute(
                "UPDATE companies SET qualification_status = 'Disqualified', qualification_reason = 'manual record' WHERE id = ?",
                (self.company["id"],),
            )
        with self.assertRaises(QualificationPersistenceRejected):
            persist_qualification(self.result, db_path=self.db_path)
        saved = get_company(self.company["id"], db_path=self.db_path)
        self.assertEqual(saved["qualification_status"], "Disqualified")
        self.assertEqual(saved["qualification_reason"], "manual record")

    def test_altered_rules_are_rejected_after_evaluation(self):
        changed_rules = {**load_rules(), "rules_version": "2.0.0"}
        changed_rules["minimum_project_value_usd"] = 6_000_000
        with self.assertRaises(ValueError):
            evaluate_qualification(
                self.company, [{**self.project, "company_id": self.company["id"]}],
                self.evidence_rows, self.attestations, rules=changed_rules,
            )

    def test_invalid_rule_configuration_cannot_change_authoritative_criteria(self):
        rules = load_rules()
        rules["minimum_project_value_usd"] = 1
        with self.assertRaises(ValueError):
            from gtm_engine.qualification.rules import validate_rules
            validate_rules(rules)


if __name__ == "__main__":
    unittest.main()
