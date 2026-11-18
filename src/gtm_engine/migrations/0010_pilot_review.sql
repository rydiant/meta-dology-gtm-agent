CREATE TABLE pilot_review_requests (
    id TEXT PRIMARY KEY NOT NULL,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    workflow_run_id TEXT REFERENCES workflow_orchestration(workflow_run_id) ON DELETE RESTRICT,
    request_key TEXT NOT NULL,
    prior_revision INTEGER NOT NULL CHECK (prior_revision >= 0),
    packet_json TEXT NOT NULL CHECK (json_valid(packet_json) AND json_type(packet_json) = 'object'),
    packet_fingerprint TEXT NOT NULL CHECK (length(packet_fingerprint) = 64),
    created_at TEXT NOT NULL,
    UNIQUE (id, company_id),
    UNIQUE (company_id, request_key)
);

CREATE TABLE pilot_review_events (
    id TEXT PRIMARY KEY NOT NULL,
    request_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    decision TEXT NOT NULL CHECK (decision IN ('Approved', 'Rejected', 'Needs Review', 'Revoked')),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    decided_at TEXT NOT NULL,
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    reviewer_role TEXT NOT NULL CHECK (reviewer_role IN ('Reviewer', 'Admin')),
    audience TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    valid_from TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    command_fingerprint TEXT NOT NULL CHECK (length(command_fingerprint) = 64),
    evidence_verification_ref TEXT CHECK (length(trim(evidence_verification_ref)) > 0),
    revokes_id TEXT UNIQUE,
    FOREIGN KEY (request_id, company_id) REFERENCES pilot_review_requests(id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (revokes_id, company_id) REFERENCES pilot_review_events(id, company_id) ON DELETE RESTRICT,
    UNIQUE (id, company_id),
    UNIQUE (company_id, revision),
    UNIQUE (issuer, grant_id),
    CHECK (valid_from <= decided_at AND decided_at < valid_until),
    CHECK ((decision = 'Approved') = (evidence_verification_ref IS NOT NULL)),
    CHECK ((decision = 'Revoked') = (revokes_id IS NOT NULL)),
    CHECK (decision <> 'Revoked' OR reviewer_role = 'Admin')
);

CREATE UNIQUE INDEX pilot_review_one_decision ON pilot_review_events(request_id) WHERE revokes_id IS NULL;

CREATE TRIGGER pilot_review_request_no_replace BEFORE INSERT ON pilot_review_requests
WHEN EXISTS (
    SELECT 1 FROM pilot_review_requests WHERE id = NEW.id OR (company_id = NEW.company_id AND request_key = NEW.request_key)
)
BEGIN
    SELECT RAISE(ABORT, 'pilot review request already exists');
END;

CREATE TRIGGER pilot_review_event_validate_insert BEFORE INSERT ON pilot_review_events
WHEN EXISTS (
    SELECT 1 FROM pilot_review_events WHERE id = NEW.id OR (issuer = NEW.issuer AND grant_id = NEW.grant_id)
)
OR NEW.revision <> 1 + COALESCE((SELECT MAX(revision) FROM pilot_review_events WHERE company_id = NEW.company_id), 0)
OR NOT EXISTS (
    SELECT 1 FROM pilot_review_requests AS request
    WHERE request.id = NEW.request_id AND request.company_id = NEW.company_id
      AND (
        (NEW.revokes_id IS NULL AND request.prior_revision = NEW.revision - 1)
        OR EXISTS (
            SELECT 1 FROM pilot_review_events AS approval
            WHERE approval.id = NEW.revokes_id AND approval.request_id = NEW.request_id
              AND approval.company_id = NEW.company_id AND approval.decision = 'Approved'
              AND approval.revision = NEW.revision - 1
        )
      )
)
BEGIN
    SELECT RAISE(ABORT, 'invalid, superseded, or replayed pilot review event');
END;

CREATE TRIGGER pilot_review_request_no_update BEFORE UPDATE ON pilot_review_requests
BEGIN
    SELECT RAISE(ABORT, 'pilot review requests are append-only');
END;
CREATE TRIGGER pilot_review_request_no_delete BEFORE DELETE ON pilot_review_requests
BEGIN
    SELECT RAISE(ABORT, 'pilot review requests are append-only');
END;
CREATE TRIGGER pilot_review_event_no_update BEFORE UPDATE ON pilot_review_events
BEGIN
    SELECT RAISE(ABORT, 'pilot review events are append-only');
END;
CREATE TRIGGER pilot_review_event_no_delete BEFORE DELETE ON pilot_review_events
BEGIN
    SELECT RAISE(ABORT, 'pilot review events are append-only');
END;
