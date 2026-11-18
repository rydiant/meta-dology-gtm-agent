# Phase 9.2 — CSV Export

## Status and boundaries

`gtm_engine.export.export_csvs()` writes four local CSV reports from current Phase 9.1 quality assessments. It does not call Deepline or other providers, send outreach, or import records into HubSpot. No caller-supplied status, review flag, or authorization Boolean is accepted.

The service first computes a fresh QA report and the authoritative export-ready queue, and verifies they agree. It builds rows from read-only SQLite queries and repeats both checks before writing. If a source snapshot or eligibility decision changes during preparation, it raises `ExportSnapshotChanged` and does not write the new files. The production qualification/contact/identity approval gates are currently deny-all, so actual completed company and contact exports are empty under current production policy. A positive pathway is tested only with synthetic disposable databases and test-only gate patches.

## Outputs and row granularity

The default destination is the ignored repository `exports/` directory. A caller may configure a separate local output directory. In-repository destinations must remain under `exports/`; symlinked directories or target files are rejected. The service creates stable headers even when there are no rows.

| File | Row granularity | Eligibility and purpose |
|---|---|---|
| `qualified_companies.csv` | One row per company | Only a company in the current `export_ready_queue()`, with a current approved Qualified decision and at least one independently qualifying project. Select the eligible project with the highest documented USD value; ties use ascending project ID. Company and project evidence remain separate URL lists. |
| `verified_contacts.csv` | One row per contact | Only a contact in the current queue with exact company association, current identity/employment evidence, an independently Valid verification result, and trusted email ownership approval. The email comes from the Phase 7 candidate only after QA permits it; `contacts.email_address` and unapproved candidates are never used. Current policy has no authenticated ownership approval store, so the production file has headers only. |
| `needs_review.csv` | One row per unresolved company, project, or contact | Includes `NEEDS_REVIEW` and `NOT_ELIGIBLE`; `classification` distinguishes missing/conflicting/authorization evidence, confirmed policy failures, and evidence-integrity failures. Issue details, evidence IDs, and access timestamps are structured JSON cells. A record can be represented more than once at different entity levels (for example, a company and its project). |
| `enrichment_attempts.csv` | One row per eligible attempt or skipped provider event | Limited to currently export-ready companies and, when present, currently export-ready contacts. Raw responses, email addresses, and free-text provider errors are excluded. Legacy `cost_usd` stays in a separately named field with unspecified basis; it is not relabeled as estimated or actual. Phase 7 reservation estimates and provider-reported actual cost remain separate, and unknown actual cost is blank while numeric zero remains `0.0`. |

Exact column names are defined in `src/gtm_engine/export/models.py` and covered by tests. Company columns are: `company_name`, `company_domain`, `company_website`, `company_location`, `qualification_status`, `qualification_decided_at_utc`, `qualification_rules_version`, `project_name`, `project_type`, `project_location`, `project_stage`, `project_status`, `development_involvement`, `project_value_usd`, `company_evidence_urls_json`, `project_evidence_urls_json`.

Contact columns are: `first_name`, `last_name`, `job_title`, `work_email`, `company_domain`, `company_name`, `linkedin_url`, `email_verification_status`, `email_verification_provider`, `email_verification_tool`, `email_verified_at_utc`, `company_qualification_status`, `company_qualification_decided_at_utc`, `contact_evidence_urls_json`, `email_ownership_evidence_urls_json`.

Review columns are: `record_type`, `record_id`, `company_id`, `company_name`, `qa_decision`, `classification`, `issue_codes_json`, `issue_details_json`, `review_reason`, `evidence_reference_ids_json`, `research_timestamps_utc_json`, `qa_evaluated_at_utc`.

Attempt columns are: `attempt_id`, `record_system`, `record_kind`, `company_id`, `company_name`, `contact_id`, `provider_id`, `tool_id`, `attempt_started_at_utc`, `attempt_completed_at_utc`, `outcome`, `candidate_status`, `estimated_cost_usd`, `actual_cost_usd`, `legacy_recorded_cost_usd`, `cost_basis`, `error_category`, `provenance_reference`.

## CSV and privacy safeguards

- Python's standard `csv` module handles comma, quote, and newline escaping. Files use UTF-8 with BOM for common Excel interoperability and CRLF row endings.
- Text beginning with spreadsheet formula characters (`=`, `+`, `-`, or `@`), including after leading whitespace/control characters, is prefixed with an apostrophe.
- Output columns are explicit allowlists. No raw verification payload, candidate email in review rows, reviewer identity reference, arbitrary JSON, credential, or unfiltered error text is exported.
- Company/contact source URLs in completed rows are evidence fields, not HubSpot default properties. They are review-only and must not be mapped into CRM properties without a separately approved use.
- Numeric zero and unknown/NULL costs are distinct. No estimate or reservation is presented as actual spend.
- Each final file is written to a same-directory temporary file and atomically replaced. Preparation/write failures clean up temporary files and leave previous files intact. The four-file set is not a single filesystem transaction: an OS failure during the sequence of replacements could leave a mix of old and new complete files. Compare run timestamps or rerun before consuming if that occurs.
- Export files may contain internal research data and must remain in ignored local storage. No export file is staged or committed.

Contact names are split deterministically at the first whitespace boundary for HubSpot fields: the first token becomes first name and the remaining tokens become last name. A contact with no separable first and last name is rejected from the completed export rather than guessed.

## HubSpot mapping

See [`hubspot-import-mapping.md`](hubspot-import-mapping.md). That document maps CRM-safe fields to HubSpot standard property labels and proposes custom properties without claiming they exist. Evidence/audit columns are explicitly marked not for CRM mapping. No HubSpot account was queried or changed.

## Examples and limitations

Tests use fictional companies such as `Northstar Development LLC`, `.example.test` domains, and disposable SQLite files. Production pilot export assessment currently yields zero qualified companies and zero verified contacts; all unresolved records go to `needs_review.csv`. There are no production-ready human authorization controls for qualification, Contact Discovery, or email ownership, and provider execution remains disabled by existing safeguards. The populated pilot database remains at schema v1 and is not migrated by this task.

The quality engine validates stored evidence structure and decision snapshots; it does not independently fetch or re-verify public source pages. Human export authorization, broader retention controls, and a transaction spanning all four output files remain future production work.
