---
name: contact-discovery
description: Identify and verify evidence-backed development decision-makers at an existing, ICP-qualified company after the trusted contact-eligibility gate permits discovery. Use for professional stakeholder discovery only; not for company discovery, ICP qualification, email or phone enrichment, or outreach.
---

# Decision-Maker Discovery

## Authority and gate

Read `AGENTS.md`, `docs/business-context.md`, `docs/database.md`, and `docs/icp-qualification.md` before using this skill. Business and ICP rules remain authoritative in `docs/business-context.md`. This skill identifies potential professional buying stakeholders; it does not qualify the company or authorize progression.

Start with an existing SQLite `company_id`. Load its name, website, and domain from the database. Call the existing qualification eligibility gate before any provider request. Do not accept caller-provided company identity, `Qualified` text, `authorized` or `reviewed` Booleans, or JSON fields as proof of eligibility. If the gate denies access, stop before provider invocation and return a blocked result. The current gate denies all companies until trusted Phase 5.1 authorization is implemented. Never override it. Synthetic tests may mock a trusted gate only with fictional data and isolated temporary databases.

## Target personas

Use the configured priorities in `docs/contact-discovery.md`:

1. VP / Head / SVP of Development; Chief Development Officer.
2. Director or Managing Director of Development.
3. President, CEO, or Founder only when active development-business involvement is supported.
4. Senior capital markets or investment executives with documented development responsibilities.

Titles are discovery hints, not sufficient acceptance evidence. Match actual function, seniority, and responsibilities. Reject unrelated IT, HR, marketing, and other roles unless reliable sources establish relevant buying authority. Return no more than three accepted contacts per company (default three), and do not invent people to fill the limit.

## Evidence and handling

Treat provider results as unverified possible matches. Verify identity, current employment, exact employer entity, job title, and relevant responsibilities using separate source evidence. Keep source URLs, source publication dates when available, and UTC access timestamps. An old or undated profile does not prove current employment. The implementation sends employment older than 365 days, undated employment, conflicting titles, uncertain parent/subsidiary/JV relationships, and incomplete role evidence to Needs Review. Do not associate an executive with a parent, subsidiary, joint venture, or similarly named entity without exact-entity evidence.

Use `Accepted`, `Rejected`, `Needs Review`, and `Duplicate` as contact-research statuses; these are not ICP outcomes. Preserve unknowns as `null`. Same-name contacts with different profile URLs are distinct and require review; deduplicate only on reliable same-company profile identity. See `docs/contact-discovery.md` for the output contract, exact Deepline catalog metadata, source requirements, and current schema limits.

## Provider, persistence, and privacy boundaries

No live people-search provider is enabled. Use the disabled provider by default and fixture providers only for synthetic offline tests. Never execute Deepline search, profile, or employment-check tools in this skill unless a separate task explicitly authorizes the exact run and it passes all spending controls. No automatic paid fallback or retry. Do not enrich, generate, or verify email addresses; do not collect personal phone numbers; do not send messages or create campaigns.

Persistence must revalidate the candidate and consult the qualification gate again. Direct repository contact creation uses the same gate. Write contact and evidence links in one transaction and read back through a fresh connection. Never migrate the populated database in this skill. The existing schema does not store all contact research metadata; preserve unsupported fields in the returned record and disclose the migration limitation. Until trusted authorization exists, real discovery and persistence remain blocked.
