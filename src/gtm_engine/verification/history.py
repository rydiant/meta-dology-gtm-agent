"""Read-only verification history access."""

from pathlib import Path

from ..database import connect_database


def read_verification_history(candidate_id: str, *, db_path: str | Path) -> list[dict]:
    with connect_database(db_path) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT * FROM email_verification_records WHERE candidate_id=? ORDER BY created_at,id",
            (candidate_id,),
        )]
