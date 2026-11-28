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
    "brave_web_search": 1,
    "free_simple_company_search": 1,
    "search_contact": 1,
    "datagma_find_email": 1,
    "millionverifier_verify_email": 1
  }
}
```

This route's maximum is **0.30 credit** at the expected catalog rates of 0.10 for Brave, 0.14 for a single Datagma result and 0.06 for a single MillionVerifier result. The code rejects approvals above 1.00 credit. Directory lookup is free. People search sets `free_only: true` to prohibit overage. The CLI checks authenticated workspace, price and charging basis before dispatch.

```powershell
& $python -m gtm_engine.deepline_supervised_pilot --private-dir $run --target 1 --approval-file approval.json
```

1. Open `discovery-receipt.json`. Inspect the original municipal, developer, or other reliable documents. Write `project-source-review.json` and rerun. It contains `row` (Phase 11 company and project fields for a single entity and project, excluding amount, review timestamp and contact fields), `sources` (objects with `url`, relevant `excerpt`, and `accessed_at` in UTC, plus `published_at` when available), and `costs` (objects with `usd` as decimal digits, `basis` of `development_cost`, `total_development_cost`, or `total_project_cost`, and a registered source `url`). Register each URL used by a row field. Include at least one inspected discovery URL. Put conflicts in `uncertainty_notes` and omit unsupported facts, including unit pricing and financing. Cite the exact developer and current activity. See the [Phase 11 field guide](phase-11-manual-pilot.md).
2. Inspect `source-register.json`, `qualification.json`, the directory receipt, and `review.csv`. Type `APPROVE` at the company checkpoint only if the exact company and project are supported. The people search writes `decision-makers.json`.
3. Write `contact-source-review.json` containing the selected provider `profile_url` and an `evidence` array. Supply `identity`, `employment`, and `responsibilities` records using `evidence_type`. Each uses `source_url`, UTC `source_accessed_at`, and `claim_supported`. Identity also uses `full_name` and `profile_url`. Employment uses `employment_status` (current), `employer_relation` (exact), `company_name`, `company_domain`, `job_title`, and source `published_at` (ISO date). Responsibilities uses `job_title` and a source-supported `responsibilities` description. Use a dated employer source independent of the candidate's provider profile. Rerun and type `APPROVE` at the contact checkpoint before the paid lookup.
4. Review `decision-maker-evidence.json`, the enrichment and verification receipts, and the updated `review.csv`. The mailbox report uses a SHA-256 reference to the private verification receipt. Deliverability and mailbox ownership are distinct. Check ownership evidence separately before recording any acceptance in the [Phase 11 review log](phase-11-manual-pilot.md#output-and-review-history). The supervised pilot leaves the result in human review.

## Interrupted runs

`execution-report.json` holds the approval fingerprint, operation IDs, provider quotes, request IDs, reserved bounds, receipt fingerprints, and posted charges. Rerunning the same command resumes from saved receipts and checks unsettled billing without calling the data provider again. A missing or changed receipt, unbounded pricing, an overcharge, and an unresolved reservation block subsequent dispatch. For a crash with a stale lock or missing receipt, confirm that the process is gone and reconcile the existing idempotency key and charge before recovery. Use a fresh approval for a new run. There is no automatic retry or fallback.
