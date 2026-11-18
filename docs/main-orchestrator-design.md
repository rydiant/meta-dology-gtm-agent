# Phase 10.1 — Main Lead Generation Orchestrator Design

## Status and scope

This document records the architecture audit and future workflow. Task 10.2 has since added shared contracts, an in-memory dry-run planner, and a blocker-only production coordinator; those additions do not execute an end-to-end company campaign. The CLI remains dry-run only. Skills are instruction files for Codex; they are not executable pipeline stages. Deepline catalog metadata is not a Python integration.

Business facts and ICP qualification remain governed by [`business-context.md`](business-context.md). Paid execution remains $0 by default under [`AGENTS.md`](../AGENTS.md). Current production qualification, contact, enrichment, verification, and completed-export authorization boundaries remain deny-all.

## Proposed architecture

```mermaid
flowchart LR
  CLI[Proposed CLI / run request] --> ORCH[Proposed orchestrator]
  ORCH --> DISC[Company discovery]
  DISC --> RESEARCH[Project research]
  RESEARCH --> QUAL[Deterministic ICP evaluation]
  QUAL --> REVIEW[Authenticated human approval]
  REVIEW --> CONTACT[Decision-maker discovery]
  CONTACT --> ENRICH[Email enrichment]
  ENRICH --> VERIFY[Independent email verification]
  VERIFY --> QA[Fresh Data QA]
  QA --> EXPORT[Allowlisted CSV export]
  ORCH <--> WF[(workflow_runs / workflow_steps)]
  DISC -. source records .-> DB[(SQLite records and evidence)]
  RESEARCH -. source records .-> DB
  QUAL -. proposal only .-> DB
  REVIEW -. trusted decision history .-> DB
  CONTACT -. evidence-backed records .-> DB
  ENRICH -. review-only candidates .-> DB
  VERIFY -. append-only results .-> DB
  QA -. fresh read .-> DB
  EXPORT -. local files .-> OUT[Versioned export bundle - proposed]
```

Arrows show the **proposed** order, not available automatic integrations. Any pause at review, authorization, or evidence validation is a terminal checkpoint for that run until an explicitly authorized resume. Resume must re-run current gates; it must never infer approval from an old checkpoint.

## Actual stage interfaces and contracts

