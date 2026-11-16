"""Reviewer authentication boundary for qualification decisions.

Production has no connected identity provider. The default implementation is
therefore deny-all. Implementations must derive identity from a trusted
application session, never from request fields or AI-generated data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AuthenticatedReviewer:
    """Identity reference returned by a trusted authenticator, not request data."""

    subject_ref: str


class ReviewerAuthenticator(Protocol):
    def authorize(self, *, operation: str, resource_id: str, snapshot_fingerprint: str) -> AuthenticatedReviewer | None:
        """Verify session identity, operation permission, and review of this snapshot.

        A production adapter must bind the authenticated session to the exact
        resource and snapshot, and confirm the review UI rendered its evidence
        packet before allowing approval. It must not accept identity or approval
        claims from request data.
        """


class DenyAllReviewerAuthenticator:
    """Production-safe boundary until a real application identity provider exists."""

    def authorize(self, *, operation: str, resource_id: str, snapshot_fingerprint: str) -> None:
        return None
