from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gtm_engine.database import SCHEMA_PATH, connect_database, initialize_database
from gtm_engine.database_admin import _backup, inspect_database, migrate_database, restore_database
from gtm_engine.repository import create_company


class DatabaseAdminTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_online_backup_is_valid_and_includes_committed_wal_data(self):
        source = self.root / "source.db"
        initialize_database(source)
        create_company("Synthetic WAL Company", db_path=source)
        with connect_database(source) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
        backup = self.root / "backup.db"
        report = _backup(source, backup)
        self.assertTrue(report["valid"])
        with connect_database(backup) as connection:
            self.assertEqual(connection.execute("SELECT company_name FROM companies").fetchone()[0], "Synthetic WAL Company")

    def test_migration_requires_exact_target_confirmation_and_validates_backup(self):
        target = self.root / "legacy.db"
        connection = sqlite3.connect(target)
        connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
        connection.close()
        with self.assertRaises(PermissionError):
            migrate_database(target, confirm_target="wrong", backup_path=self.root / "before.db")
        report = migrate_database(target, confirm_target=str(target.resolve()), backup_path=self.root / "before.db")
        self.assertTrue(report["backup"]["valid"])
        self.assertEqual(report["after"]["schema_version"], 11)
        self.assertTrue(report["after"]["valid"])
        with connect_database(target) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 11)

    def test_failed_migration_recovers_from_verified_backup(self):
        target = self.root / "legacy-failure.db"
        connection = sqlite3.connect(target)
        connection.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA_PATH.read_text(encoding='utf-8')}\nPRAGMA user_version=1;\nCOMMIT;")
        connection.close()
        real_initialize = initialize_database

        def migrate_then_fail(path):
            real_initialize(path)
            raise RuntimeError("synthetic failure after migration")

        with patch("gtm_engine.database_admin.initialize_database", side_effect=migrate_then_fail):
            with self.assertRaisesRegex(RuntimeError, "restored from validated backup"):
                migrate_database(target, confirm_target=str(target.resolve()), backup_path=self.root / "recovery-source.db")
        report = inspect_database(target)
        self.assertTrue(report["valid"])
        self.assertEqual(report["schema_version"], 1)
        self.assertTrue(list(self.root.glob("*.pre-recovery.bak")))

    def test_restore_keeps_safety_backup_and_restores_verified_snapshot(self):
        target = self.root / "target.db"
        source = self.root / "source.db"
        initialize_database(target)
        create_company("Original Synthetic", db_path=target)
        _backup(target, source)
        create_company("Later Synthetic", db_path=target)
        report = restore_database(source, target, confirm_target=str(target.resolve()), safety_backup_path=self.root / "safety.db")
        self.assertTrue(report["restored"]["valid"])
        self.assertTrue((self.root / "safety.db").is_file())
        with connect_database(target) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM companies").fetchone()[0], 1)

    def test_validation_is_read_only(self):
        target = self.root / "db.db"
        initialize_database(target)
        before = target.read_bytes()
        self.assertTrue(inspect_database(target)["valid"])
        self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