| Stage | Implemented callable and contract | Evidence, persistence, errors, idempotency, external behavior |
|---|---|---|
| Company discovery | `gtm_engine.discovery.DeeplineCliAdapter.discover(request: DiscoveryInput, *, authorization: RunAuthorization \| None = None, accessed_at: datetime \| None = None) -> DiscoveryResult`. `DiscoveryInput` requires positive `target_count`; geography defaults to United States, industry to real estate development, project types to an empty tuple. | The connector constructs the documented Serper CLI request and normalizes results to `candidates`, `review_items`, `errors`, and `notes`; provider snippets remain unverified review items, not evidence-backed candidates. No database persistence. The live switch defaults off; cost-basis and budget-controller guards remain false, so actual execution is blocked. No retry or fallback. `discovery.pilot.build_pilot_report(records, target_count, ...)` and `persist_pilot_report(report, db_path)` are separate validated/manual-evidence pilot helpers; neither is an integrated orchestrator. |
| Project research | `gtm_engine.research.research_projects(request: ProjectResearchInput, provider: ProjectResearchProvider, *, db_path=None, reviewed_project_keys=()) -> ProjectResearchReport`; write path is `persist_reviewed_projects(report, *, db_path) -> dict`. | Requires a known, exact company anchor and source-backed project/developer facts; incomplete, conflicting, mismatched, or unreviewed records route to review. Persistence rechecks evidence/identity, rejects duplicates, is transactional, and does not assign qualification. `DisabledProvider` is the default-safe option; `FixtureProvider` is for synthetic tests. There is no live project-research connector/router. Returned records contain source URLs, access/publication metadata and value metadata; schema v1 pilot does not represent all of that structure. |
| ICP evaluation | `gtm_engine.qualification.engine.evaluate_company(company_id, *, db_path, reviewed_facts=(), rules=None, evaluated_at=None) -> dict`; pure evaluator `evaluate_qualification(company, projects, evidence, reviewed_facts, *, rules=None, evaluated_at=None) -> dict`. | Reads saved company/project/source evidence and configured rules. One single project must independently satisfy project rules; separate projects cannot be combined. Caller-provided reviewed facts are proposals, not authenticated review. Evaluation remains provisional / `Needs Review`; `persist_qualification()` refuses writes. `QualificationReviewService.submit_review_request(...)` can create pending review requests; `approve()` is bound to its deny-all production authenticator. Human authorization is not available in production. |
| Human approval | `QualificationReviewService` exposes `submit_review_request`, `get_review_packet`, `list_pending_review_packets`, `decision_history`, `approve`, `reject`, `request_more_evidence`, and `invalidate_active_decision`. | Append-only review/decision history exists in schema v2; current rules and evidence are re-evaluated and stale packets rejected. There is no configured identity provider, authenticated application, reviewer provisioning, or production reviewer. The offline HTML review report is read-only and has no approval endpoint. Do not fabricate approval or use a test authenticator outside disposable tests. |
| Decision-maker discovery | `gtm_engine.contacts.service.discover_contacts(request: dict, *, db_path, provider=None, evidence_by_profile=None, today=None) -> dict`; candidate write boundary is `persist_contact_candidate(candidate, *, db_path, today=None) -> dict`. | Employer identity, person identity, role, freshness, duplicate handling and source evidence are assessed. Default provider is disabled; fixture provider is synthetic. `can_discover_contacts()` returns false in production, and direct repository writes enforce the gate. No real people search is integrated. Provider output must not supply trusted email or phone data. |
| Email enrichment | `gtm_engine.enrichment.service.enrich_contact_email(request: dict, *, db_path) -> dict`; registry via `get_provider_registry()`. | The workflow selects from configured tool specs, records attempt/event history and candidate email separately from contact email, and applies per-contact reservations and an invocation cap. Candidate outcomes remain review-only. Current authorization returns deny; provider registry has no enabled live adapter and prices are unresolved. No campaign-wide shared budget exists. |
| Email verification | `gtm_engine.verification.service.verify_email_candidate(candidate_id, *, db_path) -> dict`; registry via `get_verification_provider_registry()`. | Requires a saved candidate, contact eligibility, identity evidence, provider contract, verified price, enabled adapter, trusted authorization and budget reservation. Current authorization returns `None`; provider adapter is absent/disabled and price is unverified, so no real call is possible. Results normalize to Valid/Invalid/Risky/Unknown; Valid alone is not identity/ownership approval or contact advancement. Results are append-only. |
| Data QA | `gtm_engine.quality.engine.assess_database(*, db_path) -> QAReport`; `export_ready_queue(*, db_path) -> tuple[QARecord, ...]`; optional historical persistence `persist_quality_run(*, db_path) -> QAReport`. | Recomputes current record-level QA from saved evidence and authorization state. It does not approve, repair, or promote records. Missing/conflicting evidence routes to `NEEDS_REVIEW`; definitive failures can be `NOT_ELIGIBLE`. Persisted runs are audit history, not authorization. Queue eligibility is re-evaluated on access. |
| CSV export | `gtm_engine.export.export_csvs(*, db_path=None, output_dir=None) -> ExportResult`. | Reads current QA and its queue, checks snapshot consistency before and after extraction, then writes four allowlisted CSVs. Completed company/contact exports are empty under current production gates. Individual files use same-directory temporary files and atomic replace, but the four-file bundle is not atomic as a set. There is no manifest/versioned bundle or CRM import. |

All stage errors should be treated as typed/structured where available; research and provider errors may otherwise appear in report dictionaries or exceptions. The future orchestrator must normalize these into workflow-level error codes without persisting raw provider payloads, credentials, or unnecessary personal data.

### Contract details by stage

