"""Research orchestration with company anchoring and conservative review routing."""

from __future__ import annotations

from pathlib import Path
from dataclasses import replace
from typing import Any, Iterable

from ..database import connect_database
from .duplicates import find_batch_duplicates, normalize_project_key
from .evidence import detect_source_conflicts, evidence_supports_project
from .identity import company_anchor_problems, developer_identity_problems
from .models import ProjectResearchInput, ProjectResearchRecord, ProjectResearchReport
from .normalization import normalize_project_record
from .providers import ProjectResearchProvider
from .validation import validate_research_input


def research_projects(
    request: ProjectResearchInput,
    provider: ProjectResearchProvider,
    *,
    db_path: str | Path | None = None,
    reviewed_project_keys: Iterable[tuple[str, str]] = (),
) -> ProjectResearchReport:
    validate_research_input(request)
    reviewer_approved = {normalize_project_key(name, location) for name, location in reviewed_project_keys}
    report = ProjectResearchReport(request)
    with connect_database(db_path) as connection:
        row = connection.execute("SELECT * FROM companies WHERE id = ?", (request.company_id,)).fetchone()
        company = dict(row) if row else None
        existing = [dict(item) for item in connection.execute(
            "SELECT id, project_name, project_location FROM projects WHERE company_id = ?",
            (request.company_id,),
        ).fetchall()]
    if company is None:
        report.errors.append({"code": "company_not_found", "message": "The supplied company_id does not exist."})
        return report
    anchor_problems = company_anchor_problems(request, company)
    if anchor_problems:
        report.errors.append({"code": "company_identity_mismatch", "message": "; ".join(anchor_problems)})
        return report
    raw_rows = provider.search_projects(request)
    if not isinstance(raw_rows, list):
        report.errors.append({"code": "invalid_provider_response", "message": "Provider response must be a list."})
        return report
    normalized: list[ProjectResearchRecord] = []
    for raw in raw_rows[:request.target_count]:
        try:
            record = normalize_project_record(raw)
        except (TypeError, ValueError) as error:
            report.errors.append({"code": "malformed_project_row", "message": str(error)})
            continue
        record = replace(
            record,
            reviewed=normalize_project_key(record.project_name, record.project_location) in reviewer_approved,
        )
        detected_conflicts = detect_source_conflicts(record)
        if detected_conflicts:
            record = replace(record, conflicting_information=tuple(dict.fromkeys(
                (*record.conflicting_information, *detected_conflicts)
            )))
        identity_problems = developer_identity_problems(request, record)
        if identity_problems:
            report.needs_review.append(_as_review(record, identity_problems))
            continue
        problems = _record_problems(record)
        if not record.reviewed:
            problems.append("Record has not been explicitly reviewed.")
        if not evidence_supports_project(record):
            problems.append("Evidence does not link the project to the anchored developer and its direct development role.")
        problems.extend(_request_filter_problems(request, record))
        if record.project_name and record.developer_company_name:
            claims = " ".join(item.claim_supported.casefold() for item in record.evidence)
            if record.project_name.casefold() not in claims or record.developer_company_name.casefold() not in claims:
                problems.append("source claims do not explicitly connect the project to the anchored developer")
        if problems or record.research_status == "needs_review":
            report.needs_review.append(_as_review(record, problems or ["Record is explicitly marked for review."]))
            continue
        normalized.append(record)
    duplicates = find_batch_duplicates(normalized)
    duplicate_indices = {index for index, _ in duplicates}
    for index, prior_index in duplicates:
        report.duplicates.append({"project_name": normalized[index].project_name,
                                  "duplicate_of_index": prior_index,
                                  "reason": "Exact normalized name and location match within batch."})
    by_name: dict[str, list[int]] = {}
    for index, record in enumerate(normalized):
        if index not in duplicate_indices and record.project_name:
            by_name.setdefault(normalize_project_key(record.project_name, None)[0], []).append(index)
    ambiguous_indices: set[int] = set()
    for indices in by_name.values():
        location_keys = {normalize_project_key(normalized[index].project_name, normalized[index].project_location)[1]
                         for index in indices}
        if len(indices) > 1 and len(location_keys) > 1:
            ambiguous_indices.update(indices)
    existing_keys = {normalize_project_key(item["project_name"], item["project_location"]): item for item in existing}
    existing_names = {normalize_project_key(item["project_name"], None)[0] for item in existing}
    for index, record in enumerate(normalized):
        if index in duplicate_indices:
            continue
        if index in ambiguous_indices:
            report.needs_review.append(_as_review(record, ["Same project name occurs with a different or uncertain location in this batch."]))
            continue
        key = normalize_project_key(record.project_name, record.project_location)
        if key in existing_keys:
            report.duplicates.append({"project_name": record.project_name,
                                      "existing_project_id": existing_keys[key]["id"],
                                      "reason": "Exact normalized name and location match in database."})
        elif key[0] in existing_names:
            report.needs_review.append(_as_review(record, ["A project with the same name but a different or unknown location exists."]))
        elif record.research_status == "historical":
            report.projects.append(record)
        else:
            report.projects.append(record)
    return report


def _record_problems(record: ProjectResearchRecord) -> list[str]:
    from .validation import validate_record
    problems = validate_record(record)
    if not record.project_location:
        problems.append("project location is unknown")
    if not record.project_type:
        problems.append("project type is unknown")
    if not record.project_stage:
        problems.append("project stage is unknown")
    if not record.project_status:
        problems.append("project status is unknown")
    return problems


def _request_filter_problems(request: ProjectResearchInput, record: ProjectResearchRecord) -> list[str]:
    problems: list[str] = []
    if request.geography and request.geography.casefold() not in {"united states", "us", "usa"}:
        location = (record.project_location or "").casefold()
        if request.geography.casefold() not in location:
            problems.append("project location does not verify the requested geography")
    if request.project_types and not any(
        wanted.casefold() in (record.project_type or "").casefold()
        or (record.project_type or "").casefold() in wanted.casefold()
        for wanted in request.project_types
    ):
        problems.append("project type does not match the requested project_types filter")
    if request.project_stages and not any(
        wanted.casefold() in (record.project_stage or "").casefold()
        or (record.project_stage or "").casefold() in wanted.casefold()
        for wanted in request.project_stages
    ):
        problems.append("project stage does not match the requested project_stages filter")
    return problems


def _as_review(record: ProjectResearchRecord, reasons: list[str]) -> ProjectResearchRecord:
    return ProjectResearchRecord(
        **{**record.__dict__, "research_status": "needs_review",
           "missing_information": tuple(dict.fromkeys((*record.missing_information, *reasons))),
           "reviewed": False}
    )
