---
name: project-research
description: Research development projects for known companies using authorized sources; use after company discovery, not for company discovery, ICP qualification, contact enrichment, or outreach.
---

# Project Research

Research projects associated with an existing company record. Use the stored `company_id`, exact `company_name`, and stored official website as the identity anchor; never substitute a similar-name company. Read `AGENTS.md`, `docs/business-context.md`, `docs/database.md`, and `docs/project-research.md` before project research or persistence. `docs/business-context.md` is the sole authority for business rules; do not duplicate or reinterpret ICP rules here.

## Inputs and output

Accept `company_id`, exact `company_name`, optional `company_website`, optional `geography`, `project_types`, `project_stages`, and positive `target_count`. Unknown company/project facts remain JSON `null`. Return project name/location/type/stage/status/value, development involvement, the exact developer company ID/name, separate `research_status`, evidence, missing information, and conflicting information. Evidence preserves `source_url`, `source_title`, `published_at` when available, UTC `accessed_at`, and `claim_supported`. Never substitute retrieval time for a publication date.

## Research and review

Prefer official developer project pages and announcements, then public planning/permitting and government records, project sites, and credible corroborating reporting. Verify the project, location, type, dated stage/status, reported monetary value and value type, and the anchored company's direct development role. Distinguish completed/historical work from currently active work. Project records and research statuses are not ICP qualification outcomes.

Use `needs_review` for identity ambiguity, an unsupported company-project link, missing required project descriptors, conflicting facts, unclear project stage/status, or invalid/missing evidence. Keep unknowns `null`; do not invent projects or values. Preserve original reported amount, currency, and value type in supporting metadata. Only convert to USD with an explicit exchange rate and date. Do not treat purchase price, financing, valuation, or contract amount as development cost. Do not infer project value from units or size.

Check the existing database before writing. Detect exact project duplicates without merging distinct projects; same-name location collisions go to review. Persist only records that have been explicitly reviewed, pass identity/evidence checks, and are not duplicates. Use the transactional persistence boundary and verify with a fresh connection. Never write ICP qualification fields.

## Providers and boundaries

Use only sources authorized for the current task. Never execute a paid Deepline provider, Play, or other API unless the user has separately authorized that specific run and all safeguards in `AGENTS.md` pass. Existing Deepline search metadata does not establish a project-verification contract; do not invent provider schemas or claim a source was used when it was not. If no suitable source is available, report the limitation or use clearly labeled synthetic fixtures. No automatic fallback or provider routing is implemented; future providers may be selected only after contract, evidence behavior, availability, and pricing are verified. No paid retries, contact research, email guessing, outreach, or production CRM writes.
