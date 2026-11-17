"""Fail-closed human and run-scope authorization boundary for enrichment."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..qualification.persistence import can_discover_contacts
from .models import RunAuthorization

MAX_RUN_BUDGET_USD = 2.0


def scope_fingerprint(scope: dict[str, Any]) -> str:
    canonical = json.dumps(scope, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def authorize_enrichment_run(
    *, contact_id: str, company_id: str, scope: dict[str, Any], db_path: str | Path,
) -> RunAuthorization | None:
    """Production authorization deliberately denies every run.

    No caller-supplied Boolean, budget, reviewer name, or JSON can replace a
    trusted human identity provider. The contact gate is also consulted first.
    This boundary has no public test override; offline tests patch it only while
    using disposable synthetic databases.
    """
    if not can_discover_contacts(company_id, db_path=db_path):
        return None
    return None


def validate_authorization(
    authorization: RunAuthorization | None, *, expected_scope: dict[str, Any],
) -> bool:
    if not isinstance(authorization, RunAuthorization):
        return False
    if authorization.scope_fingerprint != scope_fingerprint(expected_scope):
        return False
    if not authorization.authorization_ref.strip():
        return False
    if not (0 < authorization.approved_limit_usd <= MAX_RUN_BUDGET_USD):
        return False
    if not (0 < authorization.per_call_limit_usd <= authorization.approved_limit_usd):
        return False
    try:
        expires_at = datetime.fromisoformat(authorization.expires_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return False
    return expires_at.tzinfo is not None and expires_at > datetime.now(timezone.utc)
