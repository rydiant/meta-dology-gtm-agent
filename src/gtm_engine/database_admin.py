"""Explicit, offline SQLite inspection, backup, migration, and recovery CLI."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from pathlib import Path

from .database import SCHEMA_VERSION, initialize_database, validate_schema_guards


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0)


def inspect_database(path: str | Path) -> dict:
    target = _resolved(path)
    if not target.is_file():
        raise FileNotFoundError(target)
    connection = _open_readonly(target)
    try:
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        foreign_keys = [tuple(row) for row in connection.execute("PRAGMA foreign_key_check")]
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        report = {"path": str(target), "schema_version": version, "supported_schema_version": SCHEMA_VERSION,
                  "integrity": integrity, "foreign_key_violations": foreign_keys,
                  "valid": integrity == ["ok"] and not foreign_keys and 0 <= version <= SCHEMA_VERSION}
        if report["valid"]:
            try:
                validate_schema_guards(connection, version)
            except RuntimeError as error:
                report["valid"] = False
                report["schema_error"] = str(error)
        return report
    finally:
        connection.close()


def _backup(source: Path, destination: Path) -> dict:
    source, destination = _resolved(source), _resolved(destination)
    if source == destination:
        raise ValueError("Backup destination must differ from the database.")
    if not source.is_file():
        raise FileNotFoundError(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        reservation = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise FileExistsError(f"Refusing to overwrite backup: {destination}") from None
    else:
        os.close(reservation)
    # SQLite's online backup API copies a consistent snapshot and incorporates committed WAL pages.
    src = None
    try:
        src = _open_readonly(source)
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
        report = inspect_database(destination)
        if not report["valid"]:
            raise RuntimeError(f"Backup validation failed: {report}")
        return report
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        if src is not None:
            src.close()


def _require_confirmation(target: Path, confirmation: str | None) -> None:
    if confirmation != str(_resolved(target)):
        raise PermissionError("Destructive database operation requires --confirm-target with the exact resolved target path.")


def migrate_database(path: str | Path, *, confirm_target: str | None, backup_path: str | Path) -> dict:
    target, backup = _resolved(path), _resolved(backup_path)
    _require_confirmation(target, confirm_target)
    before = inspect_database(target)
    if not before["valid"]:
        raise RuntimeError(f"Refusing migration of invalid database: {before}")
    backup_report = _backup(target, backup)
    try:
        initialize_database(target)
        after = inspect_database(target)
        if not after["valid"] or after["schema_version"] != SCHEMA_VERSION:
            raise RuntimeError(f"Post-migration validation failed: {after}")
    except Exception as error:
        # Restore the verified pre-migration snapshot into the target through a fresh sibling file.
        recovery_backup = target.with_suffix(target.suffix + f".{uuid.uuid4().hex}.pre-recovery.bak")
        restore_database(backup, target, confirm_target=str(target), safety_backup_path=recovery_backup)
        raise RuntimeError(f"Migration failed; restored from validated backup {backup}: {error}") from error
    return {"before": before, "backup": backup_report, "after": after, "outcome": "migrated"}


def restore_database(source: str | Path, target: str | Path, *, confirm_target: str | None,
                     safety_backup_path: str | Path) -> dict:
    source, target = _resolved(source), _resolved(target)
    _require_confirmation(target, confirm_target)
    source_report = inspect_database(source)
    if not source_report["valid"]:
        raise RuntimeError(f"Refusing invalid recovery source: {source_report}")
    if not target.is_file():
        raise FileNotFoundError(target)
    safety_report = _backup(target, _resolved(safety_backup_path))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=target.name + ".restore-", suffix=".tmp", dir=target.parent)
    os.close(fd)
    temp_path = Path(temp_name)
    temp_path.unlink()
    try:
        src = _open_readonly(source)
        try:
            dst = sqlite3.connect(temp_path)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
        restored = inspect_database(temp_path)
        if not restored["valid"]:
            raise RuntimeError(f"Restored temporary database failed validation: {restored}")
        # Requires all application connections closed; remove stale target sidecars only after verified copy is ready.
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(target) + suffix)
            if sidecar.exists():
                raise RuntimeError(f"Close all database users and resolve sidecar before recovery: {sidecar}")
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)
    return {"source": source_report, "safety_backup": safety_report,
            "restored": inspect_database(target), "outcome": "restored"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("version", "validate"):
        cmd = sub.add_parser(name); cmd.add_argument("database")
    backup = sub.add_parser("backup"); backup.add_argument("database"); backup.add_argument("destination")
    migrate = sub.add_parser("migrate"); migrate.add_argument("database"); migrate.add_argument("--confirm-target", required=True); migrate.add_argument("--backup", required=True)
    restore = sub.add_parser("restore"); restore.add_argument("source"); restore.add_argument("target"); restore.add_argument("--confirm-target", required=True); restore.add_argument("--safety-backup", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command in {"version", "validate"}:
            report = inspect_database(args.database)
            if args.command == "version": report = {k: report[k] for k in ("path", "schema_version", "supported_schema_version")}
        elif args.command == "backup":
            report = _backup(Path(args.database), Path(args.destination))
        elif args.command == "migrate":
            report = migrate_database(args.database, confirm_target=args.confirm_target, backup_path=args.backup)
        else:
            report = restore_database(args.source, args.target, confirm_target=args.confirm_target, safety_backup_path=args.safety_backup)
        print(json.dumps(report, indent=2, default=str))
        return 0 if report.get("valid", report.get("after", report.get("restored", {})).get("valid", True)) else 1
    except Exception as error:
        print(json.dumps({"outcome": "failed", "error": str(error)}, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
