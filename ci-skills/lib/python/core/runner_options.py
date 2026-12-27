"""Validate shared runner inputs once before plan construction or mutation.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import weakref
from collections.abc import Sequence
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from lib.python.core.helm.native import HELM_RELEASE_NAME_LIMIT
from lib.python.core.kubernetes.run_scope import (
    DNS_LABEL_LIMIT,
    dns_token,
    validate_namespace,
)
from lib.python.core.runner import REGISTRATION_SECRET_SUFFIX
from lib.python.core.runner_identity import (
    NameSource,
    RepositoryIdentity,
    ResolvedName,
    resolve_name,
)

RUNNER_NAME_LIMIT: Final = DNS_LABEL_LIMIT - len(REGISTRATION_SECRET_SUFFIX)
RUNNER_NAME_INVALID: Final = "runner_name_invalid"

PROTECTED_INPUT: Final = "true"
UNPROTECTED_INPUT: Final = "false"
PROTECTION_INVALID: Final = "protected_must_be_true_or_false"
TAG_EMPTY: Final = "tag_required"
TAG_COMMA: Final = "tag_must_not_contain_comma"
TAG_DUPLICATE: Final = "duplicate_tag"
PROTECTION_READBACK_MISMATCH: Final = "runner_protection_readback_mismatch"
SINGULAR_CONFLICT: Final = "conflicting values for "

EXECUTOR_SHELL: Final = "shell"
EXECUTOR_KUBERNETES: Final = "kubernetes"
EXECUTOR_VALUES: Final = (EXECUTOR_SHELL, EXECUTOR_KUBERNETES)
EXECUTOR_INVALID: Final = "runner_executor_must_be_shell_or_kubernetes"

RUNNER_MODE_PERSISTENT: Final = "persistent"
RUNNER_MODE_EPHEMERAL: Final = "ephemeral"
RUNNER_MODE_VALUES: Final = (RUNNER_MODE_PERSISTENT, RUNNER_MODE_EPHEMERAL)
RUNNER_MODE_INVALID: Final = "runner_mode_must_be_persistent_or_ephemeral"
DEFAULT_ARC_CHART_VERSION: Final = "0.15.1"
DEFAULT_ARC_CONTROLLER_RELEASE: Final = "gha-runner-scale-set-controller"
DEFAULT_ARC_MIN_RUNNERS: Final = 0
DEFAULT_ARC_MAX_RUNNERS: Final = 1
ARC_CAPACITY_INVALID: Final = "arc_runner_capacity_invalid"
ARC_CHART_VERSION_INVALID: Final = "arc_chart_version_invalid"
ARC_CONTROLLER_RELEASE_INVALID: Final = "arc_controller_release_invalid"
ARC_OPTIONS_REQUIRE_EPHEMERAL: Final = "arc_options_require_ephemeral_runner_mode"
ARC_REJECTS_RUNNER_LABELS: Final = "arc_rejects_runner_labels"


class RunnerProtection(StrEnum):
    """Native GitLab runner access levels; unrelated to untagged jobs."""

    PROTECTED = "ref_protected"
    UNPROTECTED = "not_protected"


def parse_executor(value: str | None) -> str:
    """Resolve the caller-selected runner job executor.

    :param value: Executor name; absence selects the shell executor.
    :returns: Canonical executor name.
    :raises ValueError: A present executor is not one supported name.
    """
    if value is None:
        return EXECUTOR_SHELL
    selected = value.strip().lower()
    if selected not in EXECUTOR_VALUES:
        raise ValueError(EXECUTOR_INVALID)
    return selected


def parse_runner_mode(value: str | None) -> str:
    """Resolve the caller-selected GitHub runner lifecycle mode.

    :param value: Lifecycle mode name; absence selects the persistent Deployment mode.
    :returns: Canonical runner mode (``persistent`` or ``ephemeral``).
    :raises ValueError: A present runner mode is not one supported name.
    """
    if value is None:
        return RUNNER_MODE_PERSISTENT
    selected = value.strip().lower()
    if selected not in RUNNER_MODE_VALUES:
        raise ValueError(RUNNER_MODE_INVALID)
    return selected


def parse_arc_capacity(
    min_value: int | str | None, max_value: int | str | None
) -> tuple[int, int]:
    """Validate ephemeral ARC scale-set minimum and maximum runner bounds.

    :param min_value: Optional non-negative idle runner count (default ``0``).
    :param max_value: Optional positive maximum runner count (default ``1``).
    :returns: Validated ``(min_runners, max_runners)`` integer pair.
    :raises ValueError: Either bound is non-integer, out of range, or inverted.
    """
    if type(min_value) is bool or type(max_value) is bool:
        raise ValueError(ARC_CAPACITY_INVALID)
    try:
        min_runners = (
            DEFAULT_ARC_MIN_RUNNERS
            if min_value is None
            else int(str(min_value).strip())
        )
        max_runners = (
            DEFAULT_ARC_MAX_RUNNERS
            if max_value is None
            else int(str(max_value).strip())
        )
    except ValueError as exc:
        raise ValueError(ARC_CAPACITY_INVALID) from exc
    if min_runners < 0 or max_runners < 1 or min_runners > max_runners:
        raise ValueError(ARC_CAPACITY_INVALID)
    return min_runners, max_runners


def parse_arc_chart_version(value: str | None) -> str | None:
    """Validate an optional explicit ARC Helm chart semantic version.

    :param value: Optional chart version string such as ``0.15.1``.
    :returns: Trimmed chart version, or ``None`` when omitted.
    :raises ValueError: A present chart version is blank or contains invalid characters.
    """
    if value is None:
        return None
    trimmed = value.strip()
    if (
        not trimmed
        or any(not (ch.isascii() and (ch.isalnum() or ch in ".-+")) for ch in trimmed)
        or trimmed[0] in ".-+"
        or ".." in trimmed
    ):
        raise ValueError(ARC_CHART_VERSION_INVALID)
    return trimmed


def parse_arc_controller_release(value: str | None) -> str:
    """Validate an ARC controller Helm release name against Helm's 53-char rule.

    :param value: Optional explicit release name; omission returns the default.
    :returns: Validated DNS-label Helm release name of at most 53 characters.
    :raises ValueError: Release name is blank, exceeds 53 characters, or is not a
        lowercase DNS label.
    """
    if value is None:
        return DEFAULT_ARC_CONTROLLER_RELEASE
    trimmed = value.strip()
    if (
        not trimmed
        or len(trimmed) > HELM_RELEASE_NAME_LIMIT
        or trimmed[0] == "-"
        or trimmed[-1] == "-"
        or any(
            not (ch.isascii() and (ch.islower() or ch.isdigit() or ch == "-"))
            for ch in trimmed
        )
    ):
        raise ValueError(ARC_CONTROLLER_RELEASE_INVALID)
    return trimmed


PROTECTION_VALUES: Final = MappingProxyType(
    {
        PROTECTED_INPUT: RunnerProtection.PROTECTED,
        UNPROTECTED_INPUT: RunnerProtection.UNPROTECTED,
    }
)


def parse_protected(value: str | None) -> RunnerProtection | None:
    """Map one strict CLI selection without treating omission as false.

    :param value: Literal ``true`` or ``false``, or absence.
    :returns: Native provider access level, or absence for preservation/default.
    :raises ValueError: The value is not one supported literal.
    """
    if value is None:
        return None
    try:
        return PROTECTION_VALUES[value]
    except (KeyError, TypeError) as exc:
        raise ValueError(PROTECTION_INVALID) from exc


def validate_runner_tags(values: Sequence[str]) -> tuple[str, ...]:
    """Validate combined canonical and legacy tag inputs without deduplication.

    :param values: Tags in their original argument order.
    :returns: Validated nonblank tags in the same order.
    :raises ValueError: A tag is blank, contains a comma, or repeats another tag.
    """
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError(TAG_EMPTY)
    tags = tuple(value.strip() for value in values)
    if any("," in value for value in tags):
        raise ValueError(TAG_COMMA)
    if len(set(tags)) != len(tags):
        raise ValueError(TAG_DUPLICATE)
    return tags


_SINGLE_VALUE_SEEN: Final[dict[int, set[str]]] = {}


def _evict_single_value_seen(namespace_id: int, expected: set[str]) -> None:
    """Remove a tracked destination set only if it still owns ``namespace_id``."""
    if _SINGLE_VALUE_SEEN.get(namespace_id) is expected:
        del _SINGLE_VALUE_SEEN[namespace_id]


class SingleValue(argparse.Action):
    """Allow equal repeats and reject conflicting singular argument aliases."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        """Retain one canonical value shared by every accepted alias.

        :param parser: Parser used for a safe usage error.
        :param namespace: Weak-referenceable parsed arguments receiving the destination.
        :param values: Value selected by this occurrence.
        :param option_string: Accepted canonical name or alias used by this occurrence.
        :returns: None after setting the canonical value.
        :raises TypeError: ``namespace`` does not support weak references.
        """  # noqa: DOC502 - weakref.finalize raises TypeError for non-weakrefable namespaces.
        namespace_id = id(namespace)
        seen = _SINGLE_VALUE_SEEN.get(namespace_id)
        if seen is None:
            seen = set()
            finalizer = weakref.finalize(
                namespace, _evict_single_value_seen, namespace_id, seen
            )
            finalizer.atexit = False
            _SINGLE_VALUE_SEEN[namespace_id] = seen
        if self.dest in seen and getattr(namespace, self.dest) != values:
            parser.error(SINGULAR_CONFLICT + self.option_strings[0])
        seen.add(self.dest)
        setattr(namespace, self.dest, values)


def runner_tags(
    values: Sequence[str],
    repository: RepositoryIdentity,
    *,
    project_name: str | None = None,
) -> tuple[str, ...]:
    """Apply repository tags only when the caller omitted every explicit tag.

    :param values: Ordered explicit tags or labels.
    :param repository: Selected consumer repository, possibly pending authentication.
    :param project_name: Optional consumer naming base used only for omitted tags.
    :returns: Validated explicit values, the repository leaf, or pending empty intent.
    :raises ValueError: Supplied tag values are malformed.
    """
    selected = resolve_name(
        None,
        repository,
        argument="--tag",
        project_name=project_name,
        pending=True,
    )
    return validate_runner_tags(values or ((selected.value,) if selected.value else ()))


def kubernetes_runner_name(name: ResolvedName) -> ResolvedName:
    """Normalize derived names and reject invalid explicit Kubernetes identities.

    :param name: Explicit or repository-derived workload identity.
    :returns: Bounded identity safe for ownership labels and suffixed Secrets.
    :raises ValueError: An explicit name is invalid, or normalization yields no token.
    """
    if name.source == NameSource.EXPLICIT:
        validate_namespace(name.value)
        if len(name.value) > RUNNER_NAME_LIMIT:
            raise ValueError(RUNNER_NAME_INVALID)
        return name
    return ResolvedName(dns_token(name.value, limit=RUNNER_NAME_LIMIT), name.source)
