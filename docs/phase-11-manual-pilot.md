# Phase 11 — Manual sourcing pilot

Use this local tool to turn operator-supplied public-source research into a private review CSV and a separate review log. It applies the existing Meta-dology ICP rules to the supplied facts. A Qualified row or an Accepted review is a manual sourcing outcome. Production authorization remains separate and unchanged.

## Operator runbook

1. Use a dedicated directory approved for client and contact data. In this repository, use an approved folder under the ignored private_leads directory. An approved directory outside the repository also works. Restrict operating-system access and keep original sources there under the approved retention policy. The CLI checks paths. It relies on the operator to establish access permissions and approval.
2. Copy the [input template](phase-11-input-template.csv) into the private directory as research.csv before entering any real data. Keep the tracked template header-only. Use one row per company with its strongest documented project and a stable, unique record_id. Use the same record ID for a correction. Keep the input and any verifier files directly inside the selected directory.
3. Open actual public sources and check the legal company, developer relationship, project development or total project cost, current lifecycle stage and activity. Enter only supported facts and their source URLs. One URL may support several fields when that source actually establishes each fact. Record the UTC research timestamp. When sources conflict or leave uncertainty, preserve the underlying details privately and use uncertainty_notes to hold the row.
4. If a decision-maker is available, record their name, title, exact employer and source. Leave unsupported fields blank. Copy a professional candidate email only from a legitimate source. If an authorized verifier already produced a result, retain its actual receipt privately and provide the evidence file described below. Missing or unsupported verification is Unverified.
5. Assess the file and inspect review.csv before recording a decision. Read the original sources, resolve duplicates before acceptance, and confirm that the named person holds a relevant development role at the exact employer. To accept a row, independently confirm that the mailbox belongs to that person. A deliverability result alone cannot establish ownership.

From the repository root in PowerShell, set the Python path, point to your working Python 3.13 executable, and specify your approved directory.

~~~powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$python = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"
$pilot = 'C:\path\to\your\approved-private-pilot-directory'
& $python -m gtm_engine.manual_pilot --private-dir $pilot assess --input research.csv
~~~

Read record_id and snapshot from review.csv, then record the human decision.

~~~powershell
& $python -m gtm_engine.manual_pilot --private-dir $pilot review --input research.csv `
  --record-id '<record_id>' --snapshot '<snapshot>' --reviewer '<reviewer name>' `
  --decision 'Needs Review' --reason '<concise reason>'
~~~

Decision values are Accepted, Needs Review, and Rejected. Accepted requires a Qualified company, decision-maker evidence, and a Valid mailbox report for the submitted address. The reviewer name is a manual attribution. The command performs no identity authentication. Keep the reason free of credentials, contact details, or sensitive source content. Run as a single operator, with any spreadsheet editor closed before replacing review.csv.

For corrections, edit the original input or its private evidence file, rerun assess, and use the latest snapshot to record a new decision. The tool rejects a stale snapshot. Prior log entries remain as history for their original input. Review authorization has no effect on qualification state or eligibility elsewhere in the engine.

## Input and verification formats

| Fields | What to enter |
|---|---|
| record_id, company_name, company_website | Stable identifier and exact legal organization. Use an HTTP(S) company website when supported. The company domain is required to report a professional mailbox. |
| us_presence, us_presence_url | yes or no, with a source supporting that conclusion. Leave it blank if unknown. |
| entity_type, entity_url | Use the existing rule categories independent developer, parent company, subsidiary, joint venture, or non-developer, supported by a source. |
| project_name, developer_name, developer_relationship, developer_url | Supply the named project, sourced legal developer name and direct or redeveloper when documented. Other or unknown relationships remain in review. |
| project_stage, project_status, activity_url | Document the stage and active or inactive status. Use a source that establishes current activity and stage. Confirm what was current when researched. |
| project_value_usd, value_basis, value_url | Enter documented USD digits and optional cents, without symbols or separators. Use development_cost, total_development_cost, or total_project_cost where supported. Leave undocumented or estimated value blank. |
| researched_at_utc, uncertainty_notes | Enter UTC ISO 8601 with a Z suffix, such as a source-check timestamp from your research session. Note unresolved conflicts privately and flag them here. |
| decision_maker_name, decision_maker_title, decision_maker_company, decision_maker_url | Enter sourced details for the real person and exact employer. |
| candidate_email, email_verification_file | Use the sourced professional address and the basename of the optional private verification JSON file for this exact address. |

The JSON must be an object with six string fields. Use email for the exact checked address, result for Valid, Invalid, Risky, or Unknown, verifier for the actual verification service, checked_at_utc for the original nonfuture UTC check time, and evidence_url for a credential-free reference to the report or verification evidence. In evidence_excerpt, include one line of the form Address: followed by the checked address and one line of the form Result: followed by the normalized result. Add the actual supporting excerpt and retain the original receipt privately so the reviewer can check it. Preserve the original provider result and basis if you normalize a label. URL, timestamp, excerpt and address checks validate the supplied record format. The tool does not independently authenticate the report, verify the mailbox live, or establish identity ownership.

## Output and review history

- **review.csv** has one row per input and is regenerated on every assessment. It contains the manual-pilot label, record ID and snapshot, company and project facts, ICP status and reasons, research timestamp and claim-specific URLs, decision-maker details and evidence status, and candidate email and verification status. A supported mailbox report adds verifier, timestamp, source URL and SHA-256. The excerpt remains in the private verifier file. Spreadsheet formula prefixes are escaped.
- **review_log.jsonl** contains one JSON object per recorded decision, with the manual scope, record ID, snapshot, reviewer, UTC timestamp, decision and reason. The tool preserves existing entries on each write. Inputs, rule configuration, current result and accepted report content are bound to the snapshot. This local log is editable by people with file access and carries no production authority.

## Implementation and pilot limits

Phase 11 is file-only. It reuses the existing company and project rule evaluators, decision logic, URL checks and CSV encoding. There are no database writes, provider calls, schedulers, CRM operations or changes to the engine's approval gates. A qualifying project clears the manual ICP evaluation only when its supported facts meet the existing rules. A single failed project remains in review for another qualifying project unless a supported company-level disqualifier establishes exclusion. Duplicate normalized legal names or website domains hold all matching rows for manual resolution.

The focused tests use fictional evidence and cover the $5M boundary, missing evidence, excluded entities, wrong developer relationships, duplicates, missing contacts, unsupported verification, formula safety and reprocessing. The pilot still depends on the operator supplying authentic, current evidence and performing the human review.

Verification passed all 523 offline tests, including 13 Phase 11 tests. CLI help and assessment in a temporary directory passed. The original pilot database matched its recorded SHA-256 and passed read-only integrity and foreign-key checks.
