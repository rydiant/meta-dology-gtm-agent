"""Workflow-scoped service handoffs with no production dispatch or fixture injection."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any, NoReturn

from ..contacts.persistence import persist_contact_candidate
from ..contacts.service import discover_contacts
from ..enrichment.service import enrich_contact_email
from ..export.models import ExportResult
from ..export.service import export_csvs
from ..qualification import persistence as qualification
from ..qualification.review import _has_current_qualified_decision
from ..qualification.rules import DEFAULT_RULES_PATH
from ..quality.engine import assess_company
from ..quality.models import QARecord
from ..verification.eligibility import load_candidate_context
from ..verification.service import verify_email_candidate
from .coordinator import REPOSITORY_ROOT
from .execution import _current_request
from .models import StageId
from .persistence import (
    WorkflowPersistenceError, _connect_existing, _database_file, _load_locked, _validate_workflow_id,
)


def _check_plan(connection, workflow_id: str):
    _, plan, _ = _load_locked(connection, workflow_id)
    if plan["cancellation_requested"]:
        raise WorkflowPersistenceError("cancellation_requested", "Workflow was stopped.")
    _current_request(plan)
    return plan


def _reject_execution(db_path: str | Path, workflow_id: str, stage: StageId) -> NoReturn:
    """Validate saved context without claiming a stage or contacting any service."""
    with closing(_connect_existing(db_path)) as connection:
        connection.execute("BEGIN")
        _check_plan(connection, workflow_id)
    raise WorkflowPersistenceError(
        "stage_not_supported",
        f"{stage.value} has no authorized downstream executor. No stage was claimed.",
    )


class DownstreamServices:
    """Scoped service contracts exercised together on disposable databases.

    These handoffs cannot claim a workflow checkpoint or issue a receipt. The
    production executor does not dispatch them. Provider and reviewer fixtures
    are installed only by tests at the existing service boundaries.
    """

    def __init__(self, *, db_path: str | Path, workflow_id: str):
        self._db_path = _database_file(db_path)
        self._workflow_id = _validate_workflow_id(workflow_id)

    def _company_scope(self) -> frozenset[str]:
        with closing(_connect_existing(self._db_path)) as connection:
            connection.execute("BEGIN")
            plan = _check_plan(connection, self._workflow_id)
            if (REPOSITORY_ROOT / plan["rules_config_path"]).resolve() != DEFAULT_RULES_PATH.resolve():
                raise WorkflowPersistenceError("downstream_rules_mismatch", "Downstream services use the default qualification rules.")
            receipt = connection.execute(
                """SELECT record_ids_json FROM workflow_stage_execution_receipts
                   WHERE workflow_run_id=? AND stage_id=? AND outcome_status='Completed'""",
                (self._workflow_id, StageId.ICP_QUALIFICATION.value),
            ).fetchone()
        if receipt is None:
            raise WorkflowPersistenceError("stage_dependency_not_completed", "A current qualification receipt is required.")
        return frozenset(json.loads(receipt["record_ids_json"]))

    def _require_company(self, company_id: str) -> None:
        if company_id not in self._company_scope():
            raise WorkflowPersistenceError("company_outside_workflow", "Company is outside the current workflow receipt.")

    def require_approval(self, company_id: str) -> None:
        self._require_company(company_id)
        if not qualification.can_discover_contacts(company_id, db_path=self._db_path):
            raise WorkflowPersistenceError("contact_eligibility_denied", "Trusted contact eligibility is unavailable.")
        if not _has_current_qualified_decision(company_id, db_path=self._db_path):
            raise WorkflowPersistenceError("current_approval_required", "No current Qualified decision matches the saved evidence.")

    def contacts(self, company_id: str, *, evidence_by_profile: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        self.require_approval(company_id)
        result = discover_contacts({"company_id": company_id}, db_path=self._db_path, evidence_by_profile=evidence_by_profile)
        saved = [persist_contact_candidate(candidate, db_path=self._db_path)["contact"]["id"]
                 for candidate in result["candidates"]]
        return {**result, "saved_contact_ids": saved}

    def enrich(self, company_id: str, contact_id: str) -> dict[str, Any]:
        self.require_approval(company_id)
        return enrich_contact_email({"company_id": company_id, "contact_id": contact_id}, db_path=self._db_path)

    def verify(self, company_id: str, contact_id: str, candidate_id: str) -> dict[str, Any]:
        self.require_approval(company_id)
        context = load_candidate_context(candidate_id, db_path=self._db_path)
        if context is None or (context["company_id"], context["contact_id"]) != (company_id, contact_id):
            raise WorkflowPersistenceError("verification_scope_mismatch", "The stored candidate does not belong to this workflow contact.")
        return verify_email_candidate(candidate_id, db_path=self._db_path)

    def quality(self, company_id: str) -> tuple[QARecord, tuple[QARecord, ...], tuple[QARecord, ...]]:
        self._require_company(company_id)
        return assess_company(company_id, db_path=self._db_path)

    def export(self, *, output_dir: str | Path) -> ExportResult:
        company_ids = self._company_scope()
        for company_id in company_ids:
            self.require_approval(company_id)
        return export_csvs(db_path=self._db_path, output_dir=output_dir, company_ids=company_ids)
