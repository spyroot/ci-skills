"""Inspect, protect, and unprotect GitLab project branches with live read-back.

Why this module exists:
    GitLab CI workflows and release gates depend on protected branches (for
    example, requiring Maintainers to push/merge with force push disabled before
    running ``gitlab_pipeline.py start --require-protected-ref``). Without a
    first-class capability, callers had to construct raw ``glab api`` calls with
    no before-state snapshot, no confirmation digest, no rollback on failed
    replacement, and no independent read-back proof.

What this module solves:
    * Reads one protected branch rule (``get``) or all project rules (``list``)
      through the bound exact-host GitLab session and indexed token.
    * Plans and applies branch protection (``protect``) and removal
      (``unprotect``) using a live before-state snapshot bound into
      ``plan_digest``, returning ``NO_OP`` when live state already matches.
    * Refuses to silently drop custom user/group/deploy-key access entries when
      replacing an existing rule, restores the exact ``before`` rule if a
      replacement ``POST`` fails after ``DELETE``, and verifies every write with
      an independent ``GET`` read-back.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Mapping, MutableMapping, Sequence
from types import MappingProxyType
from typing import Final, Optional
from urllib.parse import quote

from lib.python.core.gitlab.branch_protection_options import (
    ACCESS_LEVEL_BY_NAME,
    BOOL_BY_TEXT,
    BRANCH_PROTECTION_MUTATING_OPERATIONS,
    BRANCH_PROTECTION_OPERATIONS,
    BRANCH_PROTECTION_READ_OPERATIONS,
    DEFAULT_ALLOW_FORCE_PUSH,
    DEFAULT_MERGE_ACCESS_LEVEL,
    DEFAULT_PUSH_ACCESS_LEVEL,
    UNPROTECT_LEVEL_BY_NAME,
    VALID_ACCESS_LEVELS,
    GitLabAccessLevel,
)
from lib.python.core.gitlab.gitlab_action import GitLabOperation
from lib.python.core.gitlab.gitlab_actions import (
    ActionError,
    ActionPlan,
    PreparedOperation,
    _array,
    _id,
    _object,
    _pages,
    _required_text,
)
from lib.python.core.gitlab.gitlab_api import (
    CreateGuard,
    GitLabAPIError,
    GlabAPIClient,
    create_guard,
    uncertain_write,
    unverified_write,
)
from lib.python.core.gitlab.gitlab_session import BoundGitLabSession
from lib.python.core.json_types import JSONObject, JSONValue, copy_json_object
from lib.python.sys.status import APPLIED, BLOCKED, NO_OP, PASS

_GUARD_KIND: Final[str] = "branch_protection"
__all__ = [
    "ACCESS_LEVEL_BY_NAME",
    "BOOL_BY_TEXT",
    "BRANCH_PROTECTION_MUTATING_OPERATIONS",
    "BRANCH_PROTECTION_OPERATIONS",
    "BRANCH_PROTECTION_READ_OPERATIONS",
    "DEFAULT_ALLOW_FORCE_PUSH",
    "DEFAULT_MERGE_ACCESS_LEVEL",
    "DEFAULT_PUSH_ACCESS_LEVEL",
    "UNPROTECT_LEVEL_BY_NAME",
    "VALID_ACCESS_LEVELS",
    "GitLabAccessLevel",
    "ProtectBranch",
    "ReadBranchProtection",
    "UnprotectBranch",
    "apply",
    "has_complex_rules",
    "list_branch_protections",
    "normalize_rule",
    "parse_access_level",
    "parse_bool_flag",
    "prepare",
    "read_branch_protection",
    "rules_match",
    "snapshot",
]


def parse_access_level(
    value: object,
    name: str,
    *,
    allowed: Mapping[str, GitLabAccessLevel] = ACCESS_LEVEL_BY_NAME,
) -> GitLabAccessLevel:
    """Convert a caller role name into its canonical GitLab access level.

    :param value: Role name supplied on the CLI (for example ``maintainer``).
    :param name: Option name included in an invalid-input error reason.
    :param allowed: Allowed role-name-to-level mapping for this field.
    :returns: Matching :class:`GitLabAccessLevel` enum value.
    :raises ActionError: If the value is missing, non-string, or not an allowed role.
    """
    if not isinstance(value, str):
        raise ActionError(f"{name}_invalid")
    normalized = value.strip().lower()
    if normalized not in allowed:
        raise ActionError(f"{name}_invalid")
    return allowed[normalized]


def parse_bool_flag(value: object, name: str) -> bool:
    """Parse an explicit boolean CLI string (``true`` or ``false``).

    :param value: Raw boolean or string supplied by the caller.
    :param name: Option name included in an invalid-input error reason.
    :returns: Parsed boolean value.
    :raises ActionError: If the value is not ``true``, ``false``, or a boolean.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in BOOL_BY_TEXT:
            return BOOL_BY_TEXT[normalized]
    raise ActionError(f"{name}_must_be_true_or_false")


