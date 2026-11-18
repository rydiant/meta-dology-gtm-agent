"""Read-only deterministic QA over the existing Phase 1-8 SQLite records."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..contacts.evidence import validate_contact_evidence
from ..contacts.personas import match_persona
from ..database import connect_database
from ..qualification.persistence import can_discover_contacts
from ..qualification.review import _has_current_qualified_decision
from ..qualification.rules import load_rules
from ..verification.eligibility import load_candidate_context
from .deduplication import company_duplicate_flags, contact_duplicate_flags
from .models import EXPORT_READY, NEEDS_REVIEW, NOT_ELIGIBLE, QAIssue, QARecord, QAReport
from .normalization import normalize_domain
from ..research.validation import valid_http_url, valid_utc_timestamp

POLICY_VERSION = "data-quality-v1"
RULES_PATH = Path(__file__).resolve().parents[3] / "config" / "qualification-rules.json"
PERSONAS = ["priority_1", "priority_2", "priority_3", "priority_4"]


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    try:
        parsed = json.loads(row.get("evidence_metadata_json") or "null")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _valid_publication_date(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        date.fromisoformat(value[:10])
        return True
    except ValueError:
        return False


def _issue(code: str, disposition: str, message: str, *, severe: bool = False, refs: tuple[str, ...] = ()) -> QAIssue:
    return QAIssue(code, "error" if severe else "warning", disposition, message, refs)


def _company_snapshot(connection, company_id: str) -> dict[str, Any] | None:
    company_row = connection.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
    if company_row is None:
        return None
    company = dict(company_row)
    projects = [dict(row) for row in connection.execute("SELECT * FROM projects WHERE company_id=? ORDER BY id", (company_id,))]
    contacts = [dict(row) for row in connection.execute("SELECT * FROM contacts WHERE company_id=? ORDER BY id", (company_id,))]
    evidence = [dict(row) for row in connection.execute("SELECT * FROM source_evidence WHERE company_id=? ORDER BY id", (company_id,))]
    return {"company": company, "projects": projects, "contacts": contacts, "evidence": evidence}


def _record(entity_type: str, entity_id: str, company_id: str, issues: list[QAIssue],
            source_ids: list[str], snapshot: Any, *, approved: bool = False,
            rejected: bool = False) -> QARecord:
    # A confirmed hard failure takes precedence; absence/conflict remains review.
    status = NOT_ELIGIBLE if rejected or any(item.disposition == NOT_ELIGIBLE for item in issues) else NEEDS_REVIEW
    if approved and not issues:
        status = EXPORT_READY
    return QARecord(entity_type, entity_id, company_id, status, tuple(issues),
                    tuple(sorted(set(source_ids))), _fingerprint(snapshot))


def _company_issues(snapshot: dict[str, Any], rules: dict[str, Any]) -> tuple[list[QAIssue], list[str], bool, list[QARecord]]:
    company, projects, evidence = snapshot["company"], snapshot["projects"], snapshot["evidence"]
    issues: list[QAIssue] = []
    ids = [row["id"] for row in evidence if row.get("id")]
    if not (isinstance(company.get("company_name"), str) and company["company_name"].strip()):
        issues.append(_issue("MISSING_COMPANY_NAME", NEEDS_REVIEW, "Company name is missing."))
    domain = normalize_domain(company.get("company_website") or company.get("normalized_domain"))
    if not domain:
        issues.append(_issue("MISSING_COMPANY_DOMAIN", NEEDS_REVIEW, "A valid official company website/domain is not established."))
    company_evidence = [row for row in evidence if row.get("project_id") is None and row.get("contact_id") is None]
    if not company_evidence:
        issues.append(_issue("MISSING_COMPANY_EVIDENCE", NEEDS_REVIEW, "Company identity and business-presence evidence are missing."))
    if not any(row.get("evidence_type") == "company_discovery" for row in company_evidence):
        issues.append(_issue("MISSING_DISCOVERY_PROVENANCE", NEEDS_REVIEW, "No linked company-discovery source record is present."))
    for row in evidence:
        if not valid_http_url(row.get("source_url")):
            issues.append(_issue("SOURCE_URL_INVALID", NEEDS_REVIEW, "Evidence source URL is missing or invalid.", refs=(row["id"],)))
        if not valid_utc_timestamp(row.get("date_accessed")):
            issues.append(_issue("RESEARCH_TIMESTAMP_MISSING", NEEDS_REVIEW, "Evidence retrieval timestamp is missing or is not UTC.", refs=(row["id"],)))
        if row.get("published_at") and not _valid_publication_date(row.get("published_at")):
            issues.append(_issue("PUBLICATION_DATE_INVALID", NEEDS_REVIEW, "Publication date is malformed.", refs=(row["id"],)))
    us_evidence = any(_metadata(row).get("us_business_presence") is True for row in company_evidence)
    entity_kind = {str(_metadata(row).get("prospect_entity_type", "")).casefold() for row in company_evidence}
    direct_evidence = any(_metadata(row).get("direct_development_involvement") == "direct" for row in company_evidence)
    if not company.get("company_location") or not us_evidence:
        issues.append(_issue("US_PRESENCE_UNVERIFIED", NEEDS_REVIEW, "No company location is recorded; US business presence requires source evidence."))
    if not company.get("business_classification") or not direct_evidence:
        issues.append(_issue("DEVELOPMENT_INVOLVEMENT_UNVERIFIED", NEEDS_REVIEW, "Direct developer/redeveloper classification is missing."))
    excluded_entity = bool(entity_kind & {"subsidiary", "joint venture", "jv"})
    project_records = [_project_record(company["id"], project, [row for row in evidence if row.get("project_id") == project["id"]], rules)
                      for project in projects]
    qualifying_project_found = any(record.status == EXPORT_READY for record in project_records)
    if excluded_entity:
        issues.append(_issue("EXCLUDED_PROSPECT_ENTITY", NOT_ELIGIBLE,
                             "Source-backed prospect entity is a subsidiary or joint venture, excluded by the current ICP.", severe=True))
    if not projects:
        issues.append(_issue("MISSING_QUALIFYING_PROJECT", NEEDS_REVIEW, "No development project is linked to the company."))
    elif not qualifying_project_found:
        issues.append(_issue("NO_INDEPENDENTLY_QUALIFYING_PROJECT", NEEDS_REVIEW, "No single project currently has evidence for every mandatory project requirement."))
    return issues, ids, qualifying_project_found, project_records


def _project_record(company_id: str, project: dict[str, Any], evidence: list[dict[str, Any]],
                    rules: dict[str, Any]) -> QARecord:
    pid = project["id"]
    issues: list[QAIssue] = []
    refs = tuple(sorted(row["id"] for row in evidence if row.get("id")))
    if not evidence:
        issues.append(_issue("PROJECT_EVIDENCE_MISSING", NEEDS_REVIEW, "Project has no linked source evidence.", refs=(pid,)))
    invalid = [row for row in evidence if not valid_http_url(row.get("source_url")) or not row.get("claim_supported")]
    if invalid:
        issues.append(_issue("PROJECT_EVIDENCE_INVALID", NOT_ELIGIBLE, "Project source URL or claim is invalid.", severe=True, refs=tuple(row["id"] for row in invalid)))
    if not project.get("project_name") or not project.get("project_location") or not project.get("project_type"):
        issues.append(_issue("PROJECT_IDENTITY_INCOMPLETE", NEEDS_REVIEW, "Project identity, location, or type is missing.", refs=(pid,)))
    value = project.get("project_value_usd")
    if value is None:
        issues.append(_issue("MISSING_PROJECT_VALUE", NEEDS_REVIEW, "Documented project value is missing; no estimate is inferred.", refs=(pid,)))
    elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < rules["minimum_project_value_usd"]:
        issues.append(_issue("PROJECT_VALUE_BELOW_THRESHOLD", NOT_ELIGIBLE, "Project value is below the mandatory documented USD threshold.", severe=True, refs=(pid,)))
    stage = str(project.get("project_stage") or "").casefold().replace("_", " ")
    stage = {"predevelopment": "pre-development", "pre development": "pre-development",
             "under construction": "construction"}.get(stage, stage)
    eligible_stages = {str(item).casefold().replace("_", " ") for item in rules["eligible_current_project_stages"]}
    eligible_stages |= {"pre development", "predevelopment", "under construction"}
    if stage not in eligible_stages:
        issues.append(_issue("PROJECT_STAGE_UNVERIFIED", NEEDS_REVIEW, "Project stage is missing or outside the current qualifying stages.", refs=(pid,)))
    value_supported = any(_metadata(row).get("value_type") in set(rules["qualifying_value_types"])
                         and _metadata(row).get("currency") == "USD"
                         and isinstance(_metadata(row).get("amount"), (int, float))
                         and not isinstance(_metadata(row).get("amount"), bool)
                         and _metadata(row).get("amount") == value for row in evidence)
    current_supported = any(_metadata(row).get("current_status") is True and _valid_publication_date(row.get("published_at")) for row in evidence)
    direct_supported = any(_metadata(row).get("development_involvement") == "direct" for row in evidence)
    if value is not None and not value_supported:
        issues.append(_issue("PROJECT_VALUE_EVIDENCE_UNSUPPORTED", NEEDS_REVIEW, "Stored value lacks matching source-backed amount, currency, and allowed value type.", refs=(pid,)))
    if not current_supported:
        issues.append(_issue("PROJECT_STATUS_UNVERIFIED", NEEDS_REVIEW, "Dated evidence of current project status is not established.", refs=(pid,)))
    if not direct_supported:
        issues.append(_issue("PROJECT_DEVELOPER_UNVERIFIED", NEEDS_REVIEW, "Source evidence does not establish this company’s direct development involvement.", refs=(pid,)))
    if not project.get("project_status"):
        issues.append(_issue("PROJECT_STATUS_UNVERIFIED", NEEDS_REVIEW, "Current project status is missing.", refs=(pid,)))
    if not project.get("development_involvement"):
        issues.append(_issue("PROJECT_DEVELOPER_UNVERIFIED", NEEDS_REVIEW, "Direct development role is not recorded.", refs=(pid,)))
    if evidence and not any(_valid_publication_date(row.get("published_at")) for row in evidence):
        issues.append(_issue("PROJECT_SOURCE_UNDATED", NEEDS_REVIEW, "Retrieval date is not treated as a publication date.", refs=refs))
    ready = not issues
    return _record("project", pid, company_id, issues, list(refs), {"project": project, "evidence": evidence}, approved=ready)


def _assess_contact(connection, company: dict[str, Any], contact: dict[str, Any], evidence: list[dict[str, Any]],
                    duplicate: tuple[str, str] | None, *, qualification_current: bool) -> QARecord:
    issues: list[QAIssue] = []
    contact_evidence = [row for row in evidence if row.get("contact_id") == contact["id"]]
    source_ids = [row["id"] for row in contact_evidence if row.get("id")]
    if not qualification_current:
        issues.append(_issue("QUALIFICATION_NOT_APPROVED", NEEDS_REVIEW, "The contact's company has no current Qualified approval."))
    if not contact.get("full_name"):
        issues.append(_issue("MISSING_CONTACT_NAME", NEEDS_REVIEW, "Contact name is missing."))
    if not contact.get("job_title"):
        issues.append(_issue("MISSING_CONTACT_TITLE", NEEDS_REVIEW, "Contact title is missing."))
    structured = []
    for row in contact_evidence:
        metadata = _metadata(row)
        evidence_type = str(row.get("evidence_type") or "")
        if evidence_type.startswith("contact_"):
            evidence_type = evidence_type.removeprefix("contact_")
        structured.append({**row, **metadata, "evidence_type": evidence_type,
                           "source_accessed_at": row.get("date_accessed"), "published_at": row.get("published_at")})
    assessed = validate_contact_evidence(
        {"full_name": contact.get("full_name"), "job_title": contact.get("job_title"),
         "company_name": company.get("company_name"), "company_domain": company.get("normalized_domain") or company.get("company_website"),
         "profile_url": contact.get("linkedin_url"), "research_status": "Needs Review",
         "reported_employer_name": company.get("company_name"),
         "reported_employer_domain": company.get("normalized_domain") or company.get("company_website")},
        structured, allowed_personas=PERSONAS,
    )
    if assessed.get("research_status") != "Accepted":
        if assessed.get("conflicting_information"):
            issues.append(_issue("CONTACT_EMPLOYMENT_CONFLICT", NEEDS_REVIEW, "Contact identity, employer, or role evidence conflicts.", refs=tuple(source_ids)))
        else:
            issues.append(_issue("CONTACT_EMPLOYMENT_UNVERIFIED", NEEDS_REVIEW, "Current exact-employer contact evidence is missing or stale.", refs=tuple(source_ids)))
    responsibilities = " ".join(str(_metadata(row).get("responsibilities", "")) for row in contact_evidence)
    persona = match_persona(contact.get("job_title"), responsibilities, PERSONAS)
    if persona["match"] is False:
        issues.append(_issue("CONTACT_PERSONA_INELIGIBLE", NOT_ELIGIBLE, "Contact title and documented responsibilities do not match a configured persona.", severe=True, refs=tuple(source_ids)))
    elif persona["match"] is None:
        issues.append(_issue("CONTACT_PERSONA_UNVERIFIED", NEEDS_REVIEW, "Contact persona cannot be established from source-backed responsibilities.", refs=tuple(source_ids)))
    if not contact.get("linkedin_url"):
        issues.append(_issue("CONTACT_PROFILE_UNVERIFIED", NEEDS_REVIEW, "Professional profile URL is missing."))
    if duplicate:
        code = "DUPLICATE_CONTACT" if duplicate[0] == "Confirmed Duplicate" else "POSSIBLE_DUPLICATE_CONTACT"
        issues.append(_issue(code, NEEDS_REVIEW, duplicate[1]))
    try:
        candidate = connection.execute(
            """SELECT ec.*, ea.provider_id AS enrichment_provider_id, ea.tool_id AS enrichment_tool_id,
                      ea.input_fingerprint AS enrichment_input_fingerprint, ea.attempt_status,
                      v.verification_status, v.identity_match_status, v.decision_status,
                      v.eligible_for_policy_approval, v.evidence_fingerprint AS verification_fingerprint,
                      v.provider_id, v.tool_id, v.created_at AS verification_created_at
               FROM email_enrichment_candidates ec
               JOIN email_enrichment_attempts ea ON ea.id=ec.attempt_id
                    AND ea.contact_id=ec.contact_id AND ea.company_id=ec.company_id
               LEFT JOIN email_verification_records v ON v.candidate_id=ec.id
               WHERE ec.contact_id=? AND ec.company_id=? ORDER BY v.created_at DESC, ec.created_at DESC LIMIT 1""",
            (contact["id"], company["id"]),
        ).fetchone()
    except sqlite3.OperationalError:
        candidate = None
    if not candidate:
        issues.append(_issue("MISSING_EMAIL_CANDIDATE", NEEDS_REVIEW, "No stored professional email candidate exists."))
    else:
        candidate = dict(candidate)
        try:
            provenance = json.loads(candidate.get("provenance_json") or "null")
        except (TypeError, json.JSONDecodeError):
            provenance = None
        if (not isinstance(provenance, dict)
                or not isinstance(provenance.get("provider_id"), str)
                or not isinstance(provenance.get("tool_id"), str)
                or not isinstance(provenance.get("input_fingerprint"), str)
                or len(provenance["input_fingerprint"]) != 64
                or provenance.get("provider_id") != candidate.get("enrichment_provider_id")
                or provenance.get("tool_id") != candidate.get("enrichment_tool_id")
                or provenance.get("input_fingerprint") != candidate.get("enrichment_input_fingerprint")
                or candidate.get("attempt_status") != "Candidate"):
            issues.append(_issue("MISSING_PROVIDER_PROVENANCE", NEEDS_REVIEW, "Email-candidate enrichment provider, tool, or request fingerprint is missing."))
        email = str(candidate.get("email_address") or "").strip().casefold()
        domain = normalize_domain(company.get("normalized_domain") or company.get("company_website"))
        if "@" not in email or not domain or email.rsplit("@", 1)[-1] != domain:
            issues.append(_issue("EMAIL_DOMAIN_MISMATCH", NOT_ELIGIBLE, "Candidate email is invalid or does not match the company domain.", severe=True))
        if candidate.get("review_status") != "Needs Review":
            issues.append(_issue("EMAIL_CANDIDATE_NOT_PENDING", NOT_ELIGIBLE, "Stored candidate is not in the permitted pending-review state.", severe=True))
        if not candidate.get("verification_status"):
            issues.append(_issue("EMAIL_NOT_INDEPENDENTLY_VERIFIED", NEEDS_REVIEW, "No independent email verification record exists."))
        elif candidate["verification_status"] == "Invalid":
            issues.append(_issue("EMAIL_STATUS_INVALID", NOT_ELIGIBLE, "Independent verifier classified the address as Invalid.", severe=True))
        elif candidate["verification_status"] == "Risky":
            issues.append(_issue("EMAIL_STATUS_RISKY", NEEDS_REVIEW, "Independent verifier classified the address as Risky."))
        elif candidate["verification_status"] == "Unknown":
            issues.append(_issue("EMAIL_STATUS_UNKNOWN", NEEDS_REVIEW, "Independent verifier outcome is Unknown."))
        elif candidate["verification_status"] == "Valid":
            if not _has_trusted_email_approval(candidate["id"], company["id"]):
                issues.append(_issue("EMAIL_IDENTITY_UNAPPROVED", NEEDS_REVIEW, "A Valid mailbox result alone does not verify ownership or authorize export."))
            if candidate.get("identity_match_status") != "Matched":
                issues.append(_issue("EMAIL_IDENTITY_UNVERIFIED", NEEDS_REVIEW, "Contact-to-email identity evidence is not matched."))
            if candidate.get("decision_status") != "Eligible for Policy Approval" or not candidate.get("eligible_for_policy_approval"):
                issues.append(_issue("EMAIL_POLICY_NOT_ELIGIBLE", NEEDS_REVIEW, "Verification result has not reached the documented policy-approval boundary."))
            try:
                current_identity = load_candidate_context(candidate["id"], db_path=connection.execute("PRAGMA database_list").fetchone()[2])
            except (sqlite3.OperationalError, ValueError):
                current_identity = None
            if (current_identity is None
                    or current_identity["identity_assessment"].status != "Matched"
                    or current_identity["identity_assessment"].evidence_fingerprint != candidate.get("verification_fingerprint")):
                issues.append(_issue("EMAIL_VERIFICATION_STALE", NEEDS_REVIEW, "Contact/employer evidence changed after email verification."))
        if not candidate.get("provider_id") or not candidate.get("tool_id"):
            issues.append(_issue("MISSING_PROVIDER_PROVENANCE", NEEDS_REVIEW, "Verification provider or tool provenance is missing."))
        if candidate.get("verification_created_at") and not valid_utc_timestamp(candidate["verification_created_at"]):
            issues.append(_issue("VERIFICATION_TIMESTAMP_INVALID", NEEDS_REVIEW, "Verification timestamp is missing or is not UTC."))
    approved = bool(not issues and candidate and _has_trusted_email_approval(candidate["id"], company["id"])
                    and _effective_contact_eligibility(company["id"], connection))
    return _record("contact", contact["id"], company["id"], issues, source_ids,
                   {"contact": contact, "evidence": contact_evidence, "candidate": dict(candidate) if candidate else None},
                   approved=approved)


def _effective_contact_eligibility(company_id: str, connection) -> bool:
    # The production Contact Discovery gate is explicitly deny-all.
    return bool(can_discover_contacts(company_id, db_path=connection.execute("PRAGMA database_list").fetchone()[2]))


def _has_trusted_email_approval(candidate_id: str, company_id: str) -> bool:
    """No authenticated email approval store exists in this phase; always deny."""
    return False


def assess_company(company_id: str, *, db_path: str | Path) -> tuple[QARecord, tuple[QARecord, ...], tuple[QARecord, ...]]:
    """Assess company and associated contacts without writing to the database."""
    with connect_database(db_path) as connection:
        snapshot = _company_snapshot(connection, company_id)
        if snapshot is None:
            raise ValueError("Company does not exist.")
        all_companies = [dict(row) for row in connection.execute("SELECT * FROM companies ORDER BY id")]
        relationship_facts = []
        try:
            relationship_rows = connection.execute(
                "SELECT company_id,evidence_metadata_json FROM source_evidence WHERE evidence_metadata_json IS NOT NULL"
            )
            for evidence_row in relationship_rows:
                try:
                    facts = json.loads(evidence_row["evidence_metadata_json"])
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(facts, dict) and facts.get("related_company_id"):
                    relationship_facts.append({
                        "company_id": evidence_row["company_id"],
                        "related_company_id": facts.get("related_company_id"),
                        "same_legal_entity": facts.get("same_legal_entity") is True,
                    })
        except sqlite3.OperationalError:
            # Schema v1 has no structured relationship metadata; all domain
            # matches remain possible duplicates pending evidence review.
            relationship_facts = []
        duplicate_flags = company_duplicate_flags(all_companies, relationship_facts)
        all_contacts = [dict(row) for row in connection.execute("SELECT * FROM contacts ORDER BY id")]
        contact_flags = contact_duplicate_flags(all_contacts)
        company, projects, evidence = snapshot["company"], snapshot["projects"], snapshot["evidence"]
        rules = load_rules()
        issues, sources, has_project, project_records = _company_issues(snapshot, rules)
        if company_id in duplicate_flags:
            code = "DUPLICATE_COMPANY" if duplicate_flags[company_id][0] == "Confirmed Duplicate" else "POSSIBLE_DUPLICATE_COMPANY"
            issues.append(_issue(code, NEEDS_REVIEW, duplicate_flags[company_id][1]))
        try:
            qualification_approved = _has_current_qualified_decision(company_id, db_path=db_path)
        except (sqlite3.OperationalError, ValueError, KeyError, json.JSONDecodeError):
            qualification_approved = False
        qualification_current = qualification_approved and company.get("qualification_status") == "Qualified"
        if not qualification_current:
            issues.append(_issue("QUALIFICATION_NOT_APPROVED", NEEDS_REVIEW, "No current, evidence-bound authenticated Qualified approval is established."))
        elif not can_discover_contacts(company_id, db_path=db_path):
            issues.append(_issue("PRODUCTION_AUTHORIZATION_UNAVAILABLE", NEEDS_REVIEW, "Production contact/export authorization remains deny-all."))
        company_record = _record("company", company_id, company_id, issues, sources, snapshot,
                                 approved=bool(qualification_approved and has_project and not issues))
        contact_records = tuple(_assess_contact(connection, company, contact, evidence, contact_flags.get(contact["id"]),
                                                qualification_current=qualification_current)
                                for contact in snapshot["contacts"])
        return company_record, tuple(project_records), contact_records


def assess_database(*, db_path: str | Path) -> QAReport:
    """Evaluate all companies and contacts on a read-only snapshot."""
    with connect_database(db_path) as connection:
        company_ids = [row[0] for row in connection.execute("SELECT id FROM companies ORDER BY id")]
    companies: list[QARecord] = []
    projects: list[QARecord] = []
    contacts: list[QARecord] = []
    for company_id in company_ids:
        company, company_projects, associated = assess_company(company_id, db_path=db_path)
        companies.append(company)
        projects.extend(company_projects)
        contacts.extend(associated)
    return QAReport(str(uuid.uuid4()), POLICY_VERSION, _utc_now(), tuple(companies + projects + contacts))


def export_ready_queue(*, db_path: str | Path) -> tuple[QARecord, ...]:
    """Recompute current eligibility; never treat a persisted old result as authorization."""
    report = assess_database(db_path=db_path)
    return tuple(record for record in report.records
                 if record.entity_type in {"company", "contact"} and record.status == EXPORT_READY)
