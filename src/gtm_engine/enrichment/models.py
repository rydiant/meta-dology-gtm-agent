"""Typed data contracts for the fail-closed email enrichment workflow."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    tool_id: str
    required_inputs: tuple[str, ...]
    catalog_price_usd: float | None
    verified_unit_price_usd: float | None = None
    price_verified: bool = False
    enabled: bool = False
    requests_per_second: float | None = None


@dataclass(frozen=True)
class ProviderResult:
    status: str
    payload: Mapping[str, Any] | None = None
    actual_cost_usd: float | None = None
    error_code: str | None = None
    provider_reference: str | None = None


@dataclass(frozen=True)
class RunAuthorization:
    """Opaque scope issued only by the trusted run-authorization boundary."""

    authorization_ref: str
    scope_fingerprint: str
    approved_limit_usd: float
    per_call_limit_usd: float
    expires_at: str


@dataclass(frozen=True)
class EmailCandidate:
    email_address: str | None
    review_status: str
    provider_email_status: str | None
    reason: str
    provenance: Mapping[str, Any]
    identity_confirmed: bool = False


@dataclass(frozen=True)
class AttemptSummary:
    attempt_id: str
    provider_id: str
    tool_id: str
    status: str
    error_code: str | None
    estimated_cost_usd: float
    actual_cost_usd: float | None
