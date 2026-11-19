"""Offline email-waterfall tests with fictional identities and disposable databases."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import SCHEMA_PATH, connect_database, initialize_database
from gtm_engine.enrichment.authorization import scope_fingerprint
from gtm_engine.enrichment.models import ProviderResult, ProviderSpec, RunAuthorization
from gtm_engine.enrichment.providers import ProviderAuthenticationError, ProviderRateLimitedError
from gtm_engine.enrichment.registry import ProviderRegistry
from gtm_engine.enrichment.service import enrich_contact_email
from gtm_engine.enrichment.store import create_run, reserve_attempt, settle_attempt
from gtm_engine.enrichment.validation import input_fingerprint, validate_request
from gtm_engine.qualification.persistence import can_discover_contacts
from gtm_engine.repository import create_company, create_contact, record_enrichment_attempt


class QueueAdapter:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def invoke(self, *, tool_id, inputs):
        self.calls.append((tool_id, dict(inputs)))
        if not self.outcomes:
            raise AssertionError("Unexpected provider invocation in synthetic test.")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_specs(*, prices=(0.01, 0.02, 0.03), enabled=True, verified=True, rps=100):
    providers = ("findymail", "datagma", "prospeo")
    tools = ("findymail_find_from_name", "datagma_find_email", "prospeo_enrich_person")
    required = (("name", "domain"), (), ())
    return {
        provider: ProviderSpec(provider, tool, req, price, price if verified else None,
                               price_verified=verified, enabled=enabled,
                               requests_per_second=rps)
        for provider, tool, req, price in zip(providers, tools, required, prices)
    }


def email_result(email, *, name="Ada Northstar", domain="northstar.example.test", actual=0.01, status="success"):
    payload = None if email is None else {"email": email, "full_name": name, "company_domain": domain}
    return ProviderResult(status, payload=payload, actual_cost_usd=actual)


class EmailEnrichmentTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.db = Path(self.temp.name) / "synthetic-email.db"
        initialize_database(self.db)
        self.company = create_company("Fictional Northstar Development LLC",
                                      company_website="northstar.example.test", db_path=self.db)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            self.contact = create_contact(self.company["id"], full_name="Ada Northstar", db_path=self.db)

    def tearDown(self):
        self.temp.cleanup()

    def request(self, **kwargs):
        return {"contact_id": self.contact["id"], "company_id": self.company["id"], **kwargs}

    def authorization_for(self, scope, *, budget=0.20, per_call=0.10):
        return RunAuthorization(
            authorization_ref="synthetic-review-only",
            scope_fingerprint=scope_fingerprint(scope),
            approved_limit_usd=budget,
            per_call_limit_usd=per_call,
            expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
        )

    def authorized(self, *, registry=None, budget=0.20, per_call=0.10):
        def authorize(*, scope, **kwargs):
            return self.authorization_for(scope, budget=budget, per_call=per_call)
        return (
            patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True),
            patch("gtm_engine.enrichment.authorization.authorize_enrichment_run", side_effect=authorize),
            patch("gtm_engine.enrichment.service.get_provider_registry", return_value=registry or ProviderRegistry()),
        )

    def make_registry(self, *, outcomes=None, prices=(0.01, 0.02, 0.03), enabled=True, verified=True, rps=100):
        outcomes = outcomes or {}
        adapters = {key: QueueAdapter(outcomes.get(key, [])) for key in ("findymail", "datagma", "prospeo")}
        return ProviderRegistry(make_specs(prices=prices, enabled=enabled, verified=verified, rps=rps), adapters), adapters

    def run_waterfall(self, request=None, **kwargs):
        return enrich_contact_email(request or self.request(), db_path=self.db, **kwargs)


class RequestAndAuthorizationTests(EmailEnrichmentTestCase):
    def test_rejects_untrusted_identity_budget_and_authorization_fields(self):
        for field in ("full_name", "email", "approved_budget_usd", "authorized", "reviewer_id"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_request(self.request(**{field: "forged"}))

    def test_attempt_count_is_bounded_to_three(self):
        with self.assertRaises(ValueError):
            validate_request(self.request(max_attempts=4))
        self.assertEqual(validate_request(self.request())["max_attempts"], 3)

    def test_production_gate_denies_and_does_not_write_or_invoke(self):
        adapter = QueueAdapter([email_result("ada@northstar.example.test")])
        registry = ProviderRegistry(make_specs(), {"findymail": adapter})
        result = enrich_contact_email(self.request(), db_path=self.db)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(adapter.calls, [])
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM email_enrichment_runs").fetchone()[0], 0)

    def test_forged_qualified_status_does_not_bypass_production_gate(self):
        with connect_database(self.db) as connection:
            connection.execute("UPDATE companies SET qualification_status='Qualified', qualification_reason=? WHERE id=?",
                               ('{"authorized":true}', self.company["id"]))
        self.assertFalse(can_discover_contacts(self.company["id"], db_path=self.db))
        self.assertEqual(enrich_contact_email(self.request(), db_path=self.db)["status"], "blocked")

    def test_forged_authorization_object_is_not_a_public_request_input(self):
        with self.assertRaises(ValueError):
            validate_request(self.request(authorization={"reviewer": "fake", "authorized": True}))


class ProviderFlowTests(EmailEnrichmentTestCase):
    def execute(self, outcomes, *, providers=None, max_attempts=3, budget=0.20, per_call=0.10,
                prices=(0.01, 0.02, 0.03), enabled=True, verified=True, rps=100):
        registry, adapters = self.make_registry(outcomes=outcomes, prices=prices,
                                                enabled=enabled, verified=verified, rps=rps)
        patches = self.authorized(registry=registry, budget=budget, per_call=per_call)
        with patches[0], patches[1], patches[2]:
            result = self.run_waterfall(self.request(providers=list(providers or ["findymail", "datagma", "prospeo"]),
                                                     max_attempts=max_attempts))
        return result, adapters

    def test_provider_one_candidate_stops_and_remains_unverified(self):
        result, adapters = self.execute({"findymail": [email_result("ada@northstar.example.test")]})
        self.assertEqual(result["provider_invocations"], 1)
        self.assertEqual(result["candidates"][0]["review_status"], "Needs Review")
        self.assertFalse(result["deliverable"])
        self.assertEqual(result["candidates"][0]["email_address"], "ada@northstar.example.test")
        self.assertEqual(adapters["datagma"].calls, [])
        with connect_database(self.db) as connection:
            self.assertIsNone(connection.execute("SELECT email_address FROM contacts WHERE id=?", (self.contact["id"],)).fetchone()[0])

    def test_no_result_falls_back_to_provider_two(self):
        result, adapters = self.execute({
            "findymail": [email_result(None, status="no_result")],
            "datagma": [email_result("ada@northstar.example.test", actual=0.02)],
        })
        self.assertEqual(result["provider_invocations"], 2)
        self.assertEqual(result["providers_used"], ["findymail", "datagma"])
        self.assertEqual(len(adapters["datagma"].calls), 1)

    def test_provider_two_failure_falls_back_to_provider_three_when_cost_is_known(self):
        result, _ = self.execute({
            "findymail": [ProviderResult("failed", actual_cost_usd=0.01, error_code="provider_error")],
            "datagma": [ProviderResult("failed", actual_cost_usd=0.02, error_code="provider_error")],
            "prospeo": [email_result("ada@northstar.example.test", actual=0.03)],
        })
        self.assertEqual(result["providers_used"], ["findymail", "datagma", "prospeo"])
        self.assertEqual(result["candidates"][0]["review_status"], "Needs Review")

    def test_all_providers_exhausted_without_result(self):
        result, _ = self.execute({
            "findymail": [email_result(None, status="no_result")],
            "datagma": [email_result(None, actual=0.02, status="no_result")],
            "prospeo": [email_result(None, actual=0.03, status="no_result")],
        })
        self.assertEqual(result["provider_invocations"], 3)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["status"], "completed")

    def test_three_attempt_hard_limit_counts_failed_provider_invocations(self):
        result, adapters = self.execute({
            "findymail": [ProviderResult("failed", actual_cost_usd=0.01)],
            "datagma": [ProviderResult("failed", actual_cost_usd=0.02)],
            "prospeo": [ProviderResult("failed", actual_cost_usd=0.03)],
        }, max_attempts=2)
        self.assertEqual(result["provider_invocations"], 2)
        self.assertEqual(len(adapters["prospeo"].calls), 0)
        self.assertEqual(result["stop_reason"], "attempt_limit_reached")

    def test_timeout_is_counted_and_not_automatically_retried(self):
        result, adapters = self.execute({"findymail": [TimeoutError("synthetic timeout")]})
        self.assertEqual(result["provider_invocations"], 1)
        self.assertEqual(len(adapters["findymail"].calls), 1)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["attempts"][0]["attempt_status"], "Needs Review")

    def test_duplicate_identical_provider_inputs_are_skipped(self):
        result, adapter = self.execute({"findymail": [email_result(None, status="no_result")]},
                                       providers=["findymail", "findymail"], max_attempts=2)
        self.assertEqual(result["provider_invocations"], 1)
        self.assertEqual(len(adapter["findymail"].calls), 1)
        self.assertTrue(any(e["event_type"] == "Duplicate Prevented" for e in result["events"]))

    def test_wrong_company_domain_is_rejected_and_never_saved_as_candidate_email(self):
        result, _ = self.execute({
            "findymail": [email_result("ada@unrelated.example.test", domain="unrelated.example.test")],
            "datagma": [email_result(None, actual=0.02, status="no_result")],
        })
        rejected = [item for item in result["candidates"] if item["review_status"] == "Rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIsNone(rejected[0]["email_address"])

    def test_personal_email_is_rejected(self):
        result, _ = self.execute({"findymail": [email_result("ada@gmail.com")]}, providers=["findymail"])
        self.assertEqual(result["candidates"][0]["review_status"], "Rejected")
        self.assertIsNone(result["candidates"][0]["email_address"])

    def test_invalid_syntax_and_provider_reported_invalid_are_rejected(self):
        bad_syntax, _ = self.execute({"findymail": [email_result("not-an-email")]}, providers=["findymail"])
        self.assertEqual(bad_syntax["candidates"][0]["review_status"], "Rejected")
        with connect_database(self.db) as connection:
            connection.execute("UPDATE contacts SET full_name = 'Ada M Northstar' WHERE id = ?", (self.contact["id"],))
        invalid = ProviderResult("success", {"email": "ada@northstar.example.test", "full_name": "Ada M Northstar",
                                               "company_domain": "northstar.example.test", "email_status": "invalid"}, 0.01)
        bad_status, _ = self.execute({"findymail": [invalid]}, providers=["findymail"])
        self.assertEqual(bad_status["candidates"][0]["review_status"], "Rejected")

    def test_provider_identity_mismatch_is_rejected(self):
        result, _ = self.execute({"findymail": [email_result("other@northstar.example.test", name="Other Person")]},
                                 providers=["findymail"])
        self.assertEqual(result["candidates"][0]["review_status"], "Rejected")
        self.assertIsNone(result["candidates"][0]["email_address"])

    def test_missing_provider_identity_is_needs_review_and_can_fall_back(self):
        ambiguous = ProviderResult("success", {"email": "ada@northstar.example.test",
                                                "company_domain": "northstar.example.test"}, 0.01)
        result, _ = self.execute({"findymail": [ambiguous], "datagma": [email_result(None, actual=0.02, status="no_result")]})
        self.assertEqual(result["candidates"][0]["review_status"], "Needs Review")
        self.assertEqual(result["providers_used"], ["findymail", "datagma", "prospeo"])

    def test_conflicting_provider_emails_mark_both_for_review_and_stop(self):
        one = ProviderResult("success", {"email": "ada@northstar.example.test",
                                          "company_domain": "northstar.example.test"}, 0.01)
        two = ProviderResult("success", {"email": "a.northstar@northstar.example.test",
                                          "company_domain": "northstar.example.test"}, 0.02)
        result, adapters = self.execute({"findymail": [one], "datagma": [two]})
        self.assertEqual(result["stop_reason"], "conflicting_provider_results")
        self.assertEqual(len(adapters["prospeo"].calls), 0)
        self.assertEqual({row["review_status"] for row in result["candidates"]}, {"Conflicting"})

    def test_unknown_price_and_unknown_rate_limit_prevent_calls(self):
        unknown_price, price_adapters = self.execute({"findymail": [email_result("ada@northstar.example.test")]},
                                                      providers=["findymail"], verified=False)
        self.assertEqual(unknown_price["provider_invocations"], 0)
        self.assertEqual(price_adapters["findymail"].calls, [])
        rate_limited, rate_adapters = self.execute({"findymail": [email_result("ada@northstar.example.test")]},
                                                    providers=["findymail"], rps=None)
        self.assertEqual(rate_limited["provider_invocations"], 0)
        self.assertEqual(rate_adapters["findymail"].calls, [])

    def test_budget_exhaustion_prevents_next_invocation(self):
        result, adapters = self.execute({"findymail": [email_result(None, status="no_result")]},
                                        budget=0.01, per_call=0.01)
        self.assertEqual(result["provider_invocations"], 1)
        self.assertEqual(adapters["datagma"].calls, [])
        self.assertEqual(result["stop_reason"], "budget_exhausted")

    def test_provider_actual_cost_overrun_stops_further_calls(self):
        result, adapters = self.execute({"findymail": [email_result(None, actual=0.05, status="no_result")]},
                                        per_call=0.03)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(adapters["datagma"].calls, [])
        self.assertEqual(result["actual_spend_usd"], 0.05)

    def test_rate_limit_response_stops_without_fallback(self):
        result, adapters = self.execute({"findymail": [ProviderResult("rate_limited", actual_cost_usd=0.01)]})
        self.assertEqual(result["stop_reason"], "provider_rate_limited")
        self.assertEqual(adapters["datagma"].calls, [])

    def test_authentication_exception_stops_and_does_not_fabricate_actual_cost(self):
        result, adapters = self.execute({"findymail": [ProviderAuthenticationError("synthetic auth failure")]})
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["stop_reason"], "provider_authentication_failure_cost_unreconciled")
        self.assertIsNone(result["attempts"][0]["actual_cost_usd"])
        self.assertEqual(result["attempts"][0]["error_code"], "cost_unreconciled_or_over_limit")
        self.assertEqual(result["actual_spend_usd"], 0.0)
        with connect_database(self.db) as connection:
            run = connection.execute("SELECT reserved_usd, status FROM email_enrichment_runs").fetchone()
            self.assertEqual(run["reserved_usd"], 0.01)
            self.assertEqual(run["status"], "Needs Review")
        self.assertEqual(adapters["datagma"].calls, [])

    def test_rate_limit_exception_stops_without_assuming_a_billed_amount(self):
        result, adapters = self.execute({"findymail": [ProviderRateLimitedError("synthetic rate limit")]})
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["stop_reason"], "provider_rate_limit_cost_unreconciled")
        self.assertIsNone(result["attempts"][0]["actual_cost_usd"])
        self.assertEqual(result["attempts"][0]["error_code"], "cost_unreconciled_or_over_limit")
        self.assertEqual(result["actual_spend_usd"], 0.0)
        with connect_database(self.db) as connection:
            run = connection.execute("SELECT reserved_usd, status FROM email_enrichment_runs").fetchone()
            self.assertEqual(run["reserved_usd"], 0.01)
            self.assertEqual(run["status"], "Needs Review")
        self.assertEqual(adapters["datagma"].calls, [])

    def test_malformed_provider_response_is_recorded_and_stops_if_cost_unknown(self):
        result, adapters = self.execute({"findymail": [{"email": "ada@northstar.example.test"}]})
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["provider_invocations"], 1)
        self.assertEqual(adapters["datagma"].calls, [])

    def test_malformed_typed_response_preserves_known_cost_and_can_fall_back(self):
        malformed = ProviderResult("success", payload=["not", "an", "object"], actual_cost_usd=0.01)
        result, adapters = self.execute({
            "findymail": [malformed],
            "datagma": [email_result("ada@northstar.example.test", actual=0.02)],
        })
        self.assertEqual(result["provider_invocations"], 2)
        self.assertEqual(result["attempts"][0]["error_code"], "malformed_provider_response")
        self.assertEqual(result["attempts"][0]["actual_cost_usd"], 0.01)
        self.assertEqual(len(adapters["datagma"].calls), 1)

    def test_candidate_provenance_has_fingerprint_and_utc_time_without_raw_response(self):
        result, _ = self.execute({"findymail": [email_result("ada@northstar.example.test")]}, providers=["findymail"])
        provenance = json.loads(result["candidates"][0]["provenance_json"])
        self.assertEqual(provenance["provider_id"], "findymail")
        self.assertEqual(len(provenance["input_fingerprint"]), 64)
        self.assertTrue(provenance["retrieved_at"].endswith("Z"))
        self.assertNotIn("payload", provenance)

    def test_direct_candidate_persistence_stays_blocked_without_contact_authority(self):
        with self.assertRaises(PermissionError):
            record_enrichment_attempt(self.company["id"], "synthetic", "email", "Failed",
                                      contact_id=self.contact["id"], db_path=self.db)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM enrichment_attempts").fetchone()[0], 0)


class BudgetMigrationAndPersistenceTests(EmailEnrichmentTestCase):
    def test_budget_reservation_is_atomic_across_workers(self):
        specs = make_specs()
        scope = {"contact_id": self.contact["id"], "company_id": self.company["id"]}
        auth = self.authorization_for(scope, budget=0.02, per_call=0.02)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            create_run(run_id="synthetic-run", contact_id=self.contact["id"], company_id=self.company["id"],
                       authorization=auth, max_attempts=2, db_path=self.db)
            barrier_specs = [specs["findymail"], specs["datagma"]]
            def reserve(index):
                spec = barrier_specs[index]
                return reserve_attempt(run_id="synthetic-run", contact_id=self.contact["id"],
                                        company_id=self.company["id"], spec=spec,
                                        input_fingerprint=(str(index) * 64), db_path=self.db)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(reserve, (0, 1)))
        self.assertEqual(sum(reservation is not None for reservation, _ in results), 1)
        self.assertEqual(sum(reason == "budget_exhausted" for _, reason in results), 1)
        with connect_database(self.db) as connection:
            row = connection.execute("SELECT reserved_usd, actual_spend_usd FROM email_enrichment_runs WHERE id='synthetic-run'").fetchone()
            self.assertLessEqual(row[0] + row[1], 0.02)

    def test_migration_v1_to_v4_preserves_ids_and_adds_review_tables(self):
        legacy = Path(self.temp.name) / "legacy-v1.db"
        connection = sqlite3.connect(legacy)
        try:
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
        finally:
            connection.close()
        company = create_company("Synthetic Legacy Developer", db_path=legacy)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            contact = create_contact(company["id"], full_name="Synthetic Legacy Contact", db_path=legacy)
        initialize_database(legacy)
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"email_enrichment_runs", "email_enrichment_attempts", "email_enrichment_events",
                             "email_enrichment_candidates", "email_verification_records"}.issubset(tables))
            self.assertEqual(connection.execute("SELECT id FROM companies").fetchone()[0], company["id"])
            self.assertEqual(connection.execute("SELECT id FROM contacts").fetchone()[0], contact["id"])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v4_migration_failure_rolls_back_and_can_be_retried(self):
        legacy = Path(self.temp.name) / "v3-failure.db"
        with connect_database(legacy) as connection:
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
            migrations = Path(__file__).resolve().parents[1] / "src" / "gtm_engine" / "migrations"
            for version in (2, 3):
                migration = next(migrations.glob(f"{version:04d}_*.sql"))
                connection.executescript(f"BEGIN IMMEDIATE;\n{migration.read_text(encoding='utf-8')}\nPRAGMA user_version={version};\nCOMMIT;")
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
        bad_migrations = Path(self.temp.name) / "migrations"
        bad_migrations.mkdir()
        (bad_migrations / "0004_email_verification.sql").write_text("CREATE TABLE partial_v4(id TEXT); INVALID SQL;", encoding="utf-8")
        with patch("gtm_engine.database.MIGRATIONS_DIR", bad_migrations):
            with self.assertRaises(sqlite3.OperationalError):
                initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='partial_v4'").fetchone())
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)

    def test_attempt_and_candidate_persist_transactionally_and_remain_not_verified(self):
        registry = ProviderRegistry(make_specs(), {"findymail": QueueAdapter([email_result("ada@northstar.example.test")])})
        patches = self.authorized(registry=registry)
        with patches[0], patches[1], patches[2]:
            report = self.run_waterfall(self.request(providers=["findymail"]))
        with connect_database(self.db) as connection:
            row = connection.execute("SELECT review_status, email_address FROM email_enrichment_candidates").fetchone()
            self.assertEqual(row["review_status"], "Needs Review")
            self.assertEqual(row["email_address"], "ada@northstar.example.test")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE email_enrichment_candidates SET review_status='Verified'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM email_enrichment_attempts")
        self.assertFalse(report["deliverable"])
        self.assertIsNone(self.contact["email_address"])

    def test_candidate_write_failure_rolls_back_settlement_and_keeps_budget_reserved(self):
        registry = ProviderRegistry(make_specs(), {"findymail": QueueAdapter([email_result("ada@northstar.example.test")])})
        with connect_database(self.db) as connection:
            connection.execute("CREATE TRIGGER fail_candidate BEFORE INSERT ON email_enrichment_candidates BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        patches = self.authorized(registry=registry)
        with patches[0], patches[1], patches[2]:
            with self.assertRaises(sqlite3.IntegrityError):
                self.run_waterfall(self.request(providers=["findymail"]))
        with connect_database(self.db) as connection:
            attempt = connection.execute("SELECT attempt_status FROM email_enrichment_attempts").fetchone()
            run = connection.execute("SELECT reserved_usd, actual_spend_usd, status FROM email_enrichment_runs").fetchone()
            self.assertEqual(attempt[0], "Reserved")
            self.assertEqual(run[0], 0.01)
            self.assertEqual(run[1], 0)
            self.assertEqual(run[2], "Running")


class SyntheticPilotTests(EmailEnrichmentTestCase):
    def test_five_contact_synthetic_pilot(self):
        names = ["Ada Northstar", "Ben Harbor", "Cal Summit", "Dee Cedar", "Eli Pine"]
        contacts = [self.contact]
        for name in names[1:]:
            with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
                contacts.append(create_contact(self.company["id"], full_name=name, db_path=self.db))

        def result_for(email, name, domain, cost, status="success"):
            payload = None if email is None else {"email": email, "full_name": name, "company_domain": domain}
            return ProviderResult(status, payload, cost)

        by_name = {
            "findymail": {
                names[0]: [result_for("ada@northstar.example.test", names[0], "northstar.example.test", 0.01)],
                names[1]: [result_for(None, names[1], "northstar.example.test", 0.01, "no_result")],
                names[2]: [result_for(None, names[2], "northstar.example.test", 0.01, "failed")],
                names[3]: [result_for("dee@other.example.test", names[3], "other.example.test", 0.01)],
                names[4]: [],
            },
            "datagma": {
                names[1]: [ProviderResult("success", {"email": "ben@northstar.example.test",
                                                       "company_domain": "northstar.example.test"}, 0.02)],
                names[2]: [result_for(None, names[2], "northstar.example.test", 0.02, "failed")],
                names[3]: [result_for(None, names[3], "northstar.example.test", 0.02, "no_result")],
            },
            "prospeo": {
                names[1]: [result_for(None, names[1], "northstar.example.test", 0.03, "no_result")],
                names[2]: [result_for("cal@northstar.example.test", names[2], "northstar.example.test", 0.03)],
                names[3]: [result_for(None, names[3], "northstar.example.test", 0.03, "no_result")],
            },
        }

        class RoutedAdapter:
            def __init__(self, provider_id):
                self.provider_id = provider_id
                self.calls = []
            def invoke(self, *, tool_id, inputs):
                self.calls.append((tool_id, dict(inputs)))
                name = inputs.get("name") or inputs.get("full_name")
                queue = by_name.get(self.provider_id, {}).get(name, [])
                if not queue:
                    raise AssertionError(f"Unexpected synthetic call: {self.provider_id}, {name}")
                return queue.pop(0)

        adapters = {provider: RoutedAdapter(provider) for provider in ("findymail", "datagma", "prospeo")}
        registry = ProviderRegistry(make_specs(), adapters)
        reports = []
        for index, contact in enumerate(contacts):
            budget = 0.005 if index == 4 else 0.20
            per_call = budget if index == 4 else 0.10
            scope = {
                "contact_id": contact["id"], "company_id": self.company["id"],
                "providers": ["findymail", "datagma", "prospeo"], "max_attempts": 3,
                "contact_snapshot": {"full_name": contact["full_name"],
                                     "company_domain": "northstar.example.test", "linkedin_url": None},
            }
            def authorize(*, scope: dict, **kwargs):
                return self.authorization_for(scope, budget=budget, per_call=per_call)
            with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True), \
                 patch("gtm_engine.enrichment.authorization.authorize_enrichment_run", side_effect=authorize), \
                 patch("gtm_engine.enrichment.service.get_provider_registry", return_value=registry):
                reports.append(enrich_contact_email({"contact_id": contact["id"], "company_id": self.company["id"]}, db_path=self.db))

        invocations = sum(report["provider_invocations"] for report in reports)
        candidates = sum(candidate["review_status"] == "Needs Review"
                         for report in reports for candidate in report["candidates"])
        rejected = sum(candidate["review_status"] == "Rejected"
                       for report in reports for candidate in report["candidates"])
        actual_spend = round(sum(report["actual_spend_usd"] for report in reports), 2)
        self.assertEqual(len(reports), 5)
        self.assertEqual(invocations, 10)
        self.assertEqual(candidates, 3)
        self.assertEqual(rejected, 1)
        self.assertEqual(actual_spend, 0.19)
        self.assertEqual(reports[4]["stop_reason"], "budget_exhausted")
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM contacts WHERE email_address IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM companies WHERE qualification_status IS NOT NULL").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
