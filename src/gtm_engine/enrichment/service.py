"""Sequential, fail-closed email enrichment orchestration."""

from __future__ import annotations

import math
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..database import connect_database
from ..qualification import persistence as qualification_persistence
from . import authorization
from .budget import BudgetController
from .fallback import should_try_next_provider
from .models import ProviderResult, ProviderSpec
from .normalization import InvalidProviderResponse, normalize_candidate
from .providers import ProviderAuthenticationError, ProviderRateLimitedError, ProviderTimeoutError
from .rate_limit import ProviderRateLimiter, RateLimitUnavailable
from .reporting import summarize_run
from .registry import get_provider_registry
from .store import create_run, finish_run, read_run, record_event, reserve_attempt, settle_attempt
from .validation import input_fingerprint, normalize_domain, validate_request


_RATE_LIMITER = ProviderRateLimiter()
_BUDGET_CONTROLLER = BudgetController()


def _safe_linkedin_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if (parsed.scheme != "https" or parsed.hostname not in {"linkedin.com", "www.linkedin.com"}
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not parsed.path.startswith(("/in/", "/pub/"))):
        return None
    return f"https://www.linkedin.com{parsed.path.rstrip('/')}"


def _contact_snapshot(contact_id: str, company_id: str, *, db_path: str | Path) -> dict[str, Any] | None:
    with connect_database(db_path) as connection:
        row = connection.execute(
            """SELECT c.id AS contact_id, c.company_id, c.full_name, c.linkedin_url,
                      co.normalized_domain, co.company_name
               FROM contacts c JOIN companies co ON co.id = c.company_id
               WHERE c.id = ?""", (contact_id,),
        ).fetchone()
    if row is None:
        return None
    if row["company_id"] != company_id:
        raise ValueError("Contact does not belong to the requested company.")
    safe_profile = _safe_linkedin_url(row["linkedin_url"])
    if not isinstance(row["full_name"], str) or len(row["full_name"].split()) < 2:
        return {**dict(row), "linkedin_url": safe_profile,
                "company_domain": normalize_domain(row["normalized_domain"]), "identity_missing": True}
    return {**dict(row), "linkedin_url": safe_profile,
            "company_domain": normalize_domain(row["normalized_domain"]), "identity_missing": False}


def _provider_spec(provider_id: str, contact: dict[str, Any], registry) -> ProviderSpec | None:
    spec = registry.get_spec(provider_id)
    if spec is None:
        return None
    if provider_id == "findymail" and contact.get("linkedin_url"):
        return replace(spec, tool_id="findymail_find_from_business_profile", required_inputs=("linkedin_url",))
    return spec


def _inputs(provider_id: str, spec: ProviderSpec, contact: dict[str, Any]) -> dict[str, Any]:
    full_name = contact.get("full_name")
    domain = contact.get("company_domain")
    if provider_id == "findymail":
        if spec.tool_id == "findymail_find_from_business_profile":
            return {"linkedin_url": contact.get("linkedin_url")}
        return {"name": full_name, "domain": domain}
    if provider_id == "datagma":
        return {"full_name": full_name, "company_domain": domain}
    if provider_id == "prospeo":
        if contact.get("linkedin_url"):
            return {"linkedin_url": contact["linkedin_url"], "only_verified_email": True}
        return {"full_name": full_name, "company_website": domain, "only_verified_email": True}
    return {}


def _input_missing(spec: ProviderSpec, inputs: dict[str, Any]) -> bool:
    return any(inputs.get(name) is None or inputs.get(name) == "" for name in spec.required_inputs)


