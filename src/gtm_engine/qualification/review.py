"""Authenticated qualification review and append-only decision history."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..database import connect_database
from .authentication import AuthenticatedReviewer, DenyAllReviewerAuthenticator, ReviewerAuthenticator, ReviewerRole
from .engine import evaluate_qualification, input_fingerprint, rules_fingerprint
from .rules import DEFAULT_RULES_PATH, load_rules


class ReviewAuthorizationDenied(PermissionError):
    """No trusted authenticated reviewer was authorized for this operation."""


class StaleReviewRequest(RuntimeError):
    """The review request no longer matches current rules or saved evidence."""


def _pilot_managed(connection, company_id: str) -> bool:
    if connection.execute("PRAGMA user_version").fetchone()[0] < 10:
        return False
    return connection.execute(
        "SELECT 1 FROM pilot_review_requests WHERE company_id=? LIMIT 1", (company_id,)
    ).fetchone() is not None


def _utc_now() -> str:
    current = datetime.now(timezone.utc)
    return current.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _authorization_fingerprint(evidence_fingerprint: str, rules_fingerprint_value: str) -> str:
    """Bind acknowledgement to both reviewed source data and the exact rules."""
    return _fingerprint({"evidence_fingerprint": evidence_fingerprint,
                         "rules_fingerprint": rules_fingerprint_value})


def _new_id() -> str:
    return str(uuid.uuid4())


def _snapshot(connection, company_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    row = connection.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    if row is None:
        raise ValueError("Company not found.")
    company = dict(row)
    projects = [dict(item) for item in connection.execute(
        "SELECT * FROM projects WHERE company_id = ? ORDER BY id", (company_id,)
    )]
    evidence = [dict(item) for item in connection.execute(
        "SELECT * FROM source_evidence WHERE company_id = ? ORDER BY id", (company_id,)
    )]
    return company, projects, evidence


def _reviewer(authenticator: ReviewerAuthenticator, operation: str, request_id: str,
              snapshot_fingerprint: str) -> AuthenticatedReviewer:
    principal = authenticator.authorize(operation=operation, resource_id=request_id,
                                        snapshot_fingerprint=snapshot_fingerprint)
    if not isinstance(principal, AuthenticatedReviewer) or not isinstance(principal.subject_ref, str) or not principal.subject_ref.strip():
        raise ReviewAuthorizationDenied("A trusted authenticated reviewer is required for this operation.")
    if any(not isinstance(role, ReviewerRole) for role in principal.roles):
        raise ReviewAuthorizationDenied("Reviewer roles must come from the trusted identity adapter.")
    permitted = ({ReviewerRole.ADMIN} if operation == "invalidate_qualification"
                 else {ReviewerRole.REVIEWER, ReviewerRole.ADMIN})
    if not principal.roles.intersection(permitted):
        raise ReviewAuthorizationDenied("The authenticated identity lacks permission for this review operation.")
    return principal


class QualificationReviewService:
    """Review requests are durable proposals; decisions require trusted auth.

    Decision operations use a hard-wired deny-all authenticator. A future trusted
    application integration must deliberately replace this boundary in reviewed
    server code; request data cannot supply an authenticator or identity. Tests
    may replace the private boundary only on temporary synthetic databases.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        rules_path: str | Path = DEFAULT_RULES_PATH,
    ) -> None:
        self.db_path = Path(db_path)
        self._authenticator: ReviewerAuthenticator = DenyAllReviewerAuthenticator()
        self._rules_path = Path(rules_path)

    def _authorized_reviewer(self, operation: str, resource_id: str) -> AuthenticatedReviewer:
        with connect_database(self.db_path) as connection:
            if operation == "invalidate_qualification":
                row = connection.execute(
                    "SELECT d.id AS resource_id, d.evidence_fingerprint, d.rules_fingerprint FROM qualification_active_decisions a JOIN qualification_decisions d ON d.id = a.decision_id WHERE a.company_id = ?",
                    (resource_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT evidence_fingerprint, rules_fingerprint FROM qualification_review_requests WHERE id = ?",
                    (resource_id,),
                ).fetchone()
        if row is None:
            raise ValueError("Review request or active decision not found.")
        return _reviewer(self._authenticator, operation, row["resource_id"] if "resource_id" in row.keys() else resource_id,
                         _authorization_fingerprint(row["evidence_fingerprint"], row["rules_fingerprint"]))

    def submit_review_request(
        self,
        company_id: str,
        reviewed_facts: Iterable[dict[str, Any]],
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Create an untrusted proposal from saved facts/evidence; never approve it."""
        if not isinstance(company_id, str) or not company_id.strip():
            raise ValueError("company_id is required.")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 200:
            raise ValueError("A non-empty idempotency_key of at most 200 characters is required.")
        facts = list(reviewed_facts)
        if any(not isinstance(item, dict) for item in facts):
            raise ValueError("reviewed_facts must contain object records.")
        try:
            facts_json = _canonical(facts)
        except (TypeError, ValueError) as error:
            raise ValueError("reviewed_facts must be finite JSON data.") from error
        rules = load_rules(self._rules_path)
        rule_hash = rules_fingerprint(rules)
        fact_hash = _fingerprint(facts)
        timestamp = _utc_now()
        with connect_database(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            company, projects, evidence = _snapshot(connection, company_id)
            assessment = evaluate_qualification(company, projects, evidence, facts, rules=rules, evaluated_at=timestamp)
            evidence_hash = input_fingerprint(company, projects, evidence)
            project_ids = sorted(item["id"] for item in projects)
            # Persist the complete bounded company evidence snapshot so the
            # reviewer packet exposes cited evidence and potentially conflicting sources.
            evidence_ids = sorted(item["id"] for item in evidence)
            existing = connection.execute(
                "SELECT * FROM qualification_review_requests WHERE company_id = ? AND idempotency_key = ?",
                (company_id, idempotency_key.strip()),
            ).fetchone()
            if existing is not None:
                if (existing["facts_fingerprint"] != fact_hash or existing["evidence_fingerprint"] != evidence_hash
                        or existing["rules_fingerprint"] != rule_hash):
                    raise ValueError("Idempotency key was already used for a different proposal snapshot.")
                return dict(existing)
            request_id = _new_id()
            snapshot = {key: company.get(key) for key in (
                "id", "company_name", "company_website", "company_location", "business_classification"
            )}
            connection.execute(
                """INSERT INTO qualification_review_requests (
                       id, company_id, idempotency_key, review_status, proposed_status,
                       proposed_facts_json, proposed_assessment_json, facts_fingerprint,
                       rules_version, rules_fingerprint, evidence_fingerprint,
                       project_ids_json, evidence_ids_json, company_snapshot_json, created_at, updated_at
                   ) VALUES (?, ?, ?, 'Pending Review', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (request_id, company_id, idempotency_key.strip(), assessment["provisional_rule_outcome"],
                 facts_json, _canonical(assessment), fact_hash, rules["rules_version"], rule_hash,
                 evidence_hash, _canonical(project_ids), _canonical(evidence_ids), _canonical(snapshot), timestamp, timestamp),
            )
            _insert_review_event(connection, request_id, company_id, "Proposed", None,
                                 {"proposed_status": assessment["provisional_rule_outcome"]}, timestamp)
            _insert_review_event(connection, request_id, company_id, "Pending Review", None,
                                 {"requires_human_evidence_review": True}, timestamp)
            return dict(connection.execute(
                "SELECT * FROM qualification_review_requests WHERE id = ?", (request_id,)
            ).fetchone())

    def get_review_packet(self, request_id: str) -> dict[str, Any]:
        """Return assessment rationale and original source records for reviewer UI."""
        with connect_database(self.db_path) as connection:
            request = connection.execute("SELECT * FROM qualification_review_requests WHERE id = ?", (request_id,)).fetchone()
            if request is None:
                raise ValueError("Review request not found.")
            company, current_projects, current_evidence = _snapshot(connection, request["company_id"])
            current_fingerprint = input_fingerprint(company, current_projects, current_evidence)
            evidence_ids = json.loads(request["evidence_ids_json"])
            project_ids = json.loads(request["project_ids_json"])
            evidence = _rows_for_ids(connection, "source_evidence", evidence_ids)
            projects = _rows_for_ids(connection, "projects", project_ids)
            events = [dict(row) for row in connection.execute(
                "SELECT * FROM qualification_review_events WHERE request_id = ? ORDER BY created_at, rowid", (request_id,)
            )]
        current_rules = load_rules(self._rules_path)
        return {
            "request": dict(request),
            "assessment": json.loads(request["proposed_assessment_json"]),
            "projects": projects,
            "source_evidence": evidence,
            "events": events,
            "reviewer_must_inspect_sources": True,
            "snapshot_matches_current_records": current_fingerprint == request["evidence_fingerprint"],
            "rules_match_current": (current_rules["rules_version"] == request["rules_version"]
                                    and rules_fingerprint(current_rules) == request["rules_fingerprint"]),
            "authorization_fingerprint": _authorization_fingerprint(
                request["evidence_fingerprint"], request["rules_fingerprint"]),
        }

    def list_pending_review_packets(self) -> list[dict[str, Any]]:
        """Return read-only packets for the offline review report."""
        with connect_database(self.db_path) as connection:
            ids = [row[0] for row in connection.execute(
                "SELECT id FROM qualification_review_requests WHERE review_status = 'Pending Review' ORDER BY created_at, id"
            )]
        return [self.get_review_packet(request_id) for request_id in ids]

    def decision_history(self, company_id: str) -> list[dict[str, Any]]:
        """Read append-only decision events for audit; never infer eligibility from this alone."""
        with connect_database(self.db_path) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM qualification_decisions WHERE company_id = ? ORDER BY decided_at, rowid",
                (company_id,),
            )]

    def get_active_decision_packet(self, company_id: str) -> dict[str, Any]:
        """Return the active decision and its original reviewed packet for invalidation."""
        with connect_database(self.db_path) as connection:
            decision = connection.execute(
                "SELECT d.* FROM qualification_active_decisions a JOIN qualification_decisions d ON d.id = a.decision_id WHERE a.company_id = ?",
                (company_id,),
            ).fetchone()
            if decision is None:
                raise ValueError("No active Qualified decision exists for this company.")
            request = connection.execute("SELECT * FROM qualification_review_requests WHERE id = ?", (decision["request_id"],)).fetchone()
        packet = self.get_review_packet(request["id"])
        return {"decision": dict(decision), "review_packet": packet,
                "snapshot_fingerprint": _authorization_fingerprint(
                    decision["evidence_fingerprint"], decision["rules_fingerprint"])}

    def approve(self, request_id: str) -> dict[str, Any]:
        reviewer = self._authorized_reviewer("approve_qualification", request_id)
        timestamp = _utc_now()
        with connect_database(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            request = _get_pending_request(connection, request_id)
            if _pilot_managed(connection, request["company_id"]):
                raise ReviewAuthorizationDenied("Pilot-managed companies require evidence-bound pilot review.")
            company, projects, evidence = _snapshot(connection, request["company_id"])
            rules = load_rules(self._rules_path)
            facts = json.loads(request["proposed_facts_json"])
            current_evidence_hash = input_fingerprint(company, projects, evidence)
            if (current_evidence_hash != request["evidence_fingerprint"]
                    or rules["rules_version"] != request["rules_version"]
                    or rules_fingerprint(rules) != request["rules_fingerprint"]
                    or _fingerprint(facts) != request["facts_fingerprint"]):
                raise StaleReviewRequest("Rules, company/project/evidence data, or proposed facts changed after review submission.")
            assessment = evaluate_qualification(company, projects, evidence, facts, rules=rules, evaluated_at=timestamp)
            outcome = assessment["provisional_rule_outcome"]
            if outcome == "Needs Review":
                raise ValueError("A Needs Review proposal cannot be approved; request more evidence or reject it.")
            qualifying = assessment["qualifying_project_ids"]
            if outcome == "Qualified" and not qualifying:
                raise ValueError("Approval requires at least one independently qualifying project in the reviewed proposal.")
            active = connection.execute(
                "SELECT decision_id FROM qualification_active_decisions WHERE company_id = ?",
                (request["company_id"],),
            ).fetchone()
            prior_id = active["decision_id"] if active else None
            if prior_id:
                prior = connection.execute("SELECT * FROM qualification_decisions WHERE id = ?", (prior_id,)).fetchone()
                _insert_decision_event(
                    connection, prior, event_type="Superseded", final_status=None,
                    reviewer_ref=reviewer.subject_ref, timestamp=timestamp,
                    reasons={"superseded_by_review_request_id": request_id}, prior_decision_id=prior_id,
                )
                connection.execute("DELETE FROM qualification_active_decisions WHERE company_id = ?", (request["company_id"],))
                connection.execute(
                    "UPDATE qualification_review_requests SET review_status = 'Superseded', updated_at = ? WHERE id = ?",
                    (timestamp, prior["request_id"]),
                )
                _insert_review_event(connection, prior["request_id"], prior["company_id"], "Superseded",
                                     reviewer.subject_ref, {"superseded_by_request_id": request_id}, timestamp)
            decision_id = _new_id()
            evidence_ids = json.loads(request["evidence_ids_json"])
            project_ids = qualifying if outcome == "Qualified" else json.loads(request["project_ids_json"])
            connection.execute(
                """INSERT INTO qualification_decisions (
                       id, request_id, company_id, event_type, final_status, reviewer_identity_ref,
                       decided_at, rules_version, rules_fingerprint, evidence_fingerprint,
                       project_ids_json, evidence_ids_json, decision_reasons_json, prior_decision_id
                   ) VALUES (?, ?, ?, 'Approved', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (decision_id, request_id, request["company_id"], outcome, reviewer.subject_ref,
                 timestamp, rules["rules_version"], request["rules_fingerprint"], current_evidence_hash,
                 _canonical(project_ids), _canonical(evidence_ids), _canonical({
                     "provisional_rule_outcome": outcome,
                     "rule_results": assessment["rule_results"],
                     "missing_information": assessment["missing_information"],
                     "conflicting_information": assessment["conflicting_information"],
                 }), prior_id),
            )
            connection.execute(
                "UPDATE qualification_review_requests SET review_status = 'Approved', updated_at = ? WHERE id = ?",
                (timestamp, request_id),
            )
            _insert_review_event(connection, request_id, request["company_id"], "Approved",
                                 reviewer.subject_ref, {"decision_id": decision_id, "final_status": outcome}, timestamp)
            if outcome == "Qualified":
                connection.execute(
                    "INSERT INTO qualification_active_decisions(company_id, decision_id, activated_at) VALUES (?, ?, ?)",
                    (request["company_id"], decision_id, timestamp),
                )
            connection.execute(
                "UPDATE companies SET qualification_status = ?, qualification_reason = ?, updated_at = ? WHERE id = ?",
                (outcome, f"Finalized through qualification decision {decision_id}; see append-only decision history.", timestamp, request["company_id"]),
            )
            return dict(connection.execute("SELECT * FROM qualification_decisions WHERE id = ?", (decision_id,)).fetchone())

    def reject(self, request_id: str, *, reason: str) -> dict[str, Any]:
        reviewer = self._authorized_reviewer("reject_qualification", request_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A reviewer rejection reason is required.")
        timestamp = _utc_now()
        with connect_database(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            request = _get_pending_request(connection, request_id)
            decision = _append_review_decision(connection, request, "Rejected", reviewer.subject_ref,
                                               timestamp, {"reviewer_reason": reason.strip()})
            connection.execute("UPDATE qualification_review_requests SET review_status = 'Rejected', updated_at = ? WHERE id = ?", (timestamp, request_id))
            _insert_review_event(connection, request_id, request["company_id"], "Rejected", reviewer.subject_ref,
                                 {"decision_id": decision["id"], "reason": reason.strip()}, timestamp)
            return decision

    def request_more_evidence(self, request_id: str, *, requested_information: list[str]) -> dict[str, Any]:
        reviewer = self._authorized_reviewer("request_qualification_evidence", request_id)
        if not isinstance(requested_information, list) or not requested_information or any(not isinstance(item, str) or not item.strip() for item in requested_information):
            raise ValueError("requested_information must be a non-empty list of text items.")
        timestamp = _utc_now()
        with connect_database(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            request = _get_pending_request(connection, request_id)
            _insert_review_event(connection, request_id, request["company_id"], "Evidence Requested",
                                 reviewer.subject_ref, {"requested_information": [item.strip() for item in requested_information]}, timestamp)
            connection.execute("UPDATE qualification_review_requests SET updated_at = ? WHERE id = ?", (timestamp, request_id))
            return dict(connection.execute("SELECT * FROM qualification_review_requests WHERE id = ?", (request_id,)).fetchone())

    def invalidate_active_decision(self, company_id: str, *, reason: str) -> dict[str, Any]:
        reviewer = self._authorized_reviewer("invalidate_qualification", company_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("An invalidation reason is required.")
        timestamp = _utc_now()
        with connect_database(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = connection.execute(
                "SELECT d.* FROM qualification_active_decisions a JOIN qualification_decisions d ON d.id = a.decision_id WHERE a.company_id = ?",
                (company_id,),
            ).fetchone()
            if active is None:
                raise ValueError("No active Qualified decision exists for this company.")
            decision = _insert_decision_event(connection, active, event_type="Invalidated", final_status=None,
                                              reviewer_ref=reviewer.subject_ref, timestamp=timestamp,
                                              reasons={"invalidation_reason": reason.strip()}, prior_decision_id=active["id"])
            connection.execute("DELETE FROM qualification_active_decisions WHERE company_id = ?", (company_id,))
            connection.execute("UPDATE qualification_review_requests SET review_status = 'Invalidated', updated_at = ? WHERE id = ?", (timestamp, active["request_id"]))
            _insert_review_event(connection, active["request_id"], company_id, "Invalidated", reviewer.subject_ref,
                                 {"decision_id": decision["id"], "reason": reason.strip()}, timestamp)
            connection.execute("UPDATE companies SET qualification_status = 'Needs Review', qualification_reason = ?, updated_at = ? WHERE id = ?",
                               (f"Prior decision {active['id']} was invalidated; see decision history.", timestamp, company_id))
            return decision


def _rows_for_ids(connection, table: str, ids: list[str]) -> list[dict[str, Any]]:
    if not ids:
        return []
    if table not in {"projects", "source_evidence"}:
        raise ValueError("Unsupported review snapshot table.")
    placeholders = ",".join("?" for _ in ids)
    return [dict(row) for row in connection.execute(f"SELECT * FROM {table} WHERE id IN ({placeholders}) ORDER BY id", ids)]


def _insert_review_event(connection, request_id: str, company_id: str, event_type: str,
                         reviewer_ref: str | None, details: dict[str, Any], timestamp: str) -> None:
    connection.execute(
        "INSERT INTO qualification_review_events(id, request_id, company_id, event_type, authenticated_reviewer_ref, details_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (_new_id(), request_id, company_id, event_type, reviewer_ref, _canonical(details), timestamp),
    )


def _get_pending_request(connection, request_id: str):
    request = connection.execute("SELECT * FROM qualification_review_requests WHERE id = ?", (request_id,)).fetchone()
    if request is None:
        raise ValueError("Review request not found.")
    if request["review_status"] != "Pending Review":
        raise ValueError(f"Review request is not pending (state: {request['review_status']}).")
    return request


def _append_review_decision(connection, request, event_type: str, reviewer_ref: str, timestamp: str, reasons: dict[str, Any]) -> dict[str, Any]:
    return _insert_decision_event(connection, request, event_type=event_type,
                                  final_status="Rejected" if event_type == "Rejected" else None,
                                  reviewer_ref=reviewer_ref, timestamp=timestamp, reasons=reasons,
                                  prior_decision_id=None)


def _insert_decision_event(connection, request, *, event_type: str, final_status: str | None,
                           reviewer_ref: str, timestamp: str, reasons: dict[str, Any],
                           prior_decision_id: str | None) -> dict[str, Any]:
    request_id = request["request_id"] if "request_id" in request.keys() else request["id"]
    decision_id = _new_id()
    row = {
        "id": decision_id, "request_id": request_id, "company_id": request["company_id"],
        "event_type": event_type, "final_status": final_status,
        "reviewer_identity_ref": reviewer_ref, "decided_at": timestamp,
        "rules_version": request["rules_version"], "rules_fingerprint": request["rules_fingerprint"],
        "evidence_fingerprint": request["evidence_fingerprint"],
        "project_ids_json": request["project_ids_json"], "evidence_ids_json": request["evidence_ids_json"],
        "decision_reasons_json": _canonical(reasons), "prior_decision_id": prior_decision_id,
    }
    connection.execute(
        """INSERT INTO qualification_decisions(
               id, request_id, company_id, event_type, final_status, reviewer_identity_ref,
               decided_at, rules_version, rules_fingerprint, evidence_fingerprint,
               project_ids_json, evidence_ids_json, decision_reasons_json, prior_decision_id
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        tuple(row[key] for key in ("id", "request_id", "company_id", "event_type", "final_status", "reviewer_identity_ref", "decided_at", "rules_version", "rules_fingerprint", "evidence_fingerprint", "project_ids_json", "evidence_ids_json", "decision_reasons_json", "prior_decision_id")),
    )
    return row


def _has_current_qualified_decision(company_id: str, *, db_path: str | Path, rules_path: str | Path = DEFAULT_RULES_PATH) -> bool:
    """Revalidate a stored decision snapshot; not the production authorization gate."""
    rules = load_rules(rules_path)
    with connect_database(db_path) as connection:
        connection.execute("BEGIN")
        if _pilot_managed(connection, company_id):
            return False
        active = connection.execute(
            """SELECT d.*, r.proposed_facts_json, r.facts_fingerprint, r.proposed_status,
                      r.review_status
               FROM qualification_active_decisions a
               JOIN qualification_decisions d ON d.id = a.decision_id
               JOIN qualification_review_requests r ON r.id = d.request_id
               WHERE a.company_id = ? AND d.company_id = ?""", (company_id, company_id)
        ).fetchone()
        if active is None or active["event_type"] != "Approved" or active["final_status"] != "Qualified" or active["review_status"] != "Approved":
            return False
        later_revocation = connection.execute(
            "SELECT 1 FROM qualification_decisions WHERE prior_decision_id = ? AND event_type IN ('Superseded', 'Invalidated') LIMIT 1",
            (active["id"],),
        ).fetchone()
        if later_revocation is not None:
            return False
        company, projects, evidence = _snapshot(connection, company_id)
        if (input_fingerprint(company, projects, evidence) != active["evidence_fingerprint"]
                or rules["rules_version"] != active["rules_version"]
                or rules_fingerprint(rules) != active["rules_fingerprint"]):
            return False
        facts = json.loads(active["proposed_facts_json"])
        if _fingerprint(facts) != active["facts_fingerprint"]:
            return False
        assessment = evaluate_qualification(company, projects, evidence, facts, rules=rules)
        return (assessment["provisional_rule_outcome"] == "Qualified"
                and bool(assessment["qualifying_project_ids"])
                and assessment["qualifying_project_ids"] == json.loads(active["project_ids_json"])
                and company["qualification_status"] == "Qualified")
