# Email Verification

**Catalog review date:** 2026-11-18 UTC. Search and describe were metadata-only; no provider was executed, no email address was submitted, and no credits were spent.

## Purpose and status

Phase 8 separates (1) a Phase 7 discovered candidate, (2) an independently checked mailbox classification, and (3) eligibility for a later identity/policy approval. Verification speaks to provider-reported mailbox deliverability only. It does not prove the address belongs to the named person, guarantee delivery, authorize contact, or make a record outreach-ready.

`src/gtm_engine/verification/` contains a mock-first pipeline. The production contact gate and authorization boundary deny access; the registry has no live adapter; catalog rates are not verified prices. There is no campaign budget or independent verification budget. Any future provider must reserve and settle against the existing per-contact email-enrichment ledger. No live request or pilot-contact verification occurred. The populated pilot database has zero contacts.

## Deepline verification catalog

The following exact tool contracts were read using Deepline's free `deepline_search` and `deepline_describe_tool` metadata operations. “Connected / managed” is catalog metadata, not proof of live authentication or successful connectivity. Rates, observed failure indicators, and billing notes are catalog snapshots, not quotes. A missing field below means it was not documented in the inspected tool metadata.

All six described tools declare `email_status` as Deepline's normalized `EmailStatus` object with `verdict` (`send`, `send_with_caution`, `verify_next`, `hold`, `drop`), `status` (`valid`, `invalid`, `catch_all`, `valid_catch_all`, `unknown`, `do_not_mail`, `spamtrap`, `abuse`, `disposable`), `verified` (boolean), `confidence` (number or null), `reasons` (string array), and `signals`. Declared signal fields include catch-all, deliverability, disposable, role-based, free-email, abuse, spamtrap, suspect and MX/fraud data. They may be null or absent in an individual response. The provider-specific raw paths differ; adapters must not assume every provider's raw payload is interchangeable.

| Provisional rank / tool | Inputs and mapped output | Catalog connection, rate, and price | Failure billing and provider-specific notes |
|---|---|---|---|
| **1 — MillionVerifier** `millionverifier_verify_email` | Required `email` (string); optional `timeout` (integer). `email` maps from `toolResponse.raw.email`; `email_status` maps from `toolResponse.raw.result`. | Connected; managed credential lane; BYOK feature also listed. 80 requests/second. 0.06 credits / $0.006 per result. | Catalog says `ok`, `invalid`, and `disposable` results are charged; `unknown` and `catch_all` are free; failed verifications are not charged. Explicit classifications and signal model make this the most transparent provisional choice. |
| **2 — BounceBan** `bounceban_verify_single` | Required `email`; optional `mode` (`regular` / `deepverify`), `disable_catchall_verify` (`"0"` / `"1"`), and webhook `url`. Mapped result uses `result` and `score`; raw example also includes `is_disposable`, `is_accept_all`, `is_role`, `is_free`, MX, and provider fields. | Connected; managed; BYOK feature listed. Rate limit not documented. 0.06 credits / $0.006 per result. | Failure billing not documented. The webhook description says failed deliveries can be retried twice; do not configure a webhook in this workflow. `deepverify` assumes the current company domain is reliable and requires a separately supported domain. |
| **3 — ZeroBounce** `zerobounce_validate` | Required `email`; optional `ip_address`. Email maps from `raw.email`, `raw.address`, or data variants; status maps from `raw.status` / `raw.data.status`. | Connected; managed; BYOK feature listed. Rate limit not documented. 0.14 credits / $0.014 per result. | Failure billing not documented. `ip_address` is not needed for this project and must not be fabricated. |
| Hunter `hunter_email_verifier` | Required `email`. Status paths are raw `status` or `data.status`; normalized `EmailStatus` fields are declared. | Connected; managed; BYOK listed. Rate limit not documented. 0.15 credits / $0.015 per result. | Failed-result billing not documented. |
| Kickbox `kickbox_verify_email` | Required `email`; optional `timeout` (integer, milliseconds). Email maps from raw email and status maps from the raw response. | Connected; managed; BYOK listed. Rate limit not documented. 0.06 credits / $0.006 per result. | Catalog says completed verifications are charged, unknown and failed results are not; the catalog snapshot also reports an 87.2% failure-rate indicator without enough context to treat it as a forecast. Requires fresh review before selection. |
| Icypeas `icypeas_email_verification` | Required `email`. Email maps from raw email/item paths; status maps from raw `certainty` paths. | Connected; managed; 10 requests/second. 0.02 credits / $0.002 per call. | Failure billing not documented. Lowest listed rate, but its provider-specific `certainty` mapping needs further contract review before ranking it above the clearer status contracts. |