- **Discovery:** Inputs are `DiscoveryInput` plus optional `RunAuthorization` and an access timestamp. Output is a `DiscoveryResult` dataclass / `as_dict()` mapping containing company-like candidates and review items, not persisted `Company` rows. `DeeplineCliAdapter` uses the local Deepline CLI through a mockable subprocess runner, but its live flag defaults off and independent pricing/budget guard constants hard-block it. CLI/provider errors are `DiscoveryError` categories. There is no persisted invocation idempotency or dedupe across runs; normalization only removes/flags duplicates within the returned response. No external request is made in the current production configuration.
- **Research:** Inputs are a `ProjectResearchInput` dataclass (`company_id`, anchored company name, optional website/geography, project type/stage tuples, positive target count), a `ProjectResearchProvider`, optional DB path, and optional reviewed name/location keys. Output is `ProjectResearchReport` with verified-proposal projects, review items, duplicate details, errors, and no qualification status. The injected provider is a dependency; `DisabledProvider` throws `ProviderUnavailable`, while `FixtureProvider` returns test rows. Company mismatch and invalid response are report errors; malformed items are reported; ambiguous/conflicting items are held. Existing name/location dedupe and persistence constraints provide record-level duplicate protection, but there is no cross-run request idempotency key. No source fetch is implemented by the research service itself.
- **Qualification / review:** Evaluator input is mappings for company, project, evidence, and reviewed fact assertions plus optional rules and evaluation time; output is a dictionary containing proposal status, reasons, missing information, rules/evidence fingerprints, and project-level results. `evaluate_company` loads the DB view. Submission requires company ID, reviewed-facts iterable, and idempotency key; it persists a pending request, not final qualification. Reuse of the same company/key with changed proposal data is rejected. Stale evidence/rules, missing evidence, or Needs Review block approval. Auth errors are denied by the internal production authenticator; there is no production human identity integration or retryable finalization path.
- **Contact discovery:** Inputs are an untyped request mapping and required DB path, optionally a `PeopleProvider`, profile-keyed evidence mappings, and evaluation date. Output is a dictionary report of candidates, review items, duplicates, and errors. `DisabledPeopleProvider` is the safe provider; `FixturePeopleProvider` is synthetic. The service checks existing company and contact eligibility before research/persistence; production qualification gate denies. Evidence mismatch and uncertain current employment go to review. Repository/person dedupe protects saved identities, but there is no end-to-end run key. A non-disabled provider would be an injected dependency; none is enabled as a production source.
- **Enrichment:** Input is a request mapping and database path (the service resolves contact/run scope itself); output is a structured run summary with status, stop reason, attempt/event details, and review-only candidates. Dependencies include provider specs/registry, fail-closed authorization, per-contact budget controller, validation, and SQLite history. Missing inputs, duplicate attempts, budget failures, provider errors, rate limits, timeout/unknown cost, and conflicting results stop or route to review; retry/fallback behavior is bounded and does not override terminal authorization/budget failures. Run/attempt input fingerprints provide within-run replay checks, but not one shared campaign budget/idempotency scope. The provider adapter protocol exists but registry has no enabled live implementation.
- **Verification:** Input is stored `candidate_id` and DB path; output is a structured verification summary/status. It depends on saved candidate context, identity evidence, contact eligibility, provider spec/registry, trusted authorization, shared budget reservation and append-only persistence. Missing candidate, invalid context, denied authorization, price/provider unavailable, duplicate/interrupted request, timeout/rate limit/auth/provider errors return a blocked or Unknown result; there are no autonomous retries. A deterministic idempotency key binds candidate, provider/tool, input/evidence fingerprints, policy, and authorization reference. Current production auth and provider setup make this path non-executable.
- **QA:** Input is a database path and current source rows; `assess_database` returns a `QAReport` containing timestamped record-level `QARecord`s and counts; `export_ready_queue` returns a tuple of eligible records. QA is local/offline, reads current qualification/evidence/contact/enrichment/verification state, and does no external research or provider invocation. It is deterministic for a fixed snapshot; persisted QA runs are append-only history but are not reused to authorize later processing. Invalid/missing/conflicting evidence becomes issue codes and review/exclusion rather than fabricated data.
- **Export:** Input is optional database path and optional local output directory; output is `ExportResult` with directory, evaluation timestamp and artifact filename/path/row counts. It depends on fresh QA/queue calculations, read-only SQLite records, stable allowlists and local filesystem. Snapshot/queue mismatches or unsafe/incomplete eligible rows raise export errors before publication. Output names and rows are deterministic for unchanged inputs. Each file is replaced atomically; there is no cross-file transaction, bundle idempotency key, or external CRM operation.

