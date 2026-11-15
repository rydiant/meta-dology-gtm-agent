"""Input and source-reference validation for contact discovery."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit

PERSONA_PRIORITIES = {"priority_1", "priority_2", "priority_3", "priority_4"}


def validate_request(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Contact discovery input must be an object.")
    allowed = {"company_id", "target_personas", "max_contacts_per_company", "geography_filters"}
    if set(value) - allowed:
        raise ValueError("Contact discovery input contains unsupported or untrusted fields.")
    company_id = value.get("company_id")
    if not isinstance(company_id, str) or not company_id.strip():
        raise ValueError("An existing company_id is required.")
    personas = value.get("target_personas", ["priority_1", "priority_2", "priority_3", "priority_4"])
    if not isinstance(personas, list) or not personas or any(x not in PERSONA_PRIORITIES for x in personas):
        raise ValueError("target_personas must be a non-empty list of configured priority keys.")
    if len(set(personas)) != len(personas):
        raise ValueError("target_personas cannot contain duplicates.")
    limit = value.get("max_contacts_per_company", 3)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 3:
        raise ValueError("max_contacts_per_company must be an integer from 1 through 3.")
    geography = value.get("geography_filters", [])
    if not isinstance(geography, list) or any(not isinstance(x, str) or not x.strip() for x in geography):
        raise ValueError("geography_filters must be a list of non-empty strings.")
    return {
        "company_id": company_id.strip(),
        "target_personas": list(personas),
        "max_contacts_per_company": limit,
        "geography_filters": [x.strip() for x in geography],
    }


def valid_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value.strip())
        sensitive_keys = {"api_key", "apikey", "access_token", "token", "auth", "authorization", "password", "secret"}
        query_keys = {key.casefold().replace("-", "_") for key, _ in parse_qsl(parsed.query)}
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and not parsed.username and not parsed.password and not (query_keys & sensitive_keys))
    except ValueError:
        return False


def parse_iso_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        if "T" in value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return None
            return parsed.date()
        return date.fromisoformat(value)
    except ValueError:
        return None
