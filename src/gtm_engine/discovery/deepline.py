"""Evidence-aware Deepline company discovery adapter.

The adapter uses the documented ``serper_google_search`` CLI tool contract.
Live calls are opt-in and require a matching, run-specific authorization.
Provider search results remain review items: search snippets alone do not
verify official identity, US business presence, or direct development work.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import parse_qsl, urlsplit, urlunsplit

TOOL_ID = "serper_google_search"
PROVIDER_ID = "serper"
MAX_AUTHORIZED_SPEND_USD = 2.0
# Fail closed until current Serper billing semantics are verified and this
# repository contains a real, tested budget-controller implementation.
SERPER_COST_BASIS_VERIFIED = False
BUDGET_CONTROLLER_IMPLEMENTED = False
_US_STATES_AND_REGIONS = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio", "oklahoma",
    "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota", "tennessee",
    "texas", "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id", "il", "in",
    "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv",
    "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn",
    "tx", "ut", "vt", "va", "wa", "wv", "wi", "wy", "northeast", "new england", "mid-atlantic",
    "southeast", "midwest", "great lakes", "south", "southwest", "mountain west", "west",
    "pacific northwest", "pacific", "central us", "western us", "eastern us", "southern us",
    "northern us", "midwestern us", "united states", "us", "usa",
}


class DiscoveryError(Exception):
    """A typed, safe-to-report discovery or provider error."""

    def __init__(
        self,
        category: str,
        message: str,
        *,
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.message = _sanitize_message(message)
        self.retryable = retryable
        self.details = dict(details or {})

    def as_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "message": self.message,
            "retryable": self.retryable,
            "details": dict(self.details),
        }


def _sanitize_message(value: str) -> str:
    """Remove common secret and email patterns from provider error text."""
    value = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", value)
    value = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|token|password|secret)\b(\s*[:=]\s*)\S+",
        r"\1\2[REDACTED]",
        value,
    )
    value = re.sub(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[REDACTED_EMAIL]", value)
    return value[:500]


@dataclass(frozen=True)
class DiscoveryInput:
    """Validated company-discovery inputs; target_count is intentionally required."""

    target_count: int
    geography: str = "United States"
    industry: str = "Real estate development"
    project_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.target_count, bool) or not isinstance(self.target_count, int) or self.target_count <= 0:
            raise DiscoveryError("invalid_input", "target_count must be a positive integer.")
        if not isinstance(self.geography, str) or not self.geography.strip():
            raise DiscoveryError("invalid_input", "geography must be a non-empty string.")
        if not isinstance(self.industry, str) or not self.industry.strip():
            raise DiscoveryError("invalid_input", "industry must be a non-empty string.")
        if self.industry.strip().casefold() != "real estate development":
            raise DiscoveryError("invalid_input", "This connector supports only the approved real estate development industry.")
        if self.geography.strip().casefold() not in _US_STATES_AND_REGIONS:
            raise DiscoveryError(
                "invalid_input",
                "Geography must be the United States or a US state/region; non-US targeting is outside this connector's scope.",
            )
        if isinstance(self.project_types, str) or not isinstance(self.project_types, (tuple, list)):
            raise DiscoveryError("invalid_input", "project_types must be a list of strings.")
        if any(not isinstance(value, str) or not value.strip() for value in self.project_types):
            raise DiscoveryError("invalid_input", "Every project type must be a non-empty string.")
        object.__setattr__(self, "geography", self.geography.strip())
        object.__setattr__(self, "industry", self.industry.strip())
        object.__setattr__(self, "project_types", tuple(value.strip() for value in self.project_types))

    def to_serper_payload(self) -> dict[str, Any]:
        types = ", ".join(self.project_types) if self.project_types else "development projects"
        query = (
            f'United States {self.industry} companies directly developing or redeveloping '
            f'{types}; official company website, business location, active project, '
            "and source evidence of the company's development role"
        )
        if self.geography.casefold() != "united states":
            query = f"{self.geography} {query}"
        return {
            "query": query,
            "gl": "us",
            "hl": "en",
            "num": self.target_count,
            "page": 1,
        }


@dataclass(frozen=True)
class RunAuthorization:
    """Caller-provided approval for one specific bounded run.

    This record is an authorization gate, not a spend controller. A production
    budget controller and a provider-enforced cost bound are still required
    before live paid execution is suitable for use.
    """

    provider_id: str
    tool_id: str
    max_records: int
    estimated_cost_usd: float
    max_spend_usd: float
    approval_reference: str
    cost_bound_verified: bool = False


class BudgetController(Protocol):
    """Required hook for future code-level budget enforcement and reconciliation."""

    def authorize_request(self, authorization: RunAuthorization, request: DiscoveryInput) -> None:
        """Perform pre-call budget, request-count, and record-count checks."""

    def record_result(
        self,
        authorization: RunAuthorization,
        *,
        response: Mapping[str, Any] | None,
        error: DiscoveryError | None,
    ) -> None:
        """Persist/reconcile successful and failed requests and spend metadata."""


@dataclass
class DiscoveryResult:
    geography: str
    industry: str
    project_types: list[str]
    target_count: int
    candidate_count: int = 0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    review_items: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "geography": self.geography,
            "industry": self.industry,
            "project_types": list(self.project_types),
            "target_count": self.target_count,
            "candidate_count": self.candidate_count,
            "candidates": list(self.candidates),
            "review_items": list(self.review_items),
            "errors": list(self.errors),
            "notes": list(self.notes),
        }


def _safe_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        _ = parsed.port
        for key, query_value in parse_qsl(parsed.query, keep_blank_values=True):
            if re.fullmatch(
                r"(?i)(api[_-]?key|access[_-]?token|token|key|password|secret|auth|authorization|credential|email)",
                key,
            ) or re.search(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", query_value):
                return None
        return urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
    except ValueError:
        return None


def _organic_rows(payload: Mapping[str, Any]) -> list[Any]:
    """Extract only full provider arrays, never a truncated CLI preview."""
    tool_response = payload.get("toolResponse")
    roots: list[Any] = []
    if isinstance(tool_response, Mapping):
        roots.extend((tool_response.get("rawV2"), tool_response.get("raw")))
    roots.extend((payload.get("organic"), payload.get("data")))
    for root in roots:
        if isinstance(root, Mapping):
            organic = root.get("organic")
            if isinstance(organic, list):
                return organic
            data = root.get("data")
            if isinstance(data, Mapping) and isinstance(data.get("organic"), list):
                return data["organic"]
        elif isinstance(root, list):
            return root
    raise DiscoveryError(
        "missing_required_fields",
        "Provider response did not contain a full organic-results array.",
    )


def _canonical_result_url(value: str) -> str:
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    # Keep query parameters: URLs with distinct query IDs may identify distinct
    # projects or entities and must not collapse into one deduplication key.
    return urlunsplit((parsed.scheme.lower(), host + port, path, parsed.query, ""))


def _normalize_company_name(value: str) -> str:
    """Normalize labels for collision detection without merging legal entities."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def normalize_serper_response(
    payload: Mapping[str, Any],
    request: DiscoveryInput,
    *,
    accessed_at: datetime | None = None,
) -> DiscoveryResult:
    """Normalize Serper rows without promoting search results to verified leads."""
    if not isinstance(payload, Mapping):
        raise DiscoveryError("malformed_json", "Provider response must be a JSON object.")
    status = str(payload.get("status", "")).casefold()
    if payload.get("ok") is False or status in {"failed", "error"}:
        error = payload.get("error")
        message = str(error.get("message", "Provider request failed.")) if isinstance(error, Mapping) else "Provider request failed."
        status_code = payload.get("statusCode")
        category = "rate_limit" if status_code == 429 else "authentication" if status_code in (401, 403) else "provider_error"
        raise DiscoveryError(category, message, retryable=category == "rate_limit", details={"status_code": status_code})

    raw_rows = _organic_rows(payload)[:request.target_count]
    if not raw_rows:
        raise DiscoveryError("no_results", "The provider returned no search results.")

    checked = accessed_at or datetime.now(timezone.utc)
    if checked.tzinfo is None:
        raise DiscoveryError("invalid_input", "accessed_at must be timezone-aware.")
    checked_string = checked.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    result = DiscoveryResult(
        geography=request.geography,
        industry=request.industry,
        project_types=list(request.project_types),
        target_count=request.target_count,
        notes=[
            "Search results are unverified leads. No company is classified as ICP Qualified.",
            "A result title is retained as a source label only; official identity, US presence, and direct development involvement require review.",
        ],
    )
    seen_urls: set[str] = set()
    title_source_urls: dict[str, set[str]] = {}
    for row in raw_rows:
        if isinstance(row, Mapping) and isinstance(row.get("title"), str) and row["title"].strip():
            url = _safe_url(row.get("link"))
            if url is None:
                continue
            normalized = _normalize_company_name(row["title"])
            title_source_urls.setdefault(normalized, set()).add(_canonical_result_url(url))
    title_counts = {name: len(urls) for name, urls in title_source_urls.items()}
    for index, row in enumerate(raw_rows):
        if not isinstance(row, Mapping):
            result.errors.append(DiscoveryError("malformed_response", "A provider result was not an object.", details={"row": index}).as_dict())
            continue
        source_url = _safe_url(row.get("link"))
        if source_url is None:
            result.errors.append(DiscoveryError("missing_evidence_url", "A provider result had no valid HTTP(S) source URL.", details={"row": index}).as_dict())
            continue
        canonical = _canonical_result_url(source_url)
        if canonical in seen_urls:
            continue
        seen_urls.add(canonical)
        title = row.get("title")
        title = _sanitize_message(title.strip()) if isinstance(title, str) and title.strip() else None
        normalized_title = _normalize_company_name(title) if title else None
        snippet = row.get("snippet")
        snippet = _sanitize_message(snippet.strip()) if isinstance(snippet, str) and snippet.strip() else None
        evidence_details = []
        if title:
            evidence_details.append(f"Search result title: {title}")
        if snippet:
            evidence_details.append(f"Provider-returned snippet: {snippet}")
        supports = "; ".join(evidence_details) or "Search result returned no title or snippet"
        supports += "; provider search text is not independently verified evidence of company identity or development involvement."
        item = {
            "company_name": None,
            "company_website": None,
            "company_location": None,
            "discovery_source_url": source_url,
            "discovery_status": "needs_review",
            "notes": (
                f"Unverified search-result title: {title}. " if title else "Search result has no title. "
            ) + "Review the source; official company identity, US business presence, and direct development role are not verified.",
            "evidence": [{"source_url": source_url, "accessed_at": checked_string, "supports": supports}],
        }
        if normalized_title and title_counts.get(normalized_title, 0) > 1:
            item["notes"] += " The normalized result title also appears on another source URL; inspect entity identity before merging."
        result.review_items.append(item)
    return result


