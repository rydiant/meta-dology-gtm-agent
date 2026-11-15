"""Fail-closed decision-maker discovery primitives."""

from .persistence import ContactPersistenceBlocked, persist_contact_candidate
from .providers import DisabledPeopleProvider, FixturePeopleProvider
from .service import discover_contacts
from .validation import validate_request

__all__ = [
    "ContactPersistenceBlocked",
    "DisabledPeopleProvider",
    "FixturePeopleProvider",
    "discover_contacts",
    "persist_contact_candidate",
    "validate_request",
]