## Data contracts and integration gaps

The current durable model is company-centered: company rows, project rows, contact rows, and company/project/contact-linked `source_evidence`; v2 qualification review/decision history; v3 enrichment runs, attempts, events and candidates; v4 verification requests/results; v5 QA run/results. Migrations are `0002_qualification_review.sql` through `0005_data_quality.sql`; the base schema is in `schema.sql`. Migration v1–v5 initialization applies only when explicitly invoked and must not be triggered against the populated pilot without separate approval.

Important contract boundaries:

- Discovery returns normalized search hits that still require official identity, US presence, and direct-development evidence. It has no persistence/identity-verification bridge to the project-research request.
- Research uses an existing `company_id` and returns typed project records. Its `reviewed_project_keys` parameter is an explicit caller assertion, not trusted human authorization. Project research does not fetch pages itself unless a provider implementation is supplied.
- Qualification uses stored sources plus structured `reviewed_facts`; the public production service cannot finalize decisions. A future workflow must separate deterministic proposal, source packet, verified reviewer identity/acknowledgement, and append-only decision.
- Contact discovery accepts a request dictionary rather than a shared typed campaign contract. It has no production provider, and its global qualification gate blocks persistence and research.
- Enrichment expects an existing eligible contact and per-run authorization; it stores candidate emails rather than changing contact email fields. Enrichment attempt data is not a verification input authorization.
- Verification reads the Phase 7 candidate and creates independent verification history. Its production provider, price, authorization, and shared campaign spending path are unavailable. A provider result cannot substitute for person/employer/email-ownership approval.
- QA reads the saved evidence model and revalidates qualification/contact/verification readiness. It does not consume stage return values directly. Export consumes fresh QA results and the current queue, not workflow state.
- There is no common typed `WorkflowContext`, run-level idempotency key across stages, cancellation token, stage registry, provider adapter interface shared across all phases, or campaign-wide budget ledger.

Thus only local components can be called directly today. Real research is not available end-to-end: company search execution is blocked; project and people research have only disabled/fixture provider implementations; enrichment and verification have no enabled production adapter and remain authorization-blocked. No supported workflow can reach a completed export with live data.

## Workflow state machine — proposed

Use existing states `Pending`, `Processing`, `Completed`, `Needs Review`, and `Failed`. A run has a required stage plan and one company-scoped step per stage; campaign-level steps (discovery, budget allocation, final bundle publication) should use a distinct scope or a new schema that supports nullable company IDs per step. Existing `workflow_steps.company_id` is `NOT NULL`, so current tables cannot cleanly represent a discovery step before any company exists. Do not insert a fabricated/sentinel company ID to work around this; represent campaign scope explicitly in a reviewed future schema/design.

| Current step state | Allowed next state | Conditions |
|---|---|---|
| Pending | Processing | Atomic claim with idempotency key and current eligibility checks; no external call before claim and authorization. |
| Processing | Completed | Required output is persisted, linked to evidence, read back, and stage-specific current checks pass. |
| Processing | Needs Review | Missing/conflicting evidence, human approval needed, provider result ambiguous, unknown cost, or stale evidence. Terminal until an authorized review or new evidence creates a new attempt. |
| Processing | Failed | Deterministic internal error or rejected invalid input. Keep safe error category and checkpoint; do not retry blindly. |
| Failed / Needs Review | Pending | Explicit safe retry or human-resolved resubmission, after recomputing current authorization and stage idempotency. Never implicitly on process restart. |
| Completed | — | Immutable completion for that step attempt. Evidence or authorization changes invalidate downstream readiness; append a new step/run or mark dependent work stale, never rewrite historical evidence of completion. |

