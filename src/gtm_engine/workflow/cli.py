"""Command-line entry point for offline workflow planning."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .coordinator import WorkflowCoordinator, make_workflow_request
from .models import ErrorCategory, ExecutionMode, WorkflowError, WorkflowResult, WorkflowState
from .persistence import (
    WorkflowPersistenceError,
    get_workflow_status,
    persist_workflow_plan,
    request_workflow_stop,
    resume_workflow,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gtm_engine.workflow",
        description="Plan workflows offline; explicit plan persistence, status, safe resume checks, and stop requests are available.",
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
    create = commands.add_parser(
        "create-plan",
        help="Explicitly persist an offline plan and Pending stage checkpoints; no stage is executed.",
    )
    _add_request_arguments(create)
    create.add_argument("--database", required=True, help="Existing SQLite file at supported schema v8 or later; never auto-migrated.")
    create.add_argument("--idempotency-key", help="Optional key to make this plan-creation request idempotent.")
    status = commands.add_parser("status", help="Read a persisted workflow by ID.")
    status.add_argument("workflow_id")
    status.add_argument("--database", required=True, help="Existing SQLite file at supported schema v8 or later.")
    resume = commands.add_parser("resume", help="Validate a checkpoint; requires an explicit stage input bundle to execute further work.")
    resume.add_argument("workflow_id")
    resume.add_argument("--database", required=True, help="Existing SQLite file at supported schema v8 or later.")
    stop = commands.add_parser("stop", help="Record an idempotent cooperative stop request.")
    stop.add_argument("workflow_id")
    stop.add_argument("--database", required=True, help="Existing SQLite file at supported schema v8 or later.")
    return parser


def _add_request_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--geography", default="US", help="United States, a US state, or a recognized US region; defaults to US.")
    parser.add_argument("--target-count", required=True, help="Positive number of requested company candidates.")
    parser.add_argument("--icp-config", default="config/qualification-rules.json",
                        help="Reference to the approved rules JSON under config/; does not override rules.")
    parser.add_argument("--project-type", action="append", default=[], dest="project_types",
                        help="Optional project type; may be provided more than once.")


def _error_payload(category: ErrorCategory, code: str, message: str) -> dict[str, object]:
    return {
        "workflow_id": None,
        "state": WorkflowState.FAILED.value,
        "persisted": False,
        "errors": [{"category": category.value, "code": code, "message": message, "stage_id": None,
                    "retryable": False}],
    }


def _persistence_error_category(code: str) -> ErrorCategory:
    if code.startswith("invalid_") or code in {"idempotency_conflict", "execution_mode_not_supported"}:
        return ErrorCategory.INVALID_REQUEST
    if code == "workflow_not_found":
        return ErrorCategory.MISSING_STAGE_INPUT
    if code in {"corrupt_checkpoint", "schema_version_mismatch"}:
        return ErrorCategory.CONTRACT_MISMATCH
    return ErrorCategory.PERSISTENCE_ERROR


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "run" and not args.dry_run:
        print(json.dumps(_error_payload(
            ErrorCategory.UNAUTHORIZED_STAGE,
            "production_execution_disabled",
            "Only --dry-run is available; production execution is not enabled.",
        ), indent=2))
        return 3
    try:
        if args.command == "create-plan":
            request = make_workflow_request(
                geography=args.geography,
                target_company_count=int(args.target_count),
                icp_config=args.icp_config,
                execution_mode=ExecutionMode.OFFLINE_DRY_RUN,
                project_types=tuple(args.project_types),
            )
            result = persist_workflow_plan(
                args.database, request, idempotency_key=args.idempotency_key
            )
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "status":
            print(json.dumps(get_workflow_status(args.database, args.workflow_id), indent=2, ensure_ascii=False))
            return 0
        if args.command == "resume":
            result = resume_workflow(args.database, args.workflow_id)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result.get("resume", {}).get("resumed") else 4
        if args.command == "stop":
            print(json.dumps(request_workflow_stop(args.database, args.workflow_id), indent=2, ensure_ascii=False))
            return 0
    except (WorkflowPersistenceError, TypeError, ValueError) as error:
        code = error.code if isinstance(error, WorkflowPersistenceError) else "invalid_workflow_request"
        print(json.dumps(_error_payload(
            _persistence_error_category(code),
            code,
            str(error),
        ), indent=2))
        return 2
    if args.command != "run":
        parser.error("Unsupported command.")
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
