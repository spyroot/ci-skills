"""Unit, schema, CLI, combo, and wrong-argument tests for GitLab combos.

Why this suite exists:
    Verifies atomic GitLab read callbacks (:class:`ListPipelines`,
    :class:`ReadJobTrace`, :class:`ReadMRDiscussions`, ``gitlab_issue.py list --milestone``),
    all three packed combos (:class:`TriagePipeline`, :class:`AuditMergeRequest`,
    :class:`CloseOutMilestone`), multi-step ``WorkflowExecutor`` / ``DeferredCallback``
    composition, ``gitlab-combo.schema.json`` metaschema + negative fixtures, and
    wrong-argument crash/usage hardening across the CLI surface.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Final, Optional

import pytest
from conftest import import_script_module
from jsonschema import Draft202012Validator, ValidationError
from lib.python.core.json_types import JSONObject
from lib.python.core.project_binding import TARGET_ENV
from test_gitlab_actions import FakeAPI

SCHEMA = import_script_module("lib.python.core.schema")
CATALOG = import_script_module("lib.python.core.catalog")
ENDPOINTS = import_script_module("lib.python.core.endpoints")
CLI = import_script_module("lib.python.core.cli")
REPORT = import_script_module("lib.python.core.report")
TARGET = import_script_module("lib.python.core.target")
COMBO_OPTIONS = import_script_module("lib.python.core.gitlab.combo_options")
COMBOS = import_script_module("lib.python.core.gitlab.gitlab_combos")
READ = import_script_module("lib.python.core.gitlab.gitlab_resource_read")
API = import_script_module("lib.python.core.gitlab.gitlab_api")
ACTIONS = import_script_module("lib.python.core.gitlab.gitlab_actions")
GITLAB_ACTION = import_script_module("lib.python.core.gitlab.gitlab_action")
PIPELINE_CMD = import_script_module("gitlab_pipeline")
JOB_CMD = import_script_module("gitlab_job")
MR_CMD = import_script_module("gitlab_mr")
ISSUE_CMD = import_script_module("gitlab_issue")
MILESTONE_CMD = import_script_module("gitlab_milestone")
STATUS = import_script_module("lib.python.sys.status")
EXECUTOR = import_script_module("lib.python.core.executor")
CALLBACKS = import_script_module("lib.python.core.abstract.callbacks")
DEFERRED = import_script_module("lib.python.core.abstract.callback")
CALLBACK_STATE = import_script_module("lib.python.core.gitlab.callback")
SESSION = import_script_module("lib.python.core.gitlab.gitlab_session")

COMBO_SCHEMA_REL: Final[str] = COMBO_OPTIONS.GITLAB_COMBO_RESULT_SCHEMA
READ_SCHEMA_REL: Final[str] = READ.GITLAB_RESOURCE_READ_SCHEMA.removeprefix("schemas/")
GITLAB_HOST: Final[str] = "gitlab.example.test"
GITLAB_ORIGIN: Final[str] = f"https://{GITLAB_HOST}"
PROJECT_PATH: Final[str] = "team/repo"
GROUP_PATH: Final[str] = "team"
PROJECT_ID: Final[int] = 42
GROUP_ID: Final[int] = 7
REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
BIN_DIR: Final[Path] = REPO_ROOT / "ci-skills" / "bin"


class ComboFakeAPI(FakeAPI):
    """Fake GitLab API adding ``get_text`` support for job traces."""

    def __init__(self, responses=None, *, traces=None) -> None:
        super().__init__(responses or {})
        self.traces: dict[str, object] = dict(traces or {})

    def get_text(self, session, endpoint: str) -> str:
        """Return a canned trace string or raise a canned exception."""
        self.calls.append(("GET_TEXT", endpoint, None))
        value = self.traces.get(endpoint)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise API.GitLabAPIError(f"missing_trace:{endpoint}")
        return str(value)


class SessionCheckingComboFakeAPI(ComboFakeAPI):
    """ComboFakeAPI that asserts exact bound-session identity on every API call."""

    def __init__(self, expected_session, responses=None, *, traces=None) -> None:
        super().__init__(responses or {}, traces=traces)
        self.expected_session = expected_session

    def get_json(self, session, endpoint: str):
        assert session is self.expected_session
        return super().get_json(session, endpoint)

    def get_text(self, session, endpoint: str) -> str:
        assert session is self.expected_session
        return super().get_text(session, endpoint)

    def put_json(self, session, endpoint: str, body):
        assert session is self.expected_session
        return super().put_json(session, endpoint, body)


def _write_target(tmp_path: Path, *, include_group: bool = False) -> Path:
    token = tmp_path / "gitlab.token"
    token.write_text("glpat-test-token\n", encoding="utf-8")
    token.chmod(0o600)
    target = tmp_path / "target.toml"
    lines = [
        "[gitlab]",
        f'url = "{GITLAB_ORIGIN}"',
        f'token_file = "{token}"',
    ]
    if include_group:
        lines.append(f'group = "{GROUP_PATH}"')
    else:
        lines.append(f'project = "{PROJECT_PATH}"')
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def _access_payload(*, target_kind: str = "project") -> JSONObject:
    target_id = PROJECT_ID if target_kind == "project" else GROUP_ID
    full_path = PROJECT_PATH if target_kind == "project" else GROUP_PATH
    return {
        "status": STATUS.PASS,
        "identity": {
            "id": 9,
            "username": "ci-bot",
            "web_url": f"{GITLAB_ORIGIN}/ci-bot",
        },
        "target": {
            "kind": target_kind,
            "id": target_id,
            "full_path": full_path,
            "web_url": f"{GITLAB_ORIGIN}/{full_path}",
        },
    }


def _make_session(
    tmp_path: Path, *, target_kind: str = "project"
) -> SESSION.BoundGitLabSession:
    target = _write_target(tmp_path, include_group=target_kind == "group")
    return SESSION.BoundGitLabSession(
        origin=GITLAB_ORIGIN,
        host=GITLAB_HOST,
        target_kind=target_kind,
        target_reference=PROJECT_PATH if target_kind == "project" else GROUP_PATH,
        target_source="test",
        target_file=target,
        credential_source="target:gitlab.token_file",
        credential_digest="a" * 64,
        execution_host="test-host",
        skill={
            "name": "ci-skills",
            "revision": {"value": "1" * 40, "verified": True},
        },
        environment={},
    )


def _patch_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    api: ComboFakeAPI,
    *,
    target_kind: str = "project",
) -> Path:
    target = _write_target(tmp_path, include_group=target_kind == "group")
    monkeypatch.setenv(TARGET_ENV, str(target))
    monkeypatch.setattr(
        GITLAB_ACTION,
        "check_gitlab_operation_access",
        lambda session, api_client=None: _access_payload(target_kind=target_kind),
    )
    monkeypatch.setattr(GITLAB_ACTION, "GlabAPIClient", lambda timeout=25: api)
    return target


def _validate_combo(report: JSONObject) -> None:
    SCHEMA.specification_validator(COMBO_SCHEMA_REL).validate(report)


def _validate_read(report: JSONObject) -> None:
    SCHEMA.specification_validator(READ_SCHEMA_REL).validate(report)


def _sample_pipeline(
    pid: int = 301, *, status: str = "failed", ref: str = "main"
) -> JSONObject:
    return {
        "id": pid,
        "iid": 11,
        "status": status,
        "ref": ref,
        "sha": "a" * 40,
        "source": "push",
        "created_at": "2026-12-20T10:00:00Z",
        "updated_at": "2026-12-20T10:05:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/pipelines/{pid}",
    }


def _sample_job(
    jid: int = 901,
    *,
    name: str = "unit-tests",
    stage: str = "test",
    status: str = "failed",
    runner: Optional[JSONObject] = None,
) -> JSONObject:
    payload: JSONObject = {
        "id": jid,
        "name": name,
        "stage": stage,
        "status": status,
        "failure_reason": "script_failure",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/jobs/{jid}",
    }
    if runner is not None:
        payload["runner"] = runner
    return payload


def _sample_mr(
    iid: int = 12,
    *,
    state: str = "opened",
    draft: bool = False,
    merge_status: str = "can_be_merged",
    detailed_merge_status: str = "mergeable",
) -> JSONObject:
    return {
        "id": 500 + iid,
        "iid": iid,
        "title": f"MR !{iid}",
        "state": state,
        "draft": draft,
        "source_branch": f"feat/{iid}",
        "target_branch": "main",
        "author": {"username": "dev"},
        "milestone": None,
        "merge_status": merge_status,
        "detailed_merge_status": detailed_merge_status,
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/merge_requests/{iid}",
    }


def _sample_milestone(
    mid: int = 77,
    *,
    title: str = "Release 2.0",
    state: str = "active",
    start_date: Optional[str] = "2026-12-01",
    due_date: Optional[str] = "2026-12-31",
) -> JSONObject:
    return {
        "id": mid,
        "iid": 3,
        "title": title,
        "state": state,
        "start_date": start_date,
        "due_date": due_date,
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/milestones/3",
        "description": "milestone body",
    }


def _sample_issue(iid: int = 5, *, state: str = "opened") -> JSONObject:
    return {
        "id": 800 + iid,
        "iid": iid,
        "title": f"Issue #{iid}",
        "state": state,
        "labels": ["bug"],
        "author": {"username": "dev"},
        "milestone": {"id": 77, "title": "Release 2.0"},
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/issues/{iid}",
    }


# ---------------------------------------------------------------------------
# 1. combo_options.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "operation", "expected"),
    [
        ("gitlab_pipeline", "list", True),
        ("gitlab_pipeline", "triage", True),
        ("gitlab_job", "trace", True),
        ("gitlab_merge_request", "audit", True),
        ("gitlab_milestone", "close-out", True),
        ("gitlab_pipeline", "get", False),
        ("gitlab_pipeline", "start", False),
        ("gitlab_job", "list", False),
        ("gitlab_merge_request", "list", False),
        ("gitlab_milestone", "update", False),
        ("gitlab_pipeline", None, False),
        ("gitlab_pipeline", 123, False),
        ("unknown_kind", "triage", False),
    ],
)
def test_is_gitlab_combo_operation(
    kind: str, operation: object, expected: bool
) -> None:
    """Confirm combo_options predicate classifies all declared and non-declared pairs."""
    assert COMBO_OPTIONS.is_gitlab_combo_operation(kind, operation) is expected


# ---------------------------------------------------------------------------
# 2. Schema metaschema & negative fixture validation
# ---------------------------------------------------------------------------


def test_combo_schema_metaschema_and_negative_fixtures() -> None:
    """Validate gitlab-combo.schema.json metaschema and reject malformed fixtures."""
    schema_path = REPO_ROOT / "ci-skills" / COMBO_OPTIONS.GITLAB_COMBO_SCHEMA
    raw_schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(raw_schema)

    base_valid: JSONObject = {
        "schema_version": "1.0",
        "kind": "gitlab_pipeline",
        "operation": "list",
        "status": "DRY_RUN",
        "phase": "OFFLINE_PLAN",
        "captured_at": "2026-12-20T10:00:00Z",
        "mutated": False,
        "origin": GITLAB_ORIGIN,
        "target": {"kind": "project", "reference": PROJECT_PATH},
        "target_file": "path:abc",
        "target_source": "env",
        "plan_digest": "a" * 64,
        "plan": {
            "operation": "list",
            "target_kind": "project",
            "target_reference": PROJECT_PATH,
            "resource_id": None,
            "project_ids": None,
            "confirmation_ready": True,
            "fields": ["limit"],
            "body_sha256": "b" * 64,
            "plan_digest": "a" * 64,
            "one_time_sink_required": False,
        },
        "records": [],
        "errors": [],
        "summary": {"record_count": 0, "error_count": 0},
    }
    _validate_combo(base_valid)

    bad_extra = deepcopy(base_valid)
    bad_extra["unexpected_field"] = True
    with pytest.raises(ValidationError):
        _validate_combo(bad_extra)

    bad_op = deepcopy(base_valid)
    bad_op["operation"] = "delete"
    with pytest.raises(ValidationError):
        _validate_combo(bad_op)

    bad_digest = deepcopy(base_valid)
    bad_digest["plan_digest"] = "not-a-sha256"
    with pytest.raises(ValidationError):
        _validate_combo(bad_digest)

    pass_mr_audit: JSONObject = {
        **deepcopy(base_valid),
        "kind": "gitlab_merge_request",
        "operation": "audit",
        "status": "PASS",
        "phase": "READ",
        "tested_revision": "1" * 40,
        "identity": {
            "id": 9,
            "username": "ci-bot",
            "web_url": f"{GITLAB_ORIGIN}/ci-bot",
        },
        "verified_target": {
            "kind": "project",
            "id": PROJECT_ID,
            "full_path": PROJECT_PATH,
            "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}",
        },
        "credential_source": "target:gitlab.token_file",
        "credential_digest": "sha256:" + "a" * 64,
        "skill": {
            "algorithm": "sha256-tree-v1",
            "consuming_project": {"commit": None, "source": None},
            "digest": "c" * 64,
            "functional_digest": "d" * 64,
            "file_count": 10,
            "revision": {"source": "git_head", "value": "1" * 40, "verified": True},
        },
        "readback": {
            "verified": True,
            "target_id": PROJECT_ID,
            "record_count": 1,
            "truncated": False,
        },
        "records": [
            {
                "mr": READ.normalize_merge_request(_sample_mr()),
                "head_pipeline": None,
                "failed_job_ids": [],
                "discussion_count": 0,
                "unresolved_discussions": 0,
                "discussions_truncated": False,
                "ready_to_merge": True,
                "blockers": [],
            }
        ],
        "summary": {"record_count": 1, "error_count": 0},
    }
    pass_mr_audit["plan"]["operation"] = "audit"
    _validate_combo(pass_mr_audit)

    bad_blocker = deepcopy(pass_mr_audit)
    bad_blocker["records"][0]["blockers"] = [""]
    with pytest.raises(ValidationError) as exc_info:
        _validate_combo(bad_blocker)
    assert list(exc_info.value.path) == ["records", 0]
    assert any("blockers" in list(sub.path) for sub in exc_info.value.context)

    close_out_record: JSONObject = {
        "action": "APPLIED",
        "verified": True,
        "mutated": True,
        "reconciled": False,
        "milestone_id": 77,
        "title": "Release 2.0",
        "state": "closed",
        "start_date": "2026-12-01",
        "due_date": "2026-12-31",
        "open_issue_count": 0,
        "open_issues_truncated": False,
        "allow_open_issues": False,
    }
    pass_close_out: JSONObject = {
        **deepcopy(pass_mr_audit),
        "kind": "gitlab_milestone",
        "operation": "close-out",
        "phase": "APPLY",
        "mutated": True,
        "result_action": "APPLIED",
        "cleanup": {"status": "NOT_APPLICABLE"},
        "records": [deepcopy(close_out_record)],
        "readback": deepcopy(close_out_record),
    }
    pass_close_out["plan"]["operation"] = "close-out"
    pass_close_out["plan"]["resource_id"] = 77
    _validate_combo(pass_close_out)

    bad_pass_record_active = deepcopy(pass_close_out)
    bad_pass_record_active["records"][0]["state"] = "active"
    with pytest.raises(ValidationError):
        _validate_combo(bad_pass_record_active)

    bad_pass_readback_active = deepcopy(pass_close_out)
    bad_pass_readback_active["readback"]["state"] = "active"
    with pytest.raises(ValidationError):
        _validate_combo(bad_pass_readback_active)

    partial_close_out_active = deepcopy(pass_close_out)
    partial_close_out_active["status"] = "PARTIAL"
    partial_close_out_active["records"][0]["state"] = "active"
    partial_close_out_active["records"][0]["verified"] = False
    partial_close_out_active["readback"]["state"] = "active"
    partial_close_out_active["readback"]["verified"] = False
    partial_close_out_active["errors"] = [
        {"source": "readback", "reason": "milestone_not_closed"}
    ]
    partial_close_out_active["summary"] = {"record_count": 1, "error_count": 1}
    _validate_combo(partial_close_out_active)


# ---------------------------------------------------------------------------
# 3. Atomic A: gitlab_pipeline.py list + gitlab_issue.py list --milestone
# ---------------------------------------------------------------------------


def test_pipeline_list_dry_run_live_human_and_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercise gitlab_pipeline.py list offline, live (truncated & exact), human, receipt."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    rc = PIPELINE_CMD.main(
        [
            "list",
            "--ref",
            "main",
            "--status",
            "failed",
            "--limit",
            "5",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    _validate_combo(dry)
    assert dry["status"] == STATUS.DRY_RUN
    assert set(dry["plan"]["fields"]) == {"limit", "ref", "status"}

    api = ComboFakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines?ref=main&status=failed&per_page=3&page=1",
            ): [
                [_sample_pipeline(302), _sample_pipeline(301), _sample_pipeline(300)],
                [_sample_pipeline(302), _sample_pipeline(301), _sample_pipeline(300)],
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api)
    receipt_path = tmp_path / "pipeline-list.json"
    rc = PIPELINE_CMD.main(
        [
            "list",
            "--ref",
            "main",
            "--status",
            "failed",
            "--limit",
            "2",
            "--receipt-out",
            str(receipt_path),
            "--json",
        ]
    )
    assert rc == 0
    live = json.loads(capsys.readouterr().out)
    _validate_combo(live)
    assert live["status"] == STATUS.PASS
    assert live["mutated"] is False
    assert live["readback"]["record_count"] == 2
    assert live["readback"]["truncated"] is True
    assert [r["id"] for r in live["records"]] == [302, 301]
    assert receipt_path.exists()
    _validate_combo(json.loads(receipt_path.read_text(encoding="utf-8")))

    rc = PIPELINE_CMD.main(
        ["list", "--ref", "main", "--status", "failed", "--limit", "2", "--human"]
    )
    assert rc == 0
    human = capsys.readouterr().out
    assert "PASS  gitlab_pipeline list" in human
    assert "#302 [failed]" in human
    assert "Truncated: true" in human


def test_pipeline_list_and_legacy_reject_unrelated_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject cross-verb flags on gitlab_pipeline.py list/triage and get/start/watch."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    for argv, expected_reason in [
        (
            ["list", "--pipeline-id", "12", "--dry-run", "--json"],
            "list_rejects_triage_options",
        ),
        (
            ["list", "--max-jobs", "2", "--dry-run", "--json"],
            "list_rejects_triage_options",
        ),
        (
            ["list", "--variable", "A=1", "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (["list", "--apply", "--json"], "read_operation_rejects_apply_options"),
        (
            ["triage", "--limit", "5", "--dry-run", "--json"],
            "triage_rejects_list_options",
        ),
        (
            ["get", "--pipeline-id", "12", "--status", "failed", "--dry-run", "--json"],
            "pipeline_combo_option_requires_list_or_triage",
        ),
        (
            ["start", "--limit", "5", "--dry-run", "--json"],
            "pipeline_combo_option_requires_list_or_triage",
        ),
    ]:
        rc = PIPELINE_CMD.main(argv)
        assert rc == 2
        out = json.loads(capsys.readouterr().out)
        assert out["status"] == STATUS.BLOCKED
        assert expected_reason in out["errors"][0]["reason"]


def test_issue_list_milestone_filter_and_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Support --milestone on gitlab_issue.py list and reject it on get/open-bug."""
    api = ComboFakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/issues?state=opened&milestone=Release+2.0&per_page=21&page=1",
            ): [[_sample_issue(5)]],
        }
    )
    _patch_live(monkeypatch, tmp_path, api)

    rc = ISSUE_CMD.main(["list", "--milestone", "Release 2.0", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    _validate_read(out)
    assert "milestone" in out["plan"]["fields"]
    assert [r["iid"] for r in out["records"]] == [5]

    rc = ISSUE_CMD.main(
        ["get", "--issue-iid", "5", "--milestone", "Release 2.0", "--json"]
    )
    assert rc == 2
    assert (
        "get_rejects_list_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    rc = ISSUE_CMD.main(
        [
            "open-bug",
            "--title",
            "Bug",
            "--milestone",
            "Release 2.0",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 2
    assert (
        "open-bug_rejects_read_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )


# ---------------------------------------------------------------------------
# 4. Atomic B: gitlab_job.py trace
# ---------------------------------------------------------------------------


def test_job_trace_ansi_strip_redaction_bounds_and_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Read job trace with ANSI stripping, secret redaction, line bounds, and verb guards."""
    fake_pat = "-".join(("glpat", "supersecret1234567890"))  # noqa: FLY002 - synthetic fixture avoids gitleaks match
    raw_trace = f"\x1b[31mERROR line 1\x1b[0m\r\n{fake_pat}\nline 3\nline 4\n"
    api = ComboFakeAPI(traces={f"projects/{PROJECT_ID}/jobs/901/trace": raw_trace})
    _patch_live(monkeypatch, tmp_path, api)

    # Dry run
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gitlab_job.py",
            "trace",
            "--job-id",
            "901",
            "--lines",
            "3",
            "--dry-run",
            "--json",
        ],
    )
    assert JOB_CMD.main() == 0
    dry = json.loads(capsys.readouterr().out)
    _validate_combo(dry)
    assert dry["status"] == STATUS.DRY_RUN

    # Live trace bounded to last 3 lines
    receipt = tmp_path / "job-trace.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gitlab_job.py",
            "trace",
            "--job-id",
            "901",
            "--lines",
            "3",
            "--receipt-out",
            str(receipt),
            "--json",
        ],
    )
    assert JOB_CMD.main() == 0
    out = json.loads(capsys.readouterr().out)
    _validate_combo(out)
    rec = out["records"][0]
    assert rec["job_id"] == 901
    assert rec["total_lines"] == 4
    assert rec["line_count"] == 3
    assert rec["truncated"] is True
    assert fake_pat not in "\n".join(rec["lines"])
    assert "\x1b" not in "\n".join(rec["lines"])
    assert rec["lines"][-1] == "line 4"
    assert receipt.exists()

    # Human mode
    monkeypatch.setattr(
        sys,
        "argv",
        ["gitlab_job.py", "trace", "--job-id", "901", "--lines", "2", "--human"],
    )
    assert JOB_CMD.main() == 0
    human = capsys.readouterr().out
    assert "PASS  gitlab_job trace" in human
    assert "job=901 lines=2/4" in human

    # Out-of-range lines rejected
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gitlab_job.py",
            "trace",
            "--job-id",
            "901",
            "--lines",
            "501",
            "--dry-run",
            "--json",
        ],
    )
    assert JOB_CMD.main() == 2
    assert (
        "lines_must_be_between_1_and_500"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    # Unrelated trace flags rejected on get/list
    monkeypatch.setattr(
        sys, "argv", ["gitlab_job.py", "list", "--job-id", "901", "--dry-run", "--json"]
    )
    assert JOB_CMD.main() == 2
    assert (
        "list_rejects_trace_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    # Unrelated list flags rejected on trace
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gitlab_job.py",
            "trace",
            "--job-id",
            "901",
            "--name-glob",
            "build*",
            "--dry-run",
            "--json",
        ],
    )
    assert JOB_CMD.main() == 2
    assert (
        "trace_rejects_unrelated_job_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )


# ---------------------------------------------------------------------------
# 5. Combo 1: gitlab_pipeline.py triage
# ---------------------------------------------------------------------------


def test_pipeline_triage_latest_and_explicit_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Triage latest failed pipeline and explicit --pipeline-id including trace error fallback."""
    api = ComboFakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines?ref=main&status=failed&per_page=2&page=1",
            ): [[_sample_pipeline(301, status="failed", ref="main")]],
            ("GET", f"projects/{PROJECT_ID}/pipelines/301"): [
                _sample_pipeline(301, status="failed", ref="main")
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/301/jobs?scope%5B%5D=failed&per_page=3&page=1",
            ): [
                [
                    _sample_job(
                        901,
                        name="build",
                        stage="build",
                        runner={"id": 74, "description": "ocp-runner"},
                    ),
                    _sample_job(902, name="lint", stage="test", runner=None),
                    _sample_job(903, name="e2e", stage="test"),
                ],
                [
                    _sample_job(
                        901,
                        name="build",
                        stage="build",
                        runner={"id": 74, "description": "ocp-runner"},
                    ),
                    _sample_job(902, name="lint", stage="test", runner=None),
                    _sample_job(903, name="e2e", stage="test"),
                ],
            ],
        },
        traces={
            f"projects/{PROJECT_ID}/jobs/901/trace": "\x1b[32mstep ok\x1b[0m\nfatal: boom\n",
            f"projects/{PROJECT_ID}/jobs/902/trace": API.GitLabAPIError("provider_404"),
        },
    )
    _patch_live(monkeypatch, tmp_path, api)

    # Latest failed pipeline on main
    rc = PIPELINE_CMD.main(
        ["triage", "--ref", "main", "--max-jobs", "2", "--lines", "10", "--json"]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    _validate_combo(out)
    triage = out["records"][0]
    assert triage["pipeline"]["id"] == 301
    assert triage["failed_job_count"] == 2
    assert triage["failed_jobs_truncated"] is True
    assert triage["failed_jobs"][0]["runner_id"] == 74
    assert triage["failed_jobs"][0]["runner_description"] == "ocp-runner"
    assert triage["failed_jobs"][0]["trace"]["lines"] == ["step ok", "fatal: boom"]
    # Job 902 had trace HTTP 403 -> gracefully degraded to trace=None without failing triage
    assert triage["failed_jobs"][1]["trace"] is None

    # Explicit pipeline ID + human output
    rc = PIPELINE_CMD.main(
        ["triage", "--pipeline-id", "301", "--max-jobs", "2", "--human"]
    )
    assert rc == 0
    human = capsys.readouterr().out
    assert "PASS  gitlab_pipeline triage" in human
    assert "pipeline=301 [failed] failed_jobs=2" in human
    assert "job=901 build [build]" in human

    # Empty pipeline list -> BLOCKED no_matching_pipeline
    empty_api = ComboFakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines?ref=empty&status=failed&per_page=2&page=1",
            ): [[]],
        }
    )
    _patch_live(monkeypatch, tmp_path, empty_api)
    rc = PIPELINE_CMD.main(["triage", "--ref", "empty", "--json"])
    assert rc == 2
    assert (
        "no_matching_pipeline"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )


