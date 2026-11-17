# Qualification Review and Authorization

## Status and existing boundary

Phase 5 evaluation is provisional. It deterministically evaluates structured facts linked to saved source-evidence IDs, but those fact values and their `reviewed` flags are caller assertions. The engine always returns `qualification_status: Needs Review`; its rule result is only a proposal. `persist_qualification()` remains disabled. Phase 6's production `can_discover_contacts()` remains deny-all regardless of the company status field or JSON in `qualification_reason`.

No trusted identity provider, authenticated application session, reviewer-role service, or review UI is configured in this repository. This implementation adds an authentication interface and a production deny-all authenticator. The review service's production constructor does not accept a caller-supplied authenticator, identity, approval flag, or final status. A test-only synthetic authenticator is defined only in `tests/test_qualification_review.py` and is used with temporary databases.

## Trust model

1. An AI or other caller may submit structured facts as a **proposal**. Those facts and their assertions are untrusted.
2. A human reviewer must inspect the deterministic rule explanations and the actual saved source-evidence records in the review packet.
3. A trusted application identity component must derive the reviewer subject from a verified session, authorize that reviewer for the specific operation and request, and bind approval to the exact evidence snapshot displayed to the reviewer.
4. The backend re-loads saved records and current rules, recomputes the result, and writes the final decision transactionally. A reviewer cannot override missing or conflicting hard-rule evidence.

The `ReviewerAuthenticator` interface expresses this boundary. Its `authorize` operation receives an operation, resource ID, and evidence snapshot fingerprint. A future implementation must validate session identity and role, confirm that the matching review packet was shown, and return an authenticated subject reference. It must not accept a username, email, reviewer ID, token, JSON approval, or Boolean from the AI request. `Reviewer`, `Admin`, and `Agent` roles are defined; Reviewer/Admin may approve, reject, and request evidence, Admin alone may invalidate, and Agent cannot finalize. The current `DenyAllReviewerAuthenticator` returns no identity and therefore blocks all such operations in production. See [`production-qualification-authorization.md`](production-qualification-authorization.md) for the offline report, OIDC requirements, and database operations.

## Review workflow

`QualificationReviewService.submit_review_request()` loads the company, projects, source evidence, and current configuration. It recomputes the provisional assessment and stores a `Pending Review` request, structured proposed facts, rule-level evaluation, relevant IDs, rules version/fingerprint, and a fingerprint of company/project/evidence inputs. It records `Proposed` and `Pending Review` events. The idempotency key is unique per company; reusing it with different facts, evidence, or rules is rejected.

`get_review_packet()` returns the assessment, all source records in the captured evidence snapshot, project records, event history, and current rules/snapshot freshness. `review_console.py` can render pending packets as a standalone read-only HTML report with disabled controls; it has no approval endpoint. Production approval is not available until a trusted application ensures this packet is actually presented and acknowledged by the authenticated reviewer.

The authenticated review service supports:

- **Approve:** Recompute against the current saved records and rules; refuse stale fingerprints, rule changes, altered facts, or a `Needs Review` outcome. A Qualified decision requires at least one single project to independently satisfy every project-level rule. Multiple qualifying projects are allowed; their facts are not combined across projects. The service derives the final status; the caller cannot choose it.
- **Reject:** Append a rejected decision with the authenticated reviewer reference and reason. It never promotes the company.
- **Request more evidence:** Append an event and keep the request pending.
- **Supersede:** A later approved decision records a new history row referencing the prior decision and atomically replaces the active decision pointer.
- **Invalidate:** Append an invalidation event, remove the active pointer, and set the materialized company status to Needs Review.

All timestamps are UTC ISO 8601. Decision and review-event rows reject UPDATE and DELETE through SQLite triggers. Review request snapshots are immutable; lifecycle status changes are constrained. A single active-decision row per company prevents two active approvals. `qualification_reason` is only a convenience summary that points to the durable decision ID; it is mutable and is not an audit log.

## Database migration

Schema version 2 is an additive migration at `src/gtm_engine/migrations/0002_qualification_review.sql`. It creates review-request, review-event, decision-history, and active-decision tables without changing company, project, or evidence IDs. Foreign keys are enabled by the existing connection layer. The migration runs inside `BEGIN IMMEDIATE` and advances `PRAGMA user_version` only after the SQL succeeds. It is idempotently applied by `initialize_database()` to databases at version 1; version 0 initializes the existing schema first.

The migration was exercised against isolated temporary version-1 databases. It preserves company, project, and evidence IDs and validates integrity and foreign keys. **The populated pilot database was not migrated.**

### Operational migration plan

Before any operational migration:

1. Stop application writers and make a verified SQLite backup using the SQLite backup API or an offline copy after all connections are closed.
2. Record database file size/hash, schema version, row counts, `PRAGMA integrity_check`, and `PRAGMA foreign_key_check` output.
3. Run the migration on a copy first; verify row IDs/counts, schema version 2, review tables, integrity, and foreign keys.
4. Apply to the operational file only after an approved maintenance window and backup restore test.
5. Re-run the same checks and verify existing company qualification statuses were not rewritten by migration.

Rollback is restore-from-backup. Do not drop the new tables or erase decision history as a routine down migration. This implementation has no migration CLI, backup automation, or production deployment process. SQLite triggers are application-level guardrails, not cryptographic immutability: a person with direct database-file or schema access can replace the file, remove triggers, or alter records.

## Contact Discovery eligibility

The production `can_discover_contacts()` function intentionally remains `False` for every company. Before it can be enabled, a future gate must verify the active decision-history row, authenticated approval provenance, final Qualified status, current rules version/fingerprint, current company/project/evidence fingerprint, the independently qualifying project relationship, and absence of invalidation or supersession. It must perform the check under the same database consistency boundary used by contact persistence. It cannot rely on the materialized company status or `qualification_reason` JSON.

The private `_has_current_qualified_decision()` helper revalidates snapshots for offline tests and design verification only; it is not wired to the production contact gate. Synthetic gate patches appear only in tests using fictional records and isolated temporary databases. Existing real contact-provider, email, and outreach behavior is not enabled by this work.

## Implemented versus outstanding

Implemented: additive v2 schema migration; review requests and idempotency; source/evidence snapshot packets; rules and evidence fingerprints; append-only decision and event history; authenticated-operation interface; deny-all production authenticator; transactional approval, rejection, evidence request, invalidation, and supersession service logic; current-snapshot revalidation; and offline synthetic tests.

Not implemented or independently verified: an identity provider, authenticated session handling, reviewer role provisioning, hosted authenticated review application, enforcement that a human viewed the displayed sources, source-page fetching or authenticity verification, cryptographically signed decisions, database encryption/access controls, scheduled production backups, and production migration approval. Offline report rendering and explicit backup/validation/migration/recovery CLI commands exist, but do not authenticate an operator or enable approvals. No production decision can currently be finalized, and no company can currently advance to Contact Discovery.

## Production enablement requirements

Do not enable approvals or Contact Discovery until a separately reviewed application integration provides verified human identity and roles, binds review acknowledgement to the displayed evidence fingerprint, protects the service from caller-configurable authenticators, deploys and verifies schema v2 with tested backups, audits source-evidence review procedures, and proves the active-decision gate against stale/altered records and concurrent writes. Re-run security and regression tests before any production authorization change.
