"""Conservative exact-match project duplicate detection."""

from __future__ import annotations

import unicodedata

from .models import ProjectResearchRecord


def normalize_project_key(name: str | None, location: str | None) -> tuple[str, str]:
    return (_norm(name), _norm(location))


def find_batch_duplicates(records: list[ProjectResearchRecord]) -> list[tuple[int, int]]:
    """Return exact project name/location pairs; similar names remain for review."""
    seen: dict[tuple[str, str], int] = {}
    duplicates: list[tuple[int, int]] = []
    for index, record in enumerate(records):
        if not record.project_name:
            continue
        key = normalize_project_key(record.project_name, record.project_location)
        if key in seen:
            duplicates.append((index, seen[key]))
        else:
            seen[key] = index
    return duplicates


def _norm(value: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())