def _reject_unexpected_protect_options(args: Namespace, operation: str) -> None:
    """Reject protect-only flags when running ``get``, ``list``, or ``unprotect``.

    :param args: Parsed command arguments.
    :param operation: Selected branch-protection verb.
    :raises ActionError: If any protect-only option was supplied for another verb.
    """
    protect_only = (
        "push_access_level",
        "merge_access_level",
        "unprotect_access_level",
        "allow_force_push",
        "code_owner_approval_required",
    )
    if any(getattr(args, field, None) is not None for field in protect_only):
        raise ActionError(f"{operation}_rejects_protect_options")


def prepare(args: Namespace) -> PreparedOperation:
    """Validate branch-protection inputs and construct the immutable plan payload.

    :param args: Parsed verb, branch selector, and optional rule fields.
    :returns: Prepared operation payload bound into ``plan_digest``.
    :raises ActionError: If the verb, branch, or any rule field is invalid or
        disallowed for the selected verb.
    """  # noqa: DOC503 - field validators propagate ActionError.
    action = getattr(args, "action", None)
    if action not in BRANCH_PROTECTION_OPERATIONS:
        raise ActionError("unsupported_branch_protection_action")
    if action == "list":
        _reject_unexpected_protect_options(args, action)
        if getattr(args, "branch", None) is not None:
            raise ActionError("list_rejects_branch")
        return PreparedOperation({})
    branch = _required_text(getattr(args, "branch", None), "branch")
    if action in {"get", "unprotect"}:
        _reject_unexpected_protect_options(args, action)
        return PreparedOperation({"name": branch}, resource_id=branch)
    push_raw = getattr(args, "push_access_level", None)
    merge_raw = getattr(args, "merge_access_level", None)
    force_raw = getattr(args, "allow_force_push", None)
    unprotect_raw = getattr(args, "unprotect_access_level", None)
    code_owner_raw = getattr(args, "code_owner_approval_required", None)
    push_level = (
        DEFAULT_PUSH_ACCESS_LEVEL
        if push_raw is None
        else parse_access_level(push_raw, "push_access_level")
    )
    merge_level = (
        DEFAULT_MERGE_ACCESS_LEVEL
        if merge_raw is None
        else parse_access_level(merge_raw, "merge_access_level")
    )
    allow_force_push = (
        DEFAULT_ALLOW_FORCE_PUSH
        if force_raw is None
        else parse_bool_flag(force_raw, "allow_force_push")
    )
    body: dict[str, JSONValue] = {
        "name": branch,
        "push_access_level": int(push_level),
        "merge_access_level": int(merge_level),
        "allow_force_push": allow_force_push,
    }
    if unprotect_raw is not None:
        body["unprotect_access_level"] = int(
            parse_access_level(
                unprotect_raw,
                "unprotect_access_level",
                allowed=UNPROTECT_LEVEL_BY_NAME,
            )
        )
    if code_owner_raw is not None:
        body["code_owner_approval_required"] = parse_bool_flag(
            code_owner_raw, "code_owner_approval_required"
        )
    return PreparedOperation(body, resource_id=branch)


def _optional_positive_id(value: object, name: str) -> Optional[int]:
    """Validate an optional positive integer identifier from a GitLab rule entry.

    :param value: Raw JSON field value, or ``None``.
    :param name: Field name for shape error reporting.
    :returns: Positive integer or ``None``.
    :raises ActionError: If a non-null value is not a positive integer.
    """
    if value is None:
        return None
    return _id(value, name)


