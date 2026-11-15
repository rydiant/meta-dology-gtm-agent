"""Typed models for project research; discovery status is not ICP qualification."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ProjectResearchInput:
    company_id: str
    company_name: str
    company_website: str | None = None
    geography: str | None = None
    project_types: tuple[str, ...] = ()
    project_stages: tuple[str, ...] = ()
    target_count: int = 1


@dataclass(frozen=True)
class ResearchEvidence:
    source_url: str
    source_title: str | None
    published_at: str | None
    accessed_at: str
    claim_supported: str
    reported_project_stage: str | None = None
    reported_value_metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class ProjectResearchRecord:
    project_name: str | None
    project_location: str | None = None
    project_type: str | None = None
    project_stage: str | None = None
    project_status: str | None = None
    project_value_usd: float | None = None
    development_involvement: str | None = None
    developer_company_id: str | None = None
    developer_company_name: str | None = None
    research_status: str = "needs_review"
    evidence: tuple[ResearchEvidence, ...] = ()
    missing_information: tuple[str, ...] = ()
    conflicting_information: tuple[str, ...] = ()
    # Preserve reported monetary facts without treating dissimilar values as equivalent.
    value_metadata: dict[str, Any] | None = None
    notes: tuple[str, ...] = ()
    reviewed: bool = False
    normalization_issues: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProjectResearchReport:
    request: ProjectResearchInput
    projects: list[ProjectResearchRecord] = field(default_factory=list)
    needs_review: list[ProjectResearchRecord] = field(default_factory=list)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "company_id": self.request.company_id,
            "company_name": self.request.company_name,
            "company_website": self.request.company_website,
            "target_count": self.request.target_count,
            "projects": [item.as_dict() for item in self.projects],
            "needs_review": [item.as_dict() for item in self.needs_review],
            "duplicates": list(self.duplicates),
            "errors": list(self.errors),
            "qualification_status": None,
        }
