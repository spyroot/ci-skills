"""Inspect and update GitLab project CI/CD variables with live read-back.

Why this module exists:
    GitLab CI workflows frequently rotate or update project CI/CD variables
    (for example ``KUBECONFIG_B64``, registry pins, or release tokens).
    Raw ``glab api`` calls risk printing masked secrets, accidentally mutating
    or clearing ``variable_type``/``protected``/``masked``/``raw``/
    ``environment_scope`` attributes, or writing to the wrong scope when
    multiple variables share one key.

What this module solves:
    * Reads one project variable (``get``) or lists all project variables
      (``list``) through the bound exact-host GitLab session and indexed token,
      redacting masked/hidden values (``value: null``) while exposing
      ``value_sha256``.
    * Plans and applies value-only updates to an **existing** variable
      (``update``) using a live before/desired snapshot bound into
      ``plan_digest``, returning ``NO_OP`` when the live value already matches.
    * Preserves ``variable_type``, ``protected``, ``masked``, ``raw``,
      ``environment_scope``, and ``description`` on every ``PUT``, fails closed
      on missing variables, concurrent drift, or ambiguous environment scopes,
      and verifies every write with an independent ``GET`` read-back.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
from argparse import Namespace
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType
from typing import Final, Optional
from urllib.parse import quote, urlencode

from lib.python.core.gitlab.gitlab_action import GitLabOperation
from lib.python.core.gitlab.gitlab_actions import (
    ACTION_FILE_MAX_BYTES,
    ActionError,
    ActionPlan,
    PreparedOperation,
    _object,
    _pages,
    _required_text,
)
from lib.python.core.gitlab.gitlab_api import (
    GitLabAPIError,
    GlabAPIClient,
    uncertain_write,
    variable_update_guard,
)
from lib.python.core.gitlab.gitlab_session import BoundGitLabSession
from lib.python.core.gitlab.variable_options import (
    VALID_VARIABLE_TYPES,
    VARIABLE_KEY_PATTERN,
    VARIABLE_MUTATING_OPERATIONS,
    VARIABLE_OPERATIONS,
    VARIABLE_READ_OPERATIONS,
    VariableOperation,
)
from lib.python.core.json_types import JSONObject, JSONValue, copy_json_object
from lib.python.sys.status import (
    APPLIED,
    CLEANUP_NOT_APPLICABLE,
    CLEANUP_NOT_PERFORMED,
    NO_OP,
    UNVERIFIED,
)

_HIDDEN_UNREADABLE_SHA256: Final[str] = hashlib.sha256(
    b"gitlab:variable:hidden:unreadable"
).hexdigest()

__all__ = [
    "VALID_VARIABLE_TYPES",
    "VARIABLE_KEY_PATTERN",
    "VARIABLE_MUTATING_OPERATIONS",
    "VARIABLE_OPERATIONS",
    "VARIABLE_READ_OPERATIONS",
    "ReadProjectVariable",
    "UpdateProjectVariable",
    "VariableOperation",
    "apply",
    "list_variables",
    "normalize_variable",
    "prepare",
    "read_variable",
    "resolve_value",
    "sha256_text",
    "snapshot",
    "validate_key",
    "variables_match",
]


def sha256_text(text: str) -> str:
    """Return the lowercase hex SHA-256 digest of a UTF-8 variable value.

    :param text: Exact UTF-8 variable content.
    :returns: 64-character lowercase hexadecimal SHA-256 digest.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_key(value: object) -> str:
    """Validate a GitLab CI/CD variable key name.

    :param value: Candidate variable key supplied by CLI or provider response.
    :returns: Trimmed valid variable key matching ``^[A-Za-z_][A-Za-z0-9_]*$``.
    :raises ActionError: If the key is missing, non-string, blank, or invalid.
    """
    key = _required_text(value, "key")
    if not VARIABLE_KEY_PATTERN.fullmatch(key):
        raise ActionError("key_invalid")
    return key


def _optional_scope(value: object) -> Optional[str]:
    """Validate an optional GitLab ``environment_scope`` selector.

    :param value: Optional scope string supplied by the caller.
    :returns: Trimmed non-empty scope string, or ``None`` if omitted.
    :raises ActionError: If supplied as non-string or blank whitespace.
    """
    if value is None:
        return None
    return _required_text(value, "environment_scope")