def _normalize_access_entries(raw: object, field: str) -> list[JSONObject]:
    """Normalize a GitLab ``*_access_levels`` array into schema-safe entries.

    :param raw: Native array returned by GitLab's protected-branches API.
    :param field: Field name used for error reporting.
    :returns: List of sanitized access-level entry objects.
    :raises ActionError: If the field is not an array of valid access-level objects.
    """
    items = _array(raw, field)
    normalized: list[JSONObject] = []
    for item in items:
        level = item.get("access_level")
        if level is not None and (
            isinstance(level, bool)
            or not isinstance(level, int)
            or level not in VALID_ACCESS_LEVELS
        ):
            raise ActionError(f"{field}_invalid_access_level")
        description = item.get("access_level_description")
        if description is not None and not isinstance(description, str):
            raise ActionError(f"{field}_invalid_description")
        entry: MutableMapping[str, JSONValue] = {"access_level": level}
        if "access_level_description" in item:
            entry["access_level_description"] = description
        for key in ("user_id", "group_id", "deploy_key_id"):
            if key in item:
                entry[key] = _optional_positive_id(item.get(key), f"{field}_{key}")
        normalized.append(dict(entry))
    return normalized


def normalize_rule(raw: object) -> JSONObject:
    """Validate and project one native GitLab protected-branch JSON object.

    :param raw: Decoded JSON object from GitLab's protected-branches API.
    :returns: Schema-valid protected-branch rule projection.
    :raises ActionError: If required fields are missing or have invalid types.
    """  # noqa: DOC503 - access-entry and field checks propagate ActionError.
    item = _object(
        raw,
        "protected_branch",
        "name",
        "push_access_levels",
        "merge_access_levels",
        "allow_force_push",
    )
    name = _required_text(item["name"], "protected_branch_name")
    allow_force = item["allow_force_push"]
    if not isinstance(allow_force, bool):
        raise ActionError("protected_branch_allow_force_push_invalid")
    rule: MutableMapping[str, JSONValue] = {
        "name": name,
        "push_access_levels": _normalize_access_entries(
            item["push_access_levels"], "push_access_levels"
        ),
        "merge_access_levels": _normalize_access_entries(
            item["merge_access_levels"], "merge_access_levels"
        ),
        "allow_force_push": allow_force,
    }
    if "id" in item:
        rule["id"] = _optional_positive_id(item.get("id"), "protected_branch_id")
    if (
        "unprotect_access_levels" in item
        and item["unprotect_access_levels"] is not None
    ):
        rule["unprotect_access_levels"] = _normalize_access_entries(
            item["unprotect_access_levels"], "unprotect_access_levels"
        )
    if "code_owner_approval_required" in item:
        code_owner = item["code_owner_approval_required"]
        if code_owner is not None and not isinstance(code_owner, bool):
            raise ActionError("protected_branch_code_owner_invalid")
        rule["code_owner_approval_required"] = code_owner
    return dict(rule)


def _endpoint(project_id: int, branch: Optional[str] = None) -> str:
    """Build the relative GitLab REST endpoint for project protected branches.

    :param project_id: Verified numeric GitLab project ID.
    :param branch: Optional exact branch name or wildcard to encode.
    :returns: Validated relative API path under ``projects/<id>/protected_branches``.
    """
    base = f"projects/{project_id}/protected_branches"
    if branch is None:
        return base
    return f"{base}/{quote(branch, safe='')}"


def read_branch_protection(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    project_id: int,
    branch: str,
) -> Optional[JSONObject]:
    """Read one exact protected-branch rule from GitLab without guessing absence.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param project_id: Verified numeric GitLab project ID.
    :param branch: Exact branch name or wildcard rule name.
    :returns: Normalized rule object, or ``None`` only on provider HTTP 404.
    :raises ActionError: If GitLab returns a malformed rule or a different branch name.
    :raises GitLabAPIError: If any non-404 provider error occurs.
    """
    try:
        payload = api.get_json(session, _endpoint(project_id, branch))
    except GitLabAPIError as exc:
        if exc.reason == "provider_404":
            return None
        raise
    rule = normalize_rule(payload)
    if rule["name"] != branch:
        raise ActionError("protected_branch_identity_mismatch")
    return rule


def list_branch_protections(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    project_id: int,
) -> list[JSONObject]:
    """List protected-branch rules for one project across bounded pages.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param project_id: Verified numeric GitLab project ID.
    :returns: Ordered list of normalized protected-branch rules.
    :raises ActionError: If pagination exceeds the safety cap or a rule is malformed.
    :raises GitLabAPIError: If a provider page request fails.
    """  # noqa: DOC502 - _pages and normalize_rule propagate ActionError and GitLabAPIError.
    return [
        normalize_rule(item) for item in _pages(api, session, _endpoint(project_id))
    ]


