# Main GTM Orchestrator — Offline stage execution

The CLI plans nine stages, persists plans on request, reports status, validates resume attempts and records cooperative stop requests. The Python API executes three offline stages on supplied business records. A workflow can start with a NULL company ID. The first company ID comes from the discovery service's insert.

Workflow operations require an existing schema v8 database with the reviewed v7 receipt guard. The executor rejects the populated pilot, missing files, older schemas and databases without that guard.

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

Discovery binds company rows and company-level sources. Research and qualification also bind the companies' projects and evidence membership. Status, execution and resume reject stale snapshots after changes to a protected row or to membership within that stage's scope. Adding project-linked evidence during successful research preserves the earlier discovery receipt. Receipts issued on v8 fingerprint upstream inputs separately from final decision fields and contact-linked evidence. These downstream writes do not change the upstream input snapshot. Existing v7 receipts keep their original fingerprint scope and validation rules.

The worker registers a connection-local SQLite function restricted to the specific result after the service returns. Ordinary repository connections cannot issue receipts. Triggers prevent replacement of existing stages and freeze finalized checkpoints. These guarantees assume trusted application code and file access controls. A privileged database editor or code running inside the worker can alter the trust boundary.

Even a provisional Qualified result leaves the run in Needs Review at Human Approval. The production executor validates the saved plan before rejecting a downstream dispatch. It cannot claim those stages or write their receipts.

## Downstream service handoffs

The disposable integration harness calls all six handoffs in sequence after the first three durable stages. Fixtures for review, providers and billing are installed at existing service boundaries under tests. The harness has no CLI entry point or downstream receipt writer.

| Handoff | Adapter behavior |
|---|---|
| Human Approval | Requires a company from the current qualification receipt, the installed contact gate and a current Qualified decision from the existing review service. The decision is re-evaluated against current rules and evidence. The harness uses a simulated authenticated reviewer through the existing review service. Production reviewer authorization denies approval. |
| Decision-Maker Discovery | Runs existing discovery and persists only accepted results through its guarded contact repository. The service checks the saved employer and role against separate source assertions and uses existing duplicate handling. Contact evidence changes the current review-service snapshot, so the harness obtains a fresh decision before proceeding. |
| Email Enrichment | Runs the existing waterfall on a stored contact using its configured provider order and maximum of three invocations. Candidate and attempt history stay separate from the contact email field. |
| Email Verification | Binds the stored candidate to the expected company and contact, then calls the independent verifier. Invalid is rejected. Risky and Unknown are held. Valid still requires a trusted ownership approval before advancing. |
| Data Quality | Assesses saved, scoped records with current qualification, identity, evidence, verification and ownership checks. A stale company decision prevents contact export readiness. Phase 10.4A persistence leaves some structured QA evidence unavailable, so an approved fictional company can still require review. |
| CSV Export | Restricts extraction to companies in the workflow receipt and runs fresh QA and eligibility checks. All four format files retain their original columns and the provider audit remains separate. Files are replaced individually. The integration test generates a review export with zero verified contacts. |

## Shared budget simulation and recovery

Schema v8 adds a single simulation budget per workflow for enrichment and verification. The synthetic adapters exercise the ledger alongside the services' existing contact-level controls. Only the workflow ledger represents total simulated campaign exposure. Contact-level reservations and attempt costs enforce service limits and retain provenance independently.

Amounts are integer USD microdollars. The immutable workflow ceiling is at most $2 and the simulation policy holds the full provider-specific call bound before dispatch. A missing or unknown simulated price blocks a reservation. A SQLite immediate transaction serializes reservations across workers. A known reconciled cost takes the place of its hold. An unknown cost stays NULL and retains the full hold. A recorded cost above its bound prevents further reservations and starts.

| Provider operation state | Recovery meaning |
|---|---|
| Planned | A stable workflow, stage, contact, provider and input fingerprint identifies the operation. No exposure has been reserved. |
| Reserved | Full call exposure counts against the workflow. The operation has not crossed the invocation boundary. |
| Invocation started | The single-use dispatch claim is durable. A crash here leaves the outcome unresolved. |
| Result received | A result is available. Cost remains unknown until reconciliation. |
| Outcome uncertain | An invocation may have charged. The reservation remains held and the key cannot start again. |
| Reconciled | A separate simulation evidence reader supplied a cost. The ledger accepts no cost argument from the caller. |
| Finalized | The operation and its reconciled cost are retained. |

Stop and dispatch claims serialize in SQLite. After a committed stop, the ledger denies new reservations and dispatch claims. A started operation may still need result recovery and reconciliation. No code retries an unresolved operation or automatically releases a reservation. The default evidence reader has no settlement source. Only tests provide simulated charge evidence. The ledger neither grants spending authority nor calls a provider.

Real reconciliation needs an authenticated provider charge record or authenticated confirmation that the provider did not bill. The record must identify the provider account and operation, bind to the original provider request, and include the exact amount and currency. Keep the hold if the statement is missing, provisional or ambiguous. The current simulation uses integer USD microdollars and does not convert foreign currencies.

Production dispatch, live pricing and billing evidence, authenticated review and ownership approval, and durable downstream checkpoints remain open. Workflow status retains the first three receipts and shows downstream stages as Pending.

## CLI

Run from the repository root with the project source directory on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "src"
python -m gtm_engine.workflow --help
python -m gtm_engine.workflow run --geography "Pacific Northwest" --target-count 5 --dry-run
python -c "from gtm_engine.database import initialize_database; initialize_database(r'D:\temp\workflow-v8.db')"
python -m gtm_engine.workflow create-plan --database "D:\temp\workflow-v8.db" --geography "Pacific Northwest" --target-count 5 --idempotency-key "example-plan-001"
python -m gtm_engine.workflow status <workflow-uuid> --database "D:\temp\workflow-v8.db"
python -m gtm_engine.workflow resume <workflow-uuid> --database "D:\temp\workflow-v8.db"
python -m gtm_engine.workflow stop <workflow-uuid> --database "D:\temp\workflow-v8.db"
```

`run` remains a non-persisting dry run. Omitting `--dry-run` returns a denial. `create-plan` requires an existing schema v8 database and stores the plan. Initialize or migrate a disposable database separately through the reviewed database initialization workflow. The populated pilot path is rejected.

`status` returns structured state and checkpoints. `resume` returns exit code 4 when safe continuation is unavailable, and never claims a resumed stage ran. Invalid requests/IDs/database/schema/checkpoints return structured errors. `stop` returns success for a new or repeated cancellation request. No CLI command enables production execution.
