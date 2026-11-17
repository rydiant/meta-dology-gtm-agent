"""Provider invocation interface. No live Deepline adapter is implemented."""

from __future__ import annotations

from typing import Any, Protocol

from .models import ProviderResult


class ProviderAdapter(Protocol):
    def invoke(self, *, tool_id: str, inputs: dict[str, Any]) -> ProviderResult: ...


class ProviderUnavailable(RuntimeError):
    pass


class ProviderAuthenticationError(RuntimeError):
    pass


class ProviderRateLimitedError(RuntimeError):
    pass


class ProviderTimeoutError(TimeoutError):
    pass
