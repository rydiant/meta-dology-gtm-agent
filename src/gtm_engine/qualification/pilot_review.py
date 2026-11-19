"""Offline pilot review ledger with a closed production authority boundary."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from ..evidence_capture import _CAPTURES, _connection, _read_revision, StaleEvidenceError
from ..research.validation import contains_sensitive_data, valid_utc_timestamp
from .authentication import ReviewerRole
from .pilot_review_auth import DenyAllPilotReviewAuthority, PilotReviewAuthority, ReviewerGrant
from .pilot_review_binding import build_packet
from .review import ReviewAuthorizationDenied, StaleReviewRequest, _canonical, _fingerprint, _new_id
from .rules import load_rules


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _time(value: str) -> str:
    if not valid_utc_timestamp(value):
        raise ValueError("A UTC timestamp is required.")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _text(value, field, limit=200):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 for char in value) or contains_sensitive_data(value)):
        raise ValueError(f"Invalid {field}.")
    return value.strip()


def _request(connection, request_id):
    row = connection.execute("SELECT * FROM pilot_review_requests WHERE id=?", (request_id,)).fetchone()
    if row is None:
        raise ValueError("Pilot review request was not found.")
    row = dict(row)
    packet = json.loads(row.pop("packet_json"))
    if (_fingerprint(packet) != row["packet_fingerprint"] or not isinstance(packet, dict)
            or packet.get("company_id") != row["company_id"]
            or (packet.get("workflow") or {}).get("id") != row["workflow_run_id"]):
        raise StaleReviewRequest("The stored pilot review packet is invalid.")
    return {**row, "packet": packet}


def _latest(connection, company_id):
    return connection.execute(
        "SELECT * FROM pilot_review_events WHERE company_id=? ORDER BY revision DESC LIMIT 1",
        (company_id,),
    ).fetchone()


def _command(request, decision, reason, *, revokes_id=None, verification_ref=None):
    return _fingerprint({
        "version": 2, "request": request["id"], "company": request["company_id"],
        "packet": request["packet_fingerprint"], "prior_revision": request["prior_revision"],
        "decision": decision, "reason": reason, "revokes_id": revokes_id,
        "evidence_verification_ref": verification_ref,
    })


def _decision_fields(decision, reason):
    if decision not in ("Approved", "Rejected", "Needs Review"):
        raise ValueError("Unsupported pilot review decision.")
    return _text(reason, "decision reason", 2000)


class PilotReviewService:
    """Review one company at a time. Public calls convey no identity or source trust."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._authority: PilotReviewAuthority = DenyAllPilotReviewAuthority()

    def submit(self, company_id: str, *, project_ids: list[str] | tuple[str, ...], request_key: str,
               workflow_id: str | None = None) -> dict:
        company_id = _text(company_id, "company ID")
        if not isinstance(project_ids, (list, tuple)) or not project_ids:
            raise ValueError("At least one explicit project ID is required.")
        project_ids = sorted(_text(project, "project ID") for project in project_ids)
        if len(set(project_ids)) != len(project_ids):
            raise ValueError("Project IDs must be unique.")
        key = _text(request_key, "request key")
        workflow_id = _text(workflow_id, "workflow ID") if workflow_id is not None else None
        with _connection(self.db_path, write=True, minimum_schema=10) as connection:
            packet = build_packet(connection, company_id, project_ids, workflow_id, load_rules())
            digest = _fingerprint(packet)
            existing = connection.execute(
                "SELECT id, packet_fingerprint FROM pilot_review_requests WHERE company_id=? AND request_key=?",
                (company_id, key),
            ).fetchone()
            if existing:
                if existing["packet_fingerprint"] != digest:
                    raise StaleReviewRequest("The request key already belongs to another packet.")
                return _request(connection, existing["id"])
            latest = _latest(connection, company_id)
            request_id = _new_id()
            connection.execute(
                """INSERT INTO pilot_review_requests
                   (id, company_id, workflow_run_id, request_key, prior_revision, packet_json, packet_fingerprint, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (request_id, company_id, workflow_id, key, latest["revision"] if latest else 0,
                 _canonical(packet), digest, _now()),
            )
            return _request(connection, request_id)

    def get_request(self, request_id: str) -> dict:
        with _connection(self.db_path, minimum_schema=10) as connection:
            request = _request(connection, request_id)
            latest = _latest(connection, request["company_id"])
            event = connection.execute(
                "SELECT * FROM pilot_review_events WHERE request_id=? ORDER BY revision DESC LIMIT 1", (request_id,)
            ).fetchone()
            if event:
                status = event["decision"] if event["id"] == latest["id"] else "Superseded"
            else:
                status = "Pending Review" if request["prior_revision"] == (latest["revision"] if latest else 0) else "Superseded"
            ids = [item["id"] for scope in request["packet"]["scopes"] for item in scope["revisions"]]
            evidence = [_read_revision(row) for row in connection.execute(
                _CAPTURES + " WHERE evidence_id IN (SELECT value FROM json_each(?)) ORDER BY evidence_id",
                (_canonical(ids),),
            )]
            try:
                self._current_packet(connection, request)
                current = True
            except StaleReviewRequest:
                current = False
            return {**request, "status": status, "packet_current": current, "evidence": evidence,
                    "decision": dict(event) if event else None}

    def decision_challenge(self, request_id: str, *, decision: str, reason: str) -> str:
        """Return the exact command digest for the trusted application's acknowledgement."""
        reason = _decision_fields(decision, reason)
        with _connection(self.db_path, minimum_schema=10) as connection:
            request = _request(connection, request_id)
            verification_ref = self._verification_ref(request["packet"]) if decision == "Approved" else None
            return _command(request, decision, reason, verification_ref=verification_ref)

    def revocation_challenge(self, approval_id: str, *, reason: str) -> str:
        reason = _text(reason, "revocation reason", 2000)
        with _connection(self.db_path, minimum_schema=10) as connection:
            approval = _approval(connection, approval_id)
            return _command(_request(connection, approval["request_id"]), "Revoked", reason, revokes_id=approval_id)

    def _valid_grant(self, grant, digest, timestamp, *, revoke=False):
        if not isinstance(grant, ReviewerGrant) or not isinstance(grant.role, ReviewerRole):
            return False
        allowed = {ReviewerRole.ADMIN} if revoke else {ReviewerRole.REVIEWER, ReviewerRole.ADMIN}
        try:
            fields = (grant.issuer, grant.audience, grant.subject, grant.grant_id)
            if any(_text(value, "provider identity reference") != value for value in fields):
                return False
            if _time(grant.valid_from) != grant.valid_from or _time(grant.valid_until) != grant.valid_until:
                return False
            current = grant.valid_from <= timestamp < grant.valid_until
        except ValueError:
            return False
        return (current and grant.role in allowed and grant.issuer == self._authority.issuer
                and grant.audience == self._authority.audience
                and self._authority.grant_is_current(grant, command_fingerprint=digest) is True)

    def _authorize(self, digest, timestamp, *, revoke=False):
        grant = self._authority.authorize(command_fingerprint=digest)
        if not self._valid_grant(grant, digest, timestamp, revoke=revoke):
            raise ReviewAuthorizationDenied("A current authenticated acknowledgement of this exact command is required.")
        return grant

    def _current_packet(self, connection, request):
        try:
            packet = build_packet(connection, request["company_id"], request["packet"]["project_ids"],
                                  request["workflow_run_id"], load_rules())
        except (ValueError, KeyError, StaleEvidenceError) as error:
            raise StaleReviewRequest("The review scope, evidence, or rules are unavailable.") from error
        if _fingerprint(packet) != request["packet_fingerprint"]:
            raise StaleReviewRequest("The review scope, evidence, workflow, or rules changed.")
        return packet

    def _verification_ref(self, packet):
        if packet["proposed_outcome"] != "Qualified" or not packet["qualifying_project_ids"]:
            return None
        reference = self._authority.current_verification_ref(evidence_fingerprint=packet["evidence_fingerprint"])
        try:
            return reference if _text(reference, "evidence verification reference") == reference else None
        except ValueError:
            return None

    def _append(self, connection, request, revision, decision, reason, grant, digest, *,
                revokes_id=None, verification_ref=None):
        if connection.execute(
            "SELECT 1 FROM pilot_review_events WHERE issuer=? AND grant_id=?", (grant.issuer, grant.grant_id)
        ).fetchone():
            raise ReviewAuthorizationDenied("The acknowledgement was already used.")
        timestamp = _now()
        if not self._valid_grant(grant, digest, timestamp, revoke=revokes_id is not None):
            raise ReviewAuthorizationDenied("Reviewer permission changed before recording the decision.")
        if decision == "Approved" and (
            verification_ref is None or verification_ref != self._verification_ref(request["packet"])
        ):
            raise ReviewAuthorizationDenied("Approval requires the acknowledged independent verification record.")
        event_id = _new_id()
        connection.execute(
            """INSERT INTO pilot_review_events
               (id, request_id, company_id, revision, decision, reason, decided_at, issuer, subject,
                reviewer_role, audience, grant_id, valid_from, valid_until, command_fingerprint,
                evidence_verification_ref, revokes_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (event_id, request["id"], request["company_id"], revision, decision, reason, timestamp,
             grant.issuer, grant.subject, grant.role.value, grant.audience, grant.grant_id,
             _time(grant.valid_from), _time(grant.valid_until), digest, verification_ref, revokes_id),
        )
        return dict(connection.execute("SELECT * FROM pilot_review_events WHERE id=?", (event_id,)).fetchone())

    def decide(self, request_id: str, *, decision: str, reason: str) -> dict:
        reason = _decision_fields(decision, reason)
        with _connection(self.db_path, write=True, minimum_schema=10) as connection:
            request = _request(connection, request_id)
            reference = self._verification_ref(request["packet"]) if decision == "Approved" else None
            digest = _command(request, decision, reason, verification_ref=reference)
            grant = self._authorize(digest, _now())
            latest = _latest(connection, request["company_id"])
            prior = latest["revision"] if latest else 0
            if request["prior_revision"] != prior:
                raise StaleReviewRequest("The review was already decided or superseded.")
            self._current_packet(connection, request)
            return self._append(connection, request, prior + 1, decision, reason, grant, digest,
                                verification_ref=reference)

    def revoke(self, approval_id: str, *, reason: str) -> dict:
        reason = _text(reason, "revocation reason", 2000)
        with _connection(self.db_path, write=True, minimum_schema=10) as connection:
            approval = _approval(connection, approval_id)
            request = _request(connection, approval["request_id"])
            digest = _command(request, "Revoked", reason, revokes_id=approval_id)
            grant = self._authorize(digest, _now(), revoke=True)
            latest = _latest(connection, approval["company_id"])
            if latest["id"] != approval_id:
                raise StaleReviewRequest("The approval is no longer current.")
            return self._append(connection, request, approval["revision"] + 1, "Revoked", reason,
                                grant, digest, revokes_id=approval_id)

    def has_current_approval(self, company_id: str, *, approval_id: str) -> bool:
        """Readiness check for this review only. It conveys no downstream authorization."""
        with _connection(self.db_path, minimum_schema=10) as connection:
            return self._current_approval(connection, company_id, approval_id) is not None

    def _current_approval(self, connection, company_id, approval_id):
        """Revalidate inside the caller’s existing database snapshot or writer transaction."""
        event = _latest(connection, company_id)
        if event is None or event["decision"] != "Approved" or event["id"] != approval_id:
            return None
        try:
            request = _request(connection, event["request_id"])
            packet = self._current_packet(connection, request)
            reference = event["evidence_verification_ref"]
            digest = _command(request, "Approved", event["reason"], verification_ref=reference)
            grant = ReviewerGrant(event["issuer"], event["subject"], event["audience"],
                                  ReviewerRole(event["reviewer_role"]), event["grant_id"],
                                  event["valid_from"], event["valid_until"])
            if not _time(grant.valid_from) <= _time(event["decided_at"]) < _time(grant.valid_until):
                return None
        except (ValueError, StaleReviewRequest):
            return None
        if (event["revision"] == request["prior_revision"] + 1
                and event["command_fingerprint"] == digest and self._valid_grant(grant, digest, _now())
                and reference is not None and reference == self._verification_ref(packet)):
            return dict(event), packet
        return None


def _approval(connection, approval_id):
    row = connection.execute(
        "SELECT * FROM pilot_review_events WHERE id=? AND decision='Approved'", (approval_id,)
    ).fetchone()
    if row is None:
        raise ValueError("Pilot approval was not found.")
    return row
