# Decision-Maker Discovery

## Purpose and boundaries

This component identifies and reviews possible professional buying stakeholders at an existing company. It does not discover or qualify companies, find or verify emails, collect personal phone numbers, contact anyone, or enroll anyone in outreach. ICP rules remain governed by [`business-context.md`](business-context.md). The skill is [`../.agents/skills/contact-discovery/SKILL.md`](../.agents/skills/contact-discovery/SKILL.md).

The current production Phase 5 `can_discover_contacts()` gate always denies progression because trusted reviewer identity and run-specific authorization are not implemented. Real contact discovery and persistence therefore stop before any provider request or database write. No production override or caller-supplied `authorized` Boolean exists. The mocked gate used by synthetic tests is a test-only simulation and does not represent an operational authorization mechanism.

## Personas

The request can select `priority_1` through `priority_4`; all are selected by default. A maximum of one to three records may be accepted per company, with a default of three.

| Priority | Target personas |
|---|---|
| 1 | VP of Development, Head of Real Estate Development, SVP of Development, Chief Development Officer |
| 2 | Director of Development, Development Director, Managing Director of Development |
| 3 | President, CEO, Founder, only when active involvement in the development business is supported |
| 4 | Senior capital markets executives and senior investment executives with documented development responsibilities |

Title matching is only a filter. Acceptance also requires source-backed responsibilities relevant to real estate development and appropriate seniority. General IT, HR, marketing, and unrelated executives are rejected absent reliable evidence of relevant decision authority. The implementation uses explicit title patterns; ambiguous titles and unsupported responsibilities remain Needs Review.

## Inputs and outputs

Input is an existing SQLite `company_id`, optional persona priority keys, `max_contacts_per_company` (1–3, default 3), and optional geography filters. Company name, website, and normalized domain are loaded from SQLite. Unknown input keys, including caller authorization flags and caller-provided company identity, are rejected.

The structured candidate record contains `company_id`, `first_name`, `last_name`, `full_name`, `job_title`, `seniority`, `job_function`, `company_name`, `profile_url`, `employment_status`, `employment_evidence_date`, `source_urls`, `source_accessed_at`, `research_status`, `relevance_reason`, `missing_information`, and `conflicting_information`. Unknown scalar values remain `null`. Separate report lists distinguish accepted candidates, Needs Review items, rejected candidates, and duplicates. Any additional verified matches beyond the configured limit are counted separately and are not mislabeled Needs Review. Provider fields containing email or phone data are ignored.

## Discovery, review, and evidence

The service loads the company by ID and checks the qualification gate before invoking a provider. Provider results are possible matches only. Evidence must be supplied separately and keyed by normalized profile URL (scheme and `www.` are ignored, query and fragment removed). The component validates source URL and UTC retrieval timestamp, identity match, current employment, exact company name and domain, title, responsibilities, and persona relevance. It does not fetch or independently inspect the cited pages; source claims are supplied by the upstream review workflow. An `Accepted` test-fixture status demonstrates deterministic validation of that reviewed data shape, not live or independent source verification.

Employment must be reported as current and supported by a source publication date no more than 365 days old. The 365-day window is an operational freshness rule, not an ICP qualification rule. Missing publication dates, stale sources, conflicting titles/statuses, an ambiguous employer relation, or insufficient responsibilities route the record to Needs Review. Evidence establishing former employment, an unrelated persona, or employment at a different/parent/subsidiary/JV entity is rejected. A provider's current-company field alone is never proof. Source URLs and accessed timestamps are retained; source publication dates remain in the in-memory research record.

Confirmed duplicates use a normalized profile URL within the same company. Same-name people with different profile URLs are not merged and are flagged for review. Similar company names/domains do not authorize parent/subsidiary/JV association.

## Deepline catalog review

The following are actual tools returned by the authenticated Deepline metadata catalog on 2026-11-16. Describe/catalog operations were read-only; none of these provider tools was executed. “Connected / managed” is catalog metadata, not a successful authentication test. None returns independent source citations or a verifiable retrieval timestamp, so provider data must remain a lead for source review. Prices are catalog snapshots and can change. Live usage remains blocked by this project’s authorization policy, unresolved per-run approval, and absent code-level budget controller.

