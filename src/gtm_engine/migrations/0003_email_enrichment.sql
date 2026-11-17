CREATE TABLE IF NOT EXISTS email_enrichment_runs (
    id TEXT PRIMARY KEY,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    authorization_ref TEXT NOT NULL CHECK (length(trim(authorization_ref)) > 0),
    scope_fingerprint TEXT NOT NULL CHECK (length(scope_fingerprint) = 64),
    status TEXT NOT NULL CHECK (status IN ('Running', 'Completed', 'Stopped', 'Needs Review', 'Failed')),
    approved_limit_usd REAL NOT NULL CHECK (approved_limit_usd >= 0 AND approved_limit_usd <= 2.0),
    per_call_limit_usd REAL NOT NULL CHECK (per_call_limit_usd >= 0 AND per_call_limit_usd <= approved_limit_usd),
    max_attempts INTEGER NOT NULL CHECK (max_attempts BETWEEN 1 AND 3),
    reserved_usd REAL NOT NULL DEFAULT 0 CHECK (reserved_usd >= 0),
    actual_spend_usd REAL NOT NULL DEFAULT 0 CHECK (actual_spend_usd >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (id, contact_id, company_id),
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS email_enrichment_attempts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    attempt_number INTEGER NOT NULL CHECK (attempt_number BETWEEN 1 AND 3),
    provider_id TEXT NOT NULL CHECK (length(trim(provider_id)) > 0),
    tool_id TEXT NOT NULL CHECK (length(trim(tool_id)) > 0),
    input_fingerprint TEXT NOT NULL CHECK (length(input_fingerprint) = 64),
    attempt_status TEXT NOT NULL CHECK (
        attempt_status IN ('Reserved', 'Candidate', 'No Result', 'Rejected', 'Failed', 'Timed Out', 'Rate Limited', 'Needs Review')
    ),
    response_status TEXT,
    error_code TEXT,
    estimated_cost_usd REAL NOT NULL CHECK (estimated_cost_usd >= 0),
    actual_cost_usd REAL CHECK (actual_cost_usd IS NULL OR actual_cost_usd >= 0),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (run_id, attempt_number),
    UNIQUE (id, contact_id, company_id),
    FOREIGN KEY (run_id, contact_id, company_id)
        REFERENCES email_enrichment_runs(id, contact_id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_email_attempts_run ON email_enrichment_attempts(run_id, attempt_number);
CREATE INDEX IF NOT EXISTS idx_email_attempts_contact ON email_enrichment_attempts(contact_id, provider_id, tool_id, input_fingerprint);

CREATE TABLE IF NOT EXISTS email_enrichment_events (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    tool_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (
        event_type IN ('Skipped Missing Input', 'Skipped Unavailable', 'Skipped Unknown Price', 'Duplicate Prevented', 'Stopped')
    ),
    reason_code TEXT NOT NULL,
    input_fingerprint TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id, contact_id, company_id)
        REFERENCES email_enrichment_runs(id, contact_id, company_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_email_events_run ON email_enrichment_events(run_id, created_at);

CREATE TABLE IF NOT EXISTS email_enrichment_candidates (
    id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL UNIQUE,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    email_address TEXT,
    review_status TEXT NOT NULL CHECK (review_status IN ('Needs Review', 'Rejected', 'Conflicting')),
    provider_email_status TEXT,
    match_reason TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (id, contact_id, company_id),
    FOREIGN KEY (attempt_id, contact_id, company_id)
        REFERENCES email_enrichment_attempts(id, contact_id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_email_candidates_contact ON email_enrichment_candidates(contact_id, created_at);

CREATE TRIGGER IF NOT EXISTS email_attempt_finalize_once
BEFORE UPDATE ON email_enrichment_attempts
WHEN OLD.attempt_status <> 'Reserved'
  OR NEW.id <> OLD.id OR NEW.run_id <> OLD.run_id OR NEW.contact_id <> OLD.contact_id
  OR NEW.company_id <> OLD.company_id OR NEW.attempt_number <> OLD.attempt_number
  OR NEW.provider_id <> OLD.provider_id OR NEW.tool_id <> OLD.tool_id
  OR NEW.input_fingerprint <> OLD.input_fingerprint
  OR NEW.estimated_cost_usd <> OLD.estimated_cost_usd OR NEW.started_at <> OLD.started_at
  OR NEW.attempt_status = 'Reserved'
BEGIN
    SELECT RAISE(ABORT, 'email enrichment attempt is immutable after finalization');
END;

CREATE TRIGGER IF NOT EXISTS email_attempt_no_delete
BEFORE DELETE ON email_enrichment_attempts
BEGIN
    SELECT RAISE(ABORT, 'email enrichment attempt history is append-only');
END;

CREATE TRIGGER IF NOT EXISTS email_event_no_update
BEFORE UPDATE ON email_enrichment_events
BEGIN
    SELECT RAISE(ABORT, 'email enrichment events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS email_event_no_delete
BEFORE DELETE ON email_enrichment_events
BEGIN
    SELECT RAISE(ABORT, 'email enrichment events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS email_candidate_snapshot_immutable
BEFORE UPDATE ON email_enrichment_candidates
WHEN NEW.id <> OLD.id OR NEW.attempt_id <> OLD.attempt_id OR NEW.contact_id <> OLD.contact_id
  OR NEW.company_id <> OLD.company_id OR NEW.email_address IS NOT OLD.email_address
  OR NEW.provider_email_status IS NOT OLD.provider_email_status
  OR NEW.match_reason <> OLD.match_reason OR NEW.provenance_json <> OLD.provenance_json
  OR NEW.created_at <> OLD.created_at
BEGIN
    SELECT RAISE(ABORT, 'email candidate evidence is immutable');
END;

CREATE TRIGGER IF NOT EXISTS email_candidate_no_delete
BEFORE DELETE ON email_enrichment_candidates
BEGIN
    SELECT RAISE(ABORT, 'email candidate history is append-only');
END;

CREATE TRIGGER IF NOT EXISTS email_candidate_never_verified
BEFORE INSERT ON email_enrichment_candidates
WHEN NEW.review_status NOT IN ('Needs Review', 'Rejected', 'Conflicting')
BEGIN
    SELECT RAISE(ABORT, 'email enrichment candidates cannot be marked verified');
END;

CREATE TRIGGER IF NOT EXISTS email_candidate_review_transition
BEFORE UPDATE OF review_status ON email_enrichment_candidates
WHEN NOT (OLD.review_status = 'Needs Review' AND NEW.review_status IN ('Conflicting', 'Rejected'))
BEGIN
    SELECT RAISE(ABORT, 'invalid email candidate review transition');
END;
