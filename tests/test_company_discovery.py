"""Offline tests for the Deepline company discovery adapter."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.discovery import (
    DeeplineCliAdapter,
    DiscoveryError,
    DiscoveryInput,
    RunAuthorization,
    normalize_serper_response,
)
import gtm_engine.discovery.deepline as deepline_module


class DiscoveryInputTests(unittest.TestCase):
    def test_defaults_and_serper_request_construction(self) -> None:
        request = DiscoveryInput(target_count=5, project_types=["Multifamily", "Mixed-use"])
        payload = request.to_serper_payload()
        self.assertEqual(request.geography, "United States")
        self.assertEqual(request.industry, "Real estate development")
        self.assertEqual(payload["gl"], "us")
        self.assertEqual(payload["hl"], "en")
        self.assertEqual(payload["num"], 5)
        self.assertIn("Multifamily, Mixed-use", payload["query"])
        self.assertIn("directly developing or redeveloping", payload["query"])

    def test_narrowed_geography_is_preserved(self) -> None:
        payload = DiscoveryInput(target_count=2, geography="Texas").to_serper_payload()
        self.assertIn("Texas", payload["query"])

    def test_non_us_geography_and_non_icp_industry_are_rejected(self) -> None:
        for kwargs in ({"geography": "Ontario"}, {"industry": "Technology"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(DiscoveryError):
                DiscoveryInput(target_count=1, **kwargs)  # type: ignore[arg-type]

    def test_invalid_target_counts_are_rejected(self) -> None:
        for value in (0, -1, True, 1.5, "5"):
            with self.subTest(value=value), self.assertRaises(DiscoveryError) as caught:
                DiscoveryInput(target_count=value)  # type: ignore[arg-type]
            self.assertEqual(caught.exception.category, "invalid_input")

    def test_invalid_inputs_are_rejected(self) -> None:
        for kwargs in (
            {"geography": " "},
            {"industry": ""},
            {"project_types": "Multifamily"},
            {"project_types": ["", "Mixed-use"]},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(DiscoveryError):
                DiscoveryInput(target_count=1, **kwargs)  # type: ignore[arg-type]


class ResponseNormalizationTests(unittest.TestCase):
    request = DiscoveryInput(target_count=5, project_types=("Multifamily",))
    checked_at = datetime(2026, 11, 12, 4, 0, 0, tzinfo=timezone.utc)

    def response(self, organic: list[dict[str, Any]]) -> dict[str, Any]:
        return {"ok": True, "toolResponse": {"rawV2": {"organic": organic}}}

    def test_search_hits_remain_review_items_without_qualification(self) -> None:
        result = normalize_serper_response(
            self.response([{
                "title": "Synthetic Development Co.",
                "link": "https://news.example.test/synthetic-project",
                "snippet": "Synthetic snippet claims redevelopment.",
            }]),
            self.request,
            accessed_at=self.checked_at,
        ).as_dict()
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["candidates"], [])
        item = result["review_items"][0]
        self.assertIsNone(item["company_name"])
        self.assertIn("Synthetic Development Co.", item["notes"])
        self.assertIsNone(item["company_website"])
        self.assertIsNone(item["company_location"])
        self.assertEqual(item["discovery_status"], "needs_review")
        self.assertNotIn("qualification_status", item)
        self.assertEqual(item["evidence"][0]["source_url"], item["discovery_source_url"])
        self.assertEqual(item["evidence"][0]["accessed_at"], "2026-11-12T04:00:00Z")
        self.assertIn("not independently verified", item["evidence"][0]["supports"])
        self.assertIn("Synthetic snippet claims redevelopment.", item["evidence"][0]["supports"])

    def test_missing_website_and_location_remain_null(self) -> None:
        result = normalize_serper_response(
            self.response([{"title": "Synthetic Company", "link": "https://source.example.test/page"}]),
            self.request,
        )
        self.assertIsNone(result.review_items[0]["company_website"])
        self.assertIsNone(result.review_items[0]["company_location"])

    def test_invalid_source_url_is_reported_and_not_fabricated(self) -> None:
        result = normalize_serper_response(self.response([{"title": "Synthetic", "link": "not-a-url"}]), self.request)
        self.assertEqual(result.review_items, [])
        self.assertEqual(result.errors[0]["category"], "missing_evidence_url")

    def test_source_urls_with_credential_parameters_are_rejected(self) -> None:
        result = normalize_serper_response(
            self.response([{
                "title": "Synthetic",
                "link": "https://source.example.test/page?access_token=fixture",
            }]),
            self.request,
        )
        self.assertEqual(result.review_items, [])
        self.assertEqual(result.errors[0]["category"], "missing_evidence_url")

    def test_missing_title_stays_null_and_row_is_reviewable(self) -> None:
        result = normalize_serper_response(self.response([{"link": "https://source.example.test/page"}]), self.request)
        self.assertIsNone(result.review_items[0]["company_name"])

    def test_exact_duplicate_source_urls_are_removed(self) -> None:
        result = normalize_serper_response(
            self.response([
                {"title": "Synthetic", "link": "https://source.example.test/page?id=1"},
                {"title": "Synthetic", "link": "https://www.source.example.test/page?id=1#section"},
            ]),
            self.request,
        )
        self.assertEqual(len(result.review_items), 1)

    def test_distinct_query_identifiers_are_not_deduplicated(self) -> None:
        result = normalize_serper_response(
            self.response([
                {"title": "Synthetic Project A", "link": "https://source.example.test/project?id=1"},
                {"title": "Synthetic Project B", "link": "https://source.example.test/project?id=2"},
            ]),
            self.request,
        )
        self.assertEqual(len(result.review_items), 2)

    def test_similar_names_from_distinct_urls_are_not_merged(self) -> None:
        result = normalize_serper_response(
            self.response([
                {"title": "Synthetic Development", "link": "https://one.example.test/company"},
                {"title": "Synthetic Development LLC", "link": "https://two.example.test/company"},
            ]),
            self.request,
        )
        self.assertEqual(len(result.review_items), 2)

    def test_normalized_name_collisions_are_flagged_without_merging(self) -> None:
        result = normalize_serper_response(
            self.response([
                {"title": "Synthetic   Development", "link": "https://one.example.test/company"},
                {"title": "synthetic development", "link": "https://two.example.test/company"},
            ]),
            self.request,
        )
        self.assertEqual(len(result.review_items), 2)
        self.assertTrue(all("identity before merging" in item["notes"] for item in result.review_items))

    def test_no_results_and_malformed_shapes_are_reported(self) -> None:
        with self.assertRaises(DiscoveryError) as caught:
            normalize_serper_response(self.response([]), self.request)
        self.assertEqual(caught.exception.category, "no_results")
        with self.assertRaises(DiscoveryError) as caught:
            normalize_serper_response({"ok": True, "output_preview": {"preview": []}}, self.request)
        self.assertEqual(caught.exception.category, "missing_required_fields")

    def test_provider_error_is_not_converted_to_empty_results(self) -> None:
        with self.assertRaises(DiscoveryError) as caught:
            normalize_serper_response({"ok": False, "status": "failed", "statusCode": 401}, self.request)
        self.assertEqual(caught.exception.category, "authentication")
        with self.assertRaises(DiscoveryError) as caught:
            normalize_serper_response({"ok": False, "status": "failed", "statusCode": 500}, self.request)
        self.assertEqual(caught.exception.category, "provider_error")

    def test_error_messages_redact_secrets_and_email_addresses(self) -> None:
        error = DiscoveryError("provider_error", "api_key=test-value contact@example.test")
        self.assertNotIn("test-value", error.message)
        self.assertNotIn("contact@example.test", error.message)


class LiveExecutionGateTests(unittest.TestCase):
    request = DiscoveryInput(target_count=1)

    def authorization(self, **changes: Any) -> RunAuthorization:
        values: dict[str, Any] = {
            "provider_id": "serper",
            "tool_id": "serper_google_search",
            "max_records": 1,
            "estimated_cost_usd": 0.002,
            "max_spend_usd": 0.01,
            "approval_reference": "synthetic-test-approval",
            "cost_bound_verified": True,
        }
        values.update(changes)
        return RunAuthorization(**values)

    def simulated_verified_runtime(self):
        """Enable only mocked CLI tests; never changes runtime configuration."""
        return patch.multiple(
            deepline_module,
            SERPER_COST_BASIS_VERIFIED=True,
            BUDGET_CONTROLLER_IMPLEMENTED=True,
        )

    def test_live_disabled_never_calls_cli(self) -> None:
        calls: list[list[str]] = []

        def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, "{}", "")

        adapter = DeeplineCliAdapter(live_enabled=False, runner=runner)
        with self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request)
        self.assertEqual(caught.exception.category, "live_disabled")
        self.assertEqual(calls, [])

    def test_live_calls_require_run_specific_authorization(self) -> None:
        calls: list[list[str]] = []
        adapter = DeeplineCliAdapter(live_enabled=True, runner=lambda command, **kw: calls.append(command))
        with self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request)
        self.assertEqual(caught.exception.category, "authorization_required")
        self.assertEqual(calls, [])

    def test_live_calls_fail_closed_if_pricing_is_not_bounded(self) -> None:
        calls: list[list[str]] = []
        adapter = DeeplineCliAdapter(live_enabled=True, runner=lambda command, **kw: calls.append(command))
        with self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request, authorization=self.authorization(cost_bound_verified=False))
        self.assertEqual(caught.exception.category, "cost_unbounded")
        self.assertEqual(calls, [])

    def test_live_calls_fail_closed_without_budget_controller(self) -> None:
        calls: list[list[str]] = []
        adapter = DeeplineCliAdapter(live_enabled=True, runner=lambda command, **kw: calls.append(command))
        with self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request, authorization=self.authorization())
        self.assertEqual(caught.exception.category, "budget_controller_unavailable")
        self.assertEqual(calls, [])

    def test_caller_cannot_self_assert_the_unverified_price_basis(self) -> None:
        calls: list[list[str]] = []
        adapter = DeeplineCliAdapter(
            live_enabled=True,
            budget_controller=NoopBudgetController(),
            runner=lambda command, **kwargs: calls.append(command),
        )
        with patch.object(deepline_module, "BUDGET_CONTROLLER_IMPLEMENTED", True):
            with self.assertRaises(DiscoveryError) as caught:
                adapter.discover(self.request, authorization=self.authorization(cost_bound_verified=True))
        self.assertEqual(caught.exception.category, "cost_unbounded")
        self.assertEqual(calls, [])

    def test_authorization_rejects_wrong_tool_or_excess_scope(self) -> None:
        adapter = DeeplineCliAdapter(live_enabled=True, runner=lambda *args, **kwargs: self.fail("CLI must not run"))
        for authorization, category in (
            (self.authorization(tool_id="different_tool"), "authorization_mismatch"),
            (self.authorization(max_records=0), "authorization_scope_exceeded"),
            (self.authorization(max_records=1, max_spend_usd=2.01, estimated_cost_usd=0.1), "spending_limit_exceeded"),
            (self.authorization(max_spend_usd=0.001, estimated_cost_usd=0.002), "spending_limit_exceeded"),
        ):
            with self.subTest(category=category), self.assertRaises(DiscoveryError) as caught:
                adapter.discover(self.request, authorization=authorization)
            self.assertEqual(caught.exception.category, category)

    def test_successful_cli_shape_is_parsed_and_command_is_non_shell(self) -> None:
        captured: dict[str, Any] = {}

        def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured["command"] = command
            captured.update(kwargs)
            response = {"ok": True, "toolResponse": {"rawV2": {"organic": [
                {"title": "Synthetic Company", "link": "https://source.example.test/page", "snippet": "Synthetic evidence."}
            ]}}}
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")

        class FakeBudgetController:
            def __init__(self) -> None:
                self.authorized = False
                self.recorded = False

            def authorize_request(self, authorization: RunAuthorization, request: DiscoveryInput) -> None:
                self.authorized = True

            def record_result(
                self,
                authorization: RunAuthorization,
                *,
                response: dict[str, Any] | None,
                error: DiscoveryError | None,
            ) -> None:
                self.recorded = True

        budget = FakeBudgetController()
        adapter = DeeplineCliAdapter(live_enabled=True, budget_controller=budget, runner=runner)
        with self.simulated_verified_runtime():
            result = adapter.discover(self.request, authorization=self.authorization())
        self.assertEqual(result.candidate_count, 0)
        self.assertEqual(len(result.review_items), 1)
        self.assertFalse(captured["shell"])
        self.assertIn("serper_google_search", captured["command"])
        self.assertIn("--maintenance", captured["command"])
        self.assertTrue(budget.authorized)
        self.assertTrue(budget.recorded)

    def test_auth_connection_timeout_and_malformed_json_are_structured(self) -> None:
        cases = [
            (subprocess.CompletedProcess([], 3, '{"ok":false,"statusCode":401}', ""), "authentication"),
            (subprocess.CompletedProcess([], 5, '{"ok":false,"error":{"message":"Network unavailable"}}', ""), "connection"),
            (subprocess.CompletedProcess([], 0, "not-json", ""), "malformed_json"),
        ]
        for completed, category in cases:
            with self.subTest(category=category):
                adapter = DeeplineCliAdapter(
                    live_enabled=True,
                    budget_controller=NoopBudgetController(),
                    runner=lambda *args, _item=completed, **kwargs: _item,
                )
                with self.simulated_verified_runtime(), self.assertRaises(DiscoveryError) as caught:
                    adapter.discover(self.request, authorization=self.authorization())
                self.assertEqual(caught.exception.category, category)

        def timeout_runner(*args: Any, **kwargs: Any) -> None:
            raise subprocess.TimeoutExpired(args[0], 1)

        adapter = DeeplineCliAdapter(live_enabled=True, budget_controller=NoopBudgetController(), runner=timeout_runner)
        with self.simulated_verified_runtime(), self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request, authorization=self.authorization())
        self.assertEqual(caught.exception.category, "timeout")

    def test_billable_search_has_no_automatic_retry(self) -> None:
        calls: list[list[str]] = []

        def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(command)
            return subprocess.CompletedProcess(command, 1, '{"ok":false,"statusCode":429}', "rate limit")

        adapter = DeeplineCliAdapter(live_enabled=True, budget_controller=NoopBudgetController(), runner=runner)
        with self.simulated_verified_runtime(), self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request, authorization=self.authorization())
        self.assertEqual(caught.exception.category, "rate_limit")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(len(calls), 1)

    def test_invalid_result_payload_is_recorded_as_error_not_empty_success(self) -> None:
        captured: dict[str, Any] = {}

        class RecordingController:
            def authorize_request(self, authorization: RunAuthorization, request: DiscoveryInput) -> None:
                return None

            def record_result(
                self,
                authorization: RunAuthorization,
                *,
                response: dict[str, Any] | None,
                error: DiscoveryError | None,
            ) -> None:
                captured["response"] = response
                captured["error"] = error

        response = {"ok": True, "status": "failed", "statusCode": 500, "toolResponse": {"rawV2": {}}}
        adapter = DeeplineCliAdapter(
            live_enabled=True,
            budget_controller=RecordingController(),
            runner=lambda command, **kwargs: subprocess.CompletedProcess(command, 0, json.dumps(response), ""),
        )
        with self.simulated_verified_runtime(), self.assertRaises(DiscoveryError) as caught:
            adapter.discover(self.request, authorization=self.authorization())
        self.assertEqual(caught.exception.category, "provider_error")
        self.assertEqual(captured["error"].category, "provider_error")


class NoopBudgetController:
    """Test-only fake; production adapters must inject a real controller."""

    def authorize_request(self, authorization: RunAuthorization, request: DiscoveryInput) -> None:
        return None

    def record_result(
        self,
        authorization: RunAuthorization,
        *,
        response: dict[str, Any] | None,
        error: DiscoveryError | None,
    ) -> None:
        return None


if __name__ == "__main__":
    unittest.main()
