"""Conservative coordinator foundation; it plans locally and never calls providers."""

from __future__ import annotations

import uuid
from pathlib import Path

from ..qualification.rules import load_rules
from .adapters import production_adapter_for
from .models import (
    ErrorCategory,
    ExecutionMode,
    ICPConfigurationReference,
    StageId,
    StageInput,
    StageOutcome,
    TargetGeography,
    WorkflowError,
    WorkflowRequest,
    WorkflowResult,
    WorkflowState,
)


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
STAGE_ORDER = (
    StageId.COMPANY_DISCOVERY,
    StageId.PROJECT_RESEARCH,
    StageId.ICP_QUALIFICATION,
    StageId.HUMAN_APPROVAL,
    StageId.CONTACT_DISCOVERY,
    StageId.EMAIL_ENRICHMENT,
    StageId.EMAIL_VERIFICATION,
    StageId.DATA_QUALITY,
    StageId.CSV_EXPORT,
)
STAGE_DEPENDENCIES = {
    StageId.COMPANY_DISCOVERY: (),
    StageId.PROJECT_RESEARCH: (StageId.COMPANY_DISCOVERY,),
    StageId.ICP_QUALIFICATION: (StageId.PROJECT_RESEARCH,),
    StageId.HUMAN_APPROVAL: (StageId.ICP_QUALIFICATION,),
    StageId.CONTACT_DISCOVERY: (StageId.HUMAN_APPROVAL,),
    StageId.EMAIL_ENRICHMENT: (StageId.CONTACT_DISCOVERY,),
    StageId.EMAIL_VERIFICATION: (StageId.EMAIL_ENRICHMENT,),
    StageId.DATA_QUALITY: (StageId.EMAIL_VERIFICATION,),
    StageId.CSV_EXPORT: (StageId.DATA_QUALITY,),
}
ALLOWED_TRANSITIONS = {
    WorkflowState.PENDING: frozenset({WorkflowState.PROCESSING, WorkflowState.NEEDS_REVIEW, WorkflowState.FAILED}),
    WorkflowState.PROCESSING: frozenset({WorkflowState.COMPLETED, WorkflowState.NEEDS_REVIEW, WorkflowState.FAILED}),
    WorkflowState.NEEDS_REVIEW: frozenset(),
    WorkflowState.FAILED: frozenset(),
    WorkflowState.COMPLETED: frozenset(),
}


def _stage_input(request: WorkflowRequest, workflow_id: str, stage_id: StageId) -> StageInput:
    if stage_id == StageId.COMPANY_DISCOVERY:
        payload = {
            "geography": request.geography.value,
            "industry": "Real estate development",
            "target_company_count": request.target_company_count,
            "project_types": list(request.project_types),
            "icp_config": request.icp_config.path,
        }
    else:
        previous = STAGE_ORDER[STAGE_ORDER.index(stage_id) - 1]
        payload = {"depends_on": previous.value, "company_id": None}
    return StageInput(workflow_id, stage_id, None, payload)


def _blocked_stage(stage_id: StageId, stage_input: StageInput, message: str) -> StageOutcome:
    error = WorkflowError(
        ErrorCategory.MISSING_STAGE_INPUT,
        "upstream_stage_not_completed",
        message,
        stage_id=stage_id,
    )
    return StageOutcome(stage_id, WorkflowState.PENDING, stage_input, errors=(error,), note=message)


def completed_stage_outcome(stage_input: StageInput, output) -> StageOutcome:
    """Build a Completed result only when the structural output contract is complete.

    This helper is not an authorization mechanism and does not persist or promote
    records. Production execution does not call it in this foundation.
    """
    from .models import StageOutput, output_contract_errors

    if not isinstance(output, StageOutput):
        problems = ("Output must be a StageOutput instance.",)
    else:
        problems = output_contract_errors(stage_input.stage_id, output)
    if problems:
        error = WorkflowError(
            ErrorCategory.CONTRACT_MISMATCH,
            "stage_output_contract_mismatch",
            "; ".join(problems),
            stage_id=stage_input.stage_id,
        )
        return StageOutcome(stage_input.stage_id, WorkflowState.FAILED, stage_input, errors=(error,))
    return StageOutcome(stage_input.stage_id, WorkflowState.COMPLETED, stage_input, output=output)


