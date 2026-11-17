# Production Qualification Authorization and Human Review

## Current status

The repository has no configured identity provider, application server, authenticated browser session, or production reviewer directory. Production authorization therefore remains **deny-all**: the review service constructs `DenyAllReviewerAuthenticator` internally; public service construction has no authenticator override; `persist_qualification()` remains disabled; `can_discover_contacts()` remains false; and direct contact repository writes continue to reject. This work does not enable production approvals or contact discovery.

Implemented here: a role-aware authentication interface, an offline read-only HTML review report, and explicit SQLite inspect/backup/migrate/recovery operations. Not implemented: OIDC login/callback/session handling, a hosted authenticated UI, production role provisioning, or the trusted authorization adapter. The offline report has disabled controls and no action endpoints.

## Trust model and OIDC setup required

Identity must originate from a verified OIDC session in a trusted server-side adapter. Do not accept identity, role, approval, or acknowledgement from AI output, request body, URL parameters, arbitrary headers, or a typed username. A deployment must select and configure an approved OIDC provider and application registration; set and verify issuer, client ID/audience, redirect URI, signing-key discovery, authorization-code flow with PKCE, state and nonce checks, token issuer/audience/signature/expiry, and secure server-side sessions. Use Secure, HttpOnly, SameSite cookies and CSRF protection for state-changing requests. Store client secrets in the deployment's secret manager, never in this repository. No provider or credentials are configured by this project.

The adapter must map verified provider groups/claims to the local roles below on the server. Only the Admin role may manage mappings. No application route for changing roles exists yet. Before activation, independently review provider configuration and adapter code; do not add a caller-configurable authenticator to `QualificationReviewService`.

## Roles and server-side operation checks

`ReviewerRole` defines `Reviewer`, `Admin`, and `Agent`. A trusted adapter returns an `AuthenticatedReviewer` containing a verified subject reference and typed roles. Review approval, rejection, and evidence requests require Reviewer or Admin. Invalidating an active decision requires Admin. Agent is proposal-only and cannot approve, reject, request evidence, or invalidate. Roles in the Python interface are meaningful only when constructed by a trusted, reviewed authenticator; these data classes are not credentials. Current production authentication always denies.

## Offline review report

Generate a standalone read-only report from a database path with:

```powershell
$env:PYTHONPATH = "src"
python -m gtm_engine.qualification.review_console data/gtm_engine.db .\private-review.html
```

The report shows pending requests, proposed status, rule-level evaluation, project facts, source URLs and claims, missing/conflicting information, request history, and evidence/rules fingerprints. It marks stale snapshots and disables acknowledgement and decision controls. It makes no HTTP requests or writes to the database. The HTML can contain private research details; write it only to an approved private location and keep it out of Git. This is an inspection aid, not an authenticated application, and cannot execute decisions.

## Approval workflow after trusted application exists

The application must authenticate the human, authorize the specific operation and request, render the current report, and bind an explicit acknowledgement to the combined fingerprint of the exact evidence and rules fingerprints displayed. The backend must re-check reviewer permissions, request state, company/project/evidence snapshot, rules version and fingerprint, and proposal facts inside the transaction; it must rerun the deterministic qualification engine. At least one single project must independently satisfy every hard project criterion. Separate projects cannot be combined. A reviewer cannot override missing/conflicting mandatory evidence or approve a `Needs Review` result. Decisions remain append-only, prior decisions are preserved, and supersession/invalidation removes current eligibility.

The review service already implements the recomputation, stale snapshot rejection, transactional decision history, and role checks at its authenticator boundary. Its production authenticator remains deny-all until the trusted adapter and UI exist. SQLite triggers provide database-level safeguards, not cryptographic immutability against privileged file/schema access.

## Contact Discovery

Production `can_discover_contacts()` remains deny-all and direct repository writes enforce the same restriction. Do not enable contact discovery from a company status column, a JSON reason, a caller-supplied role, or this static report. A future authorized gate must validate a current approved decision in decision history, reviewer provenance, current rules and evidence fingerprints, the qualifying project relationship, and no revocation/supersession under the same consistency boundary as persistence. Provider execution is not part of this feature.

## Database operations

All operations below are explicit. Test them on disposable copies first. Stop application writers before operational migration or recovery. Never point them at the populated pilot database without separate explicit authorization and a verified backup/restore plan.

```powershell
$env:PYTHONPATH = "src"
python -m gtm_engine.database_admin version data/gtm_engine.db
python -m gtm_engine.database_admin validate data/gtm_engine.db
python -m gtm_engine.database_admin backup data/gtm_engine.db .\private-backup.db
```

The backup uses SQLite's online backup API, which captures a consistent committed snapshot including WAL content. The command refuses to overwrite an existing backup, and validates schema version, `integrity_check`, and `foreign_key_check` before reporting success.

Migration requires an exact resolved target confirmation and a new backup destination:

```powershell
python -m gtm_engine.database_admin migrate data/gtm_engine.db `
  --confirm-target "D:\GTM-CLIENT\metadology-gtm-engine\data\gtm_engine.db" `
  --backup .\private-pre-migration.db
```

The migration command validates before and after applying ordered migrations. On failure, it attempts recovery from the verified backup and reports the outcome. Recovery requires a valid source backup, exact target confirmation, an additional safety backup of the target, and no target WAL/SHM sidecars (which indicate the file may still be in use):

```powershell
python -m gtm_engine.database_admin restore .\private-pre-migration.db data/gtm_engine.db `
  --confirm-target "D:\GTM-CLIENT\metadology-gtm-engine\data\gtm_engine.db" `
  --safety-backup .\private-before-restore.db
```

The commands do not apply migrations automatically at application startup beyond the existing explicit `initialize_database()` call. The CLI does not authenticate an operator or prove production change approval; path confirmation is an operational guard, not identity authorization. Use OS access controls, protect and verify backup files, keep them outside Git, and follow the approved maintenance process. Recovery via file replacement requires all application connections to be closed.

## Enablement blockers

Before production approvals or contact advancement: configure and independently verify the OIDC provider; implement and security-review server-side sessions and CSRF controls; map trusted groups to roles; build a hosted UI that acknowledges the exact packet; verify the adapter cannot be injected or bypassed; test concurrent and replay cases; establish controlled database backup, migration, monitoring, and recovery procedures; and obtain separate approval to migrate/enable the production environment. Until then, use proposals and offline inspection only.
