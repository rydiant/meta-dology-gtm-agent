---
name: company-discovery
description: "Find evidence-backed US real estate development company candidates from available, authorized sources. Use for company discovery only; not for ICP qualification, contact enrichment, or outreach."
---

# Company Discovery

## Purpose and business boundary

Find real company candidates using sources and research tools available and authorized for the current task. This skill discovers candidates; it does not qualify accounts, enrich contacts, or prepare outreach.

Before discovery, read `AGENTS.md` and `docs/business-context.md`. The business-context document is authoritative. Apply only the entity and geography boundaries needed to avoid returning out-of-scope candidates: target US-based real estate development companies that directly develop or redevelop projects; exclude subsidiaries, joint ventures, and non-developer entities. Do not reproduce or independently redefine the rest of the ICP. Do not label a discovered company Qualified, Disqualified, or Needs Review as an ICP outcome.

## Inputs

- `geography`: defaults to `United States`; the user may narrow it to a state or region.
- `industry`: defaults to `Real estate development`.
- `project_types`: optional list; defaults to an empty list. Use the relevant categories in `docs/business-context.md` when supplied. Project type is a search preference, never proof that a company is a developer.
- `target_count`: required positive integer. If missing, invalid, or not positive, ask for clarification before research; there is no default count.

Do not broaden a user-specified geography or project-type constraint. If a requested combination cannot be researched with available sources, report that limitation.
This skill only discovers real estate development companies. If the requested industry is different, explain the scope and clarify before proceeding.

## Discovery workflow

1. Interpret the inputs, using the defaults above where applicable.
2. Route research through a tool that is actually available and authorized for the task. Prefer primary company sources and public project, planning, permitting, or business records that directly support the company's role. If a preferred source is inaccessible, fall back to another available authorized source, including reliable secondary sources. If no source can be accessed, stop and report the limitation with no evidence-backed candidates. Do not assume an integration exists or claim to have used an unavailable tool.
3. For each potential candidate, find evidence that the named entity itself is a US-based real estate development company directly developing or redeveloping a project. Exclude subsidiaries and joint ventures as prospect entities even when they participate in development. Exclude passive investors, passive property owners, property managers, brokers, and other non-developer entities. If entity identity or development role is ambiguous, place it in `review_items`; do not count it as a candidate.
4. Identify the official company website and reported business location only when supported by evidence. Distinguish a business location from a project location. Use `null` when either is unknown.
5. Record the discovery source URL and preserve the supporting source URL, access date, and what it supports.
6. Normalize names for comparison using Unicode normalization, case-folding, and collapsed whitespace. Normalize domains by lowercasing and removing scheme, leading `www.`, path, and trailing slash.
7. Remove confirmed duplicate records. Do not merge distinct legal entities because their names or domains are similar or shared. Flag uncertain identity matches in `review_items`.
8. Return up to `target_count` unique, evidence-backed candidates. If fewer are supported, return fewer and explain why; never invent companies to fill the count.

## Output

Return JSON as the primary format. Keep the record fields consistent and represent unknown scalar values as `null`; never guess or construct them. Each `candidates` entry must contain:

```json
{
  "company_name": "string",
  "company_website": "string|null",
  "company_location": "string|null",
  "discovery_source_url": "string",
  "discovery_status": "evidence_backed_candidate",
  "notes": "string|null",
  "evidence": [
    {
      "source_url": "string",
      "accessed_at": "ISO 8601 date or timestamp",
      "supports": "string"
    }
  ]
}
```

Use this top-level shape (the example count is a valid positive input; replace it with the requested count):

```json
{
  "geography": "United States",
  "industry": "Real estate development",
  "project_types": [],
  "target_count": 1,
  "candidate_count": 0,
  "candidates": [],
  "review_items": [],
  "notes": []
}
```

`review_items` is optional and may contain ambiguous identities or incomplete leads with `discovery_status: "needs_review"`; these are not evidence-backed candidates and do not count toward `candidate_count`. A candidate may have an unknown website or business location if the entity's US presence and direct development role are otherwise supported; note the missing detail. `discovery_source_url` must identify a source supporting discovery, not an invented or inferred URL. Record access dates in `evidence`.

## Boundaries

- Discovery does not establish ICP qualification. Do not perform the full project-value or stage qualification described in `docs/business-context.md`.
- Do not research, identify, or enrich individual contacts. Do not guess email addresses.
- Do not make paid API calls without separate, run-specific authorization under `AGENTS.md`.
- Do not send messages, create campaigns, enroll prospects, or write records to the production database.
- If research sources are unavailable, say so. Do not substitute fabricated companies, citations, locations, websites, or development claims.
- CSV may be produced later if requested; JSON remains the default structured output.
