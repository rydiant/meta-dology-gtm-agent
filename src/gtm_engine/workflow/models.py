"""Typed, authorization-neutral contracts for the main GTM workflow."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


class ExecutionMode(StrEnum):
    PRODUCTION = "production"
    OFFLINE_DRY_RUN = "offline_dry_run"
    SYNTHETIC_TEST = "synthetic_test"


class WorkflowState(StrEnum):
    PENDING = "Pending"
    PROCESSING = "Processing"
    COMPLETED = "Completed"
    NEEDS_REVIEW = "Needs Review"
    FAILED = "Failed"


class StageId(StrEnum):
    COMPANY_DISCOVERY = "company_discovery"
    PROJECT_RESEARCH = "project_research"
    ICP_QUALIFICATION = "icp_qualification"
    HUMAN_APPROVAL = "human_approval"
    CONTACT_DISCOVERY = "contact_discovery"
    EMAIL_ENRICHMENT = "email_enrichment"
    EMAIL_VERIFICATION = "email_verification"
    DATA_QUALITY = "data_quality"
    CSV_EXPORT = "csv_export"


class ErrorCategory(StrEnum):
    INVALID_REQUEST = "invalid_request"
    MISSING_STAGE_INPUT = "missing_required_stage_input"
    UNAUTHORIZED_STAGE = "unauthorized_stage"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    EVIDENCE_INSUFFICIENT = "evidence_insufficient"
    CONTRACT_MISMATCH = "contract_mismatch"
    INTERNAL_ERROR = "unexpected_internal_error"
    PERSISTENCE_ERROR = "persistence_error"


_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_STATE_NAMES = {value.casefold(): value for value in _STATES.values()}
_REGIONS = {
    value.casefold(): value for value in (
        "Northeast", "New England", "Mid-Atlantic", "Southeast", "Midwest", "Great Lakes",
        "South", "Southwest", "Mountain West", "West", "Pacific Northwest", "Pacific",
        "Central US", "Western US", "Eastern US", "Southern US", "Northern US", "Midwestern US",
    )
}


@dataclass(frozen=True)
class TargetGeography:
    """US-wide, a US state, or a known US region target."""

    value: str = "United States"

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value.strip():
            raise ValueError("Geography must be United States, a US state, or a recognized US region.")
        raw = self.value.strip()
        folded = raw.casefold()
        if folded in {"us", "usa", "united states", "united states of america"}:
            canonical = "United States"
        elif raw.upper() in _STATES:
            canonical = _STATES[raw.upper()]
        elif folded in _STATE_NAMES:
            canonical = _STATE_NAMES[folded]
        elif folded in _REGIONS:
            canonical = _REGIONS[folded]
        else:
            raise ValueError("Geography must be United States, a US state, or a recognized US region.")
        object.__setattr__(self, "value", canonical)


@dataclass(frozen=True)
class ICPConfigurationReference:
    """Reference to an approved rules file, not caller-defined qualification overrides."""

    path: str = "config/qualification-rules.json"

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.strip():
            raise ValueError("ICP configuration reference must be a non-empty path.")
        object.__setattr__(self, "path", self.path.strip())

    def resolve(self, repository_root: str | Path) -> Path:
        root = Path(repository_root).resolve()
        candidate = Path(self.path)
        if not candidate.is_absolute():
            candidate = root / candidate
        candidate = candidate.resolve()
        config_root = (root / "config").resolve()
        try:
            candidate.relative_to(config_root)
        except ValueError as error:
            raise ValueError("ICP configuration must be referenced from the repository config directory.") from error
        if candidate.suffix.casefold() != ".json" or not candidate.is_file():
            raise ValueError("ICP configuration reference must identify an existing JSON file under config/.")
        return candidate


@dataclass(frozen=True)
class WorkflowRequest:
    geography: TargetGeography
    target_company_count: int
    icp_config: ICPConfigurationReference = field(default_factory=ICPConfigurationReference)
    execution_mode: ExecutionMode = ExecutionMode.OFFLINE_DRY_RUN
    project_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.geography, TargetGeography):
            raise ValueError("geography must be a TargetGeography.")
        if isinstance(self.target_company_count, bool) or not isinstance(self.target_company_count, int) or self.target_company_count <= 0:
            raise ValueError("target_company_count must be a positive integer.")
        if not isinstance(self.icp_config, ICPConfigurationReference):
            raise ValueError("icp_config must be an ICPConfigurationReference.")
        if not isinstance(self.execution_mode, ExecutionMode):
            raise ValueError("execution_mode must be an ExecutionMode.")
        if not isinstance(self.project_types, (tuple, list)) or any(
            not isinstance(item, str) or not item.strip() for item in self.project_types
        ):
            raise ValueError("project_types must be a sequence of non-empty strings.")
        object.__setattr__(self, "project_types", tuple(item.strip() for item in self.project_types))


@dataclass(frozen=True)
class StageInput:
    workflow_id: str
    stage_id: StageId
    company_id: str | None
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not self.workflow_id.strip():
            raise ValueError("workflow_id is required.")
        if self.stage_id == StageId.COMPANY_DISCOVERY and self.company_id is not None:
            raise ValueError("Company discovery is workflow-scoped and must not use a company_id.")
        object.__setattr__(self, "payload", dict(self.payload))


@dataclass(frozen=True)
class StageOutput:
    stage_id: StageId
    record_ids: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    snapshot_fingerprint: str | None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "record_ids", tuple(self.record_ids))
        object.__setattr__(self, "evidence_refs", tuple(self.evidence_refs))
        object.__setattr__(self, "attributes", dict(self.attributes))


_REQUIRED_OUTPUT_ATTRIBUTES: dict[StageId, frozenset[str]] = {
    StageId.COMPANY_DISCOVERY: frozenset({"persisted_company_ids"}),
    StageId.PROJECT_RESEARCH: frozenset({"project_ids"}),
    StageId.ICP_QUALIFICATION: frozenset({"proposal_ids", "rules_fingerprint"}),
    StageId.HUMAN_APPROVAL: frozenset({"decision_ids", "authenticated_reviewer_refs"}),
    StageId.CONTACT_DISCOVERY: frozenset({"contact_ids"}),
    StageId.EMAIL_ENRICHMENT: frozenset({"candidate_ids", "provider_provenance"}),
    StageId.EMAIL_VERIFICATION: frozenset({"verification_record_ids", "policy_version"}),
    StageId.DATA_QUALITY: frozenset({"qa_snapshot_fingerprint"}),
    StageId.CSV_EXPORT: frozenset({"manifest_id", "file_hashes"}),
}


def output_contract_errors(stage_id: StageId, output: StageOutput | None) -> tuple[str, ...]:
    if output is None:
        return ("A Completed stage requires a StageOutput.",)
    problems: list[str] = []
    if output.stage_id != stage_id:
        problems.append("Stage output identifier does not match the stage.")
    if not output.record_ids or any(not isinstance(item, str) or not item.strip() for item in output.record_ids):
        problems.append("Completed output must reference at least one persisted record.")
    valid_record_ids = all(isinstance(item, str) and item.strip() for item in output.record_ids)
    if valid_record_ids and len(set(output.record_ids)) != len(output.record_ids):
        problems.append("Completed output must not repeat record identifiers.")
    if not output.evidence_refs or any(not isinstance(item, str) or not item.strip() for item in output.evidence_refs):
        problems.append("Completed output must retain evidence references.")
    if not isinstance(output.snapshot_fingerprint, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", output.snapshot_fingerprint):
        problems.append("Completed output must include a SHA-256 snapshot fingerprint.")
    missing = _REQUIRED_OUTPUT_ATTRIBUTES[stage_id] - set(output.attributes)
    if missing:
        problems.append("Completed output is missing required stage attributes: " + ", ".join(sorted(missing)))
    for key in _REQUIRED_OUTPUT_ATTRIBUTES[stage_id] & set(output.attributes):
        value = output.attributes[key]
        if value is None or value == "" or value == [] or value == {} or value == ():
            problems.append(f"Completed output has an empty required stage attribute: {key}.")
    identity_attribute = {
        StageId.COMPANY_DISCOVERY: "persisted_company_ids",
        StageId.PROJECT_RESEARCH: "project_ids",
        StageId.ICP_QUALIFICATION: "proposal_ids",
        StageId.HUMAN_APPROVAL: "decision_ids",
        StageId.CONTACT_DISCOVERY: "contact_ids",
        StageId.EMAIL_ENRICHMENT: "candidate_ids",
        StageId.EMAIL_VERIFICATION: "verification_record_ids",
    }.get(stage_id)
    if identity_attribute and identity_attribute in output.attributes:
        values = output.attributes[identity_attribute]
        if not isinstance(values, (list, tuple)) or any(not isinstance(item, str) or not item.strip() for item in values):
            problems.append(f"Completed output attribute {identity_attribute} must contain non-empty record IDs.")
        elif set(values) != set(output.record_ids):
            problems.append(f"Completed output attribute {identity_attribute} must match record_ids.")
    fingerprint_attributes = {"rules_fingerprint", "qa_snapshot_fingerprint"} & set(output.attributes)
    for key in fingerprint_attributes:
        value = output.attributes[key]
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
            problems.append(f"Completed output attribute {key} must be a SHA-256 fingerprint.")
        elif key == "qa_snapshot_fingerprint" and value != output.snapshot_fingerprint:
            problems.append("QA output fingerprint must match the stage snapshot fingerprint.")
    if "file_hashes" in output.attributes:
        hashes = output.attributes["file_hashes"]
        if not isinstance(hashes, Mapping) or not hashes or any(
            not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value)
            for value in hashes.values()
        ):
            problems.append("Completed export output must include SHA-256 hashes for its files.")
    if "provider_provenance" in output.attributes:
        provenance = output.attributes["provider_provenance"]
        if not isinstance(provenance, (Mapping, list, tuple)) or not provenance:
            problems.append("Completed enrichment output must include provider provenance.")
    return tuple(problems)


@dataclass(frozen=True)
class WorkflowError:
    category: ErrorCategory
    code: str
    message: str
    stage_id: StageId | None = None
    retryable: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "message", sanitize_message(self.message))


@dataclass(frozen=True)
class ReviewRequiredResult:
    stage_id: StageId
    reason_code: str
    explanation: str
    required_information: tuple[str, ...] = ()


@dataclass(frozen=True)
class StageOutcome:
    stage_id: StageId
    state: WorkflowState
    stage_input: StageInput
    output: StageOutput | None = None
    errors: tuple[WorkflowError, ...] = ()
    review: ReviewRequiredResult | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if self.stage_id != self.stage_input.stage_id:
            raise ValueError("Stage outcome and stage input identifiers must match.")
        if self.state == WorkflowState.COMPLETED:
            problems = output_contract_errors(self.stage_id, self.output)
            if problems:
                raise ValueError("Completed stage violates its output contract: " + "; ".join(problems))


@dataclass(frozen=True)
class WorkflowResult:
    workflow_id: str
    state: WorkflowState
    request: WorkflowRequest
    stages: tuple[StageOutcome, ...]
    errors: tuple[WorkflowError, ...] = ()
    persisted: bool = False

    def __post_init__(self) -> None:
        if self.state == WorkflowState.COMPLETED:
            if len(self.stages) != len(tuple(StageId)) or any(
                item.state != WorkflowState.COMPLETED for item in self.stages
            ) or tuple(item.stage_id for item in self.stages) != tuple(StageId) or self.errors:
                raise ValueError("A workflow cannot complete until every defined stage is Completed.")

    def as_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "state": self.state.value,
            "persisted": self.persisted,
            "request": {
                "geography": self.request.geography.value,
                "target_company_count": self.request.target_company_count,
                "icp_config": self.request.icp_config.path,
                "execution_mode": self.request.execution_mode.value,
                "project_types": list(self.request.project_types),
            },
            "stages": [
                {
                    "stage_id": item.stage_id.value,
                    "state": item.state.value,
                    "company_id": item.stage_input.company_id,
                    "input": dict(item.stage_input.payload),
                    "output": _output_dict(item.output),
                    "errors": [_error_dict(error) for error in item.errors],
                    "review": asdict(item.review) if item.review else None,
                    "note": item.note,
                }
                for item in self.stages
            ],
            "errors": [_error_dict(error) for error in self.errors],
        }


def _output_dict(value: StageOutput | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {
        "stage_id": value.stage_id.value,
        "record_ids": list(value.record_ids),
        "evidence_refs": list(value.evidence_refs),
        "snapshot_fingerprint": value.snapshot_fingerprint,
        "attributes": dict(value.attributes),
    }


def _error_dict(value: WorkflowError) -> dict[str, Any]:
    return {"category": value.category.value, "code": value.code,
            "message": value.message, "stage_id": value.stage_id.value if value.stage_id else None,
            "retryable": value.retryable}


def sanitize_message(value: object) -> str:
    text = str(value)
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", text)
    text = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|token|key|password|secret|auth|authorization|credential)\b(\s*[:=]\s*)\S+",
        r"\1\2[REDACTED]", text,
    )
    text = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[REDACTED_EMAIL]", text)
    text = re.sub(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@", text)
    try:
        parsed = urlsplit(text)
        if parsed.scheme in {"http", "https"} and parsed.username is not None:
            text = re.sub(r"https?://[^\s/]+", "https://[REDACTED]", text)
    except ValueError:
        pass
    return text[:500]