def _simple_access_level(entries: Sequence[JSONValue]) -> Optional[int]:
    """Return the single role-only access level if no user/group/deploy-key exists.

    :param entries: Normalized ``*_access_levels`` sequence from a live rule.
    :returns: Single integer role level, or ``None`` if empty, multi-entry, or
        scoped to a specific user, group, or deploy key.
    """
    if len(entries) != 1 or not isinstance(entries[0], Mapping):
        return None
    entry = entries[0]
    if any(
        entry.get(key) is not None for key in ("user_id", "group_id", "deploy_key_id")
    ):
        return None
    level = entry.get("access_level")
    if isinstance(level, int) and not isinstance(level, bool):
        return level
    return None


def has_complex_rules(rule: JSONObject) -> bool:
    """Detect user/group/deploy-key or multi-entry rules that POST cannot preserve.

    :param rule: Normalized live protected-branch rule.
    :returns: ``True`` if replacing the rule via ``DELETE`` + ``POST`` would drop
        granularity such as per-user, per-group, or deploy-key permissions.
    """
    for field in ("push_access_levels", "merge_access_levels"):
        entries = rule.get(field)
        if not isinstance(entries, Sequence) or _simple_access_level(entries) is None:
            return True
    unprotect = rule.get("unprotect_access_levels")
    return (
        isinstance(unprotect, Sequence)
        and len(unprotect) > 0
        and _simple_access_level(unprotect) is None
    )


def rules_match(observed: JSONObject, desired: JSONObject) -> bool:
    """Check whether an observed live rule satisfies every requested field.

    :param observed: Normalized rule returned by GitLab ``GET``.
    :param desired: Canonical desired rule fields from the confirmed plan.
    :returns: ``True`` only when name, single role-level push/merge levels,
        force-push policy, and any requested optional fields match exactly.
    """
    if observed.get("name") != desired.get("name"):
        return False
    if observed.get("allow_force_push") != desired.get("allow_force_push"):
        return False
    push_entries = observed.get("push_access_levels")
    merge_entries = observed.get("merge_access_levels")
    if not isinstance(push_entries, Sequence) or not isinstance(
        merge_entries, Sequence
    ):
        return False
    if _simple_access_level(push_entries) != desired.get("push_access_level"):
        return False
    if _simple_access_level(merge_entries) != desired.get("merge_access_level"):
        return False
    if "unprotect_access_level" in desired:
        unprotect_entries = observed.get("unprotect_access_levels")
        if (
            not isinstance(unprotect_entries, Sequence)
            or _simple_access_level(unprotect_entries)
            != desired["unprotect_access_level"]
        ):
            return False
    return not (
        "code_owner_approval_required" in desired
        and observed.get("code_owner_approval_required")
        != desired["code_owner_approval_required"]
    )


def _restore_body_from_rule(rule: JSONObject) -> JSONObject:
    """Reconstruct a GitLab ``POST`` payload from a simple normalized ``before`` rule.

    :param rule: Simple normalized protected-branch rule verified non-complex.
    :returns: Request body capable of restoring the prior rule if replacement fails.
    :raises ActionError: If the rule cannot be faithfully represented for restore.
    """
    push_entries = rule.get("push_access_levels")
    merge_entries = rule.get("merge_access_levels")
    if not isinstance(push_entries, Sequence) or not isinstance(
        merge_entries, Sequence
    ):
        raise ActionError("branch_protection_restore_body_invalid")
    push_level = _simple_access_level(push_entries)
    merge_level = _simple_access_level(merge_entries)
    if push_level is None or merge_level is None:
        raise ActionError("branch_protection_complex_rules_present")
    body: dict[str, JSONValue] = {
        "name": _required_text(rule.get("name"), "protected_branch_name"),
        "push_access_level": push_level,
        "merge_access_level": merge_level,
        "allow_force_push": bool(rule.get("allow_force_push", False)),
    }
    unprotect_entries = rule.get("unprotect_access_levels")
    if isinstance(unprotect_entries, Sequence) and len(unprotect_entries) > 0:
        unprotect_level = _simple_access_level(unprotect_entries)
        if unprotect_level is not None:
            body["unprotect_access_level"] = unprotect_level
    code_owner = rule.get("code_owner_approval_required")
    if isinstance(code_owner, bool):
        body["code_owner_approval_required"] = code_owner
    return body