Proposed execution order: create run and inputs fingerprint; discover organizations; review candidate identity and persist only evidence-backed entities; research projects; evaluate qualification; pause for authenticated human review; discover decision-makers; enrich under a shared campaign ledger; independently verify; recompute QA; prepare and publish a versioned export bundle. Each persisted checkpoint should store IDs and fingerprints, not copies of sensitive source payloads.

**Restart safety:** Existing `resume_workflow()` claims the earliest unfinished step only when it is `Pending` and explicitly marked `safe`; it returns the checkpoint and never executes the step. `recover_stale_workflows()` returns stale safe work to `Pending`, but quarantines default `manual_review` steps in `Needs Review`. These operations do not verify external side effects, auth freshness, or phase-specific state. A future orchestrator must re-open authoritative records and re-evaluate rules, reviewer decision, source evidence, provider authorization, and budget before every resumed stage. Do not replay a provider call just because no result checkpoint exists.

**Duplicates and idempotency:** Use a unique workflow/run idempotency key tied to immutable input/config fingerprints, plus per-stage keys tied to entity ID, stage version, exact evidence fingerprint, provider/tool ID, and authorization scope. Existing workflow uniqueness is `(workflow_run_id, company_id, step_name)` and `(workflow_run_id, company_id, step_order)` only; it does not prevent duplicate campaigns or external side effects across runs. A restart must query provider/attempt history where available and otherwise stop for review.

**Cancellation:** A safe stop is a persisted cancellation request observed between stages and before any provider invocation. Do not interrupt an in-flight paid call and assume it was not billed. Reconcile its result/cost or retain the reservation and route to review. Cancellation is not currently a workflow status; represent it through an explicit event/reason in a future version rather than overloading `Failed` or `Completed`.

## CLI status

Task 10.2 implements `python -m gtm_engine.workflow --help` and the dry-run command shown below. These commands create an in-memory plan only. The following status/resume/cancel commands remain a **design only** and do not work until later tasks implement them:

```powershell
# Proposed: create a non-live run from the approved rules file
python -m gtm_engine.orchestrator run `
  --geography "United States" `
  --icp-config config/qualification-rules.json `
  --target-companies 25 `
  --dry-run

# Proposed: inspect durable status or request a safe stop
python -m gtm_engine.orchestrator status --workflow-id <id>
python -m gtm_engine.orchestrator cancel --workflow-id <id>

# Proposed: resume only after safe checkpoint and current checks pass
python -m gtm_engine.orchestrator resume --workflow-id <id>
```

CLI requirements: dry-run is default; paid/live execution is an explicit separate option that still requires trusted run authorization and code-level budget checks; never accept `--authorized`, `--reviewed`, a reviewer identity, a final qualification result, or arbitrary provider cost as proof of approval. Status output should redact private evidence and contacts. A CLI command can request cancellation but must not delete history or force-reset steps.

## Authorization and shared spending boundary

The qualification reviewer authenticator, Contact Discovery gate, enrichment authorization, and verification authorization currently deny production execution. Those boundaries must remain fail-closed. Workflow state is not authorization; neither a Completed checkpoint, a materialized `qualification_status`, `qualification_reason`, caller Boolean, stale approval fingerprint, nor provider output can grant access. On every stage start/resume, check the current authoritative decision and its rules/evidence fingerprints under the same database consistency boundary used for persistence.

Phase 7 reserves budget per contact-run (with per-call limits and a three-invocation cap); it has no shared multi-contact campaign budget. A campaign with parallel contact tasks therefore cannot safely sum independent `$2` run authorizations as a shared limit. Phase 8 exposes shared-budget reservation helpers, but the production authorization returns deny, provider registry is disabled, and pricing is unverified; this does not provide an enabled campaign controller. Discovery pricing is also unresolved and its controller implementation guard is false. No documented $2 instruction-level maximum authorizes any real spend.

