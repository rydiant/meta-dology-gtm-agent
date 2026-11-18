"""Append-only QA history persistence; source data remains untouched."""

from __future__ import annotations

import json
import uuid
import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..database import connect_database
from .engine import assess_database
from .models import VALID_STATUSES, QAReport


def persist_quality_run(*, db_path: str | Path) -> QAReport:
    """Re-evaluate live source rows and persist a minimal issue-code projection.

    Caller-constructed reports or approval flags are never accepted. The report
    is freshly computed and inserted atomically; stored results do not authorize
    later exports, which always use a fresh evaluation.
    """
    with connect_database(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        # Acquire the writer reservation before taking the source snapshot.
        report = assess_database(db_path=db_path)
        fingerprint = hashlib.sha256(json.dumps(
            {"policy": report.policy_version, "day": report.evaluated_at[:10],
             "records": [(item.entity_type, item.entity_id, item.snapshot_fingerprint,
                          item.status, sorted(issue.code for issue in item.issues))
                         for item in report.records]},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        existing = connection.execute(
            "SELECT id FROM data_quality_runs WHERE source_fingerprint=?", (fingerprint,)
        ).fetchone()
        if existing is not None:
            return replace(report, run_id=existing["id"])
        connection.execute(
            """INSERT INTO data_quality_runs(id,policy_version,source_fingerprint,evaluated_at,record_count)
               VALUES(?,?,?,?,?)""",
            (report.run_id, report.policy_version, fingerprint, report.evaluated_at, len(report.records)),
        )
        for item in report.records:
            if item.status not in VALID_STATUSES:
                raise ValueError("Invalid QA status.")
            codes = sorted({issue.code for issue in item.issues})
            connection.execute(
                """INSERT INTO data_quality_results(
                   id,run_id,entity_type,entity_id,company_id,contact_id,project_id,status,issue_codes_json,
                       source_ids_json,snapshot_fingerprint,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(uuid.uuid4()), report.run_id, item.entity_type, item.entity_id,
                 item.company_id, item.entity_id if item.entity_type == "contact" else None,
                 item.entity_id if item.entity_type == "project" else None,
                 item.status, json.dumps(codes, separators=(",", ":")),
                 json.dumps(item.source_ids, separators=(",", ":")),
                 item.snapshot_fingerprint, report.evaluated_at),
            )
    return report
