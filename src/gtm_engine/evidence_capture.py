"""Offline source capture, revision history, and a deny-all verification boundary."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .database import SCHEMA_VERSION, connect_database, validate_schema_guards
from .qualification.project import canonical_stage
from .research.validation import contains_sensitive_data, valid_http_url, valid_utc_timestamp


class StaleEvidenceError(ValueError):
    """The capture or assessment is no longer bound to the current evidence."""


class EvidenceVerificationDenied(PermissionError):
    """Independent verification requires a trusted authority."""


@dataclass(frozen=True)
class DocumentedValue:
    amount: int | float
    currency: str
    basis: str


@dataclass(frozen=True)
class ProjectClaims:
    project_name: str
    project_location: str | None = None
    developer_relationship: str | None = None
    documented_value: DocumentedValue | None = None
    stage: str | None = None
    status: str | None = None
    stage_status_as_of: str | None = None


@dataclass(frozen=True)
class SourceCapture:
    company_id: str
    company_name: str
    source_url: str
    source_type: str
    source_title: str
    publisher: str
    source_identifier: str
    excerpt_locator: str
    excerpt: str
    retrieved_at: str
    published_at: str | None = None
    final_url: str | None = None
    artifact_ref: str | None = None
    project_id: str | None = None
    project: ProjectClaims | None = None
    us_business_presence: bool | None = None
    eligible_prospect_entity: bool | None = None


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _text(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip() or contains_sensitive_data(value):
        raise ValueError(f"{label} must be nonempty text without credentials or personal email.")
    if "\x00" in value:
        raise ValueError(f"{label} contains a null character.")


def _source_date(value: str | None, retrieved: datetime) -> None:
    if value is None:
        return
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise ValueError("Source dates must use YYYY-MM-DD.") from error
    if parsed.isoformat() != value or parsed > retrieved.date():
        raise ValueError("Source dates must use YYYY-MM-DD and cannot follow retrieval.")


def _validated_content(capture: SourceCapture, source_bytes: bytes | None):
    if not isinstance(capture, SourceCapture):
        raise TypeError("capture must be a SourceCapture")
    for field in ("company_id", "company_name", "source_type", "source_title", "publisher",
                  "source_identifier", "excerpt_locator", "excerpt"):
        _text(getattr(capture, field), field)
    urls = (capture.source_url,) if capture.final_url is None else (capture.source_url, capture.final_url)
    for url in urls:
        if (not valid_http_url(url) or contains_sensitive_data(unquote(url))
                or any(char.isspace() or ord(char) < 32 or char == "\\" for char in url)):
            raise ValueError("Capture URLs must be credential-free HTTP(S) URLs.")
        fragment = urlsplit(url).fragment
        if fragment and not valid_http_url("https://validation.invalid/?" + fragment):
            raise ValueError("Capture URLs must be credential-free HTTP(S) URLs.")
    if not valid_utc_timestamp(capture.retrieved_at):
        raise ValueError("retrieved_at must be a UTC timestamp.")
    retrieved = datetime.fromisoformat(capture.retrieved_at.replace("Z", "+00:00"))
    if retrieved > _now():
        raise ValueError("retrieved_at cannot be in the future.")
    _source_date(capture.published_at, retrieved)
    for value in (capture.us_business_presence, capture.eligible_prospect_entity):
        if value is not None and type(value) is not bool:
            raise ValueError("Company claims must be Boolean or unknown.")
    if (capture.project is None) != (capture.project_id is None):
        raise ValueError("project_id and structured project claims must be supplied together.")
    if capture.project is not None:
        if not isinstance(capture.project, ProjectClaims):
            raise TypeError("project must be a ProjectClaims")
        _text(capture.project_id, "project_id")
        _text(capture.project.project_name, "project_name")
        for field in ("project_location", "developer_relationship", "stage", "status"):
            value = getattr(capture.project, field)
            if value is not None:
                _text(value, field)
        _source_date(capture.project.stage_status_as_of, retrieved)
        documented = capture.project.documented_value
        if documented is not None:
            if not isinstance(documented, DocumentedValue):
                raise TypeError("documented_value must be a DocumentedValue")
            if type(documented.amount) not in (int, float) or not 0 <= documented.amount < float("inf"):
                raise ValueError("Documented amount must be a finite nonnegative number.")
            if not isinstance(documented.currency, str) or not re.fullmatch(r"[A-Z]{3}", documented.currency):
                raise ValueError("Documented currency must be a three-letter uppercase code.")
            _text(documented.basis, "documented value basis")
    if capture.artifact_ref is not None:
        if not isinstance(capture.artifact_ref, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", capture.artifact_ref):
            raise ValueError("artifact_ref must be an opaque private identifier.")
        _text(capture.artifact_ref, "artifact_ref")
    if (capture.artifact_ref is not None or source_bytes is not None) and (
        capture.artifact_ref is None or not isinstance(source_bytes, bytes) or not source_bytes
    ):
        raise ValueError("An artifact reference requires nonempty source bytes and vice versa.")
    content = asdict(capture)
    del content["retrieved_at"]
    content["source_sha256"] = hashlib.sha256(source_bytes).hexdigest() if source_bytes else None
    if capture.project is not None and capture.project.documented_value is not None:
        amount = capture.project.documented_value.amount
        decimal = format(Decimal(str(amount or 0)), "f")
        content["project"]["documented_value"]["amount"] = decimal.rstrip("0").rstrip(".") if "." in decimal else decimal
    return content, _timestamp(retrieved)


def _stream_key(content: dict) -> str:
    keys = ("company_id", "project_id", "source_url", "source_identifier", "excerpt_locator")
    return _digest(_canonical([content[key] for key in keys]))


@contextmanager
def _connection(db_path: str | Path, *, write: bool = False, minimum_schema: int = 9):
    target = Path(db_path).resolve(strict=True)
    pilot = Path(__file__).resolve().parents[2] / "data" / "company_discovery_pilot.db"
    if not target.is_file():
        raise ValueError("Evidence capture requires an existing database file.")
    if target == pilot or (pilot.exists() and target.samefile(pilot)):
        raise PermissionError("Evidence capture requires separate pilot storage.")
    with connect_database(target) as connection:
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if not minimum_schema <= version <= SCHEMA_VERSION:
            raise ValueError(f"An existing database at supported schema v{minimum_schema} or later is required.")
        validate_schema_guards(connection, version)
        yield connection


def _entities(connection, company_id: str, project_id: str | None):
    company = connection.execute(
        "SELECT id, company_name, company_website, company_location, business_classification FROM companies WHERE id=?",
        (company_id,),
    ).fetchone()
    if company is None:
        raise ValueError("Capture company does not exist.")
    project = None
    if project_id is not None:
        project = connection.execute(
            """SELECT id, company_id, project_name, project_type, project_location, project_stage, project_status,
                      development_involvement, project_value_usd FROM projects WHERE id=? AND company_id=?""",
            (project_id, company_id),
        ).fetchone()
        if project is None:
            raise ValueError("Capture project does not belong to the company.")
    return dict(company), dict(project) if project is not None else None


def _identity_key(text: str | None) -> str:
    return " ".join((text or "").casefold().split())


def _check_identity(connection, content: dict, company: dict, project: dict | None) -> None:
    if _identity_key(content["company_name"]) != _identity_key(company["company_name"]):
        raise ValueError("Captured company name does not match the saved legal identity.")
    if connection.execute(
        """SELECT 1 FROM companies AS other
           JOIN companies AS selected ON selected.normalized_name=other.normalized_name
           WHERE selected.id=? AND other.id<>selected.id LIMIT 1""",
        (company["id"],),
    ).fetchone():
        raise ValueError("Captured company name is ambiguous across saved company records.")
    if project is None:
        return
    claim = content["project"]
    name = _identity_key(claim["project_name"])
    location = _identity_key(claim["project_location"])
    saved_location = _identity_key(project["project_location"])
    if name != _identity_key(project["project_name"]) or (location and saved_location and location != saved_location):
        raise ValueError("Captured project identity does not match the saved project.")
    for other in connection.execute(
        "SELECT project_name, project_location FROM projects WHERE company_id=? AND id<>?",
        (company["id"], project["id"]),
    ):
        if _identity_key(other["project_name"]) == name and (
            not location or location != saved_location
            or _identity_key(other["project_location"]) in ("", location)
        ):
            raise ValueError("Captured project identity is ambiguous across saved project records.")


def _issues(contents: list[dict], project: dict | None) -> list[str]:
    if not contents:
        return ["source_capture_missing"]
    issues = set()
    if any(not content["source_sha256"] for content in contents):
        issues.add("source_artifact_missing")
    if project is None:
        fields = ("us_business_presence", "eligible_prospect_entity")
        claims = contents
    else:
        fields = ("developer_relationship", "documented_value", "stage", "status", "stage_status_as_of")
        claims = [content["project"] for content in contents]
    for field in fields:
        values = [claim[field] for claim in claims if claim[field] is not None]
        if field == "stage":
            values = [canonical_stage(value) for value in values]
        if not values:
            issues.add(f"{field}_missing")
        elif field != "stage_status_as_of" and len({
            _canonical(_identity_key(value) if isinstance(value, str) else value) for value in values
        }) > 1:
            issues.add(f"{field}_conflict")
    if project is not None:
        amounts = [claim["documented_value"] for claim in claims if claim["documented_value"] is not None]
        usd_amounts = {Decimal(value["amount"]) for value in amounts if value["currency"] == "USD"}
        if amounts and not usd_amounts:
            issues.add("documented_usd_value_missing")
        if project["project_value_usd"] is not None and usd_amounts - {Decimal(str(project["project_value_usd"]))}:
            issues.add("documented_value_disagrees_with_saved_project")
        if project["project_stage"] and any(
            claim["stage"] and canonical_stage(claim["stage"]) != canonical_stage(project["project_stage"])
            for claim in claims
        ):
            issues.add("stage_disagrees_with_saved_project")
        if project["project_status"] and any(
            claim["status"] and _identity_key(claim["status"]) != _identity_key(project["project_status"])
            for claim in claims
        ):
            issues.add("status_disagrees_with_saved_project")
        if any((claim["stage"] or claim["status"]) and not claim["stage_status_as_of"] for claim in claims):
            issues.add("undated_stage_or_status")
    return sorted(issues)


_CAPTURES = """
    SELECT revision.*, citation.date_accessed AS retrieved_at, citation.created_at AS captured_at
    FROM evidence_capture_revisions AS revision
    JOIN source_evidence AS citation ON citation.id = revision.evidence_id
