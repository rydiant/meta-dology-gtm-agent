"""Atomic reservations around every provider invocation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .models import ProviderSpec
from .store import reserve_attempt


class BudgetController:
    """Use the SQLite writer lock to reserve cost and attempt capacity atomically."""

    def reserve(self, *, run_id: str, contact_id: str, company_id: str,
                provider: ProviderSpec, input_fingerprint: str,
                db_path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
        if not provider.price_verified or provider.verified_unit_price_usd is None:
            return None, "price_not_verified"
        return reserve_attempt(run_id=run_id, contact_id=contact_id, company_id=company_id,
                               spec=provider, input_fingerprint=input_fingerprint, db_path=db_path)
