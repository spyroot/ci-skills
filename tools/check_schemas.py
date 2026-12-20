#!/usr/bin/env python3
"""Validate every committed record of a checkout against its schema.

Audience: agent and human. Prints one `schema_check` result: every record
validated with its schema, and every failing file, JSON path and rule. The
pairing rules and the checks are in `tools/skillkit/schema.py`; the
requirement owner is docs/phases/CI07-SCHEMA.md, section Validation.

Exit status: 0 when every record passes; 65 when a record or a schema is
invalid; 69 when the root cannot be read.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import runpy
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Optional

TOOLS: Final = Path(__file__).resolve().parent
# This tool's own library is the maintenance package next to it; the skill's
# one library locator then puts `lib.python` on the path.
sys.path.insert(0, str(TOOLS))
from skillkit.layout import bootstrap_path

runpy.run_path(str(bootstrap_path(TOOLS)))

from lib.python.core.read_tools import ReadExit
from lib.python.sys.status import BLOCKED
from skillkit.endpoint_gate import Verdict
from skillkit.schema import check, summary

EPILOG: Final = (
    "Audience: agent and human. Output: a terminal summary, or the full "
    "schema_check record with --json or --yaml (same data), each list cut "
    "to a bound with its true count kept. Exit: 0 every record passes; 65 a record or "
    "schema is invalid; 69 the root cannot be read. "
    "Example: check_schemas.py --root . --json"
)


def build_parser() -> argparse.ArgumentParser:
    """Declare the root and output-mode options.

    :returns: Parser for `--root` and the mutually exclusive output modes.
    """
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").splitlines()[0],
        epilog=EPILOG,
    )
    parser.add_argument(
        "--root", required=True, metavar="PATH", help="repository root to check"
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--json", action="store_true", help="print the JSON record")
    modes.add_argument("--yaml", action="store_true", help="print the YAML record")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Check one root and print its `schema_check` result.

    :param argv: Optional command arguments; defaults to process arguments.
    :returns: 0 for PASS, 65 for an invalid record, 69 for an unreadable root.
    :raises SystemExit: If arguments are invalid or help is requested.
    """  # noqa: DOC502 - argparse exits for help and invalid arguments.
    args = build_parser().parse_args(argv)
    root = Path(args.root).resolve()
    try:
        data = check(root)
    except (RuntimeError, OSError) as exc:
        print(f"{BLOCKED}: {exc}; pass the root of a Git checkout", file=sys.stderr)
        return ReadExit.BLOCKED
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    elif args.yaml:
        import yaml

        # Round-trip through JSON so enum members dump as their plain text.
        print(yaml.safe_dump(json.loads(json.dumps(data)), sort_keys=True), end="")
    else:
        print("\n".join(summary(data)))
    # CI07-SCHEMA, Validation, At runtime: "An invalid record exits 65 (invalid
    # data; CI02-CLI's table, under D-EXIT)"; D-EXIT itself is still open.
    return ReadExit.SUCCESS if data["status"] == Verdict.PASS else ReadExit.DATA


if __name__ == "__main__":
    raise SystemExit(main())
