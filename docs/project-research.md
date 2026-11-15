# Project Research

## Scope

This component researches real estate development projects for an existing company record. It does not discover prospect companies, assign ICP qualification, enrich contacts, or send messages. Business rules remain authoritative in [`docs/business-context.md`](business-context.md). Reusable instructions are in [`.agents/skills/project-research/SKILL.md`](../.agents/skills/project-research/SKILL.md); company discovery remains in [the company-discovery skill](../.agents/skills/company-discovery/SKILL.md).

## Inputs and outputs

`ProjectResearchInput` requires an existing `company_id`, exact stored `company_name`, and positive `target_count`; website, geography, project types, and project stages are optional. The company record is loaded and compared before research. A mismatch fails closed rather than searching a similarly named entity.

Each result carries project name, location, type, stage, status, `project_value_usd`, development involvement, exact developer ID/name, a research status (`verified`, `historical`, or `needs_review`), evidence, missing information, conflicts, normalization issues, and research notes. Unknown fields are `null`. Evidence keeps source URL/title, source-reported publication time (or `null`), UTC retrieval time, supported claim, and optional structured source-reported stage/value facts as separate fields. `qualification_status` remains unset.

## Research and evidence requirements

Prefer official development portfolios, project announcements, planning/permitting records, government records, project sites, and credible secondary corroboration. Record what the source states and whether it is a company claim or an independently maintained record. Verify the project-company relationship, project identity, location, type, dated stage/status, and reported monetary fact. A source must support the project and explicitly connect it to the anchored developer. Entity ambiguity, old status without a current update, conflicting facts, missing descriptors, invalid URLs, or missing UTC timestamps route to review.

Completed projects remain distinguishable from active projects. Historical evidence does not establish that a project remains in the current pipeline. Unnamed aggregates cannot be expanded into invented individual projects. When source-reported stage/value observations are supplied as structured evidence fields, the component detects differing stages and different amounts for the same currency/value type; these conflicts route to review. It does not infer facts from free-text evidence claims, so callers must enter source-observed facts accurately.

### Monetary values

`project_value_usd` is populated only for a source-reported development or total project cost in USD, or a non-USD source amount with an explicit exchange rate and exchange-rate date. Reported amount, currency, and value type remain in `value_metadata`; source context is also appended to the persisted evidence claim. Purchase price, financing, valuation, and construction contract value are not treated as development cost. No values are estimated.

## Provider availability and Deepline catalog

No project-research provider is implemented in Python. `DisabledProvider` fails closed; `FixtureProvider` is for offline tests and manually curated pilot inputs only. The component does not call Deepline, make network requests, retry, or fall back automatically.

The Deepline catalog was inspected through metadata-only search/describe calls on 2026-11-15. These are catalog findings, not execution results:

| Tool | Verified input/output summary | Evidence fit | Account and pricing metadata | Pilot use |
|---|---|---|---|---|
| `socrata_query_dataset` | Required `datasetId` and `domain`; optional SoQL fields such as `$select`, `$where`, `$limit`, `$offset`, `$order`, `$q`, `$group`, `$having`. Returns `toolResponse.raw` data rows. | Could query a selected public government dataset; fields and source URLs depend on the dataset. It does not itself establish a developer-project relationship. | Connected, managed credential; catalog says free per call. No provider request was made. | Plausible future source after dataset/schema review; not used. |
| `contextdev_post_news_search` | Required `searchBy.entity` company name and entity type; optional filters, date window, limit, cursor, tags. Results include URL, title, description, publisher, `published_at`, and match metadata. | News articles can carry traceable publication dates and source URLs, but articles/snippets need source review and do not independently prove all project facts. | Connected, managed credential; usage calculated after execution; observed historical usage is not a quote or hard cost bound. | Not run. Paid/usage-billed. |
| `enformion_property_v2_search` | Optional free-form query, property ID, or address fields; returns a property search response. | Property records may help corroborate addresses/ownership; they are not a structured development-project verifier and may not identify the developer. | Connected, managed credential; catalog lists 1.28 Deepline credits / USD $0.128 per result. | Not run; paid and unnecessary for this pilot. |

These tools are not interchangeable. A future selector may choose among verified providers, but neither dynamic provider routing nor automatic fallback is implemented. Any later fallback must separately pass authorization, pricing, evidence, and data-integrity checks. The Deepline company-discovery connector's Serper execution path remains separately blocked by unresolved pricing semantics and no budget controller; this project-research component does not access it.

## Identity, duplicates, and SQLite

Provider responses are normalized to typed records while preserving missing values as null. The exact stored developer ID/name is required. Subsidiary, joint-venture, affiliate, passive-owner, lender-only, or contractor-only attribution is not promoted automatically. Exact normalized project name and location matches are excluded as duplicates; name collisions with differing/unknown locations go to review, and distinct projects are not merged.