def snapshot(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    plan: ActionPlan,
    target_id: int,
) -> JSONObject:
    """Capture live before-state and desired state for confirmation digest binding.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param plan: Prepared ``protect`` or ``unprotect`` plan.
    :param target_id: Verified numeric GitLab project ID.
    :returns: Snapshot object containing ``project_id``, ``branch``, ``before``,
        and ``desired`` (``None`` for ``unprotect``).
    :raises ActionError: If the plan lacks a branch name or live state is malformed.
    :raises GitLabAPIError: If the live preflight read fails.
    """  # noqa: DOC502 - _required_text and read_branch_protection propagate errors.
    branch = _required_text(plan.body.get("name"), "branch")
    before = read_branch_protection(api, session, target_id, branch)
    desired: Optional[JSONObject] = (
        copy_json_object(plan.body) if plan.operation == "protect" else None
    )
    return {
        "project_id": target_id,
        "branch": branch,
        "before": before,
        "desired": desired,
    }


def _snapshot_for_record(
    plan: ActionPlan, target_id: int, branch: str, before: Optional[JSONObject]
) -> JSONObject:
    """Return the confirmed snapshot from the plan, or build one from live state.

    :param plan: Confirmed action plan.
    :param target_id: Verified numeric GitLab project ID.
    :param branch: Target branch name.
    :param before: Observed rule prior to mutation.
    :returns: Snapshot object matching the schema's ``branch_protection`` field.
    """
    if plan.branch_protection_snapshot is not None:
        return copy_json_object(plan.branch_protection_snapshot)
    return {
        "project_id": target_id,
        "branch": branch,
        "before": before,
        "desired": copy_json_object(plan.body) if plan.operation == "protect" else None,
    }


def _attempt_restore(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    target_id: int,
    branch: str,
    restore_body: JSONObject,
) -> tuple[bool, Optional[JSONObject]]:
    """Restore the prior rule after a failed replacement ``POST``.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param target_id: Verified numeric GitLab project ID.
    :param branch: Target branch name.
    :param restore_body: Reconstructed ``POST`` payload of the prior ``before`` rule.
    :returns: Tuple of ``(restored_verified, observed_rule)``.
    """
    try:
        api.post_json(session, _endpoint(target_id), restore_body)
    except GitLabAPIError:
        pass
    try:
        observed = read_branch_protection(api, session, target_id, branch)
    except (ActionError, GitLabAPIError):
        return False, None
    return observed is not None and rules_match(observed, restore_body), observed


class ReadBranchProtection(GitLabOperation):
    """Read one protected branch or list all protected branches without mutating."""

    def run(self) -> JSONObject:
        """Read live protected-branch state from GitLab.

        :returns: Normalized records and verified read-back envelope.
        :raises ActionError: If the operation is not ``get`` or ``list`` or response
            data fails validation.
        :raises GitLabAPIError: If the GitLab API request fails.
        """  # noqa: DOC503 - read_branch_protection and list_branch_protections propagate GitLabAPIError.
        service = self.gitlab
        plan = self.plan
        if plan.operation == "get":
            branch = _required_text(plan.body.get("name"), "branch")
            rule = read_branch_protection(
                service.api, service.session, service.target_id, branch
            )
            records = [rule] if rule is not None else []
            return {
                "records": records,
                "readback": {
                    "verified": True,
                    "project_id": service.target_id,
                    "branch": branch,
                    "protected": rule is not None,
                    "rule": rule,
                    "count": len(records),
                },
            }
        if plan.operation == "list":
            rules = list_branch_protections(
                service.api, service.session, service.target_id
            )
            return {
                "records": rules,
                "readback": {
                    "verified": True,
                    "project_id": service.target_id,
                    "count": len(rules),
                },
            }
        raise ActionError("unsupported_branch_protection_read_operation")


def _has_unspecified_protected_settings(
    before: JSONObject, desired: JSONObject
) -> bool:
    """Detect stricter existing policy fields that a replace would silently reset.

    :param before: Normalized live rule prior to replacement.
    :param desired: Confirmed replacement payload prepared from CLI inputs.
    :returns: ``True`` if replacing via ``DELETE`` + ``POST`` without explicit
        flags would silently drop ``code_owner_approval_required=True`` or a
        non-default ``unprotect_access_level``.
    """
    if (
        "code_owner_approval_required" not in desired
        and before.get("code_owner_approval_required") is True
    ):
        return True
    if "unprotect_access_level" not in desired:
        unprotect_entries = before.get("unprotect_access_levels")
        if isinstance(unprotect_entries, Sequence) and unprotect_entries:
            level = _simple_access_level(unprotect_entries)
            if level is None or level != int(GitLabAccessLevel.MAINTAINER):
                return True
    return False


