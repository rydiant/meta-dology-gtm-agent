# Meta-dology GTM Engineering System

## Purpose

This repository is the foundation for a modular, evidence-driven GTM Engineering system for Meta-dology. It is intended to support research and qualification while preserving source evidence, uncertainty, privacy, and approval boundaries.

## System Overview

The planned system may support lead discovery, company and project research, ICP qualification, decision-maker identification, contact enrichment, email verification, messaging preparation, and future CRM or outreach integrations. The repository includes a Deepline company-discovery adapter scaffold; live provider execution is disabled by default and its CLI connectivity and pricing bounds remain unverified.

## Planned Agent Architecture

Future capabilities are expected to be developed as focused, modular components: research and evidence collection, company/project qualification, decision-maker and contact research, and optional downstream CRM or messaging integrations. This is a planning outline, not a description of existing code or a finalized architecture. Business qualification must use the authoritative rules in `docs/business-context.md`.

## Repository Structure

| Path | Responsibility |
|---|---|
| `.agents/skills/` | Reusable Codex skills and specialized project instructions. |
| `docs/` | Business reference material and future technical specifications. |
| `src/` | Python source code, including local SQLite persistence and the mockable Deepline discovery adapter. |
| `tests/` | Automated standard-library tests and synthetic fixtures. |
| `data/` | Local research datasets and private working data; contents are ignored by Git. |
| `config/` | Non-sensitive application configuration. |
| `exports/` | Generated CSV, JSON, and other output files; contents are ignored by Git. |
| `AGENTS.md` | Project operating, engineering, security, and approval instructions. |
| `.env.example` | Empty optional placeholders for possible future integrations. |

## Business and Operating References

- **Business and ICP authority:** [`docs/business-context.md`](docs/business-context.md). Its qualification requirements are the single source of truth.
- **SQLite database guide:** [`docs/database.md`](docs/database.md).
- **Project operating rules:** [`AGENTS.md`](AGENTS.md).

## Security and API Spending

Keep credentials in local environment files, never in source control. `.gitignore` excludes environment secrets, private keys, local databases, research datasets, exports, and logs. The project policy authorizes **$0 by default** and caps any explicitly approved individual paid run at **USD $2.00**; review `AGENTS.md` before any paid operation. No API integrations are currently enabled. Outbound email and other automated outreach remain disabled by default.

## Development and Testing

Use modular Python conventions. The local SQLite persistence component uses Python's standard library. Run its offline synthetic tests with `python -m unittest discover -s tests -v` from the repository root. Live API tests and billable runs require separate approval.

## Current Implementation Status

The repository contains project instructions, business and database documentation, a local SQLite persistence component, offline database tests, and a Deepline discovery connector scaffold with mock-oriented tests. No live research request, contact enrichment, orchestration, or outbound communication is enabled.

## Future Roadmap

1. Define and validate the company-research data schema and evidence model.
2. Resolve Deepline CLI connectivity and pricing, then validate the discovery adapter and its offline tests in a Python-enabled environment.
3. Implement and test local, non-paid qualification components against `docs/business-context.md`.
4. Add controlled enrichment only after provider, privacy, and budget safeguards are designed and approved.
5. Consider CRM, messaging, or outreach integrations only through separate implementation and authorization; keep sending disabled by default.
