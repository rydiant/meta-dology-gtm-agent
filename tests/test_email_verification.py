"""Offline email-verification and v4 migration tests with synthetic records only."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import SCHEMA_PATH, connect_database, initialize_database
from gtm_engine.enrichment.validation import input_fingerprint
from gtm_engine.repository import add_source_evidence, create_company, create_contact
from gtm_engine.verification.authorization import fingerprint_scope
from gtm_engine.verification.decision import decide_advancement
from gtm_engine.verification.eligibility import load_candidate_context, validate_candidate_context
from gtm_engine.verification.history import read_verification_history
from gtm_engine.verification.identity import EMPLOYMENT_FRESHNESS_DAYS
from gtm_engine.verification.models import (
    BudgetReservation, ProviderVerificationResponse, VerificationAuthorization,
)
from gtm_engine.verification.normalization import normalize_millionverifier, safe_raw_response
from gtm_engine.verification.providers import VerificationProviderError
from gtm_engine.verification.registry import MILLIONVERIFIER, VerificationProviderRegistry, get_verification_provider_registry
from gtm_engine.verification.service import verify_email_candidate


class SyntheticVerifier:
    def __init__(self, response=None, *, delay_event=None):
        self.response = response
        self.calls = []
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.release = delay_event

    def verify(self, *, tool_id, inputs):
        with self.lock:
            self.calls.append((tool_id, dict(inputs)))
        self.started.set()
        if self.release is not None:
            self.release.wait(timeout=5)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class EmailVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.root = Path(self.temp.name)
        self.db = self.root / "synthetic-verification.db"
        initialize_database(self.db)
        self.company = create_company("Fictional Northstar Development LLC",
                                      company_website="https://northstar.example.test", db_path=self.db)
        self.evidence_gate = patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True)
        self.evidence_gate.start()
        self.contacts = []

    def tearDown(self):
        self.evidence_gate.stop()
        self.temp.cleanup()

    def make_candidate(self, name, email, *, email_owner_name=None, employment_date=None,
                       email_evidence=True, provenance=True):
        slug = name.casefold().replace(" ", "-")
        profile = f"https://www.linkedin.com/in/{slug}"
        contact = create_contact(self.company["id"], full_name=name, job_title="VP of Development",
                                 linkedin_url=profile, db_path=self.db)
        self.contacts.append(contact)
        today = datetime.now(timezone.utc).date()
        published = (employment_date or today).isoformat()
        accessed = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        shared = {
            "full_name": name,
            "company_name": self.company["company_name"],
            "company_domain": "northstar.example.test",
            "employer_relation": "exact",
            "job_title": "VP of Development",
        }
        rows = [
            ("contact_identity", "Identity evidence", {"full_name": name, "profile_url": profile}, today.isoformat()),
            ("contact_employment", "Current exact-company employment", {**shared, "employment_status": "current"}, published),
            ("contact_responsibilities", "Development responsibility", {"job_title": "VP of Development", "responsibilities": "Leads real estate development projects."}, today.isoformat()),
        ]
        if email_evidence:
            owner = email_owner_name if email_owner_name is not None else name
            facts = {**shared, "full_name": owner, "email_sha256": hashlib.sha256(email.casefold().encode()).hexdigest()}
            rows.append(("contact_email_ownership", "Published professional email association", facts, today.isoformat()))
        for index, (kind, claim, facts, pub) in enumerate(rows):
            add_source_evidence(
                self.company["id"], f"https://evidence.example.test/{slug}/{index}", claim, kind, accessed,
                contact_id=contact["id"], published_at=pub, evidence_metadata=facts, db_path=self.db,
            )
        candidate_id = self._insert_phase7_candidate(contact, email, provenance=provenance, slug=slug)
        return contact, candidate_id

    def _insert_phase7_candidate(self, contact, email, *, provenance=True, slug="person"):
        run_id, attempt_id, candidate_id = (str(uuid.uuid4()) for _ in range(3))
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        fingerprint = "a" * 64
        enrichment = ({"provider_id": "findymail", "tool_id": "findymail_find_from_name",
                       "input_fingerprint": fingerprint, "retrieved_at": stamp} if provenance else {})
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO email_enrichment_runs(id,contact_id,company_id,authorization_ref,scope_fingerprint,
                   status,approved_limit_usd,per_call_limit_usd,max_attempts,created_at,updated_at)
                   VALUES(?,?,?,'synthetic',?,'Completed',0,0,1,?,?)""",
                (run_id, contact["id"], self.company["id"], "b" * 64, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_attempts(id,run_id,contact_id,company_id,attempt_number,
                   provider_id,tool_id,input_fingerprint,attempt_status,estimated_cost_usd,started_at,completed_at)
                   VALUES(?,?,?, ?,1,'findymail','findymail_find_from_name',?,'Candidate',0.028,?,?)""",
                (attempt_id, run_id, contact["id"], self.company["id"], fingerprint, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_candidates(id,attempt_id,contact_id,company_id,email_address,
                   review_status,provider_email_status,match_reason,provenance_json,created_at)
                   VALUES(?,?,?,?,?,'Needs Review','unknown','synthetic fixture',?,?)""",
                (candidate_id, attempt_id, contact["id"], self.company["id"], email,
                 json.dumps(enrichment, sort_keys=True), stamp),
            )
        return candidate_id

    def valid_spec(self, adapter):
        spec = replace(MILLIONVERIFIER, verified_unit_price_usd=0.006, price_verified=True, enabled=True)
        return VerificationProviderRegistry(spec, adapter)

    def call_as_synthetic_authorized(self, candidate_id, adapter, *, auth_ref="synthetic-run"):
        def authorize(*, scope, db_path):
            return VerificationAuthorization(
                auth_ref, fingerprint_scope(scope),
                (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"), 0.20,
            )
        reserve = lambda *, authorization, amount_usd, contact_id, db_path: BudgetReservation("synthetic-reservation", amount_usd)
        patches = (
            patch("gtm_engine.verification.service.can_discover_contacts", return_value=True),
            patch("gtm_engine.verification.persistence.can_discover_contacts", return_value=True),
            patch("gtm_engine.verification.service.get_verification_provider_registry", return_value=self.valid_spec(adapter)),
            patch("gtm_engine.verification.authorization.authorize_verification", side_effect=authorize),
            patch("gtm_engine.verification.budget.reserve_shared_budget", side_effect=reserve),
            patch("gtm_engine.verification.budget.settle_shared_budget"),
        )
        for item in patches:
            item.start()
        try:
            return verify_email_candidate(candidate_id, db_path=self.db)
        finally:
            for item in reversed(patches):
                item.stop()

    @staticmethod
    def provider_response(email, status="valid", verdict="send", verified=True, cost=0.006, *, signals=None, raw=None):
        fields = {"status": status, "verdict": verdict, "verified": verified}
        if signals is not None:
            fields["signals"] = signals
        return ProviderVerificationResponse(email, fields,
                                            raw or {"email": email, "result": fields}, cost)

    def test_default_production_gates_and_registry_fail_closed_without_provider_calls(self):
        _, candidate = self.make_candidate("Alex Northstar", "alex@northstar.example.test")
        adapter = SyntheticVerifier(self.provider_response("alex@northstar.example.test"))
        result = verify_email_candidate(candidate, db_path=self.db)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["provider_invocations"], 0)
        self.assertEqual(adapter.calls, [])
        default = get_verification_provider_registry()
        self.assertFalse(default.spec.enabled)
        self.assertFalse(default.spec.price_verified)
        self.assertIsNone(default.adapter)

    def test_candidate_requires_stored_phase7_provenance_and_exact_company_domain(self):
        _, no_provenance = self.make_candidate("Blair Northstar", "blair@northstar.example.test", provenance=False)
        _, wrong_domain = self.make_candidate("Casey Northstar", "casey@elsewhere.example.test")
        for candidate in (no_provenance, wrong_domain):
            adapter = SyntheticVerifier(self.provider_response("blair@northstar.example.test"))
            result = self.call_as_synthetic_authorized(candidate, adapter)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(adapter.calls, [])

    def test_valid_response_becomes_eligible_only_for_policy_approval_and_never_updates_contact(self):
        contact, candidate = self.make_candidate("Drew Northstar", "drew@northstar.example.test")
        adapter = SyntheticVerifier(self.provider_response("drew@northstar.example.test"))
        result = self.call_as_synthetic_authorized(candidate, adapter)
        self.assertEqual(result["verification_status"], "Valid")
        self.assertEqual(result["decision_status"], "Eligible for Policy Approval")
        self.assertTrue(result["eligible_for_policy_approval"])
        self.assertFalse(result["outreach_ready"])
        with connect_database(self.db) as connection:
            saved = connection.execute("SELECT * FROM email_verification_records WHERE candidate_id=?", (candidate,)).fetchone()
            stored_contact = connection.execute("SELECT email_address,email_verification_status FROM contacts WHERE id=?", (contact["id"],)).fetchone()
            phase7 = connection.execute("SELECT review_status FROM email_enrichment_candidates WHERE id=?", (candidate,)).fetchone()
        self.assertEqual(saved["provider_id"], "millionverifier")
        self.assertEqual(saved["tool_id"], "millionverifier_verify_email")
        self.assertIsNotNone(saved["raw_response_json"])
        self.assertTrue(saved["created_at"].endswith("Z"))
        self.assertEqual(tuple(stored_contact), (None, "Unknown"))
        self.assertEqual(phase7[0], "Needs Review")

    def test_invalid_risky_unknown_and_unsupported_values_never_become_eligible(self):
        scenarios = [
            ("invalid", "drop", True, {}, "Invalid", "Rejected"),
            ("catch_all", "send_with_caution", True, {}, "Risky", "Needs Review"),
            ("disposable", "send", True, {}, "Risky", "Needs Review"),
            ("valid", "send", True, {"role_based": True}, "Risky", "Needs Review"),
            ("unknown", None, False, {}, "Unknown", "Needs Review"),
            ("unsupported_status", "send", True, {}, "Unknown", "Needs Review"),
        ]
        for index, (status, verdict, verified, signals, expected, decision) in enumerate(scenarios):
            with self.subTest(status=status, signals=signals):
                email = f"person{index}@northstar.example.test"
                _, candidate = self.make_candidate(f"Person {index} Northstar", email)
                adapter = SyntheticVerifier(self.provider_response(email, status, verdict, verified, signals=signals))
                result = self.call_as_synthetic_authorized(candidate, adapter, auth_ref=f"run-{index}")
                self.assertEqual(result["verification_status"], expected)
                self.assertEqual(result["decision_status"], decision)
                self.assertFalse(result["eligible_for_policy_approval"])

    def test_valid_mailbox_with_wrong_person_source_is_rejected(self):
        email = "erin@northstar.example.test"
        _, candidate = self.make_candidate("Erin Northstar", email, email_owner_name="Different Person")
        adapter = SyntheticVerifier(self.provider_response(email))
        result = self.call_as_synthetic_authorized(candidate, adapter)
        self.assertEqual(result["verification_status"], "Valid")
        self.assertEqual(result["identity_match_status"], "Mismatch")
        self.assertEqual(result["decision_status"], "Rejected")
        self.assertEqual(len(adapter.calls), 1)

    def test_stale_employment_and_missing_email_ownership_hold_or_block(self):
        old = datetime.now(timezone.utc).date() - timedelta(days=EMPLOYMENT_FRESHNESS_DAYS + 1)
        _, stale = self.make_candidate("Frank Northstar", "frank@northstar.example.test", employment_date=old)
        _, no_owner = self.make_candidate("Gray Northstar", "gray@northstar.example.test", email_evidence=False)
        stale_adapter = SyntheticVerifier(self.provider_response("frank@northstar.example.test"))
        stale_result = self.call_as_synthetic_authorized(stale, stale_adapter)
        self.assertEqual(stale_result["status"], "blocked")
        self.assertIn("employment_evidence_stale", stale_result["reason"].split(";"))
        self.assertEqual(stale_result["provider_invocations"], 0)
        self.assertFalse(stale_result["eligible_for_policy_approval"])
        self.assertEqual(stale_adapter.calls, [])
        context = load_candidate_context(no_owner, db_path=self.db)
        self.assertTrue(validate_candidate_context(context)[0])
        self.assertEqual(context["identity_assessment"].status, "Needs Review")
        adapter = SyntheticVerifier(self.provider_response("gray@northstar.example.test"))
        result = self.call_as_synthetic_authorized(no_owner, adapter)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["verification_status"], "Valid")
        self.assertEqual(result["decision_status"], "Needs Review")
        self.assertFalse(result["eligible_for_policy_approval"])

    def test_provider_timeout_and_malformed_response_produce_unknown_without_retry(self):
        email = "harper@northstar.example.test"
        _, candidate = self.make_candidate("Harper Northstar", email)
        adapter = SyntheticVerifier(TimeoutError("offline mock timeout"))
        result = self.call_as_synthetic_authorized(candidate, adapter)
        self.assertEqual(result["verification_status"], "Unknown")
        self.assertEqual(result["error_code"], "TimeoutError")
        self.assertEqual(len(adapter.calls), 1)

        email2 = "jamie@northstar.example.test"
        _, candidate2 = self.make_candidate("Jamie Northstar", email2)
        malformed = SyntheticVerifier({"unexpected": "shape"})
        result2 = self.call_as_synthetic_authorized(candidate2, malformed, auth_ref="malformed-run")
        self.assertEqual(result2["status"], "completed")
        self.assertEqual(result2["verification_status"], "Unknown")

    def test_provider_error_text_is_not_persisted_or_returned(self):
        email = "casey@northstar.example.test"
        _, candidate = self.make_candidate("Casey Northstar", email)
        response = self.provider_response(email)
        response = replace(response, error_code="api_key" + "=" + "synthetic-secret")
        result = self.call_as_synthetic_authorized(candidate, SyntheticVerifier(response))
        self.assertEqual(result["verification_status"], "Unknown")
        self.assertEqual(result["error_code"], "provider_reported_error")
        self.assertNotIn("synthetic-secret", json.dumps(result))

        email2 = "drew@northstar.example.test"
        _, candidate2 = self.make_candidate("Drew Northstar", email2)
        error = VerificationProviderError("synthetic provider failure")
        error.code = "token" + "=" + "synthetic-secret"
        result2 = self.call_as_synthetic_authorized(candidate2, SyntheticVerifier(error), auth_ref="provider-error")
        self.assertEqual(result2["error_code"], "provider_error")
        self.assertNotIn("synthetic-secret", json.dumps(result2))

    def test_response_email_mismatch_and_unsafe_raw_response_are_unknown(self):
        submitted = "lee@northstar.example.test"
        _, candidate = self.make_candidate("Lee Northstar", submitted)
        mismatch = SyntheticVerifier(self.provider_response("other@northstar.example.test"))
        result = self.call_as_synthetic_authorized(candidate, mismatch)
        self.assertEqual(result["verification_status"], "Unknown")

        submitted2 = "morgan@northstar.example.test"
        _, candidate2 = self.make_candidate("Morgan Northstar", submitted2)
        unsafe = self.provider_response(submitted2, raw={"email": submitted2, "api_key": "fake-secret"})
        result2 = self.call_as_synthetic_authorized(candidate2, SyntheticVerifier(unsafe), auth_ref="unsafe-run")
        self.assertEqual(result2["verification_status"], "Unknown")
        with connect_database(self.db) as connection:
            raw = connection.execute("SELECT raw_response_json FROM email_verification_records WHERE candidate_id=?", (candidate2,)).fetchone()[0]
        self.assertIn("[REDACTED]", raw)
        self.assertNotIn("fake-secret", raw)

    def test_raw_response_redacts_secrets_and_enforces_size_limit(self):
        safe = safe_raw_response({"status": "valid", "authorization": "Bearer fake-token", "message": "token=secret-value"})
        self.assertNotIn("fake-token", safe)
        self.assertNotIn("secret-value", safe)
        with self.assertRaises(ValueError):
            safe_raw_response({"data": "x" * 40000})

    def test_duplicate_request_is_recorded_once_and_history_is_append_only(self):
        email = "nora@northstar.example.test"
        contact, candidate = self.make_candidate("Nora Northstar", email)
        adapter = SyntheticVerifier(self.provider_response(email))
        first = self.call_as_synthetic_authorized(candidate, adapter)
        second = self.call_as_synthetic_authorized(candidate, adapter)
        self.assertEqual(first["verification_status"], "Valid")
        self.assertEqual(second["status"], "duplicate_prevented")
        self.assertEqual(len(adapter.calls), 1)
        history = read_verification_history(candidate, db_path=self.db)
        self.assertEqual(len(history), 1)
        with connect_database(self.db) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE email_verification_records SET decision_status='Rejected'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM email_verification_records")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE email_verification_requests SET status='Failed'")

    def test_concurrent_same_authorized_request_invokes_provider_once(self):
        email = "oliver@northstar.example.test"
        _, candidate = self.make_candidate("Oliver Northstar", email)
        release = threading.Event()
        adapter = SyntheticVerifier(self.provider_response(email), delay_event=release)
        results = []
        def run():
            return self.call_as_synthetic_authorized(candidate, adapter)
        with ThreadPoolExecutor(max_workers=2) as pool:
            future1 = pool.submit(run)
            self.assertTrue(adapter.started.wait(timeout=3))
            future2 = pool.submit(run)
            results.append(future2.result(timeout=5))
            release.set()
            results.append(future1.result(timeout=5))
        self.assertEqual(len(adapter.calls), 1)
        self.assertTrue(any(result["status"] == "blocked" for result in results))
        self.assertEqual(len(read_verification_history(candidate, db_path=self.db)), 1)

    def test_direct_sql_cannot_store_a_decision_inconsistent_with_status(self):
        email = "jules@northstar.example.test"
        contact, candidate = self.make_candidate("Jules Northstar", email)
        request_id = str(uuid.uuid4())
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        request_key, input_hash, evidence_hash = "e" * 64, "f" * 64, "a" * 64
        with connect_database(self.db) as connection:
            connection.execute(
                """INSERT INTO email_verification_requests
                   (id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                    input_fingerprint,evidence_fingerprint,status,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'Running',?)""",
                (request_id, candidate, contact["id"], self.company["id"], "millionverifier",
                 "millionverifier_verify_email", request_key, input_hash, evidence_hash, stamp),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """INSERT INTO email_verification_records
                       (id,request_id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                        input_fingerprint,policy_version,verification_status,provider_classification_json,
                        verification_evidence_json,evidence_fingerprint,identity_match_status,decision_status,
                        eligible_for_policy_approval,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,'email-verification-v1','Invalid','{}','{}',?,
                              'Needs Review','Eligible for Policy Approval',0,?)""",
                    (str(uuid.uuid4()), request_id, candidate, contact["id"], self.company["id"],
                     "millionverifier", "millionverifier_verify_email", request_key, input_hash,
                     evidence_hash, stamp),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """INSERT INTO email_verification_records
                       (id,request_id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                        input_fingerprint,policy_version,verification_status,provider_classification_json,
                        verification_evidence_json,evidence_fingerprint,identity_match_status,decision_status,
                        eligible_for_policy_approval,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,'email-verification-v1','Valid','{}','{}',?,
                              'Matched','Eligible for Policy Approval',1,?)""",
                    (str(uuid.uuid4()), request_id, candidate, contact["id"], self.company["id"],
                     "millionverifier", "millionverifier_verify_email", request_key, "c" * 64,
                     evidence_hash, stamp),
                )

    def test_database_writes_do_not_promote_contact_or_candidate(self):
        email = "parker@northstar.example.test"
        contact, candidate = self.make_candidate("Parker Northstar", email)
        result = self.call_as_synthetic_authorized(candidate, SyntheticVerifier(self.provider_response(email)))
        self.assertTrue(result["eligible_for_policy_approval"])
        with connect_database(self.db) as connection:
            self.assertIsNone(connection.execute("SELECT email_address FROM contacts WHERE id=?", (contact["id"],)).fetchone()[0])
            self.assertEqual(connection.execute("SELECT email_verification_status FROM contacts WHERE id=?", (contact["id"],)).fetchone()[0], "Unknown")
            self.assertEqual(connection.execute("SELECT review_status FROM email_enrichment_candidates WHERE id=?", (candidate,)).fetchone()[0], "Needs Review")

    def test_failed_contact_gate_blocks_direct_verification_and_source_writes(self):
        email = "quinn@northstar.example.test"
        contact, candidate = self.make_candidate("Quinn Northstar", email)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=False):
            with self.assertRaises(PermissionError):
                add_source_evidence(self.company["id"], "https://evidence.example.test/new", "claim",
                                    "contact_email_ownership", datetime.now(timezone.utc).isoformat(),
                                    contact_id=contact["id"], db_path=self.db)
        adapter = SyntheticVerifier(self.provider_response(email))
        result = verify_email_candidate(candidate, db_path=self.db)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(adapter.calls, [])

    def test_normalization_and_decision_boundaries_are_explicit(self):
        valid = normalize_millionverifier(submitted_email="ALEX@northstar.example.test",
                                          response_email="alex@northstar.example.test",
                                          email_status={"status": "valid", "verified": True, "verdict": "send"})
        self.assertEqual(valid.status, "Valid")
        success_only = normalize_millionverifier(submitted_email="a@b.example.test", response_email="a@b.example.test",
                                                 email_status={"status": "valid", "verified": True})
        self.assertEqual(success_only.status, "Unknown")
        self.assertEqual(decide_advancement("Valid", "Mismatch").decision_status, "Rejected")
        self.assertEqual(decide_advancement("Risky", "Matched").decision_status, "Needs Review")

    def test_malformed_or_unsupported_provider_signal_cannot_normalize_as_valid(self):
        malformed = normalize_millionverifier(
            submitted_email="alex@northstar.example.test",
            response_email="alex@northstar.example.test",
            email_status={"status": "valid", "verified": True, "verdict": "send",
                          "signals": {"role_based": "false"}},
        )
        self.assertEqual(malformed.status, "Unknown")
        unsupported = normalize_millionverifier(
            submitted_email="alex@northstar.example.test",
            response_email="alex@northstar.example.test",
            email_status={"status": "probably_valid", "verified": True, "verdict": "send"},
        )
        self.assertEqual(unsupported.status, "Unknown")

    def test_five_contact_synthetic_pilot_reports_expected_metrics_and_zero_live_calls(self):
        scenarios = [
            ("Riley Northstar", "riley@northstar.example.test", "valid", "send", True, None, 0.006),
            ("Sam Northstar", "sam@northstar.example.test", "invalid", "drop", True, None, 0.006),
            ("Taylor Northstar", "taylor@northstar.example.test", "catch_all", "send_with_caution", True, None, 0.0),
            ("Uma Northstar", "uma@northstar.example.test", "unknown", None, False, None, 0.0),
            ("Val Northstar", "val@northstar.example.test", "valid", "send", True, "Wrong Person", 0.006),
        ]
        metrics = {"candidates_evaluated": 0, "valid": 0, "invalid": 0, "risky": 0,
                   "unknown": 0, "identity_mismatches": 0, "eligible": 0,
                   "held": 0, "rejected": 0, "simulated_cost_usd": 0.0}
        for index, (name, email, status, verdict, verified, owner, cost) in enumerate(scenarios):
            _, candidate = self.make_candidate(name, email, email_owner_name=owner)
            response = self.provider_response(email, status, verdict, verified, cost=cost)
            adapter = SyntheticVerifier(response)
            result = self.call_as_synthetic_authorized(candidate, adapter, auth_ref=f"synthetic-pilot-{index}")
            metrics["candidates_evaluated"] += 1
            metrics[result["verification_status"].casefold()] += 1
            metrics["identity_mismatches"] += int(result["identity_match_status"] == "Mismatch")
            metrics["eligible"] += int(result["eligible_for_policy_approval"])
            metrics["held"] += int(result["decision_status"] == "Needs Review")
            metrics["rejected"] += int(result["decision_status"] == "Rejected")
            metrics["simulated_cost_usd"] = round(metrics["simulated_cost_usd"] + cost, 6)
            self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(metrics, {"candidates_evaluated": 5, "valid": 2, "invalid": 1, "risky": 1,
                                   "unknown": 1, "identity_mismatches": 1, "eligible": 1,
                                   "held": 2, "rejected": 2, "simulated_cost_usd": 0.018})

    def test_v1_to_v4_migration_preserves_records_and_initializes_evidence_unknowns(self):
        legacy = self.root / "legacy-v1.db"
        connection = sqlite3.connect(legacy)
        try:
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
        finally:
            connection.close()
        company = create_company("Legacy Synthetic Development LLC", company_website="legacy.example.test", db_path=legacy)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            contact = create_contact(company["id"], full_name="Old Contact", job_title="VP of Development",
                                     linkedin_url="https://www.linkedin.com/in/old-contact", db_path=legacy)
        evidence_id = str(uuid.uuid4())
        with connect_database(legacy) as connection:
            connection.execute(
                """INSERT INTO source_evidence
                   (id,company_id,contact_id,source_url,claim_supported,evidence_type,date_accessed,created_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (evidence_id, company["id"], contact["id"], "https://legacy.example.test/contact",
                 "Legacy evidence", "contact_identity", "2026-11-17T00:00:00Z", "2026-11-17T00:00:00Z"),
            )
        initialize_database(legacy)
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(connection.execute("SELECT id FROM companies").fetchone()[0], company["id"])
            self.assertEqual(connection.execute("SELECT id FROM contacts").fetchone()[0], contact["id"])
            evidence = connection.execute(
                "SELECT id, published_at, evidence_metadata_json FROM source_evidence WHERE id=?", (evidence_id,)
            ).fetchone()
            self.assertEqual(evidence[0], evidence_id)
            self.assertIsNone(evidence[1])
            self.assertIsNone(evidence[2])
            self.assertEqual(connection.execute("SELECT count(*) FROM email_verification_records").fetchone()[0], 0)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v3_to_v4_migration_preserves_candidate_ids(self):
        legacy = self.root / "legacy-v3.db"
        connection = sqlite3.connect(legacy)
        try:
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
            migrations = Path(__file__).resolve().parents[1] / "src" / "gtm_engine" / "migrations"
            for version in (2, 3):
                migration = next(migrations.glob(f"{version:04d}_*.sql"))
                connection.executescript(f"BEGIN IMMEDIATE;\n{migration.read_text(encoding='utf-8')}\nPRAGMA user_version={version};\nCOMMIT;")
        finally:
            connection.close()
        company = create_company("V3 Synthetic Developer", company_website="v3.example.test", db_path=legacy)
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            contact = create_contact(company["id"], full_name="V3 Contact", db_path=legacy)
        run_id, attempt_id, candidate_id = (str(uuid.uuid4()) for _ in range(3))
        review_id, review_event_id = str(uuid.uuid4()), str(uuid.uuid4())
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        fingerprint = "c" * 64
        with connect_database(legacy) as connection:
            connection.execute(
                """INSERT INTO email_enrichment_runs
                   (id,contact_id,company_id,authorization_ref,scope_fingerprint,status,
                    approved_limit_usd,per_call_limit_usd,max_attempts,created_at,updated_at)
                   VALUES(?,?,?,'synthetic',?,'Completed',0,0,1,?,?)""",
                (run_id, contact["id"], company["id"], "d" * 64, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_attempts
                   (id,run_id,contact_id,company_id,attempt_number,provider_id,tool_id,input_fingerprint,
                    attempt_status,estimated_cost_usd,started_at,completed_at)
                   VALUES(?,?,?, ?,1,'findymail','findymail_find_from_name',?,'Candidate',0.028,?,?)""",
                (attempt_id, run_id, contact["id"], company["id"], fingerprint, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO email_enrichment_candidates
                   (id,attempt_id,contact_id,company_id,email_address,review_status,provider_email_status,
                    match_reason,provenance_json,created_at)
                   VALUES(?,?,?,?,?,'Needs Review','unknown','legacy fixture',?,?)""",
                (candidate_id, attempt_id, contact["id"], company["id"], "v3@v3.example.test",
                 json.dumps({"provider_id":"findymail","tool_id":"findymail_find_from_name",
                             "input_fingerprint":fingerprint}, sort_keys=True), stamp),
            )
            connection.execute(
                """INSERT INTO qualification_review_requests
                   (id,company_id,idempotency_key,review_status,proposed_status,proposed_facts_json,
                    proposed_assessment_json,facts_fingerprint,rules_version,rules_fingerprint,
                    evidence_fingerprint,project_ids_json,evidence_ids_json,company_snapshot_json,created_at,updated_at)
                   VALUES(?,?,?,'Pending Review','Needs Review','{}','{}',?,'rules-v1',?,?, '[]','[]','{}',?,?)""",
                (review_id, company["id"], "review-v3", "f" * 64, "e" * 64, "d" * 64, stamp, stamp),
            )
            connection.execute(
                """INSERT INTO qualification_review_events
                   (id,request_id,company_id,event_type,details_json,created_at)
                   VALUES(?,?,?,'Proposed','{}',?)""",
                (review_event_id, review_id, company["id"], stamp),
            )
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(connection.execute("SELECT id FROM contacts").fetchone()[0], contact["id"])
            self.assertEqual(connection.execute("SELECT id FROM email_enrichment_candidates").fetchone()[0], candidate_id)
            self.assertEqual(connection.execute("SELECT id FROM qualification_review_requests").fetchone()[0], review_id)
            self.assertEqual(connection.execute("SELECT id FROM qualification_review_events").fetchone()[0], review_event_id)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_v4_migration_rollback_from_v3_and_retry(self):
        legacy = self.root / "v3-rollback.db"
        connection = sqlite3.connect(legacy)
        try:
            connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
            migrations = Path(__file__).resolve().parents[1] / "src" / "gtm_engine" / "migrations"
            for version in (2, 3):
                migration = next(migrations.glob(f"{version:04d}_*.sql"))
                connection.executescript(f"BEGIN IMMEDIATE;\n{migration.read_text(encoding='utf-8')}\nPRAGMA user_version={version};\nCOMMIT;")
        finally:
            connection.close()
        bad = self.root / "bad-migrations"
        bad.mkdir()
        (bad / "0004_email_verification.sql").write_text("CREATE TABLE partial_v4(id TEXT); INVALID SQL;", encoding="utf-8")
        with patch("gtm_engine.database.MIGRATIONS_DIR", bad):
            with self.assertRaises(sqlite3.OperationalError):
                initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='partial_v4'").fetchone())
        initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)


if __name__ == "__main__":
    unittest.main()
