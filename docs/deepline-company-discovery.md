# Deepline Company Discovery Connector

## Status and scope

The repository contains an evidence-aware Python adapter for Deepline's documented CLI tool route. It supports structured discovery inputs, Serper request construction, result normalization, structured errors, and a mockable process boundary. It does not perform ICP qualification, contact research, enrichment, outreach, or database writes.

Live execution defaults off unless explicitly enabled with `DEEPLINE_ALLOW_LIVE=true`. Even when enabled, live calls are currently hard-blocked by `SERPER_COST_BASIS_VERIFIED = false` and `BUDGET_CONTROLLER_IMPLEMENTED = false`. No live provider request was made while implementing this connector. A future implementation must also require matching run-specific authorization, verified cost bounds, and a real budget controller; this repository does not implement one.

Every normalized web-search hit is returned in `review_items` with `discovery_status: "needs_review"`. A search title is retained as a source label, not accepted as verified company identity. Company website and business location remain `null` unless separately verified; this adapter currently does not perform that verification. It returns no ICP qualification outcome.

## Deepline interfaces and availability

| Interface | Inspection result | Use in this connector |
|---|---|---|
| Deepline CLI | Installed version `0.3.461`. Its help exposes `deepline tools execute <toolId> --input <JSON> --json`. CLI reported that an API key was present but unverified because `https://code.deepline.com` was unreachable. | Implemented as an opt-in subprocess transport, but live connectivity is unverified. The subprocess uses argument arrays and `shell=False`. |
| Deepline MCP | The configured MCP connector returned authenticated session status and a healthy v2 host during inspection. Tool search and describe operations are metadata-only and free. | Used only to inspect catalog and schemas; Python code does not call the host application's MCP server. |
| Runtime API | No separately documented or configured Python runtime API endpoint was found. | Not implemented. No endpoint is invented. |

The MCP and CLI status differ by channel: MCP reported a claimed session and healthy host; the CLI could not verify its own key because its host was unreachable. This does not establish that the CLI is authenticated or usable.

## Catalog findings

These identifiers and schemas were returned by the connected Deepline catalog on 2026-11-12. `connected: true` means the current Deepline account catalog reported the tool as connected; it does not guarantee successful execution.

### Selected tool: `serper_google_search`

- **Provider/tool:** `serper` / `serper_google_search`.
- **Purpose:** Google web search for company websites, pages, and news; returns organic results and related fields.
- **Required input:** `query` (string).
- **Optional inputs:** `gl` (string country code, default `us`), `hl` (string language code, default `en`), `num` (integer), `page` (integer, 1-indexed), `location` (string), `autocorrect` (boolean), and `tbs` (string).
- **Response contract:** `toolResponse.rawV2.organic` (or legacy `toolResponse.raw.organic`) contains result rows with `title`, `link`, `snippet`, `position`, optional date, and optional sitelinks. CLI output also includes status/error fields and a bounded output preview. The adapter reads the full raw organic array, never a potentially truncated preview.
- **Evidence URLs:** Each organic result's `link` is preserved as both the discovery URL and an evidence URL. A missing or invalid URL becomes a structured error; no URL is synthesized.
- **Authentication:** Deepline catalog reported the managed provider connection as available. No provider credential is embedded or read by this connector.
- **Pricing:** Catalog metadata states `0.02` credits / `$0.002` per result. Its `num` input description separately says billing is per call rather than per result. This inconsistency means a reliable maximum cost is not established; live execution must remain blocked until the current charge basis is confirmed and bounded.
- **Availability:** Reported connected by catalog search and describe for this account; execution was not tested.

### Other potentially relevant tools

| Identifier | Purpose and contract summary | Why not selected for live use |
|---|---|---|
| `exa_search` | Semantic web retrieval. Required `query`; optional type/category, result count, location, domain filters, dates, and page-content options. Results may include URL, title, text, highlights, summary, and publish date. | Connected in catalog, but usage-based pricing depends on search type, returned results, and summaries. Search recall can be noisy. No execution or cost calibration was authorized. |
| `exa_company_search` | Entity-oriented company search with company name/domain extraction; accepts query, result count, location, and content settings. | Connected in catalog; concept-driven results do not establish direct development activity or project qualification. Pricing is usage-based. |
| `govfiles_search_companies_v2` | Search US corporate registry records using `q` and optional jurisdiction/status/order/limit/page filters; can return entity names, filings, parties, addresses, and identifiers. | Connected in catalog. Registry identity/address information does not establish that a company directly develops or redevelops a qualifying project. It was not called. |
| `prebuilt/company-search` | Company search by location, industry, employee count, funding, technologies, jobs, and optional verification. | It can use paid sources and optional paid verification/roles; its observed average is not a quote or hard bound. It was not run. |

