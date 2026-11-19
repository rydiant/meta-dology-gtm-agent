"""Parameterized persistence helpers for local GTM research records."""

from __future__ import annotations

import json
import math
import re
import sqlite3
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .database import connect_database

WORKFLOW_STATUSES = ("Pending", "Processing", "Completed", "Needs Review", "Failed")
QUALIFICATION_STATUSES = ("Qualified", "Disqualified", "Needs Review")
RECOVERY_POLICIES = ("safe", "manual_review")


def utc_timestamp(value: datetime | None = None) -> str:
    """Return a lexically sortable UTC timestamp with a Z suffix."""
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("Timestamps must be timezone-aware.")
    return current.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _new_id() -> str:
    return str(uuid.uuid4())


def _normalize_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _normalize_website(website: str | None) -> tuple[str | None, str | None]:
    if website is None or not website.strip():
        return None, None
    raw = website.strip()
    parsed = urlsplit(raw if "://" in raw else f"//{raw}")
    if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("Company website must use HTTP or HTTPS.")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Company website must contain a valid host name.")
    try:
        domain = hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as error:
        raise ValueError("Company website host name is invalid.") from error
    if domain.startswith("www."):
        domain = domain[4:]
    if not domain or re.search(r"\s", domain):
        raise ValueError("Company website must contain a valid host name.")
    return f"https://{domain}", domain


def _normalize_profile_url(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        sensitive = {"api_key", "apikey", "access_token", "token", "auth", "authorization", "password", "secret"}
        if any(key.casefold().replace("-", "_") in sensitive for key, _ in parse_qsl(parsed.query)):
            return None
        host = parsed.hostname.casefold()
        if host.startswith("www."):
            host = host[4:]
        return f"{host}{parsed.path.rstrip('/').casefold()}"
    except (ValueError, AttributeError):
        return None


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as error:
        raise ValueError("Checkpoint data must be JSON-serializable.") from error


def _evidence_metadata_json(value: dict[str, Any]) -> str:
    """Bound structured source facts and refuse credential-bearing metadata."""
    sensitive = re.compile(r"(api.?key|secret|access.?token|authorization|password|credential|cookie)", re.I)
    secret_text = re.compile(r"(?i)(?:\bBearer\s+\S+|(?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*[^\s,&]+)")

    def inspect(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str) or sensitive.search(key):
                    raise ValueError("Evidence metadata cannot contain credential-like fields.")
                inspect(child)
        elif isinstance(item, list):
            for child in item:
                inspect(child)
        elif isinstance(item, str) and secret_text.search(item):
            raise ValueError("Evidence metadata cannot contain credential-like values.")

    inspect(value)
    encoded = _json_text(value)
    if len(encoded) > 16384:
        raise ValueError("Evidence metadata exceeds the 16 KiB storage limit.")
    return encoded


def _safe_error_details(value: str | None) -> str | None:
    if value is None:
        return None
    redacted = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", value)
    redacted = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|token|password|secret)\b(\s*[:=]\s*)\S+",
        r"\1\2[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
        "[REDACTED_EMAIL]",
        redacted,
    )
    return redacted[:2000]


