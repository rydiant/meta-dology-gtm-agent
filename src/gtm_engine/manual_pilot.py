"""Phase 11 manual review of operator-supplied research. No network or database access."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .enrichment.validation import PERSONAL_DOMAINS, normalize_email
from .export.csv_utils import encode_csv
from .qualification.company import evaluate_company_rules
from .qualification.decisions import decide_qualification
from .qualification.engine import rules_fingerprint
from .qualification.evidence import VIOLATED
from .qualification.project import canonical_stage, evaluate_project_rules
from .qualification.rules import load_rules
from .repository import _normalize_name, _normalize_website
from .research.validation import contains_sensitive_data, valid_http_url, valid_utc_timestamp

REPOSITORY = Path(__file__).resolve().parents[2]
INPUT_FIELDS = (
    "record_id", "company_name", "company_website", "us_presence", "us_presence_url", "entity_type", "entity_url",
    "project_name", "developer_name", "developer_relationship", "developer_url", "project_stage", "project_status",
    "activity_url", "project_value_usd", "value_basis", "value_url", "researched_at_utc", "uncertainty_notes",
    "decision_maker_name", "decision_maker_title", "decision_maker_company", "decision_maker_url",
    "candidate_email", "email_verification_file",
)
URL_FIELDS = ("us_presence_url", "entity_url", "developer_url", "activity_url", "value_url", "decision_maker_url")
OUTPUT_FIELDS = (
    "record_id", "snapshot", "scope", "company_name", "company_website", "us_presence", "entity_type", "project_name",
    "project_stage", "project_status", "project_value_usd", "value_basis", "developer_name", "developer_relationship", "qualification_status",
    "qualification_reasons", "researched_at_utc", *URL_FIELDS,
    "decision_maker_name", "decision_maker_title", "decision_maker_company", "decision_maker_status", "candidate_email",
    "email_verification_status", "verifier", "email_checked_at_utc", "email_evidence_url", "email_evidence_sha256",
)
REPORT_FIELDS = {"email", "result", "verifier", "checked_at_utc", "evidence_url", "evidence_excerpt"}


def _private_directory(path: Path) -> Path:
    directory = path.expanduser().resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("Choose an existing approved private directory.")
    if (directory == REPOSITORY or directory.is_relative_to(REPOSITORY)) and not directory.is_relative_to(
        REPOSITORY / "private_leads"
    ):
        raise ValueError("In-repository pilot files must be under the ignored private_leads directory.")
    return directory


def _private_file(directory: Path, name: str, suffix: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name) or Path(name).suffix.lower() != suffix:
        raise ValueError(f"Use a simple {suffix} filename inside the approved private directory.")
    path = directory / name
    if path.resolve() != path:
        raise ValueError("Private pilot files cannot be symbolic links or redirects.")
    return path


def _source(value: str) -> str:
    if not valid_http_url(value) or contains_sensitive_data(unquote(value)) or re.search(r"[\x00-\x20\\]", value):
        return ""
    fragment = urlsplit(value).fragment
    return value if not fragment or valid_http_url("https://validation.invalid/?" + fragment) else ""


def _timestamp(value: str) -> bool:
    return valid_utc_timestamp(value) and datetime.fromisoformat(
        value.replace("Z", "+00:00")
    ) <= datetime.now(timezone.utc)


def _company_domain(website: str) -> str:
    return (_normalize_website(website)[1] or "") if website else ""


def _qualification(row: dict, sources: dict, rules: dict, duplicate: bool) -> tuple[str, str]:
    if duplicate:
        return "Needs Review", "Duplicate company name or website; resolve conflicting rows before review."
    if not row["company_name"] or not _timestamp(row["researched_at_utc"]):
        return "Needs Review", "Company name and a valid, nonfuture UTC research timestamp are required."
    if row["uncertainty_notes"]:
        return "Needs Review", "Unresolved research conflict or uncertainty is recorded in the input."
    company_id, project_id = row["record_id"], f'{row["record_id"]}:project'
    facts = {}

    def attest(fact, entity, value, source, **details):
        if sources[source] and value is not None and value != "":
            facts.setdefault(fact, []).append({
                "entity_id": entity, "value": value, "reviewed_asserted": True, **details,
            })

    attest("us_business_presence", company_id, {"yes": True, "no": False}.get(row["us_presence"].lower()), "us_presence_url")
    attest("eligible_prospect_entity", company_id, row["entity_type"], "entity_url")
    if (row["project_name"] and _normalize_name(row["developer_name"]) == _normalize_name(row["company_name"])
            and row["developer_relationship"].casefold() in {"direct", "redeveloper"}):
        for entity in (company_id, project_id):
            attest("direct_development_involvement", entity, "direct", "developer_url")
        attest("project_developer_identity", project_id, True, "developer_url")

    stage = canonical_stage(row["project_stage"])
    status = {"active": True, "inactive": False}.get(row["project_status"].lower())
    if row["project_name"]:
        attest("project_stage", project_id, stage, "activity_url", current=True)
        attest("project_current_status", project_id, status, "activity_url", current=True)
        amount_text = row["project_value_usd"]
        if re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,2})?", amount_text):
            exact = Decimal(amount_text)
            amount = int(exact) if exact == int(exact) else float(exact)
            if Decimal(str(amount)) == exact:
                attest("project_total_development_value_usd", project_id, amount, "value_url",
                       currency="USD", value_type=row["value_basis"].lower())

    company, company_missing, company_conflicts = evaluate_company_rules(facts, company_id)
    project, project_missing, project_conflicts = evaluate_project_rules(
        {"id": project_id, "project_name": row["project_name"], "project_stage": stage}, facts, rules,
    )
    outcome, _ = decide_qualification(company, [{"project_id": project_id, "rule_results": project}])
    failed = [key.replace("_", " ") for key, result in (company | project).items() if result["state"] == VIOLATED]
    reasons = [f"Documented rule failure: {label}" for label in failed]
    if outcome == "Qualified":
        return outcome, "Supplied sources support the company and one eligible current project; manual review required."
    if outcome == "Needs Review":
        reasons.extend(company_missing + project_missing + company_conflicts + project_conflicts)
        if failed:
            reasons.append("One supplied project fails; evidence for another qualifying project is required.")
    return outcome, " | ".join(reasons)


def _email_evidence(directory: Path, row: dict, domain: str) -> dict:
    email = row["candidate_email"]
    normalized = normalize_email(email)
    if not domain or domain in PERSONAL_DOMAINS or not normalized or normalized.rsplit("@", 1)[-1] != domain:
        return {"email_verification_status": "Unverified"}
    out = {"candidate_email": email, "email_verification_status": "Unverified"}
    if not row["email_verification_file"]:
        return out
    try:
        data = _private_file(directory, row["email_verification_file"], ".json").read_bytes()
        report = json.loads(data)
    except (OSError, ValueError):
        return out
    if (not isinstance(report, dict) or set(report) != REPORT_FIELDS
            or any(not isinstance(value, str) or not value.strip() for value in report.values())):
        return out
    result = report["result"].strip().title()
    evidence_ref = report["evidence_url"]
    source = _source(evidence_ref)
    local = re.fullmatch(r"local:(verification-receipt\.json):([0-9a-f]{64})", evidence_ref)
    if local:
        try:
            receipt = _private_file(directory, local[1], ".json").read_bytes()
            if hashlib.sha256(receipt).hexdigest() == local[2]:
                source = evidence_ref
        except (OSError, ValueError):
            pass
    evidence_lines = [line.strip() for line in report["evidence_excerpt"].splitlines()]
    evidence_addresses = [line.partition(":")[2].strip() for line in evidence_lines if line.lower().startswith("address:")]
    evidence_results = [line.partition(":")[2].strip().title() for line in evidence_lines if line.lower().startswith("result:")]
    if (report["email"].strip() != email or evidence_addresses != [email] or evidence_results != [result]
            or not _timestamp(report["checked_at_utc"]) or contains_sensitive_data(report["verifier"])
            or not source or result not in {"Valid", "Invalid", "Risky", "Unknown"}):
        return out
    return {
        **out, "email_verification_status": f"{result} (evidence supplied)", "verifier": report["verifier"],
        "email_checked_at_utc": report["checked_at_utc"], "email_evidence_url": source,
        "email_evidence_sha256": hashlib.sha256(data).hexdigest(),
    }


def _read_input(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        if reader.fieldnames != list(INPUT_FIELDS):
            raise ValueError("Input headers must match the Phase 11 template.")
        records = []
        ids = set()
        for raw in reader:
            if None in raw or None in raw.values():
                raise ValueError(f"Malformed CSV record at line {reader.line_num}.")
            row = {key: value.strip() for key, value in raw.items()}
            record_id = row["record_id"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", record_id) or record_id in ids:
                raise ValueError(f"A unique record ID is required at line {reader.line_num}.")
            if any(contains_sensitive_data(value) for key, value in row.items()
                   if key not in URL_FIELDS and key not in {"company_website", "candidate_email"}):
                raise ValueError(f"Remove credentials or unintended personal details at line {reader.line_num}.")
            ids.add(record_id)
            records.append(row)
    return records


def assess(directory: Path, input_name: str) -> list[dict]:
    if input_name.casefold() == "review.csv":
        raise ValueError("Use the original research CSV as input.")
    rows = _read_input(_private_file(directory, input_name, ".csv"))
    rules = load_rules()
    domains = [_company_domain(_source(row["company_website"])) for row in rows]
    names = Counter(_normalize_name(row["company_name"]) for row in rows if row["company_name"])
    domain_counts = Counter(domain for domain in domains if domain)
    report = []
    for row, domain in zip(rows, domains, strict=True):
        sources = {key: _source(row[key]) for key in URL_FIELDS}
        duplicate = names[_normalize_name(row["company_name"])] > 1 or domain_counts[domain] > 1
        status, reasons = _qualification(row, sources, rules, duplicate)
        has_contact = (
            row["decision_maker_name"] and row["decision_maker_title"] and row["company_name"]
            and _normalize_name(row["decision_maker_company"]) == _normalize_name(row["company_name"])
            and sources["decision_maker_url"] and _timestamp(row["researched_at_utc"])
        )
        result = {
            **{field: row[field] for field in OUTPUT_FIELDS if field in row and field != "candidate_email"},
            **sources, "company_website": _source(row["company_website"]),
            "scope": "MANUAL PILOT ONLY — NO PRODUCTION AUTHORIZATION",
            "qualification_status": status, "qualification_reasons": reasons,
            "decision_maker_status": "Evidence supplied" if has_contact else "Needs Review",
            **_email_evidence(directory, row, domain),
        }
        snapshot = json.dumps([rules_fingerprint(rules), row, result], sort_keys=True, ensure_ascii=True)
        result["snapshot"] = hashlib.sha256(snapshot.encode()).hexdigest()
        report.append(result)
    return report


def _replace(path: Path, payload: bytes) -> None:
    replacement = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            replacement = Path(temporary.name)
            temporary.write(payload)
        os.replace(replacement, path)
    finally:
        if replacement is not None:
            replacement.unlink(missing_ok=True)


def _record_review(directory: Path, args: argparse.Namespace) -> None:
    record = next((item for item in assess(directory, args.input) if item["record_id"] == args.record_id), None)
    if not record or record["snapshot"] != args.snapshot:
        raise ValueError("The reviewed snapshot is missing or stale. Assess the corrected input first.")
    if args.decision == "Accepted" and (
        record["qualification_status"], record["decision_maker_status"], record["email_verification_status"]
    ) != ("Qualified", "Evidence supplied", "Valid (evidence supplied)"):
        raise ValueError("Manual acceptance requires qualifying evidence, decision-maker evidence and a valid mailbox report.")
    reviewer, reason = args.reviewer.strip(), args.reason.strip()
    if not all((reviewer, reason)) or any(contains_sensitive_data(value) for value in (reviewer, reason)):
        raise ValueError("Provide a reviewer name and concise reason without credentials or email addresses.")
    entry = {
        "scope": "manual_pilot_only", "record_id": record["record_id"], "snapshot": record["snapshot"],
        "reviewer": reviewer, "reviewed_at_utc": datetime.now(timezone.utc).isoformat(),
        "decision": args.decision, "reason": reason,
    }
    log = _private_file(directory, "review_log.jsonl", ".jsonl")
    history = log.read_bytes() if log.exists() else b""
    if history and not history.endswith(b"\n"):
        raise ValueError("Review log ends with an incomplete entry. Preserve it and resolve the issue before continuing.")
    for line in history.splitlines():
        try:
            old = json.loads(line)
        except ValueError as error:
            raise ValueError("Review log contains an unreadable entry. Preserve it before investigating.") from error
        if not isinstance(old, dict) or old.get("scope") != "manual_pilot_only":
            raise ValueError("An existing file is not a Phase 11 review log.")
    _replace(log, history + (json.dumps(entry, ensure_ascii=True) + "\n").encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 11 local manual pilot. No production authorization.")
    parser.add_argument("--private-dir", type=Path, required=True, help="Existing approved private directory.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("assess", "review"):
        command = commands.add_parser(name)
        command.add_argument("--input", required=True, help="Research CSV basename in the private directory.")
    review = commands.choices["review"]
    review.add_argument("--record-id", required=True)
    review.add_argument("--snapshot", required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--decision", choices=("Accepted", "Needs Review", "Rejected"), required=True)
    review.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    try:
        directory = _private_directory(args.private_dir)
        if args.command == "assess":
            rows = assess(directory, args.input)
            _replace(_private_file(directory, "review.csv", ".csv"), encode_csv(OUTPUT_FIELDS, rows))
            print(f"Wrote {len(rows)} manual-pilot review rows to review.csv.")
        else:
            _record_review(directory, args)
            print("Recorded the manual decision in review_log.jsonl.")
    except (ValueError, csv.Error) as error:
        parser.exit(2, f"Manual pilot: {error}\n")
    except OSError:
        parser.exit(2, "Manual pilot: unable to read or write the selected private files.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