def _raw_utf8_file_text(value: str, name: str) -> str:
    """Read UTF-8 variable content verbatim without universal-newline translation.

    :param value: File path supplied via ``--value-file``.
    :param name: Field name included in bounded-file diagnostics.
    :returns: Exact decoded UTF-8 text preserving CRLF and CR bytes.
    :raises ActionError: If the file exceeds ``ACTION_FILE_MAX_BYTES``, is
        unreadable, or is not valid UTF-8.
    """
    path = Path(value).expanduser()
    try:
        if path.stat().st_size > ACTION_FILE_MAX_BYTES:
            raise ActionError(f"{name}_too_large")
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ActionError(f"{name}_unreadable") from exc


def resolve_value(args: Namespace, *, inline_value: Optional[object] = None) -> str:
    """Resolve the exact update value from ``--value`` or ``--value-file``.

    :param args: Parsed CLI arguments for ``gitlab_variable.py update``.
    :param inline_value: Optional pre-extracted inline ``--value`` captured
        before scrubbing ``args.value`` from the shared ``Namespace``.
    :returns: Exact UTF-8 variable value preserving original line endings.
    :raises ActionError: If both or neither value source was provided, or if
        ``--value-file`` cannot be read within the size limit.
    """  # noqa: DOC503 - _raw_utf8_file_text propagates ActionError for unreadable/oversized files.
    inline = inline_value if inline_value is not None else getattr(args, "value", None)
    value_file = getattr(args, "value_file", None)
    if inline is not None and value_file is not None:
        raise ActionError("value_and_value_file_are_mutually_exclusive")
    if inline is None and value_file is None:
        raise ActionError("value_or_value_file_required")
    if value_file is not None:
        if not isinstance(value_file, str):
            raise ActionError("value_file_unreadable")
        return _raw_utf8_file_text(value_file, "value_file")
    if not isinstance(inline, str):
        raise ActionError("value_invalid")
    return inline


def _reject_unexpected_options(args: Namespace, operation: str) -> None:
    """Reject verb-incompatible options before planning or provider access.

    :param args: Parsed command arguments.
    :param operation: Selected variable verb (``get`` or ``list``).
    :raises ActionError: If any disallowed option was supplied for the verb.
    """
    if getattr(args, "value", None) is not None or (
        getattr(args, "value_file", None) is not None
    ):
        raise ActionError(f"{operation}_rejects_value_options")
    if operation == VariableOperation.LIST:
        if getattr(args, "key", None) is not None:
            raise ActionError("list_rejects_key")
        if getattr(args, "environment_scope", None) is not None:
            raise ActionError("list_rejects_environment_scope")


def prepare(
    args: Namespace, *, resolved_value: Optional[str] = None
) -> PreparedOperation:
    """Validate variable inputs and build a secret-free immutable plan payload.

    Raw update values are never placed into ``PreparedOperation.body``; only the
    key, optional environment scope, and ``value_sha256`` are bound into the
    plan body so masked secrets cannot leak through offline plans or digests.

    :param args: Parsed verb, key, optional scope, and optional value inputs.
    :param resolved_value: Pre-read update value supplied by the workflow to
        avoid reading ``--value-file`` twice.
    :returns: Prepared operation payload bound into ``plan_digest``.
    :raises ActionError: If the verb, key, scope, or value inputs are invalid.
    """  # noqa: DOC503 - validators propagate ActionError.
    action = getattr(args, "action", None)
    if action not in VARIABLE_OPERATIONS:
        raise ActionError("unsupported_variable_action")
    if action == VariableOperation.LIST:
        _reject_unexpected_options(args, action)
        return PreparedOperation({})
    key = validate_key(getattr(args, "key", None))
    scope = _optional_scope(getattr(args, "environment_scope", None))
    if action == VariableOperation.GET:
        _reject_unexpected_options(args, action)
        body: dict[str, JSONValue] = {"key": key}
        if scope is not None:
            body["environment_scope"] = scope
        return PreparedOperation(body, resource_id=key)
    value = resolved_value if resolved_value is not None else resolve_value(args)
    body = {
        "key": key,
        "value_sha256": sha256_text(value),
    }
    if scope is not None:
        body["environment_scope"] = scope
    return PreparedOperation(body, resource_id=key)


