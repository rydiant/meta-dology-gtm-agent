"""Strict normalization of documented provider response fields."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Mapping

from .models import EmailCandidate, ProviderSpec
from .validation import PERSONAL_DOMAINS, normalize_domain, normalize_email, normalize_person_name


class InvalidProviderResponse(ValueError):
    pass


def _provider_name(payload: Mapping[str, Any]) -> str | None:
    full_name = payload.get("full_name")
    if isinstance(full_name, str) and full_name.strip():
        return full_name.strip()
    first = payload.get("first_name")
    last = payload.get("last_name")
    if isinstance(first, str) and isinstance(last, str) and first.strip() and last.strip():
        return f"{first.strip()} {last.strip()}"
    return None


def _email_status(payload: Mapping[str, Any]) -> str | None:
    allowed = {"valid", "invalid", "catch_all", "valid_catch_all", "unknown", "do_not_mail",
               "spamtrap", "abuse", "disposable", "send", "send_with_caution", "verify_next", "hold", "drop"}
    status = payload.get("email_status")
    if isinstance(status, str):
        normalized = status.casefold().replace("-", "_").replace(" ", "_")
        return normalized if normalized in allowed else "unknown_provider_status"
    if isinstance(status, Mapping):
        for key in ("status", "verdict"):
            value = status.get(key)
            if isinstance(value, str):
                normalized = value.casefold().replace("-", "_").replace(" ", "_")
                if normalized in allowed:
                    return normalized
    return None


def normalize_candidate(
    payload: Any,
    *,
    spec: ProviderSpec,
    contact: Mapping[str, Any],
    input_fingerprint: str,
) -> EmailCandidate | None:
    if not isinstance(payload, Mapping):
        raise InvalidProviderResponse("Provider response must be an object.")
    email = normalize_email(payload.get("email"))
    if email is None:
        raw_email = payload.get("email")
        if raw_email in (None, ""):
            return None
        return EmailCandidate(None, "Rejected", _email_status(payload),
                              "invalid_email_syntax", _provenance(spec, payload, input_fingerprint))

    expected_domain = normalize_domain(contact.get("company_domain"))
    email_domain = email.rsplit("@", 1)[1]
    provider_domain_value = payload.get("company_domain")
    provider_domain = normalize_domain(provider_domain_value) if provider_domain_value else None
    provider_status = (_email_status(payload) or "").casefold()
    if provider_status in {"invalid", "drop", "do_not_mail", "spamtrap", "abuse", "disposable"}:
        return EmailCandidate(None, "Rejected", provider_status,
                              "provider_marked_email_invalid_or_unsafe", _provenance(spec, payload, input_fingerprint))
    if email_domain in PERSONAL_DOMAINS:
        return EmailCandidate(None, "Rejected", _email_status(payload),
                              "personal_email_domain", _provenance(spec, payload, input_fingerprint))
    if expected_domain is None or email_domain != expected_domain:
        return EmailCandidate(None, "Rejected", _email_status(payload),
                              "email_domain_mismatch", _provenance(spec, payload, input_fingerprint))
    if provider_domain_value and provider_domain != expected_domain:
        return EmailCandidate(None, "Rejected", _email_status(payload),
                              "provider_company_mismatch", _provenance(spec, payload, input_fingerprint))

    returned_name = _provider_name(payload)
    expected_name = normalize_person_name(contact.get("full_name"))
    if returned_name is None or expected_name is None:
        identity_confirmed = False
        reason = "provider_identity_missing; candidate retained for human review"
    elif normalize_person_name(returned_name) != expected_name:
        return EmailCandidate(None, "Rejected", _email_status(payload),
                              "provider_person_mismatch", _provenance(spec, payload, input_fingerprint))
    else:
        identity_confirmed = True
        reason = "provider_person_name_and_company_domain_match; email remains unverified"

    return EmailCandidate(email, "Needs Review", _email_status(payload), reason,
                          _provenance(spec, payload, input_fingerprint), identity_confirmed)


def _provenance(spec: ProviderSpec, payload: Mapping[str, Any], input_fingerprint: str) -> dict[str, Any]:
    reference = payload.get("provider_reference")
    if not isinstance(reference, str) or len(reference) > 128 or not re.fullmatch(r"[A-Za-z0-9._:-]+", reference):
        reference = None
    return {
        "provider_id": spec.provider_id,
        "tool_id": spec.tool_id,
        "input_fingerprint": input_fingerprint,
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "provider_reference": reference,
    }
