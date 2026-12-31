"""Zero-dependency option and contract constants for GitLab combo operations.

Why this module exists:
    ``catalog.py``, ``gitlab_combos.py``, ``gitlab_resource_read.py``, and
    ``tools/check_live_acceptance.py`` share the canonical schema path,
    operation names, status filters, and safety bounds for GitLab atomic reads
    and packed combos without introducing circular imports.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

GITLAB_COMBO_SCHEMA: Final[str] = "schemas/results/gitlab-combo.schema.json"
GITLAB_COMBO_RESULT_SCHEMA: Final[str] = "results/gitlab-combo.schema.json"
KIND_GITLAB_PIPELINE: Final[str] = "gitlab_pipeline"
KIND_GITLAB_JOB: Final[str] = "gitlab_job"
KIND_GITLAB_MERGE_REQUEST: Final[str] = "gitlab_merge_request"
KIND_GITLAB_MILESTONE: Final[str] = "gitlab_milestone"
OP_LIST: Final[str] = "list"
OP_TRACE: Final[str] = "trace"
OP_TRIAGE: Final[str] = "triage"
OP_AUDIT: Final[str] = "audit"
OP_DISCUSSIONS: Final[str] = "discussions"
OP_CLOSE_OUT: Final[str] = "close-out"
PIPELINE_LIST_STATUSES: Final[tuple[str, ...]] = (
    "created",
    "waiting_for_resource",
    "preparing",
    "pending",
    "running",
    "success",
    "failed",
    "canceled",
    "skipped",
    "manual",
    "scheduled",
)
DEFAULT_TRACE_LINES: Final[int] = 80
MAX_TRACE_LINES: Final[int] = 500
DEFAULT_TRIAGE_MAX_JOBS: Final[int] = 5
MAX_TRIAGE_MAX_JOBS: Final[int] = 10
DEFAULT_AUDIT_LIMIT: Final[int] = 10
MAX_AUDIT_LIMIT: Final[int] = 20
MR_PIPELINE_SCAN_LIMIT: Final[int] = 20
LINES_RANGE_ERROR: Final[str] = "lines_must_be_between_1_and_500"
MAX_JOBS_RANGE_ERROR: Final[str] = "max_jobs_must_be_between_1_and_10"
AUDIT_LIMIT_RANGE_ERROR: Final[str] = "audit_limit_must_be_between_1_and_20"


class MRAuditBlocker(StrEnum):
    """Canonical merge-readiness blocker tokens emitted by ``gitlab_mr.py audit``.

    .. attribute :: MR_IS_DRAFT
        :type: str

        Merge request is marked as draft.

    .. attribute :: MR_NOT_OPENED
        :type: str

        Merge request state is not ``opened``.

    .. attribute :: MR_NOT_MERGEABLE
        :type: str

        Merge request cannot currently be merged cleanly.

    .. attribute :: HEAD_PIPELINE_FAILED
        :type: str

        Latest head pipeline finished in a failed state.

    .. attribute :: HEAD_PIPELINE_NOT_PASSED
        :type: str

        Latest head pipeline has not succeeded.

    .. attribute :: FAILED_JOBS_PRESENT
        :type: str

        One or more jobs in the head pipeline failed.

    .. attribute :: UNRESOLVED_DISCUSSIONS
        :type: str

        One or more resolvable review discussions remain unresolved.

    .. attribute :: DISCUSSIONS_TRUNCATED
        :type: str

        Discussion listing reached the bounded limit without full scan.
    """

    MR_IS_DRAFT = "mr_is_draft"
    MR_NOT_OPENED = "mr_not_opened"
    MR_NOT_MERGEABLE = "mr_not_mergeable"
    HEAD_PIPELINE_FAILED = "head_pipeline_failed"
    HEAD_PIPELINE_NOT_PASSED = "head_pipeline_not_passed"
    FAILED_JOBS_PRESENT = "failed_jobs_present"
    UNRESOLVED_DISCUSSIONS = "unresolved_discussions"
    DISCUSSIONS_TRUNCATED = "discussions_truncated"


MR_AUDIT_BLOCKERS: Final[tuple[str, ...]] = tuple(
    blocker.value for blocker in MRAuditBlocker
)
GITLAB_COMBO_READ_OPERATIONS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        (KIND_GITLAB_PIPELINE, OP_LIST),
        (KIND_GITLAB_PIPELINE, OP_TRIAGE),
        (KIND_GITLAB_JOB, OP_TRACE),
        (KIND_GITLAB_MERGE_REQUEST, OP_AUDIT),
    }
)
GITLAB_COMBO_MUTATING_OPERATIONS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        (KIND_GITLAB_MILESTONE, OP_CLOSE_OUT),
    }
)
GITLAB_COMBO_OPERATIONS: Final[frozenset[tuple[str, str]]] = (
    GITLAB_COMBO_READ_OPERATIONS | GITLAB_COMBO_MUTATING_OPERATIONS
)

__all__ = [
    "AUDIT_LIMIT_RANGE_ERROR",
    "DEFAULT_AUDIT_LIMIT",
    "DEFAULT_TRACE_LINES",
    "DEFAULT_TRIAGE_MAX_JOBS",
    "GITLAB_COMBO_MUTATING_OPERATIONS",
    "GITLAB_COMBO_OPERATIONS",
    "GITLAB_COMBO_READ_OPERATIONS",
    "GITLAB_COMBO_RESULT_SCHEMA",
    "GITLAB_COMBO_SCHEMA",
    "KIND_GITLAB_JOB",
    "KIND_GITLAB_MERGE_REQUEST",
    "KIND_GITLAB_MILESTONE",
    "KIND_GITLAB_PIPELINE",
    "LINES_RANGE_ERROR",
    "MAX_AUDIT_LIMIT",
    "MAX_JOBS_RANGE_ERROR",
    "MAX_TRACE_LINES",
    "MAX_TRIAGE_MAX_JOBS",
    "MR_AUDIT_BLOCKERS",
    "MR_PIPELINE_SCAN_LIMIT",
    "OP_AUDIT",
    "OP_CLOSE_OUT",
    "OP_DISCUSSIONS",
    "OP_LIST",
    "OP_TRACE",
    "OP_TRIAGE",
    "PIPELINE_LIST_STATUSES",
    "MRAuditBlocker",
    "is_gitlab_combo_operation",
]


def is_gitlab_combo_operation(kind: str, operation: object) -> bool:
    """Return whether ``(kind, operation)`` is a declared GitLab combo operation.

    :param kind: Registered GitLab result kind.
    :param operation: Candidate verb name or ``None``.
    :returns: ``True`` when ``(kind, operation)`` uses ``gitlab-combo.schema.json``.
    """
    return isinstance(operation, str) and (kind, operation) in GITLAB_COMBO_OPERATIONS
