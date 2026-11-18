"""Durable offline simulation of the shared enrichment and verification budget."""

from __future__ import annotations

import json
import re
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .execution import _current_request
from .models import StageId
from .persistence import (
    WorkflowPersistenceError,
    _canonical_json,
    _connect_existing,
    _database_file,
    _load_locked,
    _utc_now,
    _validate_workflow_id,
)


_MAX_MICROUSD = 2_000_000
_PROVIDER_STAGES = {StageId.EMAIL_ENRICHMENT, StageId.EMAIL_VERIFICATION}


@dataclass(frozen=True)
class SimulatedProviderPrice:
    estimate_microusd: int | None
    maximum_microusd: int


class SimulatedWorkflowBudget:
    """Exercise shared accounting without granting authority to invoke any provider.

    A reservation covers the full per-call bound. Existing contact-level service
    ledgers enforce their own limits; they are never added to this simulation total.
    """

    def __init__(self, db_path: str | Path, workflow_id: str):
        self._db_path = _database_file(db_path)
        self.workflow_id = _validate_workflow_id(workflow_id)

    @contextmanager
    def _transaction(self):
        with closing(_connect_existing(self._db_path)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _check_new_work(self, connection):
        _, orchestration, _ = _load_locked(connection, self.workflow_id)
        if orchestration["cancellation_requested"]:
            raise WorkflowPersistenceError("cancellation_requested", "Workflow was stopped.")
        _current_request(orchestration)

    def configure(self, cap_microusd: int, prices: dict[tuple[StageId, str], SimulatedProviderPrice]) -> None:
        if type(cap_microusd) is not int or not 0 < cap_microusd <= _MAX_MICROUSD:
            raise ValueError("Simulation cap must be between 1 and 2,000,000 microdollars.")
        policy = {}
        for (stage, provider), price in prices.items():
            self._validate_provider(stage, provider)
            if type(price.maximum_microusd) is not int or not 0 < price.maximum_microusd <= _MAX_MICROUSD:
                raise ValueError("Simulation per-call maximum is out of bounds.")
            estimate = price.estimate_microusd
            if estimate is not None and (type(estimate) is not int or not 0 <= estimate <= price.maximum_microusd):
                raise ValueError("Simulation estimate must be null or within the per-call maximum.")
            policy[f"{stage.value}:{provider}"] = [estimate, price.maximum_microusd]
        encoded = _canonical_json(policy)
        with self._transaction() as connection:
            self._check_new_work(connection)
            current = self._policy(connection)
            if current is None:
                connection.execute("INSERT INTO workflow_simulated_budgets VALUES (?, ?, ?, ?)",
                                   (self.workflow_id, cap_microusd, encoded, _utc_now()))
            elif tuple(current) != (cap_microusd, encoded):
                raise WorkflowPersistenceError("budget_already_configured", "The workflow has a fixed simulation policy.")

    @staticmethod
    def _validate_provider(stage: StageId, provider: str) -> None:
        if not isinstance(stage, StageId) or stage not in _PROVIDER_STAGES:
            raise ValueError("A provider stage is required.")
        if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", provider):
            raise ValueError("A normalized provider ID is required.")

    def _policy(self, connection):
        return connection.execute(
            "SELECT cap_microusd, provider_prices_json FROM workflow_simulated_budgets WHERE workflow_run_id=?",
            (self.workflow_id,),
        ).fetchone()

    def plan(self, stage: StageId, contact_id: str, provider: str, input_fingerprint: str) -> str:
        self._validate_provider(stage, provider)
        if not isinstance(input_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", input_fingerprint):
            raise ValueError("The provider input must be represented by its SHA-256 fingerprint.")
        key = (self.workflow_id, stage.value, contact_id, provider, input_fingerprint)
        with self._transaction() as connection:
            self._check_new_work(connection)
            if self._policy(connection) is None:
                raise WorkflowPersistenceError("simulation_budget_unconfigured", "There is no simulation budget for this workflow.")
            if connection.execute("SELECT 1 FROM contacts WHERE id=?", (contact_id,)).fetchone() is None:
                raise WorkflowPersistenceError("contact_not_found", "The simulation requires a stored contact.")
            prior = connection.execute(
                """SELECT id FROM workflow_simulated_provider_operations WHERE workflow_run_id=? AND operation=?
                   AND contact_id=? AND provider_id=? AND input_fingerprint=?""", key,
            ).fetchone()
            if prior:
                return prior["id"]
            operation_id, now = str(uuid.uuid4()), _utc_now()
            connection.execute(
                """INSERT INTO workflow_simulated_provider_operations
                   (id, workflow_run_id, operation, contact_id, provider_id, input_fingerprint, state,
                    reserved_microusd, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'Planned', 0, ?, ?)""",
                (operation_id, *key, now, now),
            )
            return operation_id

    def _operation(self, connection, operation_id: str):
        row = connection.execute(
            "SELECT * FROM workflow_simulated_provider_operations WHERE workflow_run_id=? AND id=?",
            (self.workflow_id, operation_id),
        ).fetchone()
        if row is None:
            raise WorkflowPersistenceError("operation_not_found", "No such operation belongs to this workflow.")
        return row

    @staticmethod
    def _require_state(row, *allowed):
        if row["state"] not in allowed:
            raise WorkflowPersistenceError("invalid_operation_state", "The operation cannot transition from its stored state.")

    def _accounted_cost(self, connection) -> int:
        rows = connection.execute(
            "SELECT reserved_microusd, actual_microusd FROM workflow_simulated_provider_operations WHERE workflow_run_id=?",
            (self.workflow_id,),
        )
        total = 0
        for reserved, actual in rows:
            if actual is not None and actual > reserved:
                raise WorkflowPersistenceError("simulation_charge_exceeds_bound", "New calls are blocked after a charge exceeds its bound.")
            total += reserved if actual is None else actual
        return total

    def reserve(self, operation_id: str) -> int:
        with self._transaction() as connection:
            self._check_new_work(connection)
            row = self._operation(connection, operation_id)
            self._require_state(row, "Planned")
            cap, encoded = self._policy(connection)
            estimate, maximum = json.loads(encoded).get(f"{row['operation']}:{row['provider_id']}", (None, None))
            if estimate is None:
                raise WorkflowPersistenceError("simulation_price_unknown", "A known simulated provider price and bound are required.")
            if self._accounted_cost(connection) + maximum > cap:
                raise WorkflowPersistenceError("simulation_budget_exhausted", "The operation exceeds remaining workflow simulation capacity.")
            expected = (self.workflow_id, operation_id, maximum)
            connection.create_function("gtm_simulated_reservation_matches", len(expected),
                                       lambda *values: int(values == expected))
            connection.execute(
                """UPDATE workflow_simulated_provider_operations SET state='Reserved', reserved_microusd=?, updated_at=?
                   WHERE id=?""", (maximum, _utc_now(), operation_id),
            )
            return maximum

    def start(self, operation_id: str) -> None:
        with self._transaction() as connection:
            self._check_new_work(connection)
            self._accounted_cost(connection)
            self._move(connection, operation_id, ("Reserved",), "Invocation started")

    def record_result(self, operation_id: str) -> None:
        with self._transaction() as connection:
            self._move(connection, operation_id, ("Invocation started",), "Result received")

    def mark_uncertain(self, operation_id: str) -> None:
        with self._transaction() as connection:
            self._move(connection, operation_id, ("Invocation started", "Result received"), "Outcome uncertain")

    def _move(self, connection, operation_id, allowed, state):
        self._require_state(self._operation(connection, operation_id), *allowed)
        connection.execute("UPDATE workflow_simulated_provider_operations SET state=?, updated_at=? WHERE id=?",
                           (state, _utc_now(), operation_id))

    def _simulated_charge_evidence(self, operation_id: str) -> int | None:
        """No billing evidence reader is configured. Tests can provide a simulator."""
        return None

    def reconcile(self, operation_id: str) -> bool:
        """Read simulated evidence; no caller amount or status can settle the row."""
        with self._transaction() as connection:
            self._require_state(self._operation(connection, operation_id), "Result received", "Outcome uncertain")
            actual = self._simulated_charge_evidence(operation_id)
            if actual is None:
                return False
            if type(actual) is not int or not 0 <= actual <= 2**63 - 1:
                raise ValueError("Invalid simulated charge evidence.")
            expected = (self.workflow_id, operation_id, actual)
            connection.create_function("gtm_simulated_charge_matches", len(expected),
                                       lambda *values: int(values == expected))
            connection.execute(
                """UPDATE workflow_simulated_provider_operations SET state='Reconciled', actual_microusd=?, updated_at=?
                   WHERE id=?""", (actual, _utc_now(), operation_id),
            )
            return True

    def finalize(self, operation_id: str) -> None:
        with self._transaction() as connection:
            self._move(connection, operation_id, ("Reconciled",), "Finalized")

    def status(self, operation_id: str) -> dict:
        with closing(_connect_existing(self._db_path)) as connection:
            return dict(self._operation(connection, operation_id))
