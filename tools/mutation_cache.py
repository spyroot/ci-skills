#!/usr/bin/env python3
"""Plan and record closure-keyed per-module mutation cache proofs.

Thin CLI wrapper over ``tools/skillkit/mutation_cache.py``.

Examples::

    tools/mutation_cache.py plan --root . --cache-dir .cache/mutation
    tools/mutation_cache.py record --root . --cache-dir .cache/mutation \\
        --plan reports/raw/mutation-cache-plan.json \\
        --results reports/raw/mutation-results-all.txt

Exit codes: ``0`` on success, ``2`` when inputs, plans, or results fail closed.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from skillkit.mutation_cache import (
    DEFAULT_MAX_CACHE_ENTRIES,
    MutationCacheError,
    discover_default_targets,
    discover_default_tests,
    plan_cache,
    record_from_plan,
)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the ``plan`` or ``record`` mutation cache CLI subcommand.

    :param argv: Optional CLI argument sequence; defaults to ``sys.argv[1:]``.
    :returns: Exit code ``0`` on success, ``2`` on invalid input or closure errors.
    """
    parser = argparse.ArgumentParser(
        description="Plan and record closure-keyed per-module mutation cache proofs."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    plan_cmd = sub.add_parser("plan", help="Classify target modules as cached/uncached")
    plan_cmd.add_argument("--root", type=Path, default=Path(), help="Repository root")
    plan_cmd.add_argument("--cache-dir", type=Path, required=True, help="Cache dir")
    plan_cmd.add_argument(
        "--source-root",
        action="append",
        default=[],
        help="Optional source root override (defaults to pyproject.toml [tool.mutmut])",
    )
    plan_cmd.add_argument(
        "--target", action="append", default=[], help="Target module path (repeatable)"
    )
    plan_cmd.add_argument(
        "--test", action="append", default=[], help="Owning test path (repeatable)"
    )

    rec_cmd = sub.add_parser(
        "record", help="Record verified zero-survivor modules from mutmut results"
    )
    rec_cmd.add_argument("--root", type=Path, default=Path(), help="Repository root")
    rec_cmd.add_argument("--cache-dir", type=Path, required=True, help="Cache dir")
    rec_cmd.add_argument(
        "--plan", type=Path, required=True, help="JSON output from the plan step"
    )
    rec_cmd.add_argument(
        "--results",
        type=Path,
        required=True,
        help="Text output from `mutmut results --all true`",
    )
    rec_cmd.add_argument(
        "--max-entries",
        type=int,
        default=DEFAULT_MAX_CACHE_ENTRIES,
        help="Maximum cached proof files retained after pruning",
    )

    args = parser.parse_args(argv)
    try:
        root = args.root.resolve()
        if args.command == "plan":
            targets = (
                tuple(args.target)
                if args.target
                else discover_default_targets(
                    root, args.source_root if args.source_root else None
                )
            )
            tests = tuple(args.test) if args.test else discover_default_tests(root)
            plan = plan_cache(root, args.cache_dir, targets, tests)
            print(json.dumps(plan.to_json_dict(), indent=2, sort_keys=True))
            return 0
        summary = record_from_plan(
            root,
            args.cache_dir,
            args.plan,
            args.results,
            max_entries=args.max_entries,
        )
        print(json.dumps(summary.to_json_dict(), indent=2, sort_keys=True))
        return 0
    except (MutationCacheError, OSError, ValueError, TypeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
