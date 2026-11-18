"""Transactional persistence for manually reviewed, evidence-backed projects."""

from __future__ import annotations

import sqlite3

import uuid
from pathlib import Path
from typing import Any

from ..database import service_connection
from ..repository import utc_timestamp
from .duplicates import normalize_project_key
from .evidence import evidence_supports_project
from .identity import company_anchor_problems, developer_identity_problems
from .models import ProjectResearchReport
from .validation import validate_research_input, validate_record


class PersistenceRejected(ValueError):
    pass


def persist_reviewed_projects(report: ProjectResearchReport, *, db_path: str | Path, _transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Save only explicitly reviewed verified projects; never touches ICP fields.

    The existing schema has no structured research_status, source published_at,
    conflicting_information, or monetary provenance columns. Monetary source
    metadata is retained in claim_supported; source publication dates remain in
    the report and are not written as retrieval dates.
    """
    validate_research_input(report.request)
    timestamp = utc_timestamp()
    saved: list[dict[str, Any]] = []
    with service_connection(db_path, _transaction, write=True) as connection:
        company_row = connection.execute("SELECT * FROM companies WHERE id = ?", (report.request.company_id,)).fetchone()
        if company_row is None:
            raise PersistenceRejected("The anchored company does not exist.")
        company = dict(company_row)
        if company_anchor_problems(report.request, company):
            raise PersistenceRejected("Input company identity does not exactly match the stored company.")
        batch_names: dict[str, tuple[str, str]] = {}
        existing_projects = [dict(row) for row in connection.execute(
            "SELECT id, project_name, project_location FROM projects WHERE company_id = ?",
            (report.request.company_id,),
        ).fetchall()]
        for record in report.projects:
            if not record.reviewed or record.research_status != "verified":
                raise PersistenceRejected("Only explicitly reviewed verified projects may be persisted.")
            if developer_identity_problems(report.request, record):
                raise PersistenceRejected("Developer attribution does not match the anchored company.")
            problems = validate_record(record)
            if problems:
                raise PersistenceRejected("Project failed persistence validation: " + "; ".join(problems))
            if not evidence_supports_project(record):
                raise PersistenceRejected("Evidence does not support the project-developer relationship and direct role.")
            key = normalize_project_key(record.project_name, record.project_location)
            for existing in existing_projects:
                existing_key = normalize_project_key(existing["project_name"], existing["project_location"])
                if key == existing_key:
                    raise PersistenceRejected(f"Project already exists; refusing overwrite: {record.project_name}")
                if key[0] == existing_key[0]:
                    raise PersistenceRejected(f"Same-name project location collision requires review: {record.project_name}")
            if key[0] in batch_names:
                if batch_names[key[0]] == key:
                    raise PersistenceRejected(f"Duplicate project in persistence batch: {record.project_name}")
                raise PersistenceRejected(f"Same-name project location collision requires review: {record.project_name}")
            project_id = str(uuid.uuid4())
            connection.execute(
                """INSERT INTO projects (id, company_id, project_name, project_type, project_location,
                   project_stage, project_value_usd, project_status, development_involvement, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (project_id, report.request.company_id, record.project_name, record.project_type,
                 record.project_location, record.project_stage, record.project_value_usd,
                 record.project_status, record.development_involvement, timestamp, timestamp),
            )
            for evidence in record.evidence:
                claim = evidence.claim_supported
                if record.value_metadata:
                    # Keep reported amount/currency/type and conversion provenance intact.
                    claim += " | Reported value metadata: " + repr(record.value_metadata)
                if evidence.reported_value_metadata:
                    claim += " | Source-reported value metadata: " + repr(evidence.reported_value_metadata)
                if evidence.reported_project_stage:
                    claim += " | Source-reported stage: " + evidence.reported_project_stage
                if evidence.published_at:
                    claim += " | Source publication date: " + evidence.published_at
                connection.execute(
                    """INSERT INTO source_evidence (id, company_id, project_id, source_url, source_title,
                       claim_supported, evidence_type, date_accessed, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (str(uuid.uuid4()), report.request.company_id, project_id, evidence.source_url,
                     evidence.source_title, claim, "project_research", evidence.accessed_at, timestamp),
                )
            saved.append({"project_id": project_id, "project_name": record.project_name,
                          "evidence_count": len(record.evidence)})
            batch_names[key[0]] = key
    # Standalone calls read back after commit. A workflow reads its own pending writes.
    with service_connection(db_path, _transaction) as connection:
        for item in saved:
            project = connection.execute("SELECT * FROM projects WHERE id = ?", (item["project_id"],)).fetchone()
            evidence_count = connection.execute(
                "SELECT COUNT(*) FROM source_evidence WHERE project_id = ?", (item["project_id"],)
            ).fetchone()[0]
            item["read_back"] = project is not None and evidence_count == item["evidence_count"]
            item["qualification_status"] = connection.execute(
                "SELECT qualification_status FROM companies WHERE id = ?", (report.request.company_id,)
            ).fetchone()[0]
    return {"saved_count": len(saved), "records": saved}
