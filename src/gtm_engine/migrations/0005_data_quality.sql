CREATE TABLE IF NOT EXISTS data_quality_runs (
    id TEXT PRIMARY KEY,
    policy_version TEXT NOT NULL CHECK (length(trim(policy_version)) > 0),
    source_fingerprint TEXT NOT NULL UNIQUE CHECK (length(source_fingerprint) = 64),
    evaluated_at TEXT NOT NULL,
    record_count INTEGER NOT NULL CHECK (record_count >= 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS data_quality_results (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES data_quality_runs(id) ON DELETE RESTRICT,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('company', 'project', 'contact')),
    entity_id TEXT NOT NULL,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    contact_id TEXT,
    project_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('EXPORT_READY', 'NEEDS_REVIEW', 'NOT_ELIGIBLE')),
    issue_codes_json TEXT NOT NULL,
    source_ids_json TEXT NOT NULL,
    snapshot_fingerprint TEXT NOT NULL CHECK (length(snapshot_fingerprint) = 64),
    created_at TEXT NOT NULL,
    UNIQUE (run_id, entity_type, entity_id),
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (project_id, company_id) REFERENCES projects(id, company_id) ON DELETE RESTRICT,
    CHECK ((entity_type = 'company' AND contact_id IS NULL AND project_id IS NULL AND entity_id = company_id)
        OR (entity_type = 'contact' AND contact_id IS NOT NULL AND project_id IS NULL AND entity_id = contact_id)
        OR (entity_type = 'project' AND project_id IS NOT NULL AND contact_id IS NULL AND entity_id = project_id))
);

CREATE INDEX IF NOT EXISTS idx_data_quality_results_entity
    ON data_quality_results(entity_type, entity_id, created_at);
CREATE INDEX IF NOT EXISTS idx_data_quality_results_status
    ON data_quality_results(status, created_at);

CREATE TRIGGER IF NOT EXISTS data_quality_run_no_update
BEFORE UPDATE ON data_quality_runs
BEGIN
    SELECT RAISE(ABORT, 'data quality run history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS data_quality_run_no_delete
BEFORE DELETE ON data_quality_runs
BEGIN
    SELECT RAISE(ABORT, 'data quality run history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS data_quality_result_no_update
BEFORE UPDATE ON data_quality_results
BEGIN
    SELECT RAISE(ABORT, 'data quality result history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS data_quality_result_no_delete
BEFORE DELETE ON data_quality_results
BEGIN
    SELECT RAISE(ABORT, 'data quality result history is append-only');
END;