def _valid_result(result: Any) -> ProviderResult:
    if not isinstance(result, ProviderResult):
        raise InvalidProviderResponse("Provider adapter returned an unsupported response object.")
    if result.actual_cost_usd is not None and (
        isinstance(result.actual_cost_usd, bool) or not math.isfinite(result.actual_cost_usd) or result.actual_cost_usd < 0
    ):
        raise InvalidProviderResponse("Provider actual cost must be a finite nonnegative number or null.")
    if result.status not in {"success", "no_result", "failed", "timed_out", "rate_limited", "unavailable"}:
        return ProviderResult("failed", actual_cost_usd=result.actual_cost_usd,
                              error_code="malformed_provider_response")
    if result.payload is not None and not isinstance(result.payload, dict):
        return ProviderResult("failed", actual_cost_usd=result.actual_cost_usd,
                              error_code="malformed_provider_response")
    if result.status == "success" and result.payload is None:
        return ProviderResult("failed", actual_cost_usd=result.actual_cost_usd,
                              error_code="malformed_provider_response")
    return result


def enrich_contact_email(request: dict[str, Any], *, db_path: str | Path) -> dict[str, Any]:
    """Run the configured sequence only if trusted contact and spend authorization exists.

    There are no live adapters in the default provider registry. The production
    authorization boundary denies by default. Offline tests replace both gates
    only while operating on temporary databases.
    """
    normalized = validate_request(request)
    contact = _contact_snapshot(normalized["contact_id"], normalized["company_id"], db_path=db_path)
    if contact is None:
        raise ValueError("The requested contact_id does not exist in SQLite.")
    if contact.get("identity_missing") or contact.get("company_domain") is None:
        return {"status": "blocked", "stop_reason": "trusted_contact_name_or_company_domain_missing",
                "provider_invocations": 0, "candidates": [], "events": [], "deliverable": False}
    if not qualification_persistence.can_discover_contacts(normalized["company_id"], db_path=db_path):
        return {"status": "blocked", "stop_reason": "contact_eligibility_gate_denied",
                "provider_invocations": 0, "candidates": [], "events": [], "deliverable": False}
    registry = get_provider_registry()
    if any(registry.get_spec(provider_id) is None for provider_id in normalized["providers"]):
        raise ValueError("Provider sequence contains an unknown provider identifier.")
    scope = {
        "contact_id": normalized["contact_id"],
        "company_id": normalized["company_id"],
        "providers": list(normalized["providers"]),
        "max_attempts": normalized["max_attempts"],
        "contact_snapshot": {
            "full_name": contact["full_name"], "company_domain": contact["company_domain"],
            "linkedin_url": contact["linkedin_url"],
        },
    }
    auth = authorization.authorize_enrichment_run(
        contact_id=normalized["contact_id"], company_id=normalized["company_id"], scope=scope, db_path=db_path,
    )
    if not authorization.validate_authorization(auth, expected_scope=scope):
        return {"status": "blocked", "stop_reason": "trusted_run_authorization_denied",
                "provider_invocations": 0, "candidates": [], "events": [], "deliverable": False}
    run_id = str(uuid.uuid4())
    create_run(run_id=run_id, contact_id=normalized["contact_id"], company_id=normalized["company_id"],
               authorization=auth, max_attempts=normalized["max_attempts"], db_path=db_path)

    invocations = 0
    terminal_status = "completed"
    stop_reason = "provider_sequence_exhausted"
    for provider_id in normalized["providers"]:
        if invocations >= normalized["max_attempts"]:
            stop_reason = "attempt_limit_reached"
            terminal_status = "stopped"
            break
        spec = _provider_spec(provider_id, contact, registry)
        if spec is None:
            raise ValueError(f"Unsupported provider in configured sequence: {provider_id}.")
        adapter = registry.get_adapter(provider_id)
        inputs = _inputs(provider_id, spec, contact)
        fingerprint = input_fingerprint(provider_id, spec.tool_id, inputs)
        if _input_missing(spec, inputs):
            record_event(run_id=run_id, contact_id=contact["contact_id"], company_id=contact["company_id"],
                         provider_id=provider_id, tool_id=spec.tool_id, event_type="Skipped Missing Input",
                         reason_code="required_provider_input_missing", input_fingerprint=fingerprint, db_path=db_path)
            continue
        if not spec.price_verified or spec.verified_unit_price_usd is None:
            record_event(run_id=run_id, contact_id=contact["contact_id"], company_id=contact["company_id"],
                         provider_id=provider_id, tool_id=spec.tool_id, event_type="Skipped Unknown Price",
                         reason_code="price_not_verified", input_fingerprint=fingerprint, db_path=db_path)
        if not spec.enabled or adapter is None:
            record_event(run_id=run_id, contact_id=contact["contact_id"], company_id=contact["company_id"],
                         provider_id=provider_id, tool_id=spec.tool_id, event_type="Skipped Unavailable",
                         reason_code="no_enabled_adapter", input_fingerprint=fingerprint, db_path=db_path)
        if not spec.enabled or adapter is None or not spec.price_verified or spec.verified_unit_price_usd is None:
            continue
        try:
            _RATE_LIMITER.wait_turn(provider_id, spec.requests_per_second)
        except RateLimitUnavailable:
            record_event(run_id=run_id, contact_id=contact["contact_id"], company_id=contact["company_id"],
                         provider_id=provider_id, tool_id=spec.tool_id, event_type="Skipped Unavailable",
                         reason_code="rate_limit_unknown", input_fingerprint=fingerprint, db_path=db_path)
            continue
        reservation, reserve_reason = _BUDGET_CONTROLLER.reserve(
            run_id=run_id, contact_id=contact["contact_id"], company_id=contact["company_id"], provider=spec,
            input_fingerprint=fingerprint, db_path=db_path,
        )
        if reservation is None:
            event_type = "Duplicate Prevented" if reserve_reason == "duplicate_lookup" else "Stopped"
            record_event(run_id=run_id, contact_id=contact["contact_id"], company_id=contact["company_id"],
                         provider_id=provider_id, tool_id=spec.tool_id, event_type=event_type,
                         reason_code=reserve_reason or "reservation_failed", input_fingerprint=fingerprint, db_path=db_path)
            terminal_status = "stopped"
            stop_reason = reserve_reason
            break
        invocations += 1
        try:
            response = _valid_result(adapter.invoke(tool_id=spec.tool_id, inputs=inputs))
        except ProviderAuthenticationError:
            settle_attempt(
                attempt_id=reservation["id"], status="Failed", response_status="failed", error_code="provider_authentication",
                actual_cost_usd=None, candidate=None, contact_id=contact["contact_id"],
                company_id=contact["company_id"], db_path=db_path,
            )
            terminal_status, stop_reason = "needs_review", "provider_authentication_failure_cost_unreconciled"
            break
        except ProviderRateLimitedError:
            settle_attempt(attempt_id=reservation["id"], status="Rate Limited", response_status="rate_limited",
                           error_code="rate_limited", actual_cost_usd=None, candidate=None,
                           contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            terminal_status, stop_reason = "needs_review", "provider_rate_limit_cost_unreconciled"
            break
        except (ProviderTimeoutError, TimeoutError):
            settle_attempt(attempt_id=reservation["id"], status="Timed Out", response_status="timed_out",
                           error_code="timeout_cost_unknown", actual_cost_usd=None, candidate=None,
                           contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            terminal_status, stop_reason = "needs_review", "timeout_cost_unreconciled"
            break
        except Exception as error:
            settle_attempt(attempt_id=reservation["id"], status="Failed", response_status="failed",
                           error_code=type(error).__name__[:80], actual_cost_usd=None, candidate=None,
                           contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            terminal_status, stop_reason = "needs_review", "provider_failure_cost_unreconciled"
            break

        if response.status == "unavailable":
            # The adapter returned only after invocation; count and reserve it as an attempt.
            settlement = settle_attempt(attempt_id=reservation["id"], status="Failed", response_status="unavailable",
                                        error_code=response.error_code or "provider_unavailable_after_call",
                                        actual_cost_usd=response.actual_cost_usd, candidate=None,
                                        contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            if not settlement["cost_reconciled"]:
                terminal_status, stop_reason = "needs_review", "provider_cost_unreconciled"
                break
            continue
        if response.status == "rate_limited":
            settle_attempt(attempt_id=reservation["id"], status="Rate Limited", response_status=response.status,
                           error_code=response.error_code or "rate_limited", actual_cost_usd=response.actual_cost_usd,
                           candidate=None, contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            terminal_status, stop_reason = "stopped", "provider_rate_limited"
            break
        if response.status == "timed_out" and response.actual_cost_usd is None:
            settle_attempt(attempt_id=reservation["id"], status="Timed Out", response_status=response.status,
                           error_code=response.error_code or "timeout_cost_unknown", actual_cost_usd=None, candidate=None,
                           contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            terminal_status, stop_reason = "needs_review", "timeout_cost_unreconciled"
            break
        if response.status == "failed" and response.actual_cost_usd is None:
            settle_attempt(attempt_id=reservation["id"], status="Failed", response_status=response.status,
                           error_code=response.error_code or "provider_failure_cost_unknown", actual_cost_usd=None,
                           candidate=None, contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path)
            terminal_status, stop_reason = "needs_review", "provider_failure_cost_unreconciled"
            break

        candidate = None
        if response.status == "success" and response.payload is not None:
            try:
                candidate = normalize_candidate(response.payload, spec=spec, contact=contact,
                                                input_fingerprint=fingerprint)
            except InvalidProviderResponse:
                response = ProviderResult("failed", actual_cost_usd=response.actual_cost_usd,
                                          error_code="malformed_provider_response")
        if response.status == "no_result" or (response.status == "success" and candidate is None):
            attempt_status = "No Result"
        elif response.status == "failed":
            attempt_status = "Failed"
        elif response.status == "timed_out":
            attempt_status = "Timed Out"
        elif candidate and candidate.review_status == "Rejected":
            attempt_status = "Rejected"
        else:
            attempt_status = "Candidate"
        settlement = settle_attempt(
            attempt_id=reservation["id"], status=attempt_status, response_status=response.status,
            error_code=response.error_code, actual_cost_usd=response.actual_cost_usd,
            candidate=candidate, contact_id=contact["contact_id"], company_id=contact["company_id"], db_path=db_path,
        )
        if not settlement["cost_reconciled"]:
            terminal_status, stop_reason = "needs_review", "provider_cost_unreconciled_or_over_limit"
            break
        if any(event["reason_code"] == "conflicting_provider_results"
               for event in read_run(run_id, db_path=db_path)["events"]):
            terminal_status, stop_reason = "needs_review", "conflicting_provider_results"
            break
        if settlement["attempt_status"] == "Needs Review":
            terminal_status, stop_reason = "needs_review", "budget_or_cost_safety_stop"
            break
        try_next, decision_reason = should_try_next_provider(
            response_status=response.status, candidate=candidate, cost_reconciled=settlement["cost_reconciled"]
        )
        if candidate and candidate.review_status == "Needs Review" and candidate.identity_confirmed:
            terminal_status, stop_reason = "needs_review", "candidate_retained_for_human_review"
            break
        if try_next:
            # Rejected or ambiguous candidates remain in the audit record while
            # a separately authorized next provider may be considered.
            stop_reason = decision_reason
            continue
        terminal_status, stop_reason = "stopped", decision_reason
        break

    if terminal_status == "completed" and stop_reason == "provider_sequence_exhausted":
        stop_reason = "provider_sequence_exhausted"
    run_status = "Needs Review" if terminal_status == "needs_review" else (
        "Stopped" if terminal_status == "stopped" else "Completed"
    )
    finish_run(run_id, status=run_status, db_path=db_path)
    return summarize_run(run_id, status=terminal_status, stop_reason=stop_reason,
                         records=read_run(run_id, db_path=db_path))
