#!/usr/bin/env python3
"""Read one GitLab job or list bounded jobs from the selected project.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

import argparse

import _bootstrap  # noqa: F401
from lib.python.core.cli import parser
from lib.python.core.gitlab.cli import execute_gitlab_job


def build_parser() -> argparse.ArgumentParser:
    """Return the declared GitLab job interface.

    :returns: Parser for the existing get route and the bounded list route.
    """
    cli = parser(
        "Get one GitLab job or collect matching jobs and evidence from one project.",
        kind="gitlab_job",
    )
    cli.add_argument("action", nargs="?", choices=("get", "list"), default="get")
    cli.add_argument(
        "--job-url",
        metavar="URL",
        help="full HTTPS URL for get (required unless --describe)",
    )
    cli.add_argument("--project", metavar="PROJECT", help="exact project for list")
    cli.add_argument("--search", metavar="TEXT", help="case-insensitive text filter")
    cli.add_argument(
        "--status",
        action="append",
        choices=("failed", "success", "running", "pending", "canceled", "stuck"),
        help="list status; repeat to select several",
    )
    cli.add_argument("--pipeline-id", type=int, help="list jobs of one pipeline")
    cli.add_argument("--pipeline-range", metavar="A:B", help="inclusive pipeline IDs")
    cli.add_argument("--job-range", metavar="A:B", help="inclusive job IDs")
    cli.add_argument(
        "--download", metavar="TYPES", help="traces, artifacts or traces,artifacts"
    )
    cli.add_argument("--ref", help="list jobs on this exact branch or tag")
    cli.add_argument("--last", help="list window ending now, such as 2h or 7d")
    cli.add_argument("--from", dest="from_time", help="inclusive RFC3339 start")
    cli.add_argument("--to", dest="to_time", help="inclusive RFC3339 end")
    cli.add_argument("--name-glob", help="shell-style job name pattern")
    cli.add_argument(
        "--limit",
        type=int,
        help="1–500 matches (default 50, all for ranges or downloads)",
    )
    cli.add_argument(
        "--stuck-after",
        type=int,
        metavar="SECONDS",
        help="minimum age of a pending or created job (default: 600)",
    )
    from lib.python.core.gitlab.gitlab_combos import extend_job_parser

    return extend_job_parser(cli)


def main() -> int:
    """Parse an exact GitLab job read, bounded listing, or sanitized log trace.

    :returns: Exit code from the shared GitLab job or combo executor.
    """
    args = build_parser().parse_args()
    if args.action == "trace" and not args.describe:
        from lib.python.core.gitlab.gitlab_combos import execute_job_combo

        return execute_job_combo(args)
    if not args.describe:
        from lib.python.core.gitlab.gitlab_combos import (
            reject_unrelated_job_trace_options,
        )

        rejected = reject_unrelated_job_trace_options(args)
        if rejected is not None:
            return rejected
    return execute_gitlab_job(args)


if __name__ == "__main__":
    raise SystemExit(main())
