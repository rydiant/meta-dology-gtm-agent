"""Synchronous provider rate limiter for any future explicitly enabled adapter."""

from __future__ import annotations

import threading
import time


class RateLimitUnavailable(RuntimeError):
    pass


class ProviderRateLimiter:
    """Serialize calls per provider and honor catalog/configured requests per second."""

    def __init__(self, clock=time.monotonic, sleeper=time.sleep):
        self._clock = clock
        self._sleep = sleeper
        self._lock = threading.Lock()
        self._last_call: dict[str, float] = {}

    def wait_turn(self, provider_id: str, requests_per_second: float | None) -> None:
        if requests_per_second is None or requests_per_second <= 0:
            raise RateLimitUnavailable("Provider rate limit is unknown; execution is blocked.")
        interval = 1.0 / requests_per_second
        with self._lock:
            now = self._clock()
            wait_for = interval - (now - self._last_call.get(provider_id, -interval))
            if wait_for > 0:
                self._sleep(wait_for)
            self._last_call[provider_id] = self._clock()