No dedicated real-estate development project research or project-role verification tool was found in the metadata searches performed. General web search can return relevant pages, but it is not a structured project verifier.

## Python usage

```python
from gtm_engine.discovery import DiscoveryInput, DeeplineCliAdapter, DiscoveryError

request = DiscoveryInput(
    geography="United States",
    industry="Real estate development",
    project_types=("Multifamily", "Mixed-use"),
    target_count=5,
)

# Safe default: raises live_disabled before starting a provider process.
adapter = DeeplineCliAdapter()
try:
    result = adapter.discover(request)
except DiscoveryError as error:
    print(error.as_dict())
```

For offline parsing, inject a synthetic response into `normalize_serper_response`. Never use fictional rows as real leads. The CLI adapter has no automatic retry, provider fallback, or database persistence. A timeout is returned as an error because a provider job could still be running; do not launch the same request again without first checking its execution state.

## Normalization, identity, and evidence rules

- The output follows the `company-discovery` JSON fields, adding top-level `errors` for failed or incomplete rows.
- `company_website` and `company_location` remain `null` unless explicitly present from a verified source. Serper organic search does not, by itself, identify a company's official website or business location.
- `discovery_source_url`, `evidence.source_url`, access timestamp, and a narrow description of what the search result supports are retained.
- Exact canonical source-URL duplicates are dropped. Canonicalization preserves query parameters that may distinguish records and removes only fragments while normalizing host casing, `www.`, and trailing slashes. Company-name labels are Unicode-normalized, case-folded, and whitespace-collapsed for collision flags; similar names are retained for identity review and are not merged. The selected Serper response has no verified company-domain field, so company-domain deduplication is unavailable until an authorized source verifies official websites.
- Source URLs containing credential-like query parameters or email addresses are rejected to avoid persisting secrets or contact data in evidence fields.
- Missing/invalid URLs, malformed rows, authentication failures, rate limits, connection errors, timeouts, provider errors, malformed JSON, and empty results remain explicit errors; they are not silently turned into a no-match result.
- Provider search snippets are not treated as proof that a company has a US business presence, is the direct prospect entity, or directly develops/redevelops a project. Subsidiaries, joint ventures, passive investors, and passive property owners are not automatically included or excluded based on snippets; entity review must apply the authoritative business rules.
- This adapter does not perform the full `$5M+` project qualification or assign `Qualified`, `Disqualified`, or `Needs Review` ICP outcomes.

## Retry, spending, and execution safeguards

- Live execution defaults off and requires both explicit local enablement and a matching run-specific authorization.
- Authorization validation checks provider/tool identity, approval reference, record scope, nonnegative finite estimates, and the USD $2.00 maximum.
- The live-path release guards remain false in code: a caller cannot override the unverified pricing basis with `cost_bound_verified=True`, and a no-op controller cannot enable execution. If enabled in a future reviewed change, the injected controller must provide pre-call checks and record successful and failed tool results. The connector does not itself verify price quotes or enforce a provider-side hard cap.
- No paid retry or provider fallback is implemented. Rate-limit, network, and timeout errors may be classified as transient for reporting, but this connector does not retry them.
- Tests use synthetic payloads and mock subprocesses only. No real company result, contact, database record, or outbound message is created.

## Future extension points and limitations

`DeeplineCliAdapter` isolates the Deepline command contract from normalization. A future transport may implement the same request/response boundary for an explicitly available MCP client or runtime API; neither is currently embedded as a Python dependency. Additional providers can implement a separate transport and map into the same result model. No dynamic multi-provider router exists.

Before enabling live research, resolve Deepline CLI connectivity/authentication, verify the current provider schema and cost basis, implement and test a code-level run budget controller with recorded spend and fail-closed request limits, then obtain explicit run-specific authorization.

## Source references

- Project requirements and qualification rules: [`AGENTS.md`](../AGENTS.md), [`business-context.md`](business-context.md), and [company-discovery skill](../.agents/skills/company-discovery/SKILL.md).
- Deepline installed CLI help: `deepline --help`, `deepline tools execute --help`, and `deepline describe --help` (read-only help commands).
- Deepline catalog metadata: `deepline_search` and `deepline_describe` MCP calls for the identifiers listed above (free metadata lookup; no provider execution).
- Deepline account guide: [Research accounts](https://deepline.com/docs/recipes/research-workflow).
- Deepline Play API reference: [Plays SDK](https://deepline.com/docs/sdk-v2/plays).

## Verification notes

Offline tests use synthetic responses and mock subprocesses. The full offline suite most recently passed with Python 3.13.17. This does not verify live CLI connectivity, provider pricing, or a working budget controller.
