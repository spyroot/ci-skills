"""Atomic, composable GitLab resource read callbacks for MRs, issues, milestones, and wikis.

Why this module exists:
    GitLab merge request, issue, milestone, and wiki commands previously exposed
    only mutating verbs (``create``, ``update``, ``open-bug``, ``adjust-time``),
    forcing agents inspecting resources to fall back to raw ``ci-api`` pipes or
    ad-hoc scripts.

What this module solves:
    * Provides atomic, composable :class:`GitlabCallback` readers
      (:class:`ReadMergeRequest`, :class:`ReadIssue`, :class:`ReadMilestone`,
      :class:`ReadWiki`) that run standalone through ``GitLabWorkflow`` or chain
      directly inside multi-step ``WorkflowExecutor`` / ``DeferredCallback``
      combos using shared ``GitLabState``.
    * Validates and projects native GitLab JSON responses strictly against
      ``schemas/results/gitlab-resource-read.schema.json`` with bounded
      ``list`` limits (1-100) and accurate truncation reporting.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import re
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Optional, Union
from urllib.parse import quote, urlencode

from lib.python.core.abstract.callbacks import Callbacks
from lib.python.core.abstract.skill_action import SkillAction
from lib.python.core.action_modes import (
    GITLAB_MODE_POLICY,
    ActionMode,
    validate_action_mode,
)
from lib.python.core.cli import _failure, output_mode
from lib.python.core.executor import WorkflowExecutor
from lib.python.core.gitlab.callback import GitlabCallback, GitLabState
from lib.python.core.gitlab.cli import resolve_gitlab_target
from lib.python.core.gitlab.gitlab_action import (
    GitLabAuth,
    GitLabAuthAction,
    GitLabWorkflow,
)
from lib.python.core.gitlab.gitlab_actions import (
    DESCRIPTION_FIELD,
    ActionError,
    ActionPlan,
    PreparedOperation,
    _array,
    _id,
    _object,
    _positive,
    _required_text,
    _result,
    _select_target,
    _verified_skill_revision,
    action_parser,
)
from lib.python.core.gitlab.gitlab_api import GlabAPIClient
from lib.python.core.gitlab.gitlab_session import BoundGitLabSession, GitLabService
from lib.python.core.gitlab.resource_read_options import (
    DEFAULT_RESOURCE_LIMIT,
    GITLAB_RESOURCE_READ_KINDS,
    GITLAB_RESOURCE_READ_OPERATIONS,
    GITLAB_RESOURCE_READ_SCHEMA,
    ISSUE_READ_STATES,
    MAX_RESOURCE_LIMIT,
    MILESTONE_READ_STATES,
    MR_READ_STATES,
)
from lib.python.core.json_types import JSONObject, JSONValue, copy_json, json_string
from lib.python.core.logging import log_event
from lib.python.core.portable import write_portable_receipt
from lib.python.core.report import emit_result
from lib.python.core.runtime import redact_tree
from lib.python.core.target import GitLabSelection
from lib.python.sys.status import DRY_RUN, PASS, exit_code

_DATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_NO_SAFE_CHARS: Final[str] = ""

__all__ = [
    "DEFAULT_RESOURCE_LIMIT",
    "GITLAB_RESOURCE_READ_KINDS",
    "GITLAB_RESOURCE_READ_OPERATIONS",
    "GITLAB_RESOURCE_READ_SCHEMA",
    "ISSUE_READ_STATES",
    "MAX_RESOURCE_LIMIT",
    "MILESTONE_READ_STATES",
    "MR_READ_STATES",
    "GitLabResourceRead",
    "ReadIssue",
    "ReadMergeRequest",
    "ReadMilestone",
    "ReadWiki",
    "ResourceReadAction",
    "build_resource_parser",
    "execute_resource_command",
    "format_resource_read_human",
    "normalize_issue",
    "normalize_merge_request",
    "normalize_milestone",
    "normalize_wiki",
    "prepare",
    "read_callback",
    "read_report_fields",
    "reject_read_only_options",
]


@dataclass(frozen=True)
class ResourceReadAction(SkillAction):
    """Atomic read inputs for direct combo composition without CLI parsing.

    :param kind: Registered GitLab resource kind.
    :param operation: Read verb (``get`` or ``list``).
    :param resource_id: Numeric IID/ID or wiki slug for ``get``; ``None`` for ``list``.
    :param filters: Optional query filters and ``limit`` for ``list``.

    .. attribute :: kind
        :type: str

        Registered GitLab resource kind.

    .. attribute :: operation
        :type: str

        Selected read verb (``get`` or ``list``).

    .. attribute :: resource_id
        :type: Optional[Union[int, str]]

        Exact resource selector for ``get``, or ``None`` for ``list``.

    .. attribute :: filters
        :type: Mapping[str, JSONValue]

        Validated query parameters bound to this read operation.
    """

    kind: str
    operation: str
    resource_id: Optional[Union[int, str]] = None
    filters: Mapping[str, JSONValue] = field(
        default_factory=lambda: MappingProxyType({})
    )


def _parse_limit(raw: object) -> int:
    """Validate the bounded ``--limit`` integer (1..100).

    :param raw: Caller-supplied limit or ``None`` for the default.
    :returns: Validated integer between 1 and ``MAX_RESOURCE_LIMIT``.
    :raises ActionError: If the limit is not an integer in the allowed range.
    """
    if raw is None:
        return DEFAULT_RESOURCE_LIMIT
    value = _positive(raw, "limit")
    if value > MAX_RESOURCE_LIMIT:
        raise ActionError("limit_must_be_between_1_and_100")
    return value


def _optional_text(raw: object, name: str) -> Optional[str]:
    """Read an optional nonblank text filter.

    :param raw: Raw CLI argument or ``None``.
    :param name: Field name included in validation errors.
    :returns: Trimmed text or ``None`` when absent.
    :raises ActionError: If provided as non-string or blank whitespace.
    """  # noqa: DOC502 - _required_text raises ActionError.
    if raw is None:
        return None
    return _required_text(raw, name)


def _validate_state(raw: object, allowed: Sequence[str], default: str) -> str:
    """Validate a resource list state filter.

    :param raw: Raw CLI ``--state`` value or ``None``.
    :param allowed: Allowed state tokens for this resource kind.
    :param default: Default state token when omitted.
    :returns: Canonical state token.
    :raises ActionError: If the state value is unsupported.
    """
    if raw is None:
        return default
    if not isinstance(raw, str) or raw not in allowed:
        raise ActionError("state_invalid")
    return raw


def _reject_fields(args: Namespace, fields: Sequence[str], reason: str) -> None:
    """Reject incompatible CLI fields for a selected read verb.

    :param args: Parsed command arguments.
    :param fields: Attribute names that must be absent/empty.
    :param reason: Stable error reason raised when any field is supplied.
    :raises ActionError: If any disallowed field was provided.
    """
    for name in fields:
        value = getattr(args, name, None)
        if value is not None and value is not False and value != []:
            raise ActionError(reason)


def _prepare_merge_request(args: Namespace) -> PreparedOperation:
    """Validate ``gitlab_mr.py get`` or ``list`` inputs offline.

    :param args: Parsed merge-request command arguments.
    :returns: Immutable prepared read operation.
    :raises ActionError: If required selectors are missing or write-only flags are set.
    """  # noqa: DOC502 - helper validators raise ActionError.
    _reject_fields(
        args,
        ("title", "description_file", "milestone_id"),
        f"{args.action}_rejects_mutation_options",
    )
    if args.action == "get":
        _reject_fields(
            args,
            ("source_branch", "target_branch", "state", "search", "limit"),
            "get_rejects_list_options",
        )
        iid = _positive(getattr(args, "mr_iid", None), "mr_iid")
        return PreparedOperation({}, resource_id=iid)
    _reject_fields(args, ("mr_iid",), "list_rejects_mr_iid")
    body: MutableMapping[str, JSONValue] = {
        "state": _validate_state(
            getattr(args, "state", None), MR_READ_STATES, "opened"
        ),
        "limit": _parse_limit(getattr(args, "limit", None)),
    }
    for name in ("source_branch", "target_branch", "search"):
        text = _optional_text(getattr(args, name, None), name)
        if text is not None:
            body[name] = text
    return PreparedOperation(body)


def _prepare_issue(args: Namespace) -> PreparedOperation:
    """Validate ``gitlab_issue.py get`` or ``list`` inputs offline.

    :param args: Parsed issue command arguments.
    :returns: Immutable prepared read operation.
    :raises ActionError: If required selectors are missing or incompatible flags are set.
    """  # noqa: DOC502 - helper validators raise ActionError.
    _reject_fields(
        args,
        ("title", "description_file", "milestone_id"),
        f"{args.action}_rejects_mutation_options",
    )
    if args.action == "get":
        _reject_fields(
            args,
            ("label", "milestone", "state", "search", "limit"),
            "get_rejects_list_options",
        )
        iid = _positive(getattr(args, "issue_iid", None), "issue_iid")
        return PreparedOperation({}, resource_id=iid)
    _reject_fields(args, ("issue_iid",), "list_rejects_issue_iid")
    body: MutableMapping[str, JSONValue] = {
        "state": _validate_state(
            getattr(args, "state", None), ISSUE_READ_STATES, "opened"
        ),
        "limit": _parse_limit(getattr(args, "limit", None)),
    }
    labels = [_required_text(label, "label") for label in getattr(args, "label", ())]
    if len(set(labels)) != len(labels):
        raise ActionError("duplicate_label")
    if labels:
        body["labels"] = ",".join(labels)
    milestone = _optional_text(getattr(args, "milestone", None), "milestone")
    if milestone is not None:
        body["milestone"] = milestone
    search = _optional_text(getattr(args, "search", None), "search")
    if search is not None:
        body["search"] = search
    return PreparedOperation(body)


def _prepare_milestone(args: Namespace) -> PreparedOperation:
    """Validate ``gitlab_milestone.py get`` or ``list`` inputs offline.

    :param args: Parsed milestone command arguments.
    :returns: Immutable prepared read operation.
    :raises ActionError: If required selectors are missing or incompatible flags are set.
    """  # noqa: DOC502 - helper validators raise ActionError.
    _reject_fields(
        args,
        ("title", "description_file", "start_date", "due_date", "allow_open_issues"),
        f"{args.action}_rejects_mutation_options",
    )
    if args.action == "get":
        _reject_fields(args, ("state", "search", "limit"), "get_rejects_list_options")
        identifier = _positive(getattr(args, "milestone_id", None), "milestone_id")
        return PreparedOperation({}, resource_id=identifier)
    _reject_fields(args, ("milestone_id",), "list_rejects_milestone_id")
    body: MutableMapping[str, JSONValue] = {
        "state": _validate_state(
            getattr(args, "state", None), MILESTONE_READ_STATES, "active"
        ),
        "limit": _parse_limit(getattr(args, "limit", None)),
    }
    search = _optional_text(getattr(args, "search", None), "search")
    if search is not None:
        body["search"] = search
    return PreparedOperation(body)


def _prepare_wiki(args: Namespace) -> PreparedOperation:
    """Validate ``gitlab_wiki.py get`` or ``list`` inputs offline.

    :param args: Parsed wiki command arguments.
    :returns: Immutable prepared read operation.
    :raises ActionError: If required selectors are missing or incompatible flags are set.
    """  # noqa: DOC502 - helper validators raise ActionError.
    _reject_fields(
        args,
        ("title", "content_file"),
        f"{args.action}_rejects_mutation_options",
    )
    if args.action == "get":
        _reject_fields(args, ("limit",), "get_rejects_list_options")
        slug = _required_text(getattr(args, "slug", None), "slug")
        return PreparedOperation({}, resource_id=slug)
    _reject_fields(args, ("slug",), "list_rejects_slug")
    return PreparedOperation({"limit": _parse_limit(getattr(args, "limit", None))})


def reject_read_only_options(kind: str, args: Namespace) -> None:
    """Reject read-only CLI options passed to a mutating verb on a shared parser.

    :param kind: Registered GitLab resource kind.
    :param args: Parsed command arguments for a non-read verb.
    :raises ActionError: If any read-only option (or list-only ``--state all``) is set.
    """
    operation = "open-bug" if args.action == "create-bug" else args.action
    if kind == "gitlab_merge_request":
        _reject_fields(
            args, ("state", "search", "limit"), f"{operation}_rejects_read_options"
        )
    elif kind == "gitlab_issue":
        _reject_fields(
            args,
            ("issue_iid", "milestone", "state", "search", "limit"),
            f"{operation}_rejects_read_options",
        )
    elif kind == "gitlab_milestone":
        _reject_fields(
            args,
            ("search", "limit", "live_plan", "allow_open_issues"),
            f"{operation}_rejects_read_options",
        )
        if getattr(args, "state", None) == "all":
            raise ActionError("milestone_state_invalid")
    elif kind == "gitlab_wiki":
        _reject_fields(args, ("limit",), f"{operation}_rejects_read_options")


def prepare(kind: str, args: Namespace) -> PreparedOperation:
    """Validate a ``get`` or ``list`` read operation for one supported GitLab kind.

    :param kind: Registered GitLab resource kind.
    :param args: Parsed CLI arguments.
    :returns: Prepared read payload bound into ``plan_digest``.
    :raises ActionError: If the kind, operation, or options are invalid.
    """
    if args.action not in GITLAB_RESOURCE_READ_OPERATIONS:
        raise ActionError("unsupported_resource_read_action")
    if kind == "gitlab_merge_request":
        return _prepare_merge_request(args)
    if kind == "gitlab_issue":
        return _prepare_issue(args)
    if kind == "gitlab_milestone":
        return _prepare_milestone(args)
    if kind == "gitlab_wiki":
        return _prepare_wiki(args)
    raise ActionError("unsupported_resource_read_kind")


def _optional_string(
    item: Mapping[str, JSONValue], key: str, prefix: str
) -> Optional[str]:
    """Validate an optional nullable string field on a provider record.

    :param item: Validated JSON object from GitLab.
    :param key: Field name to read.
    :param prefix: Error prefix for malformed types.
    :returns: String value or ``None``.
    :raises ActionError: If the value is neither a string nor ``None``.
    """
    value = item.get(key)
    if value is not None and not isinstance(value, str):
        raise ActionError(f"{prefix}_{key}_invalid")
    return value


def _optional_username(
    item: Mapping[str, JSONValue], key: str, prefix: str
) -> Optional[str]:
    """Extract an optional GitLab user object's ``username``.

    :param item: Validated JSON object from GitLab.
    :param key: Nested user field name (for example ``author`` or ``closed_by``).
    :param prefix: Error prefix for malformed types.
    :returns: Nonempty username string or ``None``.
    :raises ActionError: If a non-null user object lacks a valid string username.
    """  # noqa: DOC502 - _object and _required_text raise ActionError.
    user = item.get(key)
    if user is None:
        return None
    obj = _object(user, f"{prefix}_{key}", "username")
    return _required_text(obj["username"], f"{prefix}_{key}_username")


def _extract_labels(item: Mapping[str, JSONValue], prefix: str) -> list[str]:
    """Validate a GitLab ``labels`` string array.

    :param item: Validated JSON object from GitLab.
    :param prefix: Error prefix for malformed labels.
    :returns: List of label strings.
    :raises ActionError: If ``labels`` is not a list of strings.
    """
    raw = item.get("labels", [])
    if not isinstance(raw, list) or any(not isinstance(entry, str) for entry in raw):
        raise ActionError(f"{prefix}_labels_invalid")
    return list(raw)


def _extract_milestone_id(item: Mapping[str, JSONValue], prefix: str) -> Optional[int]:
    """Extract an optional native milestone ID from a nested milestone object.

    :param item: Validated JSON object from GitLab.
    :param prefix: Error prefix for malformed milestone objects.
    :returns: Positive integer milestone ID or ``None``.
    :raises ActionError: If a non-null milestone lacks a valid positive integer ID.
    """  # noqa: DOC502 - _object and _id raise ActionError.
    milestone = item.get("milestone")
    if milestone is None:
        return None
    obj = _object(milestone, f"{prefix}_milestone", "id")
    return _id(obj["id"], f"{prefix}_milestone")


def normalize_merge_request(
    raw: object,
    *,
    expected_project_id: Optional[int] = None,
    expected_iid: Optional[int] = None,
    include_description: bool = False,
) -> JSONObject:
    """Validate and project one GitLab merge request JSON object.

    :param raw: Decoded JSON object from GitLab's merge requests API.
    :param expected_project_id: Optional verified project ID for identity checks.
    :param expected_iid: Optional expected MR IID for single-resource reads.
    :param include_description: Whether to retain the ``description`` body.
    :returns: Schema-valid merge request record.
    :raises ActionError: If required fields are missing, invalid, or mismatched.
    """
    item = _object(
        raw,
        "mr",
        "id",
        "iid",
        "title",
        "state",
        "source_branch",
        "target_branch",
    )
    identifier = _id(item["id"], "mr")
    iid = _id(item["iid"], "mr_iid")
    if expected_iid is not None and iid != expected_iid:
        raise ActionError("mr_identity_mismatch")
    if (
        expected_project_id is not None
        and "target_project_id" in item
        and _id(item["target_project_id"], "mr_target_project") != expected_project_id
    ):
        raise ActionError("mr_identity_mismatch")
    draft = item.get("draft", False)
    if not isinstance(draft, bool):
        raise ActionError("mr_draft_invalid")
    record: MutableMapping[str, JSONValue] = {
        "id": identifier,
        "iid": iid,
        "title": _required_text(item["title"], "mr_title"),
        "state": _required_text(item["state"], "mr_state"),
        "source_branch": _required_text(item["source_branch"], "mr_source_branch"),
        "target_branch": _required_text(item["target_branch"], "mr_target_branch"),
        "draft": draft,
        "author": _optional_username(item, "author", "mr"),
        "labels": _extract_labels(item, "mr"),
        "milestone_id": _extract_milestone_id(item, "mr"),
        "merge_status": _optional_string(item, "merge_status", "mr"),
        "detailed_merge_status": _optional_string(item, "detailed_merge_status", "mr"),
        "sha": _optional_string(item, "sha", "mr"),
        "updated_at": _optional_string(item, "updated_at", "mr"),
        "web_url": _optional_string(item, "web_url", "mr"),
    }
    if include_description:
        record[DESCRIPTION_FIELD] = _optional_string(item, DESCRIPTION_FIELD, "mr")
    return dict(record)


def normalize_issue(
    raw: object,
    *,
    expected_project_id: Optional[int] = None,
    expected_iid: Optional[int] = None,
    include_description: bool = False,
) -> JSONObject:
    """Validate and project one GitLab issue JSON object.

    :param raw: Decoded JSON object from GitLab's issues API.
    :param expected_project_id: Optional verified project ID for identity checks.
    :param expected_iid: Optional expected issue IID for single-resource reads.
    :param include_description: Whether to retain the ``description`` body.
    :returns: Schema-valid issue record.
    :raises ActionError: If required fields are missing, invalid, or mismatched.
    """
    item = _object(raw, "issue", "id", "iid", "title", "state")
    identifier = _id(item["id"], "issue")
    iid = _id(item["iid"], "issue_iid")
    if expected_iid is not None and iid != expected_iid:
        raise ActionError("issue_identity_mismatch")
    if (
        expected_project_id is not None
        and "project_id" in item
        and _id(item["project_id"], "issue_project") != expected_project_id
    ):
        raise ActionError("issue_identity_mismatch")
    record: MutableMapping[str, JSONValue] = {
        "id": identifier,
        "iid": iid,
        "title": _required_text(item["title"], "issue_title"),
        "state": _required_text(item["state"], "issue_state"),
        "author": _optional_username(item, "author", "issue"),
        "labels": _extract_labels(item, "issue"),
        "milestone_id": _extract_milestone_id(item, "issue"),
        "closed_at": _optional_string(item, "closed_at", "issue"),
        "closed_by": _optional_username(item, "closed_by", "issue"),
        "updated_at": _optional_string(item, "updated_at", "issue"),
        "web_url": _optional_string(item, "web_url", "issue"),
    }
    if include_description:
        record[DESCRIPTION_FIELD] = _optional_string(item, DESCRIPTION_FIELD, "issue")
    return dict(record)


def _optional_iso_date(item: Mapping[str, JSONValue], key: str) -> Optional[str]:
    """Validate an optional nullable ``YYYY-MM-DD`` milestone date field.

    :param item: Validated milestone JSON object from GitLab.
    :param key: Date field name (``start_date`` or ``due_date``).
    :returns: ISO calendar date text or ``None``.
    :raises ActionError: If a non-null date is not ``YYYY-MM-DD``.
    """
    value = _optional_string(item, key, "milestone")
    if value is not None and not _DATE_PATTERN.fullmatch(value):
        raise ActionError(f"milestone_{key}_invalid")
    return value


def normalize_milestone(
    raw: object,
    *,
    expected_id: Optional[int] = None,
    include_description: bool = False,
) -> JSONObject:
    """Validate and project one GitLab milestone JSON object.

    :param raw: Decoded JSON object from GitLab's milestones API.
    :param expected_id: Optional expected global milestone ID for ``get``.
    :param include_description: Whether to retain the ``description`` body.
    :returns: Schema-valid milestone record.
    :raises ActionError: If required fields are missing, invalid, or mismatched.
    """
    item = _object(raw, "milestone", "id", "title", "state")
    identifier = _id(item["id"], "milestone")
    if expected_id is not None and identifier != expected_id:
        raise ActionError("milestone_identity_mismatch")
    raw_iid = item.get("iid")
    iid = None if raw_iid is None else _id(raw_iid, "milestone_iid")
    state = _required_text(item["state"], "milestone_state")
    if state not in {"active", "closed"}:
        raise ActionError("milestone_state_invalid")
    record: MutableMapping[str, JSONValue] = {
        "id": identifier,
        "iid": iid,
        "title": _required_text(item["title"], "milestone_title"),
        "state": state,
        "start_date": _optional_iso_date(item, "start_date"),
        "due_date": _optional_iso_date(item, "due_date"),
        "updated_at": _optional_string(item, "updated_at", "milestone"),
        "web_url": _optional_string(item, "web_url", "milestone"),
    }
    if include_description:
        record[DESCRIPTION_FIELD] = _optional_string(
            item, DESCRIPTION_FIELD, "milestone"
        )
    return dict(record)


def normalize_wiki(
    raw: object,
    *,
    expected_slug: Optional[str] = None,
    include_content: bool = False,
) -> JSONObject:
    """Validate and project one GitLab wiki page JSON object.

    :param raw: Decoded JSON object from GitLab's wikis API.
    :param expected_slug: Optional expected slug for single-page reads.
    :param include_content: Whether to retain page ``content``.
    :returns: Schema-valid wiki page record.
    :raises ActionError: If required fields are missing, invalid, or mismatched.
    """
    item = _object(raw, "wiki", "slug", "title", "format")
    slug = _required_text(item["slug"], "wiki_slug")
    if expected_slug is not None and slug != expected_slug:
        raise ActionError("wiki_identity_mismatch")
    record: MutableMapping[str, JSONValue] = {
        "slug": slug,
        "title": _required_text(item["title"], "wiki_title"),
        "format": _required_text(item["format"], "wiki_format"),
        "encoding": _optional_string(item, "encoding", "wiki"),
    }
    if include_content:
        record["content"] = _optional_string(item, "content", "wiki")
    return dict(record)


def _fetch_bounded_list(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    endpoint: str,
    query: Mapping[str, str],
    limit: int,
    *,
    unique_key: Optional[str] = None,
) -> tuple[Sequence[JSONObject], bool]:
    """Fetch up to ``limit`` records with exact truncation detection.

    :param api: Bound exact-host GitLab API transport.
    :param session: Authenticated GitLab session.
    :param endpoint: Relative collection path without query string.
    :param query: Provider query parameters excluding pagination controls.
    :param limit: Maximum number of records to return (1..100).
    :param unique_key: Optional item key used to guard against unpaginated
        endpoints repeating page 1 on page 2.
    :returns: Pair of ``(bounded_items, truncated)``.
    :raises ActionError: If the provider response is not a list of JSON objects.
    :raises GitLabAPIError: If a provider request fails.
    """  # noqa: DOC502 - _array and get_json raise ActionError and GitLabAPIError.
    per_page = limit + 1 if limit < MAX_RESOURCE_LIMIT else MAX_RESOURCE_LIMIT
    params = {**query, "per_page": str(per_page), "page": "1"}
    items = _array(
        api.get_json(session, f"{endpoint}?{urlencode(params)}"),
        "list_response",
    )
    if len(items) > limit:
        return items[:limit], True
    if limit == MAX_RESOURCE_LIMIT and len(items) == MAX_RESOURCE_LIMIT:
        probe = _array(
            api.get_json(
                session,
                f"{endpoint}?{urlencode({**query, 'per_page': '1', 'page': str(MAX_RESOURCE_LIMIT + 1)})}",
            ),
            "list_response",
        )
        if unique_key is not None:
            seen = {item.get(unique_key) for item in items}
            return items, any(item.get(unique_key) not in seen for item in probe)
        return items, bool(probe)
    return items, False


class GitLabResourceRead(GitlabCallback[Union[ActionPlan, ResourceReadAction]]):
    """Composable read-only GitLab callback usable standalone or in multi-step combos."""

    _resource_kind: str

    def _operation(self) -> str:
        """Return the selected read verb from either ``ActionPlan`` or ``ResourceReadAction``."""
        return self.action.operation

    def _resource_id(self) -> Optional[Union[int, str]]:
        """Return the exact resource selector for ``get``."""
        return self.action.resource_id

    def _filters(self) -> Mapping[str, JSONValue]:
        """Return the validated filter mapping from the callback action."""
        if isinstance(self.action, ActionPlan):
            return self.action.body
        return self.action.filters

    def collect(self) -> JSONObject:
        """Mark the read boundary without coupling to a single workflow plan.

        :returns: Empty mapping; combo steps hand off data through typed state.
        :raises ActionError: If the action kind or operation is unsupported.
        """
        if self.action.kind != self._resource_kind:
            raise ActionError("callback_kind_mismatch")
        if self._operation() not in GITLAB_RESOURCE_READ_OPERATIONS:
            raise ActionError("unsupported_resource_read_action")
        self.state.phase = "READ"
        return {}

    def update(self) -> JSONObject:
        """Retain validated read evidence on shared state for reports and downstream combos.

        :returns: This callback's validated read record mapping.
        :raises ActionError: If the read result has an invalid shape.
        """  # noqa: DOC502 - _object validates shape and raises ActionError.
        record = _object(self.result, "operation_result", "records", "readback")
        self.state.operation_result = record
        self.state.operation_completed = True
        return record

    def _readback_envelope(
        self, records: Sequence[JSONObject], truncated: bool
    ) -> JSONObject:
        """Wrap validated resource records with verified read-back metadata.

        :param records: Normalized schema-valid resource records.
        :param truncated: Whether additional records exist past ``limit``.
        :returns: Read result mapping matching ``gitlab-resource-read.schema.json``.
        """
        return {
            "records": list(records),
            "readback": {
                "verified": True,
                "target_id": self.gitlab.target_id,
                "record_count": len(records),
                "truncated": truncated,
            },
        }

    def execute(
        self, api: GlabAPIClient, session: BoundGitLabSession, target_id: int
    ) -> JSONObject:
        """Execute this read callback directly through ``WorkflowExecutor``.

        :param api: Bound exact-host GitLab API transport.
        :param session: Authenticated GitLab session.
        :param target_id: Access-verified project or group ID.
        :returns: Validated records and read-back metadata.
        """
        state = GitLabState(session=session)
        if isinstance(self.action, ActionPlan):
            state.plan = self.action
        state.gitlab = GitLabService(api, session, target_id)
        WorkflowExecutor(state, Callbacks(self)).run()
        return state.operation_result


class ReadMergeRequest(GitLabResourceRead):
    """Read one project merge request by IID or list bounded project merge requests."""

    _resource_kind = "gitlab_merge_request"

    def run(self) -> JSONObject:
        """Read live merge request records from GitLab.

        :returns: Normalized merge request records and verified read-back envelope.
        :raises ActionError: If selectors or provider response fields are invalid.
        :raises GitLabAPIError: If the provider GET request fails.
        """  # noqa: DOC502 - helper validators and get_json propagate ActionError and GitLabAPIError.
        service = self.gitlab
        base = f"projects/{service.target_id}/merge_requests"
        if self._operation() == "get":
            iid = _positive(self._resource_id(), "mr_iid")
            raw = service.api.get_json(service.session, f"{base}/{iid}")
            record = normalize_merge_request(
                raw,
                expected_project_id=service.target_id,
                expected_iid=iid,
                include_description=True,
            )
            return self._readback_envelope([record], False)
        filters = self._filters()
        limit = _parse_limit(filters.get("limit"))
        query: dict[str, str] = {}
        for key in ("state", "source_branch", "target_branch", "search"):
            value = filters.get(key)
            if isinstance(value, str) and value:
                query[key] = value
        items, truncated = _fetch_bounded_list(
            service.api, service.session, base, query, limit
        )
        records = [
            normalize_merge_request(
                item,
                expected_project_id=service.target_id,
            )
            for item in items
        ]
        return self._readback_envelope(records, truncated)


class ReadIssue(GitLabResourceRead):
    """Read one project issue by IID or list bounded project issues."""

    _resource_kind = "gitlab_issue"

    def run(self) -> JSONObject:
        """Read live issue records from GitLab.

        :returns: Normalized issue records and verified read-back envelope.
        :raises ActionError: If selectors or provider response fields are invalid.
        :raises GitLabAPIError: If the provider GET request fails.
        """  # noqa: DOC502 - helper validators and get_json propagate ActionError and GitLabAPIError.
        service = self.gitlab
        base = f"projects/{service.target_id}/issues"
        if self._operation() == "get":
            iid = _positive(self._resource_id(), "issue_iid")
            raw = service.api.get_json(service.session, f"{base}/{iid}")
            record = normalize_issue(
                raw,
                expected_project_id=service.target_id,
                expected_iid=iid,
                include_description=True,
            )
            return self._readback_envelope([record], False)
        filters = self._filters()
        limit = _parse_limit(filters.get("limit"))
        query: dict[str, str] = {}
        for key in ("state", "labels", "milestone", "search"):
            value = filters.get(key)
            if isinstance(value, str) and value:
                query[key] = value
        items, truncated = _fetch_bounded_list(
            service.api, service.session, base, query, limit
        )
        records = [
            normalize_issue(
                item,
                expected_project_id=service.target_id,
            )
            for item in items
        ]
        return self._readback_envelope(records, truncated)


class ReadMilestone(GitLabResourceRead):
    """Read one project or group milestone by ID or list bounded milestones."""

    _resource_kind = "gitlab_milestone"

    def run(self) -> JSONObject:
        """Read live milestone records from GitLab.

        :returns: Normalized milestone records and verified read-back envelope.
        :raises ActionError: If selectors or provider response fields are invalid.
        :raises GitLabAPIError: If the provider GET request fails.
        """  # noqa: DOC502 - helper validators and get_json propagate ActionError and GitLabAPIError.
        service = self.gitlab
        scope = (
            self.action.target_kind
            if isinstance(self.action, ActionPlan)
            else service.session.target_kind
        )
        base = f"{scope}s/{service.target_id}/milestones"
        if self._operation() == "get":
            identifier = _positive(self._resource_id(), "milestone_id")
            raw = service.api.get_json(service.session, f"{base}/{identifier}")
            record = normalize_milestone(
                raw,
                expected_id=identifier,
                include_description=True,
            )
            return self._readback_envelope([record], False)
        filters = self._filters()
        limit = _parse_limit(filters.get("limit"))
        query: dict[str, str] = {}
        state = filters.get("state")
        if isinstance(state, str) and state and state != "all":
            query["state"] = state
        search = filters.get("search")
        if isinstance(search, str) and search:
            query["search"] = search
        items, truncated = _fetch_bounded_list(
            service.api, service.session, base, query, limit
        )
        records = [normalize_milestone(item) for item in items]
        return self._readback_envelope(records, truncated)


class ReadWiki(GitLabResourceRead):
    """Read one project wiki page by slug or list bounded wiki pages."""

    _resource_kind = "gitlab_wiki"

    def run(self) -> JSONObject:
        """Read live wiki page records from GitLab.

        :returns: Normalized wiki records and verified read-back envelope.
        :raises ActionError: If selectors or provider response fields are invalid.
        :raises GitLabAPIError: If the provider GET request fails.
        """  # noqa: DOC502 - helper validators and get_json propagate ActionError and GitLabAPIError.
        service = self.gitlab
        base = f"projects/{service.target_id}/wikis"
        if self._operation() == "get":
            slug = _required_text(self._resource_id(), "slug")
            raw = service.api.get_json(
                service.session, f"{base}/{quote(slug, safe=_NO_SAFE_CHARS)}"
            )
            record = normalize_wiki(
                raw,
                expected_slug=slug,
                include_content=True,
            )
            return self._readback_envelope([record], False)
        filters = self._filters()
        limit = _parse_limit(filters.get("limit"))
        items, truncated = _fetch_bounded_list(
            service.api, service.session, base, {}, limit, unique_key="slug"
        )
        records = [normalize_wiki(item) for item in items]
        return self._readback_envelope(records, truncated)


_READ_CALLBACKS: Final[Mapping[str, type[GitLabResourceRead]]] = MappingProxyType(
    {
        "gitlab_merge_request": ReadMergeRequest,
        "gitlab_issue": ReadIssue,
        "gitlab_milestone": ReadMilestone,
        "gitlab_wiki": ReadWiki,
    }
)


def read_report_fields(record: JSONObject) -> JSONObject:
    """Validate a :class:`GitLabResourceRead` result for the public CLI report.

    :param record: Read callback output containing ``records`` and ``readback``.
    :returns: Validated ``records`` and ``readback`` report fields.
    :raises ActionError: If records or read-back metadata have an invalid shape.
    """
    records = record.get("records")
    readback = _object(
        record.get("readback"),
        "resource_readback",
        "verified",
        "target_id",
        "record_count",
        "truncated",
    )
    if not isinstance(records, list):
        raise ActionError("resource_observation_invalid_shape")
    return {
        "records": [_object(item, "resource_record") for item in records],
        "readback": readback,
    }


def read_callback(plan: ActionPlan) -> GitLabResourceRead:
    """Select the concrete atomic read callback for a prepared read plan.

    :param plan: Prepared ``get`` or ``list`` action plan.
    :returns: Concrete composable :class:`GitLabResourceRead` callback instance.
    :raises ActionError: If the plan kind has no registered read callback.
    """
    selected = _READ_CALLBACKS.get(plan.kind)
    if selected is None:
        raise ActionError("unsupported_resource_read_kind")
    return selected(action=plan)


def build_resource_parser(kind: str) -> ArgumentParser:
    """Extend a shared GitLab action parser with atomic ``get`` and ``list`` options.

    :param kind: Registered GitLab resource kind supporting read-verb parity.
    :returns: Parser accepting both existing mutating verbs and ``get``/``list``.
    :raises ActionError: If ``kind`` is not a supported resource read kind.
    """
    if kind not in GITLAB_RESOURCE_READ_KINDS:
        raise ActionError("unsupported_resource_read_kind")
    cli = action_parser(kind)
    for action in cli._actions:
        if action.dest == "action" and action.choices is not None:
            action.choices = (*GITLAB_RESOURCE_READ_OPERATIONS, *action.choices)
        elif kind == "gitlab_milestone" and action.dest == "state":
            action.choices = MILESTONE_READ_STATES
            action.help = (
                "milestone state (active|closed for update; active|closed|all for list)"
            )
        elif kind == "gitlab_wiki" and action.dest == "slug":
            action.help = "exact wiki slug for get or update"
    if kind == "gitlab_milestone":
        cli.add_argument("--search", help="case-insensitive text filter for list")
        cli.add_argument(
            "--limit",
            type=int,
            help="maximum milestone records for list (1-100, default 20)",
        )
    elif kind == "gitlab_issue":
        cli.add_argument(
            "--issue-iid", type=int, help="project-local issue IID for get"
        )
        cli.add_argument("--milestone", help="exact milestone title filter for list")
        cli.add_argument(
            "--state",
            choices=ISSUE_READ_STATES,
            help="issue state filter for list (opened|closed|all)",
        )
        cli.add_argument("--search", help="case-insensitive text filter for list")
        cli.add_argument(
            "--limit",
            type=int,
            help="maximum issue records for list (1-100, default 20)",
        )
    elif kind == "gitlab_wiki":
        cli.add_argument(
            "--limit",
            type=int,
            help="maximum wiki records for list (1-100, default 20)",
        )
    else:
        cli.add_argument(
            "--state",
            choices=MR_READ_STATES,
            help="MR state filter for list (opened|closed|merged|all)",
        )
        cli.add_argument("--search", help="case-insensitive text filter for list")
        cli.add_argument(
            "--limit",
            type=int,
            help="maximum MR records for list (1-100, default 20)",
        )
    return cli


def format_resource_read_human(data: JSONObject) -> str:
    """Format a GitLab resource read report for interactive terminal output.

    :param data: Schema-valid resource read report mapping.
    :returns: Human-readable summary lines terminated by a newline.
    """
    safe = redact_tree(data)
    kind = str(safe.get("kind", ""))
    status = str(safe.get("status", ""))
    operation = str(safe.get("operation", ""))
    target = safe.get("target")
    ref = target.get("reference", "") if isinstance(target, Mapping) else ""
    lines = [f"{status}  {kind} {operation}  target={ref}"]
    readback = safe.get("readback")
    if isinstance(readback, Mapping) and "truncated" in readback:
        lines.append(
            f"Records: {readback.get('record_count', 0)}"
            f"  Truncated: {str(bool(readback['truncated'])).lower()}"
        )
    records = safe.get("records")
    if isinstance(records, list):
        for item in records:
            if not isinstance(item, Mapping):
                continue
            if kind == "gitlab_merge_request":
                lines.append(
                    f"  !{item.get('iid')} [{item.get('state')}]"
                    f" {item.get('title')} ({item.get('source_branch')} -> {item.get('target_branch')})"
                )
            elif kind == "gitlab_issue":
                lines.append(
                    f"  #{item.get('iid')} [{item.get('state')}] {item.get('title')}"
                )
            elif kind == "gitlab_milestone":
                lines.append(
                    f"  id={item.get('id')} [{item.get('state')}] {item.get('title')}"
                )
            else:
                lines.append(
                    f"  {item.get('slug')} [{item.get('format')}] {item.get('title')}"
                )
    return "\n".join(lines) + "\n"


def _emit_resource_read(report: JSONObject, args: Namespace) -> int:
    """Emit a resource read report in human, JSON, or YAML mode.

    :param report: Validated read report to publish.
    :param args: Parsed command output, receipt, and logging options.
    :returns: Canonical exit code for the report status.
    """
    if output_mode(args) == "human" and not args.output_dir:
        if args.receipt_out:
            write_portable_receipt(report, args.receipt_out)
        log_event(
            args,
            json_string(report["kind"]),
            "result",
            json_string(report["status"]),
        )
        sys.stdout.write(format_resource_read_human(report))
        return exit_code(json_string(report["status"]))
    return emit_result(report, args)


def _execute_read(args: Namespace) -> int:
    """Execute one ``get`` or ``list`` read command through ``WorkflowExecutor``.

    :param args: Parsed command arguments with ``args.action`` in ``get``/``list``.
    :returns: Structured report exit code (0 for PASS/DRY_RUN, 2 for BLOCKED).
    """  # noqa: DOC501, DOC503 - raised ActionErrors are caught at the structured boundary.
    state = GitLabState(args=args)
    try:
        state.failure_source = "gitlab_action"
        if args.apply or args.confirm_plan or getattr(args, "live_plan", None):
            raise ActionError("read_operation_rejects_apply_options")
        try:
            mode = validate_action_mode(
                apply=False,
                dry_run=bool(args.dry_run),
                live_plan=False,
                confirmed=False,
                receipt_requested=bool(args.receipt_out),
                output_requested=bool(args.output_dir or args.log_file),
                timeout=args.timeout,
                policy=GITLAB_MODE_POLICY,
                read_only=True,
            )
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        target, target_source = resolve_gitlab_target(
            args.target,
            args.binding,
            dry_run=mode == ActionMode.OFFLINE,
            gitlab_selection=GitLabSelection.from_args(args),
        )
        target_kind, reference, selector = _select_target(target, args, args.kind)
        prepared = prepare(args.kind, args)
        plan = ActionPlan(
            kind=args.kind,
            operation=args.action,
            origin=target.gitlab.url,
            target_kind=target_kind,
            target_reference=reference,
            target_file=str(target.source_file),
            target_source=f"{target_source};{selector}",
            body=prepared.body,
            resource_id=prepared.resource_id,
            revision=args.revision,
            routing=target.routing,
        )
        state.plan = plan
        if mode == ActionMode.OFFLINE:
            state.report = _result(plan, DRY_RUN, phase="OFFLINE_PLAN", mutated=False)
        else:
            WorkflowExecutor(
                state,
                Callbacks(
                    [
                        GitLabAuth(
                            GitLabAuthAction(target, args.timeout, args.revision)
                        ),
                        read_callback(plan),
                    ]
                ),
            ).run()
            session = state.gitlab.session
            report = _result(
                plan,
                PASS,
                phase=state.phase,
                mutated=state.mutated,
                identity=state.access.get("identity"),
                verified_target=state.access.get("target"),
                credential_source=session.credential_source,
                credential_digest=session.credential_digest,
                skill=copy_json(session.skill),
                **read_report_fields(state.operation_result),
            )
            report["tested_revision"] = _verified_skill_revision(session)
            state.report = report
        return _emit_resource_read(state.report, args)
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        return GitLabWorkflow(state).failure(exc)


def execute_resource_command(args: Namespace) -> int:
    """Dispatch a GitLab resource command to atomic read or existing write workflows.

    :param args: Parsed command arguments from :func:`build_resource_parser`.
    :returns: Structured report exit code.
    """
    if getattr(args, "describe", None):
        return GitLabWorkflow.from_args(args).execute()
    if args.action in GITLAB_RESOURCE_READ_OPERATIONS:
        return _execute_read(args)
    if args.action is not None:
        try:
            reject_read_only_options(args.kind, args)
        except ActionError as exc:
            return _failure(args, args.kind, "gitlab_action", str(exc))
    return GitLabWorkflow.from_args(args).execute()
