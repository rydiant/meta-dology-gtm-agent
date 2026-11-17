"""Transactional run, attempt, candidate, and skip-event persistence."""

from __future__ import annotations

import json
import math
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..database import connect_database
from .models import EmailCandidate, ProviderSpec, RunAuthorization


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _valid_cost(value: float | None) -> bool:
    return value is not None and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def create_run(
    *, run_id: str, contact_id: str, company_id: str, authorization: RunAuthorization,
    max_attempts: int, db_path: str | Path,
) -> None:
    from ..qualification import persistence as qualification_persistence

    stamp = utc_now()
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not qualification_persistence.can_discover_contacts(company_id, db_path=db_path):
            raise PermissionError("Email enrichment persistence is blocked by the contact eligibility gate.")
        connection.execute(
            """INSERT INTO email_enrichment_runs (
                   id, contact_id, company_id, authorization_ref, scope_fingerprint, status,
                   approved_limit_usd, per_call_limit_usd, max_attempts, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, 'Running', ?, ?, ?, ?, ?)""",
            (run_id, contact_id, company_id, authorization.authorization_ref,
             authorization.scope_fingerprint, authorization.approved_limit_usd,
             authorization.per_call_limit_usd, max_attempts, stamp, stamp),
        )


def record_event(
    *, run_id: str, contact_id: str, company_id: str, provider_id: str, tool_id: str,
    event_type: str, reason_code: str, input_fingerprint: str | None,
    db_path: str | Path,
) -> None:
    from ..qualification import persistence as qualification_persistence

    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not qualification_persistence.can_discover_contacts(company_id, db_path=db_path):
            raise PermissionError("Email enrichment event writes are blocked by the contact eligibility gate.")
        connection.execute(
            """INSERT INTO email_enrichment_events (
                   id, run_id, contact_id, company_id, provider_id, tool_id,
                   event_type, reason_code, input_fingerprint, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), run_id, contact_id, company_id, provider_id, tool_id,
             event_type, reason_code, input_fingerprint, utc_now()),
        )


def reserve_attempt(
    *, run_id: str, contact_id: str, company_id: str, spec: ProviderSpec,
    input_fingerprint: str, db_path: str | Path,
) -> tuple[dict[str, Any] | None, str | None]:
    from ..qualification import persistence as qualification_persistence

    cost = spec.verified_unit_price_usd
    if not spec.price_verified or not _valid_cost(cost) or not spec.enabled:
        return None, "provider_not_safely_priced_or_enabled"
    attempt_id = str(uuid.uuid4())
    stamp = utc_now()
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if not qualification_persistence.can_discover_contacts(company_id, db_path=db_path):
            raise PermissionError("Email provider attempts are blocked by the contact eligibility gate.")
        run = connection.execute("SELECT * FROM email_enrichment_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None or run["status"] != "Running":
            return None, "run_not_active"
        count = connection.execute(
            "SELECT COUNT(*) FROM email_enrichment_attempts WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        if count >= run["max_attempts"]:
            return None, "attempt_limit_reached"
        duplicate = connection.execute(
            """SELECT 1 FROM email_enrichment_attempts
               WHERE contact_id = ? AND provider_id = ? AND tool_id = ? AND input_fingerprint = ? LIMIT 1""",
            (contact_id, spec.provider_id, spec.tool_id, input_fingerprint),
        ).fetchone()
        if duplicate:
            return None, "duplicate_lookup"
        total = run["reserved_usd"] + run["actual_spend_usd"]
        if cost > run["per_call_limit_usd"] or total + cost > run["approved_limit_usd"]:
            return None, "budget_exhausted"
        attempt_no = count + 1
        connection.execute(
            """INSERT INTO email_enrichment_attempts (
                   id, run_id, contact_id, company_id, attempt_number, provider_id, tool_id,
                   input_fingerprint, attempt_status, estimated_cost_usd, started_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Reserved', ?, ?)""",
            (attempt_id, run_id, contact_id, company_id, attempt_no, spec.provider_id,
             spec.tool_id, input_fingerprint, cost, stamp),
        )
        connection.execute(
            "UPDATE email_enrichment_runs SET reserved_usd = reserved_usd + ?, updated_at = ? WHERE id = ?",
            (cost, stamp, run_id),
        )
        return {"id": attempt_id, "attempt_number": attempt_no, "estimated_cost_usd": cost}, None


def settle_attempt(
    *, attempt_id: str, status: str, response_status: str | None, error_code: str | None,
    actual_cost_usd: float | None, candidate: EmailCandidate | None,
    contact_id: str, company_id: str, db_path: str | Path,
) -> dict[str, Any]:
    """Atomically reconcile reservation and write a candidate record when present."""
    from ..qualification import persistence as qualification_persistence

    stamp = utc_now()
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        attempt = connection.execute(
            "SELECT * FROM email_enrichment_attempts WHERE id = ?", (attempt_id,)
        ).fetchone()
        if attempt is None or attempt["attempt_status"] != "Reserved":
            raise ValueError("Attempt is missing or already finalized.")
        if not qualification_persistence.can_discover_contacts(company_id, db_path=db_path):
            raise PermissionError("Candidate and attempt persistence are blocked by the contact eligibility gate.")
        run = connection.execute("SELECT * FROM email_enrichment_runs WHERE id = ?", (attempt["run_id"],)).fetchone()
        actual_known = _valid_cost(actual_cost_usd)
        actual = actual_cost_usd if actual_known else None
        if actual is not None and actual < 0:
            raise ValueError("Actual provider cost cannot be negative.")
        budget_charge = actual if actual_known else attempt["estimated_cost_usd"]
        overrun = budget_charge > run["per_call_limit_usd"] or (run["actual_spend_usd"] + budget_charge + run["reserved_usd"] - attempt["estimated_cost_usd"] > run["approved_limit_usd"])
        final_status = "Needs Review" if overrun or not actual_known else status
        final_error = "cost_unreconciled_or_over_limit" if overrun or not actual_known else error_code
        connection.execute(
            """UPDATE email_enrichment_attempts SET attempt_status = ?, response_status = ?,
                   error_code = ?, actual_cost_usd = ?, completed_at = ? WHERE id = ?""",
            (final_status, response_status, final_error, actual, stamp, attempt_id),
        )
        connection.execute(
            """UPDATE email_enrichment_runs SET reserved_usd = reserved_usd - ?,
                   actual_spend_usd = actual_spend_usd + ?, status = ?, updated_at = ? WHERE id = ?""",
            (attempt["estimated_cost_usd"] if actual_known else 0, actual or 0,
             "Needs Review" if overrun or not actual_known else "Running", stamp, attempt["run_id"]),
        )
        candidate_id = None
        if candidate is not None:
            candidate_id = str(uuid.uuid4())
            provenance = json.dumps(dict(candidate.provenance), sort_keys=True, separators=(",", ":"))
            connection.execute(
                """INSERT INTO email_enrichment_candidates (
                       id, attempt_id, contact_id, company_id, email_address, review_status,
                       provider_email_status, match_reason, provenance_json, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (candidate_id, attempt_id, contact_id, company_id, candidate.email_address,
                 candidate.review_status, candidate.provider_email_status, candidate.reason,
                 provenance, stamp),
            )
            if candidate.email_address:
                prior = connection.execute(
                    """SELECT id, email_address FROM email_enrichment_candidates
                       WHERE contact_id = ? AND company_id = ? AND id <> ?
                         AND email_address IS NOT NULL AND email_address <> ?""",
                    (contact_id, company_id, candidate_id, candidate.email_address),
                ).fetchall()
                for other in prior:
                    connection.execute(
                        "UPDATE email_enrichment_candidates SET review_status = 'Conflicting' WHERE id = ? AND review_status = 'Needs Review'",
                        (other["id"],),
                    )
                    connection.execute(
                        "UPDATE email_enrichment_candidates SET review_status = 'Conflicting' WHERE id = ? AND review_status = 'Needs Review'",
                        (candidate_id,),
                    )
                    connection.execute(
                        """INSERT INTO email_enrichment_events (
                               id, run_id, contact_id, company_id, provider_id, tool_id,
                               event_type, reason_code, input_fingerprint, created_at
                           ) VALUES (?, ?, ?, ?, ?, ?, 'Stopped', 'conflicting_provider_results', ?, ?)""",
                        (str(uuid.uuid4()), attempt["run_id"], contact_id, company_id,
                         attempt["provider_id"], attempt["tool_id"], attempt["input_fingerprint"], stamp),
                    )
        return {"attempt_id": attempt_id, "attempt_status": final_status,
                "actual_cost_usd": actual, "cost_reconciled": actual_known and not overrun,
                "candidate_id": candidate_id, "overrun": overrun}


def finish_run(run_id: str, *, status: str, db_path: str | Path) -> None:
    from ..qualification import persistence as qualification_persistence

    if status not in {"Completed", "Stopped", "Needs Review", "Failed"}:
        raise ValueError("Invalid terminal enrichment run status.")
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        run = connection.execute("SELECT reserved_usd, company_id FROM email_enrichment_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise ValueError("Enrichment run not found.")
        if not qualification_persistence.can_discover_contacts(run["company_id"], db_path=db_path):
            raise PermissionError("Enrichment run updates are blocked by the contact eligibility gate.")
        if run["reserved_usd"] > 0:
            status = "Needs Review"
        connection.execute("UPDATE email_enrichment_runs SET status = ?, updated_at = ? WHERE id = ?",
                           (status, utc_now(), run_id))


def read_run(run_id: str, *, db_path: str | Path) -> dict[str, Any]:
    with connect_database(db_path) as connection:
        run = connection.execute("SELECT * FROM email_enrichment_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise ValueError("Enrichment run not found.")
        attempts = [dict(row) for row in connection.execute(
            "SELECT * FROM email_enrichment_attempts WHERE run_id = ? ORDER BY attempt_number", (run_id,)
        )]
        candidates = [dict(row) for row in connection.execute(
            """SELECT c.* FROM email_enrichment_candidates c
               JOIN email_enrichment_attempts a ON a.id = c.attempt_id
               WHERE a.run_id = ? ORDER BY c.created_at""", (run_id,)
        )]
        events = [dict(row) for row in connection.execute(
            "SELECT * FROM email_enrichment_events WHERE run_id = ? ORDER BY created_at", (run_id,)
        )]
    return {"run": dict(run), "attempts": attempts, "candidates": candidates, "events": events}
