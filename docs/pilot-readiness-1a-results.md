# Pilot Readiness 1A — Offline evidence capture

## Architecture and migration

Migration v9 adds `evidence_capture_revisions` and `evidence_capture_observations` and leaves existing evidence, company, project, decision, and workflow rows in place. The existing `source_evidence` table remains the citation index. Each capture revision is paired with one immutable citation and inherits its company and project foreign keys. A capture and its citation commit together inside a SQLite writer transaction. An observation records a later retrieval of the same material revision. Initialization validates the v8 simulation guards and the new v9 capture guards before committing the version increment. Database administration checks both sets of guards. Existing workflow commands continue to accept v8 and also accept v9. [Migration](../src/gtm_engine/migrations/0009_evidence_capture.sql)

The capture service requires an existing v9 database and explicitly excludes the populated pilot database. Callers supply source content from offline storage. The service exposes `capture_source()`, `capture_history()`, `assess_evidence()`, and the deny-all `verify_evidence()` boundary. [Python service](../src/gtm_engine/evidence_capture.py)

## Evidence and revisions

- Each capture preserves the original URL, optional final URL, source type, title, publisher, stable source identifier, excerpt locator and text, optional publication date, and UTC retrieval and ingestion timestamps. The service checks claimed identities against saved records. Companies with the same normalized name require resolution before capture. A same-named project requires a supplied location that matches the selected project and distinguishes it from every competing record. Invalid or ambiguous scope, missing citation fields, and unsafe URLs are rejected.
- Structured project claims preserve the developer relationship, amount, currency, monetary basis, stage, status, and the source's as-of date. Unknown values remain null. A documented amount is stored as decimal text with its original currency and basis. No currency conversion, cost inference, or update to the project's stored value occurs.
- Canonical content has a SHA-256 fingerprint. If the caller supplies source bytes and an opaque artifact reference, the service computes and records a separate digest of those bytes. Storage and access control for the original artifacts are external to this component. The service keeps the supplied excerpt and metadata locally, and an absent artifact places the capture in review.
- A stream is scoped to the company, optional project, original URL, stable source identifier, and excerpt locator. Identical content returns the current revision. When its retrieval time is newer, an append-only observation preserves that time without creating a second material revision. Changed content requires the current predecessor ID and a retrieval later than both that revision and its latest observation. A URL or locator change starts a separate stream, whose evidence is assessed alongside existing streams for that entity.
- Historical revisions remain available. Assessments use only the current revision from each stream and flag missing information, conflicting current claims, or disagreement with saved project facts. A reported as-of date provides context for a future verifier. Establishing that a stage or status is still current requires independent review.

## Verification and invalidation

A complete capture is **Pending Review**. An incomplete or conflicting evidence set is **Needs Review**. The record's stored status reflects its capture context. A scope assessment recomputes the current status across sources. A digest checks stored content consistency. Source authenticity, issuer identity, excerpt accuracy, and claim relevance still require independent verification.

The evidence snapshot binds the current company and project fields, derived review issues, and the current revision IDs, material fingerprints, and revision retrieval timestamps. An old snapshot is rejected after a revision, even if a later revision restores the original content. A recurring observation of identical content leaves the material snapshot intact. Legacy qualification request and workflow receipt checks also detect changes to their citation membership. Qualification review separately binds the rule version and digest. Migration alone preserves historical snapshots. Appending material evidence can make a related snapshot stale while leaving its receipt or decision history intact.

Capture citations cannot supply legacy caller-attested facts. A company with capture evidence remains in Needs Review until the capture path can supply independently verified facts. Company qualification persistence and Contact Discovery remain gated. The capture service accepts no reviewer identities or approval flags and cannot write a verified status. SQLite guards protect the append-only path under ordinary application access. Privileged database-file access is outside that guarantee. [Existing approval boundary](qualification-review-authorization.md)

## Offline verification

Preflight passed 453 tests on schema v8, including the stale-employment and CSV regression fixes. The final suite passed **467 tests with zero failures or errors**. The 14 new tests use fictional sources and disposable databases to cover valid capture, missing and non-USD amounts, conflicts, identity and URL checks, concurrent duplicate capture, revisions, stale snapshots, rollback, append-only guards, and denied approval. The migration tests cover v8 upgrade, failed migration rollback, repeated initialization, legacy citation preservation, and rejection when a schema guard is missing.

A disposable v8 workflow ran discovery, project research, and provisional qualification before migration. All three receipts and stage statuses matched after migration to v9.

Read-only checks on the populated pilot confirmed schema v1, integrity `ok`, zero foreign-key violations, 18 companies, 1 project, 68 evidence records, 0 contacts, and 18 NULL qualification statuses. The SHA-256 matched the preflight baseline.

## Final engineering audit

The audit reproduced two defects on disposable databases. Deduplication discarded the retrieval time of identical content, which let an older changed capture supersede a newer observation. Capture also accepted a caller-selected ID for indistinguishable same-named projects. The observation ledger now records later repeat retrievals without creating duplicate material revisions. Identity checks now hold ambiguous company or project matches, and assessment fingerprints include the resulting review issues.

The audit baseline passed 467 tests. The final suite passed **472 tests with zero failures or errors**, including five additional tests for retrieval ordering, competing writers, ambiguous company and project identities, and unknown publication dates. Independent smoke checks covered fresh v9, v1/v7/v8 upgrades, repeat initialization, two processes starting v8-to-v9 migration, and a blocked premature commit. Existing citations, qualification history, workflow receipts, and stage statuses survived migration. A forced process exit between citation and revision inserts left no partial rows. Workflow CLI help, dry run, denied production run, create-plan, status, guarded resume, and repeated stop passed on disposable storage.

## Requirements before authenticated use

The next review milestone needs approved private artifact storage and source handling, an authenticated verification authority, reviewer role and permission checks, and append-only verification decisions that bind exact revision and rule fingerprints. Reviewers need a way to compare excerpts to retained artifacts, record a reason, and revoke or supersede decisions. The existing qualification history remains separate. A future trusted handoff must recheck permission and evidence at dispatch and persistence. [Pilot readiness design](pilot-readiness-review-design.md)

The controlled real-company pilot remains blocked. This implementation operates offline with production verification and contact authorization disabled.