def _rollback_record(
    target_id: int,
    branch: str,
    snap: JSONObject,
    restored: bool,
    observed_after: Optional[JSONObject],
    reason: str,
) -> JSONObject:
    """Build the structured rollback ``PARTIAL``/``UNVERIFIED`` operation record.

    :param target_id: Verified numeric GitLab project ID.
    :param branch: Branch name or wildcard being replaced.
    :param snap: Confirmed before/desired snapshot.
    :param restored: Whether rollback restored and verified the prior rule.
    :param observed_after: Live rule observed after the rollback attempt.
    :param reason: Classified error reason for the failed replacement write.
    :returns: Structured operation record with cleanup restoration evidence.
    """
    return {
        "action": "UNVERIFIED",
        "verified": False,
        "mutated": True,
        "branch": branch,
        "protected": observed_after is not None,
        "observed": observed_after,
        "branch_protection": snap,
        "errors": [{"project_id": target_id, "reason": reason}],
        "cleanup": {
            "status": PASS if restored else BLOCKED,
            "restored": restored,
            "reason": (
                "prior_rule_restored" if restored else "prior_rule_restore_failed"
            ),
        },
    }


class ProtectBranch(GitLabOperation):
    """Apply confirmed GitLab branch protection with independent GET read-back."""

    def run(self) -> JSONObject:
        """Create or replace a protected-branch rule and independently read it back.

        :returns: Verified ``APPLIED``/``NO_OP`` record or explicit ``PARTIAL``/
            ``UNVERIFIED`` record with rollback/cleanup evidence.
        :raises ActionError: If existing complex or stricter unspecified rules
            would be lost or inputs are invalid.
        :raises GitLabAPIError: If preflight or terminal non-rollback provider calls fail.
        :raises OSError: If accessing the shared local create guard fails.
        """  # noqa: DOC503 - provider, validation, and guard calls propagate failures.
        service = self.gitlab
        plan = self.plan
        target_id = service.target_id
        branch = _required_text(plan.body.get("name"), "branch")
        desired = copy_json_object(plan.body)
        with create_guard(
            plan.origin, plan.target_kind, target_id, _GUARD_KIND, branch
        ) as guard:
            before = read_branch_protection(
                service.api, service.session, target_id, branch
            )
            snap = _snapshot_for_record(plan, target_id, branch, before)
            if before is not None and rules_match(before, desired):
                guard.clear()
                return {
                    "action": NO_OP,
                    "verified": True,
                    "mutated": False,
                    "branch": branch,
                    "protected": True,
                    "observed": before,
                    "branch_protection": snap,
                    "cleanup": {"status": "NOT_APPLICABLE"},
                }
            if before is None:
                guard.reconcile_absent()
                return self._create_new(
                    service.api,
                    service.session,
                    guard,
                    target_id,
                    branch,
                    desired,
                    snap,
                )
            guard.require_ready()
            if has_complex_rules(before):
                raise ActionError("branch_protection_complex_rules_present")
            if _has_unspecified_protected_settings(before, desired):
                raise ActionError("branch_protection_replace_requires_explicit_policy")
            return self._replace_existing(
                service.api,
                service.session,
                guard,
                target_id,
                branch,
                before,
                desired,
                snap,
            )

    @staticmethod
    def _verify_protect_readback(
        api: GlabAPIClient,
        session: BoundGitLabSession,
        guard: CreateGuard,
        target_id: int,
        branch: str,
        desired: JSONObject,
        snap: JSONObject,
        *,
        reconciled: bool,
    ) -> JSONObject:
        """Read back the live rule independently after ``POST`` and verify match.

        :param api: Bound exact-host GitLab API transport.
        :param session: Access-verified GitLab session.
        :param guard: Active local create guard.
        :param target_id: Verified numeric GitLab project ID.
        :param branch: Branch name or wildcard being protected.
        :param desired: Confirmed protection payload.
        :param snap: Confirmed before/desired snapshot.
        :param reconciled: Whether an uncertain write preceded read-back.
        :returns: Verified ``APPLIED`` record or explicit unverified-write record.
        """
        try:
            observed = read_branch_protection(api, session, target_id, branch)
            verified = observed is not None and rules_match(observed, desired)
        except (ActionError, GitLabAPIError):
            observed = None
            verified = False
        if not verified or observed is None:
            return unverified_write(
                target_id,
                {
                    "branch": branch,
                    "protected": observed is not None,
                    "observed": observed,
                    "branch_protection": snap,
                },
                "branch_protection_readback_unverified",
            )
        guard.clear()
        result: dict[str, JSONValue] = {
            "action": APPLIED,
            "verified": True,
            "mutated": True,
            "branch": branch,
            "protected": True,
            "observed": observed,
            "branch_protection": snap,
            "cleanup": {"status": "NOT_APPLICABLE"},
        }
        if reconciled:
            result["reconciled"] = True
        return result

    @staticmethod
    def _create_new(
        api: GlabAPIClient,
        session: BoundGitLabSession,
        guard: CreateGuard,
        target_id: int,
        branch: str,
        desired: JSONObject,
        snap: JSONObject,
    ) -> JSONObject:
        """Create a new protected-branch rule and verify via independent ``GET``.

        :param api: Bound exact-host GitLab API transport.
        :param session: Access-verified GitLab session.
        :param guard: Active local create guard.
        :param target_id: Verified numeric GitLab project ID.
        :param branch: Branch name or wildcard to protect.
        :param desired: Confirmed protection payload.
        :param snap: Confirmed before/desired snapshot.
        :returns: Verified ``APPLIED`` record or explicit unverified-write record.
        :raises GitLabAPIError: On terminal non-uncertain ``POST`` failure.
        """
        guard.mark_pending()
        reconciled = False
        try:
            api.post_json(session, _endpoint(target_id), desired)
        except GitLabAPIError as exc:
            if not uncertain_write(exc):
                guard.clear()
                raise
            reconciled = True
        return ProtectBranch._verify_protect_readback(
            api,
            session,
            guard,
            target_id,
            branch,
            desired,
            snap,
            reconciled=reconciled,
        )

    @staticmethod
    def _replace_existing(
        api: GlabAPIClient,
        session: BoundGitLabSession,
        guard: CreateGuard,
        target_id: int,
        branch: str,
        before: JSONObject,
        desired: JSONObject,
        snap: JSONObject,
    ) -> JSONObject:
        """Replace a simple existing rule via ``DELETE`` + ``POST`` with rollback.

        :param api: Bound exact-host GitLab API transport.
        :param session: Access-verified GitLab session.
        :param guard: Active local create guard.
        :param target_id: Verified numeric GitLab project ID.
        :param branch: Branch name or wildcard to update.
        :param before: Verified simple live rule prior to replacement.
        :param desired: Confirmed replacement payload.
        :param snap: Confirmed before/desired snapshot.
        :returns: Verified ``APPLIED`` record, rollback ``PARTIAL`` record, or
            explicit unverified-write record.
        :raises ActionError: If ``before`` cannot be reconstructed for rollback.
        :raises GitLabAPIError: On terminal ``DELETE`` failure before removal.
        """
        restore_body = _restore_body_from_rule(before)
        guard.mark_pending()
        reconciled = False
        try:
            api.delete_json(session, _endpoint(target_id, branch))
        except GitLabAPIError as exc:
            if not uncertain_write(exc):
                guard.clear()
                raise
            reconciled = True
        uncertain_post_reason: Optional[str] = None
        try:
            api.post_json(session, _endpoint(target_id), desired)
        except GitLabAPIError as exc:
            if not uncertain_write(exc):
                restored, observed_after = _attempt_restore(
                    api, session, target_id, branch, restore_body
                )
                if restored:
                    guard.clear()
                return _rollback_record(
                    target_id,
                    branch,
                    snap,
                    restored,
                    observed_after,
                    f"branch_protection_replace_failed:{exc.reason}",
                )
            reconciled = True
            uncertain_post_reason = exc.reason
        if uncertain_post_reason is not None:
            try:
                observed = read_branch_protection(api, session, target_id, branch)
            except (ActionError, GitLabAPIError):
                return unverified_write(
                    target_id,
                    {
                        "branch": branch,
                        "protected": False,
                        "observed": None,
                        "branch_protection": snap,
                    },
                    "branch_protection_readback_unverified",
                )
            if observed is None:
                restored, observed_after = _attempt_restore(
                    api, session, target_id, branch, restore_body
                )
                if restored:
                    guard.clear()
                return _rollback_record(
                    target_id,
                    branch,
                    snap,
                    restored,
                    observed_after,
                    f"branch_protection_replace_failed:{uncertain_post_reason}",
                )
            if rules_match(observed, desired):
                guard.clear()
                return {
                    "action": APPLIED,
                    "verified": True,
                    "mutated": True,
                    "branch": branch,
                    "protected": True,
                    "observed": observed,
                    "branch_protection": snap,
                    "cleanup": {"status": "NOT_APPLICABLE"},
                    "reconciled": True,
                }
            return unverified_write(
                target_id,
                {
                    "branch": branch,
                    "protected": True,
                    "observed": observed,
                    "branch_protection": snap,
                },
                "branch_protection_readback_unverified",
            )
        return ProtectBranch._verify_protect_readback(
            api,
            session,
            guard,
            target_id,
            branch,
            desired,
            snap,
            reconciled=reconciled,
        )


