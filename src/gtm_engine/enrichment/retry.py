"""Retry policy. Automatic retries remain disabled until safe provider semantics exist."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 0
    retryable_errors: frozenset[str] = frozenset()
    paid_retry_authorized: bool = False

    def permits_retry(self, error_code: str) -> bool:
        return (
            self.max_retries > 0
            and self.paid_retry_authorized
            and error_code in self.retryable_errors
        )


DEFAULT_RETRY_POLICY = RetryPolicy()