def _require_bool(value: object, field: str) -> bool:
    """Require an explicit boolean attribute from a GitLab variable payload.

    :param value: Candidate boolean field.
    :param field: Field name included in an invalid-shape error reason.
    :returns: Validated boolean value.
    :raises ActionError: If the field is not a boolean.
    """
    if not isinstance(value, bool):
        raise ActionError(f"variable_{field}_invalid")
    return value


def normalize_variable(raw: object, *, allow_hidden_null: bool = True) -> JSONObject:
    """Validate and sanitize one native GitLab project CI/CD variable object.

    Masked and hidden variable values are always replaced with ``None`` while
    retaining ``value_sha256`` for comparison and read-back proof.

    :param raw: Decoded JSON object returned by GitLab's project variables API.
    :param allow_hidden_null: When ``False``, fail closed if GitLab marks the
        variable ``hidden=true`` and omits its value (preventing read-back proof).
    :returns: Schema-valid sanitized variable mapping.
    :raises ActionError: If required fields are missing, malformed, or hidden
        when read-back verification is required.
    """  # noqa: DOC503 - field validators propagate ActionError.
    item = _object(
        raw,
        "variable",
        "key",
        "variable_type",
        "protected",
        "masked",
        "environment_scope",
    )
    key = validate_key(item["key"])
    variable_type = item["variable_type"]
    if not isinstance(variable_type, str) or variable_type not in VALID_VARIABLE_TYPES:
        raise ActionError("variable_type_invalid")
    protected = _require_bool(item["protected"], "protected")
    masked = _require_bool(item["masked"], "masked")
    raw_flag = _require_bool(item.get("raw", False), "raw")
    hidden = _require_bool(item.get("hidden", False), "hidden")
    scope = _required_text(item["environment_scope"], "variable_environment_scope")
    effective_masked = masked or hidden
    raw_value = item.get("value")
    if isinstance(raw_value, str):
        digest = sha256_text(raw_value)
        public_value: Optional[str] = None if effective_masked else raw_value
    elif hidden and raw_value is None:
        if not allow_hidden_null:
            raise ActionError("variable_hidden_cannot_verify_readback")
        digest = _HIDDEN_UNREADABLE_SHA256
        public_value = None
    else:
        raise ActionError("variable_value_invalid")
    normalized: MutableMapping[str, JSONValue] = {
        "key": key,
        "variable_type": variable_type,
        "protected": protected,
        "masked": effective_masked,
        "raw": raw_flag,
        "environment_scope": scope,
        "value_sha256": digest,
        "value": public_value,
    }
    if "description" in item:
        description = item["description"]
        if description is not None and not isinstance(description, str):
            raise ActionError("variable_description_invalid")
        normalized["description"] = description
    return dict(normalized)


def _endpoint(
    project_id: int,
    key: Optional[str] = None,
    environment_scope: Optional[str] = None,
) -> str:
    """Build the relative GitLab REST endpoint for project CI/CD variables.

    :param project_id: Verified numeric GitLab project ID.
    :param key: Optional variable key to address directly.
    :param environment_scope: Optional exact ``filter[environment_scope]`` value.
    :returns: Validated relative API path under ``projects/<id>/variables``.
    """
    base = f"projects/{project_id}/variables"
    if key is None:
        return base
    path = f"{base}/{quote(key, safe='')}"
    if environment_scope is None:
        return path
    query = urlencode({"filter[environment_scope]": environment_scope})
    return f"{path}?{query}"


