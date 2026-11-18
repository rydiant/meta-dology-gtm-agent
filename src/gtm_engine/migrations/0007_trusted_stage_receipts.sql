-- Trusted service-result receipts for offline execution of the first three stages.
-- Overall workflow completion remains disabled at the human-approval boundary.
CREATE TABLE IF NOT EXISTS workflow_stage_execution_receipts (
    workflow_run_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    outcome_status TEXT NOT NULL CHECK (outcome_status IN ('Completed', 'Needs Review')),
    service_name TEXT NOT NULL CHECK (service_name IN (
        'company_discovery_pilot', 'project_research', 'provisional_icp_qualification'
    )),
    outcome_json TEXT NOT NULL CHECK (
        json_valid(outcome_json) AND json_type(outcome_json) = 'object'
    ),
    record_ids_json TEXT NOT NULL CHECK (
        json_valid(record_ids_json) AND json_type(record_ids_json) = 'array'
    ),
    evidence_ids_json TEXT NOT NULL CHECK (
        json_valid(evidence_ids_json) AND json_type(evidence_ids_json) = 'array'
    ),
    snapshot_company_ids_json TEXT NOT NULL CHECK (
        json_valid(snapshot_company_ids_json) AND json_type(snapshot_company_ids_json) = 'array'
    ),
    snapshot_project_ids_json TEXT NOT NULL CHECK (
        json_valid(snapshot_project_ids_json) AND json_type(snapshot_project_ids_json) = 'array'
    ),
    snapshot_evidence_ids_json TEXT NOT NULL CHECK (
        json_valid(snapshot_evidence_ids_json) AND json_type(snapshot_evidence_ids_json) = 'array'
    ),
    snapshot_fingerprint TEXT NOT NULL CHECK (length(snapshot_fingerprint) = 64),
    created_at TEXT NOT NULL,
    PRIMARY KEY (workflow_run_id, stage_id),
    FOREIGN KEY (workflow_run_id, stage_id)
        REFERENCES workflow_stage_checkpoints(workflow_run_id, stage_id) ON DELETE RESTRICT
);

DROP TRIGGER IF EXISTS workflow_stage_completion_disabled_insert;
DROP TRIGGER IF EXISTS workflow_stage_completion_disabled_update;

CREATE TRIGGER IF NOT EXISTS workflow_stage_receipt_insert_guard
BEFORE INSERT ON workflow_stage_execution_receipts
WHEN NOT EXISTS (
    SELECT 1 FROM workflow_stage_checkpoints s
    JOIN workflow_orchestration o ON o.workflow_run_id = s.workflow_run_id
    WHERE s.workflow_run_id = NEW.workflow_run_id
      AND s.stage_id = NEW.stage_id
      AND s.stage_status = 'Processing'
      AND o.cancellation_requested = 0
      AND ((NEW.stage_id = 'company_discovery' AND NEW.service_name = 'company_discovery_pilot')
        OR (NEW.stage_id = 'project_research' AND NEW.service_name = 'project_research')
        OR (NEW.stage_id = 'icp_qualification' AND NEW.service_name = 'provisional_icp_qualification'))
)
BEGIN
    SELECT RAISE(ABORT, 'stage receipt requires a claimed, uncancelled supported service stage');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_receipt_no_update
BEFORE UPDATE ON workflow_stage_execution_receipts
BEGIN
    SELECT RAISE(ABORT, 'stage execution receipts are immutable');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_receipt_no_delete
BEFORE DELETE ON workflow_stage_execution_receipts
BEGIN
    SELECT RAISE(ABORT, 'stage execution receipts cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS workflow_stage_completion_receipt_guard
BEFORE UPDATE OF stage_status ON workflow_stage_checkpoints
WHEN NEW.stage_status = 'Completed'
 AND NOT EXISTS (
    SELECT 1 FROM workflow_stage_execution_receipts r
    WHERE r.workflow_run_id = NEW.workflow_run_id
      AND r.stage_id = NEW.stage_id
      AND r.outcome_status = 'Completed'
      AND r.snapshot_fingerprint = json_extract(NEW.checkpoint_json, '$.snapshot_fingerprint')
 )
BEGIN
    SELECT RAISE(ABORT, 'Completed stage requires a matching service execution receipt');
END;

-- Only the worker connection registers this function, bound to its one actual service result.
-- Ordinary repository connections have no receipt writer. This is not authentication
-- against someone with arbitrary Python execution or control of the SQLite file.
CREATE TRIGGER workflow_stage_receipt_writer
BEFORE INSERT ON workflow_stage_execution_receipts
WHEN gtm_receipt_matches(
    NEW.workflow_run_id, NEW.stage_id, NEW.outcome_status, NEW.service_name, NEW.outcome_json,
    NEW.record_ids_json, NEW.evidence_ids_json, NEW.snapshot_company_ids_json,
    NEW.snapshot_project_ids_json, NEW.snapshot_evidence_ids_json, NEW.snapshot_fingerprint, NEW.created_at
) IS NOT 1
BEGIN
    SELECT RAISE(ABORT, 'receipt does not match executing service');
END;

-- REPLACE deletes conflicting rows without firing delete triggers on default SQLite connections.
CREATE TRIGGER workflow_stage_existing_insert_guard
BEFORE INSERT ON workflow_stage_checkpoints
WHEN EXISTS (SELECT 1 FROM workflow_stage_checkpoints WHERE workflow_run_id=NEW.workflow_run_id
             AND (stage_id=NEW.stage_id OR stage_order=NEW.stage_order))
BEGIN
    SELECT RAISE(ABORT, 'existing stage cannot be replaced');
END;

CREATE TRIGGER workflow_existing_control_insert_guard
BEFORE INSERT ON workflow_orchestration
WHEN EXISTS (SELECT 1 FROM workflow_orchestration WHERE workflow_run_id=NEW.workflow_run_id
             OR idempotency_key=NEW.idempotency_key)
BEGIN
    SELECT RAISE(ABORT, 'existing orchestration cannot be replaced');
END;

CREATE TRIGGER workflow_existing_run_insert_guard
BEFORE INSERT ON workflow_runs
WHEN EXISTS (SELECT 1 FROM workflow_orchestration WHERE workflow_run_id=NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'existing orchestrator run cannot be replaced');
END;

CREATE TRIGGER workflow_final_checkpoint_immutable
BEFORE UPDATE ON workflow_stage_checkpoints
WHEN OLD.stage_status IN ('Completed','Needs Review') AND EXISTS (
    SELECT 1 FROM workflow_stage_execution_receipts
    WHERE workflow_run_id=OLD.workflow_run_id AND stage_id=OLD.stage_id
)
BEGIN
    SELECT RAISE(ABORT, 'finalized checkpoint is immutable');
END;

CREATE TRIGGER workflow_legacy_step_destination_guard
BEFORE UPDATE OF workflow_run_id ON workflow_steps
WHEN EXISTS (SELECT 1 FROM workflow_orchestration WHERE workflow_run_id=NEW.workflow_run_id)
BEGIN
    SELECT RAISE(ABORT, 'legacy step cannot enter an orchestrated workflow');
END;
