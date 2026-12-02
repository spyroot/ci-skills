#!/usr/bin/env python3
"""Inspect or update an existing GitLab project CI/CD variable with read-back.

Why this entrypoint exists:
    Agents and operators need a repeatable, confirmed interface to inspect and
    update GitLab project CI/CD variables (such as ``KUBECONFIG_B64`` or image
    pins) using the indexed target token, without printing masked values and
    without silently dropping ``variable_type``, ``protected``, ``masked``,
    ``raw``, or ``environment_scope`` attributes.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from argparse import ArgumentParser
from collections.abc import Sequence
from typing import Optional

import _bootstrap  # noqa: F401
from lib.python.core.gitlab.gitlab_actions import action_parser
from lib.python.core.gitlab.variable_options import VARIABLE_KIND


def build_parser() -> ArgumentParser:
    """Expose project CI/CD variable inputs through the shared command catalogue.

    :returns: Parser for read (``get``, ``list``) and ``update`` variable verbs.
    """
    return action_parser(VARIABLE_KIND)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Execute authentication, confirmation, and project CI/CD variable workflows.

    :param argv: Explicit command arguments, or None for process arguments.
    :returns: Shared report exit status for the read, planned, or applied action.
    """
    args = build_parser().parse_args(argv)
    from lib.python.core.gitlab.gitlab_action import GitLabWorkflow

    return GitLabWorkflow.from_args(args).execute()


if __name__ == "__main__":
    raise SystemExit(main())