Other search results included bulk verification, asynchronous status/result retrieval, and email discovery/enrichment tools. They are not selected as single-candidate primary verifiers. In particular, asynchronous status retrieval may be free while the original submission is billable; “free poll” does not mean a free verification. Catalog credentials are managed where stated, and several tools advertise BYOK; the user's provider credentials, contract terms, and actual billing were not inspected.

### Ranking rationale and limits

The ranking is provisional and weighs explicit provider status fields, signal detail, one-email input shape, price/billing transparency, and operational caveats. It is not a measured accuracy comparison. No quality benchmark, deliverability trial, false-positive rate, or US real-estate-contact coverage test was performed. Metadata search described MillionVerifier, ZeroBounce, BounceBan, Hunter, Kickbox, Icypeas, and Findymail; the table records the six with sufficient single-address metadata for a preliminary comparison. Findymail's catalog output maps its result from a `verified` value and costs 0.28 credits / $0.028 per call; a Boolean alone is insufficient for this policy, so it is not ranked.

## Current implementation

The initial implementation registers only MillionVerifier metadata and no adapter. It never calls Deepline. Its input contract is `{ "email": "..." }`; optional `timeout` is not exposed by the service yet. It requires a stored Phase 7 candidate, exact contact/company foreign-key relationship, pending candidate state, matching Phase 7 attempt/provenance, exact stored company domain, and source-backed current contact/employer evidence before an adapter could run.

Schema v4 adds nullable `published_at` and bounded `evidence_metadata_json` to source evidence and an append-only `email_verification_records` table. Older source rows migrate with both fields `NULL`, so their employment freshness and structured identity are unknown until re-reviewed. Contact discovery now preserves source publication dates and a narrow allowlist of reviewed identity/employment/role facts. It does not persist an email address from Phase 7; a distinct `contact_email_ownership` source record must link the exact candidate address to the stored person and company. Access dates are not treated as publication dates.

Verification records retain candidate/contact/company IDs, provider/tool ID, request/idempotency fingerprints, UTC time, normalized status, provider classification/signals, bounded redacted raw JSON, source evidence IDs and fingerprint, identity result, decision, error code, and estimated/actual cost. SQLite composite foreign keys bind records to the same company/contact/candidate, and table checks enforce the status-to-decision mapping. Verification history is append-only at the SQLite trigger level, not cryptographically immutable against privileged database-file access; direct database-file writers can bypass application authorization or remove triggers and therefore remain trusted operators. The raw response can contain the candidate email and therefore stays only in the Git-ignored local database; logs and summaries omit the address. No retention period or deletion workflow has been approved, so retention duration remains an unresolved data-governance requirement before production use.

The service never writes `contacts.email_address`, never changes the Phase 7 candidate, and never marks an address approved, verified in contact storage, deliverable, or outreach-ready. `Eligible for Policy Approval` is a separate provisional decision value, not an authenticated approval. The production qualification/contact gate denies all; trusted verifier authorization and a shared budget reservation boundary also deny by default. The $2 project ceiling is not spend permission.

## Normalization and decision policy

MillionVerifier mappings use its documented `email_status.status`, `verdict`, `verified`, and `signals` fields:

- **Valid:** returned normalized email exactly matches the submission; `status=valid`, `verified=true`, and `verdict=send`; no explicit risky signal.
- **Invalid:** explicit `invalid`, `do_not_mail`, `spamtrap`, `abuse`, or `drop` verdict. The candidate is rejected.
- **Risky:** `catch_all`, `valid_catch_all`, `disposable`, `send_with_caution`, `verify_next`, `hold`, or positive catch-all/disposable/role-based/abuse/spamtrap/suspect signal. Keep for review.
- **Unknown:** timeout, provider error, missing or unsupported classification, malformed output, mismatched returned address, or insufficient evidence. Keep for review.

