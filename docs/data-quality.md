# Phase 9.1 — Data Quality Assurance

## Scope and current boundary

The gtm_engine.quality package evaluates existing SQLite company, project, contact, email candidate, verification, and provenance records. Assessment is deterministic and read-only. It never changes source data, creates contacts, calls a provider, or approves a record. The separate `gtm_engine.export` package consumes fresh QA assessments to write local CSVs; it does not change the source database or import into a CRM. See [`csv-export.md`](csv-export.md).

QA outcomes are EXPORT_READY, NEEDS_REVIEW, and NOT_ELIGIBLE. Missing or conflicting evidence produces review. A definitive policy failure can produce NOT_ELIGIBLE. Every result includes stable issue codes, source row identifiers, and a snapshot fingerprint. The fingerprint supports change detection; it is not an authorization token.

## Rules and evidence

The qualification rules in business-context.md and config/qualification-rules.json remain authoritative. QA does not create qualification decisions. A company needs a current, evidence-bound approved Qualified decision, and one single project must independently meet all hard project requirements. It never combines facts across projects. Project evidence must have valid source URLs, linked project identity, relevant value support, direct developer involvement, and dated evidence for current status. The QA engine validates stored evidence shape and references; it does not fetch source pages or independently prove their claims. Retrieval timestamps and publication dates remain separate. No universal freshness limit is added; existing contact employment evidence continues to use its approved 365-day rule.

Company name, official domain, recorded US location/presence, direct developer classification, company evidence, and project evidence are checked. Structured evidence_metadata_json facts are treated as supporting data only and cannot authenticate an approval.

Contact QA reuses the contact evidence validator and persona matcher. It checks source-backed identity, exact employer association, current employment, seniority/persona, title, professional profile, and publication date. Same-name contacts are not merged. A confirmed duplicate currently requires matching company, normalized name, and supported profile URL. The schema has no trusted email ownership approval state, so caller-supplied or status-field email values cannot confirm contact duplicates. Cross-company matches are not merged.

Email candidates remain separate from contacts.email_address. QA checks candidate domain and provenance, independent verifier status, current evidence fingerprint, and identity status. Invalid is not eligible; Risky, Unknown, and incomplete identity remain in review. A provider Valid result alone does not verify mailbox ownership.

## Deduplication

Company domain normalization handles case, URL schemes, www, trailing dots/slashes, and IDN conversion without reducing subdomains to their parent domain. Shared domains, same names, and same name/domain alone yield possible duplicates. A confirmed company duplicate requires explicit evidence that records identify the same legal entity. Documented subsidiary/JV or other legal-entity relationships remain distinct and are never merged. QA only flags; it never deletes or merges.

## Qualification, approvals, and export readiness

The production qualification persistence API and can_discover_contacts() remain deny-all. Qualification labels in companies.qualification_status, mutable JSON, provider claims, and caller-supplied flags do not authorize export. Qualification decisions are revalidated through the existing evidence/rules snapshot check.

The Phase 8 schema stores verification outcomes and the state “Eligible for Policy Approval,” but no authenticated email ownership approval store exists. Consequently real company/contact records cannot become EXPORT_READY today. No synthetic authorization is available outside isolated unit tests. When every condition appears satisfied but the production gate denies, QA reports NEEDS_REVIEW with an authorization issue.

The export-ready query recomputes live eligibility on every call. It does not trust stored old QA status, so changed source evidence, a stale qualification snapshot, or invalidated verification is reflected immediately. The query is a read-only eligibility projection, not a CSV exporter.

## Persistence and migration

Schema v5 adds data_quality_runs and data_quality_results. A run stores its policy version, UTC evaluation time, and record count; results retain entity references, stable issue codes, source row IDs, and a snapshot hash. Results intentionally avoid storing email addresses, raw evidence, or full PII. Database constraints enforce company/contact relationships and uniqueness within a run. SQLite triggers prevent ordinary update/delete operations. These are database-level safeguards, not cryptographic immutability against a user with direct database-file access.

persist_quality_run() computes a fresh assessment under a SQLite write reservation and appends it transactionally. Callers cannot supply a report or authorization Boolean. Persisted assessments are history only; every queue query recomputes from source records.

Migration v5 is ordered and idempotent. It must be tested on disposable v1–v4 databases. The populated pilot database is not migrated by Task 9.1.

## Issue codes

Stable codes include MISSING_COMPANY_NAME, MISSING_COMPANY_DOMAIN, MISSING_COMPANY_EVIDENCE, MISSING_DISCOVERY_PROVENANCE, US_PRESENCE_UNVERIFIED, DEVELOPMENT_INVOLVEMENT_UNVERIFIED, SOURCE_URL_INVALID, RESEARCH_TIMESTAMP_MISSING, PUBLICATION_DATE_INVALID, DUPLICATE_COMPANY, POSSIBLE_DUPLICATE_COMPANY, MISSING_PROJECT_VALUE, PROJECT_VALUE_BELOW_THRESHOLD, PROJECT_VALUE_EVIDENCE_UNSUPPORTED, PROJECT_STAGE_UNVERIFIED, PROJECT_STATUS_UNVERIFIED, PROJECT_SOURCE_UNDATED, PROJECT_DEVELOPER_UNVERIFIED, PROJECT_EVIDENCE_MISSING, PROJECT_EVIDENCE_INVALID, PROJECT_IDENTITY_INCOMPLETE, MISSING_QUALIFYING_PROJECT, NO_INDEPENDENTLY_QUALIFYING_PROJECT, EXCLUDED_PROSPECT_ENTITY, QUALIFICATION_NOT_APPROVED, CONTACT_EMPLOYMENT_UNVERIFIED, CONTACT_EMPLOYMENT_CONFLICT, CONTACT_PERSONA_INELIGIBLE, CONTACT_PERSONA_UNVERIFIED, CONTACT_PROFILE_UNVERIFIED, MISSING_CONTACT_NAME, MISSING_CONTACT_TITLE, DUPLICATE_CONTACT, POSSIBLE_DUPLICATE_CONTACT, MISSING_EMAIL_CANDIDATE, EMAIL_DOMAIN_MISMATCH, EMAIL_CANDIDATE_NOT_PENDING, EMAIL_NOT_INDEPENDENTLY_VERIFIED, EMAIL_STATUS_INVALID, EMAIL_STATUS_RISKY, EMAIL_STATUS_UNKNOWN, EMAIL_IDENTITY_UNAPPROVED, EMAIL_IDENTITY_UNVERIFIED, EMAIL_POLICY_NOT_ELIGIBLE, EMAIL_VERIFICATION_STALE, MISSING_PROVIDER_PROVENANCE, VERIFICATION_TIMESTAMP_INVALID, and PRODUCTION_AUTHORIZATION_UNAVAILABLE.

## Pilot and production limitations

The implementation includes fictional disposable-database fixtures and an authorization-mocked positive company path for tests only. Production authorization remains disabled. The existing 18-company dataset is only evaluated read-only; no record is promoted. See the final Task 9.1 audit report for actual counts and test results.

Before production readiness can be enabled, the project needs a trusted human identity and permission system for qualification and email ownership approval, a reviewed evidence capture process, explicit policy for employment/evidence currency, and independently reviewed export authorization. The Task 9.2 export service now writes sanitized, allowlisted local CSV reports from the live eligibility query, but production-ready company/contact rows remain blocked by those authorization requirements.
