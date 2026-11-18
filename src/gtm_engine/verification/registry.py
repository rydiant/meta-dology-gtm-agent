"""Catalog metadata and empty production adapter registry."""

from __future__ import annotations

from .models import VerificationProviderSpec

# Read-only Deepline catalog snapshot checked 2026-11-18. It is not live pricing.
MILLIONVERIFIER = VerificationProviderSpec(
    provider_id="millionverifier",
    tool_id="millionverifier_verify_email",
    required_inputs=("email",),
    optional_inputs=("timeout",),
    catalog_price_usd=0.006,
    billing_unit="result",
    failure_billing="Catalog says ok/invalid/disposable results are charged; unknown/catch_all and failed verifications are not charged.",
    rate_limit="80 requests/second (catalog metadata)",
    connected_status="connected, managed credentials (catalog metadata)",
    verified_unit_price_usd=None,
    price_verified=False,
    enabled=False,
)


class VerificationProviderRegistry:
    def __init__(self, spec: VerificationProviderSpec = MILLIONVERIFIER, adapter=None):
        self.spec = spec
        self.adapter = adapter


def get_verification_provider_registry() -> VerificationProviderRegistry:
    """Production registry contains metadata only and no executable adapter."""
    return VerificationProviderRegistry()
