# Pilot Readiness 2 — Durable offline workflow handoff

## Scope

The handoff links a workflow-scoped Pilot Readiness 1B approval to an explicit, company-scoped Decision-Maker Discovery operation on disposable storage. Normal workflow execution still stops at the approval boundary. The handoff has no CLI dispatch command. Its installed service has the deny-all review authority and no dispatcher. Only isolated tests supply the private fictional reviewer and exact offline fixture provider. [Handoff service](../src/gtm_engine/workflow/pilot_handoff.py)

The successful test ran the existing offline Company Discovery, Project Research and provisional qualification services, captured company and project evidence through 1A, and recorded approval through 1B with fictional verification and reviewer records. The handoff called the shared Decision-Maker Discovery service for the approved company. That service checked identity, employer, evidence freshness, personas and duplicates. Contact persistence revalidated the accepted candidate. The test saved one fictional contact without an email, its three evidence records, the handoff-to-contact link, and the final checkpoint in one transaction. The fictional provider supplied only search rows.

## State machine

| State | Entry and next action |
|---|---|
| Authorized | Creation revalidates the approval and stores its binding. An exact repeat of the original idempotency key and binding returns the same handoff. A different request conflicts for the same workflow and company. |
| Claimed | A writer transaction revalidates authorization, reserves the only attempt and issues an opaque claim token. The stored claimant label is an audit label. The token hash alone conveys no approval. |
| Dispatching | The claim holder revalidates authorization and commits a dispatch marker. The service revalidates again immediately before calling the in-memory fixture. A second dispatch cannot acquire the same claim. |
| Completed | The service revalidates under the result writer transaction, runs shared contact validation and persistence, writes the outcome checkpoint, and rechecks authorization before committing everything together. Repeating the dispatch command with the same claim and current authorization returns the saved outcome without another invocation. |
| Blocked | Another unsettled handoff exists for this company when it attempts to claim. |
| Revoked | Approval, evidence, rules or workflow authority became invalid before the dispatch marker. |
| Requires Reconciliation | A claimed or marked dispatch is interrupted, authorization disappears after the dispatch marker, or confirmed output cannot be persisted. This state blocks further claims for the company, including claims from another workflow. |

Recovery revalidates the existing binding and quarantines an unfinished committed claim. It never calls the fixture or reallocates the claim. A crash before claim commit leaves the request Authorized with zero attempts. A crash after claim commit or after fixture dispatch leaves one attempt and requires reconciliation. Terminal states are immutable. The operator procedure for resolving a genuinely uncertain external outcome is future work.

## Binding and SQLite

Migration v11 adds `pilot_handoffs` and `pilot_handoff_contacts`. The workflow and approval are foreign-key references. The exact reviewed projects, acknowledgement, source-verification reference, evidence revisions, rules and workflow receipt remain in the referenced immutable review records. The handoff stores a fingerprint of that binding, including the normalized company domain, and recomputes it inside each authorization check.

SQLite enforces same-company links, one handoff per workflow and company, a single unsettled claim per company, permitted transitions, the one-attempt limit, and immutable link records. The handoff uses a connection-local writer guard consistent with existing workflow guards. A database value or fingerprint conveys no authority. The service still checks the current reviewer grant, verification reference, approval revision, evidence, rules, workflow receipts and cancellation. Privileged code and database-file access sit outside these guards.

The workflow status response includes a company-scoped handoff checkpoint linked to its workflow ID. The nine existing stages retain their guarded runtime states. The fixture results never complete their Human Approval or Contact Discovery checkpoints. New v11 upstream receipts track workflow-owned inputs separately from 1A capture revisions. This lets capture follow project research while the 1B approval and handoff independently bind the exact current captured evidence. Existing receipt scopes are preserved. Contact-linked evidence stays outside new upstream receipt fingerprints. [Migration](../src/gtm_engine/migrations/0011_pilot_handoff.sql)

## Offline verification

The baseline passed 492 offline tests at schema v10. The final suite passed **508 tests with zero failures or errors**, including 16 handoff tests. Those tests exercise the complete fictional handoff, authorization loss at claim, dispatch and persistence, request deduplication, wrong company or workflow scope, simultaneous claims in separate processes, and process exit before claim commit, after claim commit and after fixture execution. They also cover transaction rollback after contact insertion and ordinary SQLite attempts to mutate a handoff. The migration test covers a v10 upgrade, repeated initialization, and rollback after rejecting a premature commit.

Disposable CLI smoke checks passed for help, dry run, blocked production execution, create-plan, status, guarded resume and repeated stop. A v10 workflow retained all three original receipts and stage checkpoints after repeat v11 initialization. Read-only checks on the populated pilot confirmed schema v1, integrity `ok`, zero foreign-key violations, 18 companies, 1 project, 68 source evidence records, 0 contacts, and 18 NULL qualification statuses. SHA-256 matched the supplied baseline.

## Final engineering audit

The audit verified the 508-test baseline and reproduced two defects. A scope change during the final checkpoint write could commit contacts after approval became stale. The final authorization check now runs after that write, inside the same writer transaction. Failure rolls back the contacts, evidence, links and completed checkpoint, and leaves the dispatched handoff in Requires Reconciliation. A caller retrying after a lost success response previously received an invalid-claim error. A completed retry now checks the claim and current authorization and returns the persisted outcome without dispatching again. Historical outcomes remain readable after authorization is lost.

The final suite passed **510 tests with zero failures or errors**, including **18 handoff tests**. Independent checks covered competing dispatch attempts, revocation between the committed dispatch marker and fixture invocation, concurrent completion and cancellation, invalid contact evidence, and failures during evidence insertion. Separate process exits covered the committed dispatch marker and the gap between result commit and acknowledgement. An uncertain outcome stayed quarantined. A committed result returned one contact and its original receipt after a retry. The fixture was invoked only once.

Fresh initialization, upgrades from v1, v7, v8, v9 and v10, concurrent v10-to-v11 migration, repeated initialization, rollback and foreign-key checks passed. Existing source citations, capture revisions, review decisions, legacy qualification history and workflow receipts were preserved.

### Authorization timing

The SQLite writer lock serializes database-resident approval changes and workflow cancellation with dispatch and result persistence. If cancellation acquires the lock first, persistence is blocked. If an authorized completion commits first, cancellation preserves the historical result and blocks replay. The final in-transaction recheck also catches a scope change made by a write in that transaction.

A future authority can change outside SQLite after the last check. The existing lock cannot serialize that external state with the local commit or an external dispatch. Live integration requires a revocation-aware authorization fence or equivalent shared transactional authority at those boundaries, plus reliable reconciliation for external effects.

## Before live use

A real pilot needs an approved identity provider, authenticated operator and reviewer sessions, private source artifact storage and an independently verified record for each approved evidence snapshot. It also needs an approved manual collection channel, separately authorized dispatch and persistence, and an operator reconciliation procedure backed by reliable evidence of external effects. The offline fixture establishes no provider access, billing, outreach, CRM, or production discovery permissions.
