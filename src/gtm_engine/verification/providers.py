"""Provider adapter protocol exports and structured invocation errors."""

from .models import EmailVerificationAdapter, ProviderVerificationResponse


class VerificationProviderError(RuntimeError):
    code = "provider_error"


class VerificationTimeout(VerificationProviderError):
    code = "provider_timeout"


class VerificationRateLimited(VerificationProviderError):
    code = "provider_rate_limited"


class VerificationAuthenticationError(VerificationProviderError):
    code = "provider_authentication_error"


__all__ = [
    "EmailVerificationAdapter", "ProviderVerificationResponse", "VerificationProviderError",
    "VerificationTimeout", "VerificationRateLimited", "VerificationAuthenticationError",
]
