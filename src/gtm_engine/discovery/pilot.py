"""Reviewed company-discovery pilot records and isolated SQLite persistence.

Source acquisition is deliberately outside this module. Callers must provide
reviewed evidence; raw provider search hits cannot be promoted automatically.
"""

from __future__ import annotations

import sqlite3

import unicodedata
import uuid
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlsplit

from ..database import service_connection, initialize_database
from ..repository import utc_timestamp

REQUIRED_CANDIDATE_EVIDENCE = {
    "existence",
    "us_business_presence",
    "direct_development",
    "eligible_entity",
}


@dataclass(frozen=True)
class PilotEvidence:
    source_url: str
    accessed_at: str
    supports: str
    evidence_type: str


@dataclass(frozen=True)
class PilotRecord:
    company_name: str | None
    company_website: str | None = None
    company_location: str | None = None
    evidence: tuple[PilotEvidence, ...] = ()
    reviewed: bool = False
    confirmed_duplicate_of: str | None = None
    notes: str | None = None


@dataclass
class PilotReport:
    geography: str
    industry: str
    project_types: list[str]
    target_count: int
    candidates: list[dict[str, Any]] = field(default_factory=list)
    needs_review: list[dict[str, Any]] = field(default_factory=list)
    rejected_duplicates: list[dict[str, Any]] = field(default_factory=list)
    unsupported_or_out_of_scope: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "geography": self.geography,
            "industry": self.industry,
            "project_types": list(self.project_types),
            "target_count": self.target_count,
            "candidate_count": len(self.candidates),
            "candidates": list(self.candidates),
            "needs_review": list(self.needs_review),
            "rejected_duplicates": list(self.rejected_duplicates),
            "unsupported_or_out_of_scope": list(self.unsupported_or_out_of_scope),
            "notes": list(self.notes),
        }


def _norm_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _domain(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    parsed = urlsplit(value if "://" in value else f"https://{value}")
    host = (parsed.hostname or "").lower().removeprefix("www.").rstrip(".")
    return host or None


def _valid_website(value: str | None) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    has_scheme = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) is not None
    parsed = urlsplit(value if has_scheme else f"https://{value}")
    try:
        _ = parsed.port
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname) and not parsed.username and not parsed.password


