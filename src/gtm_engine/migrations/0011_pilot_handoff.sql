CREATE TABLE pilot_handoffs (
    id TEXT PRIMARY KEY NOT NULL,
    workflow_run_id TEXT NOT NULL REFERENCES workflow_orchestration(workflow_run_id) ON DELETE RESTRICT,
    company_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    binding_fingerprint TEXT NOT NULL CHECK (length(binding_fingerprint) = 64),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'Authorized', 'Claimed', 'Dispatching', 'Completed', 'Blocked', 'Revoked', 'Requires Reconciliation'
    )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count IN (0, 1)),
    claimant TEXT,
    claim_token_hash TEXT CHECK (length(claim_token_hash) = 64),
    claimed_at TEXT,
    dispatch_started_at TEXT,
    completed_at TEXT,
    reason TEXT,
    result_json TEXT CHECK (json_valid(result_json) AND json_type(result_json) = 'object'),
    UNIQUE (workflow_run_id, company_id),
    UNIQUE (id, company_id),
    FOREIGN KEY (approval_id, company_id) REFERENCES pilot_review_events(id, company_id) ON DELETE RESTRICT,
    CHECK ((attempt_count = 1) = (claimant IS NOT NULL)),
    CHECK ((attempt_count = 1) = (claim_token_hash IS NOT NULL)),
    CHECK ((attempt_count = 1) = (claimed_at IS NOT NULL)),
    CHECK (dispatch_started_at IS NULL OR (claimed_at IS NOT NULL AND dispatch_started_at >= claimed_at)),
    CHECK ((status = 'Completed') = (completed_at IS NOT NULL)),
    CHECK ((status = 'Completed') = (result_json IS NOT NULL)),
    CHECK ((status IN ('Blocked', 'Revoked', 'Requires Reconciliation')) = (reason IS NOT NULL))
);

CREATE UNIQUE INDEX pilot_handoff_one_unsettled_company ON pilot_handoffs(company_id)
    WHERE status IN ('Claimed', 'Dispatching', 'Requires Reconciliation');

CREATE TABLE pilot_handoff_contacts (
    handoff_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    PRIMARY KEY (handoff_id, contact_id),
    UNIQUE (contact_id),
    FOREIGN KEY (handoff_id, company_id) REFERENCES pilot_handoffs(id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT
);

CREATE TRIGGER pilot_handoff_insert_guard BEFORE INSERT ON pilot_handoffs
WHEN pilot_handoff_writer() <> 1
OR NEW.status <> 'Authorized' OR NEW.attempt_count <> 0 OR NEW.dispatch_started_at IS NOT NULL
OR EXISTS (SELECT 1 FROM pilot_handoffs
           WHERE id=NEW.id OR (workflow_run_id=NEW.workflow_run_id AND company_id=NEW.company_id))
OR NOT EXISTS (
    SELECT 1 FROM pilot_review_events AS decision
    JOIN pilot_review_requests AS request ON request.id=decision.request_id AND request.company_id=decision.company_id
    WHERE decision.id=NEW.approval_id AND decision.company_id=NEW.company_id
      AND decision.decision='Approved' AND request.workflow_run_id=NEW.workflow_run_id
)
BEGIN
    SELECT RAISE(ABORT, 'invalid pilot handoff scope or creation');
END;

CREATE TRIGGER pilot_handoff_transition BEFORE UPDATE ON pilot_handoffs
WHEN pilot_handoff_writer() <> 1
OR NEW.id IS NOT OLD.id OR NEW.workflow_run_id IS NOT OLD.workflow_run_id
OR NEW.company_id IS NOT OLD.company_id OR NEW.approval_id IS NOT OLD.approval_id
OR NEW.idempotency_key IS NOT OLD.idempotency_key OR NEW.binding_fingerprint IS NOT OLD.binding_fingerprint
OR NEW.created_at IS NOT OLD.created_at
OR (OLD.attempt_count=1 AND (
    NEW.attempt_count<>1 OR NEW.claimant IS NOT OLD.claimant
    OR NEW.claim_token_hash IS NOT OLD.claim_token_hash OR NEW.claimed_at IS NOT OLD.claimed_at
))
OR (NEW.status IN ('Claimed','Dispatching','Completed') AND EXISTS (
    SELECT 1 FROM workflow_orchestration
    WHERE workflow_run_id=NEW.workflow_run_id AND cancellation_requested=1
))
OR NOT (
    (OLD.status='Authorized' AND NEW.status='Claimed' AND NEW.attempt_count=1 AND NEW.dispatch_started_at IS NULL)
    OR (OLD.status='Authorized' AND NEW.status IN ('Blocked','Revoked') AND NEW.attempt_count=0 AND NEW.dispatch_started_at IS NULL)
    OR (OLD.status='Claimed' AND NEW.status='Dispatching' AND NEW.dispatch_started_at IS NOT NULL)
    OR (OLD.status='Claimed' AND NEW.status IN ('Revoked','Requires Reconciliation') AND NEW.dispatch_started_at IS NULL)
    OR (OLD.status='Dispatching' AND NEW.status IN ('Completed','Requires Reconciliation')
        AND NEW.dispatch_started_at IS OLD.dispatch_started_at
        AND (NEW.status<>'Completed' OR (
            NEW.completed_at >= NEW.dispatch_started_at
            AND json_extract(NEW.result_json, '$.saved_contacts') IS (
                SELECT count(*) FROM pilot_handoff_contacts WHERE handoff_id=OLD.id
            )
        )))
)
BEGIN
    SELECT RAISE(ABORT, 'invalid or replayed pilot handoff transition');
END;

CREATE TRIGGER pilot_handoff_no_delete BEFORE DELETE ON pilot_handoffs
BEGIN
    SELECT RAISE(ABORT, 'pilot handoff history cannot be deleted');
END;

CREATE TRIGGER pilot_handoff_contact_insert_guard BEFORE INSERT ON pilot_handoff_contacts
WHEN pilot_handoff_writer() <> 1
OR EXISTS (SELECT 1 FROM pilot_handoff_contacts WHERE contact_id=NEW.contact_id)
OR NOT EXISTS (SELECT 1 FROM pilot_handoffs WHERE id=NEW.handoff_id AND company_id=NEW.company_id AND status='Dispatching')
BEGIN
    SELECT RAISE(ABORT, 'pilot handoff contacts require an active dispatch');
END;

CREATE TRIGGER pilot_handoff_contact_no_update BEFORE UPDATE ON pilot_handoff_contacts
BEGIN
    SELECT RAISE(ABORT, 'pilot handoff contact links are immutable');
END;

CREATE TRIGGER pilot_handoff_contact_no_delete BEFORE DELETE ON pilot_handoff_contacts
BEGIN
    SELECT RAISE(ABORT, 'pilot handoff contact links cannot be deleted');
END;