def transition_stage(
    current: StageOutcome,
    next_state: WorkflowState,
    *,
    output=None,
    errors=(),
) -> StageOutcome:
    """Apply the initial conservative state matrix; review/failure are terminal here."""
    if next_state not in ALLOWED_TRANSITIONS[current.state]:
        raise ValueError(f"Invalid stage transition: {current.state.value} -> {next_state.value}.")
    if next_state == WorkflowState.COMPLETED:
        return completed_stage_outcome(current.stage_input, output)
    return StageOutcome(current.stage_id, next_state, current.stage_input, output=output,
                        errors=tuple(errors), review=current.review, note=current.note)


class WorkflowCoordinator:
    """Build a non-persisting dry-run plan or report the first safe blocker.

    It accepts no adapters, fixtures, authenticators, approval flags, database
    paths, or provider clients. This deliberately narrow constructor prevents
    synthetic tests and caller-supplied authorization from entering production.
    """

    def run(self, request: WorkflowRequest) -> WorkflowResult:
        workflow_id = str(uuid.uuid4())
        try:
            rules_path = request.icp_config.resolve(REPOSITORY_ROOT)
            load_rules(rules_path)
        except (AttributeError, OSError, ValueError) as error:
            issue = WorkflowError(
                ErrorCategory.INVALID_REQUEST,
                "invalid_icp_configuration_reference",
                str(error),
            )
            return WorkflowResult(workflow_id, WorkflowState.FAILED, request, (), (issue,))

        inputs = tuple(_stage_input(request, workflow_id, stage_id) for stage_id in STAGE_ORDER)
        if request.execution_mode == ExecutionMode.SYNTHETIC_TEST:
            error = WorkflowError(
                ErrorCategory.INVALID_REQUEST,
                "synthetic_mode_not_available",
                "Synthetic execution is test-only and is not available through the production coordinator.",
            )
            return WorkflowResult(workflow_id, WorkflowState.FAILED, request, (), (error,))

        if request.execution_mode == ExecutionMode.OFFLINE_DRY_RUN:
            stages = tuple(
                StageOutcome(
                    stage_id=stage_id,
                    state=WorkflowState.PENDING,
                    stage_input=stage_input,
                    note="Dry run: stage not executed; no external calls or database writes were made.",
                )
                for stage_id, stage_input in zip(STAGE_ORDER, inputs, strict=True)
            )
            return WorkflowResult(workflow_id, WorkflowState.PENDING, request, stages)

        # Production adapter registry currently contains blocker-only adapters.
        # Stop at the first dependency boundary; never fall through as success.
        first = inputs[0]
        try:
            blocked = production_adapter_for(first).execute(first)
        except Exception as error:
            issue = WorkflowError(
                ErrorCategory.INTERNAL_ERROR,
                "stage_adapter_unexpected_error",
                f"Stage adapter failed: {type(error).__name__}: {error}",
                stage_id=StageId.COMPANY_DISCOVERY,
            )
            failed = StageOutcome(
                StageId.COMPANY_DISCOVERY,
                WorkflowState.FAILED,
                first,
                errors=(issue,),
            )
            stages = [failed]
            stages.extend(
                _blocked_stage(stage_id, stage_input,
                               "Not started because the discovery adapter failed.")
                for stage_id, stage_input in zip(STAGE_ORDER[1:], inputs[1:], strict=True)
            )
            return WorkflowResult(workflow_id, WorkflowState.FAILED, request, tuple(stages), (issue,))
        stages = [blocked]
        stages.extend(
            _blocked_stage(
                stage_id,
                stage_input,
                f"Not started because upstream stage {blocked.stage_id.value} did not complete.",
            )
            for stage_id, stage_input in zip(STAGE_ORDER[1:], inputs[1:], strict=True)
        )
        return WorkflowResult(workflow_id, WorkflowState.NEEDS_REVIEW, request, tuple(stages), blocked.errors)


def make_workflow_request(
    *,
    geography: str = "United States",
    target_company_count: int,
    icp_config: str = "config/qualification-rules.json",
    execution_mode: ExecutionMode = ExecutionMode.OFFLINE_DRY_RUN,
    project_types: tuple[str, ...] = (),
) -> WorkflowRequest:
    return WorkflowRequest(
        geography=TargetGeography(geography),
        target_company_count=target_company_count,
        icp_config=ICPConfigurationReference(icp_config),
        execution_mode=execution_mode,
        project_types=project_types,
    )
