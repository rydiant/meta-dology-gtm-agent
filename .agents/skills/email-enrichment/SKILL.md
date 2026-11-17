---
name: email-enrichment
description: Find and review professional work-email candidates for an existing authorized contact using the configured provider waterfall. Do not use for contact discovery, email verification, or outreach.
---

# Email Enrichment

Use this skill only for an existing contact whose employer and company association are already stored and whose Contact Discovery eligibility gate permits processing.

## Inputs and authoritative records

Required request concepts are the existing contact ID and associated company ID. The system must load the contact's name, profile URL, company association, and domain from trusted database records. Do not replace those fields with caller text. Reject mismatched IDs and incomplete stored identity. Provider order and the maximum attempt count may be configured; the limit defaults to three and cannot exceed three. Run budget approval must come from the trusted authorization boundary, never request JSON, a Boolean, a typed reviewer name, or a provider response.

Read [`docs/email-enrichment-providers.md`](../../../docs/email-enrichment-providers.md) before selecting providers. Its catalog rates are snapshots, not verified current prices. The provisional sequence is Findymail, Datagma, then Prospeo; choose Findymail's name or LinkedIn tool from the stored inputs. Skip a provider when required inputs, an enabled adapter, verified price, rate limit, or budget reservation are unavailable.

## Execution and candidate handling

- Check `can_discover_contacts()` and trusted run-specific authorization before any provider invocation or contact-linked write. Both gates currently deny in production; do not bypass them.
- Count every actual provider invocation, including failed calls, against the maximum. There are no automatic retries by default. A retry is allowed only after a future reviewed provider policy documents transient errors, idempotency, billing, and explicit run authorization.
- Reserve provider cost and attempt capacity atomically before invocation. Stop if cost, billing unit, response reconciliation, or the approved contact-run budget is unknown or insufficient. The project's USD $2 ceiling is not permission to spend. Batch-wide budgets spanning multiple contacts are not implemented.
- Do not call live Deepline or paid providers in this implementation. The default registry has no live adapters. Use only fictional fixtures in offline tests.
- Validate email syntax, reject personal domains, require the exact stored company domain, and compare provider-returned identity claims with the stored person. A provider lookup is not independent evidence or deliverability verification.
- Keep possible emails in the separate candidate review store with provider/tool ID, retrieval timestamp, input fingerprint, status, and reasons. Never copy candidate emails into `contacts.email_address` or mark them Verified/Deliverable. Missing or conflicting identity remains Needs Review.
- Preserve actual invocation outcomes and skipped-provider reasons. Do not store credentials or full raw responses. Never send email, message contacts, or enroll them in outreach.

## Current implementation limits

Provider selection and orchestration use mock adapters in isolated tests only. Production authorization is deny-all, provider execution is disabled, pricing is unverified, and automatic retries, verification, CRM writes, and outreach are not implemented. Do not describe synthetic results as real enrichment performance.
