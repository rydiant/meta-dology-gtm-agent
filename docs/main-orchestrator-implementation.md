# Main GTM Orchestrator — Persistent Workflow Foundation

## Scope and current boundary

Phase 10.3 adds durable storage for explicitly persisted offline workflow plans, status inspection, safe checkpoint metadata, resume validation, and cooperative stop requests. It does **not** execute business stages, run providers, write company/project/contact records, finalize qualification, or create export-ready records. Production authorization remains deny-all.

The existing `workflow_runs` table supports a null `company_id`, so a workflow may begin before a discovered company exists. The legacy `workflow_steps` table still requires a real company ID and is not used for campaign-level discovery. No fake or sentinel company IDs are created.

Dry-run planning remains in memory by default. Persistence occurs only through the separate `create-plan` command with an explicit database path. The populated pilot database is prohibited as a workflow store. Persistence commands require a database already at schema version 6 and never initialize or migrate it implicitly.

## Persistence architecture and migration

Migration [`0006_workflow_persistence.sql`](../src/gtm_engine/migrations/0006_workflow_persistence.sql) is additive and backward compatible. It creates:

- `workflow_orchestration`: one-to-one with an existing `workflow_runs` record. It stores the validated request JSON, approved rules path and SHA-256 fingerprint, plan fingerprint, offline-only execution mode, optional unique idempotency key, cancellation flag, resume counters, safe error metadata, and UTC timestamps.
- `workflow_stage_checkpoints`: nine workflow-scoped stage rows linked to the orchestration record, with stage order, state, attempt count, checkpoint JSON, safe error JSON, and UTC timestamps. It has no company ID and does not weaken any company/project/contact foreign key.

The migration does not rewrite or delete `workflow_runs`, `workflow_steps`, evidence, qualification, enrichment, verification, or QA records. It advances the schema to version 6. Initialization is transactional; migration tests cover v1→v6 and v5→v6 using temporary databases, repeat initialization, and rollback after an intentionally incomplete v6 migration. The populated pilot database is not migrated.

Workflow creation uses `BEGIN IMMEDIATE`, inserts the run, orchestration record, and all Pending stage rows atomically. The idempotency key is optional. Reuse with the same request returns the existing plan; reuse with different request or rules fingerprints is rejected. SQLite uniqueness and the write lock protect concurrent duplicate submissions. A database busy/lock error is returned as a structured safe error; no automatic database retry is attempted.

## State and checkpoint rules

Each new persisted plan starts with all nine stages Pending. A plan checkpoint stores request/configuration fingerprints and dependencies. `save_safe_checkpoint()` can record only allowlisted plan-validation metadata for a Pending stage; it does not accept caller JSON or `StageOutput` objects.

The existing in-memory state matrix remains: Pending may move to Processing, Needs Review, or Failed; Processing may move to Needs Review or Failed. The migration enforces valid stage transitions and immutable stage identity. Completed checkpoints are blocked by database triggers because Phase 10.3 has no trusted executor that can prove completed work. The orchestrator run itself is also blocked from changing to Completed. A serialized StageOutput or caller-supplied status cannot certify execution.

`status` validates the stored request, fingerprints, checkpoint JSON, and ordered stage list before returning it. Corrupt or mismatched checkpoint data is rejected. The configuration digest is calculated from the approved JSON rules file; resume re-loads and validates the current rules, then compares both rules and plan fingerprints.

## Resume behavior

`resume` runs under `BEGIN IMMEDIATE` and checks the saved plan, current ICP configuration, cancellation flag, stage order, dependencies, and state. It never accepts authorization Booleans or StageOutput values. An interrupted Processing stage requires manual reconciliation and is not retried. A forged Completed state, Failed/Needs Review stage, stale rules file, cancelled workflow, or corrupt checkpoint blocks automatic resume.

For a valid plan whose stages are Pending, resume records its attempt and returns `unsupported_resume_operation`: no business-stage executor is implemented, so it performs no stage work. Concurrent resume calls serialize in SQLite; because this phase cannot execute a stage, they cannot duplicate provider or business work. A later task must add atomic stage claims and trusted service adapters before resume can continue execution.