Before any future parallel paid stage, implement one durable campaign/run budget ledger with:

1. A trusted, run-specific authorization record bound to campaign, provider/tool, maximum total spend, maximum calls/records, expiry, and cost-policy version.
2. Atomic reservation before dispatch (`BEGIN IMMEDIATE` or equivalent) so concurrent workers reserve against the same remaining balance.
3. Unique idempotency key per intended provider invocation; reserve retries separately only when explicitly approved and billing semantics are known.
4. Reservation state and expiry/recovery policy. Unknown cost, interrupted requests, timeouts, and provider errors retain the worst-case reservation until reconciled; never optimistically refund.
5. Actual-cost reconciliation, overrun stop, immutable attempt ledger, and hard no-new-reservation behavior when amount/price is missing or cannot be bounded.
6. Concurrency tests with multiple contacts/workers sharing one campaign cap, plus crash-before-call and crash-after-call simulations.

Verification price and live billing semantics remain unverified. Provider execution must not be enabled by this design.

## Retry, failure, and evidence policy

- No retry for authorization, policy, input, identity, stale-snapshot, price, or budget failures.
- No automatic paid retries or fallback. Retry only a known transient, idempotent operation with explicit per-run permission, a bounded retry budget, and reconciled provider-call state. Existing Phase 7 service stops on rate limits/unknown costs and records skipped versus actual provider attempts.
- Preserve partial valid outputs, but do not advance dependent stages when required records are absent or malformed.
- A provider result or source snippet is a lead to review, not verified company/project/person evidence by itself.
- Store provenance references and UTC retrieval times; preserve unknown values as null. Do not synthesize source references or fill a target count with invented entities.
- Any mismatch, ambiguous entity, unsupported relationship, unknown value, conflicting stage, unapproved identity, or missing authorization transitions the relevant step to `Needs Review` and blocks dependent paid/CRM stages.

## QA and export publication design

Before export, recompute `assess_database()` and `export_ready_queue()` from the current database. Require the report and queue fingerprints to match the rows loaded for export, and revalidate before publication. Only records currently `EXPORT_READY` enter completed company/contact files; keep `NEEDS_REVIEW` and `NOT_ELIGIBLE` in a separate review report with clear classification. Do not reuse a prior QA run as a current approval.

Current export uses four individually atomic file replacements. A process/OS failure during the sequence can leave old/new files mixed. A future orchestrator should write all artifacts plus a manifest into a unique versioned temporary directory, include workflow ID, rules/config version, QA snapshot fingerprint, file hashes, row counts, and generated UTC timestamp, then atomically rename the completed directory or update a single `current` pointer. Consumers should only import a manifest-verified complete bundle. Do not import into HubSpot as part of this roadmap stage; CRM import remains a separately authorized operation.

## Testing strategy

All synthetic positive authorization must use fictional records and disposable databases. Never patch production gates against the populated pilot. Proposed coverage:

- Unit tests for stage input/output adapters, schemas, state transitions, evidence links, and typed error mapping.
- Integration tests with fictional companies/projects/contacts, all required evidence types, and null/ambiguous cases.
- Qualification tests for one independently qualifying project, hard-rule failure, missing evidence, stale rules, and authenticated-review denial/approval boundary.
- Idempotency and duplicate-run tests at run, stage, contact, provider invocation, and export-manifest levels.
- Interruption tests before dispatch, during provider request, after provider response but before persistence, and between durable stages; verify unknown costs retain reservations.
- Cancellation tests before each stage and for in-flight non-cancellable calls.
- Shared campaign budget concurrency tests with many synthetic contacts and competing workers; assert reserved plus actual cost never exceeds the authorized cap.
- Authorization bypass tests for caller flags, stale approval, forged decision JSON, direct repository paths, and resume after gate revocation.
- Data QA tests for source/evidence changes between QA and publication, changed verification, duplicate contacts, and no stale completed exports.
- Export tests for all four files, row ordering, formulas, unicode, quoting, unknown values, atomic bundle publication, and manifest hashes.
- A fully synthetic offline end-to-end workflow test through each stage adapter with no external provider, CRM, or outreach calls.
- Pilot prerequisite checklist below before any real-company controlled run.

