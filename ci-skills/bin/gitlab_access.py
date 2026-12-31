#!/usr/bin/env python3
"""Verify one exact GitLab identity and project or group for operations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final, Optional

import _bootstrap  # noqa: F401
from lib.python.core.catalog import describe
from lib.python.core.cli import _failure, output_mode, parser
from lib.python.core.gitlab.cli import resolve_gitlab_target, setup_gitlab_operation
from lib.python.core.json_types import JSONObject, json_string
from lib.python.core.logging import log_event
from lib.python.core.portable import write_portable_receipt
from lib.python.core.report import emit
from lib.python.core.target import (
    GitLabSelection,
    TargetError,
    select_gitlab_reference,
)
from lib.python.sys.status import DRY_RUN, exit_code

NEXT_STEPS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "select_exactly_one_gitlab_project_or_group": (
            "Pass --project PATH_OR_ID or --group PATH_OR_ID, "
            "or set gitlab.project or gitlab.group in the target file."
        ),
    }
)


def build_parser() -> argparse.ArgumentParser:
    """Declare one GitLab project or group access selection.

    :returns: Parser with common output options and access receipt path.
    """
    cli = parser(
        "Check one GitLab identity and exact project or group for operations.",
        kind="gitlab_access",
    )
    cli.add_argument("operation", nargs="?", choices=("check",), help="check access")
    selection = cli.add_mutually_exclusive_group()
    selection.add_argument(
        "--project", metavar="PATH_OR_ID", help="selected project path or numeric ID"
    )
    selection.add_argument(
        "--group", metavar="PATH_OR_ID", help="selected group path or numeric ID"
    )
    cli.add_argument(
        "--receipt-out",
        metavar="PATH",
        help="write a sanitized, committable live access receipt",
    )
    return cli


def _dry_run(
    target_file: str, target_source: str, target_kind: str, reference: str
) -> JSONObject:
    """Describe the selected GitLab target without loading credentials.

    :param target_file: Resolved target TOML path included in the plan.
    :param target_source: Source category of the selected target.
    :param target_kind: Project or group target category.
    :param reference: Selected project or group path or numeric reference.
    :returns: Dry-run access report with no identity or credential evidence.
    """
    from datetime import UTC, datetime

    return {
        "schema_version": "1.0",
        "kind": "gitlab_access",
        "status": DRY_RUN,
        "captured_at": datetime.now(UTC).isoformat(),
        "execution_host": socket.getfqdn(),
        "target_file": target_file,
        "target_source": target_source,
        "target": {"kind": target_kind, "reference": reference},
        "identity": None,
        "credential_source": None,
        "credential_digest": None,
        "observed_capability": [],
        "errors": [],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Describe, plan, or verify one exact GitLab target and emit its report.

    :param argv: Optional command arguments; defaults to process arguments.
    :returns: Status-derived command exit code or structured failure code.
    :raises SystemExit: If argparse handles help or rejects invalid arguments.
    """  # noqa: DOC502 - argparse exits before the provider exception boundary.
    started = time.monotonic()
    args = build_parser().parse_args(argv)
    if args.describe:
        sys.stdout.write(
            json.dumps(describe("gitlab_access.py"), indent=2, sort_keys=True) + "\n"
        )
        return 0
    if args.operation != "check":
        return _failure(args, "gitlab_access", "arguments", "check_required")
    if args.dry_run and (args.output_dir or args.receipt_out or args.log_file):
        return _failure(
            args, "gitlab_access", "arguments", "dry_run_cannot_write_output"
        )
    source = "target"
    try:
        if args.dry_run:
            target, target_source = resolve_gitlab_target(
                args.target,
                args.binding,
                dry_run=True,
                gitlab_selection=GitLabSelection.from_args(args),
            )
            target_kind, reference = select_gitlab_reference(
                target, project=args.project, group=args.group
            )
            result = _dry_run(
                target_file=str(target.source_file),
                target_source=target_source,
                target_kind=target_kind,
                reference=reference,
            )
        else:
            _session, result = setup_gitlab_operation(
                args.target,
                args.binding,
                project=args.project,
                group=args.group,
                revision=args.revision,
                gitlab_selection=GitLabSelection.from_args(args),
            )
            source = "access"
        if args.receipt_out:
            source = "receipt"
            write_portable_receipt(result, args.receipt_out)
        rendered = emit(result, output_mode(args), args.output_dir)
        status = json_string(result["status"])
        log_event(
            args,
            "gitlab_access",
            "result",
            status,
            elapsed=time.monotonic() - started,
        )
        sys.stdout.write(rendered)
        return exit_code(status)
    except (TargetError, OSError, RuntimeError, ValueError, TypeError) as exc:
        source = getattr(exc, "gitlab_setup_source", source)
        reason = str(exc)
        return _failure(
            args,
            "gitlab_access",
            source,
            reason,
            safe_next_step=NEXT_STEPS.get(reason),
        )
    except Exception as exc:  # noqa: BLE001 - keep unexpected failures machine-readable
        source = getattr(exc, "gitlab_setup_source", source)
        return _failure(args, "gitlab_access", source, "unexpected_runtime_failure")


if __name__ == "__main__":
    raise SystemExit(main())
