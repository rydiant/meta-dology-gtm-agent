"""Fail-closed, append-only persistence for verification results."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..database import connect_database
from ..qualification.persistence import can_discover_contacts
from .decision import decide_advancement
from .eligibility import load_candidate_context
from .models import IdentityAssessment, NormalizedVerification

POLICY_VERSION = "email-verification-v1"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def stable_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def find_existing_verification(idempotency_key: str, *, db_path: str | Path) -> dict[str, Any] | None:
    with connect_database(db_path) as connection:
        row = connection.execute("SELECT * FROM email_verification_records WHERE idempotency_key=?", (idempotency_key,)).fetchone()
    return dict(row) if row else None


def claim_verification_request(*, context: dict[str, Any], provider_id: str, tool_id: str,
                               input_fingerprint: str, idempotency_key: str,
                               db_path: str | Path) -> str | None:
    """Atomically claim an authorized idempotency key before any provider call."""
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not can_discover_contacts(context["company_id"], db_path=db_path):
            raise PermissionError("Email verification request is blocked by the contact eligibility gate.")
        current = load_candidate_context(context["candidate_id"], db_path=db_path)
        if (current is None or current["contact_id"] != context["contact_id"]
                or current["company_id"] != context["company_id"]
                or current["identity_assessment"].evidence_fingerprint != context["identity_assessment"].evidence_fingerprint):
            return None
        request_id = str(uuid.uuid4())
        try:
            connection.execute(
                """INSERT INTO email_verification_requests(
                       id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                       input_fingerprint,evidence_fingerprint,status,created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,'Running',?)""",
                (request_id, context["candidate_id"], context["contact_id"], context["company_id"],
                 provider_id, tool_id, idempotency_key, input_fingerprint,
                 context["identity_assessment"].evidence_fingerprint, utc_now()),
            )
        except sqlite3.IntegrityError:
            return None
    return request_id


def finish_verification_request(request_id: str, *, status: str, error_code: str | None,
                                db_path: str | Path) -> None:
    if status not in {"Failed", "Completed"}:
        raise ValueError("Verification request must be finalized to a terminal status.")
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT company_id,status FROM email_verification_requests WHERE id=?", (request_id,)).fetchone()
        if row is None or row["status"] != "Running":
            raise ValueError("Verification request is missing or already finalized.")
        if not can_discover_contacts(row["company_id"], db_path=db_path):
            raise PermissionError("Email verification request finalization is blocked by the contact eligibility gate.")
        connection.execute("UPDATE email_verification_requests SET status=?,error_code=?,completed_at=? WHERE id=?",
                           (status, error_code, utc_now(), request_id))


def _valid_cost(value: float | None) -> bool:
    return value is not None and not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def save_verification_record(
    *, request_id: str, context: dict[str, Any], provider_id: str, tool_id: str, input_fingerprint: str,
    idempotency_key: str, normalized: NormalizedVerification, raw_response_json: str | None,
    estimated_cost_usd: float | None, actual_cost_usd: float | None, error_code: str | None,
    db_path: str | Path,
) -> dict[str, Any]:
    """Atomically recheck eligibility and save an immutable attempt; never updates contacts."""
    if actual_cost_usd is not None and not _valid_cost(actual_cost_usd):
        actual_cost_usd = None
        error_code = "actual_cost_invalid"
    if estimated_cost_usd is not None and not _valid_cost(estimated_cost_usd):
        estimated_cost_usd = None
        error_code = "estimated_cost_invalid"
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not can_discover_contacts(context["company_id"], db_path=db_path):
            raise PermissionError("Email verification persistence is blocked by the contact eligibility gate.")
        current = load_candidate_context(context["candidate_id"], db_path=db_path)
        if current is None or current["contact_id"] != context["contact_id"] or current["company_id"] != context["company_id"]:
            raise PermissionError("Candidate identity or company association changed during verification.")
        assessment: IdentityAssessment = current["identity_assessment"]
        if assessment.evidence_fingerprint != context["identity_assessment"].evidence_fingerprint:
            assessment = IdentityAssessment(
                "Needs Review", tuple(sorted(set(assessment.reasons) | {"evidence_changed_during_verification"})),
                assessment.evidence_ids, assessment.evidence_fingerprint, assessment.can_verify_mailbox,
            )
        decision = decide_advancement(normalized.status, assessment.status)
        if assessment.status == "Needs Review" and decision.decision_status == "Eligible for Policy Approval":
            raise RuntimeError("Incomplete identity evidence cannot be marked policy-eligible.")
        record_id, created = str(uuid.uuid4()), utc_now()
        classification = {
            "status": normalized.provider_status,
            "verdict": normalized.provider_verdict,
            "verified": normalized.provider_verified,
            "signals": dict(normalized.provider_signals),
        }
        connection.execute(
            """INSERT INTO email_verification_records(
                   id,request_id,candidate_id,contact_id,company_id,provider_id,tool_id,idempotency_key,
                   input_fingerprint,policy_version,verification_status,provider_classification_json,
                   raw_response_json,verification_evidence_json,evidence_fingerprint,identity_match_status,
                   decision_status,eligible_for_policy_approval,error_code,estimated_cost_usd,
                   actual_cost_usd,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (record_id, request_id, context["candidate_id"], context["contact_id"], context["company_id"],
             provider_id, tool_id, idempotency_key, input_fingerprint, POLICY_VERSION, normalized.status,
             json.dumps(classification, sort_keys=True, separators=(",", ":")), raw_response_json,
             json.dumps({
                 "invocation_snapshot_ids": list(context["identity_assessment"].evidence_ids),
                 "invocation_snapshot_fingerprint": context["identity_assessment"].evidence_fingerprint,
                 "persistence_snapshot_ids": list(assessment.evidence_ids),
                 "persistence_snapshot_fingerprint": assessment.evidence_fingerprint,
                 "evidence_changed_during_verification": assessment.evidence_fingerprint != context["identity_assessment"].evidence_fingerprint,
             }, sort_keys=True, separators=(",", ":")), context["identity_assessment"].evidence_fingerprint,
             assessment.status, decision.decision_status, int(decision.eligible_for_policy_approval),
             error_code, estimated_cost_usd, actual_cost_usd, created),
        )
        connection.execute(
            "UPDATE email_verification_requests SET status='Completed',error_code=?,completed_at=? WHERE id=? AND status='Running'",
            (error_code, created, request_id),
        )
        row = connection.execute("SELECT * FROM email_verification_records WHERE id=?", (record_id,)).fetchone()
    return dict(row)