### Real-company pilot prerequisites

1. Trusted identity provider, authenticated review UI, reviewer role provisioning, and independently reviewed authorization code.
2. Successful production migration plan and verified backup/restore, reviewed schema version, security controls, and operator authentication.
3. Evidence-source policy, source freshness policy, privacy/retention controls, and approved data access.
4. Verified, supported, nonbillable research sources or explicitly run-authorized paid provider details and bounded pricing.
5. Production-grade shared campaign budget ledger with concurrency and interrupted-call reconciliation.
6. Explicit human review of company, qualifying project, contact identity/employer, email ownership, and independent verification status.
7. Current QA snapshot and full export-bundle manifest validation; controlled manual import approval, if needed.
8. Written go/no-go approval; no outreach until separately implemented and authorized.

## Implementation work packages (proposed Tasks 10.2–10.5)

These are sequencing suggestions, not approved implementation or deployment actions.

### Task 10.2 — Contracts and orchestration core (foundation implemented)

Implemented: typed request/geography/configuration/mode/stage/outcome/error/review contracts, stage order/dependencies, non-persisting dry-run planner and CLI, blocker-only production response, and stage output-shape checks. Not implemented: execution-capable service adapters, database persistence, run/stage idempotency, event/checkpoint history, cancellation/resume, and campaign budget. Reconcile campaign-level steps with current non-null `workflow_steps.company_id` before adding orchestration writes. Preserve current authorization gates.

### Task 10.3 — Stage adapters and review pauses

Add explicit adapters for existing discovery, research, qualification proposal, human review handoff, contact, enrichment, verification, QA, and export services. Adapter code must convert contracts without inventing facts. Production connectors remain disabled unless their own auth, evidence and budget prerequisites are independently met. Human approval must remain an external trusted boundary, never an AI stage.

### Task 10.4 — Safe persistence, resume, budgets, and CLI

Implement a versioned orchestration migration only after a separate migration review; add atomic claims, stage event history, campaign ledger/reservations, authenticated status/cancel/resume controls, provider reconciliation, stale-snapshot invalidation, and proposed CLI. Add crash/concurrency/authorization tests. Resume only from checkpoints whose current evidence, rules, approval, and budget still validate.

### Task 10.5 — End-to-end synthetic validation and readiness review

Run the synthetic end-to-end suite; audit privacy, data lineage, bundle publication, security, backup/restore, concurrency, and Git ignore rules. Perform only a read-only pilot assessment first. A real provider/CRM pilot requires a separate explicit run authorization and readiness review; this design grants neither.

## Live-readiness blockers

- A limited in-memory planner/coordinator exists, but no execution-capable service adapters, persistent orchestrator, run-level event history, or end-to-end idempotency exists. Its CLI supports help and dry-run only.
- Existing workflow tables are generic step/checkpoint storage; they do not execute work, persist stage event history, represent campaign-level discovery cleanly, guarantee cross-run dedupe, or enforce authorization. Resume returns a claim/checkpoint only.
- Company discovery CLI/provider access is blocked by unresolved cost semantics, missing budget controller and disabled live flag.
- Project research and contact discovery lack enabled real-source/provider adapters.
- No verified human authentication provider, authenticated reviewer UI, or production qualification/Contact Discovery authorization exists.
- Enrichment has no live adapter/authorization, no shared multi-contact campaign budget, and unresolved provider pricing.
- Verification has no enabled adapter, verified price, trusted authorization, or production contact gate.
- Source evidence is stored, but the quality engine does not fetch source pages or independently validate their authenticity.
- Export completed rows are denied by current policy; bundle-wide atomic publication and authenticated CRM import do not exist.
- Production migration, monitoring, encryption, operator access controls, retention policy, and deployment/recovery procedures need independent review.

Until blockers are resolved and separately approved, the safe outcome is a dry-run plan or a stopped `Needs Review` workflow. No real end-to-end lead generation run is currently supported.