"""


def _read_revision(row) -> dict:
    revision = dict(row)
    serialized = revision.pop("content_json")
    message = "Stored capture does not match its content fingerprint or scope."
    try:
        content = json.loads(serialized)
        consistent = (_digest(serialized) == revision["content_fingerprint"] and _canonical(content) == serialized
                      and _stream_key(content) == revision["stream_key"])
    except (ValueError, KeyError, TypeError) as error:
        raise StaleEvidenceError(message) from error
    if not consistent:
        raise StaleEvidenceError(message)
    return {**revision, "content": content, "independently_verified": False}


def capture_source(capture: SourceCapture, *, db_path: str | Path, source_bytes: bytes | None = None,
                   expected_previous_id: str | None = None) -> dict:
    """Append a capture or return the current revision for duplicate content."""
    content, retrieved_at = _validated_content(capture, source_bytes)
    canonical = _canonical(content)
    fingerprint = _digest(canonical)
    stream = _stream_key(content)
    with _connection(db_path, write=True) as connection:
        company, project = _entities(connection, capture.company_id, capture.project_id)
        _check_identity(connection, content, company, project)
        previous = connection.execute(
            _CAPTURES + " WHERE stream_key=? ORDER BY revision_number DESC LIMIT 1", (stream,)
        ).fetchone()
        if previous is not None:
            prior_revision = _read_revision(previous)
            if expected_previous_id is not None and expected_previous_id != previous["evidence_id"]:
                raise StaleEvidenceError("A revision requires the current predecessor.")
            latest = connection.execute(
                "SELECT MAX(retrieved_at) FROM evidence_capture_observations WHERE evidence_id=?",
                (previous["evidence_id"],),
            ).fetchone()[0] or previous["retrieved_at"]
            if previous["content_fingerprint"] == fingerprint:
                if retrieved_at > latest:
                    connection.execute(
                        "INSERT INTO evidence_capture_observations (evidence_id, retrieved_at) VALUES (?, ?)",
                        (previous["evidence_id"], retrieved_at),
                    )
                return prior_revision
            if expected_previous_id is None or retrieved_at <= latest:
                raise StaleEvidenceError("A revision requires the current predecessor and a later retrieval.")
        elif expected_previous_id is not None:
            raise StaleEvidenceError("No current capture matches the proposed predecessor.")
        evidence_id = str(uuid4())
        issues = _issues([content], project)
        connection.execute(
            """INSERT INTO source_evidence
               (id, company_id, project_id, source_url, source_title, claim_supported, evidence_type,
                date_accessed, created_at, published_at)
               VALUES (?, ?, ?, ?, ?, ?, 'offline_source_capture', ?, ?, ?)""",
            (evidence_id, capture.company_id, capture.project_id, capture.source_url, capture.source_title,
             capture.excerpt, retrieved_at, _timestamp(_now()), capture.published_at),
        )
        connection.execute(
            """INSERT INTO evidence_capture_revisions
               (evidence_id, stream_key, revision_number, previous_evidence_id, content_fingerprint,
                content_json, verification_status, verification_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (evidence_id, stream, previous["revision_number"] + 1 if previous else 1,
             previous["evidence_id"] if previous else None, fingerprint, canonical,
             "Needs Review" if issues else "Pending Review",
             ", ".join(issues) if issues else "Independent verification authority unavailable."),
        )
        return _read_revision(connection.execute(_CAPTURES + " WHERE evidence_id=?", (evidence_id,)).fetchone())