class UnprotectBranch(GitLabOperation):
    """Remove confirmed GitLab branch protection with independent 404 read-back."""

    def run(self) -> JSONObject:
        """Delete a protected-branch rule and independently verify absence.

        :returns: Verified ``APPLIED``/``NO_OP`` record or explicit unverified-write record.
        :raises ActionError: If the branch name is missing or read-back is malformed.
        :raises GitLabAPIError: On terminal non-404 provider failure.
        :raises OSError: If accessing the shared local create guard fails.
        """  # noqa: DOC503 - provider, validation, and guard calls propagate failures.
        service = self.gitlab
        plan = self.plan
        target_id = service.target_id
        branch = _required_text(plan.body.get("name"), "branch")
        with create_guard(
            plan.origin, plan.target_kind, target_id, _GUARD_KIND, branch
        ) as guard:
            before = read_branch_protection(
                service.api, service.session, target_id, branch
            )
            snap = _snapshot_for_record(plan, target_id, branch, before)
            if before is None:
                guard.clear()
                return {
                    "action": NO_OP,
                    "verified": True,
                    "mutated": False,
                    "branch": branch,
                    "protected": False,
                    "observed": None,
                    "branch_protection": snap,
                    "cleanup": {"status": "NOT_APPLICABLE"},
                }
            guard.require_ready()
            guard.mark_pending()
            reconciled = False
            try:
                service.api.delete_json(service.session, _endpoint(target_id, branch))
            except GitLabAPIError as exc:
                if exc.reason == "provider_404" or uncertain_write(exc):
                    reconciled = True
                else:
                    guard.clear()
                    raise
            try:
                observed = read_branch_protection(
                    service.api, service.session, target_id, branch
                )
                verified = observed is None
            except (ActionError, GitLabAPIError):
                observed = None
                verified = False
            if not verified:
                return unverified_write(
                    target_id,
                    {
                        "branch": branch,
                        "protected": observed is not None,
                        "observed": observed,
                        "branch_protection": snap,
                    },
                    "branch_protection_unprotect_readback_unverified",
                )
            guard.clear()
            result: dict[str, JSONValue] = {
                "action": APPLIED,
                "verified": True,
                "mutated": True,
                "branch": branch,
                "protected": False,
                "observed": None,
                "branch_protection": snap,
                "cleanup": {"status": "NOT_APPLICABLE"},
            }
            if reconciled:
                result["reconciled"] = True
            return result


