# Company Discovery Pilot Workflow

## Scope

`gtm_engine.discovery.pilot` converts manually reviewed company records into a structured discovery report and can persist evidence-backed discovery candidates to an isolated SQLite file. It is not a search provider, does not perform source retrieval, and does not perform full ICP qualification. Deepline's live search adapter remains blocked by unresolved billing semantics and the absence of a code-level budget controller.

## Review and status rules

- A candidate requires reviewed evidence for company existence, verified US business presence, direct real estate development or redevelopment involvement, and eligible prospect-entity status. Evidence timestamps must be timezone-aware UTC. Ambiguous subsidiaries, joint ventures, and affiliates remain in review.
- Search snippets alone remain unverified review items. The pilot accepts reviewed evidence records, not raw search hits.
- Missing official websites and locations stay `null`; they are not inferred.
- Confirmed same-legal-entity duplicates are rejected. Name or domain collisions without reviewer confirmation remain in `needs_review`; distinct legal entities are not merged.
- Discovery status is not ICP qualification. Database `qualification_status` remains `NULL` for discovery records.
- The pilot database write is transactional, revalidates required candidate evidence at persistence time, checks normalized-name and domain collisions within the batch and against saved records, and checks saved records through a separate connection. Existing matching candidate records cause a failure rather than overwrite or merge.

## Local data

Use a dedicated ignored database under `data/`, such as `data/company_discovery_pilot.db`. The persistence helper initializes the existing schema without deleting rows. It writes evidence-backed candidates and named Needs Review records, including evidence where available; it leaves all ICP qualification fields `NULL`. Confirmed duplicates are reported but not inserted as companies. A review identity that collides with an existing database record is not merged. The helper does not write to a production CRM or call any provider. The application does not currently contain a reusable web-search client or a manual-review UI; curated evidence must be supplied by an authorized researcher.

## Offline verification

`tests/test_discovery_pilot.py` covers 5- and 10-record synthetic runs, within/across-batch identity handling, evidence and missing-field behavior (including eligible-entity status and UTC timestamps), search-hit review boundaries, persistence-time validation, transaction rollback, review-record persistence, preservation of prior evidence, read-back, and the absence of automatic ICP qualification. The main test command remains `python -m unittest discover -s tests -v`.