def _record(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def create_company(
    company_name: str,
    *,
    company_website: str | None = None,
    company_location: str | None = None,
    business_classification: str | None = None,
    qualification_status: str | None = None,
    qualification_reason: str | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Insert a company. Candidate duplicates are retained for review, not merged."""
    if not company_name or not company_name.strip():
        raise ValueError("Company name is required.")
    if qualification_status is not None and qualification_status not in QUALIFICATION_STATUSES:
        raise ValueError(f"Invalid qualification status: {qualification_status}")
    normalized_name = _normalize_name(company_name)
    canonical_website, normalized_domain = _normalize_website(company_website)
    record_id = _new_id()
    timestamp = utc_timestamp(now)
    with connect_database(db_path) as connection:
        connection.execute(
            """INSERT INTO companies (
                   id, company_name, company_website, normalized_name, normalized_domain,
                   company_location, business_classification, qualification_status,
                   qualification_reason, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record_id, company_name.strip(), canonical_website, normalized_name,
                normalized_domain, company_location, business_classification,
                qualification_status, qualification_reason, timestamp, timestamp,
            ),
        )
        row = connection.execute("SELECT * FROM companies WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def get_company(company_id: str, *, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with connect_database(db_path) as connection:
        return _record(connection.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone())


def find_company_candidates(
    *,
    company_name: str | None = None,
    company_website: str | None = None,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Find normalized identifier matches without merging legal entities."""
    normalized_name = _normalize_name(company_name) if company_name and company_name.strip() else None
    _, normalized_domain = _normalize_website(company_website)
    if normalized_name is None and normalized_domain is None:
        raise ValueError("Provide a company name or website to search for candidates.")
    clauses: list[str] = []
    parameters: list[Any] = []
    if normalized_domain is not None:
        clauses.append("normalized_domain = ?")
        parameters.append(normalized_domain)
    if normalized_name is not None:
        clauses.append("normalized_name = ?")
        parameters.append(normalized_name)
    sql = f"SELECT * FROM companies WHERE {' OR '.join(clauses)} ORDER BY company_name, id"
    with connect_database(db_path) as connection:
        return [dict(row) for row in connection.execute(sql, parameters).fetchall()]


def create_project(
    company_id: str,
    project_name: str,
    *,
    project_type: str | None = None,
    project_location: str | None = None,
    project_stage: str | None = None,
    project_value_usd: float | None = None,
    project_status: str | None = None,
    development_involvement: str | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if not project_name or not project_name.strip():
        raise ValueError("Project name is required.")
    if project_value_usd is not None and (
        isinstance(project_value_usd, bool)
        or not math.isfinite(project_value_usd)
        or project_value_usd < 0
    ):
        raise ValueError("Project value must be a finite, nonnegative number or None.")
    record_id, timestamp = _new_id(), utc_timestamp(now)
    with connect_database(db_path) as connection:
        connection.execute(
            """INSERT INTO projects (
                   id, company_id, project_name, project_type, project_location, project_stage,
                   project_value_usd, project_status, development_involvement, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (record_id, company_id, project_name.strip(), project_type, project_location,
             project_stage, project_value_usd, project_status, development_involvement,
             timestamp, timestamp),
        )
        row = connection.execute("SELECT * FROM projects WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def get_project(project_id: str, *, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with connect_database(db_path) as connection:
        return _record(connection.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone())


def create_contact(
    company_id: str,
    *,
    full_name: str | None = None,
    job_title: str | None = None,
    linkedin_url: str | None = None,
    email_address: str | None = None,
    email_verification_status: str = "Unknown",
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Insert a contact only when the qualification gate permits progression."""
    return create_contact_with_evidence(
        company_id,
        full_name=full_name,
        job_title=job_title,
        linkedin_url=linkedin_url,
        email_address=email_address,
        email_verification_status=email_verification_status,
        db_path=db_path,
        now=now,
    )


def create_contact_with_evidence(
    company_id: str,
    *,
    full_name: str | None = None,
    job_title: str | None = None,
    linkedin_url: str | None = None,
    email_address: str | None = None,
    email_verification_status: str = "Unknown",
    evidence: list[dict[str, Any]] | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Gate and transactionally insert a contact with source-evidence links.

    The Phase 5 gate currently always denies access. The gate is rechecked after
    reserving SQLite's writer slot so a future implementation cannot race a
    qualification change between eligibility checking and persistence.
    """
    from .qualification.persistence import can_discover_contacts

    if linkedin_url is not None and _normalize_profile_url(linkedin_url) is None:
        raise ValueError("Contact profile URL must be a credential-free HTTP(S) URL.")
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not can_discover_contacts(company_id, db_path=db_path):
            raise PermissionError("Contact persistence is blocked by the qualification eligibility gate.")
        return _insert_contact_with_evidence(
            connection, company_id, full_name=full_name, job_title=job_title, linkedin_url=linkedin_url,
            email_address=email_address, email_verification_status=email_verification_status, evidence=evidence, now=now,
        )


def _insert_contact_with_evidence(
    connection, company_id, *, full_name=None, job_title=None, linkedin_url=None, email_address=None,
    email_verification_status="Unknown", evidence=None, now=None,
):
    """Insert validated rows in a transaction already authorized by the owning service."""
    record_id, timestamp = _new_id(), utc_timestamp(now)
    evidence = evidence or []
    existing = None
    if linkedin_url:
        normalized = _normalize_profile_url(linkedin_url)
        existing = next((row for row in connection.execute(
            "SELECT * FROM contacts WHERE company_id = ? AND linkedin_url IS NOT NULL", (company_id,)
        ) if _normalize_profile_url(row["linkedin_url"]) == normalized), None)
    if existing is not None:
        raise ValueError("A contact with this profile URL already exists for the company.")
    connection.execute(
        """INSERT INTO contacts (
               id, company_id, full_name, job_title, linkedin_url, email_address,
               email_verification_status, created_at, updated_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (record_id, company_id, full_name, job_title, linkedin_url, email_address,
         email_verification_status, timestamp, timestamp),
    )
    for item in evidence:
        if not isinstance(item, dict):
            raise ValueError("Contact evidence must contain object records.")
        source_url = item.get("source_url")
        claim = item.get("claim_supported")
        evidence_type = item.get("evidence_type")
        accessed_at = item.get("date_accessed")
        published_at = item.get("published_at")
        metadata = item.get("evidence_metadata")
        metadata_json = None
        if metadata is not None:
            if not isinstance(metadata, dict):
                raise ValueError("Evidence metadata must be an object or null.")
            metadata_json = _evidence_metadata_json(metadata)
        if published_at is not None:
            if not isinstance(published_at, str):
                raise ValueError("Evidence publication date must be ISO text or null.")
            try:
                date.fromisoformat(published_at[:10])
            except ValueError as error:
                raise ValueError("Evidence publication date must be ISO text or null.") from error
        parsed_url = urlsplit(source_url) if isinstance(source_url, str) else None
        try:
            parsed_access = datetime.fromisoformat(accessed_at.replace("Z", "+00:00")) if isinstance(accessed_at, str) else None
        except ValueError:
            parsed_access = None
        if (parsed_url is None or parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname
                or _normalize_profile_url(source_url) is None
                or parsed_url.username or parsed_url.password
                or parsed_access is None or parsed_access.tzinfo is None
                or not isinstance(claim, str) or not claim.strip()
                or not isinstance(evidence_type, str) or not evidence_type.strip()
                or not isinstance(accessed_at, str) or not accessed_at.strip()):
            raise ValueError("Contact evidence requires an HTTP(S) source, claim, type, and access timestamp.")
        connection.execute(
            """INSERT INTO source_evidence (
                   id, company_id, contact_id, source_url, source_title,
                   claim_supported, evidence_type, date_accessed, created_at,
                   published_at, evidence_metadata_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (_new_id(), company_id, record_id, source_url, item.get("source_title"),
             claim, evidence_type, accessed_at, timestamp, published_at, metadata_json),
        )
    row = connection.execute("SELECT * FROM contacts WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def add_source_evidence(
    company_id: str,
    source_url: str,
    claim_supported: str,
    evidence_type: str,
    date_accessed: str,
    *,
    source_title: str | None = None,
    project_id: str | None = None,
    contact_id: str | None = None,
    published_at: str | None = None,
    evidence_metadata: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    record_id, timestamp = _new_id(), utc_timestamp(now)
    with connect_database(db_path) as connection:
        if contact_id is not None:
            from .qualification.persistence import can_discover_contacts

            connection.execute("BEGIN IMMEDIATE")
            if not can_discover_contacts(company_id, db_path=db_path):
                raise PermissionError("Contact evidence writes are blocked by the qualification eligibility gate.")
            if _normalize_profile_url(source_url) is None:
                raise ValueError("Contact evidence URL must be a credential-free HTTP(S) URL.")
        if evidence_metadata is not None and not isinstance(evidence_metadata, dict):
            raise ValueError("Evidence metadata must be an object or null.")
        metadata_json = None if evidence_metadata is None else _evidence_metadata_json(evidence_metadata)
        if published_at is not None:
            if not isinstance(published_at, str):
                raise ValueError("Evidence publication date must be ISO text or null.")
            try:
                date.fromisoformat(published_at[:10])
            except ValueError as error:
                raise ValueError("Evidence publication date must be ISO text or null.") from error
        connection.execute(
            """INSERT INTO source_evidence (
                   id, company_id, project_id, contact_id, source_url, source_title,
                   claim_supported, evidence_type, date_accessed, created_at, published_at, evidence_metadata_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (record_id, company_id, project_id, contact_id, source_url, source_title,
             claim_supported, evidence_type, date_accessed, timestamp, published_at, metadata_json),
        )
        row = connection.execute("SELECT * FROM source_evidence WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def record_enrichment_attempt(
    company_id: str,
    provider_name: str,
    enrichment_type: str,
    attempt_status: str,
    *,
    contact_id: str | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    cost_usd: float = 0,
    error_details: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Record an attempt already made; this function never calls a provider."""
    if isinstance(cost_usd, bool) or not math.isfinite(cost_usd) or cost_usd < 0:
        raise ValueError("Enrichment cost must be a finite, nonnegative number.")
    record_id = _new_id()
    with connect_database(db_path) as connection:
        if contact_id is not None:
            from .qualification.persistence import can_discover_contacts

            connection.execute("BEGIN IMMEDIATE")
            if not can_discover_contacts(company_id, db_path=db_path):
                raise PermissionError("Contact-linked attempt records are blocked by the qualification eligibility gate.")
        connection.execute(
            """INSERT INTO enrichment_attempts (
                   id, company_id, contact_id, provider_name, enrichment_type, attempt_status,
                   started_at, completed_at, cost_usd, error_details
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (record_id, company_id, contact_id, provider_name, enrichment_type, attempt_status,
             utc_timestamp(started_at), utc_timestamp(completed_at) if completed_at else None,
             cost_usd, _safe_error_details(error_details)),
        )
        row = connection.execute("SELECT * FROM enrichment_attempts WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def create_workflow_run(
    workflow_name: str,
    *,
    company_id: str | None = None,
    checkpoint_data: Any | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    timestamp, record_id = utc_timestamp(now), _new_id()
    with connect_database(db_path) as connection:
        connection.execute(
            """INSERT INTO workflow_runs (
                   id, workflow_name, company_id, workflow_status, attempt_count,
                   started_at, updated_at, checkpoint_json
               ) VALUES (?, ?, ?, 'Pending', 0, ?, ?, ?)""",
            (record_id, workflow_name, company_id, timestamp, timestamp,
             _json_text(checkpoint_data if checkpoint_data is not None else {})),
        )
        row = connection.execute("SELECT * FROM workflow_runs WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def get_workflow_run(run_id: str, *, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with connect_database(db_path) as connection:
        return _record(connection.execute("SELECT * FROM workflow_runs WHERE id = ?", (run_id,)).fetchone())


def create_workflow_step(
    workflow_run_id: str,
    company_id: str,
    step_name: str,
    step_order: int,
    *,
    recovery_policy: str = "manual_review",
    checkpoint_data: Any | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if recovery_policy not in RECOVERY_POLICIES:
        raise ValueError(f"Invalid recovery policy: {recovery_policy}")
    record_id, timestamp = _new_id(), utc_timestamp(now)
    with connect_database(db_path) as connection:
        run = connection.execute(
            "SELECT company_id, workflow_status, workflow_name FROM workflow_runs WHERE id = ?",
            (workflow_run_id,),
        ).fetchone()
        if run is None:
            raise ValueError(f"Workflow run not found: {workflow_run_id}")
        if run["workflow_name"] == "gtm_orchestrator":
            raise ValueError("Orchestrator stages must use workflow_stage_checkpoints.")
        if run["company_id"] is not None and run["company_id"] != company_id:
            raise ValueError("Workflow step company does not match the workflow run company.")
        if run["workflow_status"] == "Completed":
            raise ValueError("Cannot add a step to a completed workflow run.")
        connection.execute(
            """INSERT INTO workflow_steps (
                   id, workflow_run_id, company_id, step_name, step_order, recovery_policy,
                   updated_at, checkpoint_json
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (record_id, workflow_run_id, company_id, step_name, step_order,
             recovery_policy, timestamp, _json_text(checkpoint_data if checkpoint_data is not None else {})),
        )
        row = connection.execute("SELECT * FROM workflow_steps WHERE id = ?", (record_id,)).fetchone()
    return dict(row)


def get_workflow_step(
    workflow_run_id: str,
    company_id: str,
    step_name: str,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    with connect_database(db_path) as connection:
        return _record(connection.execute(
            """SELECT * FROM workflow_steps
               WHERE workflow_run_id = ? AND company_id = ? AND step_name = ?""",
            (workflow_run_id, company_id, step_name),
        ).fetchone())


def save_workflow_step_checkpoint(
    workflow_run_id: str,
    company_id: str,
    step_name: str,
    *,
    status: str,
    checkpoint_data: Any,
    error: str | None = None,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Atomically save a durable step checkpoint and its workflow status."""
    timestamp = utc_timestamp(now)
    with connect_database(db_path) as connection:
        cursor = connection.execute(
            """UPDATE workflow_steps
               SET step_status = ?,
                   attempt_count = attempt_count + CASE WHEN ? = 'Processing' AND step_status <> 'Processing' THEN 1 ELSE 0 END,
                   started_at = CASE WHEN ? = 'Processing' THEN COALESCE(started_at, ?) ELSE started_at END,
                   updated_at = ?,
                   completed_at = CASE WHEN ? = 'Completed' THEN ? ELSE NULL END,
                   last_error = ?, checkpoint_json = ?
               WHERE workflow_run_id = ? AND company_id = ? AND step_name = ?""",
            (status, status, status, timestamp, timestamp, status, timestamp, error,
             _json_text(checkpoint_data), workflow_run_id, company_id, step_name),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"Workflow step not found: {step_name}")
        states = connection.execute(
            "SELECT step_status, last_error FROM workflow_steps WHERE workflow_run_id = ?",
            (workflow_run_id,),
        ).fetchall()
        statuses = {item["step_status"] for item in states}
        if "Needs Review" in statuses:
            run_status = "Needs Review"
            run_error = next((item["last_error"] for item in states if item["step_status"] == "Needs Review" and item["last_error"]), error)
        elif "Failed" in statuses:
            run_status = "Failed"
            run_error = next((item["last_error"] for item in states if item["step_status"] == "Failed" and item["last_error"]), error)
        elif statuses and statuses == {"Completed"}:
            run_status = "Completed"
            run_error = None
        elif "Processing" in statuses:
            run_status = "Processing"
            run_error = None
        else:
            run_status = "Pending"
            run_error = None
        completed_at = timestamp if run_status == "Completed" else None
        connection.execute(
            """UPDATE workflow_runs SET current_step = ?, workflow_status = ?, updated_at = ?,
                   completed_at = ?, last_error = ? WHERE id = ?""",
            (step_name, run_status, timestamp, completed_at, run_error, workflow_run_id),
        )
        row = connection.execute(
            """SELECT * FROM workflow_steps
               WHERE workflow_run_id = ? AND company_id = ? AND step_name = ?""",
            (workflow_run_id, company_id, step_name),
        ).fetchone()
    return dict(row)


def find_incomplete_workflow_steps(
    workflow_run_id: str | None = None,
    *,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM workflow_steps WHERE step_status <> 'Completed'"
    parameters: tuple[Any, ...] = ()
    if workflow_run_id is not None:
        sql += " AND workflow_run_id = ?"
        parameters = (workflow_run_id,)
    sql += " ORDER BY workflow_run_id, company_id, step_order"
    with connect_database(db_path) as connection:
        return [dict(row) for row in connection.execute(sql, parameters).fetchall()]


def recover_stale_workflows(
    *,
    stale_after_seconds: int = 300,
    now: datetime | None = None,
    db_path: str | Path | None = None,
) -> list[dict[str, str]]:
    """Reset stale safe steps to Pending; quarantine all other interrupted steps."""
    if stale_after_seconds <= 0:
        raise ValueError("stale_after_seconds must be positive.")
    current = now or datetime.now(timezone.utc)
    cutoff = utc_timestamp(current - timedelta(seconds=stale_after_seconds))
    timestamp = utc_timestamp(current)
    recovered: list[dict[str, str]] = []
    with connect_database(db_path) as connection:
        stale = connection.execute(
            """SELECT * FROM workflow_steps WHERE step_status = 'Processing' AND updated_at < ?
               AND workflow_run_id IN (SELECT id FROM workflow_runs WHERE workflow_name <> 'gtm_orchestrator')
               ORDER BY workflow_run_id, step_order""",
            (cutoff,),
        ).fetchall()
        affected_runs: set[str] = set()
        for step in stale:
            target_status = "Pending" if step["recovery_policy"] == "safe" else "Needs Review"
            message = "Interrupted processing; durable checkpoint retained for recovery review."
            connection.execute(
                """UPDATE workflow_steps SET step_status = ?, updated_at = ?, completed_at = NULL,
                       last_error = ? WHERE id = ?""",
                (target_status, timestamp, message, step["id"]),
            )
            affected_runs.add(step["workflow_run_id"])
            recovered.append({
                "workflow_run_id": step["workflow_run_id"],
                "company_id": step["company_id"],
                "step_name": step["step_name"],
                "status": target_status,
            })
        for run_id in affected_runs:
            incomplete = connection.execute(
                """SELECT step_name, step_status FROM workflow_steps
                   WHERE workflow_run_id = ? AND step_status <> 'Completed' ORDER BY step_order LIMIT 1""",
                (run_id,),
            ).fetchone()
            states = connection.execute(
                "SELECT step_status, last_error FROM workflow_steps WHERE workflow_run_id = ?",
                (run_id,),
            ).fetchall()
            statuses = {item["step_status"] for item in states}
            if "Needs Review" in statuses:
                run_status = "Needs Review"
                run_error = next((item["last_error"] for item in states if item["step_status"] == "Needs Review" and item["last_error"]), None)
            elif "Failed" in statuses:
                run_status = "Failed"
                run_error = next((item["last_error"] for item in states if item["step_status"] == "Failed" and item["last_error"]), None)
            else:
                run_status = "Pending"
                run_error = "Interrupted processing detected; no external side effects were run."
            connection.execute(
                """UPDATE workflow_runs SET workflow_status = ?, current_step = ?, updated_at = ?,
                       completed_at = NULL, last_error = ? WHERE id = ?""",
                (run_status, incomplete["step_name"] if incomplete else None, timestamp,
                 run_error, run_id),
            )
        stale_runs = connection.execute(
            """SELECT id FROM workflow_runs
               WHERE workflow_status = 'Processing' AND updated_at < ? AND workflow_name <> 'gtm_orchestrator'""",
            (cutoff,),
        ).fetchall()
        for run in stale_runs:
            run_id = run["id"]
            actively_processing = connection.execute(
                """SELECT 1 FROM workflow_steps WHERE workflow_run_id = ?
                   AND step_status = 'Processing' AND updated_at >= ? LIMIT 1""",
                (run_id, cutoff),
            ).fetchone()
            if actively_processing:
                continue
            first_incomplete = connection.execute(
                """SELECT step_name, step_status, recovery_policy FROM workflow_steps
                   WHERE workflow_run_id = ? AND step_status <> 'Completed'
                   ORDER BY company_id, step_order LIMIT 1""",
                (run_id,),
            ).fetchone()
            if first_incomplete is None:
                has_steps = connection.execute(
                    "SELECT 1 FROM workflow_steps WHERE workflow_run_id = ? LIMIT 1", (run_id,)
                ).fetchone() is not None
                run_status = "Completed" if has_steps else "Needs Review"
                completed_at = timestamp if has_steps else None
                message = None if has_steps else "Interrupted run has no durable steps; manual review required."
            else:
                resumable = (
                    first_incomplete["step_status"] == "Pending"
                    and first_incomplete["recovery_policy"] == "safe"
                )
                run_status = "Pending" if resumable else "Needs Review"
                completed_at = None
                message = "Interrupted run detected between durable steps; no external side effects were run."
            connection.execute(
                """UPDATE workflow_runs SET workflow_status = ?, current_step = ?, updated_at = ?,
                       completed_at = ?, last_error = ? WHERE id = ?""",
                (run_status, first_incomplete["step_name"] if first_incomplete else None,
                 timestamp, completed_at, message, run_id),
            )
    return recovered


def resume_workflow(
    workflow_run_id: str,
    *,
    db_path: str | Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Claim the next explicitly safe unfinished local step; never execute it."""
    timestamp = utc_timestamp(now)
    with connect_database(db_path) as connection:
        # Reserve SQLite's single writer slot before reading eligibility so two workers
        # cannot both observe and claim the same Pending step.
        connection.execute("BEGIN IMMEDIATE")
        run = connection.execute("SELECT * FROM workflow_runs WHERE id = ?", (workflow_run_id,)).fetchone()
        if run is None:
            raise ValueError(f"Workflow run not found: {workflow_run_id}")
        if run["workflow_name"] == "gtm_orchestrator":
            return {"workflow_run": dict(run), "step": None, "can_resume": False,
                    "reason": "workflow_level_checkpoint_store_required"}
        if run["workflow_status"] == "Completed":
            return {"workflow_run": dict(run), "step": None, "can_resume": False, "reason": "already_completed"}
        step = connection.execute(
            """SELECT * FROM workflow_steps WHERE workflow_run_id = ? AND step_status <> 'Completed'
               ORDER BY company_id, step_order LIMIT 1""",
            (workflow_run_id,),
        ).fetchone()
        if step is None:
            return {"workflow_run": dict(run), "step": None, "can_resume": False, "reason": "no_incomplete_steps"}
        if step["step_status"] == "Processing":
            return {"workflow_run": dict(run), "step": dict(step), "can_resume": False, "reason": "already_processing"}
        if step["step_status"] in ("Failed", "Needs Review") or step["recovery_policy"] != "safe":
            reason = "manual_review_required" if step["recovery_policy"] != "safe" or step["step_status"] == "Needs Review" else "failed_step_not_retried_automatically"
            if step["recovery_policy"] != "safe" and step["step_status"] == "Pending":
                connection.execute(
                    """UPDATE workflow_steps SET step_status = 'Needs Review', updated_at = ?,
                           last_error = ? WHERE id = ?""",
                    (timestamp, "Manual review is required before this step can resume.", step["id"]),
                )
                step = connection.execute("SELECT * FROM workflow_steps WHERE id = ?", (step["id"],)).fetchone()
            connection.execute(
                """UPDATE workflow_runs SET workflow_status = 'Needs Review', current_step = ?,
                       updated_at = ?, completed_at = NULL, last_error = ? WHERE id = ?""",
                (step["step_name"], timestamp, "Automatic recovery stopped; manual review is required.", workflow_run_id),
            )
            refreshed = connection.execute("SELECT * FROM workflow_runs WHERE id = ?", (workflow_run_id,)).fetchone()
            return {"workflow_run": dict(refreshed), "step": dict(step), "can_resume": False, "reason": reason}
        if step["step_status"] != "Pending":
            return {"workflow_run": dict(run), "step": dict(step), "can_resume": False, "reason": "step_not_pending"}
        claimed_cursor = connection.execute(
            """UPDATE workflow_steps SET step_status = 'Processing', attempt_count = attempt_count + 1,
                   started_at = COALESCE(started_at, ?), updated_at = ?, completed_at = NULL
               WHERE id = ? AND step_status = 'Pending'""",
            (timestamp, timestamp, step["id"]),
        )
        if claimed_cursor.rowcount != 1:
            return {
                "workflow_run": dict(run),
                "step": dict(step),
                "can_resume": False,
                "reason": "claim_lost",
            }
        connection.execute(
            """UPDATE workflow_runs SET workflow_status = 'Processing', current_step = ?,
                   attempt_count = attempt_count + 1, updated_at = ?, completed_at = NULL, last_error = NULL
               WHERE id = ?""",
            (step["step_name"], timestamp, workflow_run_id),
        )
        claimed = connection.execute("SELECT * FROM workflow_steps WHERE id = ?", (step["id"],)).fetchone()
        refreshed = connection.execute("SELECT * FROM workflow_runs WHERE id = ?", (workflow_run_id,)).fetchone()
        return {"workflow_run": dict(refreshed), "step": dict(claimed), "can_resume": True, "reason": None}