_CALLBACK_BY_OPERATION: Final[Mapping[str, type[GitLabOperation]]] = MappingProxyType(
    {
        "get": ReadBranchProtection,
        "list": ReadBranchProtection,
        "protect": ProtectBranch,
        "unprotect": UnprotectBranch,
    }
)


def apply(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    plan: ActionPlan,
    target_id: int,
) -> JSONObject:
    """Execute one branch-protection verb through the shared callback lifecycle.

    Allows callers and combo chains to run any branch-protection operation via
    ``apply_plan`` or directly through the same ``GitLabOperation`` callbacks
    used by ``WorkflowExecutor``.

    :param api: Existing authenticated GitLab API adapter.
    :param session: Bound GitLab host and credential session.
    :param plan: Prepared read or confirmed mutating branch-protection plan.
    :param target_id: Access-verified numeric GitLab project ID.
    :returns: Operation record with verified read-back evidence.
    :raises ActionError: If the operation or response shape is invalid.
    :raises GitLabAPIError: If a provider request fails.
    :raises OSError: If accessing the shared local create guard fails.
    :raises BaseException: If callback execution or cleanup fails.
    """  # noqa: DOC503 - callback.execute propagates operation and lifecycle failures.
    callback_type = _CALLBACK_BY_OPERATION.get(plan.operation)
    if callback_type is None:
        raise ActionError("unsupported_branch_protection_action")
    return callback_type(action=plan).execute(api, session, target_id)