Only explicitly reviewed `verified` projects can be written. Human review is supplied separately to the orchestration function through `reviewed_project_keys`; a provider payload cannot self-assert review. Persistence independently rechecks source support, company identity, the company FK, and duplicate projects, uses a single transaction with parameterized SQL, and performs a fresh-connection readback. Qualification columns are not updated. The populated database is not migrated or recreated.

### Existing schema limitation

The current SQLite schema has no structured fields for `research_status`, `published_at`, `missing_information`, `conflicting_information`, normalization issues, or original amount/currency/value type and exchange-rate provenance. The returned research records preserve these fields and source-level monetary observations. Source publication dates, stage observations, and monetary details are copied into evidence claim text when persisted; dates are not misrepresented as retrieval dates. This unstructured storage is a known limitation. A future reviewed migration should add project research status and review JSON fields plus source publication date, source-reported stage, and structured original monetary amount/currency/value type/exchange-rate fields. No schema migration was made here.

## Controlled research pilot (2026-11-15)

The pilot selected three existing discovery-candidate company rows and used only manually inspected public company sources. No Deepline provider, paid API, or automatic connector was called. Retrieval timestamps below are UTC. The pilot results are project research only and do not alter any company's ICP qualification.

### Verified research record

| Anchored company | Project | Location/type/stage/status | Value | Outcome |
|---|---|---|---|---|
| Hanover Company (`a5b05a18-d38f-4f4a-8783-e00cc8f3c897`) | Hanover Sugar Land | Sugar Land, TX; multifamily; official project page reports under construction | `null` — not stated on the reviewed page | `verified`; one manually reviewed project saved to SQLite, with two evidence records. Company qualification remains `NULL`. The status is company-reported and should be rechecked before using as a current pipeline signal. |

Evidence: [Hanover Sugar Land](https://www.hanoverco.com/property/hanover-sugar-land/) (source title: “Hanover Sugar Land - Hanover Company”; `published_at: null`; accessed `2026-11-15T21:23:22Z`; supports project name, Sugar Land, Texas location, multifamily type, 360 units, and on-page under-construction status); [Hanover Multifamily Development](https://www.hanoverco.com/multifamily/) (source title: “Development Excellence - Hanover Company”; `published_at: null`; accessed `2026-11-15T21:23:22Z`; supports Hanover's direct multifamily development capability and portfolio framing). Both are company-owned sources, not independent confirmation.

### Needs Review items

| Anchored company | Observed record | Reason not promoted |
|---|---|---|
| MAA (`7d584d6f-a5aa-4854-8609-71151c60a730`) | Q3 2026 report states that MAA began construction of multifamily communities in Northern Virginia and Nashville and a Kansas City Phase II expansion; the aggregate development table covers eight projects. | The reviewed release does not provide project names for these new starts in the cited passage/table. The aggregates cannot safely be split into named project records. Project name remains `null`; no rows saved. |
| Lincoln Property Company (`a6e2aefd-484f-4174-883e-8bf587400d3e`) | The Shoppes at The Gathering retail center, Alpharetta, GA. Lincoln's April 24, 2025 announcement says the retail center would be developed and managed by Lincoln, with site work commenced, vertical construction scheduled for fall 2025, and delivery anticipated in Q4 2026. | The source distinguishes the retail center from the larger Gathering community: Brock Built develops the residential component. Q4 2026 is still in progress at the research date, but no later status source was found. Keep actual current construction/completion status unverified and `needs_review`; no row saved. |

Evidence: [MAA Q3 2026 results](https://ir.maac.com/news-events/press-releases/news-details/2026/MAA-REPORTS-THIRD-QUARTER-2026-RESULTS/default.aspx) (`published_at: 2026-10-28`; accessed `2026-11-15T21:23:22Z`; company-reported construction starts and unnamed aggregate); [Lincoln Property Company announcement](https://www.lpc.com/local-news/lincoln-property-company-announces-new-retail-center-at-mixed-use-development-in-alpharetta-georgia/) (`published_at: 2025-04-24`; accessed `2026-11-15T21:23:22Z`; company-reported project and historic schedule, not current completion evidence).

No duplicate projects were found among these three pilot records. The two review items were not written to SQLite. The database contained 18 organizations, 0 projects before the pilot, and 66 company evidence rows; after persistence it contains 18 organizations, 1 project, and 68 evidence rows. All 18 qualification statuses remain `NULL`.

## Limitations

- The Python module validates, normalizes, reviews, deduplicates, and persists caller-supplied evidence; it does not retrieve sources itself.
- A dynamic provider router, paid budget controller, project-source execution client, and manual-review UI are not implemented.
- Source publication dates, research review metadata, and structured monetary provenance cannot all be represented by the current database schema; see the migration note above.
- Company-owned pages can support what the company reports, but do not independently verify every status claim.
