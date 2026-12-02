"""Shared immutable constants for GitLab project CI/CD variables.

Why this module exists:
    ``gitlab_actions.py`` (CLI parser and plan model), ``gitlab_action.py``
    (workflow lifecycle), ``catalog.py`` (command metadata), ``report.py``
    (human output), ``tools/check_live_acceptance.py`` (receipt validation),
    and ``gitlab_variable.py`` (API execution and callbacks) all need the same
    variable verbs, kind identifier, schema path, key pattern, and valid
    variable types. Keeping those constants in a leaf module with zero internal
    dependencies preserves an acyclic import graph and prevents option lists or
    operation sets from drifting across layers.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final


class VariableOperation(StrEnum):
    """Closed command verbs for ``gitlab_variable.py``.

    .. attribute :: GET
        :type: str

        Read one project CI/CD variable without mutating.

    .. attribute :: LIST
        :type: str

        List all project CI/CD variables without mutating.

    .. attribute :: UPDATE
        :type: str

        Update an existing project CI/CD variable's value with read-back.
    """

    GET = "get"
    LIST = "list"
    UPDATE = "update"


VARIABLE_KIND: Final[str] = "gitlab_variable"
VARIABLE_RESULT_SCHEMA: Final[str] = "results/gitlab-variable.schema.json"
VARIABLE_READ_OPERATIONS: Final[tuple[str, ...]] = (
    VariableOperation.GET.value,
    VariableOperation.LIST.value,
)
VARIABLE_MUTATING_OPERATIONS: Final[tuple[str, ...]] = (VariableOperation.UPDATE.value,)
VARIABLE_OPERATIONS: Final[tuple[str, ...]] = (
    VariableOperation.GET.value,
    VariableOperation.LIST.value,
    VariableOperation.UPDATE.value,
)
VALID_VARIABLE_TYPES: Final[frozenset[str]] = frozenset(("env_var", "file"))
DEFAULT_ENVIRONMENT_SCOPE: Final[str] = "*"
VARIABLE_KEY_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
