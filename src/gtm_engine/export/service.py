"""Fresh-QA, allowlisted, atomic CSV exports.

The service never accepts caller-provided QA status or authorization. It uses
the existing production QA gates and fails if source records change while an
export is being assembled.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import csv
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..database import DEFAULT_DB_PATH
from ..enrichment.validation import PERSONAL_DOMAINS, normalize_email
from ..quality.engine import assess_database, export_ready_queue
from ..quality.models import EXPORT_READY, NEEDS_REVIEW, NOT_ELIGIBLE, QARecord, QAReport
from ..research.validation import valid_http_url, valid_utc_timestamp
from .csv_utils import encode_csv
from .models import EXPORT_FILES, ExportArtifact, ExportResult


class ExportSnapshotChanged(RuntimeError):
    """Source data or QA eligibility changed during export preparation."""


class ExportDataIntegrityError(RuntimeError):
    """A record marked export-ready is missing a required export field."""


_REVIEW_CLASSIFICATION = {
    NEEDS_REVIEW: "missing_conflicting_or_authorization_evidence",
}
_CONFIRMED_POLICY_FAILURE_CODES = {
    "EXCLUDED_PROSPECT_ENTITY", "PROJECT_VALUE_BELOW_THRESHOLD", "CONTACT_PERSONA_INELIGIBLE",
    "EMAIL_DOMAIN_MISMATCH", "EMAIL_CANDIDATE_NOT_PENDING", "EMAIL_STATUS_INVALID",
}


def _format_utc_timestamp(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _report_signature(report: QAReport) -> dict[tuple[str, str], tuple[str, str]]:
    return {(record.entity_type, record.entity_id): (record.status, record.snapshot_fingerprint)
            for record in report.records}


def _unique_ready_ids(records: tuple[QARecord, ...], entity_type: str) -> list[str]:
    values = [record.entity_id for record in records
              if record.entity_type == entity_type and record.status == EXPORT_READY]
    if len(values) != len(set(values)):
        raise ExportDataIntegrityError(f"Duplicate export-ready {entity_type} records were returned by QA.")
    return sorted(values)


def _queue_signature(queue: tuple[QARecord, ...]) -> dict[tuple[str, str], tuple[str, str]]:
    return {(record.entity_type, record.entity_id): (record.status, record.snapshot_fingerprint)
            for record in queue}


def _validate_queue_consistency(report: QAReport, queue: tuple[QARecord, ...]) -> None:
    expected = {key: value for key, value in _report_signature(report).items() if value[0] == EXPORT_READY
                and key[0] in {"company", "contact"}}
    if _queue_signature(queue) != expected:
        raise ExportSnapshotChanged("The live QA assessment and export-ready queue disagree; no files were written.")


def _read_only_connection(db_path: Path) -> sqlite3.Connection:
    # SQLite's Windows URI handling expects ``file:D:/...``; pathlib.as_uri()
    # emits ``file:///D:/...``. Quote URI-reserved characters in sandbox/temp paths.
    uri_path = quote(db_path.resolve().as_posix(), safe="/:")
    uri = f"file:{uri_path}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _json_list(values: list[object]) -> str:
    return json.dumps(values, ensure_ascii=False, separators=(",", ":"))


def _company_and_evidence(connection: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    companies = {row["id"]: dict(row) for row in connection.execute("SELECT * FROM companies ORDER BY id")}
    evidence: dict[str, list[dict[str, Any]]] = {}
    for row in connection.execute("SELECT * FROM source_evidence ORDER BY company_id, id"):
        evidence.setdefault(row["company_id"], []).append(dict(row))
    return companies, evidence


def _selected_project(company_id: str, project_records: list[QARecord], projects: list[dict[str, Any]],
                      decision_project_ids: set[str]) -> dict[str, Any]:
    eligible_ids = {item.entity_id for item in project_records
                    if item.company_id == company_id and item.status == EXPORT_READY}
    eligible_ids &= decision_project_ids
    candidates = [project for project in projects if project["id"] in eligible_ids]
    if not candidates:
        raise ExportDataIntegrityError("An export-ready company has no independently qualifying approved project.")
    # One company row: choose highest documented value, then stable project ID.
    candidates.sort(key=lambda item: (-float(item["project_value_usd"]), item["id"]))
    return candidates[0]


def _company_rows(connection: sqlite3.Connection, report: QAReport) -> list[dict[str, object]]:
    companies, evidence_by_company = _company_and_evidence(connection)
    by_company: dict[str, list[QARecord]] = {}
    for record in report.records:
        if record.entity_type == "project":
            by_company.setdefault(record.company_id, []).append(record)
    rows: list[dict[str, object]] = []
    ready_company_ids = _unique_ready_ids(report.records, "company")
    for company_id in ready_company_ids:
        company = companies.get(company_id)
        if company is None:
            raise ExportDataIntegrityError("An export-ready company disappeared from the source database.")
        decision = connection.execute(
            """SELECT d.id, d.event_type, d.final_status, d.decided_at, d.rules_version, d.project_ids_json
               FROM qualification_active_decisions a
               JOIN qualification_decisions d ON d.id=a.decision_id AND d.company_id=a.company_id
               WHERE a.company_id=?""", (company_id,),
        ).fetchone()
        if decision is None or decision["event_type"] != "Approved" or decision["final_status"] != "Qualified":
            raise ExportDataIntegrityError("An export-ready company has no current approved Qualified decision.")
        if (not valid_utc_timestamp(decision["decided_at"])
                or not _required(decision["rules_version"])):
            raise ExportDataIntegrityError("The approved decision is missing a valid UTC timestamp or rules version.")
        try:
            approved_project_values = json.loads(decision["project_ids_json"])
        except (TypeError, json.JSONDecodeError):
            raise ExportDataIntegrityError("The approved decision has malformed project references.") from None
        if not isinstance(approved_project_values, list) or any(not isinstance(item, str) for item in approved_project_values):
            raise ExportDataIntegrityError("The approved decision has malformed project references.")
        approved_project_ids = set(approved_project_values)
        project = _selected_project(company_id, by_company.get(company_id, []),
                                    [dict(row) for row in connection.execute(
                                        "SELECT * FROM projects WHERE company_id=? ORDER BY id", (company_id,))],
                                    approved_project_ids)
        if not _required(company.get("company_name")) or not _required(company.get("normalized_domain")):
            raise ExportDataIntegrityError("An export-ready company is missing its name or official domain.")
        if not _required(company.get("company_location")) or not _required(project.get("project_name")):
            raise ExportDataIntegrityError("An export-ready company or project is missing a required field.")
        if not all(_required(project.get(field)) for field in (
            "project_type", "project_location", "project_stage", "project_status", "development_involvement"
        )):
            raise ExportDataIntegrityError("An export-ready project is missing a required qualification field.")
        company_evidence = [row for row in evidence_by_company.get(company_id, [])
                            if row.get("project_id") is None and row.get("contact_id") is None]
        project_evidence = [row for row in evidence_by_company.get(company_id, [])
                            if row.get("project_id") == project["id"]]
        company_urls = _safe_source_urls(company_evidence)
        project_urls = _safe_source_urls(project_evidence)
        if not company_urls or not project_urls:
            raise ExportDataIntegrityError("An export-ready company or project has no safe supporting source URL.")
        rows.append({
            "company_name": company["company_name"], "company_domain": company["normalized_domain"],
            "company_website": company.get("company_website"), "company_location": company["company_location"],
            "qualification_status": decision["final_status"],
            "qualification_decided_at_utc": _format_utc_timestamp(decision["decided_at"]),
            "qualification_rules_version": decision["rules_version"],
            "project_name": project["project_name"], "project_type": project.get("project_type"),
            "project_location": project.get("project_location"), "project_stage": project.get("project_stage"),
            "project_status": project.get("project_status"),
            "development_involvement": project.get("development_involvement"),
            "project_value_usd": _number(project.get("project_value_usd")),
            "company_evidence_urls_json": _json_list(company_urls),
            "project_evidence_urls_json": _json_list(project_urls),
        })
    return sorted(rows, key=lambda row: (str(row["company_domain"]).casefold(),
                                         str(row["company_name"]).casefold()))


def _contact_rows(connection: sqlite3.Connection, report: QAReport) -> list[dict[str, object]]:
    ready_ids = _unique_ready_ids(report.records, "contact")
    rows: list[dict[str, object]] = []
    for contact_id in ready_ids:
        record = connection.execute(
            """SELECT c.*, co.company_name, co.normalized_domain, co.qualification_status
               FROM contacts c JOIN companies co ON co.id=c.company_id WHERE c.id=?""", (contact_id,),
        ).fetchone()
        if record is None:
            raise ExportDataIntegrityError("An export-ready contact disappeared from the source database.")
        candidate = connection.execute(
            """SELECT ec.email_address, v.verification_status, v.identity_match_status, v.decision_status,
                      v.provider_id, v.tool_id, v.created_at, v.verification_evidence_json
               FROM email_enrichment_candidates ec
               JOIN email_enrichment_attempts ea ON ea.id=ec.attempt_id AND ea.contact_id=ec.contact_id
                    AND ea.company_id=ec.company_id
               JOIN email_verification_records v ON v.candidate_id=ec.id AND v.contact_id=ec.contact_id
                    AND v.company_id=ec.company_id
               WHERE ec.contact_id=? AND ec.company_id=?
               ORDER BY v.created_at DESC, ec.created_at DESC LIMIT 1""",
            (contact_id, record["company_id"]),
        ).fetchone()
        if (candidate is None or candidate["verification_status"] != "Valid"
                or candidate["identity_match_status"] != "Matched"
                or candidate["decision_status"] != "Eligible for Policy Approval"
                or not _required(candidate["email_address"])):
            raise ExportDataIntegrityError("An export-ready contact lacks an independently verified, identity-matched work email.")
        if not valid_utc_timestamp(candidate["created_at"]):
            raise ExportDataIntegrityError("An export-ready contact has no valid UTC verification timestamp.")
        email = normalize_email(candidate["email_address"])
        domain = str(record["normalized_domain"] or "").casefold()
        if (email is None or email != str(candidate["email_address"]).strip().casefold()
                or email.rsplit("@", 1)[-1] != domain or domain in PERSONAL_DOMAINS):
            raise ExportDataIntegrityError("An export-ready contact does not have a valid, non-personal work email at the company domain.")
        first_name, last_name = _split_name(record["full_name"])
        if not first_name or not last_name:
            raise ExportDataIntegrityError("An export-ready contact cannot be split into non-empty first and last names.")
        if (not _required(record["job_title"]) or not _required(record["normalized_domain"])
                or not _required(record["company_name"]) or not _required(record["linkedin_url"])
                or record["qualification_status"] != "Qualified"):
            raise ExportDataIntegrityError("An export-ready contact is missing a required CRM identity or company decision field.")
        contact_evidence = [dict(item) for item in connection.execute(
            "SELECT * FROM source_evidence WHERE contact_id=? AND company_id=? ORDER BY id",
            (contact_id, record["company_id"]),
        )]
        identity_urls = _safe_source_urls([
            item for item in contact_evidence
            if item["evidence_type"] in {"contact_identity", "contact_employment", "contact_responsibilities"}
        ])
        ownership_urls = _safe_source_urls([
            item for item in contact_evidence if item["evidence_type"] == "contact_email_ownership"
        ])
        if not identity_urls or not ownership_urls:
            raise ExportDataIntegrityError("An export-ready contact is missing identity or email ownership source references.")
        decision_at = _current_decision_at(connection, record["company_id"])
        if not valid_utc_timestamp(decision_at):
            raise ExportDataIntegrityError("An export-ready contact has no valid UTC company qualification decision timestamp.")
        rows.append({
            "first_name": first_name, "last_name": last_name, "job_title": record["job_title"],
            "work_email": email, "company_domain": record["normalized_domain"],
            "company_name": record["company_name"], "linkedin_url": record["linkedin_url"],
            "email_verification_status": candidate["verification_status"],
            "email_verification_provider": candidate["provider_id"],
            "email_verification_tool": candidate["tool_id"],
            "email_verified_at_utc": _format_utc_timestamp(candidate["created_at"]),
            "company_qualification_status": record["qualification_status"],
            "company_qualification_decided_at_utc": _format_utc_timestamp(decision_at),
            "contact_evidence_urls_json": _json_list(identity_urls),
            "email_ownership_evidence_urls_json": _json_list(ownership_urls),
        })
    return sorted(rows, key=lambda row: (str(row["company_domain"]).casefold(),
                                         str(row["work_email"]).casefold()))


def _current_decision_at(connection: sqlite3.Connection, company_id: str) -> str | None:
    try:
        row = connection.execute(
            """SELECT d.decided_at FROM qualification_active_decisions a
               JOIN qualification_decisions d ON d.id=a.decision_id AND d.company_id=a.company_id
               WHERE a.company_id=? AND d.event_type='Approved' AND d.final_status='Qualified'""",
            (company_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _review_rows(connection: sqlite3.Connection, report: QAReport) -> list[dict[str, object]]:
    company_rows, evidence_by_company = _company_and_evidence(connection)
    rows: list[dict[str, object]] = []
    for record in sorted(report.records, key=lambda item: (item.entity_type, item.company_id, item.entity_id)):
        if record.status == EXPORT_READY:
            continue
        timestamps = []
        evidence_refs = list(record.source_ids)
        if record.entity_type == "company":
            evidence_refs = [item["id"] for item in evidence_by_company.get(record.company_id, [])]
        if evidence_refs:
            placeholders = ",".join("?" for _ in evidence_refs)
            timestamps = [dict(row) for row in connection.execute(
                f"SELECT id,date_accessed FROM source_evidence WHERE id IN ({placeholders}) ORDER BY id",
                tuple(evidence_refs),
            )]
            timestamps = [{"id": row["id"], "date_accessed_utc": _format_utc_timestamp(row["date_accessed"])}
                          for row in timestamps]
        codes = sorted({issue.code for issue in record.issues})
        details = [{"code": issue.code, "severity": issue.severity,
                    "disposition": issue.disposition, "reason": issue.message}
                   for issue in record.issues]
        company = company_rows.get(record.company_id, {})
        if record.status == NOT_ELIGIBLE:
            issue_codes = {issue.code for issue in record.issues}
            classification = ("confirmed_policy_failure" if issue_codes & _CONFIRMED_POLICY_FAILURE_CODES
                              else "evidence_integrity_or_validation_failure")
        else:
            classification = _REVIEW_CLASSIFICATION.get(record.status, "review_required")
        if record.status == NEEDS_REVIEW and any(issue.code in {
            "QUALIFICATION_NOT_APPROVED", "PRODUCTION_AUTHORIZATION_UNAVAILABLE", "EMAIL_IDENTITY_UNAPPROVED"
        } for issue in record.issues):
            classification = "authorization_or_approval_required"
        rows.append({
            "record_type": record.entity_type, "record_id": record.entity_id,
            "company_id": record.company_id, "company_name": company.get("company_name"),
            "qa_decision": record.status, "classification": classification,
            "issue_codes_json": _json_list(codes), "issue_details_json": _json_list(details),
            "review_reason": "; ".join(issue.message for issue in record.issues),
            "evidence_reference_ids_json": _json_list(sorted(set(evidence_refs))),
            "research_timestamps_utc_json": _json_list(timestamps),
            "qa_evaluated_at_utc": _format_utc_timestamp(report.evaluated_at),
        })
    return rows


def _attempt_rows(connection: sqlite3.Connection, eligible_company_ids: set[str], eligible_contact_ids: set[str]) -> list[dict[str, object]]:
    companies = {row["id"]: dict(row) for row in connection.execute("SELECT id,company_name FROM companies ORDER BY id")}
    rows: list[dict[str, object]] = []
    # Legacy attempts are included only for currently export-ready entities; their
    # legacy cost field is preserved separately and never called an actual cost.
    try:
        legacy = connection.execute("SELECT * FROM enrichment_attempts ORDER BY started_at, id")
        for row_obj in legacy:
            row = dict(row_obj)
            if row["company_id"] not in eligible_company_ids or (row["contact_id"] and row["contact_id"] not in eligible_contact_ids):
                continue
            rows.append({
                "attempt_id": row["id"], "record_system": "legacy_enrichment_attempts",
                "record_kind": "provider_attempt", "company_id": row["company_id"],
                "company_name": companies.get(row["company_id"], {}).get("company_name"),
                "contact_id": row.get("contact_id"), "provider_id": row.get("provider_name"),
                "tool_id": row.get("enrichment_type"),
                "attempt_started_at_utc": _format_utc_timestamp(row.get("started_at")),
                "attempt_completed_at_utc": _format_utc_timestamp(row.get("completed_at")),
                "outcome": row.get("attempt_status"),
                "candidate_status": None, "estimated_cost_usd": None, "actual_cost_usd": None,
                "legacy_recorded_cost_usd": _number(row.get("cost_usd")),
                "cost_basis": "legacy_recorded_cost_unspecified", "error_category": "legacy_error_recorded" if row.get("error_details") else None,
                "provenance_reference": None,
            })
    except sqlite3.OperationalError:
        pass
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "email_enrichment_attempts" in tables:
        email_rows = connection.execute(
            """SELECT a.*, c.company_name, ec.review_status AS candidate_status
               FROM email_enrichment_attempts a
               JOIN companies c ON c.id=a.company_id
               LEFT JOIN email_enrichment_candidates ec ON ec.attempt_id=a.id AND ec.contact_id=a.contact_id
                    AND ec.company_id=a.company_id
               ORDER BY a.started_at, a.id"""
        )
        for row_obj in email_rows:
            row = dict(row_obj)
            if row["company_id"] not in eligible_company_ids or row["contact_id"] not in eligible_contact_ids:
                continue
            error = row.get("error_code")
            if error and (not isinstance(error, str) or not error.replace("_", "").isalnum() or len(error) > 80):
                error = "provider_error"
            rows.append({
                "attempt_id": row["id"], "record_system": "email_enrichment_attempts",
                "record_kind": "provider_attempt", "company_id": row["company_id"],
                "company_name": row["company_name"], "contact_id": row["contact_id"],
                "provider_id": row["provider_id"], "tool_id": row["tool_id"],
                "attempt_started_at_utc": _format_utc_timestamp(row.get("started_at")),
                "attempt_completed_at_utc": _format_utc_timestamp(row.get("completed_at")),
                "outcome": row.get("attempt_status"),
                "candidate_status": row.get("candidate_status"),
                "estimated_cost_usd": _number(row.get("estimated_cost_usd")),
                "actual_cost_usd": _number(row.get("actual_cost_usd")),
                "legacy_recorded_cost_usd": None, "cost_basis": "phase7_estimate_and_provider_reported_actual",
                "error_category": error, "provenance_reference": row.get("input_fingerprint"),
            })
    if "email_enrichment_events" in tables:
        events = connection.execute(
            """SELECT e.*, c.company_name FROM email_enrichment_events e
               JOIN companies c ON c.id=e.company_id ORDER BY e.created_at, e.id"""
        )
        for row_obj in events:
            row = dict(row_obj)
            if row["company_id"] not in eligible_company_ids or row["contact_id"] not in eligible_contact_ids:
                continue
            reason = row.get("reason_code")
            if reason and (not isinstance(reason, str) or not reason.replace("_", "").isalnum() or len(reason) > 80):
                reason = "provider_event"
            rows.append({
                "attempt_id": row["id"], "record_system": "email_enrichment_events",
                "record_kind": "skipped_provider_event", "company_id": row["company_id"],
                "company_name": row["company_name"], "contact_id": row["contact_id"],
                "provider_id": row["provider_id"], "tool_id": row["tool_id"],
                "attempt_started_at_utc": _format_utc_timestamp(row.get("created_at")),
                "attempt_completed_at_utc": _format_utc_timestamp(row.get("created_at")),
                "outcome": row.get("event_type"), "candidate_status": None,
                "estimated_cost_usd": None, "actual_cost_usd": None, "legacy_recorded_cost_usd": None,
                "cost_basis": None, "error_category": reason, "provenance_reference": row.get("input_fingerprint"),
            })
    return sorted(rows, key=lambda row: (str(row.get("attempt_started_at_utc") or ""),
                                         str(row.get("attempt_id") or ""), str(row.get("record_kind") or "")))


def _required(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _number(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ExportDataIntegrityError("A monetary value has an unsupported type.")
    return str(value)


def _safe_source_urls(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({str(row["source_url"]) for row in rows if valid_http_url(row.get("source_url"))})


def _split_name(full_name: object) -> tuple[str | None, str | None]:
    if not isinstance(full_name, str):
        return None, None
    parts = full_name.strip().split()
    if len(parts) < 2:
        return None, None
    return parts[0], " ".join(parts[1:])


def _safe_output_dir(output_dir: str | Path | None) -> Path:
    root = Path(__file__).resolve().parents[3]
    requested = Path(output_dir) if output_dir is not None else root / "exports"
    requested = requested.expanduser()
    absolute = requested.absolute()
    for path_part in (absolute, *absolute.parents):
        if path_part.exists() and path_part.is_symlink():
            raise ValueError("Export output directories cannot traverse symbolic links.")
    resolved = absolute.resolve()
    try:
        relative = resolved.relative_to(root.resolve())
    except ValueError:
        relative = None
    if relative is not None and (not relative.parts or relative.parts[0].casefold() != "exports"):
        raise ValueError("In-repository CSV output must be written under exports/.")
    resolved.mkdir(parents=True, exist_ok=True)
    if not resolved.is_dir():
        raise ValueError("Export output path must be a directory.")
    return resolved


def _atomic_write(output_dir: Path, payloads: dict[str, bytes]) -> tuple[ExportArtifact, ...]:
    temporary: dict[str, Path] = {}
    try:
        for filename, content in payloads.items():
            target = output_dir / filename
            if target.is_symlink():
                raise ValueError("CSV export targets cannot be symbolic links.")
            fd, temp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=output_dir)
            temp_path = Path(temp_name)
            temporary[filename] = temp_path
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        counts = {}
        for filename, content in payloads.items():
            parsed = csv.reader(StringIO(content.decode("utf-8-sig"), newline=""))
            counts[filename] = max(0, sum(1 for _ in parsed) - 1)
        for filename, temp_path in temporary.items():
            os.replace(temp_path, output_dir / filename)
        return tuple(ExportArtifact(name, output_dir / name, counts[name]) for name in EXPORT_FILES)
    finally:
        for temp_path in temporary.values():
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def export_csvs(
    *, db_path: str | Path | None = None, output_dir: str | Path | None = None,
    company_ids: frozenset[str] | None = None,
) -> ExportResult:
    """Generate four allowlisted CSVs from fresh QA, with no provider or CRM calls."""
    source = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    if not source.is_file():
        raise FileNotFoundError("Export source database does not exist.")
    def assess_scope() -> tuple[QAReport, tuple[QARecord, ...]]:
        report = assess_database(db_path=source)
        queue = export_ready_queue(db_path=source)
        if company_ids is not None:
            report = replace(report, records=tuple(row for row in report.records if row.company_id in company_ids))
            queue = tuple(row for row in queue if row.company_id in company_ids)
        _validate_queue_consistency(report, queue)
        return report, queue

    initial, queue = assess_scope()
    ready_company_ids = {item.entity_id for item in queue if item.entity_type == "company"}
    ready_contact_ids = {item.entity_id for item in queue if item.entity_type == "contact"}
    with closing(_read_only_connection(source)) as connection:
        company_rows = _company_rows(connection, initial)
        contact_rows = _contact_rows(connection, initial)
        review_rows = _review_rows(connection, initial)
        attempts = _attempt_rows(connection, ready_company_ids, ready_contact_ids)
    latest, latest_queue = assess_scope()
    if _report_signature(initial) != _report_signature(latest):
        raise ExportSnapshotChanged("Company, project, contact, evidence, or authorization data changed during export; no files were written.")
    if _queue_signature(queue) != _queue_signature(latest_queue):
        raise ExportSnapshotChanged("Export eligibility changed during export; no files were written.")
    with closing(_read_only_connection(source)) as connection:
        latest_attempts = _attempt_rows(
            connection,
            {item.entity_id for item in latest_queue if item.entity_type == "company"},
            {item.entity_id for item in latest_queue if item.entity_type == "contact"},
        )
    if attempts != latest_attempts:
        raise ExportSnapshotChanged("Enrichment history changed during export; no files were written.")
    payloads = {
        "qualified_companies.csv": encode_csv(EXPORT_FILES["qualified_companies.csv"], company_rows),
        "verified_contacts.csv": encode_csv(EXPORT_FILES["verified_contacts.csv"], contact_rows),
        "needs_review.csv": encode_csv(EXPORT_FILES["needs_review.csv"], review_rows),
        "enrichment_attempts.csv": encode_csv(EXPORT_FILES["enrichment_attempts.csv"], attempts),
    }
    output = _safe_output_dir(output_dir)
    artifacts = _atomic_write(output, payloads)
    return ExportResult(output, initial.evaluated_at, artifacts)