# ---------------------------------------------------------------------------
# 6. Combo 2: gitlab_mr.py audit
# ---------------------------------------------------------------------------


def test_mr_audit_ready_and_blocked_and_list_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Audit single ready MR, single blocked MR, and list-mode MRs."""
    ready_mr = _sample_mr(12)
    blocked_mr = _sample_mr(
        13,
        state="closed",
        draft=True,
        merge_status="cannot_be_merged",
        detailed_merge_status="conflict",
    )
    api = ComboFakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [ready_mr],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [
                [_sample_pipeline(401, status="success", ref="feat/12")],
                [_sample_pipeline(401, status="success", ref="feat/12")],
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [
                [{"id": "d1", "notes": [{"resolvable": True, "resolved": True}]}],
                [{"id": "d1", "notes": [{"resolvable": True, "resolved": True}]}],
            ],
            ("GET", f"projects/{PROJECT_ID}/merge_requests/13"): [blocked_mr],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/13/pipelines?per_page=20&page=1",
            ): [[_sample_pipeline(402, status="failed", ref="feat/13")]],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/402/jobs?scope%5B%5D=failed&per_page=100&page=1",
            ): [[_sample_job(991)]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/13/discussions?per_page=100&page=1",
            ): [[{"id": "d2", "notes": [{"resolvable": True, "resolved": False}]}]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=3&page=1",
            ): [[ready_mr]],
        }
    )
    _patch_live(monkeypatch, tmp_path, api)

    # Single ready MR
    rc = MR_CMD.main(["audit", "--mr-iid", "12", "--json"])
    assert rc == 0
    ready_out = json.loads(capsys.readouterr().out)
    _validate_combo(ready_out)
    rec12 = ready_out["records"][0]
    assert rec12["ready_to_merge"] is True
    assert rec12["blockers"] == []
    assert rec12["unresolved_discussions"] == 0

    # Single blocked MR with all blockers
    rc = MR_CMD.main(["audit", "--mr-iid", "13", "--json"])
    assert rc == 0
    blocked_out = json.loads(capsys.readouterr().out)
    _validate_combo(blocked_out)
    rec13 = blocked_out["records"][0]
    assert rec13["ready_to_merge"] is False
    assert set(rec13["blockers"]) == {
        "mr_is_draft",
        "mr_not_opened",
        "mr_not_mergeable",
        "head_pipeline_failed",
        "failed_jobs_present",
        "unresolved_discussions",
    }
    assert rec13["failed_job_ids"] == [991]

    # List mode + human mode
    rc = MR_CMD.main(["audit", "--state", "opened", "--limit", "2", "--human"])
    assert rc == 0
    human = capsys.readouterr().out
    assert "PASS  gitlab_merge_request audit" in human
    assert "!12 ready=true unresolved=0 blockers=none" in human

    # Reject incompatible flags
    rc = MR_CMD.main(["audit", "--mr-iid", "12", "--state", "opened", "--json"])
    assert rc == 2
    assert (
        "audit_with_mr_iid_rejects_list_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    rc = MR_CMD.main(["audit", "--title", "x", "--dry-run", "--json"])
    assert rc == 2
    assert (
        "audit_rejects_mutation_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    rc = MR_CMD.main(["audit", "--limit", "21", "--dry-run", "--json"])
    assert rc == 2
    assert (
        "audit_limit_must_be_between_1_and_20"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )


def test_build_mr_audit_record_running_pipeline_and_truncated_discussions() -> None:
    """Verify running pipeline and truncated discussions produce exact blocker tokens."""
    record = COMBOS.build_mr_audit_record(
        _sample_mr(14),
        _sample_pipeline(403, status="running"),
        [],
        100,
        0,
        True,
    )
    assert record["ready_to_merge"] is False
    assert record["blockers"] == ["head_pipeline_not_passed", "discussions_truncated"]


# ---------------------------------------------------------------------------
# 7. Combo 3: gitlab_milestone.py close-out
# ---------------------------------------------------------------------------


def test_milestone_close_out_full_lifecycle_and_open_issue_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify dry-run, live-plan, open-issue block, allow-open-issues apply, and NO_OP repeat."""
    ms_active = _sample_milestone(77, state="active")
    ms_closed = _sample_milestone(77, state="closed", due_date="2026-12-25")

    # 1) Offline dry-run
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--due-date",
            "2026-12-25",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    _validate_combo(dry)
    assert dry["status"] == STATUS.DRY_RUN
    assert dry["plan"]["confirmation_ready"] is False

    # 2) Open issue present -> live-plan succeeds with snapshot, apply BLOCKED without --allow-open-issues
    api_open = ComboFakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/milestones/77"): [
                ms_active,
                ms_active,
                ms_active,
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
            ): [
                [_sample_issue(5)],
                [_sample_issue(5)],
                [_sample_issue(5)],
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api_open)
    rc = MILESTONE_CMD.main(
        ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
    )
    assert rc == 0
    lp_open = json.loads(capsys.readouterr().out)
    _validate_combo(lp_open)
    assert lp_open["status"] == STATUS.PLANNED
    assert lp_open["plan"]["confirmation_ready"] is True
    assert lp_open["plan"]["close_out_snapshot"]["open_issue_count"] == 1
    assert lp_open["plan"]["close_out_snapshot"]["open_issue_iids"] == [5]

    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--apply",
            "--confirm-plan",
            lp_open["plan_digest"],
            "--json",
        ]
    )
    assert rc == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == STATUS.BLOCKED
    assert "milestone_has_open_issues" in blocked["errors"][0]["reason"]
    assert not any(method == "PUT" for method, _, _ in api_open.calls)

    # 3) Apply with --allow-open-issues -> APPLIED
    milestone_state = [ms_active]

    class StatefulCloseAPI(ComboFakeAPI):
        def get_json(self, session, endpoint: str):
            self.calls.append(("GET", endpoint, None))
            if endpoint == f"projects/{PROJECT_ID}/milestones/77":
                return deepcopy(milestone_state[0])
            if endpoint.startswith(f"projects/{PROJECT_ID}/milestones/77/issues?"):
                return [_sample_issue(5)]
            raise API.GitLabAPIError(f"unexpected:{endpoint}", status_code=404)

        def put_json(self, session, endpoint: str, body):
            self.calls.append(("PUT", endpoint, dict(body)))
            assert endpoint == f"projects/{PROJECT_ID}/milestones/77"
            milestone_state[0] = ms_closed
            return deepcopy(ms_closed)

    stateful = StatefulCloseAPI()
    _patch_live(monkeypatch, tmp_path, stateful)
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--due-date",
            "2026-12-25",
            "--allow-open-issues",
            "--live-plan",
            "--json",
        ]
    )
    assert rc == 0
    lp_allow = json.loads(capsys.readouterr().out)
    _validate_combo(lp_allow)

    receipt = tmp_path / "milestone-close-out.json"
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--due-date",
            "2026-12-25",
            "--allow-open-issues",
            "--apply",
            "--confirm-plan",
            lp_allow["plan_digest"],
            "--receipt-out",
            str(receipt),
            "--json",
        ]
    )
    assert rc == 0
    applied = json.loads(capsys.readouterr().out)
    _validate_combo(applied)
    assert applied["status"] == STATUS.PASS
    assert applied["result_action"] == STATUS.APPLIED
    assert applied["mutated"] is True
    assert applied["records"][0]["state"] == "closed"
    assert applied["records"][0]["due_date"] == "2026-12-25"
    assert receipt.exists()

    # 4) Repeat on already-closed matching milestone -> NO_OP (mutated=False)
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--due-date",
            "2026-12-25",
            "--allow-open-issues",
            "--live-plan",
            "--human",
        ]
    )
    assert rc == 0
    assert "PLANNED  gitlab_milestone close-out" in capsys.readouterr().out

    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--due-date",
            "2026-12-25",
            "--allow-open-issues",
            "--live-plan",
            "--json",
        ]
    )
    lp_repeat = json.loads(capsys.readouterr().out)
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--due-date",
            "2026-12-25",
            "--allow-open-issues",
            "--apply",
            "--confirm-plan",
            lp_repeat["plan_digest"],
            "--json",
        ]
    )
    assert rc == 0
    noop = json.loads(capsys.readouterr().out)
    _validate_combo(noop)
    assert noop["status"] == STATUS.PASS
    assert noop["result_action"] == STATUS.NO_OP
    assert noop["mutated"] is False


def test_milestone_close_out_group_scope_and_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify group-scoped close-out snapshot, bad digest, date order, and flag guards."""
    api = ComboFakeAPI(
        {
            ("GET", f"groups/{GROUP_ID}/milestones/77"): [
                _sample_milestone(77),
                _sample_milestone(77),
            ],
            (
                "GET",
                f"groups/{GROUP_ID}/milestones/77/issues?per_page=100&page=1",
            ): [
                [],
                [],
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api, target_kind="group")

    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--group",
            GROUP_PATH,
            "--milestone-id",
            "77",
            "--live-plan",
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    _validate_combo(out)
    assert out["target"]["kind"] == "group"
    assert out["plan"]["close_out_snapshot"]["open_issue_count"] == 0

    # Wrong confirm digest -> BLOCKED
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--group",
            GROUP_PATH,
            "--milestone-id",
            "77",
            "--apply",
            "--confirm-plan",
            "0" * 64,
            "--json",
        ]
    )
    assert rc == 2
    assert (
        "confirm_plan_mismatch"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    # Date validation
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--start-date",
            "2026-12-31",
            "--due-date",
            "2026-12-01",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 2
    assert (
        "start_date_after_due_date"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    # Non-close-out verbs reject --live-plan and --allow-open-issues
    rc = MILESTONE_CMD.main(["update", "--milestone-id", "77", "--live-plan", "--json"])
    assert rc == 2
    assert (
        "update_rejects_read_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )

    rc = MILESTONE_CMD.main(
        ["get", "--milestone-id", "77", "--allow-open-issues", "--json"]
    )
    assert rc == 2
    assert (
        "get_rejects_mutation_options"
        in json.loads(capsys.readouterr().out)["errors"][0]["reason"]
    )


# ---------------------------------------------------------------------------
# 8. Genuine Multi-Step WorkflowExecutor + DeferredCallback Combo Tests
# ---------------------------------------------------------------------------


def test_workflow_executor_chains_list_pipelines_into_triage(tmp_path: Path) -> None:
    """Chain ListPipelines -> DeferredCallback -> TriagePipeline in one WorkflowExecutor."""
    session = _make_session(tmp_path)
    api = ComboFakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines?status=failed&per_page=2&page=1",
            ): [[_sample_pipeline(301, status="failed")]],
            ("GET", f"projects/{PROJECT_ID}/pipelines/301"): [
                _sample_pipeline(301, status="failed")
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/301/jobs?scope%5B%5D=failed&per_page=6&page=1",
            ): [[_sample_job(901)]],
        },
        traces={f"projects/{PROJECT_ID}/jobs/901/trace": "trace line 1\n"},
    )
    state = CALLBACK_STATE.GitLabState(session=session)
    state.gitlab = SESSION.GitLabService(api, session, PROJECT_ID)

    def _build_triage(st: CALLBACK_STATE.GitLabState) -> COMBOS.TriagePipeline:
        pid = int(st.operation_result["records"][0]["id"])
        return COMBOS.TriagePipeline(
            action=COMBOS.ComboAction(
                kind="gitlab_pipeline",
                operation="triage",
                resource_id=pid,
                filters={"max_jobs": 5, "lines": 20},
            )
        )

    list_cb = COMBOS.ListPipelines(
        action=COMBOS.ComboAction(
            kind="gitlab_pipeline",
            operation="list",
            filters={"status": "failed", "limit": 1},
        )
    )
    EXECUTOR.WorkflowExecutor(
        state,
        CALLBACKS.Callbacks(
            [list_cb, DEFERRED.DeferredCallback(list_cb.action, _build_triage)]
        ),
    ).run()
    assert state.operation_completed is True
    assert state.operation_result["records"][0]["pipeline"]["id"] == 301
    assert state.operation_result["records"][0]["failed_jobs"][0]["trace"]["lines"] == [
        "trace line 1"
    ]


def test_workflow_executor_chains_read_mr_into_audit(tmp_path: Path) -> None:
    """Chain ReadMergeRequest -> DeferredCallback -> AuditMergeRequest in one WorkflowExecutor."""
    session = _make_session(tmp_path)
    mr12 = _sample_mr(12)
    api = ComboFakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=2&page=1",
            ): [[mr12]],
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [mr12],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [[_sample_pipeline(401, status="success")]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [[]],
        }
    )
    state = CALLBACK_STATE.GitLabState(session=session)
    state.gitlab = SESSION.GitLabService(api, session, PROJECT_ID)

    def _build_audit(st: CALLBACK_STATE.GitLabState) -> COMBOS.AuditMergeRequest:
        iid = int(st.operation_result["records"][0]["iid"])
        return COMBOS.AuditMergeRequest(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request", operation="audit", resource_id=iid
            )
        )

    list_mr_cb = READ.ReadMergeRequest(
        action=READ.ResourceReadAction(
            kind="gitlab_merge_request",
            operation="list",
            filters={"state": "opened", "limit": 1},
        )
    )
    EXECUTOR.WorkflowExecutor(
        state,
        CALLBACKS.Callbacks(
            [list_mr_cb, DEFERRED.DeferredCallback(list_mr_cb.action, _build_audit)]
        ),
    ).run()
    assert state.operation_result["records"][0]["mr"]["iid"] == 12
    assert state.operation_result["records"][0]["ready_to_merge"] is True


# ---------------------------------------------------------------------------
# 9. Wrong-argument crash hardening & usage reporting (cli.py + all CLIs)
# ---------------------------------------------------------------------------


def test_reference_py_wrong_arg_never_crashes_and_emits_json() -> None:
    """Regression test: reference.py --bogus --json exits 2 with JSON, never TypeError."""
    proc = subprocess.run(
        [sys.executable, str(BIN_DIR / "reference.py"), "--bogus-flag-xyz", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert "usage:" not in proc.stderr.lower()
    assert "--bogus-flag-xyz" not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == STATUS.BLOCKED
    assert payload["errors"][0]["reason"] == "invalid_arguments"


@pytest.mark.parametrize(
    "script_name",
    [
        "gitlab_pipeline.py",
        "gitlab_job.py",
        "gitlab_mr.py",
        "gitlab_issue.py",
        "gitlab_milestone.py",
        "access_check.py",
        "storage_report.py",
    ],
)
def test_machine_argument_parser_wrong_arg_reports_json_without_secret_echo(
    script_name: str,
) -> None:
    """Ensure wrong-argument invocations emit valid JSON on stdout without echoing secrets."""
    secret_like = "-".join(("--bogus", "secret", "glpat", "12345"))  # noqa: FLY002 - synthetic fixture avoids gitleaks match
    proc = subprocess.run(
        [sys.executable, str(BIN_DIR / script_name), secret_like, "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert "usage:" not in proc.stderr.lower()
    assert secret_like not in proc.stderr
    assert secret_like not in proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["status"] == STATUS.BLOCKED
    assert payload["errors"][0]["reason"] == "invalid_arguments"


def test_cli_failure_handles_emit_type_error_and_redacts_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Confirm cli._failure falls back to redacted JSON when emit raises TypeError/KeyError/ValueError."""
    args = CLI.parser("demo", kind="demo_kind").parse_args(["--json"])
    for exc_type in (TypeError, KeyError, ValueError):
        monkeypatch.setattr(
            CLI,
            "emit",
            lambda data, mode, out_dir=None, _exc=exc_type: (_ for _ in ()).throw(
                _exc("boom")
            ),
        )
        rc = CLI._failure(
            args,
            "demo_kind",
            "arguments",
            "invalid_arguments",
            extra={"token": "glpat-secret-value-123456"},
        )
        assert rc == 2
        raw_out = capsys.readouterr().out
        assert "glpat-secret-value-123456" not in raw_out
        payload = json.loads(raw_out)
        assert payload["status"] == STATUS.BLOCKED
        assert payload["errors"][0]["reason"] == "invalid_arguments"
        assert payload["token"] == "[REDACTED]"


