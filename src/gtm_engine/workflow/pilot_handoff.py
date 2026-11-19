"""Durable, company-scoped manual handoff for fictional offline dispatch."""

from __future__ import annotations

import hashlib
import json
import secrets
from contextlib import contextmanager
from pathlib import Path

from ..contacts.persistence import _persist_contact_candidate
from ..contacts.providers import FixturePeopleProvider
from ..contacts.service import _discover_company
from ..contacts.validation import validate_request
from ..evidence_capture import _connection
from ..qualification.pilot_review import PilotReviewService, _now, _text
from ..qualification.review import _canonical, _fingerprint, _new_id
from ..repository import _normalize_website
from .persistence import WorkflowPersistenceError


def _row(connection, handoff_id):
    result = connection.execute("SELECT * FROM pilot_handoffs WHERE id=?", (handoff_id,)).fetchone()
    if result is None:
        raise WorkflowPersistenceError("handoff_not_found", "The pilot handoff does not exist.")
    return result


def _company(connection, company_id):
    row = connection.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
    return dict(row) if row is not None else None


def _summary(connection, row):
    data = dict(row)
    del data["claim_token_hash"]
    result = data.pop("result_json")
    data["result"] = json.loads(result) if result is not None else None
    data["contact_ids"] = [item[0] for item in connection.execute(
        "SELECT contact_id FROM pilot_handoff_contacts WHERE handoff_id=? ORDER BY contact_id", (row["id"],)
    )]
    return data


def _claim_digest(token):
    if not isinstance(token, str) or not token:
        raise WorkflowPersistenceError("invalid_handoff_claim", "A current handoff claim is required.")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _owned(connection, handoff_id, token, *states):
    row = _row(connection, handoff_id)
    digest = _claim_digest(token)
    if row["status"] not in states or not secrets.compare_digest(row["claim_token_hash"] or "", digest):
        raise WorkflowPersistenceError("invalid_handoff_claim", "The claim is invalid, already used, or requires reconciliation.")
    return row