def _safe_source_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        _ = parsed.port
    except ValueError:
        return False
    protected_keys = {"apikey", "accesstoken", "token", "key", "password", "secret", "auth", "authorization", "credential", "email"}
    for key, query_value in parse_qsl(parsed.query, keep_blank_values=True):
        if re.sub(r"[^a-z]", "", key.casefold()) in protected_keys:
            return False
        if re.search(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", query_value):
            return False
    return True


def _valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return timestamp.tzinfo is not None and timestamp.utcoffset() == timedelta(0)


def _evidence_claims(evidence: Iterable[Any]) -> set[str]:
    found: set[str] = set()
    try:
        iterator = iter(evidence)
    except TypeError:
        return found
    for item in iterator:
        if isinstance(item, PilotEvidence):
            source_url, accessed_at, supports, evidence_type = (
                item.source_url, item.accessed_at, item.supports, item.evidence_type
            )
        elif isinstance(item, dict):
            source_url = item.get("source_url")
            accessed_at = item.get("accessed_at")
            supports = item.get("supports")
            evidence_type = item.get("evidence_type")
        else:
            continue
        if (
            _safe_source_url(source_url)
            and isinstance(supports, str) and supports.strip()
            and isinstance(evidence_type, str) and evidence_type.strip()
            and _valid_utc_timestamp(accessed_at)
        ):
            found.add(evidence_type)
    return found


def _candidate_evidence(record: PilotRecord) -> bool:
    return REQUIRED_CANDIDATE_EVIDENCE.issubset(_evidence_claims(record.evidence))


def build_pilot_report(
    records: Iterable[PilotRecord],
    *,
    target_count: int,
    project_types: Iterable[str] = ("Multifamily", "Mixed-use"),
    prior_candidates: Iterable[MappingLike] = (),
) -> PilotReport:
    """Classify only manually reviewed, evidence-backed discovery records.

    This creates discovery statuses only. It never assigns ICP qualification.
    Duplicate identity is automatically rejected only when the reviewer
    explicitly confirms the same legal entity via ``confirmed_duplicate_of``.
    Name/domain collisions without that confirmation remain review items.
    """
    if isinstance(target_count, bool) or not isinstance(target_count, int) or target_count <= 0:
        raise ValueError("target_count must be a positive integer")
    report = PilotReport("United States", "Real estate development", list(project_types), target_count)
    seen: list[tuple[str, str | None]] = []
    for prior in prior_candidates:
        name = prior.get("company_name")
        if isinstance(name, str) and name.strip():
            seen.append((_norm_name(name), _domain(prior.get("company_website"))))

    for record in records:
        item = {
            "company_name": record.company_name,
            "company_website": record.company_website,
            "company_location": record.company_location,
            "discovery_source_url": record.evidence[0].source_url if record.evidence else None,
            "discovery_status": "needs_review",
            "notes": record.notes,
            "evidence": [
                {"source_url": e.source_url, "accessed_at": e.accessed_at,
                 "supports": e.supports, "evidence_type": e.evidence_type}
                for e in record.evidence
            ],
            "database_persistence_status": "not_saved",
        }
        if not record.company_name or not record.company_name.strip():
            item["notes"] = item["notes"] or "Company identity is missing."
            report.unsupported_or_out_of_scope.append(item)
            continue
        if not _valid_website(record.company_website):
            item["notes"] = item["notes"] or "Supplied website is invalid; it was not saved or normalized."
            report.needs_review.append(item)
            continue
        key = (_norm_name(record.company_name), _domain(record.company_website))
        matches = [seen_key for seen_key in seen if key[0] == seen_key[0] or (key[1] and key[1] == seen_key[1])]
        # Track review identities too, so a later record in this batch cannot
        # silently pass as a candidate under a colliding name or domain.
        seen.append(key)
        if record.confirmed_duplicate_of:
            item["discovery_status"] = "rejected_duplicate"
            item["duplicate_of"] = record.confirmed_duplicate_of
            item["notes"] = item["notes"] or "Reviewer-confirmed duplicate of the same legal entity."
            report.rejected_duplicates.append(item)
            continue
        if matches:
            item["notes"] = item["notes"] or "Name or domain collision; legal-entity identity needs manual review."
            report.needs_review.append(item)
            continue
        if not record.reviewed or not _candidate_evidence(record):
            item["notes"] = item["notes"] or (
                "Manual review and evidence for existence, US presence, direct development, "
                "and eligible prospect-entity status are required."
            )
            report.needs_review.append(item)
            continue
        if len(report.candidates) >= target_count:
            item["notes"] = item["notes"] or "The requested candidate count has been reached; not counted in this pilot."
            report.needs_review.append(item)
            continue
        item["discovery_status"] = "evidence_backed_candidate"
        if record.company_website is None:
            item["notes"] = (item["notes"] + " " if item["notes"] else "") + "Official website not verified; retained as null."
        report.candidates.append(item)
    return report


MappingLike = dict[str, Any]


def persist_pilot_report(report: PilotReport, db_path: str | Path, *, _transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Atomically save candidates and named review records to an isolated DB.

    Confirmed duplicates are intentionally not inserted as companies. Review
    identities that collide with existing records are also left out of the
    company table rather than being merged without legal-entity confirmation.
    """
    if _transaction is None:
        initialize_database(db_path)
    saved: list[dict[str, Any]] = []
    skipped_reviews: list[dict[str, Any]] = []
    timestamp = utc_timestamp()
    with service_connection(db_path, _transaction, write=True) as connection:
        entries = [(item, "discovery_candidate") for item in report.candidates]
        entries.extend((item, "discovery_needs_review") for item in report.needs_review)
        batch_names: set[str] = set()
        batch_domains: set[str] = set()
        for candidate, classification in entries:
            name = candidate.get("company_name")
            if not isinstance(name, str) or not name.strip():
                candidate["database_persistence_status"] = "not_saved_missing_company_name"
                skipped_reviews.append({"company_name": name, "status": "not_saved_missing_company_name"})
                continue
            website = candidate.get("company_website")
            location = candidate.get("company_location")
            normalized_name = _norm_name(name)
            domain = _domain(website)
            collision_in_batch = normalized_name in batch_names or (domain is not None and domain in batch_domains)
            existing = connection.execute(
                "SELECT id FROM companies WHERE normalized_name = ? OR (? IS NOT NULL AND normalized_domain = ?) LIMIT 1",
                (normalized_name, domain, domain),
            ).fetchone()
            if classification == "discovery_candidate" and (existing or collision_in_batch):
                raise ValueError(f"Candidate already exists in pilot database; refusing to overwrite or merge: {name}")
            if classification == "discovery_needs_review" and (existing or collision_in_batch):
                candidate["database_persistence_status"] = "not_saved_identity_collision"
                skipped_reviews.append({"company_name": name, "status": "not_saved_identity_collision"})
                continue
            evidence_items = candidate.get("evidence", [])
            if classification == "discovery_candidate" and not _valid_website(website):
                raise ValueError(f"Candidate has an invalid official website: {name}")
            if classification == "discovery_candidate" and not REQUIRED_CANDIDATE_EVIDENCE.issubset(
                _evidence_claims(evidence_items)
            ):
                raise ValueError(
                    f"Candidate lacks valid UTC evidence for required discovery claims: {name}"
                )
            company_id = str(uuid.uuid4())
            canonical_website = f"https://{domain}" if domain else None
            connection.execute(
                """INSERT INTO companies (id, company_name, company_website, normalized_name,
                       normalized_domain, company_location, business_classification,
                       qualification_status, qualification_reason, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
                (company_id, name.strip(), canonical_website, normalized_name, domain,
                 location, classification, timestamp, timestamp),
            )
            evidence_count = 0
            for evidence in evidence_items:
                if not isinstance(evidence, dict):
                    continue
                if (
                    not _safe_source_url(evidence.get("source_url"))
                    or not isinstance(evidence.get("supports"), str)
                    or not evidence.get("supports", "").strip()
                    or not _valid_utc_timestamp(evidence.get("accessed_at"))
                ):
                    continue
                connection.execute(
                    """INSERT INTO source_evidence (id, company_id, source_url, source_title,
                           claim_supported, evidence_type, date_accessed, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), company_id, evidence["source_url"], None,
                     evidence["supports"], evidence.get("evidence_type") or "company_discovery",
                     evidence["accessed_at"], timestamp),
                )
                evidence_count += 1
            saved.append({
                "company_name": name,
                "company_id": company_id,
                "record_type": classification,
                "evidence_count": evidence_count,
            })
            batch_names.add(normalized_name)
            if domain is not None:
                batch_domains.add(domain)
    # Standalone calls read back after commit. A workflow reads its own pending writes.
    with service_connection(db_path, _transaction) as connection:
        for item in saved:
            count = connection.execute(
                "SELECT COUNT(*) FROM source_evidence WHERE company_id = ?", (item["company_id"],)
            ).fetchone()[0]
            item["evidence_count"] = count
            row = connection.execute(
                "SELECT qualification_status, business_classification FROM companies WHERE id = ?",
                (item["company_id"],),
            ).fetchone()
            item["verified"] = row is not None and row["qualification_status"] is None
            item["verified_classification"] = row["business_classification"] if row else None
    saved_by_name = {item["company_name"]: item for item in saved}
    for candidate, _classification in entries:
        if candidate.get("company_name") in saved_by_name:
            candidate["database_persistence_status"] = "saved_and_read_back"
    return {"saved_count": len(saved), "records": saved, "skipped_reviews": skipped_reviews}