def test_machine_argument_parser_error_in_process_emits_json_and_clean_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify MachineArgumentParser.error in-process emits structured JSON and no usage dump."""
    parser = CLI.MachineArgumentParser(prog="reference.py", report_kind="reference")
    parser.add_argument("--json", action="store_true")
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--bogus-flag", "--json"])
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "usage:" not in captured.err.lower()
    payload = json.loads(captured.out)
    assert payload["kind"] == "reference"
    assert payload["status"] == STATUS.BLOCKED
    assert payload["errors"] == [{"source": "arguments", "reason": "invalid_arguments"}]


# ---------------------------------------------------------------------------
# 10. Mutation-hardening tests for gitlab_combos.py
# ---------------------------------------------------------------------------


def test_combo_normalizers_and_audit_helpers_exact_contracts() -> None:
    """Verify exact bounds, field projection, and anchored error codes across all combo helpers."""
    # _parse_bounded_int
    assert (
        COMBOS._parse_bounded_int(100, "lines", default=10, maximum=100, reason="r")
        == 100
    )
    with pytest.raises(ACTIONS.ActionError, match=r"^lines_must_be_positive_integer$"):
        COMBOS._parse_bounded_int(0, "lines", default=10, maximum=100, reason="r")

    # normalize_pipeline_summary
    raw_pipe = _sample_pipeline(301)
    norm_pipe = COMBOS.normalize_pipeline_summary(raw_pipe)
    assert norm_pipe == {
        "id": 301,
        "iid": 11,
        "status": "failed",
        "ref": "main",
        "sha": "a" * 40,
        "source": "push",
        "created_at": "2026-12-20T10:00:00Z",
        "updated_at": "2026-12-20T10:05:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/pipelines/301",
    }
    no_iid = {**raw_pipe, "iid": None}
    assert COMBOS.normalize_pipeline_summary(no_iid)["iid"] is None

    with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_invalid_shape$"):
        COMBOS.normalize_pipeline_summary("bad")
    for missing in ("id", "status", "ref", "sha"):
        incomplete = {k: v for k, v in raw_pipe.items() if k != missing}
        with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_invalid_shape$"):
            COMBOS.normalize_pipeline_summary(incomplete)
    with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_iid_missing_id$"):
        COMBOS.normalize_pipeline_summary({**raw_pipe, "iid": 0})
    with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_missing_id$"):
        COMBOS.normalize_pipeline_summary({**raw_pipe, "id": 0})
    with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_status_required$"):
        COMBOS.normalize_pipeline_summary({**raw_pipe, "status": "  "})
    with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_ref_required$"):
        COMBOS.normalize_pipeline_summary({**raw_pipe, "ref": "  "})
    with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_sha_required$"):
        COMBOS.normalize_pipeline_summary({**raw_pipe, "sha": "  "})
    for opt_field in ("source", "created_at", "updated_at", "web_url"):
        with pytest.raises(
            ACTIONS.ActionError, match=rf"^pipeline_{opt_field}_invalid$"
        ):
            COMBOS.normalize_pipeline_summary({**raw_pipe, opt_field: 123})

    # normalize_job_trace
    with pytest.raises(ACTIONS.ActionError, match=r"^job_id_must_be_positive_integer$"):
        COMBOS.normalize_job_trace(0, "ok", 10)
    with pytest.raises(ACTIONS.ActionError, match=r"^lines_must_be_positive_integer$"):
        COMBOS.normalize_job_trace(1, "ok", 0)
    with pytest.raises(ACTIONS.ActionError, match=r"^lines_must_be_between_1_and_500$"):
        COMBOS.normalize_job_trace(1, "ok", 501)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_trace_invalid_shape$"):
        COMBOS.normalize_job_trace(1, 123, 10)
    default_trace = COMBOS.normalize_job_trace(
        5, "\n".join(f"l{i}" for i in range(81)), None
    )
    assert default_trace["line_count"] == 80
    assert default_trace["truncated"] is True
    cr_trace = COMBOS.normalize_job_trace(5, "\x1b]0;term-title\x07a\rb\naXX\rXXb", 4)
    assert cr_trace["lines"] == ["a", "b", "aXX", "XXb"]
    assert cr_trace["truncated"] is False
    empty_trace = COMBOS.normalize_job_trace(5, "", 5)
    assert empty_trace["lines"] == []
    assert empty_trace["total_lines"] == 0

    # normalize_failed_job_triage
    raw_job = _sample_job(901, runner={"id": 74, "description": "ocp-runner"})
    norm_job = COMBOS.normalize_failed_job_triage(raw_job, None)
    assert norm_job["failure_reason"] == "script_failure"
    assert norm_job["web_url"] == f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/jobs/901"
    no_runner = COMBOS.normalize_failed_job_triage(_sample_job(902), None)
    assert no_runner["runner_id"] is None
    assert no_runner["runner_description"] is None

    with pytest.raises(ACTIONS.ActionError, match=r"^job_invalid_shape$"):
        COMBOS.normalize_failed_job_triage("bad", None)
    for missing in ("id", "name", "stage", "status"):
        incomplete = {k: v for k, v in raw_job.items() if k != missing}
        with pytest.raises(ACTIONS.ActionError, match=r"^job_invalid_shape$"):
            COMBOS.normalize_failed_job_triage(incomplete, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_runner_invalid_shape$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "runner": "bad"}, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_runner_invalid_shape$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "runner": {}}, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_runner_missing_id$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "runner": {"id": 0}}, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_runner_description_invalid$"):
        COMBOS.normalize_failed_job_triage(
            {**raw_job, "runner": {"id": 7, "description": 123}}, None
        )
    with pytest.raises(ACTIONS.ActionError, match=r"^job_missing_id$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "id": 0}, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_name_required$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "name": "  "}, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_stage_required$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "stage": "  "}, None)
    with pytest.raises(ACTIONS.ActionError, match=r"^job_status_required$"):
        COMBOS.normalize_failed_job_triage({**raw_job, "status": "  "}, None)
    for opt_field in ("failure_reason", "web_url"):
        with pytest.raises(ACTIONS.ActionError, match=rf"^job_{opt_field}_invalid$"):
            COMBOS.normalize_failed_job_triage({**raw_job, opt_field: 123}, None)

    # summarize_mr_discussions
    assert COMBOS.summarize_mr_discussions([{}], truncated=False) == (1, 0, False)
    with pytest.raises(ACTIONS.ActionError, match=r"^mr_discussion_notes_invalid$"):
        COMBOS.summarize_mr_discussions([{"notes": "bad"}], truncated=False)
    with pytest.raises(
        ACTIONS.ActionError, match=r"^mr_discussion_note_invalid_shape$"
    ):
        COMBOS.summarize_mr_discussions([{"notes": ["bad"]}], truncated=False)
    two_unresolved = [
        {"notes": [{"resolvable": True, "resolved": False}]},
        {"notes": [{"resolvable": True, "resolved": False}]},
    ]
    assert COMBOS.summarize_mr_discussions(two_unresolved, truncated=True) == (
        2,
        2,
        True,
    )

    # build_mr_audit_record
    only_detailed = COMBOS.build_mr_audit_record(
        _sample_mr(12, merge_status="can_be_merged", detailed_merge_status="conflict"),
        None,
        [],
        0,
        0,
        False,
    )
    assert only_detailed["blockers"] == ["mr_not_mergeable"]
    only_merge_status = COMBOS.build_mr_audit_record(
        _sample_mr(
            12, merge_status="cannot_be_merged", detailed_merge_status="mergeable"
        ),
        None,
        [],
        0,
        0,
        False,
    )
    assert only_merge_status["blockers"] == ["mr_not_mergeable"]
    null_statuses = COMBOS.build_mr_audit_record(
        {**_sample_mr(12), "merge_status": None, "detailed_merge_status": None},
        _sample_pipeline(404, status="canceled"),
        [],
        0,
        0,
        False,
    )
    assert null_statuses["blockers"] == ["head_pipeline_failed"]


def test_combo_read_callbacks_lifecycle_sessions_and_error_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify _GitLabComboRead lifecycle, session forwarding, bounds, and error paths."""
    session = _make_session(tmp_path)

    # collect mismatch guards
    bad_kind = COMBOS.ListPipelines(
        action=COMBOS.ComboAction(kind="gitlab_job", operation="list")
    )
    with pytest.raises(ACTIONS.ActionError, match=r"^callback_kind_mismatch$"):
        bad_kind.execute(ComboFakeAPI(), session, PROJECT_ID)

    bad_op = COMBOS.ListPipelines(
        action=COMBOS.ComboAction(kind="gitlab_pipeline", operation="triage")
    )
    with pytest.raises(ACTIONS.ActionError, match=r"^unsupported_combo_action$"):
        bad_op.execute(ComboFakeAPI(), session, PROJECT_ID)

    # update shape validation
    class BadResultCombo(COMBOS.ListPipelines):
        scripted: object = {}

        def run(self) -> object:
            return self.scripted

    for bad_payload in ({}, {"readback": {}}, {"records": []}):
        cb = BadResultCombo(
            action=COMBOS.ComboAction(kind="gitlab_pipeline", operation="list")
        )
        cb.scripted = bad_payload
        with pytest.raises(
            ACTIONS.ActionError, match=r"^operation_result_invalid_shape$"
        ):
            cb.execute(ComboFakeAPI(), session, PROJECT_ID)

    # execute populates state.session & state.plan for ActionPlan
    plan = ACTIONS.ActionPlan(
        kind="gitlab_pipeline",
        operation="list",
        origin=GITLAB_ORIGIN,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file=str(session.target_file),
        target_source="test",
        body={"limit": 5, "ref": "", "status": ""},
    )
    observed_state: dict[str, object] = {}

    class InspectingListPipelines(COMBOS.ListPipelines):
        def collect(self) -> JSONObject:
            observed_state["session"] = self.state.session
            observed_state["plan"] = self.state.plan
            return super().collect()

    list_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/pipelines?per_page=6&page=1"): [
                [_sample_pipeline(301)]
            ]
        },
    )
    InspectingListPipelines(action=plan).execute(list_api, session, PROJECT_ID)
    assert observed_state["session"] is session
    assert observed_state["plan"] is plan

    # ReadJobTrace guards, defaults, session check, and readback.truncated=True
    with pytest.raises(ACTIONS.ActionError, match=r"^job_id_must_be_positive_integer$"):
        COMBOS.ReadJobTrace(
            action=COMBOS.ComboAction(
                kind="gitlab_job", operation="trace", resource_id=0
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    with pytest.raises(ACTIONS.ActionError, match=r"^lines_must_be_positive_integer$"):
        COMBOS.ReadJobTrace(
            action=COMBOS.ComboAction(
                kind="gitlab_job",
                operation="trace",
                resource_id=9,
                filters={"lines": 0},
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    with pytest.raises(ACTIONS.ActionError, match=r"^lines_must_be_between_1_and_500$"):
        COMBOS.ReadJobTrace(
            action=COMBOS.ComboAction(
                kind="gitlab_job",
                operation="trace",
                resource_id=9,
                filters={"lines": 501},
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    trace_api = SessionCheckingComboFakeAPI(
        session,
        traces={
            f"projects/{PROJECT_ID}/jobs/9/trace": "\n".join(
                f"line {i}" for i in range(81)
            )
        },
    )
    seen_trace_limits: list[object] = []
    orig_norm_trace = COMBOS.normalize_job_trace
    with monkeypatch.context() as mp:
        mp.setattr(
            COMBOS,
            "normalize_job_trace",
            lambda jid, raw, lim: (
                seen_trace_limits.append(lim),
                orig_norm_trace(jid, raw, lim),
            )[1],
        )
        trace_res = COMBOS.ReadJobTrace(
            action=COMBOS.ComboAction(
                kind="gitlab_job", operation="trace", resource_id=9
            )
        ).execute(trace_api, session, PROJECT_ID)
    assert seen_trace_limits == [COMBO_OPTIONS.DEFAULT_TRACE_LINES]
    assert trace_res["records"][0]["line_count"] == 80
    assert trace_res["readback"]["truncated"] is True

    # ReadMRDiscussions guards, session check, mr_iid, and truncated propagation
    with pytest.raises(ACTIONS.ActionError, match=r"^mr_iid_must_be_positive_integer$"):
        COMBOS.ReadMRDiscussions(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request", operation="discussions", resource_id=0
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    disc_api = SessionCheckingComboFakeAPI(
        session,
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=2&page=1",
            ): [[{"id": "d1", "notes": []}, {"id": "d2", "notes": []}]]
        },
    )
    disc_res = COMBOS.ReadMRDiscussions(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request",
            operation="discussions",
            resource_id=12,
            filters={"limit": 1},
        )
    ).execute(disc_api, session, PROJECT_ID)
    assert disc_res["records"][0]["mr_iid"] == 12
    assert disc_res["records"][0]["discussions_truncated"] is True
    assert disc_res["readback"]["truncated"] is True

    # TriagePipeline guards, defaults, status override, and malformed payload checks
    for bad_filters, err in [
        ({"max_jobs": 0}, r"^max_jobs_must_be_positive_integer$"),
        ({"max_jobs": 11}, r"^max_jobs_must_be_between_1_and_10$"),
        ({"lines": 0}, r"^lines_must_be_positive_integer$"),
        ({"lines": 501}, r"^lines_must_be_between_1_and_500$"),
    ]:
        with pytest.raises(ACTIONS.ActionError, match=err):
            COMBOS.TriagePipeline(
                action=COMBOS.ComboAction(
                    kind="gitlab_pipeline", operation="triage", filters=bad_filters
                )
            ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    with pytest.raises(
        ACTIONS.ActionError, match=r"^pipeline_id_must_be_positive_integer$"
    ):
        COMBOS.TriagePipeline(
            action=COMBOS.ComboAction(
                kind="gitlab_pipeline", operation="triage", resource_id=0
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)

    six_jobs = [_sample_job(900 + i) for i in range(6)]
    triage_default_api = SessionCheckingComboFakeAPI(
        session,
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines?status=canceled&per_page=2&page=1",
            ): [[_sample_pipeline(305, status="canceled")]],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/305/jobs?scope%5B%5D=failed&per_page=6&page=1",
            ): [six_jobs],
        },
        traces={
            f"projects/{PROJECT_ID}/jobs/{900 + i}/trace": "\n".join(
                f"l{j}" for j in range(81)
            )
            for i in range(5)
        },
    )
    seen_list_filters: list[dict[str, object]] = []
    seen_triage_trace_filters: list[dict[str, object]] = []
    orig_list_cls = COMBOS.ListPipelines
    orig_trace_cls = COMBOS.ReadJobTrace
    with monkeypatch.context() as mp:

        class SpyListPipelines(orig_list_cls):
            def __init__(self, *, action: object) -> None:
                seen_list_filters.append(dict(action.filters))
                super().__init__(action=action)

        class SpyReadJobTrace(orig_trace_cls):
            def __init__(self, *, action: object) -> None:
                seen_triage_trace_filters.append(dict(action.filters))
                super().__init__(action=action)

        mp.setattr(COMBOS, "ListPipelines", SpyListPipelines)
        mp.setattr(COMBOS, "ReadJobTrace", SpyReadJobTrace)
        triage_default = COMBOS.TriagePipeline(
            action=COMBOS.ComboAction(
                kind="gitlab_pipeline",
                operation="triage",
                filters={"ref": "", "status": "canceled"},
            )
        ).execute(triage_default_api, session, PROJECT_ID)
    assert seen_list_filters == [{"limit": 1, "status": "canceled"}]
    assert seen_triage_trace_filters[0] == {"lines": COMBO_OPTIONS.DEFAULT_TRACE_LINES}
    assert triage_default["records"][0]["failed_job_count"] == 5
    assert triage_default["records"][0]["failed_jobs_truncated"] is True
    assert triage_default["records"][0]["failed_jobs"][0]["trace"]["line_count"] == 80

    triage_lines_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/pipelines/305"): [_sample_pipeline(305)],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/305/jobs?scope%5B%5D=failed&per_page=2&page=1",
            ): [[_sample_job(901)]],
        },
        traces={f"projects/{PROJECT_ID}/jobs/901/trace": "a\nb\nc\n"},
    )
    triage_lines = COMBOS.TriagePipeline(
        action=COMBOS.ComboAction(
            kind="gitlab_pipeline",
            operation="triage",
            resource_id=305,
            filters={"max_jobs": 1, "lines": 1},
        )
    ).execute(triage_lines_api, session, PROJECT_ID)
    assert triage_lines["records"][0]["failed_jobs"][0]["trace"]["lines"] == ["c"]

    with pytest.raises(ACTIONS.ActionError, match=r"^no_matching_pipeline$"):
        COMBOS.TriagePipeline(
            action=COMBOS.ComboAction(kind="gitlab_pipeline", operation="triage")
        ).execute(
            SessionCheckingComboFakeAPI(
                session,
                {
                    (
                        "GET",
                        f"projects/{PROJECT_ID}/pipelines?status=failed&per_page=2&page=1",
                    ): [[]]
                },
            ),
            session,
            PROJECT_ID,
        )

    for bad_job, err in [
        ({}, r"^job_invalid_shape$"),
        ({"id": 0}, r"^job_missing_id$"),
    ]:
        with pytest.raises(ACTIONS.ActionError, match=err):
            COMBOS.TriagePipeline(
                action=COMBOS.ComboAction(
                    kind="gitlab_pipeline", operation="triage", resource_id=305
                )
            ).execute(
                SessionCheckingComboFakeAPI(
                    session,
                    {
                        ("GET", f"projects/{PROJECT_ID}/pipelines/305"): [
                            _sample_pipeline(305)
                        ],
                        (
                            "GET",
                            f"projects/{PROJECT_ID}/pipelines/305/jobs?scope%5B%5D=failed&per_page=6&page=1",
                        ): [[bad_job]],
                    },
                ),
                session,
                PROJECT_ID,
            )

    with monkeypatch.context() as mp:

        class BadIdListPipelines:
            def __init__(self, *, action: object) -> None:
                self.action = action

            def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                return {"records": [{"id": 0}], "readback": {"truncated": False}}

        mp.setattr(COMBOS, "ListPipelines", BadIdListPipelines)
        with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_missing_id$"):
            COMBOS.TriagePipeline(
                action=COMBOS.ComboAction(kind="gitlab_pipeline", operation="triage")
            ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)


