"""Normalization helpers for matching without erasing entity boundaries."""

from __future__ import annotations

import unicodedata
import re
from urllib.parse import urlsplit


def normalize_name(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def normalize_domain(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().casefold().rstrip(".")
    try:
        parsed = urlsplit(raw if "://" in raw else "//" + raw)
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            return None
        _ = parsed.port
        host = parsed.hostname
        if not host or parsed.username or parsed.password:
            return None
        host = host.rstrip(".").removeprefix("www.")
        # IDNA is applied label by label; no parent-domain/eTLD collapsing occurs.
        result = ".".join(label.encode("idna").decode("ascii") for label in host.split("."))
    except (UnicodeError, ValueError):
        return None
    if len(result) > 253 or any(not label or len(label) > 63 for label in result.split(".")):
        return None
    if not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})", result):
        return None
    return result


def normalize_profile(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        return f"{host}{parsed.path.rstrip('/')}/".casefold()
    except ValueError:
        return None
