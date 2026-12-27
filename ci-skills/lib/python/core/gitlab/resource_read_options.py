"""Zero-dependency option and contract constants for GitLab resource read verbs.

Why this module exists:
    ``catalog.py``, ``gitlab_resource_read.py``, and ``tools/check_live_acceptance.py``
    all require the same canonical schema path, resource kinds, read verb names,
    state vocabularies, and bounded list limits without introducing circular
    imports.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from typing import Final

GITLAB_RESOURCE_READ_SCHEMA: Final[str] = (
    "schemas/results/gitlab-resource-read.schema.json"
)
GITLAB_RESOURCE_READ_RESULT_SCHEMA: Final[str] = (
    "results/gitlab-resource-read.schema.json"
)
GITLAB_RESOURCE_READ_OPERATIONS: Final[tuple[str, ...]] = ("get", "list")
GITLAB_RESOURCE_READ_KINDS: Final[frozenset[str]] = frozenset(
    {
        "gitlab_merge_request",
        "gitlab_issue",
        "gitlab_milestone",
        "gitlab_wiki",
    }
)
DEFAULT_RESOURCE_LIMIT: Final[int] = 20
MAX_RESOURCE_LIMIT: Final[int] = 100
MR_READ_STATES: Final[tuple[str, ...]] = ("opened", "closed", "merged", "all")
ISSUE_READ_STATES: Final[tuple[str, ...]] = ("opened", "closed", "all")
MILESTONE_READ_STATES: Final[tuple[str, ...]] = ("active", "closed", "all")

__all__ = [
    "DEFAULT_RESOURCE_LIMIT",
    "GITLAB_RESOURCE_READ_KINDS",
    "GITLAB_RESOURCE_READ_OPERATIONS",
    "GITLAB_RESOURCE_READ_RESULT_SCHEMA",
    "GITLAB_RESOURCE_READ_SCHEMA",
    "ISSUE_READ_STATES",
    "MAX_RESOURCE_LIMIT",
    "MILESTONE_READ_STATES",
    "MR_READ_STATES",
    "is_resource_read_operation",
]


def is_resource_read_operation(kind: str, operation: object) -> bool:
    """Return whether ``(kind, operation)`` is a declared GitLab resource read.

    :param kind: Registered GitLab result kind.
    :param operation: Candidate verb name or ``None``.
    :returns: ``True`` when ``kind`` and ``operation`` name a read-only resource verb.
    """
    return (
        kind in GITLAB_RESOURCE_READ_KINDS
        and operation in GITLAB_RESOURCE_READ_OPERATIONS
    )
