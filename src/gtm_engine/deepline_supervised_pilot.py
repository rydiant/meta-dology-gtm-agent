"""One supervised Deepline sourcing run, isolated from production and SQLite."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile

from . import manual_pilot as pilot
from .contacts.evidence import validate_contact_evidence
from .contacts.normalization import normalize_identity, normalize_profile_url, normalize_provider_match
from .enrichment.validation import PERSONAL_DOMAINS, normalize_domain, normalize_email
from .export.csv_utils import encode_csv
from .verification.normalization import normalize_millionverifier, safe_raw_response

BRAVE = "brave_web_search"
COMPANY = "free_simple_company_search"
PEOPLE = "search_contact"
EMAIL = "datagma_find_email"
VERIFY = "millionverifier_verify_email"
# Hundredths of a credit. Both the quote and unit must match before dispatch.
PROJECT_SEARCHES = (
    'US municipal development agreement "total development cost" "million" mixed-use developer',
    'site:.gov planning commission multifamily development "total project cost" "million" applicant',
    'US real estate developer announces groundbreaking "development cost" "million" mixed-use construction',
)

LIMITS = {
    BRAVE: (10, len(PROJECT_SEARCHES), r"0\.1 Deepline credits / \$0\.01 per call \(managed by Deepline\)"),
    COMPANY: (0, 1, r"Free"),
    PEOPLE: (0, 1, r"Free — [\d,]+ results remaining \(managed by Deepline\)"),
    EMAIL: (14, 1, r"0\.14 Deepline credits / \$0\.014 per result \(managed by Deepline\)"),
    VERIFY: (6, 1, r"0\.06 Deepline credits / \$0\.006 per result \(managed by Deepline\)"),
}
PROJECT_FIELDS = {
    "company_name", "company_website", "us_presence", "us_presence_url", "entity_type", "entity_url",
    "project_name", "developer_name", "developer_relationship", "developer_url",
    "project_stage", "project_status", "activity_url", "uncertainty_notes",
}
TITLES = "Chief Development Officer OR VP of Development OR Head of Development OR Director of Development OR CEO"


class PilotBlocked(RuntimeError):
    """A safe stopping point that requires operator action."""


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    content = (json.dumps(value, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode()
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def exclusive(path):
    # On a crash the lock is intentionally retained for operator reconciliation.
    try:
        lock = path.open("xb")
    except FileExistsError as error:
        raise PilotBlocked("Run or budget is locked. Reconcile an interrupted operation before clearing a stale lock.") from error
    try:
        with lock:
            lock.write(str(os.getpid()).encode())
        yield
    finally:
        path.unlink()


def approval_for(directory, name):
    path = pilot._private_file(directory, name, ".json")
    if not path.is_file():
        raise PilotBlocked("A run-specific operator approval file is required.")
    value = read_json(path)
    fields = {"run_id", "workspace", "approved_by", "expires_at", "max_credit_hundredths", "max_calls"}
    if not isinstance(value, dict) or set(value) != fields or value["run_id"] != directory.name:
        raise PilotBlocked("Approval format or run ID is invalid.")
    for field in ("workspace", "approved_by"):
        if not isinstance(value[field], str) or not value[field].strip() or pilot.contains_sensitive_data(value[field]):
            raise PilotBlocked("Approval must name its workspace and operator.")
    expiry = value["expires_at"]
    if (not pilot.valid_utc_timestamp(expiry)
            or datetime.fromisoformat(expiry.replace("Z", "+00:00")) <= datetime.now(timezone.utc)):
        raise PilotBlocked("Approval expiry is invalid or has passed.")
    cap, limits = value["max_credit_hundredths"], value["max_calls"]
    if (type(cap) is not int or not 0 <= cap <= 100 or not isinstance(limits, dict)
            or any(tool not in LIMITS or type(count) is not int or not 1 <= count <= LIMITS[tool][1]
                   for tool, count in limits.items())):
        raise PilotBlocked("Approval exceeds pilot limits or contains an unsupported provider.")
    return value


class Deepline:
    def __init__(self):
        if os.name == "nt":
            executable = shutil.which("deepline.exe")
            if executable:
                command = [executable]
            else:
                shim = shutil.which("deepline.cmd")
                node = shutil.which("node.exe")
                script = Path(shim).parent / "node_modules/deepline/dist/cli/index.mjs" if shim else None
                if not node or not script or not script.is_file():
                    raise PilotBlocked("A Deepline executable or its installed npm entry point is required.")
                command = [node, str(script)]
        else:
            command = ["deepline"]
        self.prefix = command + ["--maintenance", "off"]

    def _read(self, args):
        try:
            result = subprocess.run(self.prefix + args + ["--json"], capture_output=True,
                                    encoding="utf-8", timeout=95, check=False, shell=False)
            data = json.loads(result.stdout)
        except (OSError, subprocess.TimeoutExpired, UnicodeError, ValueError) as error:
            raise PilotBlocked("Deepline CLI failed or timed out. Any reserved dispatch requires reconciliation.") from error
        if result.returncode or not isinstance(data, dict) or data.get("ok") is False:
            raise PilotBlocked("Deepline CLI returned an error. Check provider status and reconcile any hold.")
        return data

    def workspace(self):
        result = self._read(["auth", "status"])
        workspace = result.get("workspace")
        return workspace.get("name") if result.get("connected") is True and isinstance(workspace, dict) else None

    def describe(self, tool):
        return self._read(["describe", tool, "--tool"])

    def execute(self, tool, inputs, operation, directory):
        # An @file argument keeps contact data out of the process command line.
        with NamedTemporaryFile(dir=directory, suffix=".json", delete=False) as handle:
            payload = Path(handle.name)
            handle.write(json.dumps(inputs, ensure_ascii=True).encode())
        try:
            response = self._read(["tools", "execute", tool, "--input", "@" + str(payload),
                                   "--idempotency-key", operation])
            echoes = [response[key] for key in ("idempotency_key", "idempotencyKey") if key in response]
            if not echoes or any(echo != operation for echo in echoes):
                raise PilotBlocked("Deepline did not confirm the operation key. The reservation is retained.")
            return response
        finally:
            payload.unlink(missing_ok=True)

    def billing(self, request):
        return self._read(["billing", "usage", "--request-id", request])


def posted_charge(data, request, tool):
    page = data.get("recent", {})
    if (page.get("request_id") != request or page.get("total_is_exact") is not True
            or page.get("incomplete") is not False or page.get("has_more") is not False):
        return None
    entries = page.get("entries")
    if not isinstance(entries, list) or len(entries) != 1:
        return None
    entry = entries[0]
    if (entry.get("request_id") != request or entry.get("operation") != tool
            or entry.get("charge_finality") != "final" or entry.get("charge_state") not in {"posted", "free", "released"}):
        return None
    value = entry.get("credits")
    if type(value) not in (int, float):
        return None
    amount = Decimal(str(value)) * 100
    return int(amount) if amount.is_finite() and 0 <= amount == amount.to_integral_value() else None


def provider_bound(tool, inputs, catalog):
    bound, _, price_pattern = LIMITS[tool]
    quote = catalog.get("cost")
    if (catalog.get("id") != tool or catalog.get("connected") is not True
            or not isinstance(quote, str) or not re.fullmatch(price_pattern, quote)):
        raise PilotBlocked("Provider price, charging unit, or connection could not be verified.")
    if tool == PEOPLE:
        contract = catalog.get("inputs", {}).get("free_only", {})
        if (inputs.get("free_only") is not True or contract.get("type") != "boolean"
                or "Never charge overage" not in contract.get("description", "")):
            raise PilotBlocked("People search must have a verified no-overage contract.")
    if tool == EMAIL:
        raise PilotBlocked("Datagma documents a per-result price without a hard maximum per request. No email lookup was dispatched.")
    if tool == VERIFY:
        email = inputs.get("email")
        if (set(inputs) != {"email"} or not isinstance(email, str) or normalize_email(email) != email
                or "Verify one email address" not in catalog.get("description", "")
                or catalog.get("outputs", {}).get("email", {}).get("type") != "string"):
            raise PilotBlocked("Single-mailbox verification billing could not be bounded.")
    return bound


class Budget:
    def __init__(self, directory, approval_name, provider):
        self.directory, self.approval_name, self.provider = directory, approval_name, provider
        self.path = pilot._private_file(directory, "execution-report.json", ".json")

    def _events(self):
        return read_json(self.path) if self.path.exists() else {"approval_sha256": None, "operations": {}}

    def _save(self, report):
        operations = report["operations"].values()
        report["posted_credit_hundredths"] = sum(o["posted"] or 0 for o in operations)
        report["held_credit_hundredths"] = sum(o["bound"] for o in operations if o["posted"] is None)
        write_json(self.path, report)

    def call(self, step, tool, inputs):
        # Check the slot and reserve under one lock. Keep it through dispatch and receipt write.
        with exclusive(self.directory / ".budget.lock"):
            approval = approval_for(self.directory, self.approval_name)
            if tool not in approval["max_calls"] or self.provider.workspace() != approval["workspace"]:
                raise PilotBlocked("Tool is outside the approved scope or the authenticated workspace changed.")
            report = self._events()
            fingerprint = digest(approval)
            if report["approval_sha256"] not in (None, fingerprint):
                raise PilotBlocked("Approval changed after this run began.")
            report["approval_sha256"] = fingerprint
            operations = report["operations"]
            bound = LIMITS[tool][0]
            operation_id = digest([fingerprint, tool, inputs])
            receipt = pilot._private_file(self.directory, step + "-receipt.json", ".json")
            for name, event in operations.items():
                if name != step and event["id"] == operation_id:
                    raise PilotBlocked("Duplicate provider operation.")
            total = sum(o["posted"] or 0 for o in operations.values())
            if any(o["posted"] is not None and o["posted"] > o["bound"] for o in operations.values()):
                raise PilotBlocked("A posted charge exceeded its bound. The run is stopped.")
            event = operations.get(step)
            if event is not None:
                if event["id"] != operation_id or event["tool"] != tool or not receipt.is_file():
                    raise PilotBlocked("Existing operation changed or lacks a receipt. Reconcile it before proceeding.")
                result = read_json(receipt)
                if digest(result) != event.get("receipt_sha256"):
                    raise PilotBlocked("Saved receipt is inconsistent with the run ledger.")
            else:
                if any(o["posted"] is None for o in operations.values()):
                    raise PilotBlocked("An unresolved provider hold blocks new calls.")
                if receipt.exists() or total + bound > approval["max_credit_hundredths"]:
                    raise PilotBlocked("Budget exhausted or an unexpected receipt exists.")
                if sum(o["tool"] == tool for o in operations.values()) >= approval["max_calls"][tool]:
                    raise PilotBlocked("Tool call limit exhausted.")
                catalog = self.provider.describe(tool)
                bound = provider_bound(tool, inputs, catalog)
                event = operations[step] = {"id": operation_id, "tool": tool, "bound": bound,
                                            "quote": catalog["cost"], "posted": None, "reserved_at": now()}
                self._save(report)
                response = self.provider.execute(tool, inputs, operation_id, self.directory)
                result = json.loads(safe_raw_response(response, max_bytes=2_000_000))
                write_json(receipt, result)
                event.update(receipt_sha256=digest(result), request_id=result.get("job_id"),
                             received_at=now(), response_status=result.get("status"))
                self._save(report)
            if event["posted"] is None:
                request = result.get("job_id")
                if not isinstance(request, str) or not re.fullmatch(r"[\w:.-]{1,200}", request):
                    raise PilotBlocked("Provider response has no usable request ID.")
                billing = self.provider.billing(request)
                event["posted"] = posted_charge(billing, request, tool)
                if event["posted"] is not None:
                    entry = billing["recent"]["entries"][0]
                    event["settlement"] = {key: entry.get(key) for key in ("charge_state", "charge_finality", "created_at")}
                self._save(report)
                if event["posted"] is None:
                    raise PilotBlocked("Billing is unresolved. Rerun to check the existing request without redispatch.")
                if event["posted"] > bound:
                    raise PilotBlocked("A posted charge exceeded its bound. The run is stopped.")
            if result.get("status") not in {"completed", "no_result"}:
                raise PilotBlocked("Provider response is incomplete or failed. No retry was attempted.")
            return result


def raw_result(receipt):
    if receipt.get("status") != "completed":
        return {}
    envelope = receipt.get("toolResponse")
    if not isinstance(envelope, dict):
        return {}
    raw = envelope.get("rawV2")
    if not isinstance(raw, dict):
        raw = envelope.get("raw")
    return raw if isinstance(raw, dict) else {}


def object_rows(raw, *paths):
    for path in paths:
        value = raw
        for key in path.split("."):
            value = value.get(key) if isinstance(value, dict) else None
        if isinstance(value, list):
            return value if all(isinstance(item, dict) for item in value) else []
    return []


def project_row(review, hits):
    if not isinstance(review, dict) or not isinstance(review.get("row"), dict):
        raise PilotBlocked("Project review must supply an object with a Phase 11 project row.")
    supplied = review["row"]
    if set(supplied) - PROJECT_FIELDS or any(not isinstance(v, str) for v in supplied.values()):
        raise PilotBlocked("Project review contains unsupported fields.")
    sources = review.get("sources")
    if not isinstance(sources, list) or not sources or any(
        not isinstance(item, dict) or not isinstance(item.get("url"), str)
        or not pilot._source(item["url"]) or not pilot._timestamp(item.get("accessed_at"))
        or not isinstance(item.get("excerpt"), str) or not item["excerpt"].strip() for item in sources
    ):
        raise PilotBlocked("Inspect and register original source URLs, excerpts, and UTC access times.")
    urls = {item["url"] for item in sources}
    if not urls.intersection(item.get("url") for item in hits if isinstance(item.get("url"), str)):
        raise PilotBlocked("Source register must include an inspected discovery result.")
    row = dict.fromkeys(pilot.INPUT_FIELDS, "")
    row.update(supplied, record_id="project-first-1", researched_at_utc=max(s["accessed_at"] for s in sources))
    for field in pilot.URL_FIELDS:
        if row[field] not in urls:
            row[field] = ""
    costs = review.get("costs", [])
    if not isinstance(costs, list):
        raise PilotBlocked("Project costs must be a list of sourced amounts.")
    eligible = [
        item for item in costs if isinstance(item, dict) and item.get("url") in urls
        and item.get("basis") in {"development_cost", "total_development_cost", "total_project_cost"}
        and isinstance(item.get("usd"), str) and re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,2})?", item["usd"])
    ]
    if len({Decimal(item["usd"]) for item in eligible}) > 1:
        row["uncertainty_notes"] = "Conflicting documented development costs."
    elif eligible:
        item = eligible[0]
        row.update(project_value_usd=item["usd"], value_basis=item["basis"], value_url=item["url"])
    return row


def publish(directory, row):
    research = pilot._private_file(directory, "project-research.csv", ".csv")
    pilot._replace(research, encode_csv(pilot.INPUT_FIELDS, [row] if row else []))
    results = pilot.assess(directory, research.name)
    pilot._replace(pilot._private_file(directory, "review.csv", ".csv"), encode_csv(pilot.OUTPUT_FIELDS, results))
    write_json(pilot._private_file(directory, "qualification.json", ".json"), [
        {key: item[key] for key in ("record_id", "qualification_status", "qualification_reasons", "snapshot")}
        for item in results
    ])
    return results[0] if results else None


def require_review(directory, approval, stage, description, material, ask):
    path = pilot._private_file(directory, stage + "-approval.json", ".json")
    fingerprint = digest(material)
    if path.exists():
        if read_json(path).get("fingerprint") != fingerprint:
            raise PilotBlocked("Reviewed evidence changed. Start a new approved run.")
        return
    if ask(description + ' Type APPROVE to proceed: ') != "APPROVE":
        raise PilotBlocked("Manual review was not approved.")
    write_json(path, {"fingerprint": fingerprint, "operator": approval["approved_by"], "at": now()})


def reviewed_contact(review, candidates):
    if not isinstance(review, dict) or not isinstance(review.get("profile_url"), str):
        raise PilotBlocked("Choose a provider profile and document independent current employment.")
    profile = normalize_profile_url(review["profile_url"])
    matches = [person for person in candidates if profile and normalize_profile_url(person["profile_url"]) == profile]
    if len(matches) != 1 or not all(matches[0][key] for key in ("first_name", "last_name")):
        raise PilotBlocked("Contact identity is missing, ambiguous, or missing given and family names.")
    records = review.get("evidence")
    if not isinstance(records, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("source_url"), str)
        or not pilot._source(item["source_url"]) or not pilot._timestamp(item.get("source_accessed_at"))
        for item in records
    ):
        raise PilotBlocked("Contact review must include safe evidence URLs and actual UTC access times.")
    if not any(row.get("evidence_type") == "employment" and normalize_profile_url(row["source_url"]) != profile
               for row in records):
        raise PilotBlocked("Independent employer evidence is missing.")
    person = validate_contact_evidence(matches[0].copy(), records,
                                       allowed_personas=["priority_1", "priority_2", "priority_3"])
    if person["research_status"] != "Accepted":
        raise PilotBlocked("Contact identity, exact current employer, or relevant development responsibilities need review.")
    return person


def verification_fields(receipt):
    if receipt.get("status") != "completed":
        return None, None
    raw = raw_result(receipt)
    body = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    result = body.get("email_status", body.get("result"))
    # Prefer the documented semantic field when the envelope exposes it.
    fields = receipt.get("fields")
    if isinstance(fields, dict):
        status = fields.get("email_status")
        if isinstance(status, dict) and isinstance(status.get("value"), dict):
            semantic = status["value"]
            if isinstance(result, dict) and any(
                key in result and key in semantic and result[key] != semantic[key]
                for key in ("status", "verdict", "verified", "signals")
            ):
                return body.get("email"), None
            result = semantic
    return body.get("email"), result


def run(directory, approval_name, provider, ask=input):
    approval = approval_for(directory, approval_name)
    budget = Budget(directory, approval_name, provider)

    def file(name):
        return pilot._private_file(directory, name, ".json")

    def reviewed_file(name, message):
        path = file(name)
        if not path.is_file():
            raise PilotBlocked(message)
        return read_json(path)

    with exclusive(directory / ".pilot.lock"):
        search_count = approval["max_calls"].get(BRAVE, 0)
        if not search_count:
            raise PilotBlocked("No project discovery searches are approved.")
        if approval["max_credit_hundredths"] < search_count * LIMITS[BRAVE][0]:
            raise PilotBlocked("Budget cannot cover the approved project discovery searches.")
        hits_by_url = {}
        for index, query in enumerate(PROJECT_SEARCHES[:search_count], start=1):
            result = budget.call(f"discovery-{index}", BRAVE, {"query": query, "country": "us", "language": "en"})
            for hit in object_rows(raw_result(result), "data.results", "results"):
                url = hit.get("url")
                if isinstance(url, str) and pilot._source(url):
                    hits_by_url.setdefault(url, {"url": url, "search": index, "job_id": result.get("job_id")})
        hits = list(hits_by_url.values())
        write_json(file("discovery-results.json"), hits)
        if not hits:
            publish(directory, None)
            raise PilotBlocked("Project-first search returned no usable hits.")
        review = reviewed_file("project-source-review.json",
                               "Inspect discovery-results.json and the original sources. Save project-source-review.json and rerun.")
        row = project_row(review, hits)
        write_json(file("source-register.json"), review["sources"])
        qualification = publish(directory, row)
        if qualification["qualification_status"] != "Qualified":
            raise PilotBlocked("Project and company evidence did not qualify. See review.csv.")

        domain = normalize_domain(pilot._source(row["company_website"]))
        if not domain or domain in PERSONAL_DOMAINS:
            row["uncertainty_notes"] = "An exact official developer domain was not established."
            publish(directory, row)
            raise PilotBlocked("An exact official developer domain was not established.")
        sql = ("SELECT company_name, domain FROM companies "
               f"WHERE normalized_domain = '{domain}' LIMIT 3")
        company = budget.call("company", COMPANY, {"sql": sql})
        matches = object_rows(raw_result(company), "rows", "data.rows")
        if (len(matches) != 1 or normalize_domain(matches[0].get("domain")) != domain
                or not isinstance(matches[0].get("company_name"), str)
                or normalize_identity(matches[0]["company_name"]) != normalize_identity(row["company_name"])):
            row["uncertainty_notes"] = "Directory identity is missing, mismatched, or ambiguous."
            publish(directory, row)
            raise PilotBlocked("Directory identity is missing, mismatched, or ambiguous.")
        require_review(directory, approval, "company", "Review company, project and source register.",
                       [approval, qualification["snapshot"], review, matches], ask)
        people = budget.call("people", PEOPLE, {"domain": domain, "free_only": True, "page_size": 3,
                                               "title_filters": [{"name": "development", "filter": TITLES}]})
        persons = object_rows(raw_result(people), "output.persons", "data.output.persons", "persons")
        identity = {"id": row["record_id"], "company_name": row["company_name"], "company_website": row["company_website"]}
        candidates = [normalize_provider_match(item, identity, domain) for item in persons]
        write_json(file("decision-makers.json"), candidates)
        if not candidates:
            raise PilotBlocked("No decision-maker candidates returned.")
        contact_review = reviewed_file("contact-source-review.json",
                                       "Confirm current employment and role. Save contact-source-review.json and rerun.")
        person = reviewed_contact(contact_review, candidates)
        write_json(file("decision-maker-evidence.json"), person)
        row.update(decision_maker_name=person["full_name"], decision_maker_title=person["job_title"],
                   decision_maker_company=row["company_name"], decision_maker_url=next(
                       evidence["source_url"] for evidence in person["evidence"]
                       if evidence["evidence_type"] == "employment"
                       and normalize_profile_url(evidence["source_url"]) != normalize_profile_url(person["profile_url"])))
        publish(directory, row)
        require_review(directory, approval, "contact", "Approve paid lookup for the single evidence-reviewed contact.",
                       [approval, qualification["snapshot"], person], ask)
        enriched = budget.call("enrichment", EMAIL, {"firstName": person["first_name"], "lastName": person["last_name"],
                                                    "companyDomain": domain})
        raw = raw_result(enriched)
        result = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        email = normalize_email(result.get("email"))
        response_domain = result.get("emailDomain", result.get("company_domain"))
        if (not email or email.rsplit("@", 1)[1] != domain
                or (response_domain is not None and normalize_domain(response_domain) != domain)):
            raise PilotBlocked("Enrichment did not return a professional email on the exact developer domain.")
        row["candidate_email"] = email
        publish(directory, row)
        verified = budget.call("verification", VERIFY, {"email": email})
        address, flags = verification_fields(verified)
        outcome = normalize_millionverifier(submitted_email=email, response_email=address, email_status=flags)
        receipt = file("verification-receipt.json")
        receipt_sha = hashlib.sha256(receipt.read_bytes()).hexdigest()
        performed = budget._events()["operations"]["verification"]["received_at"]
        proof = {"email": email, "result": outcome.status, "verifier": "Deepline MillionVerifier",
                 "checked_at_utc": performed, "evidence_url": f"local:{receipt.name}:{receipt_sha}",
                 "evidence_excerpt": f"Address: {email}\nResult: {outcome.status}"}
        write_json(file("verification-report.json"), proof)
        row["email_verification_file"] = "verification-report.json"
        publish(directory, row)
        write_json(file("pilot-status.json"), {"qualification": "Qualified", "deliverability": outcome.status,
                                              "mailbox_ownership": "Requires separate human evidence",
                                              "disposition": "Needs human review"})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("--target", type=int, choices=[1], default=1)
    parser.add_argument("--approval-file", default="approval.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        directory = pilot._private_directory(args.private_dir)
        if args.dry_run:
            print(f"Dry run, zero provider calls. Target: {args.target}. Up to {len(PROJECT_SEARCHES)} research queries:")
            for query in PROJECT_SEARCHES:
                print(f"- {query}")
            return 0
        approval_for(directory, args.approval_file)
        run(directory, args.approval_file, Deepline())
    except PilotBlocked as error:
        parser.exit(2, f"Supervised pilot stopped: {error}\n")
    except (OSError, ValueError, TypeError, AttributeError, KeyError, EOFError):
        parser.exit(2, "Supervised pilot stopped: invalid private input, receipt, or unavailable local review.\n")
    print("Phase 11 review is in review.csv. Mailbox ownership still requires separate review.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