def capture_history(evidence_id: str, *, db_path: str | Path) -> list[dict]:
    """Read all revisions in the capture stream for the given citation ID."""
    with _connection(db_path) as connection:
        return [_read_revision(row) for row in connection.execute(
            _CAPTURES + """ WHERE stream_key=(SELECT stream_key FROM evidence_capture_revisions WHERE evidence_id=?)
                            ORDER BY revision_number""",
            (evidence_id,),
        )]


def assess_evidence(company_id: str, *, db_path: str | Path, project_id: str | None = None,
                    expected_fingerprint: str | None = None) -> dict:
    """Assess current claims for a company or project without asserting source authenticity."""
    with _connection(db_path) as connection:
        return _assess_evidence(connection, company_id, project_id, expected_fingerprint)


def _assess_evidence(connection, company_id: str, project_id: str | None,
                     expected_fingerprint: str | None = None) -> dict:
    company, project = _entities(connection, company_id, project_id)
    current = [_read_revision(row) for row in connection.execute(
        _CAPTURES + """ WHERE citation.company_id=? AND citation.project_id IS ?
                        AND NOT EXISTS (
                            SELECT 1 FROM evidence_capture_revisions AS successor
                            WHERE successor.previous_evidence_id=revision.evidence_id
                        )
                        ORDER BY stream_key""",
        (company_id, project_id),
    )]
    contents = [row["content"] for row in current]
    issues = _issues(contents, project)
    for content in contents:
        try:
            _check_identity(connection, content, company, project)
        except ValueError:
            issues.append("stored_entity_identity_changed")
            break
    fingerprint = _digest(_canonical({
        "version": 2, "company": company, "project": project, "issues": issues,
        "heads": [[row["evidence_id"], row["content_fingerprint"], row["retrieved_at"]] for row in current],
    }))
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise StaleEvidenceError("Evidence revisions or saved entity facts changed after assessment.")
    return {
        "snapshot_fingerprint": fingerprint,
        "verification_status": "Needs Review" if issues else "Pending Review",
        "verification_reason": ", ".join(issues) if issues else "Independent verification authority unavailable.",
        "issues": issues, "revisions": current, "independently_verified": False,
    }


def verify_evidence(company_id: str, *, db_path: str | Path, expected_fingerprint: str,
                    project_id: str | None = None) -> None:
    """Reject stale assessments and deny verification until trusted authority exists."""
    if not isinstance(expected_fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_fingerprint):
        raise ValueError("A current evidence snapshot fingerprint is required.")
    assess_evidence(company_id, db_path=db_path, project_id=project_id, expected_fingerprint=expected_fingerprint)
    raise EvidenceVerificationDenied("Independent verification requires an authenticated verification authority.")