def test_audit_merge_request_and_close_out_snapshot_callbacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify AuditMergeRequest and capture_close_out_snapshot edge paths and session checks."""
    session = _make_session(tmp_path)

    # AuditMergeRequest selector & limit bounds
    with pytest.raises(ACTIONS.ActionError, match=r"^mr_iid_must_be_positive_integer$"):
        COMBOS.AuditMergeRequest(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request", operation="audit", resource_id=0
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    with pytest.raises(ACTIONS.ActionError, match=r"^limit_must_be_positive_integer$"):
        COMBOS.AuditMergeRequest(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request", operation="audit", filters={"limit": 0}
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)
    with pytest.raises(
        ACTIONS.ActionError, match=r"^audit_limit_must_be_between_1_and_20$"
    ):
        COMBOS.AuditMergeRequest(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request", operation="audit", filters={"limit": 21}
            )
        ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)

    # Single MR get: no head pipeline, truncated discussions (100 + page 101), readback.truncated=False
    hundred_discs = [{"id": f"d{i}", "notes": []} for i in range(100)]
    audit_single_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [_sample_mr(12)],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [[]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [hundred_discs],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=1&page=101",
            ): [[{"id": "d101", "notes": []}]],
        },
    )
    single_res = COMBOS.AuditMergeRequest(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request", operation="audit", resource_id=12
        )
    ).execute(audit_single_api, session, PROJECT_ID)
    assert single_res["readback"]["truncated"] is False
    assert single_res["records"][0]["head_pipeline"] is None
    assert single_res["records"][0]["discussions_truncated"] is True
    assert "discussions_truncated" in single_res["records"][0]["blockers"]

    # List mode: default limit=10 -> per_page=11, 11 MRs -> readback.truncated=True, all filter keys
    eleven_mrs = [_sample_mr(10 + i) for i in range(11)]
    list_routes: dict[tuple[str, str], list[object]] = {
        (
            "GET",
            f"projects/{PROJECT_ID}/merge_requests?state=opened&source_branch=feat&target_branch=main&search=ci&per_page=11&page=1",
        ): [eleven_mrs],
    }
    for i in range(10):
        iid = 10 + i
        list_routes[
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/{iid}/pipelines?per_page=20&page=1",
            )
        ] = [[]]
        list_routes[
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/{iid}/discussions?per_page=100&page=1",
            )
        ] = [[]]
    list_res = COMBOS.AuditMergeRequest(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request",
            operation="audit",
            filters={
                "state": "opened",
                "source_branch": "feat",
                "target_branch": "main",
                "search": "ci",
            },
        )
    ).execute(SessionCheckingComboFakeAPI(session, list_routes), session, PROJECT_ID)
    assert list_res["readback"]["truncated"] is True
    assert list_res["readback"]["record_count"] == 10

    # Empty string filter skipped
    seen_mr_list_filters: list[dict[str, object]] = []
    orig_read_mr = COMBOS.ReadMergeRequest
    with monkeypatch.context() as mp:

        class SpyReadMR(orig_read_mr):
            def __init__(self, *, action: object) -> None:
                seen_mr_list_filters.append(dict(action.filters))
                super().__init__(action=action)

        mp.setattr(COMBOS, "ReadMergeRequest", SpyReadMR)
        empty_filter_res = COMBOS.AuditMergeRequest(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request",
                operation="audit",
                filters={"state": "", "limit": 2},
            )
        ).execute(
            SessionCheckingComboFakeAPI(
                session,
                {
                    (
                        "GET",
                        f"projects/{PROJECT_ID}/merge_requests?per_page=3&page=1",
                    ): [[]]
                },
            ),
            session,
            PROJECT_ID,
        )
    assert seen_mr_list_filters == [{"limit": 2}]
    assert empty_filter_res["readback"]["truncated"] is False

    # Malformed mr_pipelines, failed jobs, mr.iid, head_pipeline.id
    with pytest.raises(ACTIONS.ActionError, match=r"^mr_pipelines_invalid_shape$"):
        COMBOS.AuditMergeRequest(
            action=COMBOS.ComboAction(
                kind="gitlab_merge_request", operation="audit", resource_id=12
            )
        ).execute(
            SessionCheckingComboFakeAPI(
                session,
                {
                    ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [
                        _sample_mr(12)
                    ],
                    (
                        "GET",
                        f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
                    ): ["not-a-list"],
                },
            ),
            session,
            PROJECT_ID,
        )

    for bad_job, err in [
        ({}, r"^job_invalid_shape$"),
        ({"id": 0}, r"^job_missing_id$"),
    ]:
        with pytest.raises(ACTIONS.ActionError, match=err):
            COMBOS.AuditMergeRequest(
                action=COMBOS.ComboAction(
                    kind="gitlab_merge_request", operation="audit", resource_id=12
                )
            ).execute(
                SessionCheckingComboFakeAPI(
                    session,
                    {
                        ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [
                            _sample_mr(12)
                        ],
                        (
                            "GET",
                            f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
                        ): [[_sample_pipeline(402, status="failed")]],
                        (
                            "GET",
                            f"projects/{PROJECT_ID}/pipelines/402/jobs?scope%5B%5D=failed&per_page=100&page=1",
                        ): [[bad_job]],
                    },
                ),
                session,
                PROJECT_ID,
            )

    with monkeypatch.context() as mp:

        class BadMRRead:
            def __init__(self, *, action: object) -> None:
                self.action = action

            def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                return {"records": [{"iid": 0}], "readback": {"truncated": False}}

        mp.setattr(COMBOS, "ReadMergeRequest", BadMRRead)
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_iid_missing_id$"):
            COMBOS.AuditMergeRequest(
                action=COMBOS.ComboAction(
                    kind="gitlab_merge_request", operation="audit", resource_id=12
                )
            ).execute(SessionCheckingComboFakeAPI(session), session, PROJECT_ID)

    with monkeypatch.context() as mp:
        mp.setattr(
            COMBOS,
            "normalize_pipeline_summary",
            lambda raw: {"id": 0, "status": "failed"},
        )
        with pytest.raises(ACTIONS.ActionError, match=r"^pipeline_missing_id$"):
            COMBOS.AuditMergeRequest(
                action=COMBOS.ComboAction(
                    kind="gitlab_merge_request", operation="audit", resource_id=12
                )
            ).execute(
                SessionCheckingComboFakeAPI(
                    session,
                    {
                        ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [
                            _sample_mr(12)
                        ],
                        (
                            "GET",
                            f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
                        ): [[_sample_pipeline(402, status="failed")]],
                    },
                ),
                session,
                PROJECT_ID,
            )

    # capture_close_out_snapshot: project truncated + group with issue + validation errors
    hundred_issues = [_sample_issue(i) for i in range(1, 101)]
    proj_snap = COMBOS.capture_close_out_snapshot(
        SessionCheckingComboFakeAPI(
            session,
            {
                ("GET", f"projects/{PROJECT_ID}/milestones/77"): [
                    _sample_milestone(77)
                ],
                (
                    "GET",
                    f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
                ): [hundred_issues],
                (
                    "GET",
                    f"projects/{PROJECT_ID}/milestones/77/issues?per_page=1&page=101",
                ): [[_sample_issue(101)]],
            },
        ),
        session,
        "project",
        PROJECT_ID,
        77,
        allow_open_issues=True,
    )
    assert proj_snap["open_issues_truncated"] is True
    assert proj_snap["open_issue_count"] == 100

    group_session = _make_session(tmp_path, target_kind="group")
    group_snap = COMBOS.capture_close_out_snapshot(
        SessionCheckingComboFakeAPI(
            group_session,
            {
                ("GET", f"groups/{GROUP_ID}/milestones/77"): [_sample_milestone(77)],
                (
                    "GET",
                    f"groups/{GROUP_ID}/milestones/77/issues?per_page=100&page=1",
                ): [[_sample_issue(5)]],
            },
        ),
        group_session,
        "group",
        GROUP_ID,
        77,
        allow_open_issues=False,
    )
    assert group_snap["open_issue_iids"] == [805]

    for bad_ms, err in [
        ({**_sample_milestone(77), "title": "  "}, r"^milestone_title_required$"),
        ({**_sample_milestone(77), "id": 0}, r"^milestone_missing_id$"),
        ({**_sample_milestone(77), "state": "  "}, r"^milestone_state_required$"),
    ]:
        with monkeypatch.context() as mp:

            class StubMS:
                payload = bad_ms

                def __init__(self, *, action: object) -> None:
                    self.action = action

                def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                    return {
                        "records": [self.payload],
                        "readback": {"truncated": False},
                    }

            mp.setattr(COMBOS, "ReadMilestone", StubMS)
            mp.setattr(COMBOS, "_fetch_bounded_list", lambda *a, **kw: ([], False))
            with pytest.raises(ACTIONS.ActionError, match=err):
                COMBOS.capture_close_out_snapshot(
                    SessionCheckingComboFakeAPI(session),
                    session,
                    "project",
                    PROJECT_ID,
                    77,
                    allow_open_issues=False,
                )

    with monkeypatch.context() as mp:

        class GoodMS:
            def __init__(self, *, action: object) -> None:
                self.action = action

            def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                return {
                    "records": [_sample_milestone(77)],
                    "readback": {"truncated": False},
                }

        mp.setattr(COMBOS, "ReadMilestone", GoodMS)
        mp.setattr(
            COMBOS,
            "_fetch_bounded_list",
            lambda *a, **kw: ([{"id": 801, "iid": 0, "state": "opened"}], False),
        )
        mp.setattr(COMBOS, "normalize_issue", lambda item: item)
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_iid_missing_id$"):
            COMBOS.capture_close_out_snapshot(
                SessionCheckingComboFakeAPI(session),
                session,
                "project",
                PROJECT_ID,
                77,
                allow_open_issues=False,
            )


def test_close_out_milestone_callback_collect_update_and_run_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify CloseOutMilestone collect/update/run guards, fallbacks, reconciled, and session passing."""
    session = _make_session(tmp_path)
    route = TARGET.GitLabRoute(
        gitlab="gitlab", kubernetes=None, harbor=None, selected_by="legacy"
    )

    def _plan(
        *,
        kind: str = "gitlab_milestone",
        operation: str = "close-out",
        resource_id: object = 77,
        body: Optional[JSONObject] = None,
    ) -> ACTIONS.ActionPlan:
        return ACTIONS.ActionPlan(
            kind=kind,
            operation=operation,
            origin=GITLAB_ORIGIN,
            target_kind="project",
            target_reference=PROJECT_PATH,
            target_file=str(session.target_file),
            target_source="test",
            body={} if body is None else body,
            resource_id=resource_id,
            revision="a" * 40,
            routing=route,
        )

    # collect guards (each clause independently)
    for bad_plan in (
        _plan(kind="gitlab_issue", operation="close-out"),
        _plan(kind="gitlab_milestone", operation="update"),
    ):
        st = CALLBACK_STATE.GitLabState(session=session)
        st.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
        with pytest.raises(ACTIONS.ActionError, match=r"^unsupported_combo_action$"):
            EXECUTOR.WorkflowExecutor(
                st, CALLBACKS.Callbacks([COMBOS.CloseOutMilestone(action=bad_plan)])
            ).run()

    # update guards & mutated derivation
    class ScriptedCloseOut(COMBOS.CloseOutMilestone):
        scripted: object = {}
        seen_mutated_before_run: object = "unset"

        def run(self) -> object:
            self.seen_mutated_before_run = self.state.mutated
            return self.scripted

    for bad_res in ({}, {"action": "APPLIED"}, {"verified": True}):
        st = CALLBACK_STATE.GitLabState(session=session)
        st.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
        cb = ScriptedCloseOut(action=_plan())
        cb.scripted = bad_res
        with pytest.raises(
            ACTIONS.ActionError, match=r"^operation_result_invalid_shape$"
        ):
            EXECUTOR.WorkflowExecutor(st, CALLBACKS.Callbacks([cb])).run()
        assert cb.seen_mutated_before_run is None

    for res_payload, expected_mutated in [
        ({"action": "APPLIED", "verified": True}, True),
        ({"action": "NO_OP", "verified": True}, False),
        ({"action": "APPLIED", "verified": True, "mutated": False}, False),
    ]:
        st = CALLBACK_STATE.GitLabState(session=session)
        st.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
        cb = ScriptedCloseOut(action=_plan())
        cb.scripted = res_payload
        EXECUTOR.WorkflowExecutor(st, CALLBACKS.Callbacks([cb])).run()
        assert st.operation_completed is True
        assert st.mutated is expected_mutated

    # run: bad milestone_id
    st_bad_id = CALLBACK_STATE.GitLabState(session=session)
    st_bad_id.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
    with pytest.raises(
        ACTIONS.ActionError, match=r"^milestone_id_must_be_positive_integer$"
    ):
        EXECUTOR.WorkflowExecutor(
            st_bad_id,
            CALLBACKS.Callbacks(
                [COMBOS.CloseOutMilestone(action=_plan(resource_id=0))]
            ),
        ).run()

    # run: body={} defaults allow_open=False -> raises milestone_has_open_issues & sets state.mutated=False
    snap_calls: list[tuple[object, object, str, int, int, bool]] = []
    open_api = ComboFakeAPI()
    with monkeypatch.context() as mp:

        def fake_snap(
            api: object,
            sess: object,
            scope: str,
            tid: int,
            mid: int,
            *,
            allow_open_issues: bool,
        ) -> JSONObject:
            snap_calls.append((api, sess, scope, tid, mid, allow_open_issues))
            return {
                "milestone_id": mid,
                "title": "Release 2.0",
                "state": "active",
                "start_date": "2026-12-01",
                "due_date": "2026-12-31",
                "open_issue_count": 1,
                "open_issue_iids": [5],
                "open_issues_truncated": False,
                "allow_open_issues": allow_open_issues,
            }

        mp.setattr(COMBOS, "capture_close_out_snapshot", fake_snap)
        st_open = CALLBACK_STATE.GitLabState(session=session)
        st_open.gitlab = SESSION.GitLabService(open_api, session, PROJECT_ID)
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_has_open_issues$"):
            EXECUTOR.WorkflowExecutor(
                st_open,
                CALLBACKS.Callbacks([COMBOS.CloseOutMilestone(action=_plan(body={}))]),
            ).run()
        assert st_open.mutated is False
        assert snap_calls == [(open_api, session, "project", PROJECT_ID, 77, False)]

        # Outcome with invalid error entry raises operation_error_invalid_shape
        class BadErrorUpdate:
            def __init__(self, *, action: object) -> None:
                self.action = action

            def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                return {
                    "action": "APPLIED",
                    "verified": False,
                    "errors": ["not-an-object"],
                }

        mp.setattr(COMBOS, "UpdateMilestone", BadErrorUpdate)
        st_bad_err = CALLBACK_STATE.GitLabState(session=session)
        st_bad_err.gitlab = SESSION.GitLabService(open_api, session, PROJECT_ID)
        with pytest.raises(
            ACTIONS.ActionError, match=r"^operation_error_invalid_shape$"
        ):
            EXECUTOR.WorkflowExecutor(
                st_bad_err,
                CALLBACKS.Callbacks(
                    [
                        COMBOS.CloseOutMilestone(
                            action=_plan(body={"allow_open_issues": True})
                        )
                    ]
                ),
            ).run()

    # run: open_count==0 with allow_open=False succeeds, forwards exact UpdateMilestone plan & session,
    # and tests all outcome fallbacks + reconciled=True/False + verified=False
    captured_plans: list[ACTIONS.ActionPlan] = []
    captured_sessions: list[object] = []
    outcomes_queue: list[JSONObject] = [
        {"action": "APPLIED", "verified": True, "mutated": False},
        {"action": "APPLIED", "verified": False},
        {
            "action": "APPLIED",
            "verified": True,
            "title": "Custom Title",
            "state": "custom_state",
            "start_date": "2026-12-02",
            "due_date": "2026-12-20",
            "reconciled": True,
        },
        {"action": "NO_OP", "verified": True, "reconciled": False},
    ]

    with monkeypatch.context() as mp:
        mp.setattr(
            COMBOS,
            "capture_close_out_snapshot",
            lambda api, sess, scope, tid, mid, *, allow_open_issues: {
                "milestone_id": mid,
                "title": "Snap Title",
                "state": "active",
                "start_date": "2026-12-01",
                "due_date": "2026-12-31",
                "open_issue_count": 0,
                "open_issue_iids": [],
                "open_issues_truncated": True,
                "allow_open_issues": allow_open_issues,
            },
        )

        class SpyUpdateMilestone:
            def __init__(self, *, action: ACTIONS.ActionPlan) -> None:
                captured_plans.append(action)

            def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                captured_sessions.append(sess)
                return outcomes_queue.pop(0)

        mp.setattr(COMBOS, "UpdateMilestone", SpyUpdateMilestone)
        plan_with_dates = _plan(
            body={
                "allow_open_issues": True,
                "start_date": "2026-12-02",
                "due_date": "2026-12-20",
            }
        )

        results: list[JSONObject] = []
        for _ in range(4):
            st = CALLBACK_STATE.GitLabState(session=session)
            st.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
            EXECUTOR.WorkflowExecutor(
                st,
                CALLBACKS.Callbacks([COMBOS.CloseOutMilestone(action=plan_with_dates)]),
            ).run()
            results.append(st.operation_result)

    assert len(captured_plans) == 4
    first_update = captured_plans[0]
    assert first_update.kind == "gitlab_milestone"
    assert first_update.operation == "update"
    assert first_update.origin == GITLAB_ORIGIN
    assert first_update.target_reference == PROJECT_PATH
    assert first_update.target_file == str(session.target_file)
    assert first_update.target_source == "test"
    assert first_update.revision == "a" * 40
    assert first_update.routing == route
    assert first_update.body == {
        "state_event": "close",
        "start_date": "2026-12-02",
        "due_date": "2026-12-20",
    }
    assert all(sess is session for sess in captured_sessions)

    # Outcome 1: mutated=False honored, fallback title/state("closed")/dates, open_issues_truncated=True
    assert results[0]["mutated"] is False
    assert results[0]["title"] == "Snap Title"
    assert results[0]["state"] == "closed"
    assert results[0]["start_date"] == "2026-12-01"
    assert results[0]["due_date"] == "2026-12-31"
    assert results[0]["open_issues_truncated"] is True
    assert "reconciled" not in results[0]

    # Outcome 2: verified=False -> state falls back to snapshot["state"] ("active")
    assert results[1]["verified"] is False
    assert results[1]["state"] == "active"

    # Outcome 3: explicit title/state/dates + reconciled=True preserved
    assert results[2]["title"] == "Custom Title"
    assert results[2]["state"] == "custom_state"
    assert results[2]["start_date"] == "2026-12-02"
    assert results[2]["due_date"] == "2026-12-20"
    assert results[2]["reconciled"] is True

    # Outcome 4: reconciled=False is NOT emitted
    assert "reconciled" not in results[3]


