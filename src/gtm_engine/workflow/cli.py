"""Command-line entry point for offline workflow planning."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .coordinator import WorkflowCoordinator, make_workflow_request
from .models import ErrorCategory, ExecutionMode, WorkflowError, WorkflowResult, WorkflowState


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gtm_engine.workflow",
        description="Plan the Meta-dology GTM workflow. Only non-persistent offline dry runs are available.",
    )
    commands = parser.add_subparsers(dest="command")
    run = commands.add_parser("run", help="Create an offline dry-run plan (no provider calls or database writes).")
    run.add_argument("--geography", default="US", help="United States, a US state, or a recognized US region; defaults to US.")
    run.add_argument("--target-count", required=True, help="Positive number of requested company candidates.")
    run.add_argument("--icp-config", default="config/qualification-rules.json",
                     help="Reference to the approved rules JSON under config/; does not override rules.")
    run.add_argument("--project-type", action="append", default=[], dest="project_types",
                     help="Optional project type; may be provided more than once.")
    run.add_argument("--dry-run", action="store_true", help="Required: create a plan without executing stages.")
    return parser


def _error_payload(category: ErrorCategory, code: str, message: str) -> dict[str, object]:
    return {
        "workflow_id": None,
        "state": WorkflowState.FAILED.value,
        "persisted": False,
        "errors": [{"category": category.value, "code": code, "message": message, "stage_id": None,
                    "retryable": False}],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if not args.dry_run:
        print(json.dumps(_error_payload(
            ErrorCategory.UNAUTHORIZED_STAGE,
            "production_execution_disabled",
            "Only --dry-run is available; production execution is not enabled.",
        ), indent=2))
        return 3
    try:
        target_count = int(args.target_count)
        request = make_workflow_request(
            geography=args.geography,
            target_company_count=target_count,
            icp_config=args.icp_config,
            execution_mode=ExecutionMode.OFFLINE_DRY_RUN,
            project_types=tuple(args.project_types),
        )
    except (TypeError, ValueError) as error:
        print(json.dumps(_error_payload(ErrorCategory.INVALID_REQUEST, "invalid_workflow_request", str(error)), indent=2))
        return 2
    result: WorkflowResult = WorkflowCoordinator().run(request)
    print(json.dumps(result.as_dict(), indent=2, ensure_ascii=False))
    return 0 if result.state == WorkflowState.PENDING else 2


if __name__ == "__main__":
    sys.exit(main())
