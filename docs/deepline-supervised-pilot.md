# Run the supervised Deepline pilot

This command begins with a project search and takes no seed company names. It handles one project, one developer, and at most one reviewed business contact. Keep each run in a new access-controlled folder under the Git-ignored `private_leads` directory. Keep the folder and its approval under the reviewing operator's control. This is a supervised local tool with operator attestation. It grants no production privileges.

## Start and resume

From the repository root in PowerShell, create a new private directory and set the existing Python runtime.

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$python = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"
$run = 'private_leads/project-first-pilot-01'
New-Item -ItemType Directory -Path $run
& $python -m gtm_engine.deepline_supervised_pilot --private-dir $run --target 1 --dry-run
```

For an authorized live run, the founder must approve this specific folder/run, workspace, tools, call counts, maximum charge, and expiry. Save that approval as `approval.json`. The example is expired and must be replaced by a real approval before use.

```json
{
  "run_id": "project-first-pilot-01",
  "workspace": "Meta-dology GTM",
  "approved_by": "<authorizing operator>",
  "expires_at": "2000-01-01T00:00:00Z",
  "max_credit_hundredths": 30,
  "max_calls": {
    "brave_web_search": 3,
    "free_simple_company_search": 1,
    "search_contact": 1
  }
}
```

The currently dispatchable route is capped at **0.30 credit** ($0.03), covering up to three Brave calls at 0.10 credit per call. Directory lookup is free. People search requires Deepline's documented `free_only: true` no-overage contract. Datagma quotes 0.14 credit per result without a hard maximum per request, so the pilot blocks the lookup even if it appears in the approval. MillionVerifier's contract supports one mailbox and one result at a maximum of 0.06 credit. That stage depends on a candidate from the blocked enrichment step. A provider-confirmed Datagma bound and a fresh approval are required before an end-to-end run.

```powershell
& $python -m gtm_engine.deepline_supervised_pilot --private-dir $run --target 1 --approval-file approval.json
```

1. Open `discovery-results.json` and the numbered `discovery-*-receipt.json` files. In approval order, the queries cover municipal development agreements, public planning packets, and developer groundbreaking announcements. Inspect the original documents. Write `project-source-review.json` and rerun. It contains `row` (Phase 11 company and project fields for a single entity and project, excluding amount, review timestamp and contact fields), `sources` (objects with `url`, relevant `excerpt`, and `accessed_at` in UTC, plus `published_at` when available), and `costs` (objects with `usd` as decimal digits, `basis` of `development_cost`, `total_development_cost`, or `total_project_cost`, and a registered source `url`). Register each URL used by a row field. Include at least one inspected discovery URL. Put conflicts in `uncertainty_notes` and omit unsupported facts, including unit pricing and financing. Cite the exact developer and current activity. See the [Phase 11 field guide](phase-11-manual-pilot.md).
2. Inspect `source-register.json`, `qualification.json`, the directory receipt, and `review.csv`. Type `APPROVE` at the company checkpoint only if the exact company and project are supported. The people search writes `decision-makers.json`.
3. Write `contact-source-review.json` containing the selected provider `profile_url` and an `evidence` array. Supply `identity`, `employment`, and `responsibilities` records using `evidence_type`. Each uses `source_url`, UTC `source_accessed_at`, and `claim_supported`. Identity also uses `full_name` and `profile_url`. Employment uses `employment_status` (current), `employer_relation` (exact), `company_name`, `company_domain`, `job_title`, and source `published_at` (ISO date). Responsibilities uses `job_title` and a source-supported `responsibilities` description. Use a dated employer source independent of the candidate's provider profile. Rerun and review `decision-maker-evidence.json` and `review.csv`. The current route stops before paid email lookup.
4. In a future run with bounded and separately approved email enrichment, the mailbox report will use a SHA-256 reference to the private verification receipt. Check mailbox ownership separately before recording any acceptance in the [Phase 11 review log](phase-11-manual-pilot.md#output-and-review-history).

## Verified CLI syntax

The installed Deepline 0.3.552 CLI accepted these forms. `--maintenance off` is a global option. The remaining flags apply to the subcommand. The execute example uses a verified zero-price tool with an input file that selects no rows.

```text
deepline --maintenance off auth status --json
deepline --maintenance off describe free_simple_company_search --tool --json
deepline --maintenance off tools execute free_simple_company_search --input @empty-company-query.json --idempotency-key UNIQUE_OPERATION_KEY --json
deepline --maintenance off billing usage --request-id JOB_ID --json
```

## Interrupted runs

`execution-report.json` holds the approval fingerprint, operation IDs, provider quotes, request IDs, reserved bounds, receipt fingerprints, and posted charges. Rerunning the same command resumes from saved receipts and checks unsettled billing without calling the data provider again. A missing or changed receipt, unbounded pricing, an overcharge, and an unresolved reservation block subsequent dispatch. For a crash with a stale lock or missing receipt, confirm that the process is gone and reconcile the existing idempotency key and charge before recovery. Use a fresh approval for a new run. There is no automatic retry or fallback.