def test_format_combo_human_and_emit_combo_exact_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify exact multi-line formatting for every combo verb and _emit_combo dispatch."""
    assert COMBOS.format_combo_human({}) == "     target=\n"
    assert (
        COMBOS.format_combo_human(
            {
                "kind": "gitlab_pipeline",
                "status": "PASS",
                "operation": "list",
                "target": {},
                "readback": {"truncated": False},
                "records": [
                    "skip-non-dict",
                    {"id": 301, "status": "failed", "ref": "main"},
                    {
                        "id": 302,
                        "status": "success",
                        "ref": "dev",
                        "sha": "0123456789abcdef",
                    },
                ],
            }
        )
        == "PASS  gitlab_pipeline list  target=\n"
        "Records: 0  Truncated: false\n"
        "  #301 [failed] ref=main sha=\n"
        "  #302 [success] ref=dev sha=0123456789ab\n"
    )
    assert (
        COMBOS.format_combo_human(
            {
                "kind": "gitlab_job",
                "status": "PASS",
                "operation": "trace",
                "target": {"reference": PROJECT_PATH},
                "readback": {"record_count": 1, "truncated": True},
                "records": [
                    {
                        "job_id": 9,
                        "line_count": 1,
                        "total_lines": 5,
                        "truncated": True,
                        "lines": ["boom"],
                    },
                    {"job_id": 10, "line_count": 0, "total_lines": 0},
                ],
            }
        )
        == f"PASS  gitlab_job trace  target={PROJECT_PATH}\n"
        "Records: 1  Truncated: true\n"
        "  job=9 lines=1/5 truncated=true\n"
        "    boom\n"
        "  job=10 lines=0/0 truncated=false\n"
    )
    assert (
        COMBOS.format_combo_human(
            {
                "kind": "gitlab_pipeline",
                "status": "PASS",
                "operation": "triage",
                "target": {"reference": PROJECT_PATH},
                "records": [
                    {"pipeline": "not-a-dict", "failed_job_count": 0},
                    {
                        "pipeline": {"id": 301, "status": "failed"},
                        "failed_job_count": 1,
                        "failed_jobs": [
                            {
                                "job_id": 9,
                                "name": "test",
                                "stage": "verify",
                                "failure_reason": "script_failure",
                            }
                        ],
                    },
                ],
            }
        )
        == f"PASS  gitlab_pipeline triage  target={PROJECT_PATH}\n"
        "  pipeline= [] failed_jobs=0\n"
        "  pipeline=301 [failed] failed_jobs=1\n"
        "    job=9 test [verify] reason=script_failure\n"
    )
    assert (
        COMBOS.format_combo_human(
            {
                "kind": "gitlab_merge_request",
                "status": "PASS",
                "operation": "audit",
                "target": {"reference": PROJECT_PATH},
                "records": [
                    {
                        "mr": "not-a-dict",
                        "ready_to_merge": False,
                        "unresolved_discussions": 0,
                    },
                    {
                        "mr": {"iid": 12, "title": "Fix bug"},
                        "ready_to_merge": False,
                        "unresolved_discussions": 2,
                        "blockers": ["mr_is_draft", "unresolved_discussions"],
                    },
                ],
            }
        )
        == f"PASS  gitlab_merge_request audit  target={PROJECT_PATH}\n"
        "  ! ready=false unresolved=0 blockers=none  \n"
        "  !12 ready=false unresolved=2 blockers=mr_is_draft,unresolved_discussions  Fix bug\n"
    )
    assert (
        COMBOS.format_combo_human(
            {
                "kind": "gitlab_milestone",
                "status": "PLANNED",
                "operation": "close-out",
                "target": {"reference": PROJECT_PATH},
                "readback": {
                    "close_out_snapshot": {
                        "milestone_id": 77,
                        "state": "active",
                        "title": "Release 2.0",
                        "open_issue_count": 2,
                    }
                },
                "records": [
                    {
                        "milestone_id": 77,
                        "action": "APPLIED",
                        "state": "closed",
                        "open_issue_count": 2,
                    }
                ],
            }
        )
        == f"PLANNED  gitlab_milestone close-out  target={PROJECT_PATH}\n"
        "Milestone id=77 [active] Release 2.0  open_issues=2\n"
        "  id=77 action=APPLIED state=closed open_issues=2\n"
    )
    # Non-snapshot readback mapping without truncated skips both readback branches
    assert (
        COMBOS.format_combo_human(
            {
                "kind": "gitlab_milestone",
                "status": "PASS",
                "operation": "other",
                "target": {"reference": PROJECT_PATH},
                "readback": {},
                "records": [{"milestone_id": 77}],
            }
        )
        == f"PASS  gitlab_milestone other  target={PROJECT_PATH}\n"
    )

    # Verify exact sanitize limits and empty-default fallbacks across all human branches
    sanitize_calls: list[tuple[object, object]] = []
    orig_sanitize = COMBOS.sanitize
    with monkeypatch.context() as mp:
        mp.setattr(
            COMBOS,
            "sanitize",
            lambda text, limit=None: (
                sanitize_calls.append((text, limit)),
                orig_sanitize(text) if limit is None else orig_sanitize(text, limit),
            )[1],
        )
        assert (
            COMBOS.format_combo_human(
                {
                    "kind": "gitlab_milestone",
                    "status": "PLANNED",
                    "operation": "close-out",
                    "target": {"reference": "r"},
                    "readback": {"close_out_snapshot": {"milestone_id": 1}},
                    "records": [{"milestone_id": 1}],
                }
            )
            == "PLANNED  gitlab_milestone close-out  target=r\n"
            "Milestone id=1 []   open_issues=None\n"
            "  id=1 action= state= open_issues=None\n"
        )
        assert sanitize_calls == [
            ("gitlab_milestone", 80),
            ("PLANNED", 40),
            ("close-out", 40),
            ("r", 200),
            ("", 40),
            ("", 200),
            ("", 40),
            ("", 40),
        ]
        sanitize_calls.clear()
        assert (
            COMBOS.format_combo_human(
                {
                    "kind": "gitlab_pipeline",
                    "status": "PASS",
                    "operation": "list",
                    "target": {"reference": "r"},
                    "records": [{"id": 1}, {"id": 2, "sha": "0123456789abcdef"}],
                }
            )
            == "PASS  gitlab_pipeline list  target=r\n"
            "  #1 [] ref= sha=\n"
            "  #2 [] ref= sha=0123456789ab\n"
        )
        assert ("", 40) in sanitize_calls
        assert ("", 120) in sanitize_calls
        assert ("0123456789ab", 12) in sanitize_calls

        sanitize_calls.clear()
        assert (
            COMBOS.format_combo_human(
                {
                    "kind": "gitlab_job",
                    "status": "PASS",
                    "operation": "trace",
                    "target": {"reference": "r"},
                    "records": [
                        {
                            "job_id": 1,
                            "line_count": 1,
                            "total_lines": 1,
                            "lines": ["hello"],
                        }
                    ],
                }
            )
            == "PASS  gitlab_job trace  target=r\n"
            "  job=1 lines=1/1 truncated=false\n"
            "    hello\n"
        )
        assert ("hello", 500) in sanitize_calls

        sanitize_calls.clear()
        assert (
            COMBOS.format_combo_human(
                {
                    "kind": "gitlab_pipeline",
                    "status": "PASS",
                    "operation": "triage",
                    "target": {"reference": "r"},
                    "records": [
                        {
                            "pipeline": {"id": 1},
                            "failed_job_count": 1,
                            "failed_jobs": [{"job_id": 9}],
                        }
                    ],
                }
            )
            == "PASS  gitlab_pipeline triage  target=r\n"
            "  pipeline=1 [] failed_jobs=1\n"
            "    job=9  [] reason=\n"
        )
        assert sanitize_calls[4:] == [("", 40), ("", 120), ("", 80), ("", 120)]

        sanitize_calls.clear()
        assert (
            COMBOS.format_combo_human(
                {
                    "kind": "gitlab_merge_request",
                    "status": "PASS",
                    "operation": "audit",
                    "target": {"reference": "r"},
                    "records": [
                        {
                            "mr": {"iid": 1},
                            "ready_to_merge": False,
                            "unresolved_discussions": 0,
                            "blockers": ["b1"],
                        }
                    ],
                }
            )
            == "PASS  gitlab_merge_request audit  target=r\n"
            "  !1 ready=false unresolved=0 blockers=b1  \n"
        )
        assert sanitize_calls[4:] == [("", 200), ("b1", 60)]

    # _emit_combo: human mode with minimal namespace, with receipt_out, and with output_dir
    sample_report: JSONObject = {
        "kind": "gitlab_pipeline",
        "status": STATUS.PASS,
        "operation": "list",
        "target": {"reference": PROJECT_PATH},
        "records": [],
    }
    logged: list[tuple[object, object, object, object]] = []
    receipts: list[tuple[object, object]] = []
    emitted: list[tuple[object, object]] = []
    monkeypatch.setattr(
        COMBOS, "log_event", lambda a, k, ev, st: logged.append((a, k, ev, st))
    )
    monkeypatch.setattr(
        COMBOS,
        "write_portable_receipt",
        lambda rep, path: receipts.append((rep, path)),
    )
    monkeypatch.setattr(
        COMBOS,
        "emit_result",
        lambda rep, a: (emitted.append((rep, a)), 0)[1],
    )

    minimal_human = argparse.Namespace(json=False, yaml=False, human=True)
    assert COMBOS._emit_combo(sample_report, minimal_human) == 0
    assert (
        capsys.readouterr().out
        == f"PASS  gitlab_pipeline list  target={PROJECT_PATH}\n"
    )
    assert logged == [(minimal_human, "gitlab_pipeline", "result", STATUS.PASS)]
    assert receipts == []

    receipt_human = argparse.Namespace(
        json=False, yaml=False, human=True, output_dir=None, receipt_out="r.json"
    )
    assert COMBOS._emit_combo(sample_report, receipt_human) == 0
    capsys.readouterr()
    assert receipts == [(sample_report, "r.json")]

    outdir_human = argparse.Namespace(
        json=False, yaml=False, human=True, output_dir=str(tmp_path)
    )
    assert COMBOS._emit_combo(sample_report, outdir_human) == 0
    assert (
        capsys.readouterr().out
        == f"PASS  gitlab_pipeline list  target={PROJECT_PATH}\n"
    )
    written_txts = list(tmp_path.glob("gitlab_pipeline-*/gitlab_pipeline.txt"))
    assert len(written_txts) == 1
    assert (
        written_txts[0].read_text(encoding="utf-8")
        == f"PASS  gitlab_pipeline list  target={PROJECT_PATH}\n"
    )

    outdir_yaml = argparse.Namespace(
        json=False, yaml=True, human=False, output_dir=str(tmp_path / "yaml_out")
    )
    assert COMBOS._emit_combo(sample_report, outdir_yaml) == 0
    assert "kind: gitlab_pipeline" in capsys.readouterr().out

    json_no_outdir = argparse.Namespace(
        json=True, yaml=False, human=False, output_dir=None
    )
    assert COMBOS._emit_combo(sample_report, json_no_outdir) == 0
    assert emitted == [(sample_report, json_no_outdir)]

    # _emit_combo output_dir edge cases: exact utf-8 encoding, empty text path, invalid JSON shape
    spy_dir = tmp_path / "spy_out"
    spy_dir.mkdir()
    spy_text = spy_dir / "report.txt"
    written_encodings: list[object] = []
    orig_path_cls = COMBOS.Path

    class SpyPath:
        def __init__(self, p: str) -> None:
            self._inner = orig_path_cls(p)

        def write_text(self, text: str, encoding: object = None) -> int:
            written_encodings.append(encoding)
            return self._inner.write_text(text, encoding=encoding)

    with monkeypatch.context() as mp:
        mp.setattr(COMBOS, "Path", SpyPath)
        mp.setattr(
            COMBOS,
            "emit",
            lambda rep, mode, od: json.dumps(
                {**rep, "report_files": {"text": str(spy_text)}}
            ),
        )
        assert COMBOS._emit_combo(sample_report, outdir_human) == 0
        capsys.readouterr()
        assert written_encodings == ["utf-8"]

        written_encodings.clear()
        mp.setattr(
            COMBOS,
            "emit",
            lambda rep, mode, od: json.dumps({**rep, "report_files": {"text": ""}}),
        )
        assert COMBOS._emit_combo(sample_report, outdir_human) == 0
        capsys.readouterr()
        assert written_encodings == []

        mp.setattr(COMBOS, "emit", lambda rep, mode, od: "[]")
        with pytest.raises(
            ACTIONS.ActionError, match=r"^emitted_report_invalid_shape$"
        ):
            COMBOS._emit_combo(sample_report, outdir_human)


def test_combo_parsers_exact_options_choices_types_and_help() -> None:
    """Verify all 4 parser extenders preserve existing choices and set exact types/help/metavar."""
    pipe_actions = {a.dest: a for a in PIPELINE_CMD.build_parser()._actions}
    assert pipe_actions["action"].choices == ("get", "list", "start", "watch", "triage")
    assert pipe_actions["status"].choices == COMBO_OPTIONS.PIPELINE_LIST_STATUSES
    assert pipe_actions["status"].help == "pipeline status filter for list or triage"
    assert pipe_actions["limit"].type is int
    assert (
        pipe_actions["limit"].help
        == "maximum pipeline records for list (1-100, default 20)"
    )
    assert pipe_actions["max_jobs"].type is int
    assert (
        pipe_actions["max_jobs"].help
        == "maximum failed jobs to inspect during triage (1-10, default 5)"
    )
    assert pipe_actions["lines"].type is int
    assert (
        pipe_actions["lines"].help
        == "maximum trailing log lines per failed job during triage (1-500, default 80)"
    )
    assert pipe_actions["gitlab"].choices == tuple(ENDPOINTS.GITLAB_SELECTORS)

    job_parser = JOB_CMD.build_parser()
    assert job_parser.get_default("kind") == "gitlab_job"
    job_actions = {a.dest: a for a in job_parser._actions}
    assert job_actions["action"].choices == ("get", "list", "trace")
    assert job_actions["job_id"].type is int
    assert job_actions["job_id"].help == "numeric job ID for trace"
    assert job_actions["lines"].type is int
    assert (
        job_actions["lines"].help
        == "maximum trailing log lines for trace (1-500, default 80)"
    )
    assert job_actions["timeout"].type is int
    assert job_actions["timeout"].metavar == "SECONDS"
    assert job_actions["timeout"].help == "per-request timeout for trace"
    assert job_actions["receipt_out"].metavar == "PATH"
    assert job_actions["receipt_out"].help == "write one portable live receipt"
    assert job_actions["gitlab"].choices == tuple(ENDPOINTS.GITLAB_SELECTORS)

    mr_actions = {a.dest: a for a in MR_CMD.build_parser()._actions}
    assert mr_actions["action"].choices == ("get", "list", "create", "update", "audit")
    assert mr_actions["state"].choices == READ.MR_READ_STATES

    ms_actions = {a.dest: a for a in MILESTONE_CMD.build_parser()._actions}
    assert ms_actions["action"].choices == (
        "get",
        "list",
        "create",
        "update",
        "adjust-time",
        "close-out",
    )
    assert ms_actions["state"].choices == READ.MILESTONE_READ_STATES
    assert (
        ms_actions["live_plan"].help
        == "close-out: read live milestone and open issues for an apply-ready plan"
    )
    assert (
        ms_actions["allow_open_issues"].help
        == "close-out: explicitly allow closing even when open issues remain attached"
    )


def test_execute_read_combo_and_cli_executors_full_option_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify every rejected flag, minimal namespace default, spy forwarding, and error source."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    # 1. Every rejected flag on pipeline list & triage with exact reason & source
    for argv, expected_reason in [
        (
            ["list", "--variable", "A=1", "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (
            ["list", "--file-variable", "A=f.txt", "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (
            ["list", "--require-protected-ref", "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (
            ["list", "--expected-sha", "a" * 40, "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (
            ["list", "--related-name", "rel", "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (
            ["list", "--interval", "5", "--dry-run", "--json"],
            "list_rejects_unrelated_pipeline_options",
        ),
        (
            ["list", "--pipeline-id", "1", "--dry-run", "--json"],
            "list_rejects_triage_options",
        ),
        (
            ["list", "--max-jobs", "2", "--dry-run", "--json"],
            "list_rejects_triage_options",
        ),
        (
            ["list", "--lines", "10", "--dry-run", "--json"],
            "list_rejects_triage_options",
        ),
        (["list", "--ref", "   ", "--dry-run", "--json"], "ref_required"),
        (
            ["triage", "--limit", "5", "--dry-run", "--json"],
            "triage_rejects_list_options",
        ),
        (
            ["triage", "--pipeline-id", "0", "--dry-run", "--json"],
            "pipeline_id_must_be_positive_integer",
        ),
        (
            ["triage", "--max-jobs", "0", "--dry-run", "--json"],
            "max_jobs_must_be_positive_integer",
        ),
        (
            ["triage", "--max-jobs", "11", "--dry-run", "--json"],
            "max_jobs_must_be_between_1_and_10",
        ),
        (
            ["triage", "--lines", "0", "--dry-run", "--json"],
            "lines_must_be_positive_integer",
        ),
        (
            ["triage", "--lines", "501", "--dry-run", "--json"],
            "lines_must_be_between_1_and_500",
        ),
        (["triage", "--ref", "   ", "--dry-run", "--json"], "ref_required"),
    ]:
        assert PIPELINE_CMD.main(argv) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": expected_reason,
        }

    # Invalid status on pipeline list and triage (direct Namespace bypasses argparse choices)
    for op in ("list", "triage"):
        bad_status_ns = argparse.Namespace(
            action=op,
            kind="gitlab_pipeline",
            status="bogus",
            json=True,
            yaml=False,
            human=False,
            dry_run=True,
        )
        assert COMBOS.execute_pipeline_combo(bad_status_ns) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": "state_invalid",
        }

    # Minimal namespaces on execute_pipeline_combo (list & triage) + spy on _execute_read_combo
    with monkeypatch.context() as mp:
        forwarded: list[dict[str, object]] = []
        state_calls: list[tuple[object, object, object]] = []
        orig_validate_state = COMBOS._validate_state
        mp.setattr(
            COMBOS,
            "_execute_read_combo",
            lambda args, **kw: (forwarded.append(dict(kw)), 0)[1],
        )
        mp.setattr(
            COMBOS,
            "_validate_state",
            lambda raw, allowed, default: (
                state_calls.append((raw, allowed, default)),
                orig_validate_state(raw, allowed, default),
            )[1],
        )
        assert COMBOS.execute_pipeline_combo(argparse.Namespace(action="list")) == 0
        assert forwarded[-1]["body"] == {"limit": 20}
        assert (
            COMBOS.execute_pipeline_combo(
                argparse.Namespace(action="list", status="running")
            )
            == 0
        )
        assert state_calls[-1] == (
            "running",
            COMBO_OPTIONS.PIPELINE_LIST_STATUSES,
            "running",
        )
        assert COMBOS.execute_pipeline_combo(argparse.Namespace(action="triage")) == 0
        assert forwarded[-1]["body"] == {"max_jobs": 5, "lines": 80}
        assert (
            COMBOS.execute_pipeline_combo(
                argparse.Namespace(
                    action="triage", lines=15, status="running", ref="main"
                )
            )
            == 0
        )
        assert state_calls[-1] == (
            "running",
            COMBO_OPTIONS.PIPELINE_LIST_STATUSES,
            "running",
        )
        assert forwarded[-1]["body"] == {
            "max_jobs": 5,
            "lines": 15,
            "ref": "main",
            "status": "running",
        }

    # 2. Every rejected flag on gitlab_job.py list & trace with exact reason & source
    for argv in [
        ["gitlab_job.py", "list", "--job-id", "1", "--dry-run", "--json"],
        ["gitlab_job.py", "list", "--lines", "10", "--dry-run", "--json"],
        ["gitlab_job.py", "list", "--timeout", "10", "--dry-run", "--json"],
        ["gitlab_job.py", "list", "--receipt-out", "r.json", "--dry-run", "--json"],
    ]:
        monkeypatch.setattr(sys, "argv", argv)
        assert JOB_CMD.main() == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": "list_rejects_trace_options",
        }

    for extra_flag in [
        ["--job-url", "https://example.test/j/1"],
        ["--search", "foo"],
        ["--status", "failed"],
        ["--pipeline-id", "12"],
        ["--ref", "main"],
        ["--last", "5"],
        ["--from", "2026-01-01T00:00:00Z"],
        ["--to", "2026-01-02T00:00:00Z"],
        ["--name-glob", "build*"],
    ]:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "gitlab_job.py",
                "trace",
                "--job-id",
                "9",
                *extra_flag,
                "--dry-run",
                "--json",
            ],
        )
        assert JOB_CMD.main() == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": "trace_rejects_unrelated_job_options",
        }

    # execute_job_combo minimal namespaces & lines=0/501
    assert (
        COMBOS.execute_job_combo(
            argparse.Namespace(
                action="trace",
                kind="gitlab_job",
                json=True,
                yaml=False,
                human=False,
            )
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["errors"][0] == {
        "source": "gitlab_action",
        "reason": "job_id_must_be_positive_integer",
    }
    assert (
        COMBOS.execute_job_combo(
            argparse.Namespace(
                action="trace",
                kind="gitlab_job",
                job_id=9,
                lines=0,
                json=True,
                yaml=False,
                human=False,
            )
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["errors"][0] == {
        "source": "gitlab_action",
        "reason": "lines_must_be_positive_integer",
    }
    assert (
        COMBOS.execute_job_combo(
            argparse.Namespace(
                action="trace",
                kind="gitlab_job",
                job_id=9,
                lines=501,
                json=True,
                yaml=False,
                human=False,
            )
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["errors"][0] == {
        "source": "gitlab_action",
        "reason": "lines_must_be_between_1_and_500",
    }
    with monkeypatch.context() as mp:
        job_fwd: list[dict[str, object]] = []
        mp.setattr(
            COMBOS,
            "_execute_read_combo",
            lambda args, **kw: (job_fwd.append(dict(kw)), 0)[1],
        )
        assert (
            COMBOS.execute_job_combo(argparse.Namespace(action="trace", job_id=9)) == 0
        )
        assert job_fwd[-1]["body"] == {"lines": 80}

    # 3. Every rejected flag & minimal namespace on execute_mr_audit
    for argv, expected_reason in [
        (
            ["audit", "--title", "x", "--dry-run", "--json"],
            "audit_rejects_mutation_options",
        ),
        (
            ["audit", "--description-file", "d.md", "--dry-run", "--json"],
            "audit_rejects_mutation_options",
        ),
        (
            ["audit", "--milestone-id", "5", "--dry-run", "--json"],
            "audit_rejects_mutation_options",
        ),
        (
            ["audit", "--mr-iid", "12", "--source-branch", "a", "--dry-run", "--json"],
            "audit_with_mr_iid_rejects_list_options",
        ),
        (
            ["audit", "--mr-iid", "12", "--target-branch", "b", "--dry-run", "--json"],
            "audit_with_mr_iid_rejects_list_options",
        ),
        (
            ["audit", "--mr-iid", "12", "--state", "opened", "--dry-run", "--json"],
            "audit_with_mr_iid_rejects_list_options",
        ),
        (
            ["audit", "--mr-iid", "12", "--search", "ci", "--dry-run", "--json"],
            "audit_with_mr_iid_rejects_list_options",
        ),
        (
            ["audit", "--mr-iid", "12", "--limit", "5", "--dry-run", "--json"],
            "audit_with_mr_iid_rejects_list_options",
        ),
        (
            ["audit", "--mr-iid", "0", "--dry-run", "--json"],
            "mr_iid_must_be_positive_integer",
        ),
        (
            ["audit", "--limit", "0", "--dry-run", "--json"],
            "limit_must_be_positive_integer",
        ),
        (
            ["audit", "--limit", "21", "--dry-run", "--json"],
            "audit_limit_must_be_between_1_and_20",
        ),
        (
            ["audit", "--source-branch", "   ", "--dry-run", "--json"],
            "source_branch_required",
        ),
        (
            ["audit", "--target-branch", "   ", "--dry-run", "--json"],
            "target_branch_required",
        ),
        (["audit", "--search", "   ", "--dry-run", "--json"], "search_required"),
    ]:
        assert MR_CMD.main(argv) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": expected_reason,
        }

    with monkeypatch.context() as mp:
        mr_fwd: list[dict[str, object]] = []
        mp.setattr(
            COMBOS,
            "_execute_read_combo",
            lambda args, **kw: (mr_fwd.append(dict(kw)), 0)[1],
        )
        assert COMBOS.execute_mr_audit(argparse.Namespace(action="audit")) == 0
        assert mr_fwd[-1]["body"] == {"state": "opened", "limit": 10}
        assert (
            COMBOS.execute_mr_audit(
                argparse.Namespace(
                    action="audit",
                    state="merged",
                    limit=5,
                    source_branch="feat",
                    target_branch="main",
                    search="ci",
                )
            )
            == 0
        )
        assert mr_fwd[-1]["body"] == {
            "state": "merged",
            "limit": 5,
            "source_branch": "feat",
            "target_branch": "main",
            "search": "ci",
        }

    # 4. _execute_read_combo contracts: apply/confirm_plan/live_plan, timeout, dry-run output/receipt/log,
    #    group target rejection, target/binding/selection/routing/revision/tested_revision forwarding
    for flag_kwargs in (
        {"apply": True},
        {"confirm_plan": "a" * 64},
        {"live_plan": True},
    ):
        ns = PIPELINE_CMD.build_parser().parse_args(["list", "--dry-run", "--json"])
        for k, v in flag_kwargs.items():
            setattr(ns, k, v)
        assert (
            COMBOS._execute_read_combo(
                ns,
                kind="gitlab_pipeline",
                operation="list",
                body={"limit": 20},
                resource_id=None,
                callback_cls=COMBOS.ListPipelines,
            )
            == 2
        )
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": "read_operation_rejects_apply_options",
        }

    for argv, expected_reason in [
        (
            ["list", "--dry-run", "--receipt-out", "r.json", "--json"],
            "receipt_out_requires_live_run",
        ),
        (
            ["list", "--dry-run", "--output-dir", str(tmp_path), "--json"],
            "dry_run_cannot_write_output",
        ),
        (
            ["list", "--dry-run", "--log-file", str(tmp_path / "a.log"), "--json"],
            "dry_run_cannot_write_output",
        ),
        (["list", "--dry-run", "--timeout", "0", "--json"], "timeout_out_of_range"),
    ]:
        assert PIPELINE_CMD.main(argv) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": expected_reason,
        }

    # Group-only target rejected with operation_requires_project
    grp_dir = tmp_path / "grp"
    grp_dir.mkdir()
    group_target = _write_target(grp_dir, include_group=True)
    with monkeypatch.context() as mp:
        mp.setenv(TARGET_ENV, str(group_target))
        assert PIPELINE_CMD.main(["list", "--dry-run", "--json"]) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": "operation_requires_project",
        }

    # Dual project+group target on MR audit uses kind to select project
    both_target = tmp_path / "both.toml"
    both_target.write_text(
        "\n".join(
            [
                "[gitlab]",
                f'url = "{GITLAB_ORIGIN}"',
                f'project = "{PROJECT_PATH}"',
                f'group = "{GROUP_PATH}"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setenv(TARGET_ENV, str(both_target))
        assert MR_CMD.main(["audit", "--dry-run", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["target"] == {"kind": "project", "reference": PROJECT_PATH}
        assert out["target_file"] == str(both_target)
        assert isinstance(out["routing"], dict)

    # Spy validate_action_mode, resolve_gitlab_target, GlabAPIClient, bind_gitlab_session
    mode_calls: list[dict[str, object]] = []
    resolve_calls: list[dict[str, object]] = []
    orig_validate = COMBOS.validate_action_mode
    orig_resolve = COMBOS.resolve_gitlab_target
    orig_bind = GITLAB_ACTION.bind_gitlab_session
    seen_timeouts: list[object] = []
    seen_revisions: list[object] = []

    with monkeypatch.context() as mp:
        mp.setattr(
            COMBOS,
            "validate_action_mode",
            lambda **kw: (mode_calls.append(dict(kw)), orig_validate(**kw))[1],
        )

        def spy_resolve(
            t_arg: object,
            b_arg: object,
            *,
            dry_run: object = False,
            gitlab_selection: object = None,
        ) -> object:
            resolve_calls.append(
                {
                    "target": t_arg,
                    "binding": b_arg,
                    "dry_run": dry_run,
                    "gitlab_selection": gitlab_selection,
                }
            )
            return orig_resolve(
                str(target), None, dry_run=bool(dry_run), gitlab_selection=None
            )

        mp.setattr(COMBOS, "resolve_gitlab_target", spy_resolve)

        # Minimal namespace without timeout/receipt_out/output_dir/log_file -> default timeout 25
        min_ns = argparse.Namespace(
            action="list",
            dry_run=True,
            target=str(target),
            binding="b.toml",
            revision="c" * 40,
            json=True,
            yaml=False,
            human=False,
        )
        setattr(min_ns, TARGET.GITLAB_TARGET_DEST, ENDPOINTS.GITLAB_PUBLIC_SELECTOR)
        setattr(min_ns, TARGET.GITLAB_PROFILE_DEST, None)
        assert (
            COMBOS._execute_read_combo(
                min_ns,
                kind="gitlab_pipeline",
                operation="list",
                body={"limit": 5},
                resource_id=None,
                callback_cls=COMBOS.ListPipelines,
            )
            == 0
        )
        dry_spy = json.loads(capsys.readouterr().out)
        assert dry_spy["tested_revision"] == "c" * 40
        assert dry_spy["target_file"] == str(target)
        assert isinstance(dry_spy["routing"], dict)
        assert mode_calls[-1]["apply"] is False
        assert mode_calls[-1]["live_plan"] is False
        assert mode_calls[-1]["confirmed"] is False
        assert mode_calls[-1]["timeout"] == 25
        assert resolve_calls[-1] == {
            "target": str(target),
            "binding": "b.toml",
            "dry_run": True,
            "gitlab_selection": TARGET.GitLabSelection.from_args(min_ns),
        }

        # Live combo call forwards explicit timeout=17, revision, dry_run=False, and sets tested_revision
        live_api = ComboFakeAPI(
            {
                ("GET", f"projects/{PROJECT_ID}/pipelines?per_page=6&page=1"): [
                    [_sample_pipeline(301)]
                ]
            }
        )

        def fake_client(timeout: object = 25) -> ComboFakeAPI:
            seen_timeouts.append(timeout)
            return live_api

        def fake_bind(
            target_obj: object,
            *,
            target_kind: str,
            target_reference: str,
            target_source: str,
            revision: object = None,
        ) -> SESSION.BoundGitLabSession:
            seen_revisions.append(revision)
            real = orig_bind(
                target_obj,
                target_kind=target_kind,
                target_reference=target_reference,
                target_source=target_source,
                revision=revision,
            )
            return replace(
                real,
                skill={
                    **real.skill,
                    "revision": {
                        **real.skill["revision"],
                        "value": "1" * 40,
                        "verified": True,
                    },
                },
            )

        mp.setattr(GITLAB_ACTION, "GlabAPIClient", fake_client)
        mp.setattr(GITLAB_ACTION, "bind_gitlab_session", fake_bind)
        mp.setattr(
            GITLAB_ACTION,
            "check_gitlab_operation_access",
            lambda sess, api_client=None: _access_payload(),
        )
        assert (
            PIPELINE_CMD.main(
                [
                    "list",
                    "--limit",
                    "5",
                    "--timeout",
                    "17",
                    "--revision",
                    "d" * 40,
                    "--json",
                ]
            )
            == 0
        )
        live_spy = json.loads(capsys.readouterr().out)
        assert resolve_calls[-1]["dry_run"] is False
        assert seen_timeouts == [17]
        assert seen_revisions == ["d" * 40]
        assert live_spy["tested_revision"] == "1" * 40

        # Non-object error entry in callback result raises combo_read_error_invalid_shape
        class BadReadErrorCB(COMBOS.ListPipelines):
            def run(self) -> JSONObject:
                return {
                    "records": [],
                    "readback": {
                        "verified": True,
                        "target_id": PROJECT_ID,
                        "record_count": 0,
                        "truncated": False,
                    },
                    "errors": ["not-an-object"],
                }

        bad_err_ns = PIPELINE_CMD.build_parser().parse_args(["list", "--json"])
        assert (
            COMBOS._execute_read_combo(
                bad_err_ns,
                kind="gitlab_pipeline",
                operation="list",
                body={"limit": 5},
                resource_id=None,
                callback_cls=BadReadErrorCB,
            )
            == 2
        )
        bad_err_out = json.loads(capsys.readouterr().out)
        assert bad_err_out["errors"][0] == {
            "source": "gitlab_action",
            "reason": "combo_read_error_invalid_shape",
        }


def test_close_out_digest_and_execute_milestone_close_out_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify _close_out_plan_digest keys and every execute_milestone_close_out branch."""
    route = TARGET.GitLabRoute(
        gitlab="gitlab", kubernetes=None, harbor=None, selected_by="legacy"
    )
    plan_with_route = ACTIONS.ActionPlan(
        kind="gitlab_milestone",
        operation="close-out",
        origin=GITLAB_ORIGIN,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file="/tmp/target.toml",
        target_source="env;project",
        body={"allow_open_issues": True, "start_date": "2026-12-01"},
        resource_id=77,
        revision="a" * 40,
        routing=route,
    )
    snap: JSONObject = {"milestone_id": 77, "open_issue_count": 0}
    expected_digest_payload = {
        "schema_version": "1.0",
        "kind": "gitlab_milestone",
        "operation": "close-out",
        "origin": GITLAB_ORIGIN,
        "target_kind": "project",
        "target_reference": PROJECT_PATH,
        "target_file": "/tmp/target.toml",
        "target_source": "env;project",
        "body": {"allow_open_issues": True, "start_date": "2026-12-01"},
        "resource_id": 77,
        "revision": "a" * 40,
        "close_out_snapshot": snap,
        "routing": route.as_dict(),
    }
    assert COMBOS._close_out_plan_digest(plan_with_route, snap) == REPORT.plan_digest(
        expected_digest_payload
    )

    plan_no_route = replace(plan_with_route, routing=None)
    expected_no_route = {
        k: v for k, v in expected_digest_payload.items() if k != "routing"
    }
    assert COMBOS._close_out_plan_digest(plan_no_route, snap) == REPORT.plan_digest(
        expected_no_route
    )

    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    # Every rejected unrelated flag + mode errors + date/id errors + exact source
    for argv, expected_reason in [
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--title",
                "x",
                "--dry-run",
                "--json",
            ],
            "close_out_rejects_unrelated_options",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--description-file",
                "d.md",
                "--dry-run",
                "--json",
            ],
            "close_out_rejects_unrelated_options",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--state",
                "active",
                "--dry-run",
                "--json",
            ],
            "close_out_rejects_unrelated_options",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--search",
                "s",
                "--dry-run",
                "--json",
            ],
            "close_out_rejects_unrelated_options",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--limit",
                "5",
                "--dry-run",
                "--json",
            ],
            "close_out_rejects_unrelated_options",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--timeout",
                "0",
                "--dry-run",
                "--json",
            ],
            "timeout_out_of_range",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--dry-run",
                "--receipt-out",
                "r.json",
                "--json",
            ],
            "receipt_out_requires_live_run",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--dry-run",
                "--output-dir",
                str(tmp_path),
                "--json",
            ],
            "dry_run_cannot_write_output",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--dry-run",
                "--log-file",
                str(tmp_path / "x.log"),
                "--json",
            ],
            "dry_run_cannot_write_output",
        ),
        (
            ["close-out", "--milestone-id", "77", "--confirm-plan", "a" * 64, "--json"],
            "confirm_plan_requires_apply",
        ),
        (
            ["close-out", "--milestone-id", "0", "--dry-run", "--json"],
            "milestone_id_must_be_positive_integer",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--start-date",
                "bad",
                "--dry-run",
                "--json",
            ],
            "start_date_must_be_yyyy_mm_dd",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--due-date",
                "bad",
                "--dry-run",
                "--json",
            ],
            "due_date_must_be_yyyy_mm_dd",
        ),
        (
            [
                "close-out",
                "--milestone-id",
                "77",
                "--start-date",
                "2026-12-31",
                "--due-date",
                "2026-12-01",
                "--dry-run",
                "--json",
            ],
            "start_date_after_due_date",
        ),
        (
            ["close-out", "--milestone-id", "77", "--apply", "--json"],
            "confirm_plan_mismatch_rerun_live_plan",
        ),
        (
            ["close-out", "--milestone-id", "77", "--apply", "--dry-run", "--json"],
            "apply_and_dry_run_conflict",
        ),
    ]:
        assert MILESTONE_CMD.main(argv) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["errors"][0] == {
            "source": "gitlab_action",
            "reason": expected_reason,
        }

    # Same start_date == due_date is accepted, both appear in plan.fields, target_file & routing set
    assert (
        MILESTONE_CMD.main(
            [
                "close-out",
                "--milestone-id",
                "77",
                "--start-date",
                "2026-12-20",
                "--due-date",
                "2026-12-20",
                "--revision",
                "e" * 40,
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    same_day = json.loads(capsys.readouterr().out)
    assert set(same_day["plan"]["fields"]) == {
        "allow_open_issues",
        "due_date",
        "start_date",
    }
    assert (
        MILESTONE_CMD.main(
            [
                "close-out",
                "--milestone-id",
                "77",
                "--start-date",
                "2026-12-21",
                "--due-date",
                "2026-12-21",
                "--revision",
                "e" * 40,
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    next_day = json.loads(capsys.readouterr().out)
    assert same_day["plan"]["body_sha256"] != next_day["plan"]["body_sha256"]
    assert (
        MILESTONE_CMD.main(
            [
                "close-out",
                "--milestone-id",
                "77",
                "--start-date",
                "2026-12-20",
                "--due-date",
                "2026-12-21",
                "--revision",
                "e" * 40,
                "--dry-run",
                "--json",
            ]
        )
        == 0
    )
    diff_due = json.loads(capsys.readouterr().out)
    assert same_day["plan"]["body_sha256"] != diff_due["plan"]["body_sha256"]
    assert next_day["plan"]["body_sha256"] != diff_due["plan"]["body_sha256"]
    assert same_day["target_file"] == str(target)
    assert same_day["tested_revision"] == "e" * 40
    assert isinstance(same_day["routing"], dict)

    # Spy validate_action_mode, resolve_gitlab_target, _select_target, GlabAPIClient, bind_gitlab_session
    mode_calls: list[dict[str, object]] = []
    resolve_calls: list[dict[str, object]] = []
    select_kinds: list[object] = []
    seen_timeouts: list[object] = []
    seen_revisions: list[object] = []
    orig_validate = COMBOS.validate_action_mode
    orig_resolve = COMBOS.resolve_gitlab_target
    orig_select = COMBOS._select_target
    orig_bind = GITLAB_ACTION.bind_gitlab_session

    with monkeypatch.context() as mp:
        mp.setattr(
            COMBOS,
            "validate_action_mode",
            lambda **kw: (mode_calls.append(dict(kw)), orig_validate(**kw))[1],
        )

        def spy_resolve(
            t_arg: object,
            b_arg: object,
            *,
            dry_run: object = False,
            gitlab_selection: object = None,
        ) -> object:
            resolve_calls.append(
                {
                    "target": t_arg,
                    "binding": b_arg,
                    "dry_run": dry_run,
                    "gitlab_selection": gitlab_selection,
                }
            )
            return orig_resolve(
                str(target), None, dry_run=bool(dry_run), gitlab_selection=None
            )

        mp.setattr(COMBOS, "resolve_gitlab_target", spy_resolve)
        mp.setattr(
            COMBOS,
            "_select_target",
            lambda t, a, k: (select_kinds.append(k), orig_select(t, a, k))[1],
        )

        # Offline spy check (including default mode without --dry-run -> read_only=False selects OFFLINE)
        spy_ns = MILESTONE_CMD.build_parser().parse_args(
            [
                "close-out",
                "--milestone-id",
                "77",
                "--binding",
                "b.toml",
                CATALOG.GITLAB_TARGET_OPTION,
                ENDPOINTS.GITLAB_PUBLIC_SELECTOR,
                "--json",
            ]
        )
        spy_ns.target = str(target)
        assert COMBOS.execute_milestone_close_out(spy_ns) == 0
        default_off = json.loads(capsys.readouterr().out)
        assert default_off["status"] == STATUS.DRY_RUN
        assert mode_calls[-1]["read_only"] is False
        assert mode_calls[-1]["dry_run"] is False
        assert select_kinds[-1] == "gitlab_milestone"
        assert resolve_calls[-1] == {
            "target": str(target),
            "binding": "b.toml",
            "dry_run": True,
            "gitlab_selection": TARGET.GitLabSelection.from_args(spy_ns),
        }

        # Live-plan & apply: verify timeout, revision, tested_revision, snapshot in digest & plan,
        # exact confirm mismatch, LIVE_PLAN phase on failure, and PARTIAL when verified=False
        ms_active = _sample_milestone(77, state="active")
        live_api = ComboFakeAPI(
            {
                ("GET", f"projects/{PROJECT_ID}/milestones/77"): [
                    ms_active,
                    ms_active,
                    ms_active,
                    ms_active,
                ],
                (
                    "GET",
                    f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
                ): [[], [], [], []],
            }
        )

        def fake_client(timeout: object = 25) -> ComboFakeAPI:
            seen_timeouts.append(timeout)
            return live_api

        def fake_bind(
            target_obj: object,
            *,
            target_kind: str,
            target_reference: str,
            target_source: str,
            revision: object = None,
        ) -> SESSION.BoundGitLabSession:
            seen_revisions.append(revision)
            real = orig_bind(
                target_obj,
                target_kind=target_kind,
                target_reference=target_reference,
                target_source=target_source,
                revision=revision,
            )
            return replace(
                real,
                skill={
                    **real.skill,
                    "revision": {
                        **real.skill["revision"],
                        "value": "1" * 40,
                        "verified": True,
                    },
                },
            )

        mp.setattr(GITLAB_ACTION, "GlabAPIClient", fake_client)
        mp.setattr(GITLAB_ACTION, "bind_gitlab_session", fake_bind)
        mp.setattr(
            GITLAB_ACTION,
            "check_gitlab_operation_access",
            lambda sess, api_client=None: _access_payload(),
        )

        assert (
            MILESTONE_CMD.main(
                [
                    "close-out",
                    "--milestone-id",
                    "77",
                    "--revision",
                    "f" * 40,
                    "--dry-run",
                    "--json",
                ]
            )
            == 0
        )
        offline_same_rev = json.loads(capsys.readouterr().out)

        assert (
            MILESTONE_CMD.main(
                [
                    "close-out",
                    "--milestone-id",
                    "77",
                    "--live-plan",
                    "--timeout",
                    "19",
                    "--revision",
                    "f" * 40,
                    "--json",
                ]
            )
            == 0
        )
        lp_report = json.loads(capsys.readouterr().out)
        assert resolve_calls[-1]["dry_run"] is False
        assert seen_timeouts == [19]
        assert seen_revisions == ["f" * 40]
        assert lp_report["tested_revision"] == "1" * 40
        assert lp_report["plan_digest"] != offline_same_rev["plan_digest"]
        assert lp_report["plan"]["close_out_snapshot"]["milestone_id"] == 77

        # Exact confirm_plan_mismatch_rerun_live_plan error reason + full post-auth blocked envelope
        assert (
            MILESTONE_CMD.main(
                [
                    "close-out",
                    "--milestone-id",
                    "77",
                    "--apply",
                    "--confirm-plan",
                    "0" * 64,
                    "--json",
                ]
            )
            == 2
        )
        mismatch = json.loads(capsys.readouterr().out)
        assert (
            mismatch["errors"][0]["reason"] == "confirm_plan_mismatch_rerun_live_plan"
        )
        assert mismatch["phase"] == "ACCESS"
        assert mismatch["cleanup"] == {
            "status": "NOT_APPLICABLE",
            "reason": "no_write_attempted",
        }
        assert mismatch["identity"] == _access_payload()["identity"]
        assert mismatch["verified_target"] == _access_payload()["target"]
        assert isinstance(mismatch["credential_source"], str)
        assert isinstance(mismatch["credential_digest"], str)
        assert isinstance(mismatch["skill"], dict)
        assert mismatch["tested_revision"] == "1" * 40
        assert mismatch["plan"]["plan_digest"] == mismatch["plan_digest"]

        # Pre-auth post-plan failure: snapshot=None (confirmation_ready=False), absent
        # identity/credential keys (schema-valid), readback verified=False, _result status=BLOCKED
        seen_result_statuses: list[object] = []
        real_result = COMBOS._result

        def _spy_result(*a: object, **kw: object) -> JSONObject:
            seen_result_statuses.append(a[1])
            return real_result(*a, **kw)

        with monkeypatch.context() as mp_spy:
            mp_spy.setattr(COMBOS, "_result", _spy_result)
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--apply", "--json"]
                )
                == 2
            )
        assert seen_result_statuses == [STATUS.BLOCKED]
        no_confirm = json.loads(capsys.readouterr().out)
        _validate_combo(no_confirm)
        assert no_confirm["readback"] == {"verified": False}
        assert no_confirm["plan"]["confirmation_ready"] is False
        assert "close_out_snapshot" not in no_confirm["plan"]
        for absent_key in (
            "identity",
            "verified_target",
            "credential_source",
            "credential_digest",
            "skill",
        ):
            assert absent_key not in no_confirm

        # Human mode + JSON log event verifies _emit_failure kind, failure_source, and reason args
        assert (
            MILESTONE_CMD.main(
                [
                    "close-out",
                    "--milestone-id",
                    "77",
                    "--apply",
                    "--human",
                    "--log-format",
                    "json",
                ]
            )
            == 2
        )
        human_err_lines = capsys.readouterr().err.splitlines()
        expected_reason = no_confirm["errors"][0]["reason"]
        assert isinstance(expected_reason, str) and expected_reason
        assert any(line == f"BLOCKED: {expected_reason}" for line in human_err_lines)
        json_logs = [
            json.loads(line) for line in human_err_lines if line.startswith("{")
        ]
        assert any(
            entry.get("component") == "gitlab_milestone"
            and entry.get("error_class") == "gitlab_action"
            for entry in json_logs
        )

        # Mid-write uncertain failure (state.mutated is None) WITHOUT cleanup_failures -> BLOCKED cleanup
        with monkeypatch.context() as mp_mid_only:

            def _mid_write_only(state_obj: object, _callbacks: object) -> object:
                class _Runner:
                    def run(self) -> None:
                        state_obj.phase = "APPLY"
                        state_obj.mutated = None
                        raise API.GitLabAPIError("transport_lost")

                return _Runner()

            mp_mid_only.setattr(COMBOS, "WorkflowExecutor", _mid_write_only)
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 2
            )
            mid_only = json.loads(capsys.readouterr().out)
            _validate_combo(mid_only)
            assert mid_only["cleanup"] == {
                "status": "BLOCKED",
                "reason": "write_outcome_unverified",
            }

        # Mid-write uncertain failure (state.mutated is None) + genuine CleanupFailure -> translated error
        with monkeypatch.context() as mp_mid:

            def _mid_write_boom(state_obj: object, _callbacks: object) -> object:
                class _Runner:
                    def run(self) -> None:
                        state_obj.phase = "APPLY"
                        state_obj.mutated = None
                        state_obj.cleanup_failures.append(
                            {
                                "callback": "CloseOutMilestone",
                                "reason": "rollback_failed",
                            }
                        )
                        raise API.GitLabAPIError("transport_lost")

                return _Runner()

            mp_mid.setattr(COMBOS, "WorkflowExecutor", _mid_write_boom)
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 2
            )
            mid_blocked = json.loads(capsys.readouterr().out)
            _validate_combo(mid_blocked)
            assert mid_blocked["status"] == STATUS.BLOCKED
            assert mid_blocked["mutated"] is None
            assert mid_blocked["cleanup"] == {
                "status": "BLOCKED",
                "reason": "write_outcome_unverified",
            }
            assert any(
                err
                == {
                    "source": "cleanup.CloseOutMilestone",
                    "reason": "rollback_failed",
                }
                for err in mid_blocked["errors"]
            )

        # Post-write cleanup failure via real WorkflowExecutor preserves operation_result & translates CleanupFailure
        with monkeypatch.context() as mp_post_cleanup:
            mp_post_cleanup.setattr(
                COMBOS,
                "capture_close_out_snapshot",
                lambda *a, **kw: {
                    "milestone_id": 77,
                    "title": "Release 2.0",
                    "state": "active",
                    "start_date": "2026-12-01",
                    "due_date": "2026-12-31",
                    "open_issue_count": 0,
                    "open_issue_iids": [],
                    "open_issues_truncated": False,
                    "allow_open_issues": False,
                },
            )

            class _AppliedWithFailingCleanup(COMBOS.CloseOutMilestone):
                def run(self) -> JSONObject:
                    return {
                        "action": "APPLIED",
                        "verified": True,
                        "mutated": True,
                        "milestone_id": 77,
                        "title": "Release 2.0",
                        "state": "closed",
                        "start_date": "2026-12-01",
                        "due_date": "2026-12-31",
                        "open_issue_count": 0,
                        "open_issues_truncated": False,
                        "allow_open_issues": False,
                    }

                def cleanup(self) -> None:
                    raise RuntimeError("post_write_cleanup_boom")

            mp_post_cleanup.setattr(
                COMBOS, "CloseOutMilestone", _AppliedWithFailingCleanup
            )
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 0
            )
            lp_pc = json.loads(capsys.readouterr().out)
            assert (
                MILESTONE_CMD.main(
                    [
                        "close-out",
                        "--milestone-id",
                        "77",
                        "--apply",
                        "--confirm-plan",
                        lp_pc["plan_digest"],
                        "--json",
                    ]
                )
                == 2
            )
            pc_blocked = json.loads(capsys.readouterr().out)
            _validate_combo(pc_blocked)
            assert pc_blocked["status"] == STATUS.BLOCKED
            assert pc_blocked["mutated"] is True
            assert pc_blocked["result_action"] == STATUS.APPLIED
            assert pc_blocked["records"][0]["milestone_id"] == 77
            assert pc_blocked["readback"]["verified"] is True
            assert pc_blocked["cleanup"]["status"] == STATUS.BLOCKED
            assert any(
                err
                == {
                    "source": "cleanup._AppliedWithFailingCleanup",
                    "reason": "post_write_cleanup_boom",
                }
                for err in pc_blocked["errors"]
            )

        # Unwritable --receipt-out after --apply succeeds preserves report without unhandled OSError
        with monkeypatch.context() as mp_rec:
            mp_rec.setattr(
                COMBOS,
                "capture_close_out_snapshot",
                lambda *a, **kw: {
                    "milestone_id": 77,
                    "title": "Release 2.0",
                    "state": "active",
                    "start_date": "2026-12-01",
                    "due_date": "2026-12-31",
                    "open_issue_count": 0,
                    "open_issue_iids": [],
                    "open_issues_truncated": False,
                    "allow_open_issues": False,
                },
            )

            class _AppliedUpdate:
                def __init__(self, *, action: object) -> None:
                    self.action = action

                def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                    return {
                        "action": "APPLIED",
                        "verified": True,
                        "title": "Release 2.0",
                        "state": "closed",
                    }

            mp_rec.setattr(COMBOS, "UpdateMilestone", _AppliedUpdate)
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 0
            )
            lp_rec = json.loads(capsys.readouterr().out)
            # Passing a directory path as --receipt-out forces OSError during write_portable_receipt
            assert (
                MILESTONE_CMD.main(
                    [
                        "close-out",
                        "--milestone-id",
                        "77",
                        "--apply",
                        "--confirm-plan",
                        lp_rec["plan_digest"],
                        "--receipt-out",
                        str(tmp_path),
                        "--json",
                    ]
                )
                == 2
            )
            receipt_err = json.loads(capsys.readouterr().out)
            _validate_combo(receipt_err)
            assert receipt_err["status"] == STATUS.BLOCKED
            assert receipt_err["mutated"] is True
            assert receipt_err["plan"]["confirmation_ready"] is True
            assert any(
                err["source"] == "receipt_out"
                and err["reason"] == "receipt_unavailable"
                for err in receipt_err["errors"]
            )

        with monkeypatch.context() as mp_exc:
            mp_exc.setattr(
                COMBOS,
                "WorkflowExecutor",
                lambda *a, **kw: (_ for _ in ()).throw(KeyError("secret")),
            )
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 2
            )
            unexpected = json.loads(capsys.readouterr().out)
            assert unexpected["errors"][0]["reason"] == "unexpected_runtime_failure"

        with monkeypatch.context() as mp_long:
            long_msg = "x" * 245
            mp_long.setattr(
                COMBOS,
                "WorkflowExecutor",
                lambda *a, **kw: (_ for _ in ()).throw(ACTIONS.ActionError(long_msg)),
            )
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 2
            )
            long_out = json.loads(capsys.readouterr().out)
            assert len(long_out["errors"][0]["reason"]) == 240

        # Post-plan blocked after CloseOutMilestone sets state.mutated=False
        with monkeypatch.context() as mp_open:
            mp_open.setattr(
                COMBOS,
                "capture_close_out_snapshot",
                lambda *a, **kw: {
                    "milestone_id": 77,
                    "title": "Release 2.0",
                    "state": "active",
                    "start_date": "2026-12-01",
                    "due_date": "2026-12-31",
                    "open_issue_count": 1,
                    "open_issue_iids": [5],
                    "open_issues_truncated": False,
                    "allow_open_issues": False,
                },
            )
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 0
            )
            lp_open_snap = json.loads(capsys.readouterr().out)
            assert (
                MILESTONE_CMD.main(
                    [
                        "close-out",
                        "--milestone-id",
                        "77",
                        "--apply",
                        "--confirm-plan",
                        lp_open_snap["plan_digest"],
                        "--json",
                    ]
                )
                == 2
            )
            open_blocked = json.loads(capsys.readouterr().out)
            _validate_combo(open_blocked)
            assert open_blocked["mutated"] is False
            assert open_blocked["phase"] == "APPLY"
            assert open_blocked["records"] == []

        # state.phase == "LIVE_PLAN" retains phase and sanitized error reason if emission fails
        with monkeypatch.context() as mp_fail:
            mp_fail.setattr(
                COMBOS,
                "_emit_combo",
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("emit_boom")),
            )
            assert (
                MILESTONE_CMD.main(
                    ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
                )
                == 2
            )
            lp_failed = json.loads(capsys.readouterr().out)
            _validate_combo(lp_failed)
            assert lp_failed["phase"] == "LIVE_PLAN"
            assert lp_failed["errors"][0]["reason"] == "emit_boom"

        # Apply with verified=False -> PARTIAL status, snapshot in plan, tested_revision set
        class UnverifiedCloseOut(COMBOS.CloseOutMilestone):
            def run(self) -> JSONObject:
                return {
                    "action": "APPLIED",
                    "verified": False,
                    "mutated": True,
                    "milestone_id": 77,
                    "title": "Release 2.0",
                    "state": "active",
                    "start_date": "2026-12-01",
                    "due_date": "2026-12-31",
                    "open_issue_count": 0,
                    "open_issues_truncated": False,
                    "allow_open_issues": False,
                }

        mp.setattr(COMBOS, "CloseOutMilestone", UnverifiedCloseOut)
        assert (
            MILESTONE_CMD.main(
                [
                    "close-out",
                    "--milestone-id",
                    "77",
                    "--apply",
                    "--confirm-plan",
                    lp_report["plan_digest"],
                    "--revision",
                    "f" * 40,
                    "--json",
                ]
            )
            == 2
        )
        partial_report = json.loads(capsys.readouterr().out)
        assert partial_report["status"] == STATUS.PARTIAL
        assert partial_report["tested_revision"] == "1" * 40
        assert partial_report["plan"]["close_out_snapshot"]["milestone_id"] == 77


