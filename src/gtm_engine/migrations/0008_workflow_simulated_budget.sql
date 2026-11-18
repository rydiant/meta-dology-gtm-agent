-- Simulation-only workflow accounting. No row authorizes real provider spend.
CREATE TABLE workflow_simulated_budgets (
    workflow_run_id TEXT PRIMARY KEY NOT NULL REFERENCES workflow_orchestration(workflow_run_id) ON DELETE RESTRICT,
    cap_microusd INTEGER NOT NULL CHECK (typeof(cap_microusd) = 'integer' AND cap_microusd BETWEEN 1 AND 2000000),
    provider_prices_json TEXT NOT NULL CHECK (json_valid(provider_prices_json) AND json_type(provider_prices_json) = 'object'),
    created_at TEXT NOT NULL
);

CREATE TABLE workflow_simulated_provider_operations (
    id TEXT PRIMARY KEY NOT NULL,
    workflow_run_id TEXT NOT NULL REFERENCES workflow_simulated_budgets(workflow_run_id) ON DELETE RESTRICT,
    contact_id TEXT NOT NULL REFERENCES contacts(id) ON DELETE RESTRICT,
    operation TEXT NOT NULL CHECK (operation IN ('email_enrichment', 'email_verification')),
    provider_id TEXT NOT NULL,
    input_fingerprint TEXT NOT NULL CHECK (length(input_fingerprint) = 64),
    state TEXT NOT NULL CHECK (state IN (
        'Planned', 'Reserved', 'Invocation started', 'Result received', 'Outcome uncertain', 'Reconciled', 'Finalized'
    )),
    reserved_microusd INTEGER NOT NULL CHECK (typeof(reserved_microusd) = 'integer' AND reserved_microusd BETWEEN 0 AND 2000000),
    actual_microusd INTEGER CHECK (typeof(actual_microusd) = 'integer' AND actual_microusd >= 0 OR actual_microusd IS NULL),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (workflow_run_id, operation, contact_id, provider_id, input_fingerprint),
    CHECK ((state = 'Planned') = (reserved_microusd = 0)),
    CHECK ((state IN ('Reconciled', 'Finalized')) = (actual_microusd IS NOT NULL))
);

CREATE TRIGGER workflow_simulated_budget_no_update BEFORE UPDATE ON workflow_simulated_budgets
BEGIN SELECT RAISE(ABORT, 'simulation budget is fixed for this workflow'); END;

CREATE TRIGGER workflow_simulated_budget_no_delete BEFORE DELETE ON workflow_simulated_budgets
BEGIN SELECT RAISE(ABORT, 'simulation budget must be preserved'); END;

CREATE TRIGGER workflow_simulated_budget_insert BEFORE INSERT ON workflow_simulated_budgets
WHEN EXISTS (SELECT 1 FROM workflow_simulated_budgets WHERE workflow_run_id = NEW.workflow_run_id)
BEGIN SELECT RAISE(ABORT, 'simulation budget cannot be replaced'); END;

CREATE TRIGGER workflow_simulated_operation_insert BEFORE INSERT ON workflow_simulated_provider_operations
WHEN NEW.state <> 'Planned' OR EXISTS (
    SELECT 1 FROM workflow_simulated_provider_operations p WHERE p.id = NEW.id OR (
        p.workflow_run_id = NEW.workflow_run_id AND p.contact_id = NEW.contact_id AND p.operation = NEW.operation
        AND p.provider_id = NEW.provider_id AND p.input_fingerprint = NEW.input_fingerprint
    )
)
BEGIN SELECT RAISE(ABORT, 'operation must start Planned and cannot be replaced'); END;

CREATE TRIGGER workflow_simulated_operation_no_delete BEFORE DELETE ON workflow_simulated_provider_operations
BEGIN SELECT RAISE(ABORT, 'simulation operation must be preserved'); END;

CREATE TRIGGER workflow_simulated_operation_transition BEFORE UPDATE ON workflow_simulated_provider_operations
WHEN NEW.id <> OLD.id OR NEW.workflow_run_id <> OLD.workflow_run_id OR NEW.contact_id <> OLD.contact_id
    OR NEW.operation <> OLD.operation OR NEW.provider_id <> OLD.provider_id
    OR NEW.input_fingerprint <> OLD.input_fingerprint OR NEW.created_at <> OLD.created_at
    OR (OLD.state <> 'Planned' AND NEW.reserved_microusd <> OLD.reserved_microusd)
    OR (OLD.actual_microusd IS NOT NULL AND NEW.actual_microusd IS NOT OLD.actual_microusd)
    OR NOT (
        (OLD.state = 'Planned' AND NEW.state = 'Reserved') OR
        (OLD.state = 'Reserved' AND NEW.state = 'Invocation started') OR
        (OLD.state = 'Invocation started' AND NEW.state IN ('Result received', 'Outcome uncertain')) OR
        (OLD.state = 'Result received' AND NEW.state IN ('Reconciled', 'Outcome uncertain')) OR
        (OLD.state = 'Outcome uncertain' AND NEW.state = 'Reconciled') OR
        (OLD.state = 'Reconciled' AND NEW.state = 'Finalized')
    )
BEGIN SELECT RAISE(ABORT, 'invalid simulation operation transition'); END;

CREATE TRIGGER workflow_simulated_operation_stop BEFORE UPDATE ON workflow_simulated_provider_operations
WHEN NEW.state IN ('Reserved', 'Invocation started') AND EXISTS (
    SELECT 1 FROM workflow_orchestration WHERE workflow_run_id = NEW.workflow_run_id AND cancellation_requested = 1
)
BEGIN SELECT RAISE(ABORT, 'workflow stopped'); END;

CREATE TRIGGER workflow_simulated_operation_reserve
BEFORE UPDATE OF reserved_microusd ON workflow_simulated_provider_operations
WHEN NEW.reserved_microusd IS NOT OLD.reserved_microusd
    AND gtm_simulated_reservation_matches(NEW.workflow_run_id, NEW.id, NEW.reserved_microusd) IS NOT 1
BEGIN SELECT RAISE(ABORT, 'checked workflow simulation reservation required'); END;

CREATE TRIGGER workflow_simulated_operation_reconcile
BEFORE UPDATE OF actual_microusd ON workflow_simulated_provider_operations
WHEN NEW.actual_microusd IS NOT OLD.actual_microusd
    AND gtm_simulated_charge_matches(NEW.workflow_run_id, NEW.id, NEW.actual_microusd) IS NOT 1
BEGIN SELECT RAISE(ABORT, 'trusted simulation charge evidence required'); END;