class PilotHandoffService:
    """The installed service has no dispatch adapter or production review authority."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._review = PilotReviewService(db_path)
        self._provider: FixturePeopleProvider | None = None

    @contextmanager
    def _write(self):
        if type(self._provider) is not FixturePeopleProvider:
            raise WorkflowPersistenceError("pilot_dispatch_disabled", "The offline fixture handoff is disabled.")
        with _connection(self.db_path, write=True, minimum_schema=11) as connection:
            connection.create_function("pilot_handoff_writer", 0, lambda: 1)
            yield connection

    def _binding(self, connection, workflow_id, company_id, approval_id):
        current = self._review._current_approval(connection, company_id, approval_id)
        if current is None:
            return None
        event, packet = current
        if not packet["workflow"] or packet["workflow"]["id"] != workflow_id:
            return None
        company = _company(connection, company_id)
        try:
            _, domain = _normalize_website(company["company_website"])
        except ValueError:
            return None
        if domain != company["normalized_domain"]:
            return None
        return _fingerprint({
            "approval": event["id"], "request": event["request_id"], "company": company_id,
            "company_domain": domain,
            "reviewer_acknowledgement": [event["issuer"], event["grant_id"], event["command_fingerprint"]],
            "verification": event["evidence_verification_ref"], "projects": packet["qualifying_project_ids"],
            "evidence": packet["scopes"], "rules": packet["rules_fingerprint"], "workflow": packet["workflow"],
        })

    def _still_authorized(self, connection, row):
        return self._binding(connection, row["workflow_run_id"], row["company_id"], row["approval_id"]) == row["binding_fingerprint"]

    def create(self, workflow_id: str, company_id: str, *, approval_id: str, idempotency_key: str) -> dict:
        key = _text(idempotency_key, "handoff idempotency key")
        with self._write() as connection:
            fingerprint = self._binding(connection, workflow_id, company_id, approval_id)
            if fingerprint is None:
                raise WorkflowPersistenceError("handoff_approval_denied", "A current workflow-scoped approval is required.")
            existing = connection.execute(
                "SELECT * FROM pilot_handoffs WHERE workflow_run_id=? AND company_id=?", (workflow_id, company_id),
            ).fetchone()
            if existing is not None:
                if (existing["idempotency_key"], existing["approval_id"], existing["binding_fingerprint"]) != (
                    key, approval_id, fingerprint,
                ):
                    raise WorkflowPersistenceError("handoff_conflict", "This workflow and company already have a handoff.")
                return _summary(connection, existing)
            handoff_id = _new_id()
            connection.execute(
                """INSERT INTO pilot_handoffs
                   (id, workflow_run_id, company_id, approval_id, idempotency_key, binding_fingerprint, created_at, status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'Authorized')""",
                (handoff_id, workflow_id, company_id, approval_id, key, fingerprint, _now()),
            )
            return _summary(connection, _row(connection, handoff_id))

    def get(self, handoff_id: str) -> dict:
        with _connection(self.db_path, minimum_schema=11) as connection:
            return _summary(connection, _row(connection, handoff_id))

    def _hold(self, connection, row, state, reason):
        connection.execute("UPDATE pilot_handoffs SET status=?, reason=? WHERE id=?", (state, reason, row["id"]))
        return _summary(connection, _row(connection, row["id"]))

    def claim(self, handoff_id: str, *, claimant: str) -> dict:
        claimant = _text(claimant, "claimant label")
        with self._write() as connection:
            row = _row(connection, handoff_id)
            if row["status"] != "Authorized":
                raise WorkflowPersistenceError("handoff_not_claimable", "This handoff cannot be claimed or replayed.")
            if not self._still_authorized(connection, row):
                return self._hold(connection, row, "Revoked", "approval_or_workflow_no_longer_current")
            if connection.execute(
                """SELECT 1 FROM pilot_handoffs
                   WHERE company_id=? AND status IN ('Claimed','Dispatching','Requires Reconciliation')""",
                (row["company_id"],),
            ).fetchone():
                return self._hold(connection, row, "Blocked", "another_company_handoff_is_unsettled")
            token = secrets.token_urlsafe(32)
            connection.execute(
                """UPDATE pilot_handoffs
                   SET status='Claimed', attempt_count=1, claimant=?, claim_token_hash=?, claimed_at=? WHERE id=?""",
                (claimant, _claim_digest(token), _now(), handoff_id),
            )
            return {**_summary(connection, _row(connection, handoff_id)), "claim_token": token}

    def dispatch(self, handoff_id: str, *, claim_token: str, evidence_by_profile: dict) -> dict:
        """Run a fixture through the real discovery and contact validation services once."""
        with self._write() as connection:
            row = _owned(connection, handoff_id, claim_token, "Claimed", "Completed")
            if row["status"] == "Completed":
                if not self._still_authorized(connection, row):
                    raise WorkflowPersistenceError("handoff_approval_denied", "The completed handoff is no longer authorized.")
                return _summary(connection, row)
            if not self._still_authorized(connection, row):
                return self._hold(connection, row, "Revoked", "approval_or_workflow_no_longer_current")
            connection.execute(
                "UPDATE pilot_handoffs SET status='Dispatching', dispatch_started_at=? WHERE id=?", (_now(), handoff_id),
            )
        try:
            with self._write() as connection:
                row = _owned(connection, handoff_id, claim_token, "Dispatching")
                if not self._still_authorized(connection, row):
                    return self._hold(connection, row, "Requires Reconciliation", "authorization_lost_before_fixture_dispatch")
                company = _company(connection, row["company_id"])
                request = validate_request({"company_id": row["company_id"]})
                result = _discover_company(connection, request, company, self._provider, evidence_by_profile)
            return self._persist(handoff_id, claim_token, result)
        except Exception:
            with self._write() as connection:
                row = _row(connection, handoff_id)
                if row["status"] == "Dispatching":
                    self._hold(connection, row, "Requires Reconciliation", "dispatch_or_persistence_interrupted")
            raise

    def _persist(self, handoff_id, token, result):
        with self._write() as connection:
            row = _owned(connection, handoff_id, token, "Dispatching")
            if not self._still_authorized(connection, row):
                return self._hold(connection, row, "Requires Reconciliation", "authorization_lost_before_persistence")
            if (result["company_id"] != row["company_id"] or result["status"] != "completed"
                    or result["provider_invoked"] is not True):
                return self._hold(connection, row, "Requires Reconciliation", "fixture_did_not_complete_for_expected_company")
            company = _company(connection, row["company_id"])
            for candidate in result["candidates"]:
                saved = _persist_contact_candidate(connection, candidate, company)
                connection.execute(
                    "INSERT INTO pilot_handoff_contacts (handoff_id, contact_id, company_id) VALUES (?, ?, ?)",
                    (handoff_id, saved["contact"]["id"], row["company_id"]),
                )
            receipt = {
                "service": "offline_decision_maker_discovery", "synthetic": True,
                "saved_contacts": len(result["candidates"]), "review_items": len(result["review_items"]),
                "rejected": len(result["rejected"]), "duplicates": len(result["duplicates"]),
            }
            connection.execute(
                "UPDATE pilot_handoffs SET status='Completed', completed_at=?, result_json=? WHERE id=?",
                (_now(), _canonical(receipt), handoff_id),
            )
            summary = _summary(connection, _row(connection, handoff_id))
            if not self._still_authorized(connection, row):
                # Roll back the contact, evidence and checkpoint writes together.
                raise WorkflowPersistenceError("handoff_authorization_lost", "Authorization changed during result persistence.")
            return summary

    def recover(self, handoff_id: str) -> dict:
        """Revalidate and quarantine unfinished claims. Recovery never dispatches."""
        with self._write() as connection:
            row = _row(connection, handoff_id)
            current = self._still_authorized(connection, row)
            if row["status"] in ("Claimed", "Dispatching"):
                reason = "interrupted_claim_or_dispatch" if current else "interrupted_and_authorization_lost"
                return self._hold(connection, row, "Requires Reconciliation", reason)
            if row["status"] == "Authorized" and not current:
                return self._hold(connection, row, "Revoked", "approval_or_workflow_no_longer_current")
            return _summary(connection, row)