## Cooperative cancellation

`stop` sets a monotonic cancellation flag in a transaction. Repeated requests are idempotent. It preserves stage rows, including any Processing state, and prevents this resume interface from continuing. Because the legacy run-status check has no Cancelled value, storage keeps `workflow_runs.workflow_status` at Needs Review and the status command derives effective state `Cancelled` from the cancellation flag.

This is a cooperative stop request, not force termination of a process. The schema rejects a new Processing claim after the cancellation flag is set; a future executor must still check cancellation before dispatching any external call in the same controlled operation. An in-flight external request must be reconciled for result and cost; a stop request cannot establish that it was not billed or undo it. The current implementation has no in-flight stage execution.

## CLI

Run from the repository root with the project source directory on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "src"
python -m gtm_engine.workflow --help
python -m gtm_engine.workflow run --geography "Pacific Northwest" --target-count 5 --dry-run
python -c "from gtm_engine.database import initialize_database; initialize_database(r'D:\temp\workflow-v6.db')"
python -m gtm_engine.workflow create-plan --database "D:\temp\workflow-v6.db" --geography "Pacific Northwest" --target-count 5 --idempotency-key "example-plan-001"
python -m gtm_engine.workflow status <workflow-uuid> --database "D:\temp\workflow-v6.db"
python -m gtm_engine.workflow resume <workflow-uuid> --database "D:\temp\workflow-v6.db"
python -m gtm_engine.workflow stop <workflow-uuid> --database "D:\temp\workflow-v6.db"
```

`run` remains a non-persisting dry run; omitting `--dry-run` is denied. `create-plan` requires an existing schema-v6 database and explicitly stores a plan, not execution. It does not auto-migrate a database. Create or migrate a disposable/local database separately through the reviewed database initialization workflow before using it. The protected pilot database path is rejected.

`status` returns structured state and checkpoints. `resume` returns exit code 4 when safe continuation is unavailable, and never claims a resumed stage ran. Invalid requests/IDs/database/schema/checkpoints return structured errors. `stop` returns success for a new or repeated cancellation request. No CLI command enables production execution.

## Authorization, providers, and idempotency limits

Persisting a plan is a local database operation and does not authorize any later business action. Production qualification, contact discovery, enrichment, verification, export readiness, paid tools, CRM import, and outbound communication retain their existing guards. The workflow package does not instantiate providers, adapt service callables, or inject test fixtures.

Creation is idempotent only when the caller supplies an idempotency key; calls without a key intentionally create distinct plans even when their requests match. Stage writes are atomic with plan creation. Resume calls serialize but do not claim stages because no execution is supported. There is no durable event log for every status read or repeated stop request; the current model stores the latest cancellation and resume counters. SQLite triggers prevent deletion of orchestration/stage rows, freeze request and stage identity fields, enforce state transitions, and block completion claims. Safe checkpoint metadata and operational counters remain mutable, so this is not append-only workflow history or cryptographic immutability against a person with direct database-file access.

## Verification and remaining work

Offline tests cover plan creation/readback, workflow-level discovery without company ID, safe checkpoints, idempotency, stale rules, forged completion, corruption, interrupted Processing, concurrent resumes, stop/repeated stop/stop during Processing, protected pilot path, CLI round-trip, v1→v6 and v5→v6 migration, rollback, and repeat initialization. All use temporary databases and synthetic values.

Remaining work before execution:

1. Add explicit adapters to existing business-stage services only after each provider, evidence, authorization, and budget boundary is independently verified.
2. Add authenticated operator controls and trusted reviewer handoffs; a workflow ID is not authorization.
3. Add atomic stage claims and trusted completion receipts based on actual persisted service results.
4. Reconcile interrupted provider side effects and unknown cost before any retry; keep paid calls disabled without a shared bounded campaign budget.
5. Add durable event history, operational logging/retention controls, and deployment-level database backup/restore procedures.
6. Keep Contact Discovery, qualification finalization, enrichment, verification, export, CRM import, and outreach blocked until their production authorization requirements are met.
