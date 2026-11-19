"""SQLite connection and idempotent schema initialization."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "gtm_engine.db"
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 11
MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_SIMULATION_SCHEMA = {
    ("table", "workflow_simulated_budgets"),
    ("table", "workflow_simulated_provider_operations"),
    ("trigger", "workflow_simulated_budget_no_update"),
    ("trigger", "workflow_simulated_budget_no_delete"),
    ("trigger", "workflow_simulated_budget_insert"),
    ("trigger", "workflow_simulated_operation_insert"),
    ("trigger", "workflow_simulated_operation_no_delete"),
    ("trigger", "workflow_simulated_operation_transition"),
    ("trigger", "workflow_simulated_operation_stop"),
    ("trigger", "workflow_simulated_operation_reserve"),
    ("trigger", "workflow_simulated_operation_reconcile"),
}
_CAPTURE_SCHEMA = {
    ("table", "evidence_capture_revisions"),
    ("table", "evidence_capture_observations"),
    ("trigger", "evidence_capture_observation_validate_insert"),
    ("trigger", "evidence_capture_observation_no_update"),
    ("trigger", "evidence_capture_observation_no_delete"),
    ("trigger", "evidence_capture_validate_insert"),
    ("trigger", "evidence_capture_no_update"),
    ("trigger", "evidence_capture_no_delete"),
    ("trigger", "evidence_capture_citation_no_update"),
    ("trigger", "evidence_capture_citation_no_replace"),
}
_PILOT_REVIEW_SCHEMA = {
    ("table", "pilot_review_requests"), ("table", "pilot_review_events"),
    ("index", "pilot_review_one_decision"), ("trigger", "pilot_review_request_no_replace"),
    ("trigger", "pilot_review_event_validate_insert"),
    ("trigger", "pilot_review_request_no_update"), ("trigger", "pilot_review_request_no_delete"),
    ("trigger", "pilot_review_event_no_update"), ("trigger", "pilot_review_event_no_delete"),
}
_PILOT_HANDOFF_SCHEMA = {
    ("table", "pilot_handoffs"), ("table", "pilot_handoff_contacts"),
    ("index", "pilot_handoff_one_unsettled_company"),
    ("trigger", "pilot_handoff_insert_guard"), ("trigger", "pilot_handoff_transition"),
    ("trigger", "pilot_handoff_no_delete"), ("trigger", "pilot_handoff_contact_insert_guard"),
    ("trigger", "pilot_handoff_contact_no_update"), ("trigger", "pilot_handoff_contact_no_delete"),
}


def validate_simulation_schema(connection: sqlite3.Connection) -> None:
    installed = {tuple(row) for row in connection.execute(
        "SELECT type, name FROM sqlite_schema WHERE name GLOB 'workflow_simulated_*'"
    )}
    if not _SIMULATION_SCHEMA <= installed:
        raise RuntimeError("Schema v8 is missing required simulation ledger tables or guards.")


def validate_capture_schema(connection: sqlite3.Connection) -> None:
    installed = {tuple(row) for row in connection.execute(
        "SELECT type, name FROM sqlite_schema WHERE name GLOB 'evidence_capture_*'"
    )}
    if not _CAPTURE_SCHEMA <= installed:
        raise RuntimeError("Schema v9 is missing required evidence capture storage or guards.")


def validate_schema_guards(connection: sqlite3.Connection, version: int) -> None:
    if version >= 8:
        validate_simulation_schema(connection)
    if version >= 9:
        validate_capture_schema(connection)
    if version >= 10:
        installed = {tuple(row) for row in connection.execute(
            "SELECT type, name FROM sqlite_schema WHERE name GLOB 'pilot_review_*'"
        )}
        if not _PILOT_REVIEW_SCHEMA <= installed:
            raise RuntimeError("Schema v10 is missing required pilot review storage or guards.")
    if version >= 11:
        installed = {tuple(row) for row in connection.execute(
            "SELECT type, name FROM sqlite_schema WHERE name GLOB 'pilot_handoff*'"
        )}
        if not _PILOT_HANDOFF_SCHEMA <= installed:
            raise RuntimeError("Schema v11 is missing required pilot handoff storage or guards.")


def _database_path(path: str | Path | None = None) -> Path:
    return Path(path) if path is not None else DEFAULT_DB_PATH


@contextmanager
def connect_database(path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Yield a transactional connection with foreign keys enabled."""
    db_path = _database_path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


@contextmanager
def service_connection(path: str | Path, transaction: sqlite3.Connection | None, *, write: bool = False):
    """Join the workflow's transaction or use the standalone service's connection."""
    if transaction is None:
        with connect_database(path) as connection:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
        return
    main_path = next(row[2] for row in transaction.execute("PRAGMA database_list") if row[1] == "main")
    if (not transaction.in_transaction or not main_path or not Path(main_path).samefile(path)
            or not transaction.execute("PRAGMA foreign_keys").fetchone()[0]):
        raise ValueError("An active transaction for the specified database with foreign keys enabled is required.")
    yield transaction


def _apply_schema_sql(connection: sqlite3.Connection, sql: str) -> None:
    """Execute complete statements without releasing the migration writer lock."""
    def authorize(action, *_):
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    # executescript implicitly commits the active transaction on legacy connections.
    # Let SQLite recognize statement boundaries, including full trigger bodies.
    connection.set_authorizer(authorize)
    try:
        *segments, tail = sql.split(";")
        statement = ""
        for segment in segments:
            statement += segment + ";"
            if sqlite3.complete_statement(statement):
                connection.execute(statement)
                statement = ""
        if (statement + tail).strip():
            connection.execute(statement + tail)
    finally:
        connection.set_authorizer(None)


def initialize_database(path: str | Path | None = None) -> Path:
    """Create missing tables and indexes without deleting existing data."""
    db_path = _database_path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with connect_database(db_path) as connection:
            while True:
                connection.execute("BEGIN IMMEDIATE")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version < 0 or version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Unsupported database schema version {version}; latest supported is {SCHEMA_VERSION}."
                    )
                if version == SCHEMA_VERSION:
                    validate_schema_guards(connection, version)
                    return db_path
                next_version = version + 1
                migration = SCHEMA_PATH
                if version:
                    migrations = sorted(MIGRATIONS_DIR.glob(f"{next_version:04d}_*.sql"))
                    if len(migrations) != 1:
                        raise RuntimeError(f"Missing database migration for schema version {next_version}.")
                    migration = migrations[0]
                _apply_schema_sql(connection, migration.read_text(encoding="utf-8"))
                validate_schema_guards(connection, next_version)
                connection.execute(f"PRAGMA user_version = {next_version}")
                connection.commit()
    except sqlite3.OperationalError as error:
        if (getattr(error, "sqlite_errorcode", 0) & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        raise sqlite3.OperationalError(
            "Database initialization could not acquire or retain the SQLite migration lock within the configured wait."
        ) from error
