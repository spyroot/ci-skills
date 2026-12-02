"""Plan, create, and independently verify one GitLab pipeline.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import hashlib
import re
from collections.abc import Collection, Mapping, MutableSequence, Sequence
from dataclasses import replace
from types import MappingProxyType
from typing import Final, Optional
from urllib.parse import quote, urlencode

from lib.python.core.abstract.callback import AbstractCallback
from lib.python.core.abstract.callbacks import Callbacks
from lib.python.core.abstract.skill_action import SkillAction
from lib.python.core.action_modes import ActionMode, validate_action_mode
from lib.python.core.gitlab.callback import GitlabCallback, GitLabState
from lib.python.core.gitlab.cli import resolve_gitlab_target
from lib.python.core.gitlab.gitlab_action import (
    GITLAB_MODE_POLICY,
    ConfirmGitLabAction,
    ConfirmGitLabOperation,
    GitLabAuth,
    GitLabAuthAction,
    GitLabWorkflow,
)
from lib.python.core.gitlab.gitlab_actions import (
    FILE_VARIABLES_FIELD,
    PIPELINE_KIND,
    ActionError,
    ActionPlan,
    _array,
    _file_text,
    _pages,
    _result,
    _verified_skill_revision,
)
from lib.python.core.gitlab.gitlab_api import (
    GitLabAPIError,
    create_guard,
    uncertain_write,
)
from lib.python.core.json_types import (
    JSONObject,
    JSONValue,
    copy_json,
    copy_json_object,
    json_object,
)
from lib.python.core.target import GitLabOperationTarget, GitLabSelection
from lib.python.sys.status import APPLIED, DRY_RUN, NO_OP, PLANNED

PIPELINE_PLAN_VARIABLE: Final[str] = "CI_SKILLS_PIPELINE_PLAN_DIGEST"
FILE_VARIABLE_TYPE: Final[str] = "file"
ENV_VARIABLE_TYPE: Final[str] = "env_var"
DEFAULT_REQUEST_TIMEOUT: Final[int] = 25
_FULL_SHA: Final = re.compile(r"[0-9a-f]{40}")
_VARIABLE_KEY: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EMPTY_FILE_CONTENTS: Final[Mapping[str, str]] = MappingProxyType({})
__all__ = [
    "DEFAULT_REQUEST_TIMEOUT",
    "ENV_VARIABLE_TYPE",
    "FILE_VARIABLES_FIELD",
    "FILE_VARIABLE_TYPE",
    "PIPELINE_KIND",
    "PIPELINE_PLAN_VARIABLE",
    "PipelineStartWorkflow",
    "ResolvePipelineStart",
    "StartPipeline",
    "prepare_start_inputs",
    "prepare_start_plan",
    "start_pipeline",
    "start_workflow",
]


def _content_sha256(text: str) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of UTF-8 text.

    :param text: UTF-8 string whose bytes are fingerprinted.
    :returns: 64-character lowercase hexadecimal SHA-256 digest.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _variables(values: Sequence[str]) -> list[JSONObject]:
    """Parse repeatable GitLab pipeline variables without exposing them in reports.

    :param values: Caller-supplied ``KEY=VALUE`` strings.
    :returns: Ordered GitLab variable objects retained only in the private plan body.
    :raises ActionError: A key is malformed or repeated, or a value lacks ``=``.
    """
    selected: list[JSONObject] = []
    names: set[str] = set()
    for value in values:
        key, separator, content = value.partition("=")
        if not separator or not _VARIABLE_KEY.fullmatch(key):
            raise ActionError("pipeline_variable_must_be_key_value")
        if key == PIPELINE_PLAN_VARIABLE:
            raise ActionError("pipeline_variable_reserved_for_plan_identity")
        if key in names:
            raise ActionError("pipeline_variable_key_repeated")
        names.add(key)
        selected.append({"key": key, "value": content})
    return selected


def _file_variables(
    values: Sequence[str],
    existing_keys: Collection[str],
) -> tuple[list[JSONObject], Mapping[str, str]]:
    """Read repeatable ``KEY=PATH`` file variables and bind only key and SHA-256.

    Why this helper exists:
        File-type GitLab pipeline variables frequently carry release manifests,
        target specs, or configuration documents that must not be echoed in
        plans, receipts, or error reports. Binding ``sha256`` into ``plan.body``
        while retaining raw content only in private in-memory state preserves
        deterministic plan confirmation without exposing file contents.

    :param values: Caller-supplied ``KEY=PATH`` strings.
    :param existing_keys: Variable keys already declared via ``--variable``.
    :returns: Tuple of ``(nonsecret_summaries, private_key_to_content_map)``.
    :raises ActionError: A key is malformed, reserved, duplicated across variable
        flags, or a referenced file is missing, unreadable, non-UTF-8, or >1 MiB.
    """  # noqa: DOC503 - _file_text propagates ActionError for unreadable/oversized files.
    summaries: list[JSONObject] = []
    contents: dict[str, str] = {}
    seen = set(existing_keys)
    for raw in values:
        key, separator, path_text = raw.partition("=")
        if not separator or not _VARIABLE_KEY.fullmatch(key) or not path_text.strip():
            raise ActionError("pipeline_file_variable_must_be_key_path")
        if key == PIPELINE_PLAN_VARIABLE:
            raise ActionError("pipeline_variable_reserved_for_plan_identity")
        if key in seen:
            raise ActionError("pipeline_variable_key_repeated")
        text = _file_text(path_text, "pipeline_file_variable")
        if text is None:
            raise ActionError("pipeline_file_variable_unreadable")
        seen.add(key)
        contents[key] = text
        summaries.append(
            {
                "key": key,
                "variable_type": FILE_VARIABLE_TYPE,
                "sha256": _content_sha256(text),
            }
        )
    return summaries, MappingProxyType(contents)


def _project_target(
    target: GitLabOperationTarget,
    project: Optional[str],
    target_source: str,
) -> tuple[str, str]:
    """Select the exact project and record whether argv or target supplied it.

    :param target: Resolved GitLab runtime target.
    :param project: Optional explicit project path or numeric identifier.
    :param target_source: Source that selected the target file.
    :returns: Project reference and reportable target-source chain.
    :raises ActionError: Neither argv nor the target declares a project.
    """
    selected = project or target.gitlab.project
    if not selected:
        raise ActionError("project_target_required")
    selector = "argv:--project" if project else "target:gitlab.project"
    return selected, f"{target_source};{selector}"


def prepare_start_inputs(
    args: argparse.Namespace,
    target: GitLabOperationTarget,
    target_source: str,
) -> tuple[ActionPlan, Mapping[str, str]]:
    """Create a non-contacting pipeline plan plus private file-variable contents.

    :param args: Parsed start inputs and output controls.
    :param target: GitLab target selected without credential binding.
    :param target_source: Source that selected the target file.
    :returns: Tuple of ``(plan, file_contents)`` where ``plan`` binds only file
        SHA-256 digests and ``file_contents`` holds raw UTF-8 payloads in memory.
    :raises ActionError: Project, variables, file variables, or expected SHA are invalid.
    """  # noqa: DOC503 - variable and target helpers propagate ActionError.
    project, source = _project_target(target, args.project, target_source)
    expected_sha = args.expected_sha
    if expected_sha is not None and not _FULL_SHA.fullmatch(expected_sha):
        raise ActionError("expected_sha_must_be_full_lowercase_commit_sha")
    env_vars = _variables(getattr(args, "variable", ()))
    env_keys = {str(item["key"]) for item in env_vars}
    file_summaries, file_contents = _file_variables(
        getattr(args, "file_variable", ()), env_keys
    )
    body: dict[str, JSONValue] = {
        "requested_ref": args.ref,
        "run_id": args.run_id,
        "variables": env_vars,
        "require_protected_ref": args.require_protected_ref,
        "expected_sha": expected_sha,
    }
    if file_summaries:
        body[FILE_VARIABLES_FIELD] = file_summaries
    plan = ActionPlan(
        kind=PIPELINE_KIND,
        operation="start",
        origin=target.gitlab.url,
        target_kind="project",
        target_reference=project,
        target_file=str(target.source_file),
        target_source=source,
        body=body,
        revision=args.revision,
        routing=target.routing,
    )
    return plan, file_contents


def prepare_start_plan(
    args: argparse.Namespace,
    target: GitLabOperationTarget,
    target_source: str,
) -> ActionPlan:
    """Create a non-contacting pipeline plan awaiting live ref resolution.

    :param args: Parsed start inputs and output controls.
    :param target: GitLab target selected without credential binding.
    :param target_source: Source that selected the target file.
    :returns: Pipeline action plan whose digest changes after live SHA resolution.
    :raises ActionError: Project, variables, file variables, or expected SHA are invalid.
    """  # noqa: DOC502 - prepare_start_inputs validates all inputs.
    plan, _ = prepare_start_inputs(args, target, target_source)
    return plan


def _provider_text(value: JSONValue, field: str) -> str:
    """Validate a required provider string.

    :param value: Decoded provider field.
    :param field: Field name used in the stable failure reason.
    :returns: Nonblank provider text without changing its value.
    :raises ActionError: The field is absent, nontext, or blank.
    """
    if not isinstance(value, str) or not value.strip():
        raise ActionError(f"pipeline_{field}_invalid")
    return value


def _positive_id(value: JSONValue, field: str) -> int:
    """Validate a positive provider identity without accepting booleans.

    :param value: Decoded provider identifier.
    :param field: Field name used in the stable failure reason.
    :returns: Positive provider identifier.
    :raises ActionError: The field is not a positive built-in integer.
    """
    if type(value) is not int or value <= 0:
        raise ActionError(f"pipeline_{field}_invalid")
    return value


def _resolved_start_plan(state: GitLabState) -> ActionPlan:
    """Resolve the default branch and exact commit through the bound provider.

    :param state: Access-verified GitLab workflow state.
    :returns: Replacement plan whose digest covers the exact ref and commit SHA.
    :raises ActionError: Provider project, branch, commit, protection, or expected
        SHA evidence is malformed or does not satisfy the request.
    :raises GitLabAPIError: A required GitLab read fails.
    """  # noqa: DOC503 - provider transport errors propagate unchanged.
    service, plan = state.gitlab, state.plan
    project = json_object(
        service.api.get_json(service.session, f"projects/{service.target_id}")
    )
    if _positive_id(project.get("id"), "project_id") != service.target_id:
        raise ActionError("pipeline_project_identity_mismatch")
    requested_ref = plan.body.get("requested_ref")
    ref = (
        _provider_text(requested_ref, "requested_ref")
        if requested_ref is not None
        else _provider_text(project.get("default_branch"), "default_branch")
    )
    encoded_ref = quote(ref, safe="")
    commit = json_object(
        service.api.get_json(
            service.session,
            f"projects/{service.target_id}/repository/commits/{encoded_ref}",
        )
    )
    sha = _provider_text(commit.get("id"), "resolved_sha")
    if not _FULL_SHA.fullmatch(sha):
        raise ActionError("pipeline_resolved_sha_invalid")
    expected_sha = plan.body.get("expected_sha")
    if expected_sha is not None and expected_sha != sha:
        raise ActionError("pipeline_expected_sha_mismatch")
    protected = False
    if plan.body.get("require_protected_ref") is True:
        branch = json_object(
            service.api.get_json(
                service.session,
                f"projects/{service.target_id}/repository/branches/{encoded_ref}",
            )
        )
        protected = branch.get("protected") is True
        if not protected:
            raise ActionError("pipeline_ref_not_protected")
    body = copy_json_object(plan.body)
    body.update({"ref": ref, "resolved_sha": sha, "protected_ref": protected})
    return replace(plan, body=body)


class ResolvePipelineStart(GitlabCallback[ActionPlan]):
    """Bind one pipeline start plan to current project and ref state."""

    def run(self) -> JSONObject:
        """Resolve the selected ref and replace the shared plan.

        :returns: Safe ref, SHA, protection, and target evidence.
        :raises ActionError: Live project or ref evidence violates the request.
        :raises GitLabAPIError: A provider read fails.
        """  # noqa: DOC502,DOC503 - delegated resolver propagates provider failures.
        self.state.failure_source = "pipeline.start.preflight"
        self.state.plan = _resolved_start_plan(self.state)
        body = self.state.plan.body
        return {
            "project_id": self.gitlab.target_id,
            "ref": body["ref"],
            "sha": body["resolved_sha"],
            "protected": body["protected_ref"],
        }


def _pipeline_readback(value: JSONValue, project_id: int) -> JSONObject:
    """Validate one created pipeline's provider identity and state.

    :param value: Decoded pipeline response.
    :param project_id: Access-verified project identifier.
    :returns: Provider object after required identity validation.
    :raises ActionError: The response omits or changes required fields.
    """
    item = json_object(value)
    _positive_id(item.get("id"), "id")
    if _positive_id(item.get("project_id"), "project_id") != project_id:
        raise ActionError("pipeline_project_identity_mismatch")
    for field in ("ref", "sha", "status"):
        _provider_text(item.get(field), field)
    return item


def _pipeline_has_plan(
    state: GitLabState, pipeline_id: int, *, verify_file_variables: bool = False
) -> bool:
    """Read the managed variable that associates a pipeline with one plan.

    :param state: Access-verified state holding the confirmed plan.
    :param pipeline_id: Exact candidate pipeline ID in the selected project.
    :param verify_file_variables: When ``True``, also verify every planned file
        variable is present with ``variable_type == "file"`` and matching SHA-256.
    :returns: Whether this pipeline carries the confirmed plan digest (and
        matching file variables when requested).
    :raises ActionError: Variable evidence is malformed or repeats a key.
    :raises GitLabAPIError: Provider variable read-back fails.
    """  # noqa: DOC503 - provider errors propagate unchanged.
    service = state.gitlab
    variables = _array(
        service.api.get_json(
            service.session,
            f"projects/{service.target_id}/pipelines/{pipeline_id}/variables",
        ),
        "pipeline_variables",
    )
    markers = [item for item in variables if item.get("key") == PIPELINE_PLAN_VARIABLE]
    if len(markers) > 1:
        raise ActionError("pipeline_plan_marker_repeated")
    if markers and not isinstance(markers[0].get("value"), str):
        raise ActionError("pipeline_plan_marker_invalid")
    if not markers or markers[0].get("value") != state.plan.digest:
        return False
    if not verify_file_variables:
        return True
    planned_files = state.plan.body.get(FILE_VARIABLES_FIELD)
    if not planned_files:
        return True
    for expected in _array(planned_files, "pipeline_file_variables"):
        key = expected.get("key")
        expected_sha = expected.get("sha256")
        matched = [item for item in variables if item.get("key") == key]
        if len(matched) != 1:
            return False
        observed_var = matched[0]
        raw_value = observed_var.get("value")
        if (
            observed_var.get("variable_type") != FILE_VARIABLE_TYPE
            or not isinstance(raw_value, str)
            or _content_sha256(raw_value) != expected_sha
        ):
            return False
    return True


def _find_started_pipeline(state: GitLabState) -> Optional[int]:
    """Find one exact plan marker after completely reading the bounded candidates.

    :param state: Access-verified state with live-resolved ref and SHA.
    :returns: Matching pipeline ID, or None after a complete unmatched read.
    :raises ActionError: Candidate identities are malformed or multiple IDs match.
    :raises GitLabAPIError: Candidate or variable reads cannot prove the result.
    """  # noqa: DOC502,DOC503 - shared validators and provider errors propagate.
    service, plan = state.gitlab, state.plan
    ref = _provider_text(plan.body.get("ref"), "ref")
    sha = _provider_text(plan.body.get("resolved_sha"), "resolved_sha")
    query = urlencode({"ref": ref, "sha": sha, "source": "api"})
    candidates = _pages(
        service.api, service.session, f"projects/{service.target_id}/pipelines?{query}"
    )
    matches: set[int] = set()
    seen: set[int] = set()
    for candidate in candidates:
        pipeline_id = _positive_id(candidate.get("id"), "id")
        if pipeline_id in seen:
            continue
        seen.add(pipeline_id)
        if (
            candidate.get("ref") != ref
            or candidate.get("sha") != sha
            or candidate.get("project_id", service.target_id) != service.target_id
        ):
            raise ActionError("pipeline_list_reference_mismatch")
        if _pipeline_has_plan(state, pipeline_id):
            matches.add(pipeline_id)
    if len(matches) > 1:
        raise ActionError("pipeline_plan_identity_ambiguous")
    return next(iter(matches)) if matches else None


def _started_pipeline_result(
    state: GitLabState, pipeline_id: int, *, applied: bool
) -> JSONObject:
    """Independently verify one exact pipeline before reporting apply or replay.

    :param state: Access-verified workflow state and confirmed operation plan.
    :param pipeline_id: Positive pipeline identity from creation or reconciliation.
    :param applied: Whether this invocation dispatched the creating POST.
    :returns: Verified pipeline record with truthful mutation evidence.
    :raises ActionError: The observed ID, project, ref, SHA or plan marker differs.
    :raises GitLabAPIError: Independent provider read-back fails.
    """  # noqa: DOC503 - provider errors propagate unchanged.
    service, plan = state.gitlab, state.plan
    observed = _pipeline_readback(
        service.api.get_json(
            service.session, f"projects/{service.target_id}/pipelines/{pipeline_id}"
        ),
        service.target_id,
    )
    if (
        observed.get("id") != pipeline_id
        or observed.get("ref") != plan.body.get("ref")
        or observed.get("sha") != plan.body.get("resolved_sha")
        or not _pipeline_has_plan(state, pipeline_id, verify_file_variables=True)
    ):
        raise ActionError("pipeline_readback_identity_mismatch")
    state.mutated = applied
    record: dict[str, JSONValue] = {
        "action": APPLIED if applied else NO_OP,
        "mutated": applied,
        "verified": True,
        "id": pipeline_id,
        "ref": observed["ref"],
        "sha": observed["sha"],
        "status": observed["status"],
        "after": {
            "id": pipeline_id,
            "project_id": service.target_id,
            "ref": observed["ref"],
            "sha": observed["sha"],
            "status": observed["status"],
        },
        "cleanup": {"status": "NOT_APPLICABLE"},
        "errors": [],
    }
    if plan.body.get(FILE_VARIABLES_FIELD):
        record[FILE_VARIABLES_FIELD] = copy_json(plan.body[FILE_VARIABLES_FIELD])
    return record


def _start_request(
    plan: ActionPlan,
    file_contents: Mapping[str, str] = _EMPTY_FILE_CONTENTS,
) -> JSONObject:
    """Add the plan marker and verified file variables without hashing the marker.

    :param plan: Confirmed pipeline inputs before adding provider correlation.
    :param file_contents: In-memory file payloads keyed by variable name; each
        value is verified against the SHA-256 bound in ``plan.body`` before send.
    :returns: Native create-pipeline request with one managed plan variable.
    :raises ActionError: Variables are malformed, collide with the managed key
        or each other, or a file variable's content is missing or fails SHA-256
        verification.
    """  # noqa: DOC502 - shared validators propagate malformed input failures.
    variables = _array(plan.body.get("variables"), "pipeline_variables")
    seen_keys: set[str] = set()
    for item in variables:
        key = _provider_text(item.get("key"), "variable_key")
        if key == PIPELINE_PLAN_VARIABLE:
            raise ActionError("pipeline_variable_reserved_for_plan_identity")
        if key in seen_keys:
            raise ActionError("pipeline_variable_key_repeated")
        seen_keys.add(key)
    payload_variables: list[JSONObject] = list(variables)
    planned_files = plan.body.get(FILE_VARIABLES_FIELD)
    if planned_files:
        for item in _array(planned_files, "pipeline_file_variables"):
            key = _provider_text(item.get("key"), "file_variable_key")
            expected_sha = _provider_text(item.get("sha256"), "file_variable_sha256")
            if item.get("variable_type") != FILE_VARIABLE_TYPE:
                raise ActionError("pipeline_file_variable_type_invalid")
            if key == PIPELINE_PLAN_VARIABLE:
                raise ActionError("pipeline_variable_reserved_for_plan_identity")
            if key in seen_keys:
                raise ActionError("pipeline_variable_key_repeated")
            seen_keys.add(key)
            content = file_contents.get(key)
            if content is None or _content_sha256(content) != expected_sha:
                raise ActionError("pipeline_file_variable_digest_mismatch")
            payload_variables.append(
                {
                    "key": key,
                    "value": content,
                    "variable_type": FILE_VARIABLE_TYPE,
                }
            )
    payload_variables.append(
        {
            "key": PIPELINE_PLAN_VARIABLE,
            "value": plan.digest,
            "variable_type": ENV_VARIABLE_TYPE,
        }
    )
    return {
        "ref": _provider_text(plan.body.get("ref"), "ref"),
        "variables": payload_variables,
    }


def start_pipeline(
    state: GitLabState,
    file_contents: Mapping[str, str] = _EMPTY_FILE_CONTENTS,
) -> JSONObject:
    """Create or reconcile one confirmed pipeline without replaying a POST.

    :param state: Confirmed, access-verified pipeline workflow state.
    :param file_contents: Private in-memory file-variable contents matching
        the SHA-256 digests bound in ``state.plan.body["file_variables"]``.
    :returns: Verified APPLIED or NO_OP record for the exact confirmed plan.
    :raises ActionError: Inputs, ambiguous matches or provider identities are invalid.
    :raises GitLabAPIError: Provider reads fail or an uncertain create remains unresolved.
    :raises OSError: The shared create guard or pending marker cannot be accessed.
    """  # noqa: DOC503 - shared transport and guard I/O failures propagate.
    service, plan = state.gitlab, state.plan
    request = _start_request(plan, file_contents=file_contents)
    state.mutated = False
    with create_guard(
        plan.origin, plan.target_kind, service.target_id, PIPELINE_KIND, plan.digest
    ) as guard:
        existing_id = _find_started_pipeline(state)
        if existing_id is not None:
            result = _started_pipeline_result(state, existing_id, applied=False)
            guard.clear()
            return result
        guard.reconcile_absent()
        guard.mark_pending()
        state.mutated = None
        try:
            response = service.api.post_json(
                service.session, f"projects/{service.target_id}/pipeline", request
            )
        except GitLabAPIError as exc:
            if not uncertain_write(exc):
                guard.clear()
                state.mutated = False
                raise
            reconciled_id = _find_started_pipeline(state)
            if reconciled_id is None:
                raise GitLabAPIError("pipeline_start_outcome_uncertain") from exc
            result = _started_pipeline_result(state, reconciled_id, applied=True)
        else:
            state.mutated = True
            created = _pipeline_readback(response, service.target_id)
            pipeline_id = _positive_id(created.get("id"), "id")
            result = _started_pipeline_result(state, pipeline_id, applied=True)
        guard.clear()
        return result


class StartPipeline(GitlabCallback[ActionPlan]):
    """Create the live-resolved pipeline and retain mutation evidence."""

    def __init__(
        self,
        action: ActionPlan,
        *,
        file_contents: Mapping[str, str] = _EMPTY_FILE_CONTENTS,
    ) -> None:
        """Bind the planned pipeline action and optional in-memory file contents.

        :param action: Prepared pipeline start action plan.
        :param file_contents: Optional read-only mapping of file-variable keys
            to UTF-8 payloads validated against the plan's SHA-256 digests.
        """
        super().__init__(action)
        self._file_contents = file_contents

    def collect(self) -> JSONObject:
        """Require the resolver to have populated the current plan.

        :returns: Empty mapping after entering the apply boundary.
        :raises ActionError: The exact ref and commit were not resolved live.
        """
        if (
            "ref" not in self.state.plan.body
            or "resolved_sha" not in self.state.plan.body
        ):
            raise ActionError("pipeline_start_plan_not_live_resolved")
        self.state.phase = "APPLY"
        self.state.failure_source = "pipeline.start"
        self.state.mutated = None
        return {}

    def run(self) -> JSONObject:
        """Create and independently verify the selected pipeline.

        :returns: Provider creation or replay record with independent read-back.
        :raises ActionError: Provider identity differs from the confirmed plan.
        :raises GitLabAPIError: The provider mutation or read-back fails.
        :raises OSError: The shared create guard cannot be acquired or updated.
        """  # noqa: DOC502,DOC503 - delegated operation propagates provider failures.
        return start_pipeline(self.state, file_contents=self._file_contents)

    def update(self) -> JSONObject:
        """Retain the verified operation record in shared state.

        :returns: This callback's run result.
        """
        self.state.operation_result = self.result
        self.state.operation_completed = True
        self.state.mutated = self.result.get("mutated") is True
        return self.result


class PipelineStartWorkflow(GitLabWorkflow):
    """Use the shared GitLab lifecycle for one pipeline start invocation."""

    def __init__(self, state: GitLabState) -> None:
        """Initialize workflow state and empty private file-variable storage.

        :param state: Shared GitLab workflow state for this invocation.
        """
        super().__init__(state)
        self._file_contents: Mapping[str, str] = _EMPTY_FILE_CONTENTS

    def prepare(self) -> None:
        """Validate mode and build the unresolved non-contacting plan.

        :raises ActionError: Mode, output controls, or confirmation are invalid.
        :raises TargetError: GitLab target selection fails.
        """  # noqa: DOC503 - target resolver propagates selection failures.
        args = self.state.args
        self.state.failure_source = "arguments"
        request_timeout = (
            args.timeout if args.timeout is not None else DEFAULT_REQUEST_TIMEOUT
        )
        try:
            self.mode = validate_action_mode(
                apply=bool(args.apply),
                dry_run=bool(args.dry_run),
                live_plan=bool(args.live_plan),
                confirmed=bool(args.confirm_plan),
                receipt_requested=bool(args.receipt_out),
                output_requested=bool(args.output_dir or args.log_file),
                timeout=request_timeout,
                policy=GITLAB_MODE_POLICY,
            )
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        target, source = resolve_gitlab_target(
            args.target,
            args.binding,
            dry_run=self.mode == ActionMode.OFFLINE,
            gitlab_selection=GitLabSelection.from_args(args),
        )
        self.target = target
        self.state.plan, self._file_contents = prepare_start_inputs(
            args, target, source
        )
        if self.mode == ActionMode.OFFLINE:
            self.state.report = _result(
                self.state.plan,
                DRY_RUN,
                phase="OFFLINE_PLAN",
                mutated=False,
                readback={"verified": False},
            )
            public = copy_json_object(json_object(self.state.report["plan"]))
            public["confirmation_ready"] = False
            self.state.report["plan"] = public
        elif self.mode == ActionMode.APPLY and not args.confirm_plan:
            raise ActionError("confirm_plan_mismatch_rerun_live_plan")

    def callbacks(self) -> Callbacks[GitLabState]:
        """Construct access, resolution, confirmation, and creation callbacks.

        :returns: Ordered shared-state callback collection.
        :raises ActionError: Called for an offline invocation.
        """
        if self.mode == ActionMode.OFFLINE:
            raise ActionError("offline_workflow_has_no_provider_callbacks")
        args = self.state.args
        request_timeout = (
            args.timeout if args.timeout is not None else DEFAULT_REQUEST_TIMEOUT
        )
        ordered: MutableSequence[AbstractCallback[GitLabState, SkillAction]] = [
            GitLabAuth(GitLabAuthAction(self.target, request_timeout, args.revision)),
            ResolvePipelineStart(self.state.plan),
        ]
        if self.mode == ActionMode.APPLY:
            ordered.extend(
                (
                    ConfirmGitLabOperation(ConfirmGitLabAction(args.confirm_plan)),
                    StartPipeline(self.state.plan, file_contents=self._file_contents),
                )
            )
        return Callbacks(ordered)

    def finish_plan(self) -> None:
        """Publish the current ref and SHA as an apply-ready live plan."""
        plan, session = self.state.plan, self.state.gitlab.session
        self.state.phase = "LIVE_PLAN"
        body = plan.body
        self.state.report = _result(
            plan,
            PLANNED,
            phase="LIVE_PLAN",
            mutated=False,
            identity=self.state.access.get("identity"),
            verified_target=self.state.access.get("target"),
            credential_source=session.credential_source,
            credential_digest=session.credential_digest,
            skill=copy_json(session.skill),
            readback={
                "verified": True,
                "project_id": self.state.gitlab.target_id,
                "ref": body["ref"],
                "sha": body["resolved_sha"],
                "protected": body["protected_ref"],
            },
        )
        self.state.report["tested_revision"] = _verified_skill_revision(session)


def start_workflow(args: argparse.Namespace) -> PipelineStartWorkflow:
    """Create an unexecuted pipeline start workflow from parsed arguments.

    :param args: Validated command namespace.
    :returns: Workflow retaining a fresh GitLab shared state.
    """
    return PipelineStartWorkflow(GitLabState(args=args))
