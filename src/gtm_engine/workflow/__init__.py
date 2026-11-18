"""Main GTM workflow contracts and fail-closed coordinator foundation."""

from .coordinator import (
    ALLOWED_TRANSITIONS,
    STAGE_DEPENDENCIES,
    STAGE_ORDER,
    WorkflowCoordinator,
    make_workflow_request,
    transition_stage,
)
from .models import (
    ErrorCategory,
    ExecutionMode,
    ICPConfigurationReference,
    ReviewRequiredResult,
    StageId,
    StageInput,
    StageOutcome,
    StageOutput,
    TargetGeography,
    WorkflowError,
    WorkflowRequest,
    WorkflowResult,
    WorkflowState,
    output_contract_errors,
)
from .persistence import (
    WorkflowPersistenceError,
    get_workflow_status,
    persist_workflow_plan,
    request_workflow_stop,
    resume_workflow,
    save_safe_checkpoint,
)
from .execution import execute_workflow_stage

__all__ = [
    "ErrorCategory", "ExecutionMode", "ICPConfigurationReference", "ReviewRequiredResult",
    "StageId", "StageInput", "StageOutcome", "StageOutput", "TargetGeography",
    "WorkflowCoordinator", "WorkflowError", "WorkflowRequest", "WorkflowResult", "WorkflowState",
    "STAGE_DEPENDENCIES", "STAGE_ORDER", "make_workflow_request", "output_contract_errors",
    "ALLOWED_TRANSITIONS", "transition_stage",
    "WorkflowPersistenceError", "persist_workflow_plan", "get_workflow_status",
    "save_safe_checkpoint", "resume_workflow", "request_workflow_stop",
    "execute_workflow_stage",
]
