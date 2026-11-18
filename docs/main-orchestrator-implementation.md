# Main GTM Orchestrator — Offline stage execution

The CLI plans nine stages, persists plans on request, reports status, validates resume attempts and records cooperative stop requests. The Python API executes three offline stages on supplied business records. A workflow can start with a NULL company ID. The first company ID comes from the discovery service's insert.

Workflow operations require an existing database with the reviewed v7 receipt guard. The executor rejects the populated pilot, missing files, older schemas and earlier experimental v7 databases without that guard. Preserve experimental databases separately for review.

## Services and provenance

Call `execute_workflow_stage(database_path, workflow_id, stage_id, ...)` once per stage. Each call accepts one input bundle.

| Stage | Input | Service and durable output |
|---|---|---|
| Company Discovery | `discovery_records` containing `PilotRecord` and `PilotEvidence` values | `build_pilot_report` classifies the supplied records. `persist_pilot_report` saves reviewed candidates and eligible review rows with their linked evidence. Confirmed duplicates are excluded. |
| Project Research | `project_records_by_company` keyed by IDs from the discovery receipt | `research_projects` reads the company anchor and uses an internal provider that returns the supplied rows. `persist_reviewed_projects` saves reviewed, supported projects and evidence. Missing bundles, unreviewed records and conflicts hold the stage for review. Valid partial records remain traceable in its review receipt. |
| Provisional ICP Qualification | `qualification_facts_by_company` keyed by discovered company ID | `evaluate_company` evaluates the current rules on saved evidence and the proposed facts. The receipt preserves each provisional outcome, assessment trust, missing information and supporting references. The company qualification field stays untouched. |

The receipts identify caller-supplied source assertions, including their reported retrieval times. The executor fetches zero URLs and authenticates no reviewer. A source link or review Boolean cannot approve a company. Narrow geographic requests require the reported location to identify the state or region. State names and postal abbreviations are accepted. Ambiguous or unlabeled regions stay in review. Project categories are checked during research. Discovery's pilot record contains no structured project type.

## Persistence, cancellation and recovery

Schema v6 provides `workflow_orchestration` and nine ordered `workflow_stage_checkpoints` per run. Optional plan idempotency keys bind a repeated submission to the same request and rules. Unkeyed submissions create distinct plans. Legacy company-scoped workflow steps have their own recovery protocol.

[Migration v7](../src/gtm_engine/migrations/0007_trusted_stage_receipts.sql) adds one immutable execution receipt per workflow and supported stage. The worker uses two transactions.

1. Validate the plan, current rules, dependencies and cancellation, then commit the Pending → Processing claim.
2. Acquire the SQLite write lock again and recheck the claim, rules and stop flag. Invoke the service. Its business rows, receipt, stage checkpoint and run status all commit together. Both business writers still support standalone calls with post-commit readback. Inside the workflow they use the caller transaction for readback and a fresh status read follows commit.

| Interruption or concurrent request | Durable outcome |
|---|---|
| Before the claim commits | Stage stays Pending. |
| After claim, before the second commit | Stage stays Processing. SQLite rolls back all work in the second transaction, including projects for earlier companies in the same batch. Resume reports reconciliation is required. |
| Response lost after the second commit | Status can read the recorded outcome. A second submission cannot repeat that stage. |
| Stop commits between claim and dispatch | Cancelled run. Service dispatch is blocked. |
| Stop overlaps an active write transaction | The existing writer can finish first. A committed stop preserves the resulting receipt and blocks future claims. A busy error means cancellation has not been confirmed. |

A successful stop stores Needs Review and derives effective Cancelled from a monotonic flag. A stop can still be recorded after an evidence change. Repeated stops are idempotent. Resume checks the current rules and stored checkpoints. It never starts a service or reuses an old input bundle. A Processing claim has no automatic reset. Safe plan metadata can be saved for a Pending stage only. An interrupted claim requires operator reconciliation.

## Receipt validation and production boundary

Discovery binds company rows and company-level sources. Research and qualification also bind the companies' projects and evidence membership. Status, execution and resume reject stale snapshots after changes to a protected row or to membership within that stage's scope. Adding project-linked evidence during successful research preserves the earlier discovery receipt.

The worker registers a connection-local SQLite function restricted to the specific result after the service returns. Ordinary repository connections cannot issue receipts. Triggers prevent replacement of existing stages and freeze finalized checkpoints. These guarantees assume trusted application code and file access controls. A privileged database editor or code running inside the worker can alter the trust boundary.

Even a provisional Qualified result leaves the run in Needs Review at Human Approval. Production approval, contact discovery, email enrichment, verification, export promotion, outreach and CRM import remain blocked. Read-only QA can assess saved rows independently. Future work includes authenticated human review, an operator procedure for interrupted claims and a separate authorization and budget system for any live provider execution.

## CLI

Run from the repository root with the project source directory on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "src"
python -m gtm_engine.workflow --help
python -m gtm_engine.workflow run --geography "Pacific Northwest" --target-count 5 --dry-run
python -c "from gtm_engine.database import initialize_database; initialize_database(r'D:\temp\workflow-v7.db')"
python -m gtm_engine.workflow create-plan --database "D:\temp\workflow-v7.db" --geography "Pacific Northwest" --target-count 5 --idempotency-key "example-plan-001"
python -m gtm_engine.workflow status <workflow-uuid> --database "D:\temp\workflow-v7.db"
python -m gtm_engine.workflow resume <workflow-uuid> --database "D:\temp\workflow-v7.db"
python -m gtm_engine.workflow stop <workflow-uuid> --database "D:\temp\workflow-v7.db"
```

`run` remains a non-persisting dry run; omitting `--dry-run` is denied. `create-plan` requires an existing schema-v7 database and explicitly stores a plan, not execution. It does not auto-migrate a database. Create or migrate a disposable/local database separately through the reviewed database initialization workflow before using it. The protected pilot database path is rejected.

`status` returns structured state and checkpoints. `resume` returns exit code 4 when safe continuation is unavailable, and never claims a resumed stage ran. Invalid requests/IDs/database/schema/checkpoints return structured errors. `stop` returns success for a new or repeated cancellation request. No CLI command enables production execution.