def read_variable(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    project_id: int,
    key: str,
    environment_scope: Optional[str] = None,
    *,
    allow_hidden_null: bool = True,
) -> Optional[JSONObject]:
    """Read one exact project CI/CD variable from GitLab without guessing absence.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param project_id: Verified numeric GitLab project ID.
    :param key: Exact variable key name.
    :param environment_scope: Optional exact environment scope filter.
    :param allow_hidden_null: Whether to permit hidden variables with null API
        values (allowed for read-only inspection, refused for verified updates).
    :returns: Normalized sanitized variable, or ``None`` only on provider HTTP 404.
    :raises ActionError: If multiple environment scopes match without a scope
        filter (HTTP 409), or if response identity or fields are malformed.
    :raises GitLabAPIError: If any non-404/non-ambiguous provider error occurs.
    """
    try:
        payload = api.get_json(session, _endpoint(project_id, key, environment_scope))
    except GitLabAPIError as exc:
        if exc.reason == "provider_404":
            return None
        if exc.reason == "provider_409" and environment_scope is None:
            raise ActionError("variable_environment_scope_ambiguous") from None
        raise
    variable = normalize_variable(payload, allow_hidden_null=allow_hidden_null)
    if variable["key"] != key:
        raise ActionError("variable_identity_mismatch")
    if (
        environment_scope is not None
        and variable["environment_scope"] != environment_scope
    ):
        raise ActionError("variable_identity_mismatch")
    return variable


def list_variables(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    project_id: int,
) -> list[JSONObject]:
    """List project CI/CD variables across bounded pages with masked redaction.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param project_id: Verified numeric GitLab project ID.
    :returns: Ordered list of normalized sanitized variables.
    :raises ActionError: If pagination exceeds the safety cap or an entry is malformed.
    :raises GitLabAPIError: If a provider page request fails.
    """  # noqa: DOC502 - _pages and normalize_variable propagate ActionError and GitLabAPIError.
    return [
        normalize_variable(item) for item in _pages(api, session, _endpoint(project_id))
    ]


def _desired_from_before(
    before: JSONObject,
    desired_sha256: str,
    desired_value: Optional[str],
) -> JSONObject:
    """Build the desired sanitized variable preserving every non-value attribute.

    :param before: Normalized live variable prior to update.
    :param desired_sha256: Confirmed SHA-256 hex digest of the new value.
    :param desired_value: Plaintext new value, verified against ``desired_sha256``
        when provided; discarded whenever ``before["masked"]`` is ``True``.
    :returns: Schema-valid desired variable snapshot preserving all attributes.
    :raises ActionError: If ``desired_value`` is supplied and does not match
        ``desired_sha256``.
    """
    if desired_value is not None and sha256_text(desired_value) != desired_sha256:
        raise ActionError("variable_value_digest_mismatch")
    masked = before["masked"] is True
    desired = copy_json_object(before)
    desired["value_sha256"] = desired_sha256
    desired["value"] = None if masked else desired_value
    return desired


def variables_match(observed: JSONObject, desired: JSONObject) -> bool:
    """Check whether an observed variable matches desired value and all attributes.

    :param observed: Normalized variable returned by independent GitLab ``GET``.
    :param desired: Expected variable snapshot from the confirmed plan.
    :returns: ``True`` only when key, scope, value SHA-256, public value, and
        all preserved attributes (type, protected, masked, raw, description) match.
    """
    fields = (
        "key",
        "variable_type",
        "protected",
        "masked",
        "raw",
        "environment_scope",
        "value_sha256",
        "value",
    )
    if any(observed.get(field) != desired.get(field) for field in fields):
        return False
    return not (
        "description" in desired
        and observed.get("description") != desired.get("description")
    )


def snapshot(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    plan: ActionPlan,
    target_id: int,
    *,
    desired_value: Optional[str] = None,
) -> JSONObject:
    """Capture live before/desired state for an existing variable update plan.

    Fails closed with ``variable_not_found`` if the target variable does not
    exist and never emits plaintext values when ``before["masked"]`` is ``True``.

    :param api: Bound exact-host GitLab API transport.
    :param session: Access-verified GitLab session.
    :param plan: Prepared ``update`` action plan.
    :param target_id: Verified numeric GitLab project ID.
    :param desired_value: Optional plaintext new value used only when the target
        variable is unmasked (and verified against ``plan.body["value_sha256"]``).
    :returns: Snapshot object matching ``$defs/snapshot`` in the result schema.
    :raises ActionError: If the variable does not exist, is hidden, is ambiguous
        across scopes, or has an invalid key/digest.
    :raises GitLabAPIError: If the live preflight read fails.
    """  # noqa: DOC503 - read_variable and validators propagate domain and API errors.
    key = validate_key(plan.body.get("key"))
    requested_scope = _optional_scope(plan.body.get("environment_scope"))
    desired_sha256 = _required_text(plan.body.get("value_sha256"), "value_sha256")
    before = read_variable(
        api,
        session,
        target_id,
        key,
        requested_scope,
        allow_hidden_null=False,
    )
    if before is None:
        raise ActionError("variable_not_found")
    resolved_scope = _required_text(
        before.get("environment_scope"), "variable_environment_scope"
    )
    desired = _desired_from_before(before, desired_sha256, desired_value)
    return {
        "project_id": target_id,
        "key": key,
        "environment_scope": resolved_scope,
        "before": before,
        "desired": desired,
    }


