"""Conservative MillionVerifier response normalization and safe raw retention."""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping

from ..enrichment.validation import normalize_email
from .models import NormalizedVerification

INVALID = {"invalid", "do_not_mail", "spamtrap", "abuse"}
RISKY = {"catch_all", "valid_catch_all", "disposable"}
RISKY_VERDICTS = {"send_with_caution", "verify_next", "hold"}
STATUSES = {"valid", "invalid", "catch_all", "valid_catch_all", "unknown", "do_not_mail", "spamtrap", "abuse", "disposable"}
VERDICTS = {"send", "send_with_caution", "verify_next", "hold", "drop"}
BOOLEAN_SIGNALS = {"catch_all", "disposable", "role_based", "free_email", "abuse", "spamtrap", "suspect", "valid"}
DELIVERABILITY = {"high", "medium", "low", "unknown"}
MX_CLASSES = {"consumer_mailbox", "workspace_mailbox", "security_gateway", "on_prem", "unknown"}
SENSITIVE_KEY = re.compile(r"(api.?key|secret|token|password|authorization|credential|cookie)", re.I)
BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
SECRET_PAIR = re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|token|password|secret)\b(\s*[:=]\s*)[^\s,&]+")


def normalize_millionverifier(*, submitted_email: str, response_email: str | None,
                              email_status: Mapping[str, Any] | None) -> NormalizedVerification:
    submitted = normalize_email(submitted_email)
    returned = normalize_email(response_email)
    if submitted is None or returned != submitted or not isinstance(email_status, Mapping):
        return NormalizedVerification("Unknown", None, None, None, {}, "missing_or_mismatched_provider_email")
    raw_status = email_status.get("status")
    raw_verdict = email_status.get("verdict")
    status = raw_status.casefold().replace("-", "_").replace(" ", "_") if isinstance(raw_status, str) else None
    verdict = raw_verdict.casefold().replace("-", "_").replace(" ", "_") if isinstance(raw_verdict, str) else None
    verified = email_status.get("verified") if isinstance(email_status.get("verified"), bool) else None
    if status not in STATUSES or verdict not in VERDICTS or not isinstance(email_status.get("verified"), bool):
        return NormalizedVerification("Unknown", status, verdict, verified, {}, "unsupported_or_malformed_provider_classification")
    if "confidence" in email_status:
        confidence = email_status["confidence"]
        if confidence is not None and (isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not math.isfinite(confidence)):
            return NormalizedVerification("Unknown", status, verdict, verified, {}, "malformed_provider_confidence")
    if "reasons" in email_status and (not isinstance(email_status["reasons"], list)
                                      or not all(isinstance(item, str) for item in email_status["reasons"])):
        return NormalizedVerification("Unknown", status, verdict, verified, {}, "malformed_provider_reasons")
    if "signals" in email_status and not isinstance(email_status["signals"], Mapping):
        return NormalizedVerification("Unknown", status, verdict, verified, {}, "malformed_provider_signals")
    signals = email_status.get("signals") or {}
    safe_signals = {}
    for key, value in signals.items():
        if key in BOOLEAN_SIGNALS:
            valid_type = value is None or isinstance(value, bool)
        elif key == "deliverability":
            valid_type = value is None or (isinstance(value, str) and value in DELIVERABILITY)
        elif key == "mx_class":
            valid_type = value is None or (isinstance(value, str) and value in MX_CLASSES)
        elif key in {"mx_provider", "mx_record"}:
            valid_type = value is None or isinstance(value, str)
        elif key == "fraud_score":
            valid_type = value is None or (not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value))
        else:
            valid_type = False
        if not valid_type:
            return NormalizedVerification("Unknown", status, verdict, verified, {}, "unsupported_or_malformed_provider_signal")
        if key in BOOLEAN_SIGNALS or key in {"deliverability", "mx_class", "mx_provider", "mx_record", "fraud_score"}:
            safe_signals[key] = value

    if status in INVALID or verdict == "drop":
        return NormalizedVerification("Invalid", status, verdict, verified, safe_signals, "provider_explicitly_invalid")
    if status in RISKY or verdict in RISKY_VERDICTS:
        return NormalizedVerification("Risky", status, verdict, verified, safe_signals, "provider_reports_uncertainty_or_risk")
    if any(safe_signals.get(key) is True for key in ("catch_all", "disposable", "role_based", "abuse", "spamtrap", "suspect")):
        return NormalizedVerification("Risky", status, verdict, verified, safe_signals, "provider_risk_signal_present")
    if status == "valid" and verified is True and verdict == "send":
        return NormalizedVerification("Valid", status, verdict, verified, safe_signals, "explicit_valid_verified_send")
    return NormalizedVerification("Unknown", status, verdict, verified, safe_signals, "provider_classification_insufficient")


def safe_raw_response(value: Mapping[str, Any] | None, *, max_bytes: int = 32768) -> str | None:
    """Retain a bounded JSON response with credential fields redacted."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("Provider raw response must be an object or null.")

    def scrub(item: Any) -> Any:
        if isinstance(item, Mapping):
            result = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    continue
                result[key] = "[REDACTED]" if SENSITIVE_KEY.search(key) else scrub(child)
            return result
        if isinstance(item, (list, tuple)):
            return [scrub(child) for child in item]
        if isinstance(item, str):
            return SECRET_PAIR.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", BEARER.sub("Bearer [REDACTED]", item))
        if item is None or isinstance(item, (str, bool, int)):
            return item
        if isinstance(item, float) and math.isfinite(item):
            return item
        raise ValueError("Provider response contains a non-JSON value.")

    encoded = json.dumps(scrub(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError("Provider response exceeds the safe retention limit.")
    return encoded


def contains_sensitive_key(value: Any) -> bool:
    """Detect credential-bearing response fields before retaining a provider result."""
    if isinstance(value, Mapping):
        return any(
            (isinstance(key, str) and bool(SENSITIVE_KEY.search(key)))
            or contains_sensitive_key(child)
            for key, child in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_sensitive_key(child) for child in value)
    return False
