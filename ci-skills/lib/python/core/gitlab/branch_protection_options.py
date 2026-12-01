"""Shared immutable constants and role enum for GitLab branch protection.

Why this module exists:
    ``gitlab_actions.py`` (CLI parser and plan model), ``gitlab_action.py``
    (workflow lifecycle), ``catalog.py`` (command metadata), and
    ``gitlab_branch_protection.py`` (API execution and callbacks) all need the
    same branch-protection verbs, role access levels, and boolean flag choices.
    Keeping those constants in a leaf module with zero internal dependencies
    preserves an acyclic import graph and prevents option lists or operation
    sets from drifting across layers.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import IntEnum
from types import MappingProxyType
from typing import Final


class GitLabAccessLevel(IntEnum):
    """Closed GitLab protected-branch role access levels.

    .. attribute :: NO_ONE
        :type: int

        No one may push or merge (GitLab level ``0``).

    .. attribute :: DEVELOPER
        :type: int

        Developers and Maintainers (GitLab level ``30``).

    .. attribute :: MAINTAINER
        :type: int

        Maintainers only (GitLab level ``40``).

    .. attribute :: ADMIN
        :type: int

        Instance administrators only (GitLab level ``60``).
    """

    NO_ONE = 0
    DEVELOPER = 30
    MAINTAINER = 40
    ADMIN = 60


BRANCH_PROTECTION_READ_OPERATIONS: Final[tuple[str, ...]] = ("get", "list")
BRANCH_PROTECTION_MUTATING_OPERATIONS: Final[tuple[str, ...]] = (
    "protect",
    "unprotect",
)
BRANCH_PROTECTION_OPERATIONS: Final[tuple[str, ...]] = (
    "get",
    "list",
    "protect",
    "unprotect",
)
ACCESS_LEVEL_BY_NAME: Final[Mapping[str, GitLabAccessLevel]] = MappingProxyType(
    {
        "no-one": GitLabAccessLevel.NO_ONE,
        "developer": GitLabAccessLevel.DEVELOPER,
        "maintainer": GitLabAccessLevel.MAINTAINER,
        "admin": GitLabAccessLevel.ADMIN,
    }
)
UNPROTECT_LEVEL_BY_NAME: Final[Mapping[str, GitLabAccessLevel]] = MappingProxyType(
    {
        "maintainer": GitLabAccessLevel.MAINTAINER,
        "admin": GitLabAccessLevel.ADMIN,
    }
)
VALID_ACCESS_LEVELS: Final[frozenset[int]] = frozenset(
    level.value for level in GitLabAccessLevel
)
BOOL_BY_TEXT: Final[Mapping[str, bool]] = MappingProxyType(
    {"true": True, "false": False}
)
DEFAULT_PUSH_ACCESS_LEVEL: Final[GitLabAccessLevel] = GitLabAccessLevel.MAINTAINER
DEFAULT_MERGE_ACCESS_LEVEL: Final[GitLabAccessLevel] = GitLabAccessLevel.MAINTAINER
DEFAULT_ALLOW_FORCE_PUSH: Final[bool] = False