def _snapshot_for_record(
    plan: ActionPlan,
    target_id: int,
    key: str,
    before: JSONObject,
    desired: JSONObject,
) -> JSONObject:
    """Return the confirmed snapshot from the plan, or build one from live state.

    :param plan: Confirmed action plan.
    :param target_id: Verified numeric GitLab project ID.
    :param key: Target variable key.
    :param before: Observed variable prior to mutation.
    :param desired: Expected variable after mutation.
    :returns: Snapshot object matching the schema's ``variable`` field.
    """
    if plan.variable_snapshot is not None:
        return copy_json_object(plan.variable_snapshot)
    return {
        "project_id": target_id,
        "key": key,
        "environment_scope": str(before["environment_scope"]),
        "before": before,
        "desired": desired,
    }


def _put_body_preserving_attributes(before: JSONObject, new_value: str) -> JSONObject:
    """Build a GitLab ``PUT`` payload updating only ``value`` while preserving flags.

    :param before: Normalized live variable observed before writing.
    :param new_value: Verified new UTF-8 variable value.
    :returns: Native GitLab REST payload keeping all existing variable attributes.
    """
    body: MutableMapping[str, JSONValue] = {
        "value": new_value,
        "variable_type": before["variable_type"],
        "protected": before["protected"],
        "masked": before["masked"],
        "raw": before["raw"],
        "environment_scope": before["environment_scope"],
    }
    description = before.get("description")
    if isinstance(description, str):
        body["description"] = description
    return dict(body)


def _unverified_record(
    target_id: int,
    key: str,
    scope: str,
    observed: Optional[JSONObject],
    snap: JSONObject,
    reason: str,
    *,
    mutated: Optional[bool],
) -> JSONObject:
    """Build a schema-valid ``UNVERIFIED`` mutation record when read-back fails.

    :param target_id: Verified numeric GitLab project ID.
    :param key: Target variable key.
    :param scope: Target variable environment scope.
    :param observed: Live variable read back after write, or ``None``.
    :param snap: Confirmed before/desired snapshot.
    :param reason: Classified failure reason without any secret values.
    :param mutated: Observed mutation state (``True``, ``False``, or ``None`` if unknown).
    :returns: Structured ``UNVERIFIED`` record conforming to ``$defs/mutation_record``.
    """
    return {
        "action": UNVERIFIED,
        "verified": False,
        "mutated": mutated,
        "key": key,
        "environment_scope": scope,
        "observed": observed,
        "variable": snap,
        "errors": [{"project_id": target_id, "reason": reason}],
        "cleanup": {
            "status": CLEANUP_NOT_PERFORMED,
            "reason": "post_write_readback_unverified",
        },
    }


