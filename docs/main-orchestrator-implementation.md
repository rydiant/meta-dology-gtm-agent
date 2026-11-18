# Phase 10.2 — Main Orchestrator Foundation

## Implemented boundary

This task adds shared workflow contracts, a conservative in-memory coordinator, and a dry-run-only CLI. It does **not** execute the lead-generation stages, persist workflow state, change the database schema, invoke providers, approve qualification, or publish CRM-ready records. `WorkflowCoordinator` accepts no provider registry, test fixture, database path, authenticator, approval Boolean, or caller-supplied final status.

The existing workflow tables remain unchanged. `workflow_runs` can represent workflow-level state without a company ID; `workflow_steps.company_id` is required, so no discovery step is written before a real company exists. Task 10.2 does not write a workflow run at all. The coordinator returns a non-persisted in-memory result (`persisted: false`). No fake/sentinel company IDs are used.

## Modules

- `src/gtm_engine/workflow/models.py` — typed geography, ICP configuration reference, request, execution mode, stage/input/output/outcome, workflow state/result, review result, and structured error contracts. It contains no approval field. Completed-stage outputs require persisted record IDs, evidence references, a SHA-256 snapshot fingerprint, and stage-specific attributes.
- `src/gtm_engine/workflow/adapters.py` — internal blocker-only production stage adapters. It does not construct live provider clients or test fixtures. Current stage blockers are returned as typed errors and `Needs Review` outcomes.
- `src/gtm_engine/workflow/coordinator.py` — defines the nine-stage order/dependency graph, creates workflow-scoped discovery input without `company_id`, validates the approved rules reference, returns dry-run plans, and halts production-mode requests at the first blocked stage. Downstream stages stay `Pending` and identify the upstream blocker.
- `src/gtm_engine/workflow/cli.py` and `__main__.py` — argparse-based CLI for help and non-persistent dry-run planning only.
- `tests/test_workflow_orchestrator.py` — offline tests of request/config validation, stage order/handoffs, status transitions, sanitized errors, CLI behavior, and absence of external calls/persistence.

## Contract schemas

The Python dataclasses/enums in `workflow.models` are the canonical contracts; they are not yet a versioned wire protocol or persisted schema.

| Contract | Fields and types |
|---|---|
| `WorkflowRequest` | `geography: TargetGeography`; `target_company_count: int > 0`; `icp_config: ICPConfigurationReference`; `execution_mode: ExecutionMode`; `project_types: tuple[str, ...]`. There are no authorization, reviewer, approved-result, or test-fixture fields. |
| `TargetGeography` | `value: str`, canonicalized to United States, one of the 50 US states, or a recognized US region. `US`/`USA` normalize to United States. |
| `ICPConfigurationReference` | `path: str`, must resolve to an existing JSON file within repository `config/`; rules are loaded through `qualification.rules.load_rules()` and must satisfy existing business invariants. |
| `StageInput` | `workflow_id: str`; `stage_id: StageId`; `company_id: str \| None`; `payload: Mapping[str, Any]`. Discovery is workflow-scoped and rejects a company ID. The planner leaves company IDs null for all not-yet-run stages. |
| `StageOutput` | `stage_id: StageId`; `record_ids: tuple[str, ...]`; `evidence_refs: tuple[str, ...]`; `snapshot_fingerprint: str \| None` (must be 64 hex characters to complete); `attributes: Mapping[str, Any]`. Record IDs must be unique, evidence references non-empty, stage-specific record-ID attributes must match `record_ids`, and fingerprints/file hashes are format-checked structurally. |
| `StageOutcome` | `stage_id: StageId`; `state: WorkflowState`; `stage_input: StageInput`; optional `output: StageOutput`; `errors: tuple[WorkflowError, ...]`; optional `review: ReviewRequiredResult`; optional note. `Completed` requires matching stage output with IDs, evidence, fingerprint, and required attributes. |
| `WorkflowError` | `category: ErrorCategory`; `code: str`; sanitized, length-limited `message: str`; optional `stage_id`; `retryable: bool`. Categories are invalid request, missing stage input, unauthorized stage, provider unavailable, evidence insufficient, contract mismatch, and unexpected internal error. |
| `ReviewRequiredResult` | `stage_id: StageId`; `reason_code: str`; explanation; tuple of required information. It does not authorize or approve anything. |
| `WorkflowResult` | `workflow_id: str`; `state: WorkflowState`; original request; ordered tuple of stage outcomes; tuple of errors; `persisted: bool` (false in this foundation). `Completed` requires all nine stages to be completed in order and no workflow-level errors. |

The transition matrix is `Pending -> Processing/Needs Review/Failed` and `Processing -> Completed/Needs Review/Failed`. Needs Review, Failed, and Completed are terminal in this task; there is no retry, resume, or cancellation API. Completion validation is structural and is not an authorization mechanism.

The adapters intentionally do not call the underlying service functions because discovery and its prerequisites cannot be connected safely in the current production configuration. The actual callable inventory is in [`main-orchestrator-design.md`](main-orchestrator-design.md). In summary, existing callables include `DeeplineCliAdapter.discover`, `research_projects`, `evaluate_company`, `QualificationReviewService`, `discover_contacts`, `enrich_contact_email`, `verify_email_candidate`, `assess_database` / `export_ready_queue`, and `export_csvs`. This foundation references those contracts but does not claim any is wired into automatic execution.

## CLI

