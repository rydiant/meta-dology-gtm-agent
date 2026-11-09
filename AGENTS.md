# Project Instructions

## 1. Project Objective and Business Authority

This repository is for a modular, evidence-driven GTM Engineering system for Meta-dology. Planned capabilities include lead discovery, company and project research, ICP qualification, decision-maker identification, contact enrichment, email verification, messaging preparation, and possible future CRM and outreach integrations. These are plans, not claims that the capabilities already exist.

For business facts and all ICP qualification rules, use [`docs/business-context.md`](docs/business-context.md) as the single authority. Read it before changing business logic or qualification behavior. Do not restate, duplicate, or independently redefine its ICP criteria here. Use its Qualified, Disqualified, and Needs Review outcomes.

## 2. Evidence and Accuracy

- Support external company, project, and contact claims with appropriate evidence.
- Preserve source URLs, access dates, and relevant supporting details.
- Never invent companies, projects, executives, contact information, email addresses, project values, or citations.
- Never guess or construct an email address from a person's name and domain and present it as verified.
- Distinguish verified information from company claims, assumptions, and unknowns. Report uncertainty when evidence is incomplete or conflicting.
- Apply the qualification outcomes and criteria in `docs/business-context.md`; do not infer missing qualification evidence.

## 3. Structured Data

Prefer JSON for internal structured outputs and CSV for exports. Use consistent field names and data types. The following preliminary company-research record is subject to future schema validation and refinement:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "Preliminary Company Research Record",
  "type": "object",
  "properties": {
    "company_name": { "type": ["string", "null"] },
    "company_website": { "type": ["string", "null"] },
    "company_location": { "type": ["string", "null"] },
    "project_name": { "type": ["string", "null"] },
    "project_type": { "type": ["string", "null"] },
    "project_location": { "type": ["string", "null"] },
    "project_stage": { "type": ["string", "null"] },
    "project_value_usd": { "type": ["number", "null"] },
    "project_status": { "type": ["string", "null"] },
    "development_involvement": { "type": ["string", "null"] },
    "evidence_urls": { "type": "array", "items": { "type": "string" } },
    "evidence_checked_at": { "type": ["string", "null"] },
    "qualification_status": {
      "type": ["string", "null"],
      "enum": ["Qualified", "Disqualified", "Needs Review", null]
    },
    "qualification_reason": { "type": ["string", "null"] },
    "missing_information": { "type": "array", "items": { "type": "string" } }
  },
  "required": [
    "company_name",
    "company_website",
    "company_location",
    "project_name",
    "project_type",
    "project_location",
    "project_stage",
    "project_value_usd",
    "project_status",
    "development_involvement",
    "evidence_urls",
    "evidence_checked_at",
    "qualification_status",
    "qualification_reason",
    "missing_information"
  ],
  "additionalProperties": false
}
```

Represent unknown values as `null` or an explicitly documented missing-data status. Do not fabricate values to fill empty fields.

## 4. Error Handling and Diagnostics

- Report API failures, timeouts, missing data, and invalid responses; never hide an error by inventing results.
- Use bounded retries with backoff only for transient failures.
- Do not automatically retry authentication or authorization failures.
- Do not retry paid requests unless billing and idempotency behavior are known and that retry is explicitly authorized.
- Preserve valid partial results when safe.
- Keep useful diagnostic logs while avoiding unnecessary personal contact information and never logging credentials or secrets.
- Stop when safety, budget, or authorization conditions cannot be verified.

## 5. Paid API Spending Controls

The maximum authorized spend for any individual paid run is **USD $2.00**. These instruction-level rules do not replace programmatic enforcement:

- Default spending authorization is **$0**. Never make a paid call without explicit approval for that specific run.
- Before seeking approval, state the provider, requested action, number of records, estimated cost, maximum cost, and expected output.
- Never exceed $2 of authorized spend in a run. Approval for one run does not authorize another.
- Approval of a code change is not approval for billable execution. Never increase the limit automatically.
- If price is unknown or cannot be bounded, stop and ask for clarification. Do not run a paid operation if the provider cannot enforce or reliably bound its cost.
- Do not treat provider-reported usage as an instantaneous hard spending limit.

When paid integrations are implemented, require a separate code-level budget controller with pre-call checks, recorded spend, request limits, and fail-closed behavior. Do not implement paid API integrations as part of documentation-only work.

## 6. Paid Enrichment Approval

Require manual authorization before every paid enrichment run. Before execution, present the provider, purpose, record count, estimated total cost, authorized maximum (no more than $2), and expected output. No approval means no execution. Never automatically switch to another paid provider when enrichment fails.

## 7. Outbound Communication

Outbound email sending must remain **disabled by default**. Do not run live email campaigns, automatically send email, automatically message on LinkedIn, or automatically enroll contacts in outreach. Draft generation may be supported in a future task. Sending requires separate implementation, configuration, and authorization. Do not build or enable outbound sending in Task 2.2.

## 8. Security, Privacy, and Destructive Actions

- Never expose or commit API keys, tokens, credentials, or other secrets. Use environment variables for credentials.
- Preserve `.gitignore` protections. Never upload private lead exports or database files to GitHub.
- Avoid logging personal contact information unless necessary.
- Do not modify production CRM records without explicit authorization.
- Never execute destructive operations without approval.

## 9. Testing Standards

Default to free, offline, or mocked tests. When implementing functionality, use small synthetic datasets and add or update tests for:

- Unit behavior, invalid inputs, and missing information.
- Qualification decision boundaries as defined in `docs/business-context.md`.
- Blocking paid API calls without run-specific approval.
- Enforcing spending limits when billing integrations exist.
- Keeping outbound sending disabled by default.

Use test commands actually available in the project. Review test output, errors, and regression risks. If no test framework is configured, report that and recommend a suitable setup; do not claim tests passed. Live API tests require separate approval before execution, including approval for associated costs.

## 10. Development Workflow

Before changing code:

1. Inspect relevant project files and understand the existing implementation.
2. Read `docs/business-context.md` when work involves business logic or qualification.
3. Plan focused, modular changes and avoid unrelated files.
4. Follow the conventions established by the existing codebase; use consistent Python conventions where Python is used.
5. Add or update tests when implementing functionality, then run relevant available tests when authorized.
6. Summarize changes, verification results, and unresolved issues. Never report an operation as successful unless verified.

Do not assume commands, integrations, or test infrastructure exist; inspect before relying on them.

## 11. Git and Approval Policy

- Do not commit or push unless explicitly requested.
- Review staged files before committing. Never commit secrets or private lead data.
- Do not force-push.
- Preserve existing project files unless a change is authorized.

## 12. Operational Boundaries

Do not make external API calls or implement agents or integrations when the task is limited to project instructions or documentation. Follow the task's stated authorization and stop conditions. For any work involving paid services, live communication, private data, or production systems, apply the controls above before acting.
