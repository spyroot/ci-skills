#!/usr/bin/env python3
"""Inspect, protect, and unprotect GitLab project branches with read-back.

Why this entrypoint exists:
    Agents and operators need a repeatable, confirmed interface to configure and
    verify GitLab branch protection rules (such as Maintainer push/merge with
    force push disabled) using the indexed target token rather than ad-hoc raw
    ``glab api`` mutations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from argparse import ArgumentParser
from collections.abc import Sequence
from typing import Optional

import _bootstrap  # noqa: F401
from lib.python.core.gitlab.gitlab_actions import action_parser


def build_parser() -> ArgumentParser:
    """Expose branch-protection inputs through the shared command catalogue.

    :returns: Parser for read, protect, and unprotect branch-protection verbs.
    """
    return action_parser("gitlab_branch_protection")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Execute authentication, confirmation, and branch-protection workflows.

    :param argv: Explicit command arguments, or None for process arguments.
    :returns: Shared report exit status for the read, planned, or applied action.
    """
    args = build_parser().parse_args(argv)
    from lib.python.core.gitlab.gitlab_action import GitLabWorkflow

    return GitLabWorkflow.from_args(args).execute()


if __name__ == "__main__":
    raise SystemExit(main())
