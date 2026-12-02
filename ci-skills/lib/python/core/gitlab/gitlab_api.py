"""Exact-host GitLab API transport used by access checks and operations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import os
import re
from collections import Counter
from collections.abc import Iterator, MutableSequence
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlsplit

from lib.python.core.cli_api import (
    MAX_RESPONSE_BYTES as MAX_RESPONSE_BYTES,  # noqa: PLC0414 - compatibility export
)
from lib.python.core.cli_api import (
    MAX_RETRY_AFTER_SECONDS as MAX_RETRY_AFTER_SECONDS,  # noqa: PLC0414 - compatibility export
)
from lib.python.core.cli_api import (
    READ_ATTEMPTS as READ_ATTEMPTS,  # noqa: PLC0414 - compatibility export
)
from lib.python.core.cli_api import APIError as GitLabAPIError
from lib.python.core.cli_api import APISession, CLIAPIClient, validate_endpoint
from lib.python.core.json_types import JSONObject
from lib.python.core.resource_guard import locked_resource

_UNCERTAIN_WRITE = frozenset(
    {
        "timeout",
        "transport",
        "provider_408",
        "provider_5xx",
        "response_too_large",
        "invalid_json",
        "invalid_shape",
    }
)
_NEXT_LINK = re.compile(r'<([^<>]+)>\s*;\s*rel\s*=\s*"?next"?', re.IGNORECASE)


GitLabApiError = GitLabAPIError


def uncertain_write(error: GitLabAPIError) -> bool:
    """Identify transport failures with an unknown write outcome.

    :param error: Classified failure from the GitLab transport.
    :returns: Whether the request may have reached GitLab.
    """
    return error.reason in _UNCERTAIN_WRITE


def unverified_write(target_id: int, resource: JSONObject, reason: str) -> JSONObject:
    """Preserve an unverified write in a partial action record.

    :param target_id: Numeric ID of the selected GitLab target.
    :param resource: Known fields from the provider write response.
    :param reason: Reason independent read-back was unavailable.
    :returns: Partial action record with an explicit uncertain outcome.
    """
    return {
        "action": "APPLIED",
        "verified": False,
        "mutated": True,
        "uncertain": True,
        **resource,
        "errors": [{"project_id": target_id, "reason": reason}],
        "cleanup": {
            "status": "NOT_PERFORMED",
            "reason": "post_write_readback_unverified",
        },
    }


def _lock_root() -> Path:
    """Locate this user's local GitLab resource-lock directory.

    :returns: ``/tmp`` directory path qualified by the current numeric user ID.
    """
    return Path("/tmp") / f"ci-skills-gitlab-locks-{os.getuid()}"


class CreateGuard:
    """A same-host create lock with a crash-persistent uncertain marker."""

    def __init__(self, descriptor: int):
        """Load the lock's persistent uncertain-create marker.

        :param descriptor: Open descriptor for the selected create lock.
        :raises GitLabAPIError: If the marker contains an unknown state.
        :raises OSError: Seeking or reading the locked marker descriptor fails.
        """  # noqa: DOC503 - descriptor seek and read propagate OSError
        self._descriptor = descriptor
        os.lseek(descriptor, 0, os.SEEK_SET)
        state = os.read(descriptor, 16)
        if state not in (b"", b"pending\n"):
            raise GitLabAPIError("create_lock_invalid_state")
        self.pending = state == b"pending\n"

    def require_ready(self) -> None:
        """Refuse another create while a prior outcome remains uncertain.

        :raises GitLabAPIError: Persistent pending marker requires read-back
            reconciliation before a retry.
        """
        if self.pending:
            raise GitLabAPIError("create_outcome_uncertain_reconcile_before_retry")

    def _set(self, value: bytes) -> None:
        """Persist one create marker on the locked descriptor.

        :param value: Marker bytes; empty bytes clear the marker.
        :raises OSError: Writing, truncating, or syncing the marker fails.
        """  # noqa: DOC502 - marker write and fsync propagate OSError
        os.lseek(self._descriptor, 0, os.SEEK_SET)
        os.write(self._descriptor, value)
        os.ftruncate(self._descriptor, len(value))
        os.fsync(self._descriptor)
        self.pending = bool(value)

    def mark_pending(self) -> None:
        """Persist an uncertain-create marker before dispatching a POST.

        :raises GitLabAPIError: A previous create remains unreconciled.
        :raises OSError: Persisting the marker fails.
        """  # noqa: DOC502 - readiness validation and marker persistence propagate failures
        self.require_ready()
        self._set(b"pending\n")

    def reconcile_absent(self) -> None:
        """Clear an uncertain create after an independent empty read.

        :raises GitLabAPIError: If an earlier create is absent and needs a new plan.
        :raises OSError: Clearing the independently reconciled marker fails.
        """  # noqa: DOC503 - marker cleanup propagates OSError
        if self.pending:
            self.clear()
            raise GitLabAPIError("create_outcome_uncertain_absent_after_readback_retry")

    def clear(self) -> None:
        """Remove an existing pending marker after verified reconciliation.

        :raises OSError: Clearing the persistent marker fails.
        """  # noqa: DOC502 - persistent marker cleanup propagates OSError
        if self.pending:
            self._set(b"")


@contextmanager
def create_guard(
    origin: str, target_kind: str, target_id: int, kind: str, title: str
) -> Iterator[CreateGuard]:
    """Serialize one creation and retain its crash-recovery marker.

    :param origin: Bound GitLab origin.
    :param target_kind: Project or group scope.
    :param target_id: Access-verified scope ID.
    :param kind: Resource class being created.
    :param title: Server-visible uniqueness key.
    :yields: Guard that records an uncertain POST until reconciliation.
    :ytype: CreateGuard
    :raises GitLabAPIError: If the lock or recovery marker is unsafe.
    :raises OSError: Acquiring, reading, or releasing the resource lock fails.
    """  # noqa: DOC502 - lock failures propagate from the context manager
    with locked_resource(
        _lock_root(), [origin, target_kind, target_id, kind, title]
    ) as fd:
        yield CreateGuard(fd)


@contextmanager
def runner_update_guard(origin: str, runner_id: int) -> Iterator[None]:
    """Serialize local updates to one runner across selected projects.

    :param origin: Bound GitLab origin.
    :param runner_id: Runner ID shared by every project selection.
    :yields: Control after the resource lock is acquired.
    :ytype: None
    :raises GitLabAPIError: If the local lock cannot be acquired safely.
    :raises OSError: Accessing or releasing the resource lock fails.
    """  # noqa: DOC502 - lock failures propagate from the context manager
    with locked_resource(_lock_root(), [origin, "runner", runner_id]):
        yield


@contextmanager
def variable_update_guard(
    origin: str,
    target_kind: str,
    target_id: int,
    key: str,
    environment_scope: str,
) -> Iterator[None]:
    """Serialize local in-place updates to one scoped project CI/CD variable.

    Unlike :func:`create_guard`, in-place ``PUT`` updates cannot create
    duplicate resources and therefore hold an advisory lock without persisting
    a crash-sticky ``pending`` marker.

    :param origin: Bound GitLab origin.
    :param target_kind: Target scope category (``project``).
    :param target_id: Access-verified numeric GitLab target ID.
    :param key: Exact CI/CD variable key.
    :param environment_scope: Exact GitLab ``environment_scope`` selector.
    :yields: Control after the resource lock is acquired.
    :ytype: None
    :raises GitLabAPIError: If the local lock cannot be acquired safely.
    :raises OSError: Accessing or releasing the resource lock fails.
    """  # noqa: DOC502 - lock failures propagate from the context manager
    with locked_resource(
        _lock_root(),
        [origin, target_kind, target_id, "project_variable", key, environment_scope],
    ):
        yield


class GlabAPIClient(CLIAPIClient):
    """Bind the shared CLI transport to GitLab's native API command."""

    def argv(self, host: str, method: str, endpoint: str) -> MutableSequence[str]:
        """Build GitLab's native JSON API invocation.

        :param host: Exact selected GitLab hostname.
        :param method: HTTP request method.
        :param endpoint: Validated relative API endpoint.
        :returns: Native glab arguments with included response headers.
        """
        return [
            "glab",
            "api",
            endpoint,
            "--hostname",
            host,
            "--method",
            method,
            "--output",
            "json",
            "--include",
        ]


