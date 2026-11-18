"""Production-deny authorization boundary for verification runs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .models import VerificationAuthorization


def fingerprint_scope(scope: dict) -> str:
    return hashlib.sha256(json.dumps(scope, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def authorize_verification(*, scope: dict, db_path: str | Path) -> VerificationAuthorization | None:
    """Always deny until trusted human auth and a shared budget ledger exist."""
    return None
