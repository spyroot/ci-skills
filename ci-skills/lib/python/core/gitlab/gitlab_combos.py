"""Atomic GitLab read callbacks and 3 packed combos: pipeline triage, MR audit, and milestone close-out.

Why this module exists:
    Agents triaging failed GitLab pipelines, auditing open merge requests, or
    closing out milestones previously chained raw ``ci-api`` calls or ad-hoc
    scripts by hand.

What this module solves:
    * Atomic composable :class:`GitlabCallback` readers (:class:`ListPipelines`,
      :class:`ReadJobTrace`, :class:`ReadMRDiscussions`).
    * Packed Combo 1 (:class:`TriagePipeline`, ``gitlab_pipeline.py triage``):
      selects a pipeline, fetches failed jobs, and collects bounded sanitized
      log tails and runner metadata in one call.
    * Packed Combo 2 (:class:`AuditMergeRequest`, ``gitlab_mr.py audit``):
      reads one or more MRs, inspects head pipeline + failed jobs + unresolved
      discussions, and computes ``ready_to_merge`` and ``blockers``.
    * Packed Combo 3 (:class:`CloseOutMilestone`, ``gitlab_milestone.py close-out``):
      reads a milestone and attached open issues, binds a ``--live-plan``
      snapshot, refuses close when open issues remain unless
      ``--allow-open-issues`` is confirmed, and delegates confirmed close/date
      updates to :class:`UpdateMilestone` with ``NO_OP`` idempotency.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import re
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Final, Optional

from lib.python.core.abstract.callbacks import Callbacks
from lib.python.core.action_modes import (
    GITLAB_MODE_POLICY,
    ActionMode,
    validate_action_mode,
)
from lib.python.core.cli import output_mode
from lib.python.core.cli_api import AUTHENTICATION_FAILURE, AUTHORIZATION_FAILURE
from lib.python.core.executor import WorkflowExecutor
from lib.python.core.gitlab.callback import GitlabCallback, GitLabState
from lib.python.core.gitlab.cli import resolve_gitlab_target
from lib.python.core.gitlab.combo_options import (
    AUDIT_LIMIT_RANGE_ERROR,
    DEFAULT_AUDIT_LIMIT,
    DEFAULT_TRACE_LINES,
    DEFAULT_TRIAGE_MAX_JOBS,
    KIND_GITLAB_JOB,
    KIND_GITLAB_MERGE_REQUEST,
    KIND_GITLAB_MILESTONE,
    KIND_GITLAB_PIPELINE,
    LINES_RANGE_ERROR,
    MAX_AUDIT_LIMIT,
    MAX_JOBS_RANGE_ERROR,
    MAX_TRACE_LINES,
    MAX_TRIAGE_MAX_JOBS,
    MR_PIPELINE_SCAN_LIMIT,
    OP_AUDIT,
    OP_CLOSE_OUT,
    OP_DISCUSSIONS,
    OP_LIST,
    OP_TRACE,
    OP_TRIAGE,
    PIPELINE_LIST_STATUSES,
    MRAuditBlocker,
)
from lib.python.core.gitlab.gitlab_action import (
    GitLabAuth,
    GitLabAuthAction,
    GitLabWorkflow,
    _operation_errors,
)
from lib.python.core.gitlab.gitlab_actions import (
    ActionError,
    ActionPlan,
    _array,
    _date,
    _emit_failure,
    _id,
    _object,
    _positive,
    _required_text,
    _result,
    _retain_failure,
    _retain_failure_identity,
    _select_target,
    _verified_skill_revision,
)
from lib.python.core.gitlab.gitlab_api import GitLabAPIError, GlabAPIClient
from lib.python.core.gitlab.gitlab_milestones import UpdateMilestone
from lib.python.core.gitlab.gitlab_pipeline_start import DEFAULT_REQUEST_TIMEOUT
from lib.python.core.gitlab.gitlab_resource_read import (
    GitLabResourceRead,
    ReadMergeRequest,
    ReadMilestone,
    ResourceReadAction,
    _fetch_bounded_list,
    _optional_string,
    _optional_text,
    _parse_limit,
    _reject_fields,
    _validate_state,
    normalize_issue,
    read_report_fields,
)
from lib.python.core.gitlab.gitlab_session import BoundGitLabSession
from lib.python.core.gitlab.resource_read_options import (
    MAX_RESOURCE_LIMIT,
    MR_READ_STATES,
)
from lib.python.core.json_types import JSONObject, JSONValue, copy_json, json_string
from lib.python.core.logging import log_event
from lib.python.core.portable import write_portable_receipt
from lib.python.core.report import emit, emit_result, plan_digest, render_value
from lib.python.core.runtime import redact, sanitize
from lib.python.core.target import GitLabSelection
from lib.python.sys.status import BLOCKED, DRY_RUN, PARTIAL, PASS, PLANNED, exit_code

# CSI ANSI escapes are stripped by runtime.redact(); strip OSC sequences first.
_OSC_ESCAPE: Final[re.Pattern[str]] = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_FAILURE_SOURCE_GITLAB_ACTION: Final[str] = "gitlab_action"
_ERROR_UNSUPPORTED_COMBO_ACTION: Final[str] = "unsupported_combo_action"
_ERROR_MILESTONE_HAS_OPEN_ISSUES: Final[str] = "milestone_has_open_issues"
_ERROR_CONFIRM_PLAN_MISMATCH: Final[str] = "confirm_plan_mismatch_rerun_live_plan"
ComboAction = ResourceReadAction


def _extend_action_choices(
    cli: ArgumentParser,
    *,
    choices: Optional[tuple[str, ...]] = None,
    append: tuple[str, ...] = (),
) -> ArgumentParser:
    """Update the ``action`` subcommand choices on a shared resource parser.

    :param cli: Base resource argument parser whose ``action`` choices are extended.
    :param choices: Complete replacement tuple of action choices, or ``None`` to append.
    :param append: Additional action verbs appended when ``choices`` is ``None``.
    :returns: The same ``ArgumentParser`` instance with updated ``action`` choices.
    """
    for action in cli._actions:
        if action.dest == "action" and action.choices is not None:
            action.choices = (
                choices if choices is not None else (*action.choices, *append)
            )
    return cli


def _select_head_pipeline(
    mr: JSONObject, raw_pipelines: Sequence[object]
) -> Optional[JSONObject]:
    """Select the newest MR pipeline matching ``mr['sha']`` or merged-result ref.

    :param mr: Normalized merge request record carrying optional ``sha`` and ``iid``.
    :param raw_pipelines: Raw pipeline objects returned newest-first by GitLab.
    :returns: Normalized head pipeline summary, or ``None`` when no match exists.
    """
    if not raw_pipelines:
        return None
    mr_sha = mr.get("sha")
    if isinstance(mr_sha, str) and mr_sha:
        mr_iid = mr.get("iid")
        merge_refs: tuple[str, ...] = (
            (
                f"refs/merge-requests/{mr_iid}/merge",
                f"refs/merge-requests/{mr_iid}/train",
            )
            if type(mr_iid) is int and mr_iid > 0
            else ()
        )
        for raw in raw_pipelines:
            summary = normalize_pipeline_summary(raw)
            if summary["sha"] == mr_sha or summary["ref"] in merge_refs:
                return summary
        return None
    return normalize_pipeline_summary(raw_pipelines[0])


__all__ = [
    "DEFAULT_AUDIT_LIMIT",
    "MAX_AUDIT_LIMIT",
    "AuditMergeRequest",
    "CloseOutMilestone",
    "ComboAction",
    "ListPipelines",
    "ReadJobTrace",
    "ReadMRDiscussions",
    "TriagePipeline",
    "build_mr_audit_record",
    "capture_close_out_snapshot",
    "execute_job_combo",
    "execute_milestone_close_out",
    "execute_mr_audit",
    "execute_pipeline_combo",
    "extend_job_parser",
    "extend_milestone_close_out_parser",
    "extend_mr_audit_parser",
    "extend_pipeline_parser",
    "format_combo_human",
    "normalize_failed_job_triage",
    "normalize_job_trace",
    "normalize_pipeline_summary",
    "reject_unrelated_job_trace_options",
    "summarize_mr_discussions",
]


def _parse_bounded_int(
    raw: object, name: str, *, default: int, maximum: int, reason: str
) -> int:
    """Validate an optional positive integer within ``1..maximum``.

    :param raw: Caller-supplied value or ``None``.
    :param name: Field name included in positive-integer errors.
    :param default: Default returned when ``raw`` is ``None``.
    :param maximum: Inclusive upper bound.
    :param reason: Stable error reason raised when ``value > maximum``.
    :returns: Validated integer in ``1..maximum``.
    :raises ActionError: If ``raw`` is not a positive integer in range.
    """
    if raw is None:
        return default
    value = _positive(raw, name)
    if value > maximum:
        raise ActionError(reason)
    return value


def normalize_pipeline_summary(raw: object) -> JSONObject:
    """Validate and project one GitLab pipeline summary JSON object.

    :param raw: Decoded JSON object from GitLab's pipelines API.
    :returns: Schema-valid ``pipeline_summary`` record.
    :raises ActionError: If required pipeline fields are missing or malformed.
    """  # noqa: DOC502 - _object/_id/_required_text/_optional_string raise ActionError.
    item = _object(raw, "pipeline", "id", "status", "ref", "sha")
    raw_iid = item.get("iid")
    iid = None if raw_iid is None else _id(raw_iid, "pipeline_iid")
    return {
        "id": _id(item["id"], "pipeline"),
        "iid": iid,
        "status": _required_text(item["status"], "pipeline_status"),
        "ref": _required_text(item["ref"], "pipeline_ref"),
        "sha": _required_text(item["sha"], "pipeline_sha"),
        "source": _optional_string(item, "source", "pipeline"),
        "created_at": _optional_string(item, "created_at", "pipeline"),
        "updated_at": _optional_string(item, "updated_at", "pipeline"),
        "web_url": _optional_string(item, "web_url", "pipeline"),
    }


def normalize_job_trace(job_id: int, raw_text: str, max_lines: int) -> JSONObject:
    """Sanitize and bound a raw GitLab job trace to its final ``max_lines`` lines.

    :param job_id: Positive GitLab job ID.
    :param raw_text: Raw UTF-8 log text returned by GitLab's ``/trace`` endpoint.
    :param max_lines: Maximum trailing lines to retain (``1..500``).
    :returns: Schema-valid ``job_trace`` record with ANSI stripped and secrets redacted.
    :raises ActionError: If ``job_id`` or ``max_lines`` is invalid, or ``raw_text`` is not a string.
    """
    validated_id = _positive(job_id, "job_id")
    limit = _parse_bounded_int(
        max_lines,
        "lines",
        default=DEFAULT_TRACE_LINES,
        maximum=MAX_TRACE_LINES,
        reason=LINES_RANGE_ERROR,
    )
    if not isinstance(raw_text, str):
        raise ActionError("job_trace_invalid_shape")
    byte_count = len(raw_text.encode("utf-8"))
    normalized = _OSC_ESCAPE.sub("", raw_text).replace("\r\n", "\n").replace("\r", "\n")
    redacted_lines = redact(normalized).splitlines()
    total_lines = len(redacted_lines)
    tail = redacted_lines[-limit:]
    return {
        "job_id": validated_id,
        "lines": tail,
        "line_count": len(tail),
        "total_lines": total_lines,
        "byte_count": byte_count,
        "truncated": total_lines > limit,
    }


def normalize_failed_job_triage(raw: object, trace: Optional[JSONObject]) -> JSONObject:
    """Validate and project one failed job plus optional bounded trace tail.

    :param raw: Decoded JSON object from GitLab's pipeline jobs API.
    :param trace: Optional normalized ``job_trace`` object or ``None``.
    :returns: Schema-valid ``failed_job_triage`` record.
    :raises ActionError: If required job or runner fields are malformed.
    """  # noqa: DOC502 - helper validators raise ActionError.
    item = _object(raw, "job", "id", "name", "stage", "status")
    runner = item.get("runner")
    runner_id: Optional[int] = None
    runner_description: Optional[str] = None
    if runner is not None:
        runner_obj = _object(runner, "job_runner", "id")
        runner_id = _id(runner_obj["id"], "job_runner")
        runner_description = _optional_string(runner_obj, "description", "job_runner")
    return {
        "job_id": _id(item["id"], "job"),
        "name": _required_text(item["name"], "job_name"),
        "stage": _required_text(item["stage"], "job_stage"),
        "status": _required_text(item["status"], "job_status"),
        "failure_reason": _optional_string(item, "failure_reason", "job"),
        "runner_id": runner_id,
        "runner_description": runner_description,
        "web_url": _optional_string(item, "web_url", "job"),
        "trace": trace,
    }


def summarize_mr_discussions(
    raw_discussions: Sequence[JSONObject], *, truncated: bool
) -> tuple[int, int, bool]:
    """Count total and unresolved resolvable MR discussion threads.

    :param raw_discussions: Validated discussion objects from GitLab's discussions API.
    :param truncated: Whether additional discussions exist past the fetch bound.
    :returns: Tuple of ``(discussion_count, unresolved_discussions, discussions_truncated)``.
    :raises ActionError: If a discussion's ``notes`` field is malformed.
    """
    unresolved = 0
    for discussion in raw_discussions:
        notes = discussion.get("notes", [])
        if not isinstance(notes, list):
            raise ActionError("mr_discussion_notes_invalid")
        if any(
            note_obj.get("resolvable") is True and note_obj.get("resolved") is False
            for note_obj in (_object(note, "mr_discussion_note") for note in notes)
        ):
            unresolved += 1
    return len(raw_discussions), unresolved, truncated


def build_mr_audit_record(
    mr: JSONObject,
    head_pipeline: Optional[JSONObject],
    failed_job_ids: Sequence[int],
    discussion_count: int,
    unresolved_discussions: int,
    discussions_truncated: bool,
    *,
    head_pipeline_missing: bool = False,
) -> JSONObject:
    """Assemble a schema-valid merge-readiness audit record for one MR.

    :param mr: Normalized merge request record from :func:`normalize_merge_request`.
    :param head_pipeline: Optional normalized head pipeline summary.
    :param failed_job_ids: Positive job IDs that failed in ``head_pipeline``.
    :param discussion_count: Number of observed MR discussions.
    :param unresolved_discussions: Number of unresolved resolvable discussions.
    :param discussions_truncated: Whether discussions exceeded the bounded page limit.
    :param head_pipeline_missing: Whether MR pipelines exist but none match the head.
    :returns: Schema-valid ``mr_audit`` record with deterministic ``blockers``.
    """
    blockers: list[str] = []
    if mr.get("draft") is True:
        blockers.append(MRAuditBlocker.MR_IS_DRAFT.value)
    if mr.get("state") != "opened":
        blockers.append(MRAuditBlocker.MR_NOT_OPENED.value)
    detailed = mr.get("detailed_merge_status")
    merge_status = mr.get("merge_status")
    if (detailed is not None and detailed != "mergeable") or (
        merge_status is not None and merge_status != "can_be_merged"
    ):
        blockers.append(MRAuditBlocker.MR_NOT_MERGEABLE.value)
    if head_pipeline is not None:
        pipe_status = head_pipeline.get("status")
        if pipe_status in {"failed", "canceled"}:
            blockers.append(MRAuditBlocker.HEAD_PIPELINE_FAILED.value)
        elif pipe_status != "success":
            blockers.append(MRAuditBlocker.HEAD_PIPELINE_NOT_PASSED.value)
    elif head_pipeline_missing:
        blockers.append(MRAuditBlocker.HEAD_PIPELINE_NOT_PASSED.value)
    if failed_job_ids:
        blockers.append(MRAuditBlocker.FAILED_JOBS_PRESENT.value)
    if unresolved_discussions > 0:
        blockers.append(MRAuditBlocker.UNRESOLVED_DISCUSSIONS.value)
    if discussions_truncated:
        blockers.append(MRAuditBlocker.DISCUSSIONS_TRUNCATED.value)
    return {
        "mr": mr,
        "head_pipeline": head_pipeline,
        "failed_job_ids": list(failed_job_ids),
        "discussion_count": discussion_count,
        "unresolved_discussions": unresolved_discussions,
        "discussions_truncated": discussions_truncated,
        "ready_to_merge": not blockers,
        "blockers": blockers,
    }


class _GitLabComboRead(GitLabResourceRead):
    """Shared lifecycle base for read-only atomic and combo GitLab callbacks."""

    _expected_kind: str
    _expected_operation: str

    def collect(self) -> JSONObject:
        """Validate callback identity and enter ``READ`` phase.

        :returns: Empty mapping; shared state carries all hand-off evidence.
        :raises ActionError: If the action kind or operation does not match this callback.
        """
        if self.action.kind != self._expected_kind:
            raise ActionError("callback_kind_mismatch")
        if self.action.operation != self._expected_operation:
            raise ActionError(_ERROR_UNSUPPORTED_COMBO_ACTION)
        self.state.phase = "READ"
        return {}


class ListPipelines(_GitLabComboRead):
    """Atomic callback listing bounded project pipelines with optional ``ref`` and ``status``."""

    _expected_kind = KIND_GITLAB_PIPELINE
    _expected_operation = OP_LIST

    def run(self) -> JSONObject:
        """Fetch bounded project pipelines from GitLab.

        :returns: Normalized pipeline summaries and read-back envelope.
        :raises ActionError: If filters or provider records are invalid.
        :raises GitLabAPIError: If the GitLab GET request fails.
        """  # noqa: DOC502 - helper validators and API calls propagate errors.
        service = self.gitlab
        filters = self._filters()
        limit = _parse_limit(filters.get("limit"))
        query: dict[str, str] = {}
        for key in ("ref", "status"):
            value = filters.get(key)
            if isinstance(value, str) and value:
                query[key] = value
        items, truncated = _fetch_bounded_list(
            service.api,
            service.session,
            f"projects/{service.target_id}/pipelines",
            query,
            limit,
        )
        records = [normalize_pipeline_summary(item) for item in items]
        return self._readback_envelope(records, truncated)


class ReadJobTrace(_GitLabComboRead):
    """Atomic callback reading a bounded, ANSI-stripped, secret-redacted job log tail."""

    _expected_kind = KIND_GITLAB_JOB
    _expected_operation = OP_TRACE

    def run(self) -> JSONObject:
        """Fetch one project job's raw trace text and return its bounded tail.

        :returns: One normalized ``job_trace`` record and read-back envelope.
        :raises ActionError: If ``job_id`` or ``lines`` is invalid.
        :raises GitLabAPIError: If the provider trace request fails.
        """  # noqa: DOC502 - helper validators and get_text propagate errors.
        service = self.gitlab
        job_id = _positive(self._resource_id(), "job_id")
        max_lines = _parse_bounded_int(
            self._filters().get("lines"),
            "lines",
            default=DEFAULT_TRACE_LINES,
            maximum=MAX_TRACE_LINES,
            reason=LINES_RANGE_ERROR,
        )
        raw_text = service.api.get_text(
            service.session, f"projects/{service.target_id}/jobs/{job_id}/trace"
        )
        record = normalize_job_trace(job_id, raw_text, max_lines)
        return self._readback_envelope([record], bool(record["truncated"]))


class ReadMRDiscussions(_GitLabComboRead):
    """Atomic callback counting total and unresolved discussion threads on one MR."""

    _expected_kind = KIND_GITLAB_MERGE_REQUEST
    _expected_operation = OP_DISCUSSIONS

    def run(self) -> JSONObject:
        """Fetch bounded MR discussions and summarize unresolved threads.

        :returns: One summary record and verified read-back metadata.
        :raises ActionError: If ``mr_iid`` or provider discussion payloads are invalid.
        :raises GitLabAPIError: If the provider GET request fails.
        """  # noqa: DOC502 - helper validators and API calls propagate errors.
        service = self.gitlab
        iid = _positive(self._resource_id(), "mr_iid")
        limit = _parse_limit(self._filters().get("limit"))
        items, truncated = _fetch_bounded_list(
            service.api,
            service.session,
            f"projects/{service.target_id}/merge_requests/{iid}/discussions",
            {},
            limit,
        )
        total, unresolved, is_truncated = summarize_mr_discussions(
            items, truncated=truncated
        )
        record: JSONObject = {
            "mr_iid": iid,
            "discussion_count": total,
            "unresolved_discussions": unresolved,
            "discussions_truncated": is_truncated,
        }
        return self._readback_envelope([record], is_truncated)


class TriagePipeline(_GitLabComboRead):
    """Combo 1: select pipeline -> failed jobs -> bounded sanitized trace tails."""

    _expected_kind = KIND_GITLAB_PIPELINE
    _expected_operation = OP_TRIAGE

    def run(self) -> JSONObject:
        """Triage one selected or latest project pipeline without mutating.

        :returns: One ``pipeline_triage`` record and read-back envelope.
        :raises ActionError: If no matching pipeline exists or provider payloads are invalid.
        :raises GitLabAPIError: If pipeline or job list reads fail.
        """  # noqa: DOC502, DOC503 - composed callbacks and API reads propagate errors.
        service = self.gitlab
        filters = self._filters()
        max_jobs = _parse_bounded_int(
            filters.get("max_jobs"),
            "max_jobs",
            default=DEFAULT_TRIAGE_MAX_JOBS,
            maximum=MAX_TRIAGE_MAX_JOBS,
            reason=MAX_JOBS_RANGE_ERROR,
        )
        max_lines = _parse_bounded_int(
            filters.get("lines"),
            "lines",
            default=DEFAULT_TRACE_LINES,
            maximum=MAX_TRACE_LINES,
            reason=LINES_RANGE_ERROR,
        )
        raw_pid = self._resource_id()
        if raw_pid is not None:
            pid = _positive(raw_pid, "pipeline_id")
            raw_pipeline = service.api.get_json(
                service.session, f"projects/{service.target_id}/pipelines/{pid}"
            )
            pipeline = normalize_pipeline_summary(raw_pipeline)
        else:
            list_filters: MutableMapping[str, JSONValue] = {
                "limit": 1,
                "status": "failed",
            }
            for key in ("ref", "status"):
                val = filters.get(key)
                if isinstance(val, str) and val:
                    list_filters[key] = val
            listed = ListPipelines(
                action=ComboAction(
                    kind=KIND_GITLAB_PIPELINE,
                    operation=OP_LIST,
                    filters=list_filters,
                )
            ).execute(service.api, service.session, service.target_id)
            if not listed["records"]:
                raise ActionError("no_matching_pipeline")
            pipeline = listed["records"][0]
            pid = _id(pipeline["id"], "pipeline")

        failed_raw, failed_truncated = _fetch_bounded_list(
            service.api,
            service.session,
            f"projects/{service.target_id}/pipelines/{pid}/jobs",
            {"scope[]": "failed"},
            max_jobs,
        )
        failed_jobs: list[JSONObject] = []
        trace_errors: list[JSONObject] = []
        for job_item in failed_raw:
            job_id = _id(_object(job_item, "job", "id")["id"], "job")
            trace: Optional[JSONObject]
            try:
                trace_res = ReadJobTrace(
                    action=ComboAction(
                        kind=KIND_GITLAB_JOB,
                        operation=OP_TRACE,
                        resource_id=job_id,
                        filters={"lines": max_lines},
                    )
                ).execute(service.api, service.session, service.target_id)
                trace = trace_res["records"][0]
            except GitLabAPIError as exc:
                if exc.reason in {AUTHENTICATION_FAILURE, AUTHORIZATION_FAILURE}:
                    raise
                trace = None
                if exc.reason != "provider_404":
                    trace_errors.append(
                        {"source": f"job_trace:{job_id}", "reason": exc.reason}
                    )
            failed_jobs.append(normalize_failed_job_triage(job_item, trace))

        triage_record: JSONObject = {
            "pipeline": pipeline,
            "failed_job_count": len(failed_jobs),
            "failed_jobs_truncated": failed_truncated,
            "failed_jobs": failed_jobs,
        }
        envelope = self._readback_envelope([triage_record], failed_truncated)
        if trace_errors:
            envelope["errors"] = trace_errors
        return envelope


class AuditMergeRequest(_GitLabComboRead):
    """Combo 2: MR get/list -> head pipeline -> failed jobs + unresolved discussions."""

    _expected_kind = KIND_GITLAB_MERGE_REQUEST
    _expected_operation = OP_AUDIT

    def run(self) -> JSONObject:
        """Audit merge readiness for one MR by IID or a bounded list of MRs.

        :returns: Schema-valid ``mr_audit`` records and verified read-back metadata.
        :raises ActionError: If selectors or provider payloads are invalid.
        :raises GitLabAPIError: If MR, pipeline, or discussion reads fail.
        """  # noqa: DOC502 - composed callbacks and API reads propagate errors.
        service = self.gitlab
        raw_iid = self._resource_id()
        filters = self._filters()
        if raw_iid is not None:
            iid = _positive(raw_iid, "mr_iid")
            mr_res = ReadMergeRequest(
                action=ResourceReadAction(
                    kind=KIND_GITLAB_MERGE_REQUEST,
                    operation="get",
                    resource_id=iid,
                )
            ).execute(service.api, service.session, service.target_id)
            mrs = mr_res["records"]
            truncated = False
        else:
            limit = _parse_bounded_int(
                filters.get("limit"),
                "limit",
                default=DEFAULT_AUDIT_LIMIT,
                maximum=MAX_AUDIT_LIMIT,
                reason=AUDIT_LIMIT_RANGE_ERROR,
            )
            list_filters: MutableMapping[str, JSONValue] = {"limit": limit}
            for key in ("state", "source_branch", "target_branch", "search"):
                val = filters.get(key)
                if isinstance(val, str) and val:
                    list_filters[key] = val
            mr_res = ReadMergeRequest(
                action=ResourceReadAction(
                    kind=KIND_GITLAB_MERGE_REQUEST,
                    operation=OP_LIST,
                    filters=list_filters,
                )
            ).execute(service.api, service.session, service.target_id)
            mrs = mr_res["records"]
            truncated = bool(mr_res["readback"]["truncated"])

        audit_records: list[JSONObject] = []
        for mr in mrs:
            iid = _id(mr["iid"], "mr_iid")
            mr_pipes = _array(
                service.api.get_json(
                    service.session,
                    f"projects/{service.target_id}/merge_requests/{iid}/pipelines"
                    f"?per_page={MR_PIPELINE_SCAN_LIMIT}&page=1",
                ),
                "mr_pipelines",
            )
            head_pipeline = _select_head_pipeline(mr, mr_pipes)
            head_pipeline_missing = bool(mr_pipes) and head_pipeline is None
            failed_job_ids: list[int] = []
            if head_pipeline is not None and head_pipeline["status"] != "success":
                pid = _id(head_pipeline["id"], "pipeline")
                failed_jobs, _ = _fetch_bounded_list(
                    service.api,
                    service.session,
                    f"projects/{service.target_id}/pipelines/{pid}/jobs",
                    {"scope[]": "failed"},
                    MAX_RESOURCE_LIMIT,
                )
                failed_job_ids = [
                    _id(_object(job, "job", "id")["id"], "job") for job in failed_jobs
                ]
            disc_res = ReadMRDiscussions(
                action=ComboAction(
                    kind=KIND_GITLAB_MERGE_REQUEST,
                    operation=OP_DISCUSSIONS,
                    resource_id=iid,
                    filters={"limit": MAX_RESOURCE_LIMIT},
                )
            ).execute(service.api, service.session, service.target_id)
            disc = disc_res["records"][0]
            audit_records.append(
                build_mr_audit_record(
                    mr,
                    head_pipeline,
                    failed_job_ids,
                    int(disc["discussion_count"]),
                    int(disc["unresolved_discussions"]),
                    bool(disc["discussions_truncated"]),
                    head_pipeline_missing=head_pipeline_missing,
                )
            )
        return self._readback_envelope(audit_records, truncated)


def capture_close_out_snapshot(
    api: GlabAPIClient,
    session: BoundGitLabSession,
    scope: str,
    target_id: int,
    milestone_id: int,
    *,
    allow_open_issues: bool,
) -> JSONObject:
    """Read live milestone state and attached open issues before close-out confirmation.

    :param api: Bound exact-host GitLab API transport.
    :param session: Authenticated GitLab session.
    :param scope: Verified target kind (``project`` or ``group``).
    :param target_id: Access-verified project or group ID.
    :param milestone_id: Positive numeric milestone ID.
    :param allow_open_issues: Whether the caller explicitly allows closing with open issues.
    :returns: Schema-valid ``close_out_snapshot`` mapping bound into ``plan_digest``.
    :raises ActionError: If milestone or issue payloads are malformed or scope mismatches.
    :raises GitLabAPIError: If live milestone or open-issue reads fail.
    """  # noqa: DOC502, DOC503 - composed callbacks and API calls propagate errors.
    if scope != session.target_kind:
        raise ActionError("close_out_scope_mismatch")
    ms_res = ReadMilestone(
        action=ResourceReadAction(
            kind=KIND_GITLAB_MILESTONE,
            operation="get",
            resource_id=milestone_id,
        )
    ).execute(api, session, target_id)
    milestone = ms_res["records"][0]
    title = _required_text(milestone["title"], "milestone_title")
    issues_endpoint = (
        f"projects/{target_id}/milestones/{milestone_id}/issues"
        if scope == "project"
        else f"groups/{target_id}/milestones/{milestone_id}/issues"
    )
    raw_issues, issues_truncated = _fetch_bounded_list(
        api,
        session,
        issues_endpoint,
        {},
        MAX_RESOURCE_LIMIT,
    )
    open_issues = [
        issue
        for issue in (normalize_issue(item) for item in raw_issues)
        if issue["state"] == "opened"
    ]
    id_key = "iid" if scope == "project" else "id"
    id_label = "issue_iid" if scope == "project" else "issue_id"
    return {
        "milestone_id": _id(milestone["id"], "milestone"),
        "title": title,
        "state": _required_text(milestone["state"], "milestone_state"),
        "start_date": milestone["start_date"],
        "due_date": milestone["due_date"],
        "open_issue_count": len(open_issues),
        "open_issue_iids": [_id(issue[id_key], id_label) for issue in open_issues],
        "open_issues_truncated": issues_truncated,
        "allow_open_issues": allow_open_issues,
    }


class CloseOutMilestone(GitlabCallback[ActionPlan]):
    """Combo 3: verify open-issue gate, adjust dates, close milestone, and read back."""

    def __init__(
        self,
        action: ActionPlan,
        *,
        snapshot: Optional[JSONObject] = None,
    ) -> None:
        """Bind the close-out action plan and optional pre-captured live snapshot.

        :param action: Confirmed ``gitlab_milestone`` ``close-out`` action plan.
        :param snapshot: Optional live ``close_out_snapshot`` already verified for this run.
        """
        super().__init__(action)
        self._snapshot = snapshot
        self.outcome_errors: list[JSONObject] = []
        self.outcome_cleanup: JSONObject = {"status": "NOT_APPLICABLE"}

    def collect(self) -> JSONObject:
        """Enter ``APPLY`` phase and mark mutation state uncertain until verified.

        :returns: Empty mapping.
        :raises ActionError: If the action is not a ``gitlab_milestone`` ``close-out``.
        """
        if (
            self.action.kind != KIND_GITLAB_MILESTONE
            or self.action.operation != OP_CLOSE_OUT
        ):
            raise ActionError(_ERROR_UNSUPPORTED_COMBO_ACTION)
        self.state.phase = "APPLY"
        self.state.mutated = None
        return {}

    def update(self) -> JSONObject:
        """Retain close-out result and update mutation status from verified evidence.

        :returns: Validated close-out record mapping.
        :raises ActionError: If the close-out result shape is invalid.
        """  # noqa: DOC502 - _object raises ActionError.
        record = _object(self.result, "operation_result", "action", "verified")
        self.state.operation_result = record
        self.state.operation_completed = True
        self.state.mutated = bool(record.get("mutated", record["action"] == "APPLIED"))
        return record

    def run(self) -> JSONObject:
        """Enforce open-issue guard and delegate confirmed close/date update to ``UpdateMilestone``.

        :returns: Schema-valid ``milestone_close_out`` record.
        :raises ActionError: If open issues block close-out or read-back fails.
        :raises GitLabAPIError: If the provider update or read-back fails.
        """  # noqa: DOC502, DOC503 - UpdateMilestone and snapshot readers propagate errors.
        service = self.gitlab
        plan = self.action
        milestone_id = _positive(plan.resource_id, "milestone_id")
        raw_allow_open = plan.body.get("allow_open_issues", False)
        if not isinstance(raw_allow_open, bool):
            raise ActionError("allow_open_issues_must_be_boolean")
        allow_open = raw_allow_open
        snapshot = (
            self._snapshot
            if self._snapshot is not None
            else capture_close_out_snapshot(
                service.api,
                service.session,
                plan.target_kind,
                service.target_id,
                milestone_id,
                allow_open_issues=allow_open,
            )
        )
        open_count = int(snapshot["open_issue_count"])
        open_truncated = bool(snapshot["open_issues_truncated"])
        if (open_count > 0 or open_truncated) and not allow_open:
            self.state.mutated = False
            raise ActionError(_ERROR_MILESTONE_HAS_OPEN_ISSUES)

        update_body: MutableMapping[str, JSONValue] = {"state_event": "close"}
        for date_key in ("start_date", "due_date"):
            date_val = plan.body.get(date_key)
            if isinstance(date_val, str):
                update_body[date_key] = date_val
        update_plan = ActionPlan(
            kind=KIND_GITLAB_MILESTONE,
            operation="update",
            origin=plan.origin,
            target_kind=plan.target_kind,
            target_reference=plan.target_reference,
            target_file=plan.target_file,
            target_source=plan.target_source,
            body=dict(update_body),
            resource_id=milestone_id,
            revision=plan.revision,
            routing=plan.routing,
        )
        outcome = UpdateMilestone(action=update_plan).execute(
            service.api, service.session, service.target_id
        )
        self.outcome_errors = list(_operation_errors(outcome))
        raw_cleanup = outcome.get("cleanup")
        if isinstance(raw_cleanup, Mapping):
            self.outcome_cleanup = dict(raw_cleanup)
        action = str(outcome["action"])
        verified = outcome.get("verified") is True
        mutated = bool(outcome.get("mutated", action == "APPLIED"))
        record: MutableMapping[str, JSONValue] = {
            "action": action,
            "verified": verified,
            "mutated": mutated,
            "milestone_id": milestone_id,
            "title": str(outcome.get("title", snapshot["title"])),
            "state": str(
                outcome.get("state", "closed" if verified else snapshot["state"])
            ),
            "start_date": outcome.get("start_date", snapshot["start_date"]),
            "due_date": outcome.get("due_date", snapshot["due_date"]),
            "open_issue_count": open_count,
            "open_issues_truncated": bool(snapshot["open_issues_truncated"]),
            "allow_open_issues": allow_open,
        }
        if outcome.get("reconciled") is True:
            record["reconciled"] = True
        return dict(record)


def format_combo_human(data: JSONObject) -> str:
    """Format any GitLab combo or atomic read report for human terminal display.

    :param data: Schema-valid ``gitlab-combo.schema.json`` report mapping.
    :returns: Compact sanitized human-readable lines terminated by a newline.
    """
    kind = sanitize(str(data.get("kind", "")), 80)
    status = sanitize(str(data.get("status", "")), 40)
    operation = sanitize(str(data.get("operation", "")), 40)
    target = data.get("target")
    ref = (
        sanitize(str(target.get("reference", "")), 200)
        if isinstance(target, Mapping)
        else ""
    )
    lines = [f"{status}  {kind} {operation}  target={ref}"]
    readback = data.get("readback")
    if isinstance(readback, Mapping) and "truncated" in readback:
        lines.append(
            f"Records: {readback.get('record_count', 0)}"
            f"  Truncated: {str(bool(readback['truncated'])).lower()}"
        )
    elif isinstance(readback, Mapping) and isinstance(
        readback.get("close_out_snapshot"), Mapping
    ):
        snap = readback["close_out_snapshot"]
        truncated_note = (
            " (truncated)" if bool(snap.get("open_issues_truncated")) else ""
        )
        lines.append(
            f"Milestone id={snap.get('milestone_id')} [{sanitize(str(snap.get('state', '')), 40)}]"
            f" {sanitize(str(snap.get('title', '')), 200)}"
            f"  open_issues={snap.get('open_issue_count')}{truncated_note}"
        )
    if operation == OP_CLOSE_OUT and status == PLANNED:
        digest = data.get("plan_digest")
        if isinstance(digest, str) and digest:
            lines.append(f"Plan digest: {sanitize(digest, 128)}")
    records = data.get("records")
    if isinstance(records, list):
        for item in records:
            if not isinstance(item, Mapping):
                continue
            if operation == OP_LIST:
                lines.append(
                    f"  #{item.get('id')} [{sanitize(str(item.get('status', '')), 40)}]"
                    f" ref={sanitize(str(item.get('ref', '')), 120)}"
                    f" sha={sanitize(str(item.get('sha', ''))[:12], 12)}"
                )
            elif operation == OP_TRACE:
                lines.append(
                    f"  job={item.get('job_id')} lines={item.get('line_count')}/{item.get('total_lines')}"
                    f" truncated={str(bool(item.get('truncated'))).lower()}"
                )
                for trace_line in item.get("lines", []):
                    lines.append(f"    {sanitize(str(trace_line), 500)}")
            elif operation == OP_TRIAGE:
                pipe = item.get("pipeline")
                pid = pipe.get("id") if isinstance(pipe, Mapping) else ""
                pstatus = (
                    sanitize(str(pipe.get("status", "")), 40)
                    if isinstance(pipe, Mapping)
                    else ""
                )
                lines.append(
                    f"  pipeline={pid} [{pstatus}] failed_jobs={item.get('failed_job_count')}"
                )
                for job in item.get("failed_jobs", []):
                    if isinstance(job, Mapping):
                        lines.append(
                            f"    job={job.get('job_id')} {sanitize(str(job.get('name', '')), 120)}"
                            f" [{sanitize(str(job.get('stage', '')), 80)}]"
                            f" reason={sanitize(str(job.get('failure_reason', '')), 120)}"
                        )
            elif operation == OP_AUDIT:
                mr = item.get("mr")
                iid = mr.get("iid") if isinstance(mr, Mapping) else ""
                title = (
                    sanitize(str(mr.get("title", "")), 200)
                    if isinstance(mr, Mapping)
                    else ""
                )
                ready = str(bool(item.get("ready_to_merge"))).lower()
                blockers = (
                    ",".join(sanitize(str(b), 60) for b in item.get("blockers", []))
                    or "none"
                )
                lines.append(
                    f"  !{iid} ready={ready} unresolved={item.get('unresolved_discussions')}"
                    f" blockers={blockers}  {title}"
                )
            elif operation == OP_CLOSE_OUT:
                lines.append(
                    f"  id={item.get('milestone_id')} action={sanitize(str(item.get('action', '')), 40)}"
                    f" state={sanitize(str(item.get('state', '')), 40)}"
                    f" open_issues={item.get('open_issue_count')}"
                )
    errors = data.get("errors")
    if isinstance(errors, list):
        formatted_errors = [
            f"  {sanitize(str(err.get('source', '')), 120)}: {sanitize(str(err.get('reason', '')), 240)}"
            for err in errors
            if isinstance(err, Mapping)
        ]
        if formatted_errors:
            lines.append("Errors:")
            lines.extend(formatted_errors)
    return "\n".join(lines) + "\n"


def _emit_combo(report: JSONObject, args: Namespace) -> int:
    """Emit a combo report in human, JSON, or YAML mode.

    :param report: Validated combo report dictionary.
    :param args: Parsed command output, receipt, and logging options.
    :returns: Canonical exit code for the report status.
    """
    mode = output_mode(args)
    output_dir = getattr(args, "output_dir", None)
    if mode != "human" and not output_dir:
        return emit_result(report, args)
    receipt_out = getattr(args, "receipt_out", None)
    if receipt_out:
        write_portable_receipt(report, receipt_out)
    human_text = format_combo_human(report)
    if output_dir:
        json_payload = emit(report, "json", output_dir)
        parsed = _object(json.loads(json_payload), "emitted_report")
        report_files = parsed.get("report_files")
        if isinstance(report_files, Mapping):
            text_path = report_files.get("text")
            if isinstance(text_path, str) and text_path:
                Path(text_path).write_text(human_text, encoding="utf-8")
        rendered = (
            json_payload
            if mode == "json"
            else render_value(parsed, "yaml")
            if mode == "yaml"
            else human_text
        )
    else:
        rendered = human_text
    log_event(
        args,
        json_string(report["kind"]),
        "result",
        json_string(report["status"]),
    )
    sys.stdout.write(rendered)
    return exit_code(json_string(report["status"]))


def _execute_read_combo(
    args: Namespace,
    *,
    kind: str,
    operation: str,
    body: JSONObject,
    resource_id: Optional[int],
    callback_cls: type[_GitLabComboRead],
) -> int:
    """Execute one read-only atomic or combo verb through ``WorkflowExecutor``.

    :param args: Parsed CLI arguments.
    :param kind: Registered GitLab result kind.
    :param operation: Selected read verb.
    :param body: Validated query parameters bound into the plan digest.
    :param resource_id: Optional numeric selector.
    :param callback_cls: Concrete :class:`_GitLabComboRead` subclass.
    :returns: Structured report exit code.
    """  # noqa: DOC501, DOC503 - ActionErrors are caught at the structured boundary.
    state = GitLabState(args=args)
    try:
        state.failure_source = _FAILURE_SOURCE_GITLAB_ACTION
        if (
            getattr(args, "apply", None)
            or getattr(args, "confirm_plan", None)
            or getattr(args, "live_plan", None)
        ):
            raise ActionError("read_operation_rejects_apply_options")
        timeout = getattr(args, "timeout", None)
        effective_timeout = DEFAULT_REQUEST_TIMEOUT if timeout is None else timeout
        try:
            mode = validate_action_mode(
                apply=False,
                dry_run=bool(args.dry_run),
                live_plan=False,
                confirmed=False,
                receipt_requested=bool(getattr(args, "receipt_out", None)),
                output_requested=bool(
                    getattr(args, "output_dir", None) or getattr(args, "log_file", None)
                ),
                timeout=effective_timeout,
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
        target_kind, reference, selector = _select_target(target, args, kind)
        if target_kind != "project":
            raise ActionError("operation_requires_project")
        plan = ActionPlan(
            kind=kind,
            operation=operation,
            origin=target.gitlab.url,
            target_kind=target_kind,
            target_reference=reference,
            target_file=str(target.source_file),
            target_source=f"{target_source};{selector}",
            body=body,
            resource_id=resource_id,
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
                            GitLabAuthAction(target, effective_timeout, args.revision)
                        ),
                        callback_cls(action=plan),
                    ]
                ),
            ).run()
            session = state.gitlab.session
            raw_errors = state.operation_result.get("errors")
            read_errors = (
                [_object(err, "combo_read_error") for err in raw_errors]
                if isinstance(raw_errors, list)
                else []
            )
            status = PARTIAL if read_errors else PASS
            report = _result(
                plan,
                status,
                phase=state.phase,
                mutated=False,
                errors=read_errors,
                identity=state.access.get("identity"),
                verified_target=state.access.get("target"),
                credential_source=session.credential_source,
                credential_digest=session.credential_digest,
                skill=copy_json(session.skill),
                **read_report_fields(state.operation_result),
            )
            report["tested_revision"] = _verified_skill_revision(session)
            state.report = report
        return _emit_combo(state.report, args)
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        return GitLabWorkflow(state).failure(exc)


def extend_pipeline_parser(cli: ArgumentParser) -> ArgumentParser:
    """Extend ``gitlab_pipeline.py``'s parser with ``list`` and ``triage`` verbs.

    :param cli: Base parser created by ``gitlab_pipeline.build_parser``.
    :returns: Extended parser preserving existing ``get``/``start``/``watch`` flags.
    """
    _extend_action_choices(cli, choices=("get", OP_LIST, "start", "watch", OP_TRIAGE))
    cli.add_argument(
        "--status",
        choices=PIPELINE_LIST_STATUSES,
        help="pipeline status filter for list or triage",
    )
    cli.add_argument(
        "--limit",
        type=int,
        help="maximum pipeline records for list (1-100, default 20)",
    )
    cli.add_argument(
        "--max-jobs",
        type=int,
        help="maximum failed jobs to inspect during triage (1-10, default 5)",
    )
    cli.add_argument(
        "--lines",
        type=int,
        help="maximum trailing log lines per failed job during triage (1-500, default 80)",
    )
    return cli


def execute_pipeline_combo(args: Namespace) -> int:
    """Execute ``gitlab_pipeline.py list`` or ``triage`` through atomic callbacks.

    :param args: Parsed arguments with ``args.action`` in ``{"list", "triage"}``.
    :returns: Structured report exit code.
    """
    state = GitLabState(args=args)
    try:
        _reject_fields(
            args,
            (
                "variable",
                "file_variable",
                "require_protected_ref",
                "expected_sha",
                "related_name",
                "interval",
            ),
            f"{args.action}_rejects_unrelated_pipeline_options",
        )
        if args.action == OP_LIST:
            _reject_fields(
                args,
                ("pipeline_id", "max_jobs", "lines"),
                "list_rejects_triage_options",
            )
            body: MutableMapping[str, JSONValue] = {
                "limit": _parse_limit(getattr(args, "limit", None))
            }
            ref = _optional_text(getattr(args, "ref", None), "ref")
            if ref is not None:
                body["ref"] = ref
            status_val = getattr(args, "status", None)
            if status_val is not None:
                body["status"] = _validate_state(
                    status_val, PIPELINE_LIST_STATUSES, status_val
                )
            return _execute_read_combo(
                args,
                kind=KIND_GITLAB_PIPELINE,
                operation=OP_LIST,
                body=dict(body),
                resource_id=None,
                callback_cls=ListPipelines,
            )
        _reject_fields(args, ("limit",), "triage_rejects_list_options")
        raw_pid = getattr(args, "pipeline_id", None)
        if raw_pid is not None:
            _reject_fields(
                args,
                ("ref", "status"),
                "triage_with_pipeline_id_rejects_list_options",
            )
        pid = None if raw_pid is None else _positive(raw_pid, "pipeline_id")
        body = {
            "max_jobs": _parse_bounded_int(
                getattr(args, "max_jobs", None),
                "max_jobs",
                default=DEFAULT_TRIAGE_MAX_JOBS,
                maximum=MAX_TRIAGE_MAX_JOBS,
                reason=MAX_JOBS_RANGE_ERROR,
            ),
            "lines": _parse_bounded_int(
                getattr(args, "lines", None),
                "lines",
                default=DEFAULT_TRACE_LINES,
                maximum=MAX_TRACE_LINES,
                reason=LINES_RANGE_ERROR,
            ),
        }
        ref = _optional_text(getattr(args, "ref", None), "ref")
        if ref is not None:
            body["ref"] = ref
        status_val = getattr(args, "status", None)
        if status_val is not None:
            body["status"] = _validate_state(
                status_val, PIPELINE_LIST_STATUSES, status_val
            )
        return _execute_read_combo(
            args,
            kind=KIND_GITLAB_PIPELINE,
            operation=OP_TRIAGE,
            body=dict(body),
            resource_id=pid,
            callback_cls=TriagePipeline,
        )
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        state.failure_source = _FAILURE_SOURCE_GITLAB_ACTION
        return GitLabWorkflow(state).failure(exc)


def extend_job_parser(cli: ArgumentParser) -> ArgumentParser:
    """Extend ``gitlab_job.py``'s parser with the ``trace`` read verb.

    :param cli: Base parser created by ``gitlab_job.build_parser``.
    :returns: Extended parser preserving existing ``get`` and ``list`` flags.
    """
    _extend_action_choices(cli, choices=("get", OP_LIST, OP_TRACE))
    cli.set_defaults(kind=KIND_GITLAB_JOB)
    cli.add_argument("--job-id", type=int, help="numeric job ID for trace")
    cli.add_argument(
        "--lines",
        type=int,
        help="maximum trailing log lines for trace (1-500, default 80)",
    )
    cli.add_argument(
        "--timeout", type=int, metavar="SECONDS", help="per-request timeout for trace"
    )
    cli.add_argument(
        "--receipt-out", metavar="PATH", help="write one portable live receipt"
    )
    return cli


def reject_unrelated_job_trace_options(args: Namespace) -> Optional[int]:
    """Reject ``trace``-only flags passed to ``gitlab_job.py get`` or ``list``.

    :param args: Parsed arguments with ``args.action`` in ``{"get", "list"}``.
    :returns: ``None`` when valid, or a structured blocked exit code on error.
    """
    state = GitLabState(args=args)
    try:
        _reject_fields(
            args,
            ("job_id", "lines", "timeout", "receipt_out"),
            f"{args.action}_rejects_trace_options",
        )
        return None
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        state.failure_source = _FAILURE_SOURCE_GITLAB_ACTION
        return GitLabWorkflow(state).failure(exc)


def execute_job_combo(args: Namespace) -> int:
    """Execute ``gitlab_job.py trace`` through :class:`ReadJobTrace`.

    :param args: Parsed arguments with ``args.action == "trace"``.
    :returns: Structured report exit code.
    """
    state = GitLabState(args=args)
    try:
        _reject_fields(
            args,
            (
                "job_url",
                "search",
                "status",
                "pipeline_id",
                "ref",
                "last",
                "from_time",
                "to_time",
                "name_glob",
            ),
            "trace_rejects_unrelated_job_options",
        )
        job_id = _positive(getattr(args, "job_id", None), "job_id")
        max_lines = _parse_bounded_int(
            getattr(args, "lines", None),
            "lines",
            default=DEFAULT_TRACE_LINES,
            maximum=MAX_TRACE_LINES,
            reason=LINES_RANGE_ERROR,
        )
        return _execute_read_combo(
            args,
            kind=KIND_GITLAB_JOB,
            operation=OP_TRACE,
            body={"lines": max_lines},
            resource_id=job_id,
            callback_cls=ReadJobTrace,
        )
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        state.failure_source = _FAILURE_SOURCE_GITLAB_ACTION
        return GitLabWorkflow(state).failure(exc)


def extend_mr_audit_parser(cli: ArgumentParser) -> ArgumentParser:
    """Extend ``gitlab_mr.py``'s parser with the ``audit`` merge-readiness verb.

    :param cli: Resource parser for ``gitlab_merge_request``.
    :returns: Extended parser accepting ``audit`` alongside existing verbs.
    """
    return _extend_action_choices(cli, append=(OP_AUDIT,))


def execute_mr_audit(args: Namespace) -> int:
    """Execute ``gitlab_mr.py audit`` through :class:`AuditMergeRequest`.

    :param args: Parsed arguments with ``args.action == "audit"``.
    :returns: Structured report exit code.
    """
    state = GitLabState(args=args)
    try:
        _reject_fields(
            args,
            ("title", "description_file", "milestone_id"),
            "audit_rejects_mutation_options",
        )
        raw_iid = getattr(args, "mr_iid", None)
        if raw_iid is not None:
            _reject_fields(
                args,
                ("source_branch", "target_branch", "state", "search", "limit"),
                "audit_with_mr_iid_rejects_list_options",
            )
            iid = _positive(raw_iid, "mr_iid")
            return _execute_read_combo(
                args,
                kind=KIND_GITLAB_MERGE_REQUEST,
                operation=OP_AUDIT,
                body={},
                resource_id=iid,
                callback_cls=AuditMergeRequest,
            )
        body: MutableMapping[str, JSONValue] = {
            "state": _validate_state(
                getattr(args, "state", None), MR_READ_STATES, "opened"
            ),
            "limit": _parse_bounded_int(
                getattr(args, "limit", None),
                "limit",
                default=DEFAULT_AUDIT_LIMIT,
                maximum=MAX_AUDIT_LIMIT,
                reason=AUDIT_LIMIT_RANGE_ERROR,
            ),
        }
        for name in ("source_branch", "target_branch", "search"):
            text = _optional_text(getattr(args, name, None), name)
            if text is not None:
                body[name] = text
        return _execute_read_combo(
            args,
            kind=KIND_GITLAB_MERGE_REQUEST,
            operation=OP_AUDIT,
            body=dict(body),
            resource_id=None,
            callback_cls=AuditMergeRequest,
        )
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        state.failure_source = _FAILURE_SOURCE_GITLAB_ACTION
        return GitLabWorkflow(state).failure(exc)


def extend_milestone_close_out_parser(cli: ArgumentParser) -> ArgumentParser:
    """Extend ``gitlab_milestone.py``'s parser with ``close-out`` and its live-plan options.

    :param cli: Resource parser for ``gitlab_milestone``.
    :returns: Extended parser accepting ``close-out``, ``--live-plan``, and ``--allow-open-issues``.
    """
    _extend_action_choices(cli, append=(OP_CLOSE_OUT,))
    cli.add_argument(
        "--live-plan",
        action="store_true",
        help="close-out: read live milestone and open issues for an apply-ready plan",
    )
    cli.add_argument(
        "--allow-open-issues",
        action="store_true",
        help="close-out: explicitly allow closing even when open issues remain attached",
    )
    return cli


def _close_out_plan_digest(plan: ActionPlan, snapshot: Optional[JSONObject]) -> str:
    """Compute a deterministic confirmation digest binding plan inputs and live snapshot.

    :param plan: Base ``ActionPlan`` for ``gitlab_milestone`` ``close-out``.
    :param snapshot: Optional live ``close_out_snapshot`` from ``--live-plan``.
    :returns: SHA-256 hex digest.
    """
    data: MutableMapping[str, JSONValue] = {
        "schema_version": "1.0",
        "kind": plan.kind,
        "operation": plan.operation,
        "origin": plan.origin,
        "target_kind": plan.target_kind,
        "target_reference": plan.target_reference,
        "target_file": plan.target_file,
        "target_source": plan.target_source,
        "body": plan.body,
        "resource_id": plan.resource_id,
        "revision": plan.revision,
        "close_out_snapshot": snapshot,
    }
    if plan.routing is not None:
        data["routing"] = plan.routing.as_dict()
    return plan_digest(data)


def _close_out_public_plan(
    plan: ActionPlan, snapshot: Optional[JSONObject], digest: str
) -> JSONObject:
    """Build the schema-valid public ``plan`` block for ``gitlab_milestone.py close-out``.

    :param plan: Prepared close-out ``ActionPlan``.
    :param snapshot: Live before-state snapshot when available.
    :param digest: Computed close-out plan digest.
    :returns: Public plan mapping matching ``gitlab-combo.schema.json#/$defs/plan``.
    """
    public = dict(plan.public())
    public["confirmation_ready"] = snapshot is not None
    public["plan_digest"] = digest
    if snapshot is not None:
        public["close_out_snapshot"] = snapshot
    return public


def execute_milestone_close_out(args: Namespace) -> int:
    """Execute ``gitlab_milestone.py close-out`` with live-plan open-issue gating.

    :param args: Parsed arguments with ``args.action == "close-out"``.
    :returns: Structured report exit code.
    """  # noqa: DOC501, DOC503 - ActionErrors are caught at the structured boundary.
    state = GitLabState(args=args)
    plan: Optional[ActionPlan] = None
    snapshot: Optional[JSONObject] = None
    executed_close: list[CloseOutMilestone] = []

    def _build_close_out_report(
        active_plan: ActionPlan,
        active_cb: CloseOutMilestone,
    ) -> MutableMapping[str, JSONValue]:
        record = state.operation_result
        complete = (
            record.get("verified") is True
            and not active_cb.outcome_errors
            and active_cb.outcome_cleanup.get("status") not in {"BLOCKED", "PARTIAL"}
        )
        status = PASS if complete else PARTIAL
        built = _result(
            active_plan,
            status,
            phase=state.phase,
            mutated=state.mutated,
            result_action=record.get("action"),
            records=[record],
            readback=record,
            errors=active_cb.outcome_errors,
            cleanup=active_cb.outcome_cleanup,
            identity=state.access.get("identity"),
            verified_target=state.access.get("target"),
            credential_source=session.credential_source,
            credential_digest=session.credential_digest,
            skill=copy_json(session.skill),
        )
        built["tested_revision"] = _verified_skill_revision(session)
        return built

    try:
        state.failure_source = _FAILURE_SOURCE_GITLAB_ACTION
        _reject_fields(
            args,
            ("title", "description_file", "state", "search", "limit"),
            "close_out_rejects_unrelated_options",
        )
        try:
            mode = validate_action_mode(
                apply=bool(args.apply),
                dry_run=bool(args.dry_run),
                live_plan=bool(args.live_plan),
                confirmed=bool(args.confirm_plan),
                receipt_requested=bool(args.receipt_out),
                output_requested=bool(args.output_dir or args.log_file),
                timeout=args.timeout,
                policy=GITLAB_MODE_POLICY,
                read_only=False,
            )
        except ValueError as exc:
            raise ActionError(str(exc)) from exc
        milestone_id = _positive(args.milestone_id, "milestone_id")
        start_date = _date(args.start_date, "start_date")
        due_date = _date(args.due_date, "due_date")
        if start_date is not None and due_date is not None and start_date > due_date:
            raise ActionError("start_date_after_due_date")
        allow_open = bool(args.allow_open_issues)
        body: MutableMapping[str, JSONValue] = {"allow_open_issues": allow_open}
        if start_date is not None:
            body["start_date"] = start_date
        if due_date is not None:
            body["due_date"] = due_date
        target, target_source = resolve_gitlab_target(
            args.target,
            args.binding,
            dry_run=mode == ActionMode.OFFLINE,
            gitlab_selection=GitLabSelection.from_args(args),
        )
        target_kind, reference, selector = _select_target(
            target, args, KIND_GITLAB_MILESTONE
        )
        plan = ActionPlan(
            kind=KIND_GITLAB_MILESTONE,
            operation=OP_CLOSE_OUT,
            origin=target.gitlab.url,
            target_kind=target_kind,
            target_reference=reference,
            target_file=str(target.source_file),
            target_source=f"{target_source};{selector}",
            body=dict(body),
            resource_id=milestone_id,
            revision=args.revision,
            routing=target.routing,
        )
        state.plan = plan
        if mode == ActionMode.OFFLINE:
            digest = _close_out_plan_digest(plan, None)
            report = _result(plan, DRY_RUN, phase="OFFLINE_PLAN", mutated=False)
            report["plan_digest"] = digest
            report["plan"] = _close_out_public_plan(plan, None, digest)
            state.report = report
            return _emit_combo(state.report, args)

        if mode == ActionMode.APPLY and not args.confirm_plan:
            raise ActionError(_ERROR_CONFIRM_PLAN_MISMATCH)

        WorkflowExecutor(
            state,
            Callbacks(
                [GitLabAuth(GitLabAuthAction(target, args.timeout, args.revision))]
            ),
        ).run()
        service = state.gitlab
        snapshot = capture_close_out_snapshot(
            service.api,
            service.session,
            plan.target_kind,
            service.target_id,
            milestone_id,
            allow_open_issues=allow_open,
        )
        digest = _close_out_plan_digest(plan, snapshot)
        session = service.session
        if mode == ActionMode.LIVE_PLAN:
            state.phase = "LIVE_PLAN"
            report = _result(
                plan,
                PLANNED,
                phase=state.phase,
                mutated=False,
                identity=state.access.get("identity"),
                verified_target=state.access.get("target"),
                credential_source=session.credential_source,
                credential_digest=session.credential_digest,
                skill=copy_json(session.skill),
                readback={"verified": True, "close_out_snapshot": snapshot},
            )
            report["plan_digest"] = digest
            report["plan"] = _close_out_public_plan(plan, snapshot, digest)
            report["tested_revision"] = _verified_skill_revision(session)
            state.report = report
            return _emit_combo(state.report, args)

        if args.confirm_plan != digest:
            raise ActionError(_ERROR_CONFIRM_PLAN_MISMATCH)
        plan.verified_target_id(session, state.access)
        close_cb = CloseOutMilestone(action=plan, snapshot=snapshot)
        executed_close.append(close_cb)
        WorkflowExecutor(state, Callbacks([close_cb])).run()
        report = _build_close_out_report(plan, close_cb)
        report["plan_digest"] = digest
        report["plan"] = _close_out_public_plan(plan, snapshot, digest)
        state.report = report
        return _emit_combo(state.report, args)
    except Exception as exc:  # noqa: BLE001 - structured command boundary
        if plan is None:
            return GitLabWorkflow(state).failure(exc)
        digest = _close_out_plan_digest(plan, snapshot)
        reason = (
            sanitize(str(exc), 240)
            if isinstance(
                exc, (ActionError, GitLabAPIError, OSError, ValueError, RuntimeError)
            )
            else "unexpected_runtime_failure"
        )
        cleanup_errors = [
            {"source": f"cleanup.{failure['callback']}", "reason": failure["reason"]}
            for failure in state.cleanup_failures
        ]
        data = state.report or (
            _build_close_out_report(plan, executed_close[0])
            if state.operation_completed
            else _result(
                plan,
                BLOCKED,
                phase=state.phase,
                mutated=state.mutated,
                readback={"verified": False},
                cleanup={
                    "status": "BLOCKED" if state.mutated is None else "NOT_APPLICABLE",
                    "reason": (
                        "write_outcome_unverified"
                        if state.mutated is None
                        else "no_write_attempted"
                    ),
                },
            )
        )
        data["plan_digest"] = digest
        data["plan"] = _close_out_public_plan(plan, snapshot, digest)
        _retain_failure(
            data,
            {"source": state.failure_source, "reason": reason},
            cleanup_errors,
        )
        _retain_failure_identity(data, state.session, state.access or None)
        return _emit_failure(
            args, data, plan.kind, state.failure_source, reason, state.started
        )
