"""Offline, read-only HTML report for human qualification review.

This module has no HTTP server, session handling, or decision endpoints. Every
action is visibly disabled until a reviewed OIDC-backed application exists.
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


def _e(value: Any) -> str:
    return html.escape("Unknown" if value is None else str(value), quote=True)


def _safe_url_text(url: Any) -> str:
    if not isinstance(url, str):
        return "Unknown" if url is None else str(url)
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "[invalid source URL]"
    if parsed.username is not None or parsed.password is not None:
        return "[source URL withheld: embedded credentials]"
    return url


def _scrub_urls(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: (_safe_url_text(item) if "url" in str(key).lower() else _scrub_urls(item))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_urls(item) for item in value]
    return value


def _source_link(url: Any) -> str:
    if not isinstance(url, str):
        return _e(url)
    try:
        parsed = urlsplit(url)
    except ValueError:
        return _e("[invalid source URL]")
    if parsed.username is not None or parsed.password is not None:
        return _e("[source URL withheld: embedded credentials]")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return _e(url)
    safe_url = html.escape(url, quote=True)
    return f'<a href="{safe_url}" rel="noopener noreferrer">{_e(url)}</a>'


def render_review_console(service) -> str:
    """Render pending packets and history as a standalone, non-actionable page."""
    packets = service.list_pending_review_packets()
    sections: list[str] = []
    for packet in packets:
        request = packet["request"]
        assessment = packet["assessment"]
        company = json.loads(request["company_snapshot_json"])
        rules_ok = packet["rules_match_current"]
        evidence_ok = packet["snapshot_matches_current_records"]
        state = "Current snapshot" if rules_ok and evidence_ok else "STALE — new review required"
        rows: list[str] = []
        for name, result in assessment.get("rule_results", {}).items():
            safe_result = _scrub_urls(result)
            rows.append(f"<tr><th>{_e(name)}</th><td><pre>{_e(json.dumps(safe_result, ensure_ascii=False, indent=2))}</pre></td></tr>")
        projects = "".join(
            "<li><strong>" + _e(p.get("project_name")) + "</strong> · " + _e(p.get("project_type"))
            + " · " + _e(p.get("project_location")) + " · stage " + _e(p.get("project_stage"))
            + " · value USD " + _e(p.get("project_value_usd")) + " · status " + _e(p.get("project_status")) + "</li>"
            for p in packet["projects"]
        ) or "<li>No saved projects</li>"
        evidence = "".join(
            "<li>" + _source_link(item.get("source_url")) + " · " + _e(item.get("source_title"))
            + " · " + _e(item.get("evidence_type")) + " · accessed "
            + _e(item.get("date_accessed")) + " · " + _e(item.get("claim_supported")) + "</li>"
            for item in packet["source_evidence"]
        ) or "<li>No saved source evidence</li>"
        events = "".join(
            "<li>" + _e(item.get("event_type")) + " · " + _e(item.get("created_at"))
            + " · " + _e(item.get("details_json")) + "</li>" for item in packet["events"]
        ) or "<li>No prior events</li>"
        sections.append(
            f'<section><h2>{_e(company.get("company_name"))}</h2>'
            f'<p>Request {_e(request["id"])} · proposed {_e(request["proposed_status"])} · {state}</p>'
            f'<p>Rules: {_e(request["rules_version"])} / {_e(request["rules_fingerprint"])}<br>'
            f'Evidence snapshot: {_e(request["evidence_fingerprint"])}</p>'
            f'<p>Location: {_e(company.get("company_location"))} · Website: {_e(_safe_url_text(company.get("company_website")))}</p>'
            f'<h3>Hard-criteria evaluation</h3><table><tbody>{"".join(rows)}</tbody></table>'
            f'<h3>Projects</h3><ul>{projects}</ul><h3>Evidence inspected</h3><ul>{evidence}</ul>'
            f'<h3>Missing information</h3><pre>{_e(json.dumps(assessment.get("missing_information", []), ensure_ascii=False, indent=2))}</pre>'
            f'<h3>Conflicts</h3><pre>{_e(json.dumps(assessment.get("conflicting_information", []), ensure_ascii=False, indent=2))}</pre>'
            f'<h3>Decision history</h3><ul>{events}</ul>'
            '<p><label><input type="checkbox" disabled> I inspected the displayed evidence snapshot</label></p>'
            '<button disabled>Approve</button> <button disabled>Reject</button> <button disabled>Request evidence</button>'
            '</section>'
        )
    content = "".join(sections) or "<p>No pending review requests.</p>"
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<title>Qualification Review — Offline Report</title><style>body{font:16px system-ui;max-width:1000px;margin:2rem auto;padding:0 1rem}'
            'section{border:1px solid #aaa;padding:1rem;margin:1rem 0}pre{white-space:pre-wrap;overflow-wrap:anywhere}'
            'th{text-align:left;vertical-align:top}td{padding-left:1rem}</style><body>'
            '<h1>Qualification Review — Offline Report</h1>'
            '<p role="alert"><strong>READ ONLY. No identity provider is configured. All decision actions are disabled.</strong> '
            'This report cannot approve, reject, request evidence, or change qualification status.</p>'
            + content + '</body></html>')


def main(argv: list[str] | None = None) -> int:
    """Write a standalone read-only report; this command has no decision path."""
    parser = argparse.ArgumentParser(description="Render a read-only qualification review report.")
    parser.add_argument("database")
    parser.add_argument("output_html")
    args = parser.parse_args(argv)
    from .review import QualificationReviewService

    output = Path(args.output_html).expanduser().resolve()
    if output.exists():
        parser.error(f"Refusing to overwrite existing report: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_review_console(QualificationReviewService(args.database)), encoding="utf-8")
    print(f"Wrote read-only review report: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