def next_keyset_endpoint(
    session: APISession, current: str, headers: str
) -> Optional[str]:
    """Resolve GitLab's next cursor without changing host or collection.

    :param session: Exact-host bound GitLab session.
    :param current: Relative endpoint used for the page just read.
    :param headers: Headers returned with that same page.
    :returns: Safe relative next endpoint, or None at the collection end.
    :raises GitLabAPIError: If the next link changes host, path, or filters.
    """
    links = [
        line[5:].strip()
        for line in headers.splitlines()
        if line.lower().startswith("link:")
    ]
    matches = [match.group(1) for link in links for match in _NEXT_LINK.finditer(link)]
    if not matches:
        return None
    if len(matches) != 1:
        raise GitLabAPIError("pagination_link_invalid")
    parsed = urlsplit(matches[0])
    prefix = "/api/v4/"
    base = urlsplit(validate_endpoint(current))
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != session.host
        or not parsed.path.startswith(prefix)
        or parsed.fragment
    ):
        raise GitLabAPIError("pagination_link_invalid")
    relative = parsed.path[len(prefix) :]
    if relative != base.path:
        raise GitLabAPIError("pagination_link_invalid")
    current_pairs = parse_qsl(base.query, keep_blank_values=True)
    next_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    cursor_keys = {"id_before", "id_after", "cursor", "page_token"}
    current_filters = Counter(
        pair for pair in current_pairs if pair[0] not in cursor_keys
    )
    next_filters = Counter(pair for pair in next_pairs if pair[0] not in cursor_keys)
    if current_filters != next_filters:
        raise GitLabAPIError("pagination_link_invalid")
    return validate_endpoint(f"{relative}?{parsed.query}")
