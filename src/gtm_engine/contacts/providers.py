"""Provider contracts. Live people-search execution is deliberately disabled."""

from __future__ import annotations

from typing import Any, Protocol


class PeopleProvider(Protocol):
    def search_people(self, company: dict[str, Any], request: dict[str, Any]) -> list[dict[str, Any]]: ...


class ProviderUnavailable(RuntimeError):
    pass


class DisabledPeopleProvider:
    def search_people(self, company: dict[str, Any], request: dict[str, Any]) -> list[dict[str, Any]]:
        raise ProviderUnavailable("No live contact provider is enabled; no request was made.")


class FixturePeopleProvider:
    """Deterministic synthetic fixture source for offline tests only."""

    def __init__(self, rows: list[dict[str, Any]]):
        self.rows = [dict(row) for row in rows]
        self.calls = 0

    def search_people(self, company: dict[str, Any], request: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls += 1
        return [dict(row) for row in self.rows]
