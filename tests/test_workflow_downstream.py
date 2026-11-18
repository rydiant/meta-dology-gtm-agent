"""Exercise the real downstream service handoffs with disposable test-only trust."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import test_workflow_execution as upstream
from test_contact_discovery import source
from test_email_enrichment import email_result, make_specs
from test_qualification_review import SyntheticReviewerAuthenticator

from gtm_engine.contacts.providers import FixturePeopleProvider
from gtm_engine.database import MIGRATIONS_DIR, connect_database, initialize_database
from gtm_engine.database_admin import inspect_database
from gtm_engine.export.models import EXPORT_FILES
from gtm_engine.enrichment.authorization import scope_fingerprint
from gtm_engine.enrichment.budget import BudgetController
from gtm_engine.enrichment.models import RunAuthorization
from gtm_engine.enrichment.registry import ProviderRegistry
from gtm_engine.enrichment.validation import input_fingerprint
from gtm_engine.qualification.review import QualificationReviewService, ReviewAuthorizationDenied
from gtm_engine.repository import add_source_evidence, create_company, create_contact
from gtm_engine.verification.authorization import fingerprint_scope
from gtm_engine.verification.models import BudgetReservation, ProviderVerificationResponse, VerificationAuthorization
from gtm_engine.verification.registry import MILLIONVERIFIER, VerificationProviderRegistry
from gtm_engine.workflow import (
    StageId, WorkflowPersistenceError, execute_workflow_stage, get_workflow_status,
    make_workflow_request, persist_workflow_plan, request_workflow_stop,
)
from gtm_engine.workflow.budget import SimulatedProviderPrice, SimulatedWorkflowBudget
from gtm_engine.workflow.downstream import DownstreamServices
from gtm_engine.workflow import execution, persistence


class MockBilling(SimulatedWorkflowBudget):
    """Independent fixture for synthetic charge evidence, never imported by src."""

    def __init__(self, *args):
        super().__init__(*args)
        self.charges = {}

    def _simulated_charge_evidence(self, operation_id):
        return self.charges.get(operation_id)


class DownstreamIntegrationTests(unittest.TestCase):
    def setUp(self):
        fixture = upstream.OfflineStageExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.db = fixture.db
        self.workflow = fixture.plan["workflow_id"]
        _, self.company, self.facts = fixture.run_through_qualification()
        self.name = fixture.company_record().company_name
        self.domain = "synthetic-development.example.test"
        self.email = f"ada@{self.domain}"
        self.person = "Ada Synthetic"
        self.title = "VP of Development"
        self.profile = "https://www.linkedin.com/in/synthetic-ada-fixture"
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.service = DownstreamServices(db_path=self.db, workflow_id=self.workflow)
        self.review = QualificationReviewService(self.db)
        self.billing = MockBilling(self.db, self.workflow)

    def _contact_gate(self, company_id, *, db_path, **kwargs):
        return company_id == self.company and Path(db_path).resolve() == self.db.resolve()

    def _allow_synthetic_contacts(self, stack):
        for location in (
            "qualification.persistence", "verification.service", "verification.persistence", "quality.engine",
        ):
            stack.enter_context(patch(f"gtm_engine.{location}.can_discover_contacts", side_effect=self._contact_gate))

    def _approve(self, key):
        request = self.review.submit_review_request(self.company, self.facts, idempotency_key=key)
        auth = SyntheticReviewerAuthenticator()
        auth.mark_packet_viewed(self.review.get_review_packet(request["id"]))
        with patch.object(self.review, "_authenticator", auth):
            self.review.approve(request["id"])

    def _discover(self):
        row = {"full_name": self.person, "job_title": self.title, "company_name": self.name,
               "job_company_website": self.domain, "linkedin_url": self.profile}
        evidence = [source(kind, self.person, self.title, self.name, self.domain,
                           profile=self.profile, day=self.now.date())
                    for kind in ("identity", "employment", "responsibilities")]
        provider = FixturePeopleProvider([row, dict(row),
            {**row, "full_name": "Fictional Other", "linkedin_url": "https://www.linkedin.com/in/synthetic-other-fixture",
             "company_name": "Different Synthetic Employer", "job_company_website": "another.example.test"}])
        mismatch = source("employment", "Fictional Other", self.title, "Different Synthetic Employer",
                          "another.example.test", day=self.now.date(),
                          profile="https://www.linkedin.com/in/synthetic-other-fixture")
        with patch("gtm_engine.contacts.service.DisabledPeopleProvider", return_value=provider):
            return self.service.contacts(self.company, evidence_by_profile={
                "linkedin.com/in/synthetic-ada-fixture": evidence,
                "linkedin.com/in/synthetic-other-fixture": [mismatch],
            })

    def _configure_budget(self, cap=100_000):
        self.billing.configure(cap, {
            **{(StageId.EMAIL_ENRICHMENT, provider): SimulatedProviderPrice(10_000, 10_000)
               for provider in make_specs()},
            (StageId.EMAIL_VERIFICATION, "millionverifier"): SimulatedProviderPrice(6_000, 6_000),
        })

    def _enrich(self, contact_id, outcomes):
        ledger = self.billing
        operations = []
        stage = StageId.EMAIL_ENRICHMENT
        controller = BudgetController()

        def reserve(**kwargs):
            provider = kwargs["provider"].provider_id
            op = ledger.plan(stage, contact_id, provider, kwargs["input_fingerprint"])
            try:
                ledger.reserve(op)
            except WorkflowPersistenceError as error:
                return None, error.code
            attempt, reason = controller.reserve(**kwargs)
            if attempt:
                operations.append(op)
            return attempt, reason

        class EnrichmentFixture:
            def __init__(self, response):
                self.response = response

            def invoke(self, *, tool_id, inputs):
                op = operations[-1]
                ledger.start(op)
                response = self.response
                if isinstance(response, Exception):
                    raise response
                ledger.record_result(op)
                if response.actual_cost_usd is None:
                    ledger.mark_uncertain(op)
                else:
                    ledger.charges[op] = round(response.actual_cost_usd * 1_000_000)
                    if not ledger.reconcile(op):
                        raise AssertionError("Synthetic evidence must reconcile before settlement.")
                return response

        def authorize(*, scope, **kwargs):
            return RunAuthorization("synthetic-only", scope_fingerprint(scope), 0.20, 0.10,
                                    (self.now + timedelta(minutes=10)).isoformat())

        specs = make_specs(prices=(0.01, 0.01, 0.01))
        registry = ProviderRegistry(specs, {provider: EnrichmentFixture(response)
                                           for provider, response in zip(specs, outcomes, strict=True)})
        with patch("gtm_engine.enrichment.authorization.authorize_enrichment_run", side_effect=authorize), \
             patch("gtm_engine.enrichment.service.get_provider_registry", return_value=registry), \
             patch("gtm_engine.enrichment.service._BUDGET_CONTROLLER.reserve", side_effect=reserve):
            result = self.service.enrich(self.company, contact_id)
        for op in operations:
            if ledger.status(op)["state"] == "Reconciled":
                ledger.finalize(op)
        return result

    def _verify(self, contact_id, candidate, status, verdict, verified):
        ledger = self.billing
        scope_ref = {}
        stage, provider = StageId.EMAIL_VERIFICATION, "millionverifier"

        def authorize(*, scope, db_path):
            scope_ref.update(scope)
            return VerificationAuthorization("synthetic-only", fingerprint_scope(scope),
                                             (self.now + timedelta(minutes=10)).isoformat(), 0.10)

        def reserve(*, authorization, amount_usd, contact_id, db_path):
            op = ledger.plan(stage, contact_id, provider, scope_ref["input_fingerprint"])
            try:
                ledger.reserve(op)
            except WorkflowPersistenceError:
                return None
            scope_ref["operation_id"] = op
            return BudgetReservation(op, amount_usd)

        def settle(*, reservation, actual_cost_usd, db_path):
            if not ledger.reconcile(reservation.reservation_ref):
                raise RuntimeError("Synthetic charge could not be reconciled.")

        class VerificationFixture:
            def verify(self, *, tool_id, inputs):
                op = scope_ref["operation_id"]
                ledger.start(op)
                fields = {"status": status, "verdict": verdict, "verified": verified}
                response = ProviderVerificationResponse(inputs["email"], fields, {"result": fields}, 0.006)
                ledger.record_result(op)
                ledger.charges[op] = 6_000
                return response

        spec = replace(MILLIONVERIFIER, verified_unit_price_usd=0.006, price_verified=True, enabled=True)
        registry = VerificationProviderRegistry(spec, VerificationFixture())
        with patch("gtm_engine.verification.service.get_verification_provider_registry", return_value=registry), \
             patch("gtm_engine.verification.authorization.authorize_verification", side_effect=authorize), \
             patch("gtm_engine.verification.budget.reserve_shared_budget", side_effect=reserve), \
             patch("gtm_engine.verification.budget.settle_shared_budget", side_effect=settle):
            result = self.service.verify(self.company, contact_id, candidate)
        if "operation_id" in scope_ref and ledger.status(scope_ref["operation_id"])["state"] == "Reconciled":
            ledger.finalize(scope_ref["operation_id"])
        return result

    def _owned_contact(self):
        discovery = self._discover()
        self.assertEqual(len(discovery["saved_contact_ids"]), 1)
        self.assertEqual(len(discovery["duplicates"]), 1)
        self.assertEqual(len(discovery["rejected"]), 1)
        contact = discovery["saved_contact_ids"][0]
        ownership = {"full_name": self.person, "company_name": self.name, "company_domain": self.domain,
                     "employer_relation": "exact", "job_title": self.title,
                     "email_sha256": hashlib.sha256(self.email.encode()).hexdigest()}
        add_source_evidence(self.company, "https://sources.example.test/work-address",
                            "Synthetic work email association", "contact_email_ownership",
                            self.now.isoformat().replace("+00:00", "Z"), contact_id=contact,
                            published_at=self.now.date().isoformat(), evidence_metadata=ownership, db_path=self.db)
        with self.assertRaisesRegex(WorkflowPersistenceError, "No current Qualified decision"):
            self.service.require_approval(self.company)
        self._approve("fresh-contact-evidence")
        return contact

    def test_missing_or_forged_approval_and_production_execution_are_blocked(self):
        request = self.review.submit_review_request(self.company, self.facts, idempotency_key="pending")
        with self.assertRaises(ReviewAuthorizationDenied):
            self.review.approve(request["id"])
        with patch("gtm_engine.workflow.downstream.discover_contacts") as mocked:
            with self.assertRaisesRegex(WorkflowPersistenceError, "Trusted contact eligibility"):
                self.service.contacts(self.company, evidence_by_profile={})
            with ExitStack() as stack:
                self._allow_synthetic_contacts(stack)
                with self.assertRaisesRegex(WorkflowPersistenceError, "No current Qualified decision"):
                    self.service.contacts(self.company, evidence_by_profile={})
            mocked.assert_not_called()
        with self.assertRaises(TypeError):
            execute_workflow_stage(self.db, self.workflow, StageId.HUMAN_APPROVAL, authorized=True)
        with self.assertRaisesRegex(WorkflowPersistenceError, "no authorized downstream executor"):
            execute_workflow_stage(self.db, self.workflow, StageId.CSV_EXPORT)
        output = self.db.parent / "denied"
        with self.assertRaises(WorkflowPersistenceError):
            self.service.export(output_dir=output)
        self.assertFalse(output.exists())

    def test_synthetic_handoffs_through_valid_non_ownership_contact_export(self):
        self._approve("synthetic-approval")
        self._configure_budget()
        with ExitStack() as stack:
            self._allow_synthetic_contacts(stack)
            contact = self._owned_contact()
            enrichment = self._enrich(contact, [
                email_result(None, status="no_result"),
                email_result(self.email, name=self.person, domain=self.domain),
                email_result(None, status="no_result"),
            ])
            self.assertEqual(enrichment["providers_used"], ["findymail", "datagma"])
            self.assertFalse(enrichment["deliverable"])
            candidate = enrichment["candidates"][0]["id"]
            with self.assertRaisesRegex(WorkflowPersistenceError, "does not belong"):
                self.service.verify(self.company, "unrelated-contact", candidate)
            verification = self._verify(contact, candidate, "valid", "send", True)
            self.assertEqual(verification["verification_status"], "Valid")
            self.assertFalse(verification["outreach_ready"])
            _, _, contacts = self.service.quality(self.company)
            self.assertEqual(contacts[0].status, "NEEDS_REVIEW")
            self.assertIn("EMAIL_IDENTITY_UNAPPROVED", {i.code for i in contacts[0].issues})
            unrelated = create_company("Unrelated Fictional Company", db_path=self.db)
            output = self.service.export(output_dir=self.db.parent / "synthetic-output")
            self.assertEqual(output.row_counts, {
                "qualified_companies.csv": 0, "verified_contacts.csv": 0,
                "needs_review.csv": 3, "enrichment_attempts.csv": 0,
            })
            for filename, headers in EXPORT_FILES.items():
                with (output.output_dir / filename).open(encoding="utf-8-sig", newline="") as handle:
                    self.assertEqual(next(csv.reader(handle)), list(headers))
            with (output.output_dir / "needs_review.csv").open(encoding="utf-8-sig", newline="") as handle:
                review_ids = {row["company_id"] for row in csv.DictReader(handle)}
            self.assertEqual(review_ids, {self.company})
            self.assertNotIn(unrelated["id"], review_ids)
        with patch("gtm_engine.workflow.downstream.enrich_contact_email") as enrichment_service:
            with self.assertRaisesRegex(WorkflowPersistenceError, "Trusted contact eligibility"):
                self.service.enrich(self.company, contact)
            enrichment_service.assert_not_called()
        with self.assertRaisesRegex(WorkflowPersistenceError, "no authorized downstream executor"):
            execute_workflow_stage(self.db, self.workflow, StageId.CONTACT_DISCOVERY)
        with connect_database(self.db) as connection:
            self.assertIsNone(connection.execute("SELECT email_address FROM contacts WHERE id=?", (contact,)).fetchone()[0])
            self.assertEqual(connection.execute("SELECT count(*) FROM email_enrichment_attempts").fetchone()[0], 2)
            states = connection.execute(
                "SELECT operation,state,actual_microusd FROM workflow_simulated_provider_operations ORDER BY created_at",
            ).fetchall()
            self.assertEqual([tuple(row) for row in states],
                             [("email_enrichment", "Finalized", 10_000), ("email_enrichment", "Finalized", 10_000),
                              ("email_verification", "Finalized", 6_000)])
        workflow = get_workflow_status(self.db, self.workflow)
        self.assertEqual(len(workflow["stage_receipts"]), 3)
        self.assertTrue(all(stage["state"] == "Pending" for stage in workflow["stages"][3:]))

    def test_stale_upstream_receipt_refuses_handoff(self):
        with connect_database(self.db) as connection:
            connection.execute("UPDATE projects SET project_value_usd=1 WHERE company_id=?", (self.company,))
        with self.assertRaises(WorkflowPersistenceError):
            self.service.quality(self.company)
        with self.assertRaises(WorkflowPersistenceError):
            execute_workflow_stage(self.db, self.workflow, StageId.CONTACT_DISCOVERY)

    def _verification_outcome(self, signal, verdict, verified, expected, issue):
        self._approve("synthetic-approval")
        self._configure_budget()
        with ExitStack() as stack:
            self._allow_synthetic_contacts(stack)
            contact = self._owned_contact()
            no_result = email_result(None, status="no_result")
            candidate = self._enrich(contact, [email_result(self.email, name=self.person, domain=self.domain),
                                               no_result, no_result])["candidates"][0]["id"]
            verification = self._verify(contact, candidate, signal, verdict, verified)
            self.assertEqual(verification["verification_status"], expected)
            self.assertFalse(verification["eligible_for_policy_approval"])
            _, _, contacts = self.service.quality(self.company)
            self.assertNotEqual(contacts[0].status, "EXPORT_READY")
            self.assertIn(issue, {item.code for item in contacts[0].issues})

    def test_invalid_verification_rejects(self):
        self._verification_outcome("invalid", "drop", False, "Invalid", "EMAIL_STATUS_INVALID")

    def test_risky_verification_holds(self):
        self._verification_outcome("catch_all", "hold", False, "Risky", "EMAIL_STATUS_RISKY")

    def test_unknown_verification_holds(self):
        self._verification_outcome("unknown", "send", False, "Unknown", "EMAIL_STATUS_UNKNOWN")

    def test_enrichment_stops_at_three_and_will_not_replay(self):
        self._approve("synthetic-approval")
        self._configure_budget()
        with ExitStack() as stack:
            self._allow_synthetic_contacts(stack)
            contact = self._owned_contact()
            no_result = email_result(None, status="no_result")
            first = self._enrich(contact, [no_result] * 3)
            self.assertEqual(first["provider_invocations"], 3)
            repeat = self._enrich(contact, [no_result] * 3)
            self.assertEqual(repeat["provider_invocations"], 0)
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM workflow_simulated_provider_operations WHERE state='Finalized'",
            ).fetchone()[0], 3)

    def test_verification_cannot_spend_a_separate_budget(self):
        self._approve("synthetic-approval")
        self._configure_budget(cap=25_000)
        with ExitStack() as stack:
            self._allow_synthetic_contacts(stack)
            contact = self._owned_contact()
            no_result = email_result(None, status="no_result")
            candidate = self._enrich(contact, [no_result, email_result(self.email, name=self.person, domain=self.domain),
                                               no_result])["candidates"][0]["id"]
            result = self._verify(contact, candidate, "valid", "send", True)
            self.assertEqual(result["provider_invocations"], 0)
            self.assertEqual(result["reason"], "shared_enrichment_budget_unavailable")
        with connect_database(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM email_verification_records").fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT state FROM workflow_simulated_provider_operations WHERE operation='email_verification'",
            ).fetchone()[0], "Planned")

    def test_provider_timeout_keeps_unknown_budget_hold_across_service_restart(self):
        self._approve("synthetic-approval")
        self._configure_budget(cap=10_000)
        fallback = email_result(None, status="no_result")
        outcomes = [TimeoutError("synthetic provider interruption"), fallback, fallback]
        with ExitStack() as stack:
            self._allow_synthetic_contacts(stack)
            contact = self._owned_contact()
            result = self._enrich(contact, outcomes)
            self.assertEqual(result["providers_used"], ["findymail"])
            self.assertEqual(result["stop_reason"], "timeout_cost_unreconciled")
            self.assertIsNone(result["attempts"][0]["actual_cost_usd"])
            self.assertEqual(result["candidates"], [])
            with connect_database(self.db) as connection:
                op = connection.execute("SELECT id FROM workflow_simulated_provider_operations").fetchone()[0]
            self.billing = SimulatedWorkflowBudget(self.db, self.workflow)
            self.assertEqual(self.billing.status(op)["state"], "Invocation started")
            self.billing.mark_uncertain(op)
            self.assertFalse(self.billing.reconcile(op))
            self.assertIsNone(self.billing.status(op)["actual_microusd"])
            self.assertEqual(self.billing.status(op)["reserved_microusd"], 10_000)
            verification = self.billing.plan(
                StageId.EMAIL_VERIFICATION, contact, "millionverifier",
                input_fingerprint("millionverifier", "synthetic-verify", {"fixture": "separate-lookup"}),
            )
            with self.assertRaises(WorkflowPersistenceError) as blocked:
                self.billing.reserve(verification)
            self.assertEqual(blocked.exception.code, "simulation_budget_exhausted")
            self.assertEqual(self._enrich(contact, outcomes)["provider_invocations"], 0)


class SimulatedBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "budget.db"
        initialize_database(self.db)
        company_id = create_company("Synthetic Ledger Company", db_path=self.db)["id"]
        with patch("gtm_engine.qualification.persistence.can_discover_contacts", return_value=True):
            self.people = [create_contact(company_id, full_name=f"Synthetic Executive {i}", db_path=self.db)["id"]
                           for i in range(3)]
        self.workflow = persist_workflow_plan(self.db, make_workflow_request(target_company_count=1))["workflow_id"]
        self.budget = MockBilling(self.db, self.workflow)
        self.e = StageId.EMAIL_ENRICHMENT
        self.v = StageId.EMAIL_VERIFICATION
        self.budget.configure(100_000, {
            (self.e, "findymail"): SimulatedProviderPrice(35_000, 60_000),
            (self.v, "millionverifier"): SimulatedProviderPrice(35_000, 60_000),
            (self.e, "datagma"): SimulatedProviderPrice(None, 20_000),
        })

    def plan(self, stage, provider, person=0):
        digest = input_fingerprint(provider, "synthetic-tool", {"fixture_number": person})
        return self.budget.plan(stage, self.people[person], provider, digest)

    def test_parallel_reservations_share_one_cap_across_contacts_and_stages(self):
        operations = [self.plan(self.e, "findymail"), self.plan(self.v, "millionverifier", 1)]

        def reserve(op):
            try:
                return self.budget.reserve(op)
            except WorkflowPersistenceError as error:
                return error.code

        with ThreadPoolExecutor(2) as workers:
            self.assertCountEqual(list(workers.map(reserve, operations)), [60_000, "simulation_budget_exhausted"])
        winner, loser = sorted(operations, key=lambda op: self.budget.status(op)["reserved_microusd"], reverse=True)
        self.budget.start(winner)
        self.budget.record_result(winner)
        self.budget.charges[winner] = 30_000
        self.assertTrue(self.budget.reconcile(winner))
        self.budget.finalize(winner)
        self.assertEqual(self.budget.reserve(loser), 60_000)

    def test_interrupted_call_keeps_unknown_hold_and_cannot_be_replayed(self):
        op = self.plan(self.e, "findymail")
        self.assertEqual(self.budget.status(op)["state"], "Planned")
        self.budget.reserve(op)
        self.assertEqual(self.budget.status(op)["state"], "Reserved")
        self.budget.start(op)
        recovered = SimulatedWorkflowBudget(self.db, self.workflow)
        self.assertEqual(recovered.status(op)["state"], "Invocation started")
        self.assertEqual(self.plan(self.e, "findymail"), op)
        recovered.mark_uncertain(op)
        self.assertFalse(recovered.reconcile(op))
        self.assertIsNone(recovered.status(op)["actual_microusd"])
        with self.assertRaises(TypeError):
            recovered.reconcile(op, actual_microusd=0)
        with connect_database(self.db) as connection, self.assertRaises(sqlite3.OperationalError):
            connection.execute(
                "UPDATE workflow_simulated_provider_operations SET actual_microusd=0, state='Reconciled' WHERE id=?",
                (op,),
            )
        with self.assertRaises(WorkflowPersistenceError):
            recovered.start(op)
        another = self.plan(self.v, "millionverifier", 1)
        with self.assertRaisesRegex(WorkflowPersistenceError, "remaining workflow"):
            recovered.reserve(another)

    def test_parallel_start_is_single_use(self):
        op = self.plan(self.e, "findymail")
        self.budget.reserve(op)

        def start():
            try:
                self.budget.start(op)
                return "started"
            except WorkflowPersistenceError as error:
                return error.code

        with ThreadPoolExecutor(2) as workers:
            self.assertCountEqual([worker.result() for worker in (workers.submit(start), workers.submit(start))],
                                  ["started", "invalid_operation_state"])

    def test_planned_reserved_and_result_boundaries_survive_reopen(self):
        op = self.plan(self.e, "findymail")
        reopened = SimulatedWorkflowBudget(self.db, self.workflow)
        self.assertEqual(reopened.status(op)["state"], "Planned")
        self.assertEqual(self.plan(self.e, "findymail"), op)
        self.budget.reserve(op)
        self.assertEqual(reopened.status(op)["state"], "Reserved")
        reopened.start(op)
        reopened.record_result(op)
        self.assertEqual(self.budget.status(op)["state"], "Result received")
        self.assertIsNone(self.budget.status(op)["actual_microusd"])
        self.assertFalse(reopened.reconcile(op))
        self.budget.charges[op] = 0
        self.assertTrue(self.budget.reconcile(op))
        self.assertEqual(reopened.status(op)["actual_microusd"], 0)
        self.assertEqual(reopened.status(op)["state"], "Reconciled")
        reopened.finalize(op)
        self.assertEqual(self.budget.status(op)["state"], "Finalized")
        with self.assertRaises(WorkflowPersistenceError):
            reopened.start(op)

    def test_ordinary_connection_cannot_write_unchecked_reservation(self):
        op = self.plan(self.e, "findymail")
        with connect_database(self.db) as connection, self.assertRaisesRegex(sqlite3.OperationalError, "gtm_simulated_reservation_matches"):
            connection.execute(
                "UPDATE workflow_simulated_provider_operations SET state='Reserved', reserved_microusd=? WHERE id=?",
                (60_000, op),
            )
        self.assertEqual(self.budget.status(op)["state"], "Planned")
        self.assertEqual(self.budget.reserve(op), 60_000)

    def test_cancellation_prevents_new_provider_start_but_preserves_in_flight_cost(self):
        first = self.plan(self.e, "findymail")
        second = self.plan(self.v, "millionverifier", 1)
        self.budget.reserve(first)
        self.budget.start(first)
        request_workflow_stop(self.db, self.workflow)
        with self.assertRaisesRegex(WorkflowPersistenceError, "Workflow was stopped"):
            self.budget.reserve(second)
        with self.assertRaisesRegex(WorkflowPersistenceError, "Workflow was stopped"):
            self.budget.start(second)
        self.budget.mark_uncertain(first)
        self.assertEqual(self.budget.status(first)["reserved_microusd"], 60_000)

    def test_unknown_prices_and_above_bound_charges_fail_closed(self):
        with self.assertRaisesRegex(WorkflowPersistenceError, "known simulated provider price"):
            self.budget.reserve(self.plan(self.e, "datagma"))
        op = self.plan(self.e, "findymail")
        self.budget.reserve(op)
        self.budget.start(op)
        self.budget.record_result(op)
        self.budget.charges[op] = 60_001
        self.budget.reconcile(op)
        self.budget.finalize(op)
        with self.assertRaisesRegex(WorkflowPersistenceError, "exceeds its bound"):
            self.budget.reserve(self.plan(self.v, "millionverifier", 1))

    def test_v8_failure_rolls_back_preserves_v7_and_retries(self):
        migration = self.db.parent / "migrations"
        migration.mkdir()
        for source_path in MIGRATIONS_DIR.glob("*.sql"):
            if not source_path.name.startswith("0008"):
                (migration / source_path.name).write_bytes(source_path.read_bytes())
        legacy = self.db.parent / "v7.db"
        with patch("gtm_engine.database.MIGRATIONS_DIR", migration), patch("gtm_engine.database.SCHEMA_VERSION", 7):
            initialize_database(legacy)
        fixture_organization = create_company("Synthetic V7 Organization", db_path=legacy)
        current_receipt = execution._make_receipt

        def v7_snapshot(connection, workflow_id, stage, result):
            receipt = list(current_receipt(connection, workflow_id, stage, result))
            outcome = json.loads(receipt[4])
            del outcome["snapshot_scope"]
            receipt[-2] = outcome["snapshot_fingerprint"] = persistence._snapshot_fingerprint(
                connection, result.company_ids, [], result.evidence_ids,
            )
            receipt[4] = persistence._canonical_json(outcome)
            return tuple(receipt)

        with (
            patch.object(persistence, "SCHEMA_VERSION", 7),
            patch.object(persistence, "_MIN_WORKFLOW_SCHEMA_VERSION", 7),
            patch.object(execution, "_make_receipt", side_effect=v7_snapshot),
        ):
            plan = persist_workflow_plan(legacy, make_workflow_request(geography="Texas", target_company_count=1))
            workflow_id = plan["workflow_id"]
            prior = execute_workflow_stage(
                legacy, workflow_id, StageId.COMPANY_DISCOVERY,
                discovery_records=[upstream.OfflineStageExecutionTests().company_record()],
            )["stage_receipts"]
        self.assertEqual(len(prior), 1)
        (migration / "0008_broken.sql").write_text("CREATE TABLE partial_ledger(id); INVALID SQL;", encoding="utf-8")
        with patch("gtm_engine.database.MIGRATIONS_DIR", migration), self.assertRaises(sqlite3.Error):
            initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_schema WHERE name='partial_ledger'").fetchone())
        (migration / "0008_broken.sql").write_text(
            "CREATE TABLE workflow_simulated_budgets(workflow_run_id TEXT PRIMARY KEY);", encoding="utf-8",
        )
        with patch("gtm_engine.database.MIGRATIONS_DIR", migration), self.assertRaisesRegex(RuntimeError, "missing required simulation"):
            initialize_database(legacy)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='workflow_simulated_budgets'",
            ).fetchone())
        initialize_database(legacy)
        initialize_database(legacy)
        self.assertEqual(get_workflow_status(legacy, workflow_id)["stage_receipts"], prior)
        with connect_database(legacy) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertIsNotNone(connection.execute("SELECT id FROM companies WHERE id=?", (fixture_organization["id"],)).fetchone())
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_v8_validation_rejects_a_database_with_missing_ledger_guard(self):
        with connect_database(self.db) as connection:
            connection.execute("DROP TRIGGER workflow_simulated_operation_reserve")
        with self.assertRaisesRegex(RuntimeError, "missing required simulation"):
            initialize_database(self.db)
        self.assertFalse(inspect_database(self.db)["valid"])
        with self.assertRaisesRegex(RuntimeError, "missing required simulation"):
            self.plan(self.e, "findymail")
