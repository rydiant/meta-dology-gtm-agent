"""Configurable persona priority and responsibility-aware role matching."""

from __future__ import annotations

import re


def _norm(value: str | None) -> str:
    return " ".join((value or "").casefold().replace("&", " and ").split())


def seniority_from_title(title: str | None) -> str | None:
    value = _norm(title)
    for pattern, label in (
        (r"\b(svp|senior vice president)\b", "Senior Vice President"),
        (r"\b(chief|ceo|president)\b", "Executive"),
        (r"\b(vp|vice president)\b", "Vice President"),
        (r"\b(head|founder|principal)\b", "Head / Founder"),
        (r"\bmanaging director\b", "Managing Director"),
        (r"\bdirector\b", "Director"),
        (r"\bsenior\b", "Senior"),
    ):
        if re.search(pattern, value):
            return label
    return None


def function_from_role(priority: str | None, responsibilities: str | None) -> str | None:
    value = _norm(responsibilities)
    if not value or "development" not in value and "redevelopment" not in value:
        return None
    return "Capital Markets / Investment" if priority == "priority_4" else "Real Estate Development"


def match_persona(title: str | None, responsibilities: str | None, allowed: list[str]) -> dict[str, object]:
    normalized_title = _norm(title)
    normalized_responsibilities = _norm(responsibilities)
    if not normalized_title:
        return {"match": None, "priority": None, "reason": "Job title is missing."}
    if not normalized_responsibilities:
        return {"match": None, "priority": None, "reason": "Relevant development responsibilities are not established."}
    executive_title = re.search(r"\b(founder|president|chief executive officer|ceo)\b", normalized_title)
    development_scope = any(term in normalized_responsibilities for term in (
        "real estate development", "development projects", "development strategy", "develop and redevelop",
        "development or redevelopment", "leads development", "oversees development", "development business",
        "development financing", "capital for development", "redevelopment",
    ))
    if not development_scope:
        if executive_title and any(term in normalized_responsibilities for term in ("development", "redevelopment")):
            return {"match": None, "priority": "priority_3", "reason": "Executive's active development responsibilities are unclear."}
        return {"match": False, "priority": None, "reason": "Documented responsibilities are not relevant to real estate development."}
    patterns = {
        "priority_1": r"\b(chief development officer|head of (real estate )?development|(svp|senior vice president|vp|vice president)\b.*\bdevelopment)\b",
        "priority_2": r"\b((managing )?director of development|development director)\b",
        "priority_3": r"^(president|chief executive officer|ceo|founder)$",
        "priority_4": r"\b(capital markets|investment)\b",
    }
    for priority in ("priority_1", "priority_2", "priority_3", "priority_4"):
        if priority not in allowed:
            continue
        if re.search(patterns[priority], normalized_title):
            if priority == "priority_3" and normalized_title in {"founder", "president", "ceo", "chief executive officer"} and not any(
                phrase in normalized_responsibilities for phrase in ("leads development", "oversees development", "development business", "development strategy")
            ):
                return {"match": None, "priority": priority, "reason": "Executive title is known, but active development involvement is unclear."}
            if priority == "priority_4" and not any(word in normalized_title for word in ("senior", "chief", "head", "managing director", "vp", "vice president")):
                return {"match": False, "priority": priority, "reason": "Capital or investment role does not meet seniority requirements."}
            return {"match": True, "priority": priority, "reason": "Title, seniority, and source-backed development responsibilities align."}
    if re.search(r"\b(it|information technology|human resources|hr|marketing)\b", normalized_title):
        return {"match": False, "priority": None, "reason": "Unrelated executive function."}
    return {"match": False, "priority": None, "reason": "Title is outside the configured target personas."}
