"""Fail-closed boundaries for qualification persistence and downstream progression."""

from __future__ import annotations

from pathlib import Path
from typing import Any


class QualificationPersistenceRejected(RuntimeError):
    """The current project has no trusted reviewer authorization mechanism."""


def persist_qualification(result: dict[str, Any], *, db_path: str | Path) -> None:
    """Qualification writes are disabled until trusted review is implemented.

    No Boolean, function argument, or JSON field can establish reviewer identity
    or approval. The parameter is retained only to return a clear refusal to callers;
    this function does not open or modify the database.
    """
    raise QualificationPersistenceRejected(
        "Qualification persistence is disabled: this system cannot authenticate a human reviewer or run-specific approval."
    )


def can_discover_contacts(
    company_id: str,
    *,
    db_path: str | Path,
    rules: dict[str, Any] | None = None,
) -> bool:
    """Always fail closed until trusted reviewer authorization is integrated.

    The SQLite schema stores no authenticated reviewer identity, signed approval,
    or immutable decision record. Therefore a Qualified label or arbitrary JSON in
    qualification_reason cannot authorize Contact Discovery.
    """
    return False
