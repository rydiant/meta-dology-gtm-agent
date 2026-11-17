"""Catalog-backed provider metadata; live adapters remain intentionally absent."""

from __future__ import annotations

from .models import ProviderSpec

# These are catalog price snapshots, not verified prices and never authorize spend.
DEFAULT_PROVIDER_SPECS = {
    "findymail": ProviderSpec(
        "findymail", "findymail_find_from_name", ("name", "domain"), 0.028,
        verified_unit_price_usd=None, price_verified=False, enabled=False,
    ),
    "datagma": ProviderSpec(
        "datagma", "datagma_find_email", (), 0.014,
        verified_unit_price_usd=None, price_verified=False, enabled=False,
    ),
    "prospeo": ProviderSpec(
        "prospeo", "prospeo_enrich_person", (), 0.055,
        verified_unit_price_usd=None, price_verified=False, enabled=False,
    ),
}


class ProviderRegistry:
    """Map providers to explicitly configured specs and adapters."""

    def __init__(self, specs=None, adapters=None):
        self._specs = dict(DEFAULT_PROVIDER_SPECS if specs is None else specs)
        self._adapters = dict(adapters or {})

    def get_spec(self, provider_id: str) -> ProviderSpec | None:
        return self._specs.get(provider_id)

    def get_adapter(self, provider_id: str):
        return self._adapters.get(provider_id)


def get_provider_registry() -> ProviderRegistry:
    """Return the production registry, which contains no live adapters."""
    return ProviderRegistry()
