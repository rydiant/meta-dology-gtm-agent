"""Convert a saved free Deepline company search response into Phase 11 input."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
from pathlib import Path

from .manual_pilot import INPUT_FIELDS, _private_directory, _private_file, _replace, _timestamp
from .research.validation import contains_sensitive_data

TOOL_ID = "free_simple_company_search"
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", re.ASCII)


def candidate_rows(capture: dict) -> list[dict[str, str]]:
    """Carry over identity hints only. Provider matches do not attest ICP facts."""
    if not isinstance(capture, dict) or capture.get("tool_id") != TOOL_ID:
        raise ValueError("Expected a free Deepline company search capture.")
    captured_at = capture.get("captured_at_utc")
    receipt = capture.get("receipt")
    if (not _timestamp(captured_at) or not isinstance(receipt, dict)
            or receipt.get("status") != "completed"
            or not isinstance(receipt.get("job_id"), str) or not receipt["job_id"].strip()):
        raise ValueError("Expected a completed Deepline search job with a UTC capture time.")
    response = receipt.get("toolResponse")
    table = response.get("rawV2") if isinstance(response, dict) else None
    rows = table.get("rows") if isinstance(table, dict) else None
    if (not isinstance(rows, list) or table.get("truncated") is not False
            or table.get("row_count_returned") != len(rows)):
        raise ValueError("Expected a complete rawV2 company result table.")
    candidates = []
    seen_domains = set()
    for item in rows:
        name = item.get("company_name") if isinstance(item, dict) else None
        domain = item.get("domain") if isinstance(item, dict) else None
        if not isinstance(name, str) or not isinstance(domain, str):
            raise ValueError("Company result is missing its name or domain.")
        name, domain = name.strip(), domain.strip().lower().removeprefix("www.")
        if (not name or name[0] in "=+-@" or contains_sensitive_data(name)
                or any(ord(character) < 32 for character in name)
                or len(domain) > 253 or not DOMAIN.fullmatch(domain)):
            raise ValueError("Company result has an unsafe name or invalid domain.")
        if domain in seen_domains:
            raise ValueError("Duplicate company domain requires identity review.")
        seen_domains.add(domain)
        identifier = hashlib.sha256(domain.encode("ascii")).hexdigest()[:20]
        row = dict.fromkeys(INPUT_FIELDS, "")
        row.update(record_id=f"dl-{identifier}", company_name=name,
                   company_website=f"https://{domain}", researched_at_utc=captured_at)
        candidates.append(row)
    return candidates


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare Phase 11 candidates from a private Deepline search receipt.")
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("--input", required=True, help="Capture JSON basename in the private directory.")
    args = parser.parse_args(argv)
    try:
        directory = _private_directory(args.private_dir)
        capture_path = _private_file(directory, args.input, ".json")
        rows = candidate_rows(json.loads(capture_path.read_text(encoding="utf-8-sig")))
        output = _private_file(directory, "deepline-research.csv", ".csv")
        if output.exists():
            raise ValueError("deepline-research.csv already exists. Use a fresh run directory to preserve corrections.")
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=INPUT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
        _replace(output, buffer.getvalue().encode("utf-8"))
    except json.JSONDecodeError:
        parser.exit(2, "Deepline pilot input: invalid capture JSON.\n")
    except ValueError as error:
        parser.exit(2, f"Deepline pilot input: {error}\n")
    except OSError:
        parser.exit(2, "Deepline pilot input: unable to read or write the selected private files.\n")
    print(f"Wrote {len(rows)} Phase 11 candidates to deepline-research.csv.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