class ReadProjectVariable(GitLabOperation):
    """Read one project CI/CD variable or list all variables without mutating."""

    def run(self) -> JSONObject:
        """Read live project CI/CD variable metadata from GitLab.

        :returns: Sanitized variable records and verified read-back envelope.
        :raises ActionError: If the operation is not ``get`` or ``list``, if
            scope is ambiguous, or if provider data fails validation.
        :raises GitLabAPIError: If the GitLab API request fails.
        """  # noqa: DOC503 - read_variable and list_variables propagate errors.
        service = self.gitlab
        plan = self.plan
        if plan.operation == VariableOperation.GET:
            key = validate_key(plan.body.get("key"))
            requested_scope = _optional_scope(plan.body.get("environment_scope"))
            variable = read_variable(
                service.api,
                service.session,
                service.target_id,
                key,
                requested_scope,
            )
            records = [variable] if variable is not None else []
            readback: MutableMapping[str, JSONValue] = {
                "verified": True,
                "project_id": service.target_id,
                "key": key,
                "present": variable is not None,
                "variable": variable,
                "count": len(records),
            }
            if variable is not None:
                readback["environment_scope"] = str(variable["environment_scope"])
            elif requested_scope is not None:
                readback["environment_scope"] = requested_scope
            return {
                "records": records,
                "readback": dict(readback),
            }
        if plan.operation == VariableOperation.LIST:
            variables = list_variables(service.api, service.session, service.target_id)
            return {
                "records": variables,
                "readback": {
                    "verified": True,
                    "project_id": service.target_id,
                    "count": len(variables),
                },
            }
        raise ActionError("unsupported_variable_read_operation")


class UpdateProjectVariable(GitLabOperation):
    """Update an existing GitLab project CI/CD variable with independent read-back."""

    def __init__(self, action: ActionPlan, *, value: Optional[str] = None):
        """Retain the confirmed plan and optional private plaintext update value.

        :param action: Confirmed ``update`` action plan.
        :param value: Optional private plaintext value for direct library callers;
            workflow executions supply it via ``state.variable_value``.
        """
        super().__init__(action=action)
        self._value = value

    def _resolve_private_value(self, desired_sha256: str, before: JSONObject) -> str:
        """Retrieve and digest-verify the private plaintext value before ``PUT``.

        :param desired_sha256: Confirmed SHA-256 hex digest bound in the plan.
        :param before: Normalized live variable observed before writing.
        :returns: Verified plaintext value matching ``desired_sha256``.
        :raises ActionError: If the private value is unavailable or mismatched.
        """
        candidate: Optional[str] = self._value
        if candidate is None:
            candidate = self.state.variable_value
        if (
            candidate is None
            and before["masked"] is False
            and self.plan.variable_snapshot is not None
        ):
            snap_desired = self.plan.variable_snapshot.get("desired")
            if isinstance(snap_desired, Mapping) and isinstance(
                snap_desired.get("value"), str
            ):
                candidate = snap_desired["value"]
        if candidate is None:
            raise ActionError("variable_value_required")
        if sha256_text(candidate) != desired_sha256:
            raise ActionError("variable_value_digest_mismatch")
        return candidate

    def run(self) -> JSONObject:
        """Update an existing project variable's value and independently read it back.

        :returns: Verified ``APPLIED``/``NO_OP`` record or explicit ``UNVERIFIED``
            partial record when post-write read-back fails or drifts.
        :raises ActionError: If the variable does not exist, drifted since the
            confirmed snapshot, is hidden, is ambiguous, or has a mismatched digest.
        :raises GitLabAPIError: On terminal non-uncertain provider failures.
        :raises OSError: If accessing the shared local update guard fails.
        """  # noqa: DOC503 - provider, validation, and guard calls propagate failures.
        service = self.gitlab
        plan = self.plan
        target_id = service.target_id
        key = validate_key(plan.body.get("key"))
        requested_scope = _optional_scope(plan.body.get("environment_scope"))
        desired_sha256 = _required_text(plan.body.get("value_sha256"), "value_sha256")
        if requested_scope is not None:
            scope = requested_scope
        elif plan.variable_snapshot is not None:
            scope = _required_text(
                plan.variable_snapshot.get("environment_scope"),
                "variable_environment_scope",
            )
        else:
            preflight = read_variable(
                service.api,
                service.session,
                target_id,
                key,
                None,
                allow_hidden_null=False,
            )
            if preflight is None:
                raise ActionError("variable_not_found")
            scope = _required_text(
                preflight.get("environment_scope"), "variable_environment_scope"
            )
        with variable_update_guard(
            plan.origin, plan.target_kind, target_id, key, scope
        ):
            before = read_variable(
                service.api,
                service.session,
                target_id,
                key,
                scope,
                allow_hidden_null=False,
            )
            if before is None:
                raise ActionError("variable_not_found")
            if (
                plan.variable_snapshot is not None
                and before != plan.variable_snapshot.get("before")
            ):
                raise ActionError("confirm_plan_mismatch_rerun_live_plan")
            new_value = self._resolve_private_value(desired_sha256, before)
            desired = _desired_from_before(before, desired_sha256, new_value)
            snap = _snapshot_for_record(plan, target_id, key, before, desired)
            if variables_match(before, desired):
                return {
                    "action": NO_OP,
                    "verified": True,
                    "mutated": False,
                    "key": key,
                    "environment_scope": scope,
                    "observed": before,
                    "variable": snap,
                    "cleanup": {"status": CLEANUP_NOT_APPLICABLE},
                }
            reconciled = False
            try:
                service.api.put_json(
                    service.session,
                    _endpoint(target_id, key, scope),
                    _put_body_preserving_attributes(before, new_value),
                )
            except GitLabAPIError as exc:
                if not uncertain_write(exc):
                    raise
                reconciled = True
            try:
                observed = read_variable(
                    service.api,
                    service.session,
                    target_id,
                    key,
                    scope,
                    allow_hidden_null=False,
                )
                verified = observed is not None and variables_match(observed, desired)
            except (ActionError, GitLabAPIError):
                observed = None
                verified = False
            if not verified or observed is None:
                mutated: Optional[bool]
                if reconciled and observed is None:
                    mutated = None
                elif (
                    reconciled
                    and observed is not None
                    and variables_match(observed, before)
                ):
                    mutated = False
                else:
                    mutated = True
                safe_observed: Optional[JSONObject] = observed
                if observed is not None and before["masked"] is True:
                    redacted = copy_json_object(observed)
                    redacted["value"] = None
                    safe_observed = redacted
                return _unverified_record(
                    target_id,
                    key,
                    scope,
                    safe_observed,
                    snap,
                    "variable_readback_unverified",
                    mutated=mutated,
                )
            result: dict[str, JSONValue] = {
                "action": APPLIED,
                "verified": True,
                "mutated": True,
                "key": key,
                "environment_scope": scope,
                "observed": observed,
                "variable": snap,
                "cleanup": {"status": CLEANUP_NOT_APPLICABLE},
            }
            if reconciled:
                result["reconciled"] = True
            return result


