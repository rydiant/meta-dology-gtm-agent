# Phase 10.5 integration and failure testing

## Scope and environment

The baseline was commit `1ee4ec9a57f9c8fd23a99e16fd4f3cc94e0caba1` on a clean working tree with 439 passing tests. Verification used Windows PowerShell, Python 3.13.17, disposable SQLite v8 databases, and temporary output directories. All companies, projects, contacts, evidence, provider responses, charges, and reviewer approvals in the workflow tests are fictional. Example-domain URLs represent supplied fixture evidence. The services did not fetch those URLs.

The offline Python executor can complete the first three stages. The test harness exercises all nine using the existing services and isolated reviewer, contact-provider, enrichment, verification, and billing fixtures. Production authorization remains deny-all at Human Approval and for downstream actions. The harness produces no real qualified leads, verified contact emails, or production downstream receipts.

## Commands and results

Run from the repository root in PowerShell.

```powershell
$py = 'C:\Users\kim\AppData\Local\Programs\Python\Python313\python.exe'
$env:PYTHONDONTWRITEBYTECODE = '1'
& $py --version
& $py -B -m unittest discover -s tests
& $py -B -m unittest discover -s tests -p 'test_workflow*.py' -v
& $py -B -m unittest discover -s tests -p 'test_csv_export.py' -v
git diff --check
```

The baseline suite passed 439 tests. Phase 10.5 adds eight cases for the mixed batch, missing and below-threshold values, conflicting sources, an invalid request before claim, receipt insertion failure, a provider timeout, and late CSV publication failure. The final suite passed **447 tests with zero failures and zero errors**. The focused workflow suite passed 105 tests and the focused CSV suite passed 19.

The separate CLI smoke ran the following invocations with the absolute source directory in `PYTHONPATH`. Each child ran from an empty temporary directory. The test initialized `$db` in that directory using `initialize_database()` and obtained `$id` from the `create-plan` response.

```powershell
& $py -B -m gtm_engine.workflow --help
& $py -B -m gtm_engine.workflow run --geography Texas --target-count 5 --dry-run
& $py -B -m gtm_engine.workflow create-plan --geography Texas --target-count 5 --database $db
& $py -B -m gtm_engine.workflow status $id --database $db
& $py -B -m gtm_engine.workflow resume $id --database $db
& $py -B -m gtm_engine.workflow stop $id --database $db
& $py -B -m gtm_engine.workflow stop $id --database $db
& $py -B -m gtm_engine.workflow status $id --database $db
```

Help succeeded. Dry run returned nine Pending stages with null outputs, `persisted=false`, and no files in the temporary directory. Create-plan and status reported an unexecuted v8 plan. Resume returned exit code 4 with `unsupported_resume_operation`. Both stop calls returned Cancelled, and the second reported an existing stop. The disposable database contained zero companies, zero contacts, zero execution receipts, and zero foreign-key violations.

## Five-company fixture batch

The fixture in [workflow execution tests](../tests/test_workflow_execution.py) submits five records to one Texas workflow with a target count of five. These are the expected and observed results.

| Fictional input | Test condition | Observed outcome |
|---|---|---|
| Synthetic Development Co | Complete evidence and a $20 million active multifamily project | Discovery candidate. On a fresh run, discovery, research, and provisional qualification completed. The deterministic result was Qualified, the company qualification status stayed NULL, and Human Approval remained blocked. |
| Synthetic Panhandle Development | No documented project value | Discovery candidate. On a fresh run, research saved the project with a NULL value and qualification returned Needs Review. A separate $4 million variation also produced no qualifying project and kept the company in Needs Review. |
| Synthetic Juniper Development | Two source records report Planning and Construction for the same project | Discovery candidate. In a two-company research run, conflicting evidence held the research stage in Needs Review. Only the supported project for Synthetic Development Co and its source were saved. |
| Synthetic Mesa Development | Reported location in Denver, Colorado | Discovery Needs Review because the workflow is scoped to Texas. The record stayed outside the candidate set. |
| Synthetic Development Co Alias | Same fixture domain and explicitly confirmed duplicate of Synthetic Development Co | One duplicate exclusion. The alias did not create a second company row. |

The mixed batch recorded three discovery candidates, one geography review item, and one duplicate exclusion. SQLite held four companies and 16 source-evidence rows with zero projects and four NULL qualification statuses. The discovery receipt recorded Needs Review, and the eight remaining stages stayed Pending. The executor rejected an attempt to continue to research. Fresh disposable workflows exercised the research and qualification branches without altering the held batch.

## Runtime receipts and synthetic handoffs

In the complete single-company runtime run, the first three checkpoints each had a Completed receipt with a matching snapshot fingerprint. Readback through a fresh connection returned the same workflow status. The saved project belonged to the discovered company, its source URL and evidence ID matched the research receipt, and the qualification receipt cited the evidence IDs used by the assessed facts. SQLite integrity was `ok` with zero foreign-key violations. Receipts reported `source_urls_fetched=false`. A direct request to dispatch Human Approval returned `stage_not_supported` and all six downstream checkpoints stayed Pending.

The [downstream integration tests](../tests/test_workflow_downstream.py) ran these service handoffs in order with the complete company fixture.

