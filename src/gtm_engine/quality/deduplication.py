"""Deterministic duplicate flags; this module never merges or deletes rows."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .normalization import normalize_domain, normalize_name, normalize_profile


def company_duplicate_flags(companies: list[dict[str, Any]], relationships: list[dict[str, Any]] | None = None) -> dict[str, tuple[str, str]]:
    relationships = relationships or []
    related_pairs: set[frozenset[str]] = set()
    same_entity_pairs: set[frozenset[str]] = set()
    for row in relationships:
        left, right = row.get("company_id"), row.get("related_company_id")
        if left and right:
            pair = frozenset((str(left), str(right)))
            related_pairs.add(pair)
            if row.get("same_legal_entity") is True:
                same_entity_pairs.add(pair)
    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for row in companies:
        ident = str(row.get("id"))
        name = normalize_name(row.get("normalized_name") or row.get("company_name"))
        domain = normalize_domain(row.get("normalized_domain") or row.get("company_website"))
        if name and domain:
            groups[(name, domain)].append(ident)
    flags: dict[str, tuple[str, str]] = {}
    for ids in groups.values():
        if len(ids) < 2:
            continue
        pairs = [frozenset((a, b)) for i, a in enumerate(ids) for b in ids[i + 1:]]
        confirmed_ids = {ident for pair in pairs if pair in same_entity_pairs for ident in pair}
        documented_distinction = any(pair in related_pairs and pair not in same_entity_pairs for pair in pairs)
        for ident in ids:
            if ident in confirmed_ids:
                flags[ident] = ("Confirmed Duplicate", "Source-backed identity evidence confirms the same legal entity.")
            else:
                why = ("Matching name/domain but a documented relationship preserves separate legal entities."
                       if documented_distinction else
                       "Matching normalized name/domain is a potential duplicate; legal-entity identity needs source evidence.")
                flags[ident] = "Possible Duplicate / Needs Review", why
    by_domain: dict[str, list[str]] = defaultdict(list)
    for row in companies:
        domain = normalize_domain(row.get("normalized_domain") or row.get("company_website"))
        if domain:
            by_domain[domain].append(str(row.get("id")))
    for domain_ids in by_domain.values():
        if len(domain_ids) > 1:
            for ident in domain_ids:
                flags.setdefault(ident, ("Possible Duplicate / Needs Review",
                                         "Shared domain alone does not establish that records are the same legal entity."))
    return flags


def contact_duplicate_flags(contacts: list[dict[str, Any]]) -> dict[str, tuple[str, str]]:
    exact: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    names: dict[tuple[str, str], list[str]] = defaultdict(list)
    for row in contacts:
        ident = str(row.get("id"))
        company = str(row.get("company_id"))
        name = normalize_name(row.get("full_name"))
        profile = normalize_profile(row.get("linkedin_url"))
        if name:
            names[(company, name)].append(ident)
        if name and profile:
            exact[(company, name, profile)].append(ident)
    flags: dict[str, tuple[str, str]] = {}
    for ids in exact.values():
        if len(ids) > 1:
            for ident in ids:
                flags[ident] = ("Confirmed Duplicate", "Same company, normalized name, and supported profile or verified email identifier.")
    for ids in names.values():
        if len(ids) > 1:
            for ident in ids:
                flags.setdefault(ident, ("Possible Duplicate / Needs Review",
                                         "Same-name collision; distinct people are not merged without a supported identity identifier."))
    return flags
