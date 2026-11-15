"""Conservative contact deduplication without merging same-name people."""

from __future__ import annotations

from typing import Any

from .normalization import normalize_identity, normalize_profile_url


def partition_duplicates(candidates: list[dict[str, Any]], existing_contacts: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    existing = {
        normalize_profile_url(item.get("linkedin_url")): item
        for item in (existing_contacts or [])
        if normalize_profile_url(item.get("linkedin_url"))
    }
    seen_profiles: dict[str, dict[str, Any]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    unique: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    for candidate in candidates:
        profile = normalize_profile_url(candidate.get("profile_url"))
        name = normalize_identity(candidate.get("full_name"))
        if profile and profile in existing:
            previous_name = normalize_identity(existing[profile].get("full_name"))
            if previous_name and previous_name == name:
                candidate["research_status"] = "Duplicate"
                candidate["relevance_reason"] = "The same profile URL and name are already stored for this company."
                duplicates.append(candidate)
            else:
                candidate["research_status"] = "Needs Review"
                candidate["conflicting_information"] = sorted(set(candidate.get("conflicting_information", [])) | {"Stored profile URL is associated with a different or unknown name."})
                unique.append(candidate)
            continue
        if profile and profile in seen_profiles:
            first = seen_profiles[profile]
            if normalize_identity(first.get("full_name")) != name:
                for item in (first, candidate):
                    item["research_status"] = "Needs Review"
                    item["conflicting_information"] = sorted(set(item.get("conflicting_information", [])) | {"One profile URL is associated with conflicting names."})
                unique.append(candidate)
            else:
                first["source_urls"] = sorted(set(first.get("source_urls", [])) | set(candidate.get("source_urls", [])))
                first["evidence"] = list({item["source_url"]: item for item in first.get("evidence", []) + candidate.get("evidence", [])}.values())
                first["conflicting_information"] = sorted(set(first.get("conflicting_information", [])) | set(candidate.get("conflicting_information", [])))
                first["missing_information"] = sorted(set(first.get("missing_information", [])) | set(candidate.get("missing_information", [])))
                if candidate.get("research_status") != "Accepted":
                    first["research_status"] = "Needs Review"
                candidate["research_status"] = "Duplicate"
                candidate["relevance_reason"] = "Repeated provider result with the same verified profile URL."
                duplicates.append(candidate)
            continue
        if name:
            by_name.setdefault(name, []).append(candidate)
        if profile:
            seen_profiles[profile] = candidate
        unique.append(candidate)
    for same_name in by_name.values():
        distinct_profiles = {normalize_profile_url(item.get("profile_url")) for item in same_name}
        if len(same_name) > 1 and len(distinct_profiles) > 1:
            for item in same_name:
                item["research_status"] = "Needs Review"
                item["conflicting_information"] = sorted(set(item.get("conflicting_information", [])) | {"Same-name identity collision; distinct profile URLs were not merged."})
    return unique, duplicates
