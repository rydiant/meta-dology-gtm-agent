"""Load and validate a stored Phase 7 email candidate without caller identity."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..database import connect_database
from ..enrichment.validation import normalize_email, normalize_domain
from .identity import evaluate_identity

SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def load_candidate_context(candidate_id: str, *, db_path: str | Path) -> dict[str, Any] | None:
    if not isinstance(candidate_id, str) or not candidate_id.strip():
        raise ValueError("An existing candidate_id is required.")
    with connect_database(db_path) as connection:
        row = connection.execute(
            """SELECT ec.id AS candidate_id, ec.contact_id, ec.company_id, ec.email_address,
                      ec.review_status AS candidate_status, ec.provider_email_status,
                      ec.provenance_json, ea.attempt_status, ea.provider_id AS enrichment_provider_id,
                      ea.tool_id AS enrichment_tool_id, ea.input_fingerprint AS enrichment_input_fingerprint,
                      ea.actual_cost_usd AS enrichment_actual_cost_usd,
                      c.full_name, c.job_title, c.linkedin_url, c.email_address AS existing_contact_email,
                      co.company_name, co.normalized_domain
               FROM email_enrichment_candidates ec
               JOIN email_enrichment_attempts ea ON ea.id=ec.attempt_id
                    AND ea.contact_id=ec.contact_id AND ea.company_id=ec.company_id
               JOIN contacts c ON c.id=ec.contact_id AND c.company_id=ec.company_id
               JOIN companies co ON co.id=ec.company_id
               WHERE ec.id=?""", (candidate_id.strip(),),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["evidence"] = [dict(item) for item in connection.execute(
            "SELECT * FROM source_evidence WHERE contact_id=? AND company_id=? ORDER BY id",
            (result["contact_id"], result["company_id"]),
        )]
    try:
        provenance = json.loads(result["provenance_json"])
    except (TypeError, json.JSONDecodeError):
        provenance = None
    result["provenance"] = provenance if isinstance(provenance, dict) else None
    result["candidate_email"] = normalize_email(result["email_address"])
    result["company_domain"] = normalize_domain(result["normalized_domain"])
    result["identity_assessment"] = evaluate_identity(result)
    return result


def validate_candidate_context(context: dict[str, Any]) -> tuple[bool, str | None]:
    if context["candidate_status"] != "Needs Review":
        return False, "candidate_not_pending_review"
    if context["attempt_status"] != "Candidate":
        return False, "phase7_enrichment_attempt_not_a_candidate"
    if context["existing_contact_email"]:
        return False, "contact_already_has_an_email_address"
    email = context["candidate_email"]
    domain = context["company_domain"]
    if email is None or domain is None or email.rsplit("@", 1)[1] != domain:
        return False, "candidate_email_or_verified_company_domain_invalid"
    provenance = context["provenance"]
    if not isinstance(provenance, dict):
        return False, "candidate_enrichment_provenance_missing"
    provider = provenance.get("provider_id")
    tool = provenance.get("tool_id")
    fingerprint = provenance.get("input_fingerprint")
    if (not isinstance(provider, str) or provider != context["enrichment_provider_id"]
            or not isinstance(tool, str) or tool != context["enrichment_tool_id"]
            or not isinstance(fingerprint, str) or fingerprint != context["enrichment_input_fingerprint"]
            or not SHA256_HEX.fullmatch(fingerprint)):
        return False, "candidate_enrichment_provenance_does_not_match_attempt"
    if not context["identity_assessment"].can_verify_mailbox:
        return False, ";".join(context["identity_assessment"].reasons) or "contact_company_association_unverified"
    return True, None
