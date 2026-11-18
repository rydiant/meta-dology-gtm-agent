---
name: email-verification
description: Independently verify an existing professional email candidate from the project's Phase 7 store. Use for deliverability review only; not for discovering people or emails, approving identity, or outreach.
---

# Email Verification

## Authority and eligibility

Read `AGENTS.md`, `docs/business-context.md`, `docs/contact-discovery.md`, `docs/email-enrichment-providers.md`, `docs/email-enrichment-waterfall.md`, `docs/database.md`, and `docs/email-verification.md` before changing or running the workflow. Business and ICP rules remain authoritative in `docs/business-context.md`.

Accept only an existing Phase 7 candidate ID. Load the email, contact, company, enrichment attempt, provenance, domain, and source evidence from SQLite; never accept caller-supplied contact/company fields or authorization flags. Require the candidate to remain `Needs Review`, its Phase 7 attempt to be a candidate, its provenance to match the attempt, the address domain to match the stored company domain, and current exact-entity employment evidence to pass the freshness policy. Missing publication dates or email-ownership evidence remain unresolved.

Check the production `can_discover_contacts()` gate and trusted run authorization before provider work or persistence. Both currently deny. Do not bypass them, patch them outside isolated synthetic tests, or treat catalog connection status as permission to run.

## Provider selection and execution

Refresh Deepline metadata with the free search/describe operations before proposing a provider. Use only exact documented tool IDs and inputs. Read `docs/email-verification.md` for the reviewed shortlist and mappings. The current primary is MillionVerifier's `millionverifier_verify_email` (`email` required, `timeout` optional); this is a provisional choice, not a live adapter. The production registry has no adapter, its catalog price is unverified, and shared budget authorization is unavailable, so execution must stop before a provider call.

Never execute a paid verifier without separate run-specific authorization that identifies provider, record count, estimated and maximum spend, and expected output. The project USD $2 ceiling is not permission. Do not retry a paid verification or silently fall back to another provider. Verification must use the existing per-contact enrichment budget ledger; a disconnected budget is not sufficient. Use fictional contacts and mocked providers in disposable databases for tests.

## Interpretation and identity policy

Normalize only provider-specific, documented output. A `Valid` mailbox result is not proof of inbox delivery or that the named person owns the address. Missing fields, unsupported values, timeouts, and provider failures are `Unknown`; catch-all, disposable, role-based, and other explicit risk signals are `Risky`; explicit undeliverable classifications are `Invalid`. Never infer Valid from a success Boolean alone or treat catch-all as Valid.

Assess the stored person, exact company entity, current employment, company domain, enrichment provenance, and independent source evidence linking the exact address to the person. A mismatch is rejected; incomplete or stale evidence is held. Do not construct email patterns. A `Valid` result with complete evidence may become **Eligible for Policy Approval** only. That is not human approval, contact authorization, deliverability certification, or outreach readiness.

## Persistence and reporting

Persist provider/tool ID, UTC timestamp, normalized and provider classifications, safe bounded raw response, evidence IDs/fingerprint, identity assessment, error, and estimated/actual cost. Keep verification history append-only. Redact credential-bearing fields and do not log email addresses. Re-evaluate eligibility and evidence under a transaction before saving. Do not mutate Phase 7 candidate provenance, `contacts.email_address`, contact verification status, or qualification state.

Decisions are separate from the four verification statuses:

- `Invalid` → `Rejected`.
- `Risky` or `Unknown` → `Needs Review`.
- `Valid` with an identity mismatch → `Rejected`.
- `Valid` with incomplete identity evidence → `Needs Review`.
- `Valid` with independently supported exact-person evidence → `Eligible for Policy Approval`.

Never mark an address approved, deliverable, or outreach-ready automatically. There is no authenticated human email-approval workflow or live provider integration yet. Report unavailable access, cost, evidence, and identity data explicitly; do not invent results.