The explicit invalid mapping takes precedence over risk mapping. A positive provider `verified` flag alone never produces Valid. Confidence has no project-approved numeric threshold; do not invent one. A role mailbox or catch-all cannot be accepted automatically.

| Mailbox status | Identity result | Separate advancement decision |
|---|---|---|
| Invalid | Any | Rejected |
| Risky or Unknown | Any | Needs Review |
| Valid | Mismatch | Rejected |
| Valid | Needs Review / incomplete | Needs Review |
| Valid | Matched by source-backed exact-person, current-employment, company and address evidence | Eligible for Policy Approval |

An SMTP/mailbox result proves neither that an executive owns the address nor that the mailbox will accept a future message. Final approval and outreach authorization remain separate, unavailable workflows.

## Identity and evidence requirements

The service loads person, employer and domain data from SQLite. Contact identity evidence must match the stored name and profile. Employment evidence must identify the exact company and domain, title and current status, with a source publication date no older than the existing 365-day contact-discovery freshness window. A current access timestamp alone is insufficient. Parent, subsidiary, JV, or ambiguous employer relationships do not match the exact company.

The exact address needs independent source evidence tied to that person and company. Phase 7 provider provenance is required for candidate traceability but is not identity evidence. Guessed email patterns and verifier responses are not ownership evidence. Conflicting source facts reject or hold the record. Evidence metadata is a bounded allowlist; old records with missing metadata remain unresolved.

## Failure handling and spend boundaries

No automatic retry or provider fallback is implemented. Authentication/authorization, rate-limit, timeout, malformed response, or provider failures become structured Unknown outcomes if a properly authorized test execution reaches the adapter. Unsafe raw payloads are withheld, credential-like fields and inline secret patterns are redacted, provider-supplied error text is replaced with fixed error categories, and oversized data is not retained. Unknown actual cost is not treated as zero or refunded. An interrupted request may remain `Running` indefinitely; the same idempotency key is blocked, but no safe reconciliation or recovery process currently resolves an unknown provider outcome. Because a new authorization reference creates a distinct run key, operators must not re-run after interruption until provider execution and spend have been reconciled. This is another live-use blocker.

The verification package intentionally does not create a second budget ledger. The production authorization boundary returns deny; the shared-budget boundary also returns deny until it is integrated with Phase 7's existing per-contact reservation and reconciliation. Phase 7 does not have a campaign-wide budget. No provider request may run until run-specific identity/authorization, verified billing behavior, per-call bound, and shared ledger integration are independently implemented and approved.

## Synthetic five-contact test pilot

The offline test suite uses five fictional contacts, `.example.test` addresses, temporary SQLite records, deterministic evidence fixtures, a mocked verifier adapter, and synthetic cost values. The scenarios are a supported valid result, invalid address, catch-all/risky address, unknown result, and a valid mailbox with conflicting person-ownership evidence. Expected fixture metrics are:

| Measure | Synthetic count |
|---|---:|
| Candidates evaluated | 5 |
| Valid mailbox results | 2 |
| Invalid results | 1 |
| Risky results | 1 |
| Unknown results | 1 |
| Identity mismatches | 1 |
| Eligible for policy approval | 1 |
| Held for review | 2 |
| Rejected | 2 |
| Simulated provider cost | $0.018 |

The cost is a fixture value based on three simulated billable outcomes at the selected tool's catalog snapshot rate; the mock makes no request and spends no credits. These metrics demonstrate policy behavior only, not provider accuracy or live performance.

## Migration and limitations

Migration v4 is additive and tested using temporary databases from v1 through v4 and directly from v3 to v4, including rollback and repeated initialization. The populated pilot database remains schema v1 and is not migrated. Its contacts table is empty, so no real pilot verification is possible.

Before live verification: verify the current tool contract, pricing and failure billing; implement trusted reviewer identity and operation-specific authorization; connect a shared atomic per-contact budget ledger; review provider privacy/retention terms; add an authenticated review path for independent email-ownership evidence; obtain run-specific spend approval; and separately implement any approved downstream contact state changes. Outbound email and CRM actions remain disabled.