| Tool identifier / provider | Documented inputs | Documented output | Catalog connection / price | Evidence capability and limitations |
|---|---|---|---|---|
| `search_contact` / Deepline Native | Company-specific: `domain`, `company_name`, or `company_linkedin`; targeting: `title_filters` or `title_lists`, optional `departments`, `location_countries`, `page_number`, `page_size`, `free_only`, plus company-set filter fields `company_employee_ranges`, `company_industries`, `company_location_countries`, `experience_start_date` or `experience_start_date_new_hire`; additional optional filters include `contact_linkedin`, `custom_fields`, `excluded_names`, `headline`, `included_names`, `seniorities`. | `persons[]` with names, company name, title, LinkedIn URL; output mappings also describe email fields, but catalog guidance says search email/phone values are redacted. | Connected, managed credential lane; catalog showed 5,000 included results remaining and 10 requests/minute. `free_only=true` prevents overage; otherwise up to 0.05 credits/profile overage. | Search results do not include independent source citations or publication dates. Loose title matching and short/empty pages can occur before the final page. The catalog says verify titles and current employment. Do not invoke enrichment actions. |
| `harvestapi_search_leads` / HarvestAPI | Optional fields include `search`, `currentCompanies`, `currentJobTitles`, `locations`, `geoIds`, `functionIds`, `industryIds`, `seniorityLevelIds`, `companyHeadcount`, `companyHeadquarterLocations`, `page`, `sessionId`, and corresponding `exclude*` filters, names, past employers/titles, schools, language, and experience filters. | `elements[]` with first/last name, LinkedIn URL, and `currentPositions[]` including company name/LinkedIn URL, title, `current`, and `startedOn`. | Connected, managed; 0.7 Deepline credits / $0.07 per page. | Profile and current-position claims do not supply independent source URLs or publication dates. Current-company filter may match names loosely; each result requires entity verification. |
| `leadmagic_employee_finder` / LeadMagic | `company_domain`, `company_name`, `limit` (all optional in catalog schema). | `data[]` with first/last/full name, job title, location, profile URL. | Connected, managed; 0.02 credits / $0.002 per result. | No evidence URLs, employment publication dates, or explicit exact-entity proof in output. Provider result alone cannot be accepted. |
| `leadmagic_job_change_detector` / LeadMagic | Required `profile_url`; optional `company_name`, `company_domain`, `expected_company`. | Extracted fields: current company, employee name, profile URL; the descriptor does not expose a structured title field. | Connected, managed; 1.01 credits / $0.101 per result. | Useful as a current-employer signal, but catalog output does not include an evidence URL or publication timestamp and does not establish exact legal-entity status by itself. |
| `wiza_search_prospects` / Wiza | Required `filters` object (supports `job_title`, `job_title_level`, `job_role`, `job_company`, location and other company/person filters); optional `size` (max 30). `size=0` returns a free count only. | `prospects[]` with full name, title, company, company website, LinkedIn URL; discovery output is documented as excluding contact data. | Connected, managed; 0.175 credits / $0.0175 per returned profile. | No supporting-source URLs or publication dates. The tool is billed per returned profile; no request was made. |

Provider details must be refreshed with Deepline catalog metadata before any separately authorized future execution. Catalog connection metadata is not proof that a particular request is authorized, free, or safe. No provider fallback is implemented or permitted automatically.

## Persistence and schema limits

`contacts` stores only `company_id`, `full_name`, `job_title`, `linkedin_url`, and email-verification fields. The contact discovery persistence function always revalidates evidence and the qualification gate, stores no email, and writes the contact plus its `source_evidence` links in one transaction. The repository-level `create_contact()` now uses the same gate; duplicate profile URLs are checked under a SQLite writer lock. Fresh-connection readback is used after a permitted test write.

The schema still cannot represent structured first/last name, seniority, job function, research review status, relevance rationale, conflicts, or authenticated reviewer provenance. Schema v4 adds nullable evidence publication dates and bounded allowlisted identity/employment/role facts; older rows retain NULLs and do not acquire inferred dates. Separate `contact_email_ownership` evidence is required before a candidate can become Eligible for Policy Approval. That email-ownership review workflow is not implemented, and the production gate remains deny-all.

## Current implementation and live-pilot prerequisites

Implemented: input validation, stored-company lookup, hard gate check, disabled provider boundary, fixture provider for synthetic tests, normalization, persona matching, company/entity matching, employment freshness review, duplicate handling, source validation, transactional gate-protected persistence, and offline tests.

Not implemented: live provider adapters, provider routing, fallback, budget enforcement, authenticated human contact-review workflow, employment-source crawling, or live contact discovery. The three-way production gate currently denies all companies, including the 18 pilot records, whose qualification statuses are NULL. Any live pilot requires operational trusted Phase 5.1 authorization, verified pricing/budget controls, approved provider-specific run scope, and reviewed schema support. Email enrichment and outreach remain out of scope.