# ---------------------------------------------------------------------------
# 11. QA-hardening regression tests (redaction, trace errors, close-out, acceptance)
# ---------------------------------------------------------------------------


def test_normalize_job_trace_redacts_multiline_pem_and_yaml_block_secrets() -> None:
    """Verify multiline PEM keys (including boundary-straddling) and YAML block secrets redact."""
    pem_marker = " ".join(("PRIVATE", "KEY"))  # noqa: FLY002 - synthetic fixture avoids gitleaks match
    pem_body = "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQCsecret"
    pem_key = f"-----BEGIN {pem_marker}-----\n{pem_body}\n-----END {pem_marker}-----\n"
    yaml_block = "password: |\n  super-secret-yaml-line-1\n  super-secret-yaml-line-2\n"
    full_trace = f"header\n{pem_key}mid\n{yaml_block}tail\n"

    # Full trace fits in limit
    rec = COMBOS.normalize_job_trace(501, full_trace, 50)
    joined = "\n".join(rec["lines"])
    assert pem_body not in joined
    assert "super-secret-yaml-line-1" not in joined
    assert "super-secret-yaml-line-2" not in joined
    assert "[REDACTED]" in joined
    assert rec["lines"][-1] == "tail"

    # PEM straddling the -limit cutoff must still be redacted before slicing
    straddle = f"line0\n{pem_key}after1\nafter2\n"
    rec_small = COMBOS.normalize_job_trace(502, straddle, 3)
    joined_small = "\n".join(rec_small["lines"])
    assert pem_body not in joined_small
    assert "BEGIN PRIVATE KEY" not in joined_small
    assert rec_small["lines"][-2:] == ["after1", "after2"]