Run commands from the repository root with `src` on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "src"
python -m gtm_engine.workflow --help
python -m gtm_engine.workflow run --geography US --target-count 5 --dry-run
```

The second command validates the requested US geography, positive company count, and approved ICP rules file. It prints JSON with workflow ID, request, all nine stages, `Pending` states, null outputs, and notes that stages were not executed. It makes no database writes or external calls. The only other option is to name project types with repeated `--project-type` arguments. `--icp-config` accepts an existing JSON reference under repository `config/`; the qualification rules loader checks required ICP invariants, so arbitrary qualification overrides are rejected.

Omitting `--dry-run` returns a structured `production_execution_disabled` error and exit code 3. There is no live switch, provider option, resume, cancel, or status command. `ExecutionMode.PRODUCTION` exists in the shared model for explicit reporting, but the coordinator reaches only the blocker-only discovery adapter and returns `Needs Review`; it cannot call a provider. `ExecutionMode.SYNTHETIC_TEST` is rejected by the production coordinator. Test fixtures and authorization mocks are confined to isolated tests in other phase-specific modules; this package provides no injection point for them.

## Stage outcomes and current blockers

| Stage | Current foundation behavior |
|---|---|
| Company discovery | Dry-run: `Pending`, not executed. Production-mode coordinator: `Needs Review`, `PROVIDER_UNAVAILABLE`; no Deepline CLI or provider call. Search snippets would still require identity, US presence, direct development, and evidence review. |
| Project research | Remains `Pending` after upstream discovery is blocked. No company ID is fabricated and no research provider is invoked. Existing `DisabledProvider` remains unavailable. |
| ICP qualification | Remains `Pending` until a real persisted company/project/evidence input exists. The evaluator is provisional, and qualification persistence remains disabled. |
| Human approval | Not reached in a run. There is no configured trusted reviewer identity or authenticated approval UI; the production authenticator denies. |
| Contact discovery | Not reached. The production eligibility gate and direct repository contact writes remain blocked. |
| Email enrichment | Not reached. Production authorization denies, the provider registry has no live adapters, and no campaign-wide budget exists. |
| Email verification | Not reached. Authorization denies, provider adapter is absent, and price is unverified. |
| Data QA | Not reached because no stage records exist. Existing QA remains a fresh read-only assessment, not an approval mechanism. |
| CSV export | Not reached. Existing export still recomputes QA; completed company/contact rows remain blocked under production policy. |

Dry-run stage `Pending` means “not executed,” never “completed.” In production mode, expected unavailability at discovery is `Needs Review`, not `Failed`; a contract violation or unexpected internal error is a failure. A full workflow cannot become `Completed` unless each stage supplies a validated output contract. That structural check does not grant authorization or persist a business decision.

## Error categories and safeguards

The shared `ErrorCategory` values are `invalid_request`, `missing_required_stage_input`, `unauthorized_stage`, `provider_unavailable`, `evidence_insufficient`, `contract_mismatch`, and `unexpected_internal_error`. Messages are length-limited and redact common bearer/token/credential, URL credential, and email patterns. There are no retries, paid calls, provider fallback, outreach, CRM imports, or database writes in this foundation.

The CLI accepts a reference to the approved rules file, not caller-provided qualification criteria. `config/qualification-rules.json` is loaded through `qualification.rules.load_rules`, which validates the authoritative $5M threshold, eligible stage/value types, subsidiary/JV exclusions, US coverage, and non-mandatory employee preference. No business qualification rule was changed.

## Test coverage and verification

`python -m unittest discover -s tests -v` runs the entire existing suite plus 24 workflow-foundation tests. Workflow tests use no real companies, providers, live auth, or populated pilot writes. They verify CLI help and dry-run, request/geography/config validation, no fake company IDs, ordered dependencies, state transitions, no premature completion, structured/sanitized errors, synthetic-mode rejection, and no execution/persistence from dry-run. Existing Phase 1–9 tests remain in the same suite.

Database safety for this implementation: no connection is opened, no migration is run, no records are written, and no provider registry is loaded during CLI dry-run. Pilot preservation checks are performed separately and must compare the recorded hash before and after any future pilot assessment.

## Remaining work for Tasks 10.3–10.5

1. **Task 10.3 — Service adapters and review pauses:** implement explicit typed adapters for discovery, project research, qualification proposal, trusted human approval handoff, contact discovery, enrichment, verification, QA, and export. Do not enable a stage whose provider, identity, evidence, or authorization requirements remain unmet. Convert real service outputs without inventing missing facts.
2. **Task 10.4 — Persistence, resume, cancellation, budget and operational CLI:** add a reviewed versioned schema only if necessary; support campaign-scoped discovery without fake company IDs, durable event/checkpoint history, atomic claims, idempotency, cancellation, stale-evidence invalidation, authenticated status/resume, and one shared campaign budget with concurrent reservations and unknown-cost recovery. Resume must recheck every current authorization and evidence snapshot.
3. **Task 10.5 — Synthetic end-to-end validation and readiness:** test concurrency, crash windows, cancellation, authorization bypasses, output manifests, and resume with disposable synthetic databases. Conduct a read-only pilot review first. A real-provider pilot requires separately verified sources/pricing, trusted human authorization, approved budget, privacy review, and explicit run-specific authorization.

## Production blockers

- Discovery pricing/cost bounds are unresolved and the live guard remains hard-blocked.
- Project and contact real-source research adapters are not enabled.
- Production reviewer authentication, role provisioning, authenticated UI, qualification finalization, and Contact Discovery authorization are absent/deny-all.
- Enrichment and verification have no enabled production adapters; provider pricing and trusted spending authorization are unresolved. There is no shared multi-contact campaign budget.
- The workflow is in-memory only; no persistent orchestration events, run-level checkpoints, resume, cancellation, or status API is implemented.
- QA/export publication is not orchestrated; the four CSV replacements are not atomic as a bundle; no manifest-based CRM import exists.
- No outbound messaging or production deployment/monitoring/retention controls are enabled.
