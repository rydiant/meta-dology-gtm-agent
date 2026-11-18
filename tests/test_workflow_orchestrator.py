"""Offline tests for the fail-closed workflow foundation."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.workflow import (
    ErrorCategory,
    ExecutionMode,
    ICPConfigurationReference,
    StageId,
    StageInput,
    StageOutcome,
    StageOutput,
    TargetGeography,
    WorkflowCoordinator,
    WorkflowError,
    WorkflowRequest,
    WorkflowState,
    ALLOWED_TRANSITIONS,
    output_contract_errors,
    transition_stage,
)
from gtm_engine.workflow.adapters import ProductionStageAdapter
from gtm_engine.workflow.cli import main
from gtm_engine.workflow.coordinator import (
    STAGE_DEPENDENCIES,
    STAGE_ORDER,
    completed_stage_outcome,
    make_workflow_request,
)


class WorkflowContractTests(unittest.TestCase):
    def test_geography_accepts_us_alias_and_all_states_without_preference(self):
        self.assertEqual(TargetGeography("US").value, "United States")
        self.assertEqual(TargetGeography("tx").value, "Texas")
        self.assertEqual(TargetGeography("Florida").value, "Florida")
        self.assertEqual(TargetGeography("pacific northwest").value, "Pacific Northwest")

    def test_geography_rejects_non_us_and_empty_values(self):
        for value in ("", "Canada", "North America", "PR"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                TargetGeography(value)

    def test_target_count_must_be_positive_integer_not_boolean(self):
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                WorkflowRequest(TargetGeography(), value)

    def test_request_has_no_caller_authorization_fields(self):
        fields = WorkflowRequest.__dataclass_fields__
        self.assertNotIn("authorized", fields)
        self.assertNotIn("reviewed", fields)
        self.assertNotIn("reviewer_id", fields)
        self.assertNotIn("approval", fields)

    def test_icp_reference_must_resolve_inside_config_directory(self):
        root = Path(__file__).resolve().parents[1]
        self.assertTrue(ICPConfigurationReference().resolve(root).is_file())
        with self.assertRaises(ValueError):
            ICPConfigurationReference("../docs/business-context.md").resolve(root)

    def test_stage_order_and_dependencies_are_explicit_and_linear(self):
        self.assertEqual(len(STAGE_ORDER), 9)
        self.assertEqual(STAGE_ORDER[0], StageId.COMPANY_DISCOVERY)
        self.assertEqual(STAGE_ORDER[-1], StageId.CSV_EXPORT)
        for index, stage in enumerate(STAGE_ORDER[1:], start=1):
            self.assertEqual(STAGE_DEPENDENCIES[stage], (STAGE_ORDER[index - 1],))

    def test_state_transition_matrix_keeps_terminal_states_closed(self):
        stage_input = StageInput("workflow-test", StageId.COMPANY_DISCOVERY, None, {})
        pending = StageOutcome(StageId.COMPANY_DISCOVERY, WorkflowState.PENDING, stage_input)
        processing = transition_stage(pending, WorkflowState.PROCESSING)
        self.assertEqual(processing.state, WorkflowState.PROCESSING)
        review = transition_stage(processing, WorkflowState.NEEDS_REVIEW)
        self.assertEqual(review.state, WorkflowState.NEEDS_REVIEW)
        with self.assertRaises(ValueError):
            transition_stage(review, WorkflowState.COMPLETED)
        with self.assertRaises(ValueError):
            transition_stage(pending, WorkflowState.COMPLETED)
        self.assertFalse(ALLOWED_TRANSITIONS[WorkflowState.COMPLETED])

    def test_discovery_stage_is_workflow_scoped_and_rejects_company_id(self):
        stage_input = StageInput("workflow-test", StageId.COMPANY_DISCOVERY, None, {})
        self.assertIsNone(stage_input.company_id)
        with self.assertRaises(ValueError):
            StageInput("workflow-test", StageId.COMPANY_DISCOVERY, "invented-company-id", {})

    def test_stage_handoff_keeps_company_id_null_until_discovery_persists_real_company(self):
        request = make_workflow_request(geography="US", target_company_count=5)
        result = WorkflowCoordinator().run(request)
        self.assertIsNone(result.stages[0].stage_input.company_id)
        self.assertIsNone(result.stages[1].stage_input.company_id)
        self.assertEqual(result.stages[1].stage_input.payload["depends_on"], "company_discovery")

    def test_dry_run_returns_ordered_pending_plan_without_fabricated_outputs(self):
        result = WorkflowCoordinator().run(make_workflow_request(target_company_count=5))
        self.assertEqual(result.state, WorkflowState.PENDING)
        self.assertFalse(result.persisted)
        self.assertEqual(tuple(stage.stage_id for stage in result.stages), STAGE_ORDER)
        self.assertTrue(all(stage.state == WorkflowState.PENDING for stage in result.stages))
        self.assertTrue(all(stage.output is None for stage in result.stages))
        self.assertTrue(all("not executed" in stage.note for stage in result.stages))

    def test_dry_run_never_opens_database_or_provider_subprocess(self):
        with patch("sqlite3.connect", side_effect=AssertionError("unexpected DB connection")), \
             patch("subprocess.run", side_effect=AssertionError("unexpected provider process")):
            result = WorkflowCoordinator().run(make_workflow_request(target_company_count=2))
        self.assertEqual(result.state, WorkflowState.PENDING)

    def test_production_mode_stops_at_discovery_and_does_not_mark_workflow_complete(self):
        request = make_workflow_request(target_company_count=5, execution_mode=ExecutionMode.PRODUCTION)
        result = WorkflowCoordinator().run(request)
        self.assertEqual(result.state, WorkflowState.NEEDS_REVIEW)
        self.assertEqual(result.stages[0].state, WorkflowState.NEEDS_REVIEW)
        self.assertEqual(result.stages[0].errors[0].category, ErrorCategory.PROVIDER_UNAVAILABLE)
        self.assertTrue(all(item.state == WorkflowState.PENDING for item in result.stages[1:]))

    def test_unexpected_adapter_errors_are_structured_sanitized_and_stop_workflow(self):
        request = make_workflow_request(target_company_count=3, execution_mode=ExecutionMode.PRODUCTION)
        with patch("gtm_engine.workflow.coordinator.production_adapter_for",
                   side_effect=RuntimeError("token=secret-value")):
            result = WorkflowCoordinator().run(request)
        self.assertEqual(result.state, WorkflowState.FAILED)
        self.assertEqual(result.errors[0].category, ErrorCategory.INTERNAL_ERROR)
        self.assertNotIn("secret-value", result.errors[0].message)
        self.assertTrue(all(item.state == WorkflowState.PENDING for item in result.stages[1:]))

    def test_blocker_adapters_keep_qualification_and_contact_stages_closed(self):
        expected = {
            StageId.HUMAN_APPROVAL: ErrorCategory.UNAUTHORIZED_STAGE,
            StageId.CONTACT_DISCOVERY: ErrorCategory.UNAUTHORIZED_STAGE,
            StageId.EMAIL_ENRICHMENT: ErrorCategory.UNAUTHORIZED_STAGE,
            StageId.EMAIL_VERIFICATION: ErrorCategory.UNAUTHORIZED_STAGE,
            StageId.CSV_EXPORT: ErrorCategory.UNAUTHORIZED_STAGE,
            StageId.PROJECT_RESEARCH: ErrorCategory.PROVIDER_UNAVAILABLE,
            StageId.ICP_QUALIFICATION: ErrorCategory.MISSING_STAGE_INPUT,
            StageId.DATA_QUALITY: ErrorCategory.MISSING_STAGE_INPUT,
        }
        for stage_id, category in expected.items():
            stage_input = StageInput("workflow-test", stage_id, None, {})
            outcome = ProductionStageAdapter().execute(stage_input)
            with self.subTest(stage=stage_id):
                self.assertEqual(outcome.state, WorkflowState.NEEDS_REVIEW)
                self.assertEqual(outcome.errors[0].category, category)
                self.assertIsNone(outcome.output)

    def test_synthetic_test_mode_is_rejected_by_production_coordinator(self):
        request = make_workflow_request(target_company_count=1, execution_mode=ExecutionMode.SYNTHETIC_TEST)
        result = WorkflowCoordinator().run(request)
        self.assertEqual(result.state, WorkflowState.FAILED)
        self.assertEqual(result.errors[0].code, "synthetic_mode_not_available")

    def test_completed_stage_requires_persisted_ids_evidence_fingerprint_and_stage_fields(self):
        stage_input = StageInput("workflow-test", StageId.COMPANY_DISCOVERY, None, {})
        self.assertTrue(output_contract_errors(StageId.COMPANY_DISCOVERY, None))
        incomplete = StageOutput(StageId.COMPANY_DISCOVERY, (), (), None, {})
        outcome = completed_stage_outcome(stage_input, incomplete)
        self.assertEqual(outcome.state, WorkflowState.FAILED)
        self.assertEqual(outcome.errors[0].category, ErrorCategory.CONTRACT_MISMATCH)
        with self.assertRaises(ValueError):
            StageOutcome(StageId.COMPANY_DISCOVERY, WorkflowState.COMPLETED, stage_input)
        valid = StageOutput(
            StageId.COMPANY_DISCOVERY,
            ("synthetic-company-record",),
            ("synthetic-evidence-record",),
            "a" * 64,
            {"persisted_company_ids": ["synthetic-company-record"]},
        )
        self.assertEqual(output_contract_errors(StageId.COMPANY_DISCOVERY, valid), ())
        self.assertEqual(completed_stage_outcome(stage_input, valid).state, WorkflowState.COMPLETED)

    def test_completed_workflow_requires_every_stage_completed(self):
        result = WorkflowCoordinator().run(make_workflow_request(target_company_count=1))
        with self.assertRaises(ValueError):
            type(result)(result.workflow_id, WorkflowState.COMPLETED, result.request, result.stages)

    def test_error_messages_redact_credentials_urls_and_emails(self):
        error = WorkflowError(
            ErrorCategory.INTERNAL_ERROR,
            "provider_failure",
            "Bearer abc token=xyz https://user:password@example.test/path?key=private person@example.test",
        )
        self.assertNotIn("abc", error.message)
        self.assertNotIn("xyz", error.message)
        self.assertNotIn("user:password", error.message)
        self.assertNotIn("key=private", error.message)
        self.assertNotIn("person@example.test", error.message)


class WorkflowCliTests(unittest.TestCase):
    def test_top_level_help(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("offline dry-run", output.getvalue())

    def test_run_help(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            main(["run", "--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("--target-count", output.getvalue())
        self.assertIn("--icp-config", output.getvalue())
        self.assertIn("US region", output.getvalue())

    def test_dry_run_command_emits_nine_stage_plan(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["run", "--geography", "US", "--target-count", "5", "--dry-run"])
        data = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(data["state"], "Pending")
        self.assertFalse(data["persisted"])
        self.assertEqual(len(data["stages"]), 9)
        self.assertIsNone(data["stages"][0]["company_id"])

    def test_cli_rejects_missing_dry_run_without_execution(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["run", "--target-count", "5"])
        data = json.loads(output.getvalue())
        self.assertEqual(code, 3)
        self.assertEqual(data["errors"][0]["code"], "production_execution_disabled")

    def test_cli_structures_invalid_count_and_geography_errors(self):
        for argv in (["run", "--target-count", "0", "--dry-run"],
                     ["run", "--geography", "Canada", "--target-count", "5", "--dry-run"]):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(argv)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["errors"][0]["category"], "invalid_request")

    def test_cli_rejects_configuration_reference_outside_config(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["run", "--target-count", "2", "--icp-config", "../docs/business-context.md", "--dry-run"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(output.getvalue())["errors"][0]["category"], "invalid_request")


if __name__ == "__main__":
    unittest.main()
