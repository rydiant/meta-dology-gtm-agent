"""Single-candidate independent verification with production deny-by-default gates."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..enrichment.validation import input_fingerprint, normalize_email
from ..qualification.persistence import can_discover_contacts
from . import authorization, budget
from .eligibility import load_candidate_context, validate_candidate_context
from .models import BudgetReservation, NormalizedVerification, ProviderVerificationResponse, VerificationAuthorization
from .normalization import contains_sensitive_key, normalize_millionverifier, safe_raw_response
from .persistence import (
    POLICY_VERSION, claim_verification_request, find_existing_verification,
    finish_verification_request, save_verification_record, stable_hash,
)
from .providers import VerificationAuthenticationError, VerificationProviderError, VerificationRateLimited, VerificationTimeout
from .registry import get_verification_provider_registry
from .reporting import blocked, summarize_record
from .validation import validate_provider_inputs

MAX_AUTHORIZED_RUN_USD = 2.0


def _authorization_is_valid(auth: Any, scope: dict[str, Any]) -> bool:
    if not isinstance(auth, VerificationAuthorization):
        return False
    if auth.scope_fingerprint != authorization.fingerprint_scope(scope):
        return False
    if not isinstance(auth.authorization_ref, str) or not auth.authorization_ref.strip():
        return False
    if isinstance(auth.max_cost_usd, bool) or not isinstance(auth.max_cost_usd, (int, float)):
        return False
    if not (0 < auth.max_cost_usd <= MAX_AUTHORIZED_RUN_USD):
        return False
    try:
        expires = datetime.fromisoformat(auth.expires_at.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return False
    return expires.tzinfo is not None and expires > datetime.now(timezone.utc)


def _valid_cost(value: Any) -> bool:
    return value is not None and not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def _unknown(reason: str) -> NormalizedVerification:
    return NormalizedVerification("Unknown", None, None, None, {}, reason)


def verify_email_candidate(candidate_id: str, *, db_path: str | Path) -> dict[str, Any]:
    """Verify a stored Phase 7 candidate; caller identity and authorization flags are not accepted.

    The production registry has no adapter, price is unverified, the authorization
    boundary denies, the shared budget ledger is not wired, and contact discovery
    itself is denied. Tests mock those boundaries only on temporary databases.
    """
    context = load_candidate_context(candidate_id, db_path=db_path)
    if context is None:
        return blocked("candidate_not_found", candidate_id=candidate_id if isinstance(candidate_id, str) else None)
    if not can_discover_contacts(context["company_id"], db_path=db_path):
        return blocked("contact_eligibility_gate_denied", candidate_id=context["candidate_id"])
    eligible, reason = validate_candidate_context(context)
    if not eligible:
        return blocked(reason or "candidate_not_eligible", candidate_id=context["candidate_id"])

    registry = get_verification_provider_registry()
    spec = registry.spec
    if spec.provider_id != "millionverifier" or spec.tool_id != "millionverifier_verify_email":
        return blocked("unsupported_verification_provider_contract", candidate_id=context["candidate_id"])
    email = normalize_email(context["candidate_email"])
    inputs = {"email": email}
    if not validate_provider_inputs(spec, inputs):
        return blocked("required_provider_input_missing_or_invalid", candidate_id=context["candidate_id"])
    input_hash = input_fingerprint(spec.provider_id, spec.tool_id, inputs)
    identity = context["identity_assessment"]
    if not spec.price_verified or spec.verified_unit_price_usd is None:
        return blocked("verification_price_not_verified", candidate_id=context["candidate_id"])
    if not spec.enabled or registry.adapter is None:
        return blocked("verification_provider_disabled", candidate_id=context["candidate_id"])

    scope = {
        "operation": "email_verification", "candidate_id": context["candidate_id"],
        "contact_id": context["contact_id"], "company_id": context["company_id"],
        "provider_id": spec.provider_id, "tool_id": spec.tool_id,
        "input_fingerprint": input_hash, "evidence_fingerprint": identity.evidence_fingerprint,
    }
    auth = authorization.authorize_verification(scope=scope, db_path=db_path)
    if not _authorization_is_valid(auth, scope):
        return blocked("trusted_run_authorization_denied", candidate_id=context["candidate_id"])
    estimated = float(spec.verified_unit_price_usd)
    if estimated > auth.max_cost_usd:
        return blocked("authorized_run_budget_insufficient", candidate_id=context["candidate_id"])
    idempotency = stable_hash({
        "candidate_id": context["candidate_id"], "provider_id": spec.provider_id,
        "tool_id": spec.tool_id, "input_fingerprint": input_hash,
        "evidence_fingerprint": identity.evidence_fingerprint, "policy_version": POLICY_VERSION,
        "authorization_ref": auth.authorization_ref,
    })
    prior = find_existing_verification(idempotency, db_path=db_path)
    if prior is not None:
        return summarize_record(prior, reused=True)
    request_id = claim_verification_request(
        context=context, provider_id=spec.provider_id, tool_id=spec.tool_id,
        input_fingerprint=input_hash, idempotency_key=idempotency, db_path=db_path,
    )
    if request_id is None:
        return blocked("duplicate_or_interrupted_verification_request", candidate_id=context["candidate_id"])
    reservation = budget.reserve_shared_budget(
        authorization=auth, amount_usd=estimated, contact_id=context["contact_id"], db_path=db_path,
    )
    if not isinstance(reservation, BudgetReservation) or reservation.amount_usd < estimated:
        if isinstance(reservation, BudgetReservation):
            try:
                budget.settle_shared_budget(reservation=reservation, actual_cost_usd=0.0, db_path=db_path)
            except Exception:
                pass
        finish_verification_request(request_id, status="Failed", error_code="shared_enrichment_budget_unavailable", db_path=db_path)
        return blocked("shared_enrichment_budget_unavailable", candidate_id=context["candidate_id"])

    normalized = _unknown("provider_response_unavailable")
    raw_json = None
    error_code = None
    actual_cost = None
    try:
        response = registry.adapter.verify(tool_id=spec.tool_id, inputs=inputs)
        if not isinstance(response, ProviderVerificationResponse):
            raise TypeError("invalid_provider_response_type")
        if not _valid_cost(response.actual_cost_usd) and response.actual_cost_usd is not None:
            raise ValueError("invalid_provider_actual_cost")
        actual_cost = response.actual_cost_usd
        normalized = normalize_millionverifier(
            submitted_email=email, response_email=response.email, email_status=response.email_status,
        )
        if contains_sensitive_key(response.raw_response):
            normalized = _unknown("provider_raw_response_contains_credential_fields")
        try:
            raw_json = safe_raw_response(response.raw_response)
        except (TypeError, ValueError):
            normalized = _unknown("provider_raw_response_rejected_for_safe_retention")
            raw_json = None
            error_code = "unsafe_or_malformed_raw_response"
        if response.error_code is not None:
            normalized = _unknown("provider_reported_error")
            error_code = "provider_reported_error"
    except VerificationTimeout:
        normalized, error_code = _unknown("provider_timeout"), "provider_timeout"
    except VerificationRateLimited:
        normalized, error_code = _unknown("provider_rate_limited"), "provider_rate_limited"
    except VerificationAuthenticationError:
        normalized, error_code = _unknown("provider_authentication_failure"), "provider_authentication_failure"
    except VerificationProviderError:
        # Exception instances may carry provider text; persist only a fixed category.
        normalized, error_code = _unknown("provider_error"), "provider_error"
    except Exception as error:
        normalized, error_code = _unknown("provider_failure"), type(error).__name__[:80]

    try:
        budget.settle_shared_budget(reservation=reservation, actual_cost_usd=actual_cost, db_path=db_path)
    except Exception:
        normalized = _unknown("budget_reconciliation_failed")
        error_code = "budget_reconciliation_failed"

    record = save_verification_record(
        request_id=request_id, context=context, provider_id=spec.provider_id, tool_id=spec.tool_id,
        input_fingerprint=input_hash, idempotency_key=idempotency, normalized=normalized,
        raw_response_json=raw_json, estimated_cost_usd=estimated, actual_cost_usd=actual_cost,
        error_code=error_code, db_path=db_path,
    )
    result = summarize_record(record)
    result["reason_code"] = normalized.reason_code
    return result
