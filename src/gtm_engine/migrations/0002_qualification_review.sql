CREATE TABLE IF NOT EXISTS qualification_review_requests (
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL CHECK (length(trim(idempotency_key)) > 0),
    review_status TEXT NOT NULL CHECK (
        review_status IN ('Proposed', 'Pending Review', 'Approved', 'Rejected', 'Superseded', 'Invalidated')
    ),
    proposed_status TEXT NOT NULL CHECK (
        proposed_status IN ('Qualified', 'Disqualified', 'Needs Review')
    ),
    proposed_facts_json TEXT NOT NULL,
    proposed_assessment_json TEXT NOT NULL,
    facts_fingerprint TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    rules_fingerprint TEXT NOT NULL,
    evidence_fingerprint TEXT NOT NULL,
    project_ids_json TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    company_snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (company_id, idempotency_key),
    UNIQUE (id, company_id)
);

CREATE INDEX IF NOT EXISTS idx_qualification_reviews_company_status
    ON qualification_review_requests(company_id, review_status);

CREATE TABLE IF NOT EXISTS qualification_review_events (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL CHECK (
        event_type IN ('Proposed', 'Pending Review', 'Evidence Requested', 'Approved', 'Rejected', 'Superseded', 'Invalidated')
    ),
    authenticated_reviewer_ref TEXT,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (request_id, company_id) REFERENCES qualification_review_requests(id, company_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_qualification_review_events_request
    ON qualification_review_events(request_id, created_at, id);

CREATE TRIGGER IF NOT EXISTS qualification_review_requests_pending_only_on_insert
BEFORE INSERT ON qualification_review_requests
WHEN NEW.review_status <> 'Pending Review'
BEGIN
    SELECT RAISE(ABORT, 'new qualification reviews must enter Pending Review');
END;

CREATE TRIGGER IF NOT EXISTS qualification_review_request_status_transition
BEFORE UPDATE OF review_status ON qualification_review_requests
WHEN NOT (
    (OLD.review_status = 'Pending Review' AND NEW.review_status IN ('Pending Review', 'Approved', 'Rejected', 'Superseded', 'Invalidated'))
    OR (OLD.review_status = 'Approved' AND NEW.review_status IN ('Superseded', 'Invalidated'))
)
BEGIN
    SELECT RAISE(ABORT, 'invalid qualification review state transition');
END;

CREATE TABLE IF NOT EXISTS qualification_decisions (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL CHECK (event_type IN ('Approved', 'Rejected', 'Superseded', 'Invalidated')),
    final_status TEXT CHECK (final_status IN ('Qualified', 'Disqualified', 'Needs Review', 'Rejected')),
    reviewer_identity_ref TEXT NOT NULL CHECK (length(trim(reviewer_identity_ref)) > 0),
    decided_at TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    rules_fingerprint TEXT NOT NULL,
    evidence_fingerprint TEXT NOT NULL,
    project_ids_json TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    decision_reasons_json TEXT NOT NULL,
    prior_decision_id TEXT,
    UNIQUE (id, company_id),
    FOREIGN KEY (request_id, company_id) REFERENCES qualification_review_requests(id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (prior_decision_id, company_id) REFERENCES qualification_decisions(id, company_id) ON DELETE RESTRICT,
    CHECK (
        (event_type = 'Approved' AND final_status IN ('Qualified', 'Disqualified')) OR
        (event_type = 'Rejected' AND final_status = 'Rejected') OR
        (event_type IN ('Superseded', 'Invalidated') AND final_status IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_qualification_decisions_company
    ON qualification_decisions(company_id, decided_at, id);

CREATE TRIGGER IF NOT EXISTS qualification_review_status_requires_history
BEFORE UPDATE OF review_status ON qualification_review_requests
WHEN NEW.review_status IN ('Approved', 'Rejected', 'Superseded', 'Invalidated')
 AND NOT EXISTS (
     SELECT 1 FROM qualification_decisions d
     WHERE d.request_id = NEW.id AND d.event_type = NEW.review_status
 )
BEGIN
    SELECT RAISE(ABORT, 'final review states require a matching immutable decision event');
END;

CREATE TABLE IF NOT EXISTS qualification_active_decisions (
    company_id TEXT PRIMARY KEY REFERENCES companies(id) ON DELETE RESTRICT,
    decision_id TEXT NOT NULL UNIQUE,
    activated_at TEXT NOT NULL,
    FOREIGN KEY (decision_id, company_id) REFERENCES qualification_decisions(id, company_id) ON DELETE RESTRICT
);

CREATE TRIGGER IF NOT EXISTS qualification_decisions_no_update
BEFORE UPDATE ON qualification_decisions
BEGIN
    SELECT RAISE(ABORT, 'qualification decision history is append-only');
END;

CREATE TRIGGER IF NOT EXISTS qualification_decisions_no_delete
BEFORE DELETE ON qualification_decisions
BEGIN
    SELECT RAISE(ABORT, 'qualification decision history is append-only');
END;

CREATE TRIGGER IF NOT EXISTS qualification_review_events_no_update
BEFORE UPDATE ON qualification_review_events
BEGIN
    SELECT RAISE(ABORT, 'qualification review events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS qualification_review_events_no_delete
BEFORE DELETE ON qualification_review_events
BEGIN
    SELECT RAISE(ABORT, 'qualification review events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS qualification_review_requests_no_delete
BEFORE DELETE ON qualification_review_requests
BEGIN
    SELECT RAISE(ABORT, 'qualification review requests cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS qualification_review_snapshot_immutable
BEFORE UPDATE OF id, company_id, idempotency_key, proposed_status, proposed_facts_json,
    proposed_assessment_json, facts_fingerprint, rules_version, rules_fingerprint,
    evidence_fingerprint, project_ids_json, evidence_ids_json, company_snapshot_json, created_at
ON qualification_review_requests
BEGIN
    SELECT RAISE(ABORT, 'qualification review request snapshots are immutable');
END;

CREATE TRIGGER IF NOT EXISTS qualification_active_decisions_approved_only
BEFORE INSERT ON qualification_active_decisions
WHEN NOT EXISTS (
    SELECT 1 FROM qualification_decisions d JOIN qualification_review_requests r ON r.id = d.request_id
    WHERE d.id = NEW.decision_id AND d.company_id = NEW.company_id
      AND d.event_type = 'Approved' AND d.final_status = 'Qualified' AND r.review_status = 'Approved'
      AND NOT EXISTS (SELECT 1 FROM qualification_decisions later WHERE later.prior_decision_id = d.id AND later.event_type IN ('Superseded', 'Invalidated'))
)
BEGIN
    SELECT RAISE(ABORT, 'only an approved Qualified decision can authorize contact discovery');
END;

CREATE TRIGGER IF NOT EXISTS qualification_active_decisions_approved_only_update
BEFORE UPDATE OF company_id, decision_id ON qualification_active_decisions
WHEN NOT EXISTS (
    SELECT 1 FROM qualification_decisions d JOIN qualification_review_requests r ON r.id = d.request_id
    WHERE d.id = NEW.decision_id AND d.company_id = NEW.company_id
      AND d.event_type = 'Approved' AND d.final_status = 'Qualified' AND r.review_status = 'Approved'
      AND NOT EXISTS (SELECT 1 FROM qualification_decisions later WHERE later.prior_decision_id = d.id AND later.event_type IN ('Superseded', 'Invalidated'))
)
BEGIN
    SELECT RAISE(ABORT, 'only an approved Qualified decision can authorize contact discovery');
END;