def test_triage_pipeline_trace_error_classification_and_pipeline_id_filter_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify triage surfaces timeout as PARTIAL, re-raises 401/403 as BLOCKED, and rejects --pipeline-id+--ref."""
    # Reject --pipeline-id combined with --ref or --status
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))
    for extra in (["--ref", "main"], ["--status", "failed"]):
        rc = PIPELINE_CMD.main(
            ["triage", "--pipeline-id", "301", *extra, "--dry-run", "--json"]
        )
        assert rc == 2
        blocked = json.loads(capsys.readouterr().out)
        assert (
            blocked["errors"][0]["reason"]
            == "triage_with_pipeline_id_rejects_list_options"
        )

    # Operational trace error (timeout) -> PARTIAL with job_trace:<id> error
    api_timeout = ComboFakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/pipelines/301"): [_sample_pipeline(301)],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/301/jobs?scope%5B%5D=failed&per_page=6&page=1",
            ): [[_sample_job(901)]],
        },
        traces={f"projects/{PROJECT_ID}/jobs/901/trace": API.GitLabAPIError("timeout")},
    )
    _patch_live(monkeypatch, tmp_path, api_timeout)
    rc = PIPELINE_CMD.main(["triage", "--pipeline-id", "301", "--json"])
    assert rc == 2
    partial = json.loads(capsys.readouterr().out)
    _validate_combo(partial)
    assert partial["status"] == STATUS.PARTIAL
    assert partial["errors"] == [{"source": "job_trace:901", "reason": "timeout"}]
    assert partial["records"][0]["failed_jobs"][0]["trace"] is None

    # Terminal auth/authorization error -> BLOCKED (never swallowed)
    for reason in ("authentication", "authorization"):
        api_auth = ComboFakeAPI(
            {
                ("GET", f"projects/{PROJECT_ID}/pipelines/301"): [
                    _sample_pipeline(301)
                ],
                (
                    "GET",
                    f"projects/{PROJECT_ID}/pipelines/301/jobs?scope%5B%5D=failed&per_page=6&page=1",
                ): [[_sample_job(901)]],
            },
            traces={
                f"projects/{PROJECT_ID}/jobs/901/trace": API.GitLabAPIError(reason)
            },
        )
        _patch_live(monkeypatch, tmp_path, api_auth)
        rc = PIPELINE_CMD.main(["triage", "--pipeline-id", "301", "--json"])
        assert rc == 2
        blocked = json.loads(capsys.readouterr().out)
        assert blocked["status"] == STATUS.BLOCKED
        assert blocked["errors"][0]["reason"] == reason


def test_close_out_preserves_unverified_errors_consistent_blocked_plan_and_single_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CloseOutMilestone propagates unverified errors/cleanup, consistent blocked digests, and single snapshot."""
    ms_active = _sample_milestone(77, state="active")
    session = _make_session(tmp_path, target_kind="project")
    with pytest.raises(ACTIONS.ActionError, match=r"^close_out_scope_mismatch$"):
        COMBOS.capture_close_out_snapshot(
            ComboFakeAPI({}), session, "group", GROUP_ID, 77, allow_open_issues=False
        )

    # Blocked apply (milestone_has_open_issues) retains live-plan digest & snapshot, and fetches snapshot only once
    snapshot_calls: list[int] = []
    real_capture = COMBOS.capture_close_out_snapshot

    def _counting_capture(*a, **kw):
        snapshot_calls.append(1)
        return real_capture(*a, **kw)

    api_open = ComboFakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/milestones/77"): [ms_active, ms_active],
            (
                "GET",
                f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
            ): [
                [_sample_issue(5)],
                [_sample_issue(5)],
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api_open)
    monkeypatch.setattr(COMBOS, "capture_close_out_snapshot", _counting_capture)

    assert (
        MILESTONE_CMD.main(
            ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
        )
        == 0
    )
    lp = json.loads(capsys.readouterr().out)
    snapshot_calls.clear()

    assert (
        MILESTONE_CMD.main(
            [
                "close-out",
                "--milestone-id",
                "77",
                "--apply",
                "--confirm-plan",
                lp["plan_digest"],
                "--json",
            ]
        )
        == 2
    )
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == STATUS.BLOCKED
    assert blocked["plan_digest"] == lp["plan_digest"]
    assert blocked["plan"]["confirmation_ready"] is True
    assert blocked["plan"]["close_out_snapshot"]["open_issue_count"] == 1
    assert len(snapshot_calls) == 1

    # Unverified write from UpdateMilestone propagates errors + cleanup.status == NOT_PERFORMED
    monkeypatch.setattr(COMBOS, "capture_close_out_snapshot", real_capture)
    api_unverified = ComboFakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/milestones/77"): [ms_active, ms_active],
            (
                "GET",
                f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
            ): [
                [],
                [],
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api_unverified)
    assert (
        MILESTONE_CMD.main(
            ["close-out", "--milestone-id", "77", "--live-plan", "--json"]
        )
        == 0
    )
    lp2 = json.loads(capsys.readouterr().out)

    class _UnverifiedUpdate:
        def __init__(self, action) -> None:
            self.action = action

        def execute(self, api, session, target_id: int) -> JSONObject:
            return API.unverified_write(
                target_id,
                {"milestone_id": 77, "title": "Release 2.0", "state": "active"},
                "milestone_readback_unavailable",
            )

    monkeypatch.setattr(COMBOS, "UpdateMilestone", _UnverifiedUpdate)
    rc = MILESTONE_CMD.main(
        [
            "close-out",
            "--milestone-id",
            "77",
            "--apply",
            "--confirm-plan",
            lp2["plan_digest"],
            "--json",
        ]
    )
    assert rc == 2
    partial = json.loads(capsys.readouterr().out)
    _validate_combo(partial)
    assert partial["status"] == STATUS.PARTIAL
    assert partial["cleanup"]["status"] == "NOT_PERFORMED"
    assert partial["errors"] == [
        {"source": f"project:{PROJECT_ID}", "reason": "milestone_readback_unavailable"}
    ]

    # Even if UpdateMilestone reports verified=True, non-empty errors or BLOCKED/PARTIAL cleanup
    # keeps overall status PARTIAL (preserving schema invariant errors.maxItems=0 on PASS).
    for cleanup_status, outcome_errors in (
        ("BLOCKED", []),
        ("PARTIAL", []),
        ("NOT_APPLICABLE", [{"project_id": PROJECT_ID, "reason": "readback_warning"}]),
    ):
        api_cleanup = ComboFakeAPI(
            {
                ("GET", f"projects/{PROJECT_ID}/milestones/77"): [ms_active],
                (
                    "GET",
                    f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
                ): [[]],
            }
        )
        _patch_live(monkeypatch, tmp_path, api_cleanup)

        class _VerifiedWithWarning:
            def __init__(
                self,
                action: object,
                _cs: str = cleanup_status,
                _errs: list[JSONObject] = outcome_errors,
            ) -> None:
                self.action = action
                self._cs = _cs
                self._errs = _errs

            def execute(
                self, api: object, session: object, target_id: int
            ) -> JSONObject:
                return {
                    "action": "APPLIED",
                    "verified": True,
                    "title": "Release 2.0",
                    "state": "closed",
                    "cleanup": {"status": self._cs, "reason": "cleanup_warning"},
                    "errors": list(self._errs),
                }

        monkeypatch.setattr(COMBOS, "UpdateMilestone", _VerifiedWithWarning)
        rc_warn = MILESTONE_CMD.main(
            [
                "close-out",
                "--milestone-id",
                "77",
                "--apply",
                "--confirm-plan",
                lp2["plan_digest"],
                "--json",
            ]
        )
        assert rc_warn == 2
        warn_doc = json.loads(capsys.readouterr().out)
        if cleanup_status != "PARTIAL":
            _validate_combo(warn_doc)
        assert warn_doc["status"] == STATUS.PARTIAL


