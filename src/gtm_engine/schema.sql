CREATE TABLE IF NOT EXISTS companies (
    id TEXT PRIMARY KEY,
    company_name TEXT NOT NULL CHECK (length(trim(company_name)) > 0),
    company_website TEXT,
    normalized_name TEXT NOT NULL,
    normalized_domain TEXT,
    company_location TEXT,
    business_classification TEXT,
    qualification_status TEXT CHECK (
        qualification_status IS NULL OR
        qualification_status IN ('Qualified', 'Disqualified', 'Needs Review')
    ),
    qualification_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_companies_normalized_name
    ON companies(normalized_name);
CREATE INDEX IF NOT EXISTS idx_companies_normalized_domain
    ON companies(normalized_domain) WHERE normalized_domain IS NOT NULL;

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    project_name TEXT NOT NULL CHECK (length(trim(project_name)) > 0),
    project_type TEXT,
    project_location TEXT,
    project_stage TEXT,
    project_value_usd REAL CHECK (
        project_value_usd IS NULL OR
        (project_value_usd >= 0 AND project_value_usd < 1.7976931348623157e308)
    ),
    project_status TEXT,
    development_involvement TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (id, company_id)
);

CREATE INDEX IF NOT EXISTS idx_projects_company_id ON projects(company_id);
CREATE INDEX IF NOT EXISTS idx_projects_stage_status ON projects(project_stage, project_status);

CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    full_name TEXT,
    job_title TEXT,
    linkedin_url TEXT,
    email_address TEXT,
    email_verification_status TEXT NOT NULL DEFAULT 'Unknown' CHECK (
        email_verification_status IN ('Unknown', 'Unverified', 'Verified', 'Invalid', 'Needs Review')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (id, company_id)
);

CREATE INDEX IF NOT EXISTS idx_contacts_company_id ON contacts(company_id);
CREATE INDEX IF NOT EXISTS idx_contacts_email ON contacts(email_address) WHERE email_address IS NOT NULL;

CREATE TABLE IF NOT EXISTS source_evidence (
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    project_id TEXT,
    contact_id TEXT,
    source_url TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    source_title TEXT,
    claim_supported TEXT NOT NULL CHECK (length(trim(claim_supported)) > 0),
    evidence_type TEXT NOT NULL CHECK (length(trim(evidence_type)) > 0),
    date_accessed TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id, company_id) REFERENCES projects(id, company_id) ON DELETE RESTRICT,
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT,
    CHECK (project_id IS NULL OR project_id <> ''),
    CHECK (contact_id IS NULL OR contact_id <> '')
);

CREATE INDEX IF NOT EXISTS idx_evidence_company_id ON source_evidence(company_id);
CREATE INDEX IF NOT EXISTS idx_evidence_project_id ON source_evidence(project_id) WHERE project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_evidence_contact_id ON source_evidence(contact_id) WHERE contact_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS enrichment_attempts (
    id TEXT PRIMARY KEY,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    contact_id TEXT,
    provider_name TEXT NOT NULL CHECK (length(trim(provider_name)) > 0),
    enrichment_type TEXT NOT NULL CHECK (length(trim(enrichment_type)) > 0),
    attempt_status TEXT NOT NULL CHECK (
        attempt_status IN ('Pending', 'Processing', 'Completed', 'Needs Review', 'Failed')
    ),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    cost_usd REAL NOT NULL DEFAULT 0 CHECK (
        cost_usd >= 0 AND cost_usd < 1.7976931348623157e308
    ),
    error_details TEXT,
    FOREIGN KEY (contact_id, company_id) REFERENCES contacts(id, company_id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_enrichment_company_id ON enrichment_attempts(company_id);
CREATE INDEX IF NOT EXISTS idx_enrichment_status ON enrichment_attempts(attempt_status);

CREATE TABLE IF NOT EXISTS workflow_runs (
    id TEXT PRIMARY KEY,
    workflow_name TEXT NOT NULL CHECK (length(trim(workflow_name)) > 0),
    company_id TEXT REFERENCES companies(id) ON DELETE RESTRICT,
    current_step TEXT,
    workflow_status TEXT NOT NULL DEFAULT 'Pending' CHECK (
        workflow_status IN ('Pending', 'Processing', 'Completed', 'Needs Review', 'Failed')
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    last_error TEXT,
    checkpoint_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_workflow_runs_status_updated
    ON workflow_runs(workflow_status, updated_at);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_company_id ON workflow_runs(company_id);

CREATE TABLE IF NOT EXISTS workflow_steps (
    id TEXT PRIMARY KEY,
    workflow_run_id TEXT NOT NULL REFERENCES workflow_runs(id) ON DELETE RESTRICT,
    company_id TEXT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    step_name TEXT NOT NULL CHECK (length(trim(step_name)) > 0),
    step_order INTEGER NOT NULL CHECK (step_order >= 0),
    step_status TEXT NOT NULL DEFAULT 'Pending' CHECK (
        step_status IN ('Pending', 'Processing', 'Completed', 'Needs Review', 'Failed')
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    recovery_policy TEXT NOT NULL DEFAULT 'manual_review' CHECK (
        recovery_policy IN ('safe', 'manual_review')
    ),
    started_at TEXT,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    last_error TEXT,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (workflow_run_id, company_id, step_name),
    UNIQUE (workflow_run_id, company_id, step_order)
);

CREATE INDEX IF NOT EXISTS idx_workflow_steps_incomplete
    ON workflow_steps(workflow_run_id, step_status, step_order);
CREATE INDEX IF NOT EXISTS idx_workflow_steps_recovery
    ON workflow_steps(step_status, updated_at);
