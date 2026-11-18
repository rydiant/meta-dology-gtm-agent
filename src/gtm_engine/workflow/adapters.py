"""Safe stage adapter boundary for the initial orchestrator foundation.

This module intentionally returns blockers instead of inventing results. It
does not instantiate provider registries, fixtures, or external clients.
"""

from __future__ import annotations

from typing import Protocol

from .models import (
    ErrorCategory,
    ReviewRequiredResult,
    StageInput,
    StageOutcome,
    WorkflowError,
    WorkflowState,
)


class StageAdapter(Protocol):
    def execute(self, stage_input: StageInput) -> StageOutcome: ...


_BLOCKERS: dict[str, tuple[ErrorCategory, str, str]] = {
    "company_discovery": (
        ErrorCategory.PROVIDER_UNAVAILABLE,
        "discovery_provider_disabled",
        "Company discovery provider execution is disabled; no request was made.",
    ),
    "project_research": (
        ErrorCategory.PROVIDER_UNAVAILABLE,
        "project_research_provider_unavailable",
        "No enabled project-research provider is configured.",
    ),
    "icp_qualification": (
        ErrorCategory.MISSING_STAGE_INPUT,
        "company_evidence_not_available",
        "Qualification requires a persisted company, project, and source-evidence snapshot.",
    ),
    "human_approval": (
        ErrorCategory.UNAUTHORIZED_STAGE,
        "reviewer_authorization_unavailable",
        "No trusted production reviewer identity or approval interface is configured.",
    ),
    "contact_discovery": (
        ErrorCategory.UNAUTHORIZED_STAGE,
        "contact_eligibility_denied",
        "The production Contact Discovery eligibility gate denies advancement.",
    ),
    "email_enrichment": (
        ErrorCategory.UNAUTHORIZED_STAGE,
        "enrichment_authorization_denied",
        "Production email enrichment authorization is deny-all.",
    ),
    "email_verification": (
        ErrorCategory.UNAUTHORIZED_STAGE,
        "verification_authorization_denied",
        "Production email verification authorization is deny-all and no live adapter is enabled.",
    ),
    "data_quality": (
        ErrorCategory.MISSING_STAGE_INPUT,
        "saved_records_not_available",
        "Data QA requires saved company, project, contact, evidence, and decision records.",
    ),
    "csv_export": (
        ErrorCategory.UNAUTHORIZED_STAGE,
        "export_ready_records_unavailable",
        "No records currently satisfy production export authorization.",
    ),
}


class ProductionStageAdapter:
    """A non-provider adapter that reports the current production blocker."""

    def execute(self, stage_input: StageInput) -> StageOutcome:
        category, code, message = _BLOCKERS[stage_input.stage_id.value]
        error = WorkflowError(category, code, message, stage_id=stage_input.stage_id)
        review = ReviewRequiredResult(stage_input.stage_id, code, message)
        return StageOutcome(
            stage_id=stage_input.stage_id,
            state=WorkflowState.NEEDS_REVIEW,
            stage_input=stage_input,
            errors=(error,),
            review=review,
        )


def production_adapter_for(stage_input: StageInput) -> StageAdapter:
    """Return a blocker-only adapter; intentionally no public injection point."""
    return ProductionStageAdapter()