def test_format_combo_human_sanitizes_and_output_dir_writes_combo_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ensure format_combo_human strips escapes/secrets and --output-dir writes combo human text."""
    api = ComboFakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/pipelines?per_page=21&page=1"): [
                [
                    {
                        **_sample_pipeline(
                            301,
                            status="failed",
                            ref="\x1b[31mmain-glpat-secret123456\x1b[0m",
                        ),
                    }
                ]
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api)
    out_dir = tmp_path / "reports"
    rc = PIPELINE_CMD.main(["list", "--output-dir", str(out_dir), "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    text_path = Path(report["report_files"]["text"])
    text = text_path.read_text(encoding="utf-8")
    assert "PASS  gitlab_pipeline list" in text
    assert "#301 [failed]" in text
    assert "glpat-secret123456" not in text
    assert "\x1b" not in text
    assert "0/0 terminal" not in text


def test_check_live_acceptance_accepts_and_validates_all_combo_receipts() -> None:
    """Verify tools/check_live_acceptance._check_gitlab_receipt accepts valid combo receipts and rejects tampered ones."""
    import importlib.util
    from datetime import UTC, datetime

    spec = importlib.util.spec_from_file_location(
        "check_live_acceptance_combo_test",
        REPO_ROOT / "tools" / "check_live_acceptance.py",
    )
    assert spec is not None and spec.loader is not None
    acc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(acc)

    now = datetime(2026, 12, 20, 17, 0, tzinfo=UTC)
    digest = "d" * 64
    base_required = {
        "execution_host": "test-host",
        "origin": GITLAB_ORIGIN,
        "username": "ci-bot",
        "identity_id": 9,
        "credential_source": "file:path:abc",
        "credential_digest": "sha256:" + "a" * 64,
        "target_kind": "project",
        "target_id": PROJECT_ID,
        "target_path": PROJECT_PATH,
    }
    base_receipt: JSONObject = {
        "schema_version": "1.1",
        "status": STATUS.PASS,
        "captured_at": now.isoformat(),
        "execution_host": "test-host",
        "origin": GITLAB_ORIGIN,
        "tested_revision": "1" * 40,
        "identity": {
            "id": 9,
            "username": "ci-bot",
            "web_url": f"{GITLAB_ORIGIN}/ci-bot",
        },
        "verified_target": {
            "kind": "project",
            "id": PROJECT_ID,
            "full_path": PROJECT_PATH,
            "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}",
        },
        "credential_source": "file:path:abc",
        "credential_digest": "sha256:" + "a" * 64,
        "target_source": "env:CI_SKILLS_TARGET",
        "skill": {
            "algorithm": "sha256-tree-v1",
            "digest": "b" * 64,
            "functional_digest": digest,
            "file_count": 100,
            "revision": {
                "source": "installer_record",
                "value": "1" * 40,
                "verified": True,
            },
            "consuming_project": {"commit": None, "source": None},
        },
        "errors": [],
    }

    for kind, op in (
        ("gitlab_pipeline", "list"),
        ("gitlab_pipeline", "triage"),
        ("gitlab_job", "trace"),
        ("gitlab_merge_request", "audit"),
        ("gitlab_merge_request", "list"),
    ):
        receipt = {
            **deepcopy(base_receipt),
            "kind": kind,
            "operation": op,
            "phase": "READ",
            "mutated": False,
            "records": [],
            "readback": {
                "verified": True,
                "target_id": PROJECT_ID,
                "record_count": 0,
                "truncated": False,
            },
            "summary": {"record_count": 0, "error_count": 0},
        }
        req = {**base_required, "kind": kind, "operation": op, "result_action": None}
        assert (
            acc._check_gitlab_receipt(f"{kind}-{op}.json", receipt, req, digest, now, 7)
            == []
        )

        tampered = deepcopy(receipt)
        tampered["readback"]["record_count"] = 99
        problems = acc._check_gitlab_receipt(
            f"{kind}-{op}.json", tampered, req, digest, now, 7
        )
        assert f"{kind}-{op}.json:operation_readback_missing" in problems

    for action, mutated in ((STATUS.APPLIED, True), (STATUS.NO_OP, False)):
        receipt = {
            **deepcopy(base_receipt),
            "kind": "gitlab_milestone",
            "operation": "close-out",
            "phase": "APPLY",
            "mutated": mutated,
            "result_action": action,
            "records": [{"action": action, "verified": True}],
            "readback": {"action": action, "verified": True},
        }
        req = {
            **base_required,
            "kind": "gitlab_milestone",
            "operation": "close-out",
            "result_action": action,
        }
        assert (
            acc._check_gitlab_receipt("close-out.json", receipt, req, digest, now, 7)
            == []
        )

    # Also exercise _check_targeted_receipt end-to-end (schema dispatch + allowlist + rejection)
    review = acc.AcceptanceReview(
        setup={},
        receipts={},
        skill_root=REPO_ROOT / "ci-skills",
        now=now,
        max_age_days=7,
    )

    def _combo_plan(
        operation: str,
        fields: list[str],
        *,
        resource_id: Optional[int] = None,
        confirmation_ready: bool = False,
    ) -> JSONObject:
        return {
            "operation": operation,
            "target_kind": "project",
            "target_reference": PROJECT_PATH,
            "resource_id": resource_id,
            "project_ids": None,
            "confirmation_ready": confirmation_ready,
            "fields": fields,
            "body_sha256": "c" * 64,
            "plan_digest": "e" * 64,
            "one_time_sink_required": False,
        }

    targeted_base = deepcopy(base_receipt)
    targeted_base["skill"]["functional_digest"] = review.functional_digest
    targeted_base["target"] = {"kind": "project", "reference": PROJECT_PATH}
    targeted_base["target_file"] = "path:abc"
    valid_targeted_receipts: list[tuple[str, JSONObject]] = [
        (
            "pipeline-list.json",
            {
                **deepcopy(targeted_base),
                "kind": "gitlab_pipeline",
                "operation": "list",
                "phase": "READ",
                "mutated": False,
                "plan_digest": "e" * 64,
                "plan": _combo_plan("list", ["limit"]),
                "records": [],
                "readback": {
                    "verified": True,
                    "target_id": PROJECT_ID,
                    "record_count": 0,
                    "truncated": False,
                },
                "summary": {"record_count": 0, "error_count": 0},
            },
        ),
        (
            "pipeline-triage.json",
            {
                **deepcopy(targeted_base),
                "kind": "gitlab_pipeline",
                "operation": "triage",
                "phase": "READ",
                "mutated": False,
                "plan_digest": "e" * 64,
                "plan": _combo_plan("triage", ["lines", "max_jobs"]),
                "records": [
                    {
                        "pipeline": COMBOS.normalize_pipeline_summary(
                            _sample_pipeline(301, status="failed")
                        ),
                        "failed_job_count": 0,
                        "failed_jobs_truncated": False,
                        "failed_jobs": [],
                    }
                ],
                "readback": {
                    "verified": True,
                    "target_id": PROJECT_ID,
                    "record_count": 1,
                    "truncated": False,
                },
                "summary": {"record_count": 1, "error_count": 0},
            },
        ),
        (
            "job-trace.json",
            {
                **deepcopy(targeted_base),
                "kind": "gitlab_job",
                "operation": "trace",
                "phase": "READ",
                "mutated": False,
                "plan_digest": "e" * 64,
                "plan": _combo_plan("trace", ["lines"], resource_id=501),
                "records": [COMBOS.normalize_job_trace(501, "ok\n", 10)],
                "readback": {
                    "verified": True,
                    "target_id": PROJECT_ID,
                    "record_count": 1,
                    "truncated": False,
                },
                "summary": {"record_count": 1, "error_count": 0},
            },
        ),
        (
            "mr-audit.json",
            {
                **deepcopy(targeted_base),
                "kind": "gitlab_merge_request",
                "operation": "audit",
                "phase": "READ",
                "mutated": False,
                "plan_digest": "e" * 64,
                "plan": _combo_plan("audit", ["limit", "state"]),
                "records": [],
                "readback": {
                    "verified": True,
                    "target_id": PROJECT_ID,
                    "record_count": 0,
                    "truncated": False,
                },
                "summary": {"record_count": 0, "error_count": 0},
            },
        ),
        (
            "milestone-close-out.json",
            {
                **deepcopy(targeted_base),
                "kind": "gitlab_milestone",
                "operation": "close-out",
                "phase": "APPLY",
                "mutated": True,
                "result_action": STATUS.APPLIED,
                "plan_digest": "e" * 64,
                "plan": _combo_plan(
                    "close-out",
                    ["allow_open_issues"],
                    resource_id=77,
                    confirmation_ready=True,
                ),
                "records": [
                    {
                        "action": STATUS.APPLIED,
                        "verified": True,
                        "mutated": True,
                        "milestone_id": 77,
                        "title": "Release 2.0",
                        "state": "closed",
                        "start_date": "2026-12-01",
                        "due_date": "2026-12-31",
                        "open_issue_count": 0,
                        "open_issues_truncated": False,
                        "allow_open_issues": False,
                    }
                ],
                "readback": {
                    "action": STATUS.APPLIED,
                    "verified": True,
                    "mutated": True,
                    "milestone_id": 77,
                    "title": "Release 2.0",
                    "state": "closed",
                    "start_date": "2026-12-01",
                    "due_date": "2026-12-31",
                    "open_issue_count": 0,
                    "open_issues_truncated": False,
                    "allow_open_issues": False,
                },
                "cleanup": {"status": "NOT_APPLICABLE", "reason": "no_cleanup_needed"},
                "summary": {"record_count": 1, "error_count": 0},
            },
        ),
    ]
    for fname, rec in valid_targeted_receipts:
        _validate_combo(rec)
        assert acc._check_targeted_receipt(fname, rec, review, required=None) == []

    bad_schema_receipt = deepcopy(valid_targeted_receipts[0][1])
    bad_schema_receipt["unexpected_extra_field"] = True
    assert "bad-combo.json:result_schema_invalid" in acc._check_targeted_receipt(
        "bad-combo.json", bad_schema_receipt, review, required=None
    )


def test_close_out_milestone_rejects_non_boolean_allow_open_issues(
    tmp_path: Path,
) -> None:
    """Direct CloseOutMilestone calls must reject truthy non-bool allow_open_issues."""
    plan = ACTIONS.ActionPlan(
        kind="gitlab_milestone",
        operation="close-out",
        origin=GITLAB_ORIGIN,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file="/tmp/target.toml",
        target_source="test",
        body={"allow_open_issues": "false"},
        resource_id=77,
    )
    session = _make_session(tmp_path)
    st = CALLBACK_STATE.GitLabState(session=session)
    st.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
    with pytest.raises(
        ACTIONS.ActionError, match=r"^allow_open_issues_must_be_boolean$"
    ):
        EXECUTOR.WorkflowExecutor(
            st, CALLBACKS.Callbacks([COMBOS.CloseOutMilestone(action=plan)])
        ).run()


def test_m1_hardening_sha_matching_milestone_id_human_and_selector_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify #239 fixes: head SHA matching, exact milestone ID, human digest/errors, and selector checks."""
    # 1) _select_head_pipeline & AuditMergeRequest head SHA matching
    head_sha = "b" * 40
    stale_sha = "a" * 40
    pipe_stale = {
        **_sample_pipeline(401, status="failed", ref="feat/12"),
        "sha": stale_sha,
    }
    pipe_head = {
        **_sample_pipeline(402, status="success", ref="feat/12"),
        "sha": head_sha,
    }
    mr_with_sha = {**_sample_mr(12), "sha": head_sha}
    assert COMBOS._select_head_pipeline(mr_with_sha, []) is None
    matched = COMBOS._select_head_pipeline(mr_with_sha, [pipe_stale, pipe_head])
    assert (
        matched is not None and matched["id"] == 402 and matched["status"] == "success"
    )
    # New push with no matching pipeline yet -> None (not stale pipeline)
    assert (
        COMBOS._select_head_pipeline({**_sample_mr(12), "sha": "c" * 40}, [pipe_stale])
        is None
    )
    # Merged-result and merge-train pipelines use merge commit SHA, matched by MR ref
    pipe_merged_1 = {
        **_sample_pipeline(403, status="failed", ref="refs/merge-requests/1/merge"),
        "sha": "d" * 40,
    }
    matched_merge = COMBOS._select_head_pipeline(
        {**_sample_mr(1), "sha": head_sha}, [pipe_merged_1, pipe_head]
    )
    assert matched_merge is not None and matched_merge["id"] == 403
    pipe_train_12 = {
        **_sample_pipeline(404, status="running", ref="refs/merge-requests/12/train"),
        "sha": "e" * 40,
    }
    matched_train = COMBOS._select_head_pipeline(
        mr_with_sha, [pipe_train_12, pipe_head]
    )
    assert matched_train is not None and matched_train["id"] == 404
    # Non-positive, bool, or non-int iid never matches synthetic merge refs
    for bad_iid in (0, True, "12"):
        bad_ref_pipe = {
            **_sample_pipeline(
                405, status="success", ref=f"refs/merge-requests/{bad_iid}/merge"
            ),
            "sha": "f" * 40,
        }
        assert (
            COMBOS._select_head_pipeline(
                {**_sample_mr(12), "iid": bad_iid, "sha": head_sha}, [bad_ref_pipe]
            )
            is None
        )
    # Missing or blank MR sha falls back to newest pipeline
    for fallback_mr in (
        _sample_mr(12),
        {**_sample_mr(12), "sha": ""},
        {**_sample_mr(12), "sha": 123},
    ):
        fb = COMBOS._select_head_pipeline(fallback_mr, [pipe_stale, pipe_head])
        assert fb is not None and fb["id"] == 401

    # Direct build_mr_audit_record head_pipeline_missing default vs True
    rec_no_pipes = COMBOS.build_mr_audit_record(
        READ.normalize_merge_request(mr_with_sha), None, [], 0, 0, False
    )
    assert rec_no_pipes["ready_to_merge"] is True
    assert rec_no_pipes["blockers"] == []
    rec_unmatched_head = COMBOS.build_mr_audit_record(
        READ.normalize_merge_request(mr_with_sha),
        None,
        [],
        0,
        0,
        False,
        head_pipeline_missing=True,
    )
    assert rec_unmatched_head["ready_to_merge"] is False
    assert rec_unmatched_head["blockers"] == ["head_pipeline_not_passed"]

    session = _make_session(tmp_path)
    sha_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [mr_with_sha],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [[pipe_stale, pipe_head]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [[]],
        },
    )
    audit_res = COMBOS.AuditMergeRequest(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request", operation="audit", resource_id=12
        )
    ).execute(sha_api, session, PROJECT_ID)
    assert audit_res["records"][0]["head_pipeline"]["id"] == 402
    assert audit_res["records"][0]["ready_to_merge"] is True

    # Audit-level regression: stale-only pipelines block readiness (head_pipeline_not_passed)
    stale_only_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [
                {**_sample_mr(12), "sha": "c" * 40}
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [[pipe_stale]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [[]],
        },
    )
    stale_audit = COMBOS.AuditMergeRequest(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request", operation="audit", resource_id=12
        )
    ).execute(stale_only_api, session, PROJECT_ID)
    assert stale_audit["records"][0]["head_pipeline"] is None
    assert stale_audit["records"][0]["ready_to_merge"] is False
    assert stale_audit["records"][0]["blockers"] == ["head_pipeline_not_passed"]

    # Audit-level regression: empty pipelines preserve ready_to_merge=True
    empty_pipes_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [mr_with_sha],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [[]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [[]],
        },
    )
    empty_audit = COMBOS.AuditMergeRequest(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request", operation="audit", resource_id=12
        )
    ).execute(empty_pipes_api, session, PROJECT_ID)
    assert empty_audit["records"][0]["head_pipeline"] is None
    assert empty_audit["records"][0]["ready_to_merge"] is True
    assert empty_audit["records"][0]["blockers"] == []

    # Audit-level regression: failed merged-result pipeline is not skipped for older source SHA
    pipe_merged_12 = {
        **_sample_pipeline(406, status="failed", ref="refs/merge-requests/12/merge"),
        "sha": "d" * 40,
    }
    merged_result_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/merge_requests/12"): [mr_with_sha],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/pipelines?per_page=20&page=1",
            ): [[pipe_merged_12, pipe_head]],
            (
                "GET",
                f"projects/{PROJECT_ID}/pipelines/406/jobs?scope%5B%5D=failed&per_page=100&page=1",
            ): [[_sample_job(955, name="merge-check", stage="test")]],
            (
                "GET",
                f"projects/{PROJECT_ID}/merge_requests/12/discussions?per_page=100&page=1",
            ): [[]],
        },
    )
    merged_audit = COMBOS.AuditMergeRequest(
        action=COMBOS.ComboAction(
            kind="gitlab_merge_request", operation="audit", resource_id=12
        )
    ).execute(merged_result_api, session, PROJECT_ID)
    assert merged_audit["records"][0]["head_pipeline"]["id"] == 406
    assert merged_audit["records"][0]["failed_job_ids"] == [955]
    assert merged_audit["records"][0]["ready_to_merge"] is False
    assert merged_audit["records"][0]["blockers"] == [
        "head_pipeline_failed",
        "failed_jobs_present",
    ]

    # 2) capture_close_out_snapshot filters out closed issues and binds global IDs for groups
    project_api = SessionCheckingComboFakeAPI(
        session,
        {
            ("GET", f"projects/{PROJECT_ID}/milestones/77"): [_sample_milestone(77)],
            (
                "GET",
                f"projects/{PROJECT_ID}/milestones/77/issues?per_page=100&page=1",
            ): [[_sample_issue(5, state="opened"), _sample_issue(6, state="closed")]],
        },
    )
    proj_snap = COMBOS.capture_close_out_snapshot(
        project_api, session, "project", PROJECT_ID, 77, allow_open_issues=False
    )
    assert proj_snap["open_issue_count"] == 1
    assert proj_snap["open_issue_iids"] == [5]

    group_session = _make_session(tmp_path, target_kind="group")
    issue_proj_a = {**_sample_issue(5, state="opened"), "id": 805}
    issue_proj_b = {**_sample_issue(5, state="opened"), "id": 905}
    issue_closed = {**_sample_issue(7, state="closed"), "id": 907}
    group_api = SessionCheckingComboFakeAPI(
        group_session,
        {
            ("GET", f"groups/{GROUP_ID}/milestones/77"): [_sample_milestone(77)],
            (
                "GET",
                f"groups/{GROUP_ID}/milestones/77/issues?per_page=100&page=1",
            ): [[issue_proj_a, issue_proj_b, issue_closed]],
        },
    )
    group_snap = COMBOS.capture_close_out_snapshot(
        group_api, group_session, "group", GROUP_ID, 77, allow_open_issues=False
    )
    assert group_snap["open_issue_count"] == 2
    assert group_snap["open_issue_iids"] == [805, 905]

    # Group issue with invalid global id raises issue_id_missing_id
    with monkeypatch.context() as mp:

        class _GoodMS:
            def __init__(self, *, action: object) -> None:
                self.action = action

            def execute(self, api: object, sess: object, tid: int) -> JSONObject:
                return {
                    "records": [_sample_milestone(77)],
                    "readback": {"truncated": False},
                }

        mp.setattr(COMBOS, "ReadMilestone", _GoodMS)
        mp.setattr(
            COMBOS,
            "_fetch_bounded_list",
            lambda *a, **kw: ([{"id": 0, "iid": 5, "state": "opened"}], False),
        )
        mp.setattr(COMBOS, "normalize_issue", lambda item: item)
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_id_missing_id$"):
            COMBOS.capture_close_out_snapshot(
                SessionCheckingComboFakeAPI(group_session),
                group_session,
                "group",
                GROUP_ID,
                77,
                allow_open_issues=False,
            )

    # CloseOutMilestone blocks fail-closed when open_issues_truncated=True even if open_issue_count==0
    plan_no_allow = ACTIONS.ActionPlan(
        kind="gitlab_milestone",
        operation="close-out",
        origin=GITLAB_ORIGIN,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file="/tmp/target.toml",
        target_source="test",
        body={"allow_open_issues": False},
        resource_id=77,
    )
    st_trunc = CALLBACK_STATE.GitLabState(session=session)
    st_trunc.gitlab = SESSION.GitLabService(ComboFakeAPI(), session, PROJECT_ID)
    with pytest.raises(ACTIONS.ActionError, match=r"^milestone_has_open_issues$"):
        EXECUTOR.WorkflowExecutor(
            st_trunc,
            CALLBACKS.Callbacks(
                [
                    COMBOS.CloseOutMilestone(
                        action=plan_no_allow,
                        snapshot={
                            "milestone_id": 77,
                            "title": "Release 2.0",
                            "state": "active",
                            "start_date": "2026-12-01",
                            "due_date": "2026-12-31",
                            "open_issue_count": 0,
                            "open_issue_iids": [],
                            "open_issues_truncated": True,
                            "allow_open_issues": False,
                        },
                    )
                ]
            ),
        ).run()
    assert st_trunc.mutated is False

    # 3) format_combo_human: plan_digest on close-out PLANNED and sanitized errors on PARTIAL
    planned_human = COMBOS.format_combo_human(
        {
            "kind": "gitlab_milestone",
            "status": STATUS.PLANNED,
            "operation": "close-out",
            "target": {"reference": PROJECT_PATH},
            "plan_digest": "a" * 64,
            "readback": {
                "close_out_snapshot": {
                    "milestone_id": 77,
                    "state": "active",
                    "title": "Release 2.0",
                    "open_issue_count": 0,
                }
            },
            "records": [],
            "errors": [],
        }
    )
    assert f"Plan digest: {'a' * 64}\n" in planned_human
    assert " (truncated)" not in planned_human
    assert "Errors:" not in planned_human
    # Truncated close-out snapshot shows (truncated), long plan_digest truncates at 128,
    # non-list or non-dict-only errors omit bare Errors: header.
    long_digest_human = COMBOS.format_combo_human(
        {
            "kind": "gitlab_milestone",
            "status": STATUS.PLANNED,
            "operation": "close-out",
            "plan_digest": "d" * 135,
            "readback": {
                "close_out_snapshot": {
                    "milestone_id": 77,
                    "state": "active",
                    "title": "Release 2.0",
                    "open_issue_count": 0,
                    "open_issues_truncated": True,
                }
            },
            "errors": "not-a-list",
        }
    )
    assert "open_issues=0 (truncated)\n" in long_digest_human
    assert f"Plan digest: {'d' * 128}\n" in long_digest_human
    assert "Errors:" not in long_digest_human
    assert "Errors:" not in COMBOS.format_combo_human(
        {
            "kind": "gitlab_pipeline",
            "status": STATUS.PARTIAL,
            "operation": "triage",
            "errors": ["non-dict-only"],
        }
    )
    # Omit Plan digest when not PLANNED, not close-out, or empty/non-str digest
    for non_planned in (
        {
            "kind": "gitlab_milestone",
            "status": STATUS.PASS,
            "operation": "close-out",
            "plan_digest": "a" * 64,
        },
        {
            "kind": "gitlab_pipeline",
            "status": STATUS.PLANNED,
            "operation": "triage",
            "plan_digest": "a" * 64,
        },
        {
            "kind": "gitlab_milestone",
            "status": STATUS.PLANNED,
            "operation": "close-out",
            "plan_digest": "",
        },
        {
            "kind": "gitlab_milestone",
            "status": STATUS.PLANNED,
            "operation": "close-out",
            "plan_digest": 99,
        },
    ):
        assert "Plan digest:" not in COMBOS.format_combo_human(non_planned)

    partial_human = COMBOS.format_combo_human(
        {
            "kind": "gitlab_pipeline",
            "status": STATUS.PARTIAL,
            "operation": "triage",
            "target": {"reference": PROJECT_PATH},
            "records": [],
            "errors": [
                "skip-non-dict",
                {},
                {
                    "source": "job_trace:901",
                    "reason": "timeout\x1b[31m glpat-secret123456",
                },
                {"source": "s" * 130, "reason": "r" * 250},
            ],
        }
    )
    assert (
        "Errors:\n"
        "  : \n"
        "  job_trace:901: timeout [REDACTED]\n"
        f"  {'s' * 120}: {'r' * 240}\n"
    ) in partial_human
    assert "glpat-secret123456" not in partial_human
    assert "\x1b" not in partial_human
