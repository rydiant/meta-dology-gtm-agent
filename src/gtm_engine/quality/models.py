"""Stable, privacy-conscious data-quality result types."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

EXPORT_READY = "EXPORT_READY"
NEEDS_REVIEW = "NEEDS_REVIEW"
NOT_ELIGIBLE = "NOT_ELIGIBLE"
VALID_STATUSES = {EXPORT_READY, NEEDS_REVIEW, NOT_ELIGIBLE}


@dataclass(frozen=True)
class QAIssue:
    code: str
    severity: str
    disposition: str
    message: str
    source_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class QARecord:
    entity_type: str
    entity_id: str
    company_id: str
    status: str
    issues: tuple[QAIssue, ...]
    source_ids: tuple[str, ...] = ()
    snapshot_fingerprint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class QAReport:
    run_id: str
    policy_version: str
    evaluated_at: str
    records: tuple[QARecord, ...]

    @property
    def counts(self) -> dict[str, int]:
        return {status: sum(record.status == status for record in self.records)
                for status in (EXPORT_READY, NEEDS_REVIEW, NOT_ELIGIBLE)}

    @property
    def issue_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self.records:
            for issue in record.issues:
                counts[issue.code] = counts.get(issue.code, 0) + 1
        return dict(sorted(counts.items()))