def _classify_cli_error(stderr: str, stdout: str = "") -> DiscoveryError:
    combined = f"{stdout}\n{stderr}".casefold()
    try:
        data = json.loads(stdout) if stdout.strip() else {}
    except json.JSONDecodeError:
        data = {}
    code = data.get("statusCode") if isinstance(data, Mapping) else None
    error_obj = data.get("error") if isinstance(data, Mapping) else None
    safe_message = "Deepline CLI request failed."
    if isinstance(error_obj, Mapping) and isinstance(error_obj.get("message"), str):
        safe_message = error_obj["message"][:500]
    if code == 429 or "rate limit" in combined or "quota" in combined:
        return DiscoveryError("rate_limit", safe_message, retryable=True, details={"status_code": 429})
    if code in (401, 403) or "unauthorized" in combined or "authentication" in combined or "not connected" in combined:
        return DiscoveryError("authentication", safe_message, details={"status_code": code})
    if "timed out" in combined or "timeout" in combined:
        return DiscoveryError("timeout", "Deepline CLI request timed out; provider work may still be running.", retryable=True)
    if "econnrefused" in combined or "enotfound" in combined or "network" in combined or "unreachable" in combined or "connection" in combined:
        return DiscoveryError("connection", safe_message, retryable=True)
    return DiscoveryError("provider_error", safe_message, details={"status_code": code})


