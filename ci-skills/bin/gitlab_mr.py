#!/usr/bin/env python3
"""Plan, create, update, and verify GitLab merge requests.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from argparse import ArgumentParser
from collections.abc import Sequence
from typing import Optional

import _bootstrap  # noqa: F401
from lib.python.core.gitlab.gitlab_combos import (
    execute_mr_audit,
    extend_mr_audit_parser,
)
from lib.python.core.gitlab.gitlab_resource_read import (
    build_resource_parser,
    execute_resource_command,
)


def build_parser() -> ArgumentParser:
    """Declare the GitLab MR interface from the shared command catalogue.

    :returns: Parser accepting MR actions and common operation options.
    """
    return extend_mr_audit_parser(build_resource_parser("gitlab_merge_request"))


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Compose authentication and the selected MR operation.

    :param argv: Command arguments, or None to read the process argument vector.
    :returns: Existing report exit code.
    """
    args = build_parser().parse_args(argv)
    if args.action == "audit" and not args.describe:
        return execute_mr_audit(args)
    return execute_resource_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
