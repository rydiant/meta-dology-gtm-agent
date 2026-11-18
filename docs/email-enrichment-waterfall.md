# Email Enrichment Waterfall

## Scope and status

This component prepares professional email candidates for human review for an existing contact. It is not contact discovery, independent email verification, or outreach. The implementation contains orchestration interfaces and mock adapters only. Production contact authorization remains deny-all, the production provider registry has no live adapters, and no provider execution is enabled. Independent mailbox checks are a separate mock-first workflow in [Email Verification](email-verification.md); that component also has no live provider adapter or production authorization. Catalog price snapshots in [Email Enrichment Providers](email-enrichment-providers.md) are not verified live billing.

## Inputs and trusted identity

A request identifies an existing contact and company. Names, profile URL, employer association, and company domain are loaded from database records; request-supplied identity cannot replace them. The associated contact must pass the existing contact eligibility gate and a trusted, run-specific authorization context. The current production authorization interface denies requests, so the waterfall cannot be started autonomously or by passing caller flags. Synthetic authorization exists only in isolated tests.

## Architecture and provider order

The implementation separates input validation, authorization, provider registry, provider interfaces, rate limiting, budget reservation, normalization, persistence, fallback decisions, retry policy, and reporting under `src/gtm_engine/enrichment/`.

The provisional order is Findymail, Datagma, then Prospeo, subject to the documented tool identifier, required inputs, and returned fields in the provider catalog. The registry is disabled by default, contains no live adapters, and marks all prices unverified. A provider is skipped when its adapter, input, rate limit, or verified price is unavailable. No undocumented Deepline contract is assumed.

Each actual invocation reserves attempt capacity and estimated cost transactionally before the call. Skips and failures are recorded separately from invocations. Every invocation, including a timeout or failure, consumes one of at most three attempts per contact. The default retry policy makes no retries; retry logic is disabled unless a future reviewed policy establishes transient-error semantics, idempotency, billing behavior, and run authorization. A failed provider does not authorize an unbounded or hidden paid fallback. If actual cost cannot be reconciled, the attempt keeps its actual cost as unknown (`NULL`), the conservative reservation remains held, and the run ends in `Needs Review`; the estimate is not reported as actual spend.

## Budget controls

The run authorization boundary defaults to deny. The application's USD $2 ceiling is a policy ceiling, not permission to spend. The current budget ledger is scoped to one contact per enrichment run; atomic reservations prevent concurrent workers from exceeding that contact-run budget. A batch-wide budget shared across multiple contacts is not implemented and is required before treating a multi-contact batch as one paid run. Any future live run would also need specific authorization, verified pricing and billing units, a maximum run amount, and a per-call limit. Unknown price or inability to reconcile response cost stops execution. The current registry and authorization do not enable billable requests; test costs are synthetic only.

## Candidate evidence and handling

Responses are normalized to allowlisted fields without retaining raw provider payloads or secrets. Candidate handling checks syntax, rejects personal domains, requires the stored company domain, and compares available provider identity claims with the stored contact. Name-based patterns and provider claims are not proof of ownership or deliverability. Missing or ambiguous identity remains `Needs Review`; personal, invalid, unrelated, or contradictory matches are rejected or marked conflicting. Candidate email is stored separately from `contacts.email_address` and can never be marked Verified or Deliverable by this component. Independent deliverability verification is described in [Email Verification](email-verification.md); final human approval remains unavailable.

Candidate provenance records provider and tool identifiers, UTC retrieval time, input fingerprint, provider status and safe reference fields. Attempt records retain status, estimated and reconciled cost, timestamps, and error code. Skipped providers have separate event records. These records avoid raw response and credential storage.

## Persistence and migration

Schema migration `0003_email_enrichment.sql` adds run scope, attempts, skip/stop events, and review-only candidates. Composite foreign keys bind records to the same contact and company; attempt reservations and run budget updates are transactional. Attempt, event, and candidate evidence history has SQLite-level append-only protections, not cryptographic immutability against someone with privileged access to the database file.

The migration was exercised against disposable databases by offline tests. It is not applied to the existing populated pilot database as part of this work. Back up and validate any database before a separately authorized migration. Candidate rows do not update contact email fields or qualification status.

## Failure and fallback decisions

No result, safe provider error, and malformed response may allow a next configured provider when input, price, budget, attempt capacity, and rate limit checks pass. Authentication or authorization failures, unknown pricing, insufficient budget, unknown cost reconciliation, exhausted attempts, duplicate identical lookup, and unsafe or conflicting identity stop or route to review. Rate-limit information causes the provider to be skipped or the run to stop; it does not trigger unbounded retry. Errors and skipped providers remain auditable.

## Synthetic five-contact pilot

Offline tests use fictional contacts, a temporary SQLite database, and test-only provider adapters. The deterministic fixture demonstrates no-result fallback, provider failure fallback, a wrong-domain candidate rejected, and a contact stopped by its contact-specific approved budget before provider invocation. The executed fixture totals are five contacts, ten provider invocations, three candidates marked `Needs Review`, one rejected candidate, and $0.19 simulated cost. The budget-limited contact receives no provider call. The synthetic review-candidate yield is 3/5 (60%); all three candidates remain unverified, and this is not a real-world performance estimate. No fixture email is written to a contact's verified email field. See the offline test assertions for the executed counts.

## Limitations and prerequisites for live testing

No live adapters, provider connectivity checks, paid requests, deliverability checks, contact updates, or outbound messaging are implemented. The production authorization boundary is deny-all; pricing and rate limits are unverified; provider response contracts have not been exercised live; and no independent operational budget service exists. Before any live test, implement and review trusted human identity and operation-specific authorization, verify provider contracts and pricing, add a production-grade budget controller and rate-limit policy, define data retention and incident handling, obtain run-specific spending approval, and verify that cost reconciliation and idempotency are safe. The Phase 5 qualification and Phase 6 contact eligibility gates must remain intact.
