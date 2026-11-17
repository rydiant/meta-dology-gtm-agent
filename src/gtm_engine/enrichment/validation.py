"""Input and candidate validation for source-bounded email enrichment."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit

DEFAULT_PROVIDER_ORDER = ("findymail", "datagma", "prospeo")
MAX_ATTEMPTS = 3
ALLOWED_REQUEST_KEYS = {"contact_id", "company_id", "providers", "max_attempts"}
PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "outlook.com",
    "hotmail.com", "live.com", "icloud.com", "me.com", "aol.com", "proton.me",
    "protonmail.com", "mail.com", "gmx.com", "yandex.com",
}


def validate_request(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise ValueError("Enrichment request must be an object.")
    unknown = set(request) - ALLOWED_REQUEST_KEYS
    if unknown:
        raise ValueError(f"Unsupported enrichment request fields: {', '.join(sorted(unknown))}.")
    contact_id = request.get("contact_id")
    company_id = request.get("company_id")
    if not isinstance(contact_id, str) or not contact_id.strip():
        raise ValueError("contact_id is required.")
    if not isinstance(company_id, str) or not company_id.strip():
        raise ValueError("company_id is required.")
    attempts = request.get("max_attempts", MAX_ATTEMPTS)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= MAX_ATTEMPTS:
        raise ValueError("max_attempts must be an integer from 1 to 3.")
    providers = request.get("providers", list(DEFAULT_PROVIDER_ORDER))
    if not isinstance(providers, (list, tuple)) or not providers:
        raise ValueError("providers must be a non-empty ordered list.")
    if any(not isinstance(item, str) or not item.strip() for item in providers):
        raise ValueError("Each provider must be a non-empty provider identifier.")
    return {"contact_id": contact_id.strip(), "company_id": company_id.strip(),
            "providers": tuple(item.strip().casefold() for item in providers), "max_attempts": attempts}


def normalize_domain(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip().casefold().rstrip(".")
    if "://" in candidate:
        parsed = urlsplit(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        candidate = parsed.hostname.casefold().rstrip(".")
    if candidate.startswith("www."):
        candidate = candidate[4:]
    if len(candidate) > 253 or "/" in candidate or "@" in candidate or not re.fullmatch(
        r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", candidate
    ):
        return None
    return candidate


def input_fingerprint(provider_id: str, tool_id: str, inputs: dict[str, Any]) -> str:
    payload = json.dumps({"provider_id": provider_id, "tool_id": tool_id, "inputs": inputs},
                         sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    email = value.strip().casefold()
    if len(email) > 254 or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+\.[a-z]{2,63}", email):
        return None
    local, domain = email.rsplit("@", 1)
    if len(local) > 64 or normalize_domain(domain) != domain:
        return None
    return email


def normalize_person_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(value.casefold().split())
