---
name: icp-qualification
description: Evaluate a known real estate development company against Meta-dology's approved ICP using existing source-linked evidence; do not use for company discovery, project research, contact enrichment, or outreach.
---

# ICP Qualification

## Authority and scope

Use [`docs/business-context.md`](../../../docs/business-context.md) as the sole authority for ICP rules and qualification outcomes. Read it before every qualification task. Use `Qualified`, `Disqualified`, or `Needs Review` exactly as defined there. Do not copy or redefine those criteria here.

This skill evaluates existing company, project, and source-evidence records. It does not discover companies, conduct project research, interpret unreviewed model prose as proof, enrich contacts, or send messages. Use the deterministic Python implementation in `src/gtm_engine/qualification/`; do not produce a final outcome from free-form reasoning alone.

## Evidence handling

- Map a fact to an existing source-evidence record and record the structured fact it supports. The caller-supplied `reviewed` Boolean is not authenticated human review and can never finalize a rule.
- Use the source-linked fact input shape and enumerated values documented in [`docs/icp-qualification.md`](../../../docs/icp-qualification.md); project evidence must link to the exact project ID.
- A URL, provider snippet, AI-generated summary, stored company classification, or project field alone is not evidence that a mandatory rule is satisfied.
- Preserve source URLs, retrieval dates, missing facts, and conflicting claims. Do not infer values or current status from old announcements.
- Keep the company-level decision independent of discovery and project-research statuses.
- Unknown mandatory facts result in `Needs Review`, except when another verified company-level hard-rule violation establishes `Disqualified`.

## Run and write boundaries

Evaluation is read-only. The authoritative `qualification_status` remains `Needs Review`; any provisional rule outcome is a review aid only. Do not persist a decision or update qualification columns. `persist_qualification()` is hard-disabled because this repository has no authenticated reviewer identity or run-specific approval mechanism. Never bulk-qualify companies.

`can_discover_contacts()` always returns false until trusted reviewer identity, run-specific authorization, and immutable decision evidence are implemented and integrated. A `Qualified` string, Boolean flag, or JSON in `qualification_reason` cannot authorize progression. Keep all autonomous advancement blocked.

No live research provider, paid API, contact enrichment, CRM mutation, or outbound communication is part of qualification.
