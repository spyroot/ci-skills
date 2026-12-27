#!/usr/bin/env python3
"""Plan, apply, and verify a selected GitLab milestone change.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from argparse import ArgumentParser
from collections.abc import Sequence
from typing import Optional

import _bootstrap  # noqa: F401
from lib.python.core.gitlab.gitlab_resource_read import (
    build_resource_parser,
    execute_resource_command,
)


def build_parser() -> ArgumentParser:
    """Declare the GitLab milestone action interface from the shared catalogue.

    :returns: Parser accepting milestone operation and common command options.
    """
    return build_resource_parser("gitlab_milestone")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Compose this command's authentication and selected operation.

    :param argv: Command arguments, or None to read the process argument vector.
    :returns: Existing report exit code.
    """
    args = build_parser().parse_args(argv)
    return execute_resource_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
