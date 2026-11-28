"""Offline contract and workflow tests for the supervised Deepline pilot."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from gtm_engine import deepline_supervised_pilot as supervised
from gtm_engine import manual_pilot


ORIGIN = "https://fictional.example"
PROJECT = ORIGIN + "/project"
PROFILE = "https://www.linkedin.com/in/fictional-person"
MAIL = "fictional@fictional.example"
NAME = "Fictional Development LLC"


class FakeDeepline:
    def __init__(self, owner):
        self.responses = {
            supervised.BRAVE: {"data": {"results": [{"url": PROJECT}]}},
            supervised.COMPANY: {"rows": [{"company_name": NAME, "domain": "fictional.example"}]},
            supervised.PEOPLE: {"output": {"persons": [{"first_name": "Fictional", "last_name": "Person",
                "full_name": "Fictional Person", "title": "VP of Development", "linkedin_url": PROFILE,
                "company_name": NAME, "company_domain": "fictional.example"}]}},
            supervised.EMAIL: {"email": MAIL, "emailDomain": "fictional.example"},
            supervised.VERIFY: {"email": MAIL, "result": {"status": "valid", "verdict": "send", "verified": True}},
        }
        self.quotes = dict(zip(supervised.LIMITS, (
            "0.1 Deepline credits / $0.01 per call (managed by Deepline)", "Free",
            "Free — 4805 results remaining (managed by Deepline)",
            "0.14 Deepline credits / $0.014 per result (managed by Deepline)",
            "0.06 Deepline credits / $0.006 per result (managed by Deepline)",
        ), strict=True))
        self.calls = []
        self.tools_by_job = {}
        self.pending = False
        self.owner = owner

    def workspace(self):
        return "Fictional workspace"

    def describe(self, tool):
        return {"id": tool, "connected": True, "cost": self.quotes[tool],
                "inputs": {"free_only": {"type": "boolean", "description": "Never charge overage."}},
                "description": "Verify one email address", "outputs": {"email": {"type": "string"}}}

    def execute(self, tool, inputs, operation, directory):
        self.calls.append((tool, inputs))
        job = f"fixture:{len(self.calls)}"
        self.tools_by_job[job] = tool
        return {"status": "completed", "job_id": job, "toolResponse": {"rawV2": self.responses[tool]}}

    def billing(self, job):
        tool = self.tools_by_job[job]
        return {"recent": {"request_id": job, "total_is_exact": True, "incomplete": False, "has_more": False,
            "entries": [{"request_id": job, "operation": tool, "charge_finality": "final",
                         "charge_state": "pending" if self.pending else "posted",
                         "credits": supervised.LIMITS[tool][0] / 100}]}}


class SupervisedPilotTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name).resolve()
        self.provider = FakeDeepline(self)
        self.approval = {"run_id": self.directory.name, "workspace": "Fictional workspace",
                         "approved_by": "Fictional operator", "max_credit_hundredths": 100,
                         "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                         "max_calls": {tool: limit for tool, (_, limit, _) in supervised.LIMITS.items()}}
        self.approval["max_calls"][supervised.BRAVE] = 1
        self.save("approval.json", self.approval)
        self.budget = supervised.Budget(self.directory, "approval.json", self.provider)

    def save(self, name, data):
        supervised.write_json(self.directory / name, data)

    def project(self):
        return {"row": dict(company_name=NAME, company_website=ORIGIN, us_presence="yes", us_presence_url=PROJECT,
                            entity_type="independent developer", entity_url=PROJECT, project_name="Fictional project",
                            developer_name=NAME, developer_relationship="direct", developer_url=PROJECT,
                            project_stage="construction", project_status="active", activity_url=PROJECT),
                "sources": [{"url": PROJECT, "excerpt": "Fictional inspected development documents.",
                             "accessed_at": supervised.now()}],
                "costs": [{"usd": "5500000", "basis": "total_development_cost", "url": PROJECT}]}

    def contact(self):
        base = dict(source_url=ORIGIN + "/team", source_accessed_at=supervised.now(),
                    claim_supported="Synthetic company employment evidence.", full_name="Fictional Person",
                    profile_url=PROFILE, company_name=NAME, company_domain="fictional.example",
                    employment_status="current", employer_relation="exact",
                    published_at=datetime.now(timezone.utc).date().isoformat(), job_title="VP of Development",
                    responsibilities="Leads real estate development projects.")
        return {"profile_url": PROFILE, "evidence": [
            dict(base, evidence_type=kind) for kind in ("identity", "employment", "responsibilities")
        ]}

    def full_run(self):
        supervised.run(self.directory, "approval.json", self.provider, lambda prompt: "APPROVE")

    def simulate_documented_datagma_bound(self):
        real_bound = supervised.provider_bound
        return patch.object(supervised, "provider_bound", side_effect=lambda tool, inputs, catalog:
                            14 if tool == supervised.EMAIL else real_bound(tool, inputs, catalog))

    def test_missing_invalid_approval_and_dry_run_make_no_calls(self):
        with self.assertRaises(supervised.PilotBlocked):
            supervised.run(self.directory, "absent.json", self.provider)
        self.approval["max_credit_hundredths"] = 101
        self.save("approval.json", self.approval)
        with self.assertRaises(supervised.PilotBlocked):
            self.full_run()
        with patch.object(supervised, "Deepline", side_effect=AssertionError):
            self.assertEqual(supervised.main(["--private-dir", str(self.directory), "--dry-run"]), 0)
        self.assertEqual(self.provider.calls, [])

    def test_unbounded_price_and_budget_exhaustion_stop_before_dispatch(self):
        self.provider.quotes[supervised.BRAVE] = "Usage based"
        with self.assertRaisesRegex(supervised.PilotBlocked, "price"):
            self.budget.call("first", supervised.BRAVE, {"query": "A"})
        self.approval["max_credit_hundredths"] = 9
        self.save("approval.json", self.approval)
        with self.assertRaisesRegex(supervised.PilotBlocked, "Budget exhausted"):
            self.budget.call("first", supervised.BRAVE, {"query": "A"})
        self.assertEqual(self.provider.calls, [])

    def test_concurrent_reservation_and_duplicate_replay(self):
        self.approval["max_credit_hundredths"] = 10
        self.save("approval.json", self.approval)
        started, release = Event(), Event()
        execute = self.provider.execute

        def paused(*args):
            started.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the provider")
            return execute(*args)

        with patch.object(self.provider, "execute", side_effect=paused), ThreadPoolExecutor() as workers:
            future = workers.submit(self.budget.call, "first", supervised.BRAVE, {"query": "A"})
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(supervised.PilotBlocked, "locked"):
                    self.budget.call("second", supervised.BRAVE, {"query": "B"})
            finally:
                release.set()
            future.result()
        self.budget.call("first", supervised.BRAVE, {"query": "A"})
        with self.assertRaisesRegex(supervised.PilotBlocked, "Duplicate"):
            self.budget.call("duplicate", supervised.BRAVE, {"query": "A"})
        with self.assertRaisesRegex(supervised.PilotBlocked, "Budget exhausted"):
            self.budget.call("second", supervised.BRAVE, {"query": "B"})
        self.assertEqual(len(self.provider.calls), 1)

    def test_interrupted_dispatch_preserves_unresolved_hold(self):
        with patch.object(self.provider, "execute", side_effect=supervised.PilotBlocked("fixture timeout")) as execute:
            for _ in range(2):
                with self.assertRaises(supervised.PilotBlocked):
                    self.budget.call("first", supervised.BRAVE, {"query": "A"})
            self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.budget._events()["held_credit_hundredths"], 10)

    def test_pending_billing_rechecks_saved_receipt_without_replaying(self):
        self.provider.pending = True
        with self.assertRaisesRegex(supervised.PilotBlocked, "unresolved"):
            self.budget.call("first", supervised.BRAVE, {"query": "A"})
        self.provider.pending = False
        self.budget.call("first", supervised.BRAVE, {"query": "A"})
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual(self.budget._events()["posted_credit_hundredths"], 10)

    def test_conflicting_costs_and_wrong_developer_stay_in_review(self):
        for field in ("cost", "developer"):
            with self.subTest(field=field):
                review = self.project()
                if field == "cost":
                    review["costs"].append(dict(review["costs"][0], usd="6500000"))
                else:
                    review["row"]["developer_name"] = "Different Company LLC"
                record = supervised.project_row(review, [{"url": PROJECT}])
                self.assertEqual(supervised.publish(self.directory, record)["qualification_status"], "Needs Review")

    def test_missing_employment_never_dispatches_enrichment(self):
        self.save("project-source-review.json", self.project())
        review = self.contact()
        review["evidence"].pop(1)
        self.save("contact-source-review.json", review)
        with self.assertRaisesRegex(supervised.PilotBlocked, "employer evidence"):
            self.full_run()
        self.assertNotIn(supervised.EMAIL, [tool for tool, _ in self.provider.calls])

    def test_wrong_email_domain_never_dispatches_verification(self):
        self.save("project-source-review.json", self.project())
        self.save("contact-source-review.json", self.contact())
        self.provider.responses[supervised.EMAIL]["email"] = "person@other.example"
        with self.simulate_documented_datagma_bound(), self.assertRaisesRegex(supervised.PilotBlocked, "exact developer domain"):
            self.full_run()
        self.assertNotIn(supervised.VERIFY, [tool for tool, _ in self.provider.calls])

    def test_no_result_payload_and_conflicting_verification_cannot_supply_valid_evidence(self):
        receipt = {"status": "no_result", "toolResponse": {"rawV2": {
            "email": MAIL, "result": {"status": "invalid", "verdict": "drop", "verified": False}
        }}, "fields": {"email_status": {"value": {"status": "valid", "verdict": "send", "verified": True}}}}
        self.assertEqual(supervised.raw_result(receipt), {})
        self.assertEqual(supervised.verification_fields(receipt), (None, None))
        receipt["status"] = "completed"
        self.assertEqual(supervised.verification_fields(receipt), (MAIL, None))

    def test_discovery_varies_queries_within_approval_and_deduplicates_links(self):
        self.approval["max_calls"] = {supervised.BRAVE: 3}
        self.approval["max_credit_hundredths"] = 30
        self.save("approval.json", self.approval)
        for _ in range(2):
            with self.assertRaisesRegex(supervised.PilotBlocked, "original sources"):
                self.full_run()
        self.assertEqual([inputs["query"] for _, inputs in self.provider.calls], list(supervised.PROJECT_SEARCHES))
        hits = supervised.read_json(self.directory / "discovery-results.json")
        self.assertEqual([item["url"] for item in hits], [PROJECT])
        self.assertFalse((self.directory / "qualification.json").exists())
        self.assertEqual(self.budget._events()["posted_credit_hundredths"], 30)

    def test_unknown_datagma_cap_blocks_after_manual_reviews(self):
        self.save("project-source-review.json", self.project())
        self.save("contact-source-review.json", self.contact())
        with self.assertRaisesRegex(supervised.PilotBlocked, "hard maximum per request"):
            self.full_run()
        self.assertEqual([tool for tool, _ in self.provider.calls], [supervised.BRAVE, supervised.COMPANY, supervised.PEOPLE])
        self.assertNotIn("enrichment", self.budget._events()["operations"])

    def test_transport_requires_matching_echoed_operation_key(self):
        transport = supervised.Deepline.__new__(supervised.Deepline)
        with patch.object(transport, "_read", return_value={"idempotency_key": "wrong"}) as cli:
            with self.assertRaisesRegex(supervised.PilotBlocked, "operation key"):
                transport.execute(supervised.COMPANY, {"sql": "SELECT 1"}, "expected", self.directory)
        args = cli.call_args.args[0]
        self.assertEqual(args[:4], ["tools", "execute", supervised.COMPANY, "--input"])
        self.assertTrue(args[4].startswith("@"))
        self.assertEqual(args[5:], ["--idempotency-key", "expected"])

    def test_verification_outcomes_and_complete_phase_11_output(self):
        cases = [("valid", "send", True, "Valid"), ("invalid", "drop", False, "Invalid"),
                 ("catch_all", "hold", False, "Risky"), ("unknown", "send", False, "Unknown")]
        for index, (status, verdict, verified, expected) in enumerate(cases):
            with self.subTest(status=status):
                directory = self.directory / f"case-{index}"
                directory.mkdir()
                self.save("project-source-review.json", self.project())
                self.save("contact-source-review.json", self.contact())
                for name in ("project-source-review.json", "contact-source-review.json"):
                    (directory / name).write_bytes((self.directory / name).read_bytes())
                supervised.write_json(directory / "approval.json", dict(self.approval, run_id=directory.name))
                provider = FakeDeepline(self)
                provider.responses[supervised.VERIFY]["result"] = dict(status=status, verdict=verdict, verified=verified)
                with self.simulate_documented_datagma_bound():
                    supervised.run(directory, "approval.json", provider, lambda prompt: "APPROVE")
                review = manual_pilot.assess(directory, "project-research.csv")[0]
                self.assertEqual(review["qualification_status"], "Qualified")
                self.assertEqual(review["email_verification_status"], f"{expected} (evidence supplied)")
                self.assertTrue((directory / "review.csv").is_file())
                self.assertEqual(provider.calls[-1], (supervised.VERIFY, {"email": MAIL}))
                self.assertEqual(supervised.read_json(directory / "execution-report.json")["posted_credit_hundredths"], 30)
                (directory / "verification-receipt.json").write_text("altered", encoding="utf-8")
                self.assertEqual(manual_pilot.assess(directory, "project-research.csv")[0]["email_verification_status"],
                                 "Unverified")
