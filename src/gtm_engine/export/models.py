"""Stable CSV schemas and export result types."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


EXPORT_FILES = {
    "qualified_companies.csv": (
        "company_name", "company_domain", "company_website", "company_location",
        "qualification_status", "qualification_decided_at_utc", "qualification_rules_version",
        "project_name", "project_type", "project_location", "project_stage", "project_status",
        "development_involvement", "project_value_usd", "company_evidence_urls_json",
        "project_evidence_urls_json",
    ),
    "verified_contacts.csv": (
        "first_name", "last_name", "job_title", "work_email", "company_domain", "company_name",
        "linkedin_url", "email_verification_status", "email_verification_provider",
        "email_verification_tool", "email_verified_at_utc", "company_qualification_status",
        "company_qualification_decided_at_utc", "contact_evidence_urls_json",
        "email_ownership_evidence_urls_json",
    ),
    "needs_review.csv": (
        "record_type", "record_id", "company_id", "company_name", "qa_decision", "classification",
        "issue_codes_json", "issue_details_json", "review_reason", "evidence_reference_ids_json",
        "research_timestamps_utc_json", "qa_evaluated_at_utc",
    ),
    "enrichment_attempts.csv": (
        "attempt_id", "record_system", "record_kind", "company_id", "company_name", "contact_id",
        "provider_id", "tool_id", "attempt_started_at_utc", "attempt_completed_at_utc", "outcome",
        "candidate_status", "estimated_cost_usd", "actual_cost_usd", "legacy_recorded_cost_usd",
        "cost_basis", "error_category", "provenance_reference",
    ),
}


@dataclass(frozen=True)
class ExportArtifact:
    filename: str
    path: Path
    row_count: int


@dataclass(frozen=True)
class ExportResult:
    output_dir: Path
    evaluated_at_utc: str
    artifacts: tuple[ExportArtifact, ...]

    @property
    def row_counts(self) -> dict[str, int]:
        return {item.filename: item.row_count for item in self.artifacts}
