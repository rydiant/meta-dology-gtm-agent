ALTER TABLE source_evidence ADD COLUMN published_at TEXT;
ALTER TABLE source_evidence ADD COLUMN evidence_metadata_json TEXT
    CHECK (evidence_metadata_json IS NULL OR length(evidence_metadata_json) <= 16384);

CREATE TABLE IF NOT EXISTS email_verification_requests (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    tool_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) = 64),
    input_fingerprint TEXT NOT NULL CHECK (length(input_fingerprint) = 64),
    evidence_fingerprint TEXT NOT NULL CHECK (length(evidence_fingerprint) = 64),
    status TEXT NOT NULL CHECK (status IN ('Running', 'Completed', 'Failed')),
    error_code TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (id, candidate_id, contact_id, company_id),
    FOREIGN KEY (candidate_id, contact_id, company_id)
        REFERENCES email_enrichment_candidates(id, contact_id, company_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS email_verification_records (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    candidate_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    provider_id TEXT NOT NULL CHECK (length(trim(provider_id)) > 0),
    tool_id TEXT NOT NULL CHECK (length(trim(tool_id)) > 0),
    idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) = 64),
    input_fingerprint TEXT NOT NULL CHECK (length(input_fingerprint) = 64),
    policy_version TEXT NOT NULL,
    verification_status TEXT NOT NULL CHECK (verification_status IN ('Valid', 'Invalid', 'Risky', 'Unknown')),
    provider_classification_json TEXT,
    raw_response_json TEXT CHECK (raw_response_json IS NULL OR length(raw_response_json) <= 32768),
    verification_evidence_json TEXT NOT NULL CHECK (length(verification_evidence_json) <= 16384),
    evidence_fingerprint TEXT NOT NULL CHECK (length(evidence_fingerprint) = 64),
    identity_match_status TEXT NOT NULL CHECK (identity_match_status IN ('Matched', 'Mismatch', 'Needs Review')),
    decision_status TEXT NOT NULL CHECK (decision_status IN ('Rejected', 'Needs Review', 'Eligible for Policy Approval')),
    eligible_for_policy_approval INTEGER NOT NULL CHECK (eligible_for_policy_approval IN (0, 1)),
    error_code TEXT,
    estimated_cost_usd REAL CHECK (estimated_cost_usd IS NULL OR estimated_cost_usd >= 0),
    actual_cost_usd REAL CHECK (actual_cost_usd IS NULL OR actual_cost_usd >= 0),
    created_at TEXT NOT NULL,
    UNIQUE (id, candidate_id, contact_id, company_id),
    FOREIGN KEY (candidate_id, contact_id, company_id)
        REFERENCES email_enrichment_candidates(id, contact_id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (request_id, candidate_id, contact_id, company_id)
        REFERENCES email_verification_requests(id, candidate_id, contact_id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (contact_id, company_id)
        REFERENCES contacts(id, company_id) ON DELETE RESTRICT,
    CHECK (
        (eligible_for_policy_approval = 1 AND verification_status = 'Valid'
          AND identity_match_status = 'Matched' AND decision_status = 'Eligible for Policy Approval')
        OR eligible_for_policy_approval = 0
    ),
    CHECK (
        (verification_status = 'Invalid' AND decision_status = 'Rejected' AND eligible_for_policy_approval = 0)
        OR (verification_status IN ('Risky', 'Unknown') AND decision_status = 'Needs Review'
            AND eligible_for_policy_approval = 0)
        OR (verification_status = 'Valid' AND identity_match_status = 'Mismatch'
            AND decision_status = 'Rejected' AND eligible_for_policy_approval = 0)
        OR (verification_status = 'Valid' AND identity_match_status = 'Needs Review'
            AND decision_status = 'Needs Review' AND eligible_for_policy_approval = 0)
        OR (verification_status = 'Valid' AND identity_match_status = 'Matched'
            AND decision_status = 'Eligible for Policy Approval' AND eligible_for_policy_approval = 1)
    )
);

CREATE INDEX IF NOT EXISTS idx_email_verifications_candidate
    ON email_verification_records(candidate_id, created_at);

CREATE TRIGGER IF NOT EXISTS email_verification_request_candidate_guard
BEFORE INSERT ON email_verification_requests
WHEN NEW.status <> 'Running' OR NOT EXISTS (
    SELECT 1 FROM email_enrichment_candidates c
    JOIN email_enrichment_attempts a ON a.id = c.attempt_id
    WHERE c.id = NEW.candidate_id AND c.contact_id = NEW.contact_id
      AND c.company_id = NEW.company_id AND c.review_status = 'Needs Review'
      AND c.email_address IS NOT NULL AND a.attempt_status = 'Candidate'
)
BEGIN
    SELECT RAISE(ABORT, 'verification request must claim a pending Phase 7 candidate');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_request_finalize_once
BEFORE UPDATE ON email_verification_requests
WHEN OLD.status <> 'Running' OR NEW.id <> OLD.id OR NEW.candidate_id <> OLD.candidate_id
  OR NEW.contact_id <> OLD.contact_id OR NEW.company_id <> OLD.company_id
  OR NEW.provider_id <> OLD.provider_id OR NEW.tool_id <> OLD.tool_id
  OR NEW.idempotency_key <> OLD.idempotency_key OR NEW.input_fingerprint <> OLD.input_fingerprint
  OR NEW.evidence_fingerprint <> OLD.evidence_fingerprint OR NEW.created_at <> OLD.created_at
  OR NEW.status = 'Running'
BEGIN
    SELECT RAISE(ABORT, 'email verification request is immutable after finalization');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_request_completed_requires_record
BEFORE UPDATE OF status ON email_verification_requests
WHEN NEW.status = 'Completed' AND NOT EXISTS (
    SELECT 1 FROM email_verification_records v WHERE v.request_id = NEW.id
)
BEGIN
    SELECT RAISE(ABORT, 'completed verification requests require an immutable result record');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_requests_no_delete
BEFORE DELETE ON email_verification_requests
BEGIN
    SELECT RAISE(ABORT, 'email verification request history is append-only');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_candidate_guard
BEFORE INSERT ON email_verification_records
WHEN NOT EXISTS (
    SELECT 1 FROM email_enrichment_candidates c
    JOIN email_enrichment_attempts a ON a.id = c.attempt_id
    WHERE c.id = NEW.candidate_id AND c.contact_id = NEW.contact_id
      AND c.company_id = NEW.company_id AND c.review_status = 'Needs Review'
      AND c.email_address IS NOT NULL AND a.attempt_status = 'Candidate'
)
BEGIN
    SELECT RAISE(ABORT, 'verification must reference an eligible persisted Phase 7 candidate');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_request_snapshot_guard
BEFORE INSERT ON email_verification_records
WHEN NOT EXISTS (
    SELECT 1 FROM email_verification_requests r
    WHERE r.id = NEW.request_id AND r.status = 'Running'
      AND r.candidate_id = NEW.candidate_id AND r.contact_id = NEW.contact_id
      AND r.company_id = NEW.company_id AND r.provider_id = NEW.provider_id
      AND r.tool_id = NEW.tool_id AND r.idempotency_key = NEW.idempotency_key
      AND r.input_fingerprint = NEW.input_fingerprint
      AND r.evidence_fingerprint = NEW.evidence_fingerprint
)
BEGIN
    SELECT RAISE(ABORT, 'verification result must match its active request snapshot');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_eligibility_guard
BEFORE INSERT ON email_verification_records
WHEN NEW.eligible_for_policy_approval = 1
 AND (NEW.verification_status <> 'Valid' OR NEW.identity_match_status <> 'Matched'
      OR NEW.decision_status <> 'Eligible for Policy Approval')
BEGIN
    SELECT RAISE(ABORT, 'only valid, identity-matched records can be eligible for policy approval');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_records_no_update
BEFORE UPDATE ON email_verification_records
BEGIN
    SELECT RAISE(ABORT, 'email verification history is append-only');
END;

CREATE TRIGGER IF NOT EXISTS email_verification_records_no_delete
BEFORE DELETE ON email_verification_records
BEGIN
    SELECT RAISE(ABORT, 'email verification history is append-only');
END;