| Stage | Code exercised | Observed output |
|---|---|---|
| Company Discovery | `execute_workflow_stage()`, `build_pilot_report()`, `persist_pilot_report()` | One company and four fictional company sources saved. |
| Project Research | `research_projects()`, `persist_reviewed_projects()` | The local supplied-record provider returned one synthetic project. The real service saved it and its source. |
| Provisional ICP Qualification | `evaluate_company()` | Provisional Qualified with a durable receipt. The stored company qualification stayed NULL at this point. |
| Human Approval | `QualificationReviewService.submit_review_request()`, `get_review_packet()`, `approve()`, and `DownstreamServices.require_approval()` | A test-only reviewer approved the disposable snapshot. Adding contact evidence made that approval stale, so the next handoff required fresh synthetic approval. |
| Decision-Maker Discovery | `DownstreamServices.contacts()`, `discover_contacts()`, `persist_contact_candidate()` | A fictional People provider returned three rows. One contact was saved, one duplicate excluded, and one wrong employer rejected. |
| Email Enrichment | `DownstreamServices.enrich()`, `enrich_contact_email()` | Mock Findymail returned no result and mock Datagma returned one review-only candidate. A separate all-miss run stopped at three invocations. |
| Email Verification | `DownstreamServices.verify()`, `verify_email_candidate()` | Mock MillionVerifier returned Valid in the sequential run. The contact email field stayed NULL. Separate paths exercised Invalid, Risky, and Unknown and prevented advancement. |
| Data Quality | `DownstreamServices.quality()`, `assess_company()` | The contact remained Needs Review with `EMAIL_IDENTITY_UNAPPROVED`. Eligibility came from persisted evidence and approval checks. |
| CSV Export | `DownstreamServices.export()`, `export_csvs()`, and fresh QA and queue checks | Four files with their expected headers and a total of three review rows. The export excluded a fictional company outside the workflow scope. |

Once the synthetic fixtures were removed, the real contact gate rejected the saved synthetic approval before calling enrichment. The orchestrator rejected Contact Discovery, and it still recorded only the three upstream receipts. Missing and forged approvals were also rejected.

## Failure and recovery

| Injected boundary | Observed durable result |
|---|---|
| Invalid request before claim | Plan remained Pending with no business rows or receipts. A later valid submission could claim the stage. |
| Failure after claim or during business persistence | The durable claim stayed Processing. Partial business writes rolled back, including a project written for an earlier company when a later company write failed. |
| Process exit before receipt, receipt insert failure, or checkpoint update failure | No partial company, evidence, or receipt writes survived. Resume required reconciliation and a new dispatch of the same stage was rejected. |
| Response lost after commit | A fresh status read found the committed stage and receipt. Repeating the stage created no additional records. |
| Concurrent stage claims | Only one claimant invoked the service. The other received a blocked result. |
| Cancellation | A committed stop before dispatch prevented service execution. A stop during the local business transaction preserved that completed result and blocked the next stage. A committed cancellation also blocked simulated provider reservations and starts. |
| Provider timeout after invocation start | One enrichment attempt recorded an unknown actual charge. The workflow budget kept the full hold after reopening. There was no fallback, candidate, or repeated invocation. |
| Stale sources or approval | Changed upstream evidence invalidated the receipt. Added contact evidence invalidated the synthetic approval until a current snapshot was approved. Caller-supplied completion and untrusted settlement data were refused. |
| Late CSV publication failure | The first three file replacements completed before the fourth raised an error. Temporary files were cleaned up and a retry published all four files. The bundle can temporarily contain files from different runs. |

## Simulated spending and CSV results

- The successful sequential fixture recorded $0.026 in simulated charges, consisting of two $0.010 enrichment attempts and one $0.006 verification attempt. The budget used integer USD microdollars.
- Concurrent $0.060 reservations across different fictional contacts and the two email services shared a $0.100 cap. Only one succeeded while its charge was unknown. After it reconciled at $0.030, the other $0.060 reservation fit. This checks both the shared ceiling and reservation at the per-call maximum above the estimate.
- A missing price prevented reservation. A simulated charge above the reserved maximum blocked further dispatch. In the timeout test, a $0.010 unknown hold consumed the full budget and blocked subsequent verification. Default reconciliation supplied no charge, and callers could not submit their own settlement amount.
- The scoped CSV run produced zero rows in `qualified_companies.csv`, zero in `verified_contacts.csv`, three in `needs_review.csv`, and zero in `enrichment_attempts.csv`. The two mock enrichment attempts remained in SQLite. The provider audit CSV has a separate schema and applies the existing eligibility rules. The expected zero verified-contact rows exercise the ownership boundary.

The $2 policy ceiling confers no spending authorization. The run used simulated costs only. No live provider, paid lookup, production approval, CRM import, or outreach occurred.

## Data integrity and corrections

The v8 migration regression tests passed for fresh initialization, prior-schema upgrades, repeat initialization, rollback, and preserving v7 receipts. The populated pilot was opened with read-only immutable SQLite settings after checking for sidecars. It remained at schema v1 with 18 companies, 1 project, 68 source-evidence rows, 0 contacts, and 18 NULL qualification statuses. Integrity was `ok` and foreign-key violations were zero. SHA-256 matched `BC2EA96B44EDAA561F171E4D47385B5BB55C7DE66FB6291A91E4872962BAB484`.

The first focused run exposed an incorrect test expectation about the $4 million case. One below-threshold project establishes that the project does not qualify. The fixture does not establish that the company has no other qualifying project, so the corrected test asserts Needs Review and zero qualifying project IDs. No production implementation changes were needed. Late publication failure reproduced the existing four-file replacement limit.

## Production requirements

Manual engineering review is the next gate before Phase 10.6. A real-company pilot needs approved evidence acquisition, authenticated reviewer and mailbox ownership authorization, durable downstream execution, and an operator procedure for unresolved claims. Any live provider step also requires verified pricing, run-specific spending permission, and authenticated evidence linking actual charges to the original request. The CSV publisher replaces individual files, so consumers must handle a failed bundle publication before any production import.
