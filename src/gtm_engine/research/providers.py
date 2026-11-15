"""Provider boundary. No network transport or paid provider is enabled here."""

from __future__ import annotations

from typing import Any, Protocol

from .models import ProjectResearchInput


class ProjectResearchProvider(Protocol):
    def search_projects(self, request: ProjectResearchInput) -> list[dict[str, Any]]: ...


class ProviderUnavailable(RuntimeError):
    pass


class DisabledProvider:
    """Fail-closed placeholder until an approved, verified project source exists."""

    def search_projects(self, request: ProjectResearchInput) -> list[dict[str, Any]]:
        raise ProviderUnavailable("No project research provider is enabled; no request was made.")


class FixtureProvider:
    """Deterministic offline adapter for synthetic records and regression tests."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        self._records = list(records)

    def search_projects(self, request: ProjectResearchInput) -> list[dict[str, Any]]:
        return list(self._records[: request.target_count])
