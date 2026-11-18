"""Default-deny adapter point for the shared Phase 7 per-contact budget ledger."""

from __future__ import annotations

from .models import BudgetReservation, VerificationAuthorization


def reserve_shared_budget(*, authorization: VerificationAuthorization, amount_usd: float,
                          contact_id: str, db_path) -> BudgetReservation | None:
    """No disconnected verification budget exists; production cannot reserve spend."""
    return None


def settle_shared_budget(*, reservation: BudgetReservation, actual_cost_usd: float | None,
                         db_path) -> None:
    """Placeholder boundary; must be implemented against the shared ledger before live use."""
    raise RuntimeError("Shared email-enrichment budget settlement is not implemented.")
