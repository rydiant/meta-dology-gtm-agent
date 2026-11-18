-- Workflow-level orchestration checkpoints. Existing workflow_runs and
-- company-scoped workflow_steps remain intact for backwards compatibility.
CREATE TABLE IF NOT EXISTS workflow_orchestration (
    workflow_run_id TEXT PRIMARY KEY
        REFERENCES workflow_runs(id) ON DELETE RESTRICT,
    request_json TEXT NOT NULL CHECK (
        json_valid(request_json) AND json_type(request_json) = 'object'
    ),
    rules_config_path TEXT NOT NULL CHECK (length(trim(rules_config_path)) > 0),
    rules_fingerprint TEXT NOT NULL CHECK (length(rules_fingerprint) = 64),
    plan_fingerprint TEXT NOT NULL CHECK (length(plan_fingerprint) = 64),
    execution_mode TEXT NOT NULL CHECK (execution_mode = 'offline_dry_run'),
    idempotency_key TEXT UNIQUE,
    cancellation_requested INTEGER NOT NULL DEFAULT 0 CHECK (
        cancellation_requested IN (0, 1)
    ),
    cancellation_requested_at TEXT,
    resume_attempts INTEGER NOT NULL DEFAULT 0 CHECK (resume_attempts >= 0),
    last_resume_at TEXT,
    error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (cancellation_requested = 0 AND cancellation_requested_at IS NULL)
        OR (cancellation_requested = 1 AND cancellation_requested_at IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS workflow_stage_checkpoints (
    workflow_run_id TEXT NOT NULL
        REFERENCES workflow_orchestration(workflow_run_id) ON DELETE RESTRICT,
    stage_id TEXT NOT NULL CHECK (stage_id IN (
        'company_discovery', 'project_research', 'icp_qualification',
        'human_approval', 'contact_discovery', 'email_enrichment',
        'email_verification', 'data_quality', 'csv_export'
    )),
    stage_order INTEGER NOT NULL CHECK (stage_order BETWEEN 0 AND 8),
    stage_status TEXT NOT NULL DEFAULT 'Pending' CHECK (
        stage_status IN ('Pending', 'Processing', 'Completed', 'Needs Review', 'Failed')
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    started_at TEXT,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    checkpoint_json TEXT NOT NULL DEFAULT '{}' CHECK (
        json_valid(checkpoint_json) AND json_type(checkpoint_json) = 'object'
    ),
    error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
    PRIMARY KEY (workflow_run_id, stage_id),
    UNIQUE (workflow_run_id, stage_order),
    CHECK (
        (stage_status = 'Completed' AND completed_at IS NOT NULL)
        OR (stage_status <> 'Completed' AND completed_at IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_orchestration_cancel_resume
    ON workflow_orchestration(cancellation_requested, updated_at);
CREATE INDEX IF NOT EXISTS idx_stage_checkpoints_status
    ON workflow_stage_checkpoints(workflow_run_id, stage_status, stage_order);

-- The legacy repository step API is company-scoped and unaware of the new
-- workflow-level cancellation/checkpoint records. Do not let it manage these runs.
CREATE TRIGGER IF NOT EXISTS workflow_legacy_step_insert_guard
BEFORE INSERT ON workflow_steps
WHEN EXISTS (
    SELECT 1 FROM workflow_orchestration o
    JOIN workflow_runs r ON r.id = o.workflow_run_id
    WHERE o.workflow_run_id = NEW.workflow_run_id
      AND r.workflow_name = 'gtm_orchestrator'
)
BEGIN
    SELECT RAISE(ABORT, 'orchestrator stages must use workflow_stage_checkpoints');
END;

CREATE TRIGGER IF NOT EXISTS workflow_legacy_step_update_guard
BEFORE UPDATE ON workflow_steps
WHEN EXISTS (
    SELECT 1 FROM workflow_orchestration o
    JOIN workflow_runs r ON r.id = o.workflow_run_id
    WHERE o.workflow_run_id = OLD.workflow_run_id
      AND r.workflow_name = 'gtm_orchestrator'
)
BEGIN
    SELECT RAISE(ABORT, 'orchestrator stages must use workflow_stage_checkpoints');
END;

CREATE TRIGGER IF NOT EXISTS workflow_orchestration_parent_guard
BEFORE INSERT ON workflow_orchestration
WHEN NOT EXISTS (
    SELECT 1 FROM workflow_runs r
    WHERE r.id = NEW.workflow_run_id
      AND r.workflow_name = 'gtm_orchestrator'
      AND r.company_id IS NULL
      AND r.workflow_status = 'Pending'
      AND r.completed_at IS NULL
)
BEGIN
    SELECT RAISE(ABORT, 'orchestration requires a new pending workflow-level run');
END;

-- No trusted stage executor is connected in Phase 10.3. Prevent persisted
-- completion claims until a later reviewed implementation replaces this guard.
CREATE TRIGGER IF NOT EXISTS workflow_stage_completion_disabled_insert
BEFORE INSERT ON workflow_stage_checkpoints
WHEN NEW.stage_status = 'Completed'
BEGIN
    SELECT RAISE(ABORT, 'workflow stage completion is disabled');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_completion_disabled_update
BEFORE UPDATE OF stage_status ON workflow_stage_checkpoints
WHEN NEW.stage_status = 'Completed'
BEGIN
    SELECT RAISE(ABORT, 'workflow stage completion is disabled');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_initial_state_pending
BEFORE INSERT ON workflow_stage_checkpoints
WHEN NEW.stage_status <> 'Pending'
BEGIN
    SELECT RAISE(ABORT, 'new workflow stages must start Pending');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_transition_guard
BEFORE UPDATE OF stage_status ON workflow_stage_checkpoints
WHEN OLD.stage_status <> NEW.stage_status
 AND NOT (
    (OLD.stage_status = 'Pending' AND NEW.stage_status IN ('Processing', 'Needs Review', 'Failed'))
    OR (OLD.stage_status = 'Processing' AND NEW.stage_status IN ('Needs Review', 'Failed', 'Completed'))
 )
BEGIN
    SELECT RAISE(ABORT, 'invalid workflow stage state transition');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_claim_after_stop_guard
BEFORE UPDATE OF stage_status ON workflow_stage_checkpoints
WHEN NEW.stage_status = 'Processing'
 AND EXISTS (
    SELECT 1 FROM workflow_orchestration o
    WHERE o.workflow_run_id = NEW.workflow_run_id
      AND o.cancellation_requested = 1
 )
BEGIN
    SELECT RAISE(ABORT, 'cancelled workflow cannot claim a new stage');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_identity_immutable
BEFORE UPDATE OF workflow_run_id, stage_id, stage_order ON workflow_stage_checkpoints
BEGIN
    SELECT RAISE(ABORT, 'workflow stage identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_no_delete
BEFORE DELETE ON workflow_stage_checkpoints
BEGIN
    SELECT RAISE(ABORT, 'workflow stage checkpoints cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS workflow_orchestration_request_immutable
BEFORE UPDATE OF request_json, rules_config_path, rules_fingerprint, plan_fingerprint,
                 execution_mode, idempotency_key ON workflow_orchestration
BEGIN
    SELECT RAISE(ABORT, 'workflow request and fingerprints are immutable');
END;

CREATE TRIGGER IF NOT EXISTS workflow_orchestration_no_delete
BEFORE DELETE ON workflow_orchestration
BEGIN
    SELECT RAISE(ABORT, 'workflow orchestration history cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS workflow_orchestration_cancel_monotonic
BEFORE UPDATE OF cancellation_requested ON workflow_orchestration
WHEN OLD.cancellation_requested = 1 AND NEW.cancellation_requested = 0
BEGIN
    SELECT RAISE(ABORT, 'workflow cancellation cannot be cleared');
END;

CREATE TRIGGER IF NOT EXISTS workflow_run_completion_disabled
BEFORE UPDATE OF workflow_status ON workflow_runs
WHEN NEW.workflow_status = 'Completed'
 AND EXISTS (
    SELECT 1 FROM workflow_orchestration
    WHERE workflow_run_id = OLD.id
 )
BEGIN
    SELECT RAISE(ABORT, 'workflow completion is disabled without a trusted executor');
END;

CREATE TRIGGER IF NOT EXISTS workflow_run_completion_disabled_insert
BEFORE INSERT ON workflow_runs
WHEN NEW.workflow_name = 'gtm_orchestrator'
 AND NEW.workflow_status = 'Completed'
BEGIN
    SELECT RAISE(ABORT, 'workflow completion is disabled without a trusted executor');
END;

CREATE TRIGGER IF NOT EXISTS workflow_run_identity_immutable
BEFORE UPDATE OF workflow_name, company_id ON workflow_runs
WHEN EXISTS (
    SELECT 1 FROM workflow_orchestration
    WHERE workflow_run_id = OLD.id
)
BEGIN
    SELECT RAISE(ABORT, 'workflow run identity is immutable');
END;
