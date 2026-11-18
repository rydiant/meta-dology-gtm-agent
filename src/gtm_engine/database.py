"""SQLite connection and idempotent schema initialization."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "gtm_engine.db"
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 8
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


def validate_simulation_schema(connection: sqlite3.Connection) -> None:
    installed = {tuple(row) for row in connection.execute(
        "SELECT type, name FROM sqlite_schema WHERE name GLOB 'workflow_simulated_*'"
    )}
    if not _SIMULATION_SCHEMA <= installed:
        raise RuntimeError("Schema v8 is missing required simulation ledger tables or guards.")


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


def initialize_database(path: str | Path | None = None) -> Path:
    """Create missing tables and indexes without deleting existing data."""
    db_path = _database_path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect_database(db_path) as connection:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version < 0 or version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Unsupported database schema version {version}; latest supported is {SCHEMA_VERSION}."
            )
        if version == 8:
            validate_simulation_schema(connection)
        if version == 0:
            schema = SCHEMA_PATH.read_text(encoding="utf-8")
            connection.executescript(
                f"BEGIN IMMEDIATE;\n{schema}\nPRAGMA user_version = 1;\nCOMMIT;"
            )
            version = 1
        while version < SCHEMA_VERSION:
            next_version = version + 1
            migrations = sorted(MIGRATIONS_DIR.glob(f"{next_version:04d}_*.sql"))
            if len(migrations) != 1:
                raise RuntimeError(f"Missing database migration for schema version {next_version}.")
            migration = migrations[0]
            sql = migration.read_text(encoding="utf-8")
            connection.executescript(f"BEGIN IMMEDIATE;\n{sql}")
            if next_version == 8:
                validate_simulation_schema(connection)
            connection.execute(f"PRAGMA user_version = {next_version}")
            connection.commit()
            version = next_version
    return db_path