class DeeplineCliAdapter:
    """Call Deepline's documented CLI tool route, disabled unless explicitly enabled.

    This adapter has no automatic retry or fallback. Search tools may be paid;
    caller authorization and current provider billing controls are mandatory.
    """

    def __init__(
        self,
        *,
        live_enabled: bool | None = None,
        executable: str = "deepline",
        timeout_seconds: float = 90.0,
        budget_controller: BudgetController | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        self.live_enabled = (
            os.environ.get("DEEPLINE_ALLOW_LIVE", "").strip().casefold() == "true"
            if live_enabled is None
            else bool(live_enabled)
        )
        self.executable = executable
        self.timeout_seconds = timeout_seconds
        self.budget_controller = budget_controller
        self._runner = runner

    @staticmethod
    def _validate_authorization(request: DiscoveryInput, authorization: RunAuthorization | None) -> None:
        if authorization is None:
            raise DiscoveryError("authorization_required", "A run-specific authorization is required for live provider execution.")
        if authorization.provider_id != PROVIDER_ID or authorization.tool_id != TOOL_ID:
            raise DiscoveryError("authorization_mismatch", "Run authorization must match the selected Deepline provider and tool.")
        if not isinstance(authorization.approval_reference, str) or not authorization.approval_reference.strip():
            raise DiscoveryError("authorization_required", "Run authorization must include an approval reference.")
        if (
            isinstance(authorization.max_records, bool)
            or not isinstance(authorization.max_records, int)
            or authorization.max_records <= 0
            or request.target_count > authorization.max_records
        ):
            raise DiscoveryError("authorization_scope_exceeded", "Requested target_count exceeds the approved record limit.")
        values = (authorization.estimated_cost_usd, authorization.max_spend_usd)
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
            for value in values
        ):
            raise DiscoveryError("invalid_authorization", "Approved cost values must be finite and nonnegative.")
        if authorization.max_spend_usd > MAX_AUTHORIZED_SPEND_USD:
            raise DiscoveryError("spending_limit_exceeded", "The approved spend exceeds the project USD $2.00 per-run maximum.")
        if authorization.estimated_cost_usd > authorization.max_spend_usd:
            raise DiscoveryError("spending_limit_exceeded", "The estimated cost exceeds the approved maximum spend.")
        if not authorization.cost_bound_verified:
            raise DiscoveryError("cost_unbounded", "Live execution is blocked until current pricing is verified and the run cost is reliably bounded.")

    def discover(
        self,
        request: DiscoveryInput,
        *,
        authorization: RunAuthorization | None = None,
        accessed_at: datetime | None = None,
    ) -> DiscoveryResult:
        if not self.live_enabled:
            raise DiscoveryError("live_disabled", "Live Deepline execution is disabled; no provider request was made.")
        self._validate_authorization(request, authorization)
        if not BUDGET_CONTROLLER_IMPLEMENTED or self.budget_controller is None:
            raise DiscoveryError(
                "budget_controller_unavailable",
                "Live execution is blocked because no code-level spending controller is configured.",
            )
        if not SERPER_COST_BASIS_VERIFIED:
            raise DiscoveryError(
                "cost_unbounded",
                "Live execution is blocked because the selected provider's current billing basis is not verified.",
            )
        assert authorization is not None
        self.budget_controller.authorize_request(authorization, request)
        payload = request.to_serper_payload()
        command = self._command_prefix() + [
            "--maintenance",
            "off",
            "tools",
            "execute",
            TOOL_ID,
            "--input",
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            "--json",
        ]
        try:
            completed = self._runner(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
        except subprocess.TimeoutExpired as error:
            failure = DiscoveryError(
                "timeout",
                "Deepline CLI request timed out; provider work may still be running.",
                retryable=True,
            )
            self._record_result(authorization, response=None, error=failure)
            raise failure from error
        except FileNotFoundError as error:
            failure = DiscoveryError("cli_unavailable", "Deepline CLI executable was not found.")
            self._record_result(authorization, response=None, error=failure)
            raise failure from error
        except OSError as error:
            failure = DiscoveryError("connection", "Could not start the Deepline CLI process.", retryable=True)
            self._record_result(authorization, response=None, error=failure)
            raise failure from error

        try:
            response = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError) as error:
            failure = DiscoveryError("malformed_json", "Deepline CLI returned invalid JSON.")
            self._record_result(authorization, response=None, error=failure)
            raise failure from error
        if completed.returncode != 0 or not isinstance(response, Mapping) or response.get("ok") is False:
            failure = _classify_cli_error(completed.stderr, completed.stdout)
            self._record_result(
                authorization,
                response=response if isinstance(response, Mapping) else None,
                error=failure,
            )
            raise failure
        try:
            result = normalize_serper_response(response, request, accessed_at=accessed_at)
        except DiscoveryError as failure:
            self._record_result(authorization, response=response, error=failure)
            raise
        self._record_result(authorization, response=response, error=None)
        return result

    def _command_prefix(self) -> list[str]:
        if os.name != "nt":
            return [self.executable]
        script = self.executable if self.executable.casefold().endswith(".ps1") else shutil.which(f"{self.executable}.ps1")
        if not script:
            return [self.executable]
        powershell = shutil.which("pwsh") or shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            raise DiscoveryError("cli_unavailable", "PowerShell is required to launch the installed Deepline CLI script.")
        return [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", script]

    def _record_result(
        self,
        authorization: RunAuthorization,
        *,
        response: Mapping[str, Any] | None,
        error: DiscoveryError | None,
    ) -> None:
        assert self.budget_controller is not None
        try:
            receipt = None
            if response is not None:
                billing_fields = ("job_id", "request_id", "execution_id", "status", "statusCode", "usage", "cost", "credits", "billing")
                receipt = {key: response[key] for key in billing_fields if key in response}
            self.budget_controller.record_result(authorization, response=receipt, error=error)
        except Exception as failure:
            raise DiscoveryError(
                "budget_recording_failed",
                "Provider execution may have occurred, but the budget controller could not record its result; do not retry automatically.",
            ) from failure
