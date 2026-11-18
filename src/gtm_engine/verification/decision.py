"""Separate provider deliverability classifications from identity approval."""

from .models import VerificationDecision


def decide_advancement(verification_status: str, identity_match_status: str) -> VerificationDecision:
    if verification_status == "Invalid":
        return VerificationDecision("Rejected", False, "email_invalid")
    if identity_match_status == "Mismatch":
        return VerificationDecision("Rejected", False, "identity_mismatch")
    if verification_status in {"Risky", "Unknown"}:
        return VerificationDecision("Needs Review", False, "verification_requires_review")
    if verification_status == "Valid" and identity_match_status == "Matched":
        return VerificationDecision("Eligible for Policy Approval", True, "identity_and_verification_supported")
    return VerificationDecision("Needs Review", False, "identity_evidence_incomplete")
