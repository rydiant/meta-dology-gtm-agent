"""Fail-closed, mock-first professional email enrichment foundation."""

from .service import enrich_contact_email
from .validation import DEFAULT_PROVIDER_ORDER, validate_request

__all__ = ["DEFAULT_PROVIDER_ORDER", "enrich_contact_email", "validate_request"]
