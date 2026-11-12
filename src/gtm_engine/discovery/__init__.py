"""Company discovery provider adapters and shared result types."""

from .deepline import (
    BudgetController,
    DeeplineCliAdapter,
    DiscoveryError,
    DiscoveryInput,
    DiscoveryResult,
    RunAuthorization,
    normalize_serper_response,
)

__all__ = [
    "BudgetController",
    "DeeplineCliAdapter",
    "DiscoveryError",
    "DiscoveryInput",
    "DiscoveryResult",
    "RunAuthorization",
    "normalize_serper_response",
]
