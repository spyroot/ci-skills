#!/usr/bin/env python3
"""Build and verify an OpenShift node ISO at caller-selected cluster storage.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from collections.abc import Sequence
from typing import Optional

import _bootstrap  # noqa: F401
from lib.python.core.catalog import describe
from lib.python.core.kubernetes.ocp_invocation import NODE_IMAGE_COMMAND, build_parser
from lib.python.core.report import emit_result

__all__ = ["build_parser", "main"]


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse installed command arguments and execute one requested operation.

    :param argv: Explicit arguments, or process arguments when absent.
    :returns: Canonical command exit status.
    """
    args = build_parser().parse_args(argv)
    if args.describe:
        return emit_result(describe(NODE_IMAGE_COMMAND), args)
    from lib.python.core.kubernetes.ocp_onboard import execute

    return execute(args)


if __name__ == "__main__":
    raise SystemExit(main())