_CALLBACK_BY_OPERATION: Final[Mapping[str, type[GitLabOperation]]] = MappingProxyType(
    {
        VariableOperation.GET.value: ReadProjectVariable,
        VariableOperation.LIST.value: ReadProjectVariable,
        VariableOperation.UPDATE.value: UpdateProjectVariable,
    }
)


def apply(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    plan: ActionPlan,
    target_id: int,
    *,
    value: Optional[str] = None,
) -> JSONObject:
    """Execute one project variable verb through the shared callback lifecycle.

    Allows callers and combo chains to run any project variable operation via
    ``apply_plan`` or directly through the same ``GitLabOperation`` callbacks
    used by ``WorkflowExecutor``.

    :param api: Existing authenticated GitLab API adapter.
    :param session: Bound GitLab host and credential session.
    :param plan: Prepared read or confirmed ``update`` variable plan.
    :param target_id: Access-verified numeric GitLab project ID.
    :param value: Optional private plaintext update value (required for masked
        variable updates when invoking ``apply`` directly outside ``GitLabWorkflow``).
    :returns: Operation record with verified read-back evidence.
    :raises ActionError: If the operation, value digest, or response shape is invalid.
    :raises GitLabAPIError: If a provider request fails.
    :raises OSError: If accessing the shared local update guard fails.
    :raises BaseException: If callback execution or cleanup fails.
    """  # noqa: DOC503 - callback.execute propagates operation and lifecycle failures.
    callback_type = _CALLBACK_BY_OPERATION.get(plan.operation)
    if callback_type is None:
        raise ActionError("unsupported_variable_action")
    if callback_type is UpdateProjectVariable:
        return UpdateProjectVariable(action=plan, value=value).execute(
            api, session, target_id
        )
    return callback_type(action=plan).execute(api, session, target_id)
