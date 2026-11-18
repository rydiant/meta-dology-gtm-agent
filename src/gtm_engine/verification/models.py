"""Typed contracts for email verification providers and policy results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol


@dataclass(frozen=True)
class VerificationProviderSpec:
    provider_id: str
    tool_id: str
    required_inputs: tuple[str, ...]
    optional_inputs: tuple[str, ...]
    catalog_price_usd: float | None
    billing_unit: str | None
    failure_billing: str | None
    rate_limit: str | None
    connected_status: str
    verified_unit_price_usd: float | None = None
    price_verified: bool = False
    enabled: bool = False


@dataclass(frozen=True)
class VerificationAuthorization:
    authorization_ref: str
    scope_fingerprint: str
    expires_at: str
    max_cost_usd: float


@dataclass(frozen=True)
class BudgetReservation:
    reservation_ref: str
    amount_usd: float


@dataclass(frozen=True)
class ProviderVerificationResponse:
    email: str | None
    email_status: Mapping[str, Any] | None
    raw_response: Mapping[str, Any] | None
    actual_cost_usd: float | None = None
    error_code: str | None = None


class EmailVerificationAdapter(Protocol):
    def verify(self, *, tool_id: str, inputs: Mapping[str, Any]) -> ProviderVerificationResponse:
        """Invoke one documented provider contract; implementations own parsing."""


@dataclass(frozen=True)
class NormalizedVerification:
    status: str
    provider_status: str | None
    provider_verdict: str | None
    provider_verified: bool | None
    provider_signals: Mapping[str, Any]
    reason_code: str


@dataclass(frozen=True)
class IdentityAssessment:
    status: str
    reasons: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    evidence_fingerprint: str
    can_verify_mailbox: bool


@dataclass(frozen=True)
class VerificationDecision:
    decision_status: str
    eligible_for_policy_approval: bool
    reason_code: str
