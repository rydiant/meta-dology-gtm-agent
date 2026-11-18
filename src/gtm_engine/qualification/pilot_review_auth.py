"""Trusted application seam for evidence-bound pilot review."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .authentication import ReviewerRole


@dataclass(frozen=True)
class ReviewerGrant:
    """Provider-validated subject and action reference. This contains no bearer credential."""

    issuer: str
    subject: str
    audience: str
    role: ReviewerRole
    grant_id: str
    valid_from: str
    valid_until: str


class PilotReviewAuthority(Protocol):
    """Application-owned, local checks against trusted identity and verification records."""

    issuer: str
    audience: str

    def authorize(self, *, command_fingerprint: str) -> ReviewerGrant | None:
        """Resolve the current session and a single-use acknowledgement for the exact command."""

    def grant_is_current(self, grant: ReviewerGrant, *, command_fingerprint: str) -> bool:
        """Check authenticity and revocation of the exact grant and reviewer permission."""

    def current_verification_ref(self, *, evidence_fingerprint: str) -> str | None:
        """Resolve the current independent verification record for this exact snapshot.

        References are immutable and never reused after revocation or supersession,
        including when the same capture is independently verified again.
        """


class DenyAllPilotReviewAuthority:
    issuer = ""
    audience = ""

    def authorize(self, *, command_fingerprint: str) -> None:
        return None

    def grant_is_current(self, grant: ReviewerGrant, *, command_fingerprint: str) -> bool:
        return False

    def current_verification_ref(self, *, evidence_fingerprint: str) -> None:
        return None
