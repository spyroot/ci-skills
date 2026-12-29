"""Unit, schema, CLI, and combo tests for GitLab resource read verbs.

Why this suite exists:
    Verifies ``get`` and ``list`` read operations across ``gitlab_mr.py``,
    ``gitlab_issue.py``, ``gitlab_milestone.py``, and ``gitlab_wiki.py``:
    offline planning, argument validation, read-only guards on mutating verbs,
    strict schema compliance against ``gitlab-resource-read.schema.json``,
    bounded pagination and truncation detection, and multi-step
    ``WorkflowExecutor`` / ``DeferredCallback`` combo composition.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Final, Optional
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import import_script_module
from jsonschema import Draft202012Validator
from lib.python.core.json_types import JSONObject
from lib.python.core.project_binding import TARGET_ENV
from test_gitlab_actions import FakeAPI

SCHEMA = import_script_module("lib.python.core.schema")
CATALOG = import_script_module("lib.python.core.catalog")
ENDPOINTS = import_script_module("lib.python.core.endpoints")
OPTIONS = import_script_module("lib.python.core.gitlab.resource_read_options")
API = import_script_module("lib.python.core.gitlab.gitlab_api")
ACTIONS = import_script_module("lib.python.core.gitlab.gitlab_actions")
GITLAB_ACTION = import_script_module("lib.python.core.gitlab.gitlab_action")
READ = import_script_module("lib.python.core.gitlab.gitlab_resource_read")
MILESTONES = import_script_module("lib.python.core.gitlab.gitlab_milestones")
MR_CMD = import_script_module("gitlab_mr")
ISSUE_CMD = import_script_module("gitlab_issue")
MILESTONE_CMD = import_script_module("gitlab_milestone")
WIKI_CMD = import_script_module("gitlab_wiki")
STATUS = import_script_module("lib.python.sys.status")
EXECUTOR = import_script_module("lib.python.core.executor")
CALLBACKS = import_script_module("lib.python.core.abstract.callbacks")
DEFERRED = import_script_module("lib.python.core.abstract.callback")
CALLBACK_STATE = import_script_module("lib.python.core.gitlab.callback")
SESSION = import_script_module("lib.python.core.gitlab.gitlab_session")

RESULT_SCHEMA: Final[str] = READ.GITLAB_RESOURCE_READ_SCHEMA.removeprefix("schemas/")
GITLAB_HOST: Final[str] = "gitlab.example.test"
GITLAB_ORIGIN: Final[str] = f"https://{GITLAB_HOST}"
PROJECT_PATH: Final[str] = "team/repo"
GROUP_PATH: Final[str] = "team"
PROJECT_ID: Final[int] = 42
GROUP_ID: Final[int] = 7


def _write_target(tmp_path: Path, *, include_group: bool = False) -> Path:
    """Write a minimal GitLab target TOML and private token file for tests."""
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
    """Return a passing GitLab project or group access payload."""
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
    """Build a minimal BoundGitLabSession for direct callback and combo tests."""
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
    api: FakeAPI,
    *,
    target_kind: str = "project",
) -> Path:
    """Patch CLI target env, access check, and GlabAPIClient for live-path tests."""
    target = _write_target(tmp_path, include_group=target_kind == "group")
    monkeypatch.setenv(TARGET_ENV, str(target))
    monkeypatch.setattr(
        GITLAB_ACTION,
        "check_gitlab_operation_access",
        lambda session, api_client=None: _access_payload(target_kind=target_kind),
    )
    monkeypatch.setattr(GITLAB_ACTION, "GlabAPIClient", lambda timeout=25: api)
    return target


def _run_cli(
    module: object, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, JSONObject]:
    """Run one CLI command module and parse its JSON stdout envelope."""
    code = module.main([*argv, "--json"])
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def _assert_schema_valid(report: JSONObject) -> None:
    """Validate a report against the exact approved gitlab-resource-read schema."""
    SCHEMA.validate_specification(report, RESULT_SCHEMA)


class SessionCheckingFakeAPI(FakeAPI):
    """FakeAPI double that verifies exact bound-session forwarding on GET calls."""

    def __init__(
        self,
        responses: dict[tuple[str, str], list[object]],
        expected_session: SESSION.BoundGitLabSession,
    ) -> None:
        """Store scripted responses and the expected bound session instance.

        :param responses: Method/endpoint mapping to successive results or errors.
        :param expected_session: Exact bound session expected on every GET call.
        """
        super().__init__(responses)
        self.expected_session = expected_session

    def get_json(self, session: SESSION.BoundGitLabSession, endpoint: str) -> object:
        """Verify session identity before serving the next scripted GET response.

        :param session: Bound session forwarded by the caller under test.
        :param endpoint: Relative GitLab read path.
        :returns: Next scripted GET result.
        """
        assert session is self.expected_session
        return super().get_json(session, endpoint)


def _get_api(routes: dict[str, list[object]]) -> FakeAPI:
    """Construct a FakeAPI keyed by ``("GET", endpoint)`` tuples."""
    return FakeAPI({("GET", path): values for path, values in routes.items()})


def _session_get_api(
    routes: dict[str, list[object]],
    session: SESSION.BoundGitLabSession,
) -> SessionCheckingFakeAPI:
    """Construct a SessionCheckingFakeAPI keyed by ``("GET", endpoint)`` tuples."""
    return SessionCheckingFakeAPI(
        {("GET", path): values for path, values in routes.items()},
        session,
    )


def _native_mr(
    *,
    mr_id: int = 101,
    iid: int = 12,
    title: str = "Harden CI pipeline",
    state: str = "opened",
    source_branch: str = "feat/harden",
    target_branch: str = "main",
    draft: bool = False,
    author: Optional[JSONObject] = None,
    labels: Optional[list[str]] = None,
    milestone: Optional[JSONObject] = None,
    description: Optional[str] = "Detailed MR body",
    project_id: int = PROJECT_ID,
) -> JSONObject:
    """Build a realistic native GitLab merge request API response."""
    return {
        "id": mr_id,
        "iid": iid,
        "target_project_id": project_id,
        "title": title,
        "state": state,
        "source_branch": source_branch,
        "target_branch": target_branch,
        "draft": draft,
        "author": author if author is not None else {"username": "alice"},
        "labels": labels if labels is not None else ["ci"],
        "milestone": milestone if milestone is not None else {"id": 55},
        "merge_status": "can_be_merged",
        "detailed_merge_status": "mergeable",
        "sha": "deadbeef" * 5,
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/merge_requests/{iid}",
        "description": description,
    }


def _native_issue(
    *,
    issue_id: int = 201,
    iid: int = 199,
    title: str = "Portal blocker",
    state: str = "opened",
    author: Optional[JSONObject] = None,
    labels: Optional[list[str]] = None,
    milestone: Optional[JSONObject] = None,
    closed_at: Optional[str] = None,
    closed_by: Optional[JSONObject] = None,
    description: Optional[str] = "Detailed issue body",
    project_id: int = PROJECT_ID,
) -> JSONObject:
    """Build a realistic native GitLab issue API response."""
    return {
        "id": issue_id,
        "iid": iid,
        "project_id": project_id,
        "title": title,
        "state": state,
        "author": author if author is not None else {"username": "bob"},
        "labels": labels if labels is not None else ["bug", "p1"],
        "milestone": milestone if milestone is not None else {"id": 55},
        "closed_at": closed_at,
        "closed_by": closed_by,
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/issues/{iid}",
        "description": description,
    }


def _native_milestone(
    *,
    milestone_id: int = 55,
    iid: Optional[int] = 3,
    title: str = "Sprint 12",
    state: str = "active",
    start_date: Optional[str] = "2026-12-01",
    due_date: Optional[str] = "2026-12-31",
    description: Optional[str] = "Sprint goals",
) -> JSONObject:
    """Build a realistic native GitLab milestone API response."""
    return {
        "id": milestone_id,
        "iid": iid,
        "title": title,
        "state": state,
        "start_date": start_date,
        "due_date": due_date,
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/milestones/{iid or 1}",
        "description": description,
    }


def _native_wiki(
    *,
    slug: str = "ops/runbook",
    title: str = "Ops Runbook",
    fmt: str = "markdown",
    encoding: Optional[str] = "UTF-8",
    content: Optional[str] = "# Runbook\n",
) -> JSONObject:
    """Build a realistic native GitLab wiki API response."""
    return {
        "slug": slug,
        "title": title,
        "format": fmt,
        "encoding": encoding,
        "content": content,
    }


class TestOfflineDryRunAndValidation:
    """Verify offline dry-run plans and argument guards across all 4 CLIs."""

    @pytest.mark.parametrize(
        ("module", "argv", "expected_kind", "expected_op", "expected_rid"),
        [
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--dry-run"],
                "gitlab_merge_request",
                "get",
                12,
            ),
            (MR_CMD, ["list", "--dry-run"], "gitlab_merge_request", "list", None),
            (
                MR_CMD,
                [
                    "list",
                    "--state",
                    "merged",
                    "--source-branch",
                    "feat",
                    "--target-branch",
                    "main",
                    "--search",
                    "auth",
                    "--limit",
                    "50",
                    "--dry-run",
                ],
                "gitlab_merge_request",
                "list",
                None,
            ),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "199", "--dry-run"],
                "gitlab_issue",
                "get",
                199,
            ),
            (
                ISSUE_CMD,
                [
                    "list",
                    "--state",
                    "closed",
                    "--label",
                    "bug",
                    "--label",
                    "p1",
                    "--search",
                    "portal",
                    "--limit",
                    "10",
                    "--dry-run",
                ],
                "gitlab_issue",
                "list",
                None,
            ),
            (
                MILESTONE_CMD,
                ["get", "--milestone-id", "55", "--dry-run"],
                "gitlab_milestone",
                "get",
                55,
            ),
            (
                MILESTONE_CMD,
                [
                    "list",
                    "--state",
                    "all",
                    "--search",
                    "sprint",
                    "--limit",
                    "100",
                    "--dry-run",
                ],
                "gitlab_milestone",
                "list",
                None,
            ),
            (
                WIKI_CMD,
                ["get", "--slug", "ops/runbook", "--dry-run"],
                "gitlab_wiki",
                "get",
                "ops/runbook",
            ),
            (
                WIKI_CMD,
                ["list", "--limit", "5", "--dry-run"],
                "gitlab_wiki",
                "list",
                None,
            ),
        ],
    )
    def test_dry_run_emits_schema_valid_offline_plan(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        module: object,
        argv: list[str],
        expected_kind: str,
        expected_op: str,
        expected_rid: Optional[int | str],
    ) -> None:
        target = _write_target(tmp_path)
        monkeypatch.setenv(TARGET_ENV, str(target))
        code, report = _run_cli(module, argv, capsys)
        assert code == 0
        assert report["status"] == STATUS.DRY_RUN
        assert report["kind"] == expected_kind
        assert report["operation"] == expected_op
        assert report["phase"] == "OFFLINE_PLAN"
        assert report["mutated"] is False
        assert report["target_file"] == str(target)
        assert isinstance(report["routing"], dict)
        assert report["plan"]["resource_id"] == expected_rid
        _assert_schema_valid(report)

    @pytest.mark.parametrize(
        ("module", "argv", "expected_reason"),
        [
            # Read operations reject --apply / --confirm-plan
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--apply"],
                "read_operation_rejects_apply_options",
            ),
            (
                ISSUE_CMD,
                ["list", "--confirm-plan", "abc"],
                "read_operation_rejects_apply_options",
            ),
            (
                MILESTONE_CMD,
                ["get", "--milestone-id", "5", "--apply"],
                "read_operation_rejects_apply_options",
            ),
            (WIKI_CMD, ["list", "--apply"], "read_operation_rejects_apply_options"),
            # MR validation
            (MR_CMD, ["get", "--dry-run"], "mr_iid_must_be_positive_integer"),
            (
                MR_CMD,
                ["get", "--mr-iid", "0", "--dry-run"],
                "mr_iid_must_be_positive_integer",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--title", "x", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--description-file", "body.md", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--milestone-id", "5", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--state", "opened", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--limit", "5", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--source-branch", "a", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--target-branch", "main", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MR_CMD,
                ["get", "--mr-iid", "12", "--search", "ci", "--dry-run"],
                "get_rejects_list_options",
            ),
            (MR_CMD, ["list", "--mr-iid", "12", "--dry-run"], "list_rejects_mr_iid"),
            (
                MR_CMD,
                ["list", "--title", "x", "--dry-run"],
                "list_rejects_mutation_options",
            ),
            (
                MR_CMD,
                ["list", "--limit", "0", "--dry-run"],
                "limit_must_be_positive_integer",
            ),
            (
                MR_CMD,
                ["list", "--limit", "101", "--dry-run"],
                "limit_must_be_between_1_and_100",
            ),
            (MR_CMD, ["list", "--search", "   ", "--dry-run"], "search_required"),
            # Issue validation
            (ISSUE_CMD, ["get", "--dry-run"], "issue_iid_must_be_positive_integer"),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "1", "--label", "bug", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "1", "--state", "opened", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "1", "--search", "ci", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "1", "--limit", "5", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "1", "--title", "x", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                ISSUE_CMD,
                [
                    "get",
                    "--issue-iid",
                    "1",
                    "--description-file",
                    "body.md",
                    "--dry-run",
                ],
                "get_rejects_mutation_options",
            ),
            (
                ISSUE_CMD,
                ["get", "--issue-iid", "1", "--milestone-id", "5", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                ISSUE_CMD,
                ["list", "--issue-iid", "1", "--dry-run"],
                "list_rejects_issue_iid",
            ),
            (
                ISSUE_CMD,
                ["list", "--label", "   ", "--dry-run"],
                "label_required",
            ),
            (
                ISSUE_CMD,
                ["list", "--search", "   ", "--dry-run"],
                "search_required",
            ),
            (
                ISSUE_CMD,
                ["list", "--label", "bug", "--label", "bug", "--dry-run"],
                "duplicate_label",
            ),
            # Milestone validation
            (
                MILESTONE_CMD,
                ["get", "--dry-run"],
                "milestone_id_must_be_positive_integer",
            ),
            (
                MILESTONE_CMD,
                ["get", "--milestone-id", "5", "--state", "active", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MILESTONE_CMD,
                ["get", "--milestone-id", "5", "--search", "sprint", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MILESTONE_CMD,
                ["get", "--milestone-id", "5", "--limit", "5", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                MILESTONE_CMD,
                ["get", "--milestone-id", "5", "--title", "S1", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                MILESTONE_CMD,
                [
                    "get",
                    "--milestone-id",
                    "5",
                    "--description-file",
                    "body.md",
                    "--dry-run",
                ],
                "get_rejects_mutation_options",
            ),
            (
                MILESTONE_CMD,
                [
                    "get",
                    "--milestone-id",
                    "5",
                    "--start-date",
                    "2026-01-01",
                    "--dry-run",
                ],
                "get_rejects_mutation_options",
            ),
            (
                MILESTONE_CMD,
                [
                    "get",
                    "--milestone-id",
                    "5",
                    "--due-date",
                    "2026-12-31",
                    "--dry-run",
                ],
                "get_rejects_mutation_options",
            ),
            (
                MILESTONE_CMD,
                ["list", "--milestone-id", "5", "--dry-run"],
                "list_rejects_milestone_id",
            ),
            (
                MILESTONE_CMD,
                ["list", "--search", "   ", "--dry-run"],
                "search_required",
            ),
            # Wiki validation
            (WIKI_CMD, ["get", "--dry-run"], "slug_required"),
            (WIKI_CMD, ["get", "--slug", "   ", "--dry-run"], "slug_required"),
            (
                WIKI_CMD,
                ["get", "--slug", "home", "--limit", "5", "--dry-run"],
                "get_rejects_list_options",
            ),
            (
                WIKI_CMD,
                ["get", "--slug", "home", "--title", "Home", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (
                WIKI_CMD,
                ["get", "--slug", "home", "--content-file", "page.md", "--dry-run"],
                "get_rejects_mutation_options",
            ),
            (WIKI_CMD, ["list", "--slug", "home", "--dry-run"], "list_rejects_slug"),
            # Mutating verbs reject read-only options and list-only --state all
            (
                MR_CMD,
                [
                    "create",
                    "--source-branch",
                    "a",
                    "--target-branch",
                    "b",
                    "--title",
                    "t",
                    "--state",
                    "opened",
                    "--dry-run",
                ],
                "create_rejects_read_options",
            ),
            (
                MR_CMD,
                [
                    "create",
                    "--source-branch",
                    "a",
                    "--target-branch",
                    "b",
                    "--title",
                    "t",
                    "--search",
                    "foo",
                    "--dry-run",
                ],
                "create_rejects_read_options",
            ),
            (
                MR_CMD,
                [
                    "update",
                    "--mr-iid",
                    "1",
                    "--milestone-id",
                    "5",
                    "--limit",
                    "10",
                    "--dry-run",
                ],
                "update_rejects_read_options",
            ),
            (
                ISSUE_CMD,
                ["open-bug", "--title", "t", "--issue-iid", "3", "--dry-run"],
                "open-bug_rejects_read_options",
            ),
            (
                ISSUE_CMD,
                ["open-bug", "--title", "t", "--state", "opened", "--dry-run"],
                "open-bug_rejects_read_options",
            ),
            (
                ISSUE_CMD,
                ["list", "--milestone", "   ", "--dry-run"],
                "milestone_required",
            ),
            (
                ISSUE_CMD,
                ["open-bug", "--title", "t", "--limit", "5", "--dry-run"],
                "open-bug_rejects_read_options",
            ),
            (
                ISSUE_CMD,
                ["create-bug", "--title", "t", "--search", "foo", "--dry-run"],
                "open-bug_rejects_read_options",
            ),
            (
                MILESTONE_CMD,
                ["update", "--milestone-id", "5", "--state", "all", "--dry-run"],
                "milestone_state_invalid",
            ),
            (
                MILESTONE_CMD,
                [
                    "update",
                    "--milestone-id",
                    "5",
                    "--allow-open-issues",
                    "--dry-run",
                ],
                "update_rejects_read_options",
            ),
            (
                MILESTONE_CMD,
                ["create", "--title", "S1", "--search", "foo", "--dry-run"],
                "create_rejects_read_options",
            ),
            (
                MILESTONE_CMD,
                [
                    "adjust-time",
                    "--milestone-id",
                    "5",
                    "--due-date",
                    "2026-12-31",
                    "--limit",
                    "5",
                    "--dry-run",
                ],
                "adjust-time_rejects_read_options",
            ),
            (
                WIKI_CMD,
                ["create", "--title", "Home", "--limit", "5", "--dry-run"],
                "create_rejects_read_options",
            ),
        ],
    )
    def test_invalid_argument_combinations_return_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        module: object,
        argv: list[str],
        expected_reason: str,
    ) -> None:
        expected_kinds = {
            MR_CMD: "gitlab_merge_request",
            ISSUE_CMD: "gitlab_issue",
            MILESTONE_CMD: "gitlab_milestone",
            WIKI_CMD: "gitlab_wiki",
        }
        target = _write_target(tmp_path)
        monkeypatch.setenv(TARGET_ENV, str(target))
        code, report = _run_cli(module, argv, capsys)
        assert code == 2
        assert report["status"] == STATUS.BLOCKED
        assert report["kind"] == expected_kinds[module]
        assert report["errors"][0]["source"] == "gitlab_action"
        assert report["errors"][0]["reason"] == expected_reason

    def test_build_resource_parser_options_types_and_help(self) -> None:
        with pytest.raises(
            ACTIONS.ActionError, match=r"^unsupported_resource_read_kind$"
        ):
            READ.build_resource_parser("gitlab_unknown")

        ms_actions = {
            action.dest: action
            for action in READ.build_resource_parser("gitlab_milestone")._actions
        }
        assert ms_actions["action"].choices[:2] == ("get", "list")
        assert ms_actions["state"].choices == READ.MILESTONE_READ_STATES
        assert (
            ms_actions["state"].help
            == "milestone state (active|closed for update; active|closed|all for list)"
        )
        assert ms_actions["search"].help == "case-insensitive text filter for list"
        assert ms_actions["limit"].type is int
        assert (
            ms_actions["limit"].help
            == "maximum milestone records for list (1-100, default 20)"
        )

        issue_actions = {
            action.dest: action
            for action in READ.build_resource_parser("gitlab_issue")._actions
        }
        assert issue_actions["action"].choices[:2] == ("get", "list")
        assert issue_actions["issue_iid"].type is int
        assert issue_actions["issue_iid"].help == "project-local issue IID for get"
        assert (
            issue_actions["milestone"].help == "exact milestone title filter for list"
        )
        assert issue_actions["state"].choices == READ.ISSUE_READ_STATES
        assert (
            issue_actions["state"].help
            == "issue state filter for list (opened|closed|all)"
        )
        assert issue_actions["search"].help == "case-insensitive text filter for list"
        assert issue_actions["limit"].type is int
        assert (
            issue_actions["limit"].help
            == "maximum issue records for list (1-100, default 20)"
        )

        wiki_actions = {
            action.dest: action
            for action in READ.build_resource_parser("gitlab_wiki")._actions
        }
        assert wiki_actions["action"].choices[:2] == ("get", "list")
        assert wiki_actions["slug"].help == "exact wiki slug for get or update"
        assert wiki_actions["title"].help == "requested title"
        assert "state" not in wiki_actions
        assert "search" not in wiki_actions
        assert wiki_actions["limit"].type is int
        assert (
            wiki_actions["limit"].help
            == "maximum wiki records for list (1-100, default 20)"
        )

        mr_actions = {
            action.dest: action
            for action in READ.build_resource_parser("gitlab_merge_request")._actions
        }
        assert mr_actions["action"].choices[:2] == ("get", "list")
        assert mr_actions["state"].choices == READ.MR_READ_STATES
        assert (
            mr_actions["state"].help
            == "MR state filter for list (opened|closed|merged|all)"
        )
        assert mr_actions["search"].help == "case-insensitive text filter for list"
        assert mr_actions["limit"].type is int
        assert (
            mr_actions["limit"].help
            == "maximum MR records for list (1-100, default 20)"
        )

    def test_execute_read_and_command_dispatch_contracts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # 1. --describe routes to GitLabWorkflow even when action is a read verb
        code, describe_report = _run_cli(MR_CMD, ["--describe"], capsys)
        assert code == 0
        assert describe_report["kind"] == "command_contract"

        dispatched_describe: list[argparse.Namespace] = []

        class StubWorkflow:
            """Capture describe dispatch without invoking provider I/O."""

            def __init__(self, args: argparse.Namespace) -> None:
                """Store dispatched args."""
                self.args = args

            def execute(self) -> int:
                """Record dispatch and return exit code 0."""
                dispatched_describe.append(self.args)
                return 0

        monkeypatch.setattr(
            READ.GitLabWorkflow,
            "from_args",
            classmethod(lambda cls, args: StubWorkflow(args)),
        )
        describe_ns = argparse.Namespace(
            action="get", kind="gitlab_merge_request", describe=True
        )
        assert READ.execute_resource_command(describe_ns) == 0
        assert dispatched_describe == [describe_ns]

        # 2. Namespace lacking `describe` attribute still dispatches reads cleanly
        target = _write_target(tmp_path)
        monkeypatch.delenv(TARGET_ENV, raising=False)
        parsed_mr = READ.build_resource_parser("gitlab_merge_request").parse_args(
            ["list", "--dry-run", "--json"]
        )
        parsed_mr.target = str(target)
        delattr(parsed_mr, "describe")
        assert READ.execute_resource_command(parsed_mr) == 0
        no_describe_report = json.loads(capsys.readouterr().out)
        assert no_describe_report["status"] == STATUS.DRY_RUN

        # 3. live_plan=True on read command is rejected with gitlab_action source
        live_plan_ns = READ.build_resource_parser("gitlab_merge_request").parse_args(
            ["list", "--json"]
        )
        live_plan_ns.target = str(target)
        live_plan_ns.live_plan = True
        assert READ._execute_read(live_plan_ns) == 2
        live_plan_report = json.loads(capsys.readouterr().out)
        assert live_plan_report["errors"][0] == {
            "source": "gitlab_action",
            "reason": "read_operation_rejects_apply_options",
        }

        # 4. Target with both project and group selects project using args.kind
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
        monkeypatch.setenv(TARGET_ENV, str(both_target))
        code, both_report = _run_cli(
            MR_CMD,
            ["get", "--mr-iid", "12", "--dry-run"],
            capsys,
        )
        assert code == 0
        assert both_report["target"] == {"kind": "project", "reference": PROJECT_PATH}
        assert both_report["target_file"] == str(both_target)

        # 5. Spy on validate_action_mode and resolve_gitlab_target for offline & live forwarding
        mode_calls: list[dict[str, object]] = []
        orig_validate_mode = READ.validate_action_mode

        def spy_validate_mode(**kwargs: object) -> object:
            mode_calls.append(dict(kwargs))
            return orig_validate_mode(**kwargs)

        resolve_calls: list[dict[str, object]] = []
        orig_resolve_target = READ.resolve_gitlab_target

        def spy_resolve_target(
            target_arg: object,
            binding_arg: object,
            *,
            dry_run: object = False,
            gitlab_selection: object = None,
        ) -> object:
            resolve_calls.append(
                {
                    "target": target_arg,
                    "binding": binding_arg,
                    "dry_run": dry_run,
                    "gitlab_selection": gitlab_selection,
                }
            )
            return orig_resolve_target(
                str(target),
                None,
                dry_run=bool(dry_run),
                gitlab_selection=None,
            )

        monkeypatch.setattr(READ, "validate_action_mode", spy_validate_mode)
        monkeypatch.setattr(READ, "resolve_gitlab_target", spy_resolve_target)

        spy_ns = READ.build_resource_parser("gitlab_merge_request").parse_args(
            [
                "list",
                "--binding",
                "custom-binding.toml",
                ENDPOINTS.GITLAB_TARGET_OPTION,
                ENDPOINTS.GITLAB_PUBLIC_SELECTOR,
                "--dry-run",
                "--json",
            ]
        )
        spy_ns.target = str(target)
        assert READ.execute_resource_command(spy_ns) == 0
        offline_spy_report = json.loads(capsys.readouterr().out)
        assert offline_spy_report["status"] == STATUS.DRY_RUN
        assert mode_calls[-1]["apply"] is False
        assert mode_calls[-1]["live_plan"] is False
        assert mode_calls[-1]["confirmed"] is False
        assert resolve_calls[-1] == {
            "target": str(target),
            "binding": "custom-binding.toml",
            "dry_run": True,
            "gitlab_selection": READ.GitLabSelection.from_args(spy_ns),
        }

        # 6. Live read forwards timeout, revision, dry_run=False, and sets tested_revision
        api = _get_api({f"projects/{PROJECT_ID}/merge_requests/12": [_native_mr()]})
        seen_timeouts: list[object] = []
        seen_revisions: list[object] = []
        orig_bind_session = GITLAB_ACTION.bind_gitlab_session

        def fake_api_client(timeout: object = 25) -> FakeAPI:
            seen_timeouts.append(timeout)
            return api

        def fake_bind_session(
            target_obj: object,
            *,
            target_kind: str,
            target_reference: str,
            target_source: str,
            revision: object = None,
        ) -> SESSION.BoundGitLabSession:
            seen_revisions.append(revision)
            real_session = orig_bind_session(
                target_obj,
                target_kind=target_kind,
                target_reference=target_reference,
                target_source=target_source,
                revision=revision,
            )
            verified_skill = {
                **real_session.skill,
                "revision": {
                    **real_session.skill["revision"],
                    "value": "1" * 40,
                    "verified": True,
                },
            }
            return replace(real_session, skill=verified_skill)

        monkeypatch.setattr(GITLAB_ACTION, "GlabAPIClient", fake_api_client)
        monkeypatch.setattr(GITLAB_ACTION, "bind_gitlab_session", fake_bind_session)
        monkeypatch.setattr(
            GITLAB_ACTION,
            "check_gitlab_operation_access",
            lambda sess, api_client=None: _access_payload(),
        )
        monkeypatch.setenv(TARGET_ENV, str(target))
        expected_rev = "b" * 40
        code, live_report = _run_cli(
            MR_CMD,
            [
                "get",
                "--mr-iid",
                "12",
                "--timeout",
                "17",
                "--revision",
                expected_rev,
            ],
            capsys,
        )
        assert code == 0
        assert resolve_calls[-1]["dry_run"] is False
        assert seen_timeouts == [17]
        assert seen_revisions == [expected_rev]
        assert live_report["tested_revision"] == "1" * 40
        _assert_schema_valid(live_report)

    def test_prepare_and_callback_direct_error_guards(self) -> None:
        with pytest.raises(
            ACTIONS.ActionError, match=r"^unsupported_resource_read_action$"
        ):
            READ.prepare("gitlab_merge_request", argparse.Namespace(action="delete"))
        with pytest.raises(
            ACTIONS.ActionError, match=r"^unsupported_resource_read_kind$"
        ):
            READ.prepare("gitlab_unknown", argparse.Namespace(action="get"))
        with pytest.raises(ACTIONS.ActionError, match=r"^state_invalid$"):
            READ.prepare(
                "gitlab_merge_request",
                argparse.Namespace(action="list", state="bogus"),
            )
        with pytest.raises(
            ACTIONS.ActionError, match=r"^limit_must_be_positive_integer$"
        ):
            READ._parse_limit(True)
        with pytest.raises(
            ACTIONS.ActionError, match=r"^unsupported_resource_read_kind$"
        ):
            READ.read_callback(
                ACTIONS.ActionPlan(
                    kind="gitlab_unknown",
                    operation="get",
                    origin=GITLAB_ORIGIN,
                    target_kind="project",
                    target_reference=PROJECT_PATH,
                    target_file="target.toml",
                    target_source="test",
                    body={},
                )
            )
        with pytest.raises(
            ACTIONS.ActionError, match=r"^resource_observation_invalid_shape$"
        ):
            READ.read_report_fields(
                {
                    "records": "not-a-list",
                    "readback": {
                        "verified": True,
                        "target_id": 1,
                        "record_count": 0,
                        "truncated": False,
                    },
                }
            )
        valid_readback = {
            "verified": True,
            "target_id": 1,
            "record_count": 0,
            "truncated": False,
        }
        for missing_key in ("verified", "target_id", "record_count", "truncated"):
            incomplete = {k: v for k, v in valid_readback.items() if k != missing_key}
            with pytest.raises(
                ACTIONS.ActionError, match=r"^resource_readback_invalid_shape$"
            ):
                READ.read_report_fields({"records": [], "readback": incomplete})
        with pytest.raises(
            ACTIONS.ActionError, match=r"^resource_record_invalid_shape$"
        ):
            READ.read_report_fields(
                {"records": ["not-an-object"], "readback": valid_readback}
            )

    def test_prepare_minimal_namespaces_and_defaults(self) -> None:
        minimal_get = argparse.Namespace(action="get")
        with pytest.raises(
            ACTIONS.ActionError, match=r"^mr_iid_must_be_positive_integer$"
        ):
            READ.prepare("gitlab_merge_request", minimal_get)
        with pytest.raises(
            ACTIONS.ActionError, match=r"^issue_iid_must_be_positive_integer$"
        ):
            READ.prepare("gitlab_issue", minimal_get)
        with pytest.raises(
            ACTIONS.ActionError, match=r"^milestone_id_must_be_positive_integer$"
        ):
            READ.prepare("gitlab_milestone", minimal_get)
        with pytest.raises(ACTIONS.ActionError, match=r"^slug_required$"):
            READ.prepare("gitlab_wiki", minimal_get)

        minimal_list = argparse.Namespace(action="list")
        assert READ.prepare("gitlab_merge_request", minimal_list).body == {
            "state": "opened",
            "limit": READ.DEFAULT_RESOURCE_LIMIT,
        }
        assert READ.prepare("gitlab_issue", minimal_list).body == {
            "state": "opened",
            "limit": READ.DEFAULT_RESOURCE_LIMIT,
        }
        assert READ.prepare("gitlab_milestone", minimal_list).body == {
            "state": "active",
            "limit": READ.DEFAULT_RESOURCE_LIMIT,
        }
        assert READ.prepare("gitlab_wiki", minimal_list).body == {
            "limit": READ.DEFAULT_RESOURCE_LIMIT,
        }
        assert READ.prepare(
            "gitlab_wiki", argparse.Namespace(action="list", limit=5)
        ).body == {"limit": 5}
        READ.reject_read_only_options(
            "gitlab_milestone", argparse.Namespace(action="update")
        )


class TestNormalizers:
    """Verify strict field projection and malformed-input rejection for all 4 resources."""

    def test_normalize_merge_request_fields_and_errors(self) -> None:
        raw = _native_mr()
        listed = READ.normalize_merge_request(raw, expected_project_id=PROJECT_ID)
        assert "description" not in listed
        assert listed["id"] == 101
        assert listed["iid"] == 12
        assert listed["title"] == "Harden CI pipeline"
        assert listed["state"] == "opened"
        assert listed["source_branch"] == "feat/harden"
        assert listed["target_branch"] == "main"
        assert listed["author"] == "alice"
        assert listed["labels"] == ["ci"]
        assert listed["milestone_id"] == 55
        assert listed["draft"] is False
        assert listed["merge_status"] == "can_be_merged"
        assert listed["detailed_merge_status"] == "mergeable"
        assert listed["sha"] == "deadbeef" * 5
        assert listed["updated_at"] == "2026-12-20T10:00:00Z"
        assert (
            listed["web_url"] == f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/merge_requests/12"
        )

        fetched = READ.normalize_merge_request(
            raw,
            expected_project_id=PROJECT_ID,
            expected_iid=12,
            include_description=True,
        )
        assert fetched["description"] == "Detailed MR body"

        minimal = _native_mr(author=None, milestone=None, description=None, labels=[])
        del minimal["author"]
        del minimal["milestone"]
        del minimal["draft"]
        del minimal["labels"]
        normalized = READ.normalize_merge_request(minimal, include_description=True)
        assert normalized["author"] is None
        assert normalized["milestone_id"] is None
        assert normalized["draft"] is False
        assert normalized["labels"] == []
        assert normalized["description"] is None

        with pytest.raises(ACTIONS.ActionError, match=r"^mr_invalid_shape$"):
            READ.normalize_merge_request("not-a-dict")
        for missing_key in (
            "id",
            "iid",
            "title",
            "state",
            "source_branch",
            "target_branch",
        ):
            incomplete = {k: v for k, v in raw.items() if k != missing_key}
            with pytest.raises(ACTIONS.ActionError, match=r"^mr_invalid_shape$"):
                READ.normalize_merge_request(incomplete)

        with pytest.raises(ACTIONS.ActionError, match=r"^mr_missing_id$"):
            READ.normalize_merge_request({**raw, "id": 0})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_iid_missing_id$"):
            READ.normalize_merge_request({**raw, "iid": 0})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_identity_mismatch$"):
            READ.normalize_merge_request(raw, expected_iid=99)
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_identity_mismatch$"):
            READ.normalize_merge_request(raw, expected_project_id=999)
        with pytest.raises(
            ACTIONS.ActionError, match=r"^mr_target_project_missing_id$"
        ):
            READ.normalize_merge_request(
                {**raw, "target_project_id": 0}, expected_project_id=PROJECT_ID
            )
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_draft_invalid$"):
            READ.normalize_merge_request({**raw, "draft": "yes"})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_title_required$"):
            READ.normalize_merge_request({**raw, "title": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_state_required$"):
            READ.normalize_merge_request({**raw, "state": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_source_branch_required$"):
            READ.normalize_merge_request({**raw, "source_branch": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_target_branch_required$"):
            READ.normalize_merge_request({**raw, "target_branch": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_labels_invalid$"):
            READ.normalize_merge_request({**raw, "labels": [123]})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_author_invalid_shape$"):
            READ.normalize_merge_request({**raw, "author": "alice"})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_author_invalid_shape$"):
            READ.normalize_merge_request({**raw, "author": {}})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_milestone_invalid_shape$"):
            READ.normalize_merge_request({**raw, "milestone": "bad"})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_milestone_invalid_shape$"):
            READ.normalize_merge_request({**raw, "milestone": {}})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_milestone_missing_id$"):
            READ.normalize_merge_request({**raw, "milestone": {"id": 0}})
        for field in (
            "merge_status",
            "detailed_merge_status",
            "sha",
            "updated_at",
            "web_url",
        ):
            with pytest.raises(ACTIONS.ActionError, match=rf"^mr_{field}_invalid$"):
                READ.normalize_merge_request({**raw, field: 123})
        with pytest.raises(ACTIONS.ActionError, match=r"^mr_description_invalid$"):
            READ.normalize_merge_request(
                {**raw, "description": 123}, include_description=True
            )

    def test_normalize_issue_fields_and_errors(self) -> None:
        raw = _native_issue(
            state="closed",
            closed_at="2026-12-20T09:00:00Z",
            closed_by={"username": "reviewer"},
        )
        listed = READ.normalize_issue(raw, expected_project_id=PROJECT_ID)
        assert "description" not in listed
        assert listed["id"] == 201
        assert listed["iid"] == 199
        assert listed["title"] == "Portal blocker"
        assert listed["state"] == "closed"
        assert listed["author"] == "bob"
        assert listed["labels"] == ["bug", "p1"]
        assert listed["milestone_id"] == 55
        assert listed["closed_by"] == "reviewer"
        assert listed["closed_at"] == "2026-12-20T09:00:00Z"
        assert listed["updated_at"] == "2026-12-20T10:00:00Z"
        assert listed["web_url"] == f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/issues/199"

        fetched = READ.normalize_issue(
            raw,
            expected_project_id=PROJECT_ID,
            expected_iid=199,
            include_description=True,
        )
        assert fetched["description"] == "Detailed issue body"

        with pytest.raises(ACTIONS.ActionError, match=r"^issue_invalid_shape$"):
            READ.normalize_issue("not-a-dict")
        for missing_key in ("id", "iid", "title", "state"):
            incomplete = {k: v for k, v in raw.items() if k != missing_key}
            with pytest.raises(ACTIONS.ActionError, match=r"^issue_invalid_shape$"):
                READ.normalize_issue(incomplete)

        with pytest.raises(ACTIONS.ActionError, match=r"^issue_missing_id$"):
            READ.normalize_issue({**raw, "id": 0})
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_iid_missing_id$"):
            READ.normalize_issue({**raw, "iid": 0})
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_identity_mismatch$"):
            READ.normalize_issue(raw, expected_iid=1)
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_identity_mismatch$"):
            READ.normalize_issue(raw, expected_project_id=1)
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_project_missing_id$"):
            READ.normalize_issue(
                {**raw, "project_id": 0}, expected_project_id=PROJECT_ID
            )
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_title_required$"):
            READ.normalize_issue({**raw, "title": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_state_required$"):
            READ.normalize_issue({**raw, "state": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_author_invalid_shape$"):
            READ.normalize_issue({**raw, "author": "bob"})
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_labels_invalid$"):
            READ.normalize_issue({**raw, "labels": [1]})
        with pytest.raises(
            ACTIONS.ActionError, match=r"^issue_milestone_invalid_shape$"
        ):
            READ.normalize_issue({**raw, "milestone": "bad"})
        with pytest.raises(
            ACTIONS.ActionError, match=r"^issue_closed_by_username_required$"
        ):
            READ.normalize_issue({**raw, "closed_by": {"username": "  "}})
        for field in ("closed_at", "updated_at", "web_url"):
            with pytest.raises(ACTIONS.ActionError, match=rf"^issue_{field}_invalid$"):
                READ.normalize_issue({**raw, field: 123})
        with pytest.raises(ACTIONS.ActionError, match=r"^issue_description_invalid$"):
            READ.normalize_issue({**raw, "description": 123}, include_description=True)

    def test_normalize_milestone_fields_and_errors(self) -> None:
        raw = _native_milestone()
        fetched = READ.normalize_milestone(
            raw, expected_id=55, include_description=True
        )
        assert fetched["id"] == 55
        assert fetched["iid"] == 3
        assert fetched["title"] == "Sprint 12"
        assert fetched["state"] == "active"
        assert fetched["start_date"] == "2026-12-01"
        assert fetched["due_date"] == "2026-12-31"
        assert fetched["updated_at"] == "2026-12-20T10:00:00Z"
        assert fetched["web_url"] == f"{GITLAB_ORIGIN}/{PROJECT_PATH}/-/milestones/3"
        assert fetched["description"] == "Sprint goals"

        null_dates = _native_milestone(
            iid=None, state="closed", start_date=None, due_date=None
        )
        listed = READ.normalize_milestone(null_dates)
        assert listed["iid"] is None
        assert listed["state"] == "closed"
        assert listed["start_date"] is None
        assert listed["due_date"] is None
        assert "description" not in listed

        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_invalid_shape$"):
            READ.normalize_milestone("not-a-dict")
        for missing_key in ("id", "title", "state"):
            incomplete = {k: v for k, v in raw.items() if k != missing_key}
            with pytest.raises(ACTIONS.ActionError, match=r"^milestone_invalid_shape$"):
                READ.normalize_milestone(incomplete)

        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_missing_id$"):
            READ.normalize_milestone({**raw, "id": 0})
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_identity_mismatch$"):
            READ.normalize_milestone(raw, expected_id=99)
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_iid_missing_id$"):
            READ.normalize_milestone({**raw, "iid": 0})
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_state_required$"):
            READ.normalize_milestone({**raw, "state": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_state_invalid$"):
            READ.normalize_milestone({**raw, "state": "archived"})
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_title_required$"):
            READ.normalize_milestone({**raw, "title": "   "})
        with pytest.raises(
            ACTIONS.ActionError, match=r"^milestone_start_date_invalid$"
        ):
            READ.normalize_milestone({**raw, "start_date": "12/01/2026"})
        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_due_date_invalid$"):
            READ.normalize_milestone({**raw, "due_date": 20261231})
        for field in ("updated_at", "web_url"):
            with pytest.raises(
                ACTIONS.ActionError, match=rf"^milestone_{field}_invalid$"
            ):
                READ.normalize_milestone({**raw, field: 123})
        with pytest.raises(
            ACTIONS.ActionError, match=r"^milestone_description_invalid$"
        ):
            READ.normalize_milestone(
                {**raw, "description": 123}, include_description=True
            )

    def test_normalize_wiki_fields_and_errors(self) -> None:
        raw = _native_wiki()
        listed = READ.normalize_wiki(raw)
        assert "content" not in listed
        assert listed["slug"] == "ops/runbook"
        assert listed["title"] == "Ops Runbook"
        assert listed["format"] == "markdown"
        assert listed["encoding"] == "UTF-8"

        fetched = READ.normalize_wiki(
            raw, expected_slug="ops/runbook", include_content=True
        )
        assert fetched["content"] == "# Runbook\n"

        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_invalid_shape$"):
            READ.normalize_wiki("not-a-dict")
        for missing_key in ("slug", "title", "format"):
            incomplete = {k: v for k, v in raw.items() if k != missing_key}
            with pytest.raises(ACTIONS.ActionError, match=r"^wiki_invalid_shape$"):
                READ.normalize_wiki(incomplete)

        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_slug_required$"):
            READ.normalize_wiki({**raw, "slug": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_identity_mismatch$"):
            READ.normalize_wiki(raw, expected_slug="other")
        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_title_required$"):
            READ.normalize_wiki({**raw, "title": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_format_required$"):
            READ.normalize_wiki({**raw, "format": "   "})
        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_encoding_invalid$"):
            READ.normalize_wiki({**raw, "encoding": 42})
        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_content_invalid$"):
            READ.normalize_wiki({**raw, "content": 42}, include_content=True)


class TestLiveReadCLI:
    """Verify full CLI execution, URL encoding, query parameters, truncation, and errors."""

    def test_mr_get_and_list_cli(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        api = _get_api(
            {
                f"projects/{PROJECT_ID}/merge_requests/12": [_native_mr()],
                f"projects/{PROJECT_ID}/merge_requests?state=opened&source_branch=feat%2Fharden&target_branch=main&search=CI&per_page=3&page=1": [
                    [
                        _native_mr(mr_id=101, iid=12),
                        _native_mr(mr_id=102, iid=13),
                        _native_mr(mr_id=103, iid=14),
                    ]
                ],
            }
        )
        _patch_live(monkeypatch, tmp_path, api)

        code, get_report = _run_cli(MR_CMD, ["get", "--mr-iid", "12"], capsys)
        assert code == 0
        assert get_report["status"] == STATUS.PASS
        assert get_report["phase"] == "READ"
        assert get_report["mutated"] is False
        assert get_report["readback"] == {
            "verified": True,
            "target_id": PROJECT_ID,
            "record_count": 1,
            "truncated": False,
        }
        assert get_report["records"][0]["description"] == "Detailed MR body"
        _assert_schema_valid(get_report)

        code, list_report = _run_cli(
            MR_CMD,
            [
                "list",
                "--state",
                "opened",
                "--source-branch",
                "feat/harden",
                "--target-branch",
                "main",
                "--search",
                "CI",
                "--limit",
                "2",
            ],
            capsys,
        )
        assert code == 0
        assert list_report["status"] == STATUS.PASS
        assert list_report["readback"] == {
            "verified": True,
            "target_id": PROJECT_ID,
            "record_count": 2,
            "truncated": True,
        }
        assert [r["iid"] for r in list_report["records"]] == [12, 13]
        assert "description" not in list_report["records"][0]
        _assert_schema_valid(list_report)

    def test_issue_get_and_list_cli(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        api = _get_api(
            {
                f"projects/{PROJECT_ID}/issues/199": [_native_issue()],
                f"projects/{PROJECT_ID}/issues?state=closed&labels=bug%2Cp1&search=portal&per_page=6&page=1": [
                    [_native_issue(state="closed")]
                ],
            }
        )
        _patch_live(monkeypatch, tmp_path, api)

        code, get_report = _run_cli(ISSUE_CMD, ["get", "--issue-iid", "199"], capsys)
        assert code == 0
        assert get_report["status"] == STATUS.PASS
        assert get_report["readback"]["truncated"] is False
        assert get_report["records"][0]["description"] == "Detailed issue body"
        _assert_schema_valid(get_report)

        code, list_report = _run_cli(
            ISSUE_CMD,
            [
                "list",
                "--state",
                "closed",
                "--label",
                "bug",
                "--label",
                "p1",
                "--search",
                "portal",
                "--limit",
                "5",
            ],
            capsys,
        )
        assert code == 0
        assert list_report["status"] == STATUS.PASS
        assert list_report["readback"]["truncated"] is False
        assert "description" not in list_report["records"][0]
        _assert_schema_valid(list_report)

    def test_milestone_get_and_list_project_and_group_cli(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Group scope: --state all omits state query param from GitLab request
        api = _get_api(
            {
                f"groups/{GROUP_ID}/milestones/55": [_native_milestone()],
                f"groups/{GROUP_ID}/milestones?search=sprint&per_page=11&page=1": [
                    [_native_milestone()]
                ],
                f"groups/{GROUP_ID}/milestones?state=active&per_page=21&page=1": [
                    [_native_milestone()]
                ],
            }
        )
        _patch_live(monkeypatch, tmp_path, api, target_kind="group")

        code, get_report = _run_cli(
            MILESTONE_CMD, ["get", "--milestone-id", "55"], capsys
        )
        assert code == 0
        assert get_report["target"]["kind"] == "group"
        assert get_report["readback"]["target_id"] == GROUP_ID
        assert get_report["readback"]["truncated"] is False
        assert get_report["records"][0]["description"] == "Sprint goals"
        _assert_schema_valid(get_report)

        code, all_report = _run_cli(
            MILESTONE_CMD,
            ["list", "--state", "all", "--search", "sprint", "--limit", "10"],
            capsys,
        )
        assert code == 0
        assert all_report["readback"]["record_count"] == 1
        assert "description" not in all_report["records"][0]
        _assert_schema_valid(all_report)

        code, default_report = _run_cli(MILESTONE_CMD, ["list"], capsys)
        assert code == 0
        assert default_report["readback"]["record_count"] == 1
        assert "description" not in default_report["records"][0]
        _assert_schema_valid(default_report)

    def test_wiki_get_with_encoded_slug_and_list_cli(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        api = _get_api(
            {
                f"projects/{PROJECT_ID}/wikis/ops%2Frunbook": [_native_wiki()],
                f"projects/{PROJECT_ID}/wikis?per_page=21&page=1": [[_native_wiki()]],
            }
        )
        _patch_live(monkeypatch, tmp_path, api)

        code, get_report = _run_cli(WIKI_CMD, ["get", "--slug", "ops/runbook"], capsys)
        assert code == 0
        assert get_report["readback"]["truncated"] is False
        assert get_report["records"][0]["content"] == "# Runbook\n"
        _assert_schema_valid(get_report)

        code, list_report = _run_cli(WIKI_CMD, ["list"], capsys)
        assert code == 0
        assert "content" not in list_report["records"][0]
        _assert_schema_valid(list_report)

    def test_http_404_returns_schema_valid_blocked(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        api = _get_api(
            {
                f"projects/{PROJECT_ID}/issues/404": [
                    API.GitLabAPIError("gitlab_api_404_not_found")
                ]
            }
        )
        _patch_live(monkeypatch, tmp_path, api)
        code, report = _run_cli(ISSUE_CMD, ["get", "--issue-iid", "404"], capsys)
        assert code == 2
        assert report["status"] == STATUS.BLOCKED
        assert report["mutated"] is False
        assert report["errors"][0]["reason"] == "gitlab_api_404_not_found"
        _assert_schema_valid(report)

    def test_limit_100_truncation_probe_and_wiki_unpaginated_guard(
        self, tmp_path: Path
    ) -> None:
        session = _make_session(tmp_path)

        class OffsetPaginatedAPI:
            """Fake GitLab API implementing real offset pagination ``(page - 1) * per_page``."""

            def __init__(
                self,
                records: list[JSONObject],
                *,
                paginated: bool = True,
            ) -> None:
                self.records = records
                self.paginated = paginated
                self.endpoints: list[str] = []

            def get_json(
                self, bound_session: object, endpoint: str
            ) -> list[JSONObject]:
                assert bound_session is session
                self.endpoints.append(endpoint)
                if not self.paginated:
                    return list(self.records)
                query = parse_qs(urlsplit(endpoint).query)
                per_page = int(query["per_page"][0])
                page = int(query["page"][0])
                start = (page - 1) * per_page
                return list(self.records[start : start + per_page])

        mr_action = READ.ResourceReadAction(
            kind="gitlab_merge_request",
            operation="list",
            filters={"state": "opened", "limit": 100},
        )
        # 101 items -> page 1 returns 100, probe page=101&per_page=1 returns item #101 -> truncated=True
        api_101 = OffsetPaginatedAPI(
            [_native_mr(mr_id=i, iid=i) for i in range(1, 102)]
        )
        res_101 = READ.ReadMergeRequest(action=mr_action).execute(
            api_101, session, PROJECT_ID
        )
        assert res_101["readback"]["record_count"] == 100
        assert res_101["readback"]["truncated"] is True
        assert api_101.endpoints == [
            f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=100&page=1",
            f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=1&page=101",
        ]

        # Exact 100 items -> page 1 returns 100, probe page=101&per_page=1 returns [] -> truncated=False
        api_100 = OffsetPaginatedAPI(
            [_native_mr(mr_id=i, iid=i) for i in range(1, 101)]
        )
        res_100 = READ.ReadMergeRequest(action=mr_action).execute(
            api_100, session, PROJECT_ID
        )
        assert res_100["readback"]["record_count"] == 100
        assert res_100["readback"]["truncated"] is False

        # 99 items -> page 1 returns 99, no page-101 probe issued -> truncated=False
        api_99 = OffsetPaginatedAPI([_native_mr(mr_id=i, iid=i) for i in range(1, 100)])
        res_99 = READ.ReadMergeRequest(action=mr_action).execute(
            api_99, session, PROJECT_ID
        )
        assert res_99["readback"]["record_count"] == 99
        assert res_99["readback"]["truncated"] is False
        assert len(api_99.endpoints) == 1

        # Non-list provider responses fail cleanly with list_response_invalid_shape
        hundred_mrs = [_native_mr(mr_id=i, iid=i) for i in range(1, 101)]
        api_bad_page1 = _session_get_api(
            {
                f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=100&page=1": [
                    "not-a-list"
                ],
            },
            session,
        )
        with pytest.raises(ACTIONS.ActionError, match=r"^list_response_invalid_shape$"):
            READ.ReadMergeRequest(action=mr_action).execute(
                api_bad_page1, session, PROJECT_ID
            )

        api_bad_probe = _session_get_api(
            {
                f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=100&page=1": [
                    hundred_mrs
                ],
                f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=1&page=101": [
                    "not-a-list"
                ],
            },
            session,
        )
        with pytest.raises(ACTIONS.ActionError, match=r"^list_response_invalid_shape$"):
            READ.ReadMergeRequest(action=mr_action).execute(
                api_bad_probe, session, PROJECT_ID
            )

        # Unpaginated GitLab /wikis endpoint with exact 100 pages repeats page 1 -> truncated=False
        wiki_action = READ.ResourceReadAction(
            kind="gitlab_wiki",
            operation="list",
            filters={"limit": 100},
        )
        hundred_wikis = [
            _native_wiki(slug=f"page-{i}", title=f"Page {i}") for i in range(1, 101)
        ]
        api_wiki_unpaginated = OffsetPaginatedAPI(hundred_wikis, paginated=False)
        res_wiki = READ.ReadWiki(action=wiki_action).execute(
            api_wiki_unpaginated, session, PROJECT_ID
        )
        assert res_wiki["readback"]["record_count"] == 100
        assert res_wiki["readback"]["truncated"] is False

        # Paginated /wikis with 101 pages -> probe page=101 returns page-101 -> truncated=True
        api_wiki_more = OffsetPaginatedAPI(
            [*hundred_wikis, _native_wiki(slug="page-101", title="Page 101")],
            paginated=True,
        )
        res_wiki_more = READ.ReadWiki(action=wiki_action).execute(
            api_wiki_more, session, PROJECT_ID
        )
        assert res_wiki_more["readback"]["record_count"] == 100
        assert res_wiki_more["readback"]["truncated"] is True

    def test_schema_metaschema_negative_fixtures_and_shared_constants(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Canonical leaf constants are shared by identity across catalog and reader
        assert (
            CATALOG.GITLAB_RESOURCE_READ_SCHEMA is OPTIONS.GITLAB_RESOURCE_READ_SCHEMA
        )
        assert READ.GITLAB_RESOURCE_READ_SCHEMA is OPTIONS.GITLAB_RESOURCE_READ_SCHEMA
        assert (
            CATALOG.GITLAB_RESOURCE_READ_OPERATIONS
            is OPTIONS.GITLAB_RESOURCE_READ_OPERATIONS
        )
        assert (
            READ.GITLAB_RESOURCE_READ_OPERATIONS
            is OPTIONS.GITLAB_RESOURCE_READ_OPERATIONS
        )
        assert OPTIONS.is_resource_read_operation("gitlab_merge_request", "get") is True
        assert OPTIONS.is_resource_read_operation("gitlab_wiki", "list") is True
        assert (
            OPTIONS.is_resource_read_operation("gitlab_merge_request", "create")
            is False
        )
        assert OPTIONS.is_resource_read_operation("gitlab_runner", "get") is False
        assert OPTIONS.is_resource_read_operation("gitlab_runner", "delete") is False

        # Metaschema validation succeeds
        Draft202012Validator.check_schema(SCHEMA.load_schema(RESULT_SCHEMA))

        # Capture a real schema-valid PASS report, then mutate into invalid fixtures
        api = _get_api({f"projects/{PROJECT_ID}/merge_requests/12": [_native_mr()]})
        _patch_live(monkeypatch, tmp_path, api)
        code, valid = _run_cli(MR_CMD, ["get", "--mr-iid", "12"], capsys)
        assert code == 0
        _assert_schema_valid(valid)

        invalid_cases: list[JSONObject] = []
        # 1. Missing required top-level field
        missing_status = deepcopy(valid)
        del missing_status["status"]
        invalid_cases.append(missing_status)
        # 2. Unknown top-level property
        invalid_cases.append({**deepcopy(valid), "unexpected": True})
        # 3. mutated=True forbidden on read schema
        invalid_cases.append({**deepcopy(valid), "mutated": True})
        # 4. record_count > 100
        over_limit = deepcopy(valid)
        over_limit["readback"]["record_count"] = 101
        invalid_cases.append(over_limit)
        # 5. PASS with non-empty errors
        pass_with_errors = deepcopy(valid)
        pass_with_errors["errors"] = [{"source": "x", "reason": "y"}]
        pass_with_errors["summary"]["error_count"] = 1
        invalid_cases.append(pass_with_errors)
        # 6. DRY_RUN with non-empty records
        dry_with_records = deepcopy(valid)
        dry_with_records["status"] = STATUS.DRY_RUN
        dry_with_records["phase"] = "OFFLINE_PLAN"
        invalid_cases.append(dry_with_records)
        # 7. BLOCKED with empty errors
        blocked_empty = deepcopy(valid)
        blocked_empty["status"] = STATUS.BLOCKED
        invalid_cases.append(blocked_empty)
        # 8. Kind vs record shape mismatch (MR kind with wiki record)
        kind_mismatch = deepcopy(valid)
        kind_mismatch["records"] = [READ.normalize_wiki(_native_wiki())]
        invalid_cases.append(kind_mismatch)
        # 9. Unknown field inside record
        extra_rec_field = deepcopy(valid)
        extra_rec_field["records"][0]["bogus"] = 1
        invalid_cases.append(extra_rec_field)
        # 10. PASS get with 0 records
        empty_get = deepcopy(valid)
        empty_get["records"] = []
        empty_get["readback"]["record_count"] = 0
        empty_get["summary"]["record_count"] = 0
        invalid_cases.append(empty_get)
        # 11. PASS get with multiple records
        multi_get = deepcopy(valid)
        multi_get["records"] = [
            deepcopy(valid["records"][0]),
            deepcopy(valid["records"][0]),
        ]
        multi_get["readback"]["record_count"] = 2
        multi_get["summary"]["record_count"] = 2
        invalid_cases.append(multi_get)
        # 12. PASS get with truncated=True
        truncated_get = deepcopy(valid)
        truncated_get["readback"]["truncated"] = True
        invalid_cases.append(truncated_get)

        for candidate in invalid_cases:
            with pytest.raises(SCHEMA.SpecificationError):
                _assert_schema_valid(candidate)

    def test_live_receipt_out_and_human_output_across_all_four_kinds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        receipt_path = tmp_path / "mr-get-receipt.json"
        api = _get_api(
            {
                f"projects/{PROJECT_ID}/merge_requests/12": [_native_mr()],
                f"projects/{PROJECT_ID}/issues/199": [_native_issue()],
                f"projects/{PROJECT_ID}/milestones/55": [_native_milestone()],
                f"projects/{PROJECT_ID}/wikis/ops%2Frunbook": [_native_wiki()],
            }
        )
        _patch_live(monkeypatch, tmp_path, api)

        logged_events: list[tuple[object, object, object, object]] = []
        orig_log_event = READ.log_event

        def spy_log_event(
            args: object, kind: object, event: object, status: object
        ) -> None:
            logged_events.append((args, kind, event, status))
            orig_log_event(args, kind, event, status)

        monkeypatch.setattr(READ, "log_event", spy_log_event)

        # Live --receipt-out writes a portable, schema-valid receipt
        code = MR_CMD.main(
            ["get", "--mr-iid", "12", "--receipt-out", str(receipt_path), "--human"]
        )
        human_mr = capsys.readouterr().out
        assert code == 0
        assert human_mr == (
            f"PASS  gitlab_merge_request get  target={PROJECT_PATH}\n"
            "Records: 1  Truncated: false\n"
            "  !12 [opened] Harden CI pipeline (feat/harden -> main)\n"
        )
        assert len(logged_events) == 1
        logged_args, logged_kind, logged_event, logged_status = logged_events[0]
        assert isinstance(logged_args, argparse.Namespace)
        assert logged_args.receipt_out == str(receipt_path)
        assert (logged_kind, logged_event, logged_status) == (
            "gitlab_merge_request",
            "result",
            STATUS.PASS,
        )
        written_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        _assert_schema_valid(written_receipt)

        # Verify compact human rendering for issue, milestone, and wiki
        assert ISSUE_CMD.main(["get", "--issue-iid", "199", "--human"]) == 0
        human_issue = capsys.readouterr().out
        assert human_issue == (
            f"PASS  gitlab_issue get  target={PROJECT_PATH}\n"
            "Records: 1  Truncated: false\n"
            "  #199 [opened] Portal blocker\n"
        )

        assert MILESTONE_CMD.main(["get", "--milestone-id", "55", "--human"]) == 0
        human_ms = capsys.readouterr().out
        assert human_ms == (
            f"PASS  gitlab_milestone get  target={PROJECT_PATH}\n"
            "Records: 1  Truncated: false\n"
            "  id=55 [active] Sprint 12\n"
        )

        assert WIKI_CMD.main(["get", "--slug", "ops/runbook", "--human"]) == 0
        human_wiki = capsys.readouterr().out
        assert human_wiki == (
            f"PASS  gitlab_wiki get  target={PROJECT_PATH}\n"
            "Records: 1  Truncated: false\n"
            "  ops/runbook [markdown] Ops Runbook\n"
        )

        # Missing fields, empty target mapping, omitted record_count, truncated=True, and non-mapping skips
        assert READ.format_resource_read_human({}) == "     target=\n"
        fallback_text = READ.format_resource_read_human(
            {
                "kind": "gitlab_issue",
                "status": "DRY_RUN",
                "operation": "list",
                "target": {},
                "readback": {"truncated": True},
                "records": [
                    "skip-non-mapping",
                    {"iid": 7, "state": "opened", "title": "After skip"},
                ],
            }
        )
        assert fallback_text == (
            "DRY_RUN  gitlab_issue list  target=\n"
            "Records: 0  Truncated: true\n"
            "  #7 [opened] After skip\n"
        )

        # Human output redacts embedded provider tokens and strips ANSI escapes
        secret_token = "glpat-" + "A" * 20
        dirty_mr = _native_mr(
            title=f"\x1b[31mLeak {secret_token}\x1b[0m",
            source_branch="feat/\x1b[32mclean",
        )
        dirty_api = _get_api({f"projects/{PROJECT_ID}/merge_requests/12": [dirty_mr]})
        _patch_live(monkeypatch, tmp_path, dirty_api)
        assert MR_CMD.main(["get", "--mr-iid", "12", "--human"]) == 0
        redacted_human = capsys.readouterr().out
        assert secret_token not in redacted_human
        assert "\x1b" not in redacted_human
        assert "[REDACTED]" in redacted_human
        assert "  !12 [opened] Leak [REDACTED] (feat/clean -> main)\n" in redacted_human

        # Direct format_resource_read_human also redacts tokens and ANSI escapes
        secret_value = "fixture" + "pass"
        direct_redacted = READ.format_resource_read_human(
            {
                "kind": "gitlab_wiki",
                "status": "PASS",
                "operation": "get",
                "target": {"reference": "team/\x1b[31mrepo"},
                "readback": {"record_count": 1, "truncated": False},
                "records": [
                    {
                        "slug": "ops/runbook",
                        "format": "markdown",
                        "title": f"Use password={secret_value} {secret_token}",
                    }
                ],
            }
        )
        assert secret_token not in direct_redacted
        assert secret_value not in direct_redacted
        assert "\x1b" not in direct_redacted
        assert "target=team/repo\n" in direct_redacted
        assert "ops/runbook [markdown] Use password=[REDACTED] [REDACTED]\n" in (
            direct_redacted
        )


class TestComboComposition:
    """Verify atomic GitLabResourceRead callbacks chain cleanly in multi-step combos."""

    def test_combo_read_milestone_then_deferred_update_milestone(
        self, tmp_path: Path
    ) -> None:
        """Combo #4: ReadMilestone -> DeferredCallback(UpdateMilestone) in one executor."""
        session = _make_session(tmp_path)
        initial = _native_milestone(milestone_id=55, due_date="2026-12-20")
        updated = _native_milestone(milestone_id=55, due_date="2026-12-31")
        api = FakeAPI(
            {
                ("GET", f"projects/{PROJECT_ID}/milestones/55"): [
                    initial,
                    initial,
                    updated,
                ],
                ("PUT", f"projects/{PROJECT_ID}/milestones/55"): [updated],
            }
        )
        state = CALLBACK_STATE.GitLabState(session=session)
        state.gitlab = SESSION.GitLabService(
            api, session, PROJECT_ID, _access_payload()
        )

        read_cb = READ.ReadMilestone(
            action=READ.ResourceReadAction(
                kind="gitlab_milestone",
                operation="get",
                resource_id=55,
            )
        )

        def build_update(
            shared: CALLBACK_STATE.GitLabState,
        ) -> MILESTONES.UpdateMilestone:
            observed = shared.operation_result["records"][0]
            assert observed["due_date"] == "2026-12-20"
            plan = ACTIONS.ActionPlan(
                kind="gitlab_milestone",
                operation="adjust-time",
                origin=GITLAB_ORIGIN,
                target_kind="project",
                target_reference=PROJECT_PATH,
                target_file=str(session.target_file),
                target_source="combo",
                body={"due_date": "2026-12-31"},
                resource_id=observed["id"],
            )
            shared.plan = plan
            return MILESTONES.UpdateMilestone(action=plan)

        combo = CALLBACKS.Callbacks(
            [read_cb, DEFERRED.DeferredCallback(read_cb.action, build_update)]
        )
        EXECUTOR.WorkflowExecutor(state, combo).run()

        assert state.operation_completed is True
        assert state.mutated is True
        assert state.operation_result["action"] == "APPLIED"
        assert state.operation_result["due_date"] == "2026-12-31"
        puts = [call for call in api.calls if call[0] == "PUT"]
        assert puts == [
            (
                "PUT",
                f"projects/{PROJECT_ID}/milestones/55",
                {"due_date": "2026-12-31"},
            )
        ]

    def test_combo_list_mrs_then_deferred_get_mr(self, tmp_path: Path) -> None:
        """Chain ReadMergeRequest(list) -> DeferredCallback(ReadMergeRequest(get))."""
        session = _make_session(tmp_path)
        api = _get_api(
            {
                f"projects/{PROJECT_ID}/merge_requests?state=opened&per_page=6&page=1": [
                    [_native_mr(mr_id=101, iid=12)]
                ],
                f"projects/{PROJECT_ID}/merge_requests/12": [
                    _native_mr(mr_id=101, iid=12, description="Full body")
                ],
            }
        )
        state = CALLBACK_STATE.GitLabState(session=session)
        state.gitlab = SESSION.GitLabService(
            api, session, PROJECT_ID, _access_payload()
        )

        list_cb = READ.ReadMergeRequest(
            action=READ.ResourceReadAction(
                kind="gitlab_merge_request",
                operation="list",
                filters={"state": "opened", "limit": 5},
            )
        )

        def build_get(shared: CALLBACK_STATE.GitLabState) -> READ.ReadMergeRequest:
            first_iid = shared.operation_result["records"][0]["iid"]
            assert "description" not in shared.operation_result["records"][0]
            return READ.ReadMergeRequest(
                action=READ.ResourceReadAction(
                    kind="gitlab_merge_request",
                    operation="get",
                    resource_id=first_iid,
                )
            )

        EXECUTOR.WorkflowExecutor(
            state,
            CALLBACKS.Callbacks(
                [list_cb, DEFERRED.DeferredCallback(list_cb.action, build_get)]
            ),
        ).run()

        assert state.operation_completed is True
        assert state.mutated is False
        assert state.phase == "READ"
        assert state.operation_result["records"][0]["description"] == "Full body"

    def test_write_then_read_combo_preserves_mutated_flag(self, tmp_path: Path) -> None:
        """Read callback after a write step must never erase state.mutated=True."""
        session = _make_session(tmp_path)
        initial = _native_milestone(milestone_id=55, due_date="2026-12-20")
        updated = _native_milestone(milestone_id=55, due_date="2026-12-31")
        api = FakeAPI(
            {
                ("GET", f"projects/{PROJECT_ID}/milestones/55"): [
                    initial,
                    updated,
                    updated,
                ],
                ("PUT", f"projects/{PROJECT_ID}/milestones/55"): [updated],
            }
        )
        plan = ACTIONS.ActionPlan(
            kind="gitlab_milestone",
            operation="adjust-time",
            origin=GITLAB_ORIGIN,
            target_kind="project",
            target_reference=PROJECT_PATH,
            target_file=str(session.target_file),
            target_source="combo",
            body={"due_date": "2026-12-31"},
            resource_id=55,
        )
        state = CALLBACK_STATE.GitLabState(session=session)
        state.plan = plan
        state.gitlab = SESSION.GitLabService(
            api, session, PROJECT_ID, _access_payload()
        )
        EXECUTOR.WorkflowExecutor(
            state,
            CALLBACKS.Callbacks(
                [
                    MILESTONES.UpdateMilestone(action=plan),
                    READ.ReadMilestone(
                        action=READ.ResourceReadAction(
                            kind="gitlab_milestone",
                            operation="get",
                            resource_id=55,
                        )
                    ),
                ]
            ),
        ).run()
        assert state.mutated is True
        assert state.operation_result["records"][0]["due_date"] == "2026-12-31"

    def test_callback_kind_and_operation_mismatch_guards(self, tmp_path: Path) -> None:
        session = _make_session(tmp_path)
        api = FakeAPI({})
        bad_kind = READ.ReadIssue(
            action=READ.ResourceReadAction(kind="gitlab_wiki", operation="list")
        )
        with pytest.raises(ACTIONS.ActionError, match=r"^callback_kind_mismatch$"):
            bad_kind.execute(api, session, PROJECT_ID)

        bad_op = READ.ReadIssue(
            action=READ.ResourceReadAction(kind="gitlab_issue", operation="delete")
        )
        with pytest.raises(
            ACTIONS.ActionError, match=r"^unsupported_resource_read_action$"
        ):
            bad_op.execute(api, session, PROJECT_ID)

    def test_callback_update_validates_result_shape(self, tmp_path: Path) -> None:
        session = _make_session(tmp_path)

        class BadResultRead(READ.ReadIssue):
            """Return a malformed result payload to exercise ``update`` guards."""

            scripted_result: object = {}

            def run(self) -> object:
                """Return the scripted malformed result."""
                return self.scripted_result

        for bad_result in (
            {},
            {"readback": {}},
            {"records": []},
        ):
            cb = BadResultRead(
                action=READ.ResourceReadAction(kind="gitlab_issue", operation="list")
            )
            cb.scripted_result = bad_result
            with pytest.raises(
                ACTIONS.ActionError, match=r"^operation_result_invalid_shape$"
            ):
                cb.execute(FakeAPI({}), session, PROJECT_ID)

    def test_execute_populates_state_session_and_plan(self, tmp_path: Path) -> None:
        session = _make_session(tmp_path)
        api = _session_get_api(
            {f"projects/{PROJECT_ID}/issues/7": [_native_issue(iid=7)]},
            session,
        )
        plan = ACTIONS.ActionPlan(
            kind="gitlab_issue",
            operation="get",
            origin=GITLAB_ORIGIN,
            target_kind="project",
            target_reference=PROJECT_PATH,
            target_file=str(session.target_file),
            target_source="test",
            body={},
            resource_id=7,
        )
        observed: dict[str, object] = {}

        class InspectingReadIssue(READ.ReadIssue):
            """Capture bound state fields initialized by ``execute``."""

            def collect(self) -> JSONObject:
                """Record session and plan on state before delegating."""
                observed["session"] = self.state.session
                observed["plan"] = self.state.plan
                return super().collect()

        result = InspectingReadIssue(action=plan).execute(api, session, PROJECT_ID)
        assert result["records"][0]["iid"] == 7
        assert observed["session"] is session
        assert observed["plan"] is plan

    def test_read_callbacks_verify_session_selectors_identity_and_filters(
        self, tmp_path: Path
    ) -> None:
        session = _make_session(tmp_path)

        # ReadMergeRequest: selector validation, session forwarding, identity checks, empty filter skip
        with pytest.raises(
            ACTIONS.ActionError, match=r"^mr_iid_must_be_positive_integer$"
        ):
            READ.ReadMergeRequest(
                action=READ.ResourceReadAction(
                    kind="gitlab_merge_request", operation="get", resource_id=0
                )
            ).execute(_session_get_api({}, session), session, PROJECT_ID)

        mr_get_ok = READ.ReadMergeRequest(
            action=READ.ResourceReadAction(
                kind="gitlab_merge_request", operation="get", resource_id=12
            )
        ).execute(
            _session_get_api(
                {f"projects/{PROJECT_ID}/merge_requests/12": [_native_mr(iid=12)]},
                session,
            ),
            session,
            PROJECT_ID,
        )
        assert mr_get_ok["readback"]["truncated"] is False

        with pytest.raises(ACTIONS.ActionError, match=r"^mr_identity_mismatch$"):
            READ.ReadMergeRequest(
                action=READ.ResourceReadAction(
                    kind="gitlab_merge_request", operation="get", resource_id=12
                )
            ).execute(
                _session_get_api(
                    {
                        f"projects/{PROJECT_ID}/merge_requests/12": [
                            _native_mr(iid=12, project_id=999)
                        ]
                    },
                    session,
                ),
                session,
                PROJECT_ID,
            )

        with pytest.raises(ACTIONS.ActionError, match=r"^mr_identity_mismatch$"):
            READ.ReadMergeRequest(
                action=READ.ResourceReadAction(
                    kind="gitlab_merge_request", operation="get", resource_id=12
                )
            ).execute(
                _session_get_api(
                    {f"projects/{PROJECT_ID}/merge_requests/12": [_native_mr(iid=99)]},
                    session,
                ),
                session,
                PROJECT_ID,
            )

        mr_list_empty_filters = READ.ReadMergeRequest(
            action=READ.ResourceReadAction(
                kind="gitlab_merge_request",
                operation="list",
                filters={"state": "", "source_branch": "", "limit": 5},
            )
        ).execute(
            _session_get_api(
                {
                    f"projects/{PROJECT_ID}/merge_requests?per_page=6&page=1": [
                        [_native_mr(iid=12)]
                    ]
                },
                session,
            ),
            session,
            PROJECT_ID,
        )
        assert mr_list_empty_filters["readback"]["record_count"] == 1

        with pytest.raises(ACTIONS.ActionError, match=r"^mr_identity_mismatch$"):
            READ.ReadMergeRequest(
                action=READ.ResourceReadAction(
                    kind="gitlab_merge_request",
                    operation="list",
                    filters={"limit": 5},
                )
            ).execute(
                _session_get_api(
                    {
                        f"projects/{PROJECT_ID}/merge_requests?per_page=6&page=1": [
                            [_native_mr(iid=12, project_id=999)]
                        ]
                    },
                    session,
                ),
                session,
                PROJECT_ID,
            )

        # ReadIssue: selector validation, session forwarding, identity checks, empty filter skip
        with pytest.raises(
            ACTIONS.ActionError, match=r"^issue_iid_must_be_positive_integer$"
        ):
            READ.ReadIssue(
                action=READ.ResourceReadAction(
                    kind="gitlab_issue", operation="get", resource_id=0
                )
            ).execute(_session_get_api({}, session), session, PROJECT_ID)

        with pytest.raises(ACTIONS.ActionError, match=r"^issue_identity_mismatch$"):
            READ.ReadIssue(
                action=READ.ResourceReadAction(
                    kind="gitlab_issue", operation="get", resource_id=199
                )
            ).execute(
                _session_get_api(
                    {
                        f"projects/{PROJECT_ID}/issues/199": [
                            _native_issue(iid=199, project_id=999)
                        ]
                    },
                    session,
                ),
                session,
                PROJECT_ID,
            )

        with pytest.raises(ACTIONS.ActionError, match=r"^issue_identity_mismatch$"):
            READ.ReadIssue(
                action=READ.ResourceReadAction(
                    kind="gitlab_issue", operation="get", resource_id=199
                )
            ).execute(
                _session_get_api(
                    {f"projects/{PROJECT_ID}/issues/199": [_native_issue(iid=5)]},
                    session,
                ),
                session,
                PROJECT_ID,
            )

        issue_list_empty_filters = READ.ReadIssue(
            action=READ.ResourceReadAction(
                kind="gitlab_issue",
                operation="list",
                filters={"state": "", "labels": "", "search": "", "limit": 5},
            )
        ).execute(
            _session_get_api(
                {
                    f"projects/{PROJECT_ID}/issues?per_page=6&page=1": [
                        [_native_issue(iid=199)]
                    ]
                },
                session,
            ),
            session,
            PROJECT_ID,
        )
        assert issue_list_empty_filters["readback"]["record_count"] == 1

        with pytest.raises(ACTIONS.ActionError, match=r"^issue_identity_mismatch$"):
            READ.ReadIssue(
                action=READ.ResourceReadAction(
                    kind="gitlab_issue", operation="list", filters={"limit": 5}
                )
            ).execute(
                _session_get_api(
                    {
                        f"projects/{PROJECT_ID}/issues?per_page=6&page=1": [
                            [_native_issue(iid=199, project_id=999)]
                        ]
                    },
                    session,
                ),
                session,
                PROJECT_ID,
            )

        # ReadMilestone: ActionPlan.target_kind precedence, selector/identity checks, empty search skip
        group_plan = ACTIONS.ActionPlan(
            kind="gitlab_milestone",
            operation="get",
            origin=GITLAB_ORIGIN,
            target_kind="group",
            target_reference=GROUP_PATH,
            target_file=str(session.target_file),
            target_source="test",
            body={},
            resource_id=55,
        )
        ms_from_plan = READ.ReadMilestone(action=group_plan).execute(
            _session_get_api(
                {
                    f"groups/{GROUP_ID}/milestones/55": [
                        _native_milestone(milestone_id=55)
                    ]
                },
                session,
            ),
            session,
            GROUP_ID,
        )
        assert ms_from_plan["readback"]["target_id"] == GROUP_ID

        with pytest.raises(
            ACTIONS.ActionError, match=r"^milestone_id_must_be_positive_integer$"
        ):
            READ.ReadMilestone(
                action=READ.ResourceReadAction(
                    kind="gitlab_milestone", operation="get", resource_id=0
                )
            ).execute(_session_get_api({}, session), session, PROJECT_ID)

        with pytest.raises(ACTIONS.ActionError, match=r"^milestone_identity_mismatch$"):
            READ.ReadMilestone(
                action=READ.ResourceReadAction(
                    kind="gitlab_milestone", operation="get", resource_id=55
                )
            ).execute(
                _session_get_api(
                    {
                        f"projects/{PROJECT_ID}/milestones/55": [
                            _native_milestone(milestone_id=99)
                        ]
                    },
                    session,
                ),
                session,
                PROJECT_ID,
            )

        ms_list_empty_search = READ.ReadMilestone(
            action=READ.ResourceReadAction(
                kind="gitlab_milestone",
                operation="list",
                filters={"state": "all", "search": "", "limit": 5},
            )
        ).execute(
            _session_get_api(
                {
                    f"projects/{PROJECT_ID}/milestones?per_page=6&page=1": [
                        [_native_milestone(milestone_id=55)]
                    ]
                },
                session,
            ),
            session,
            PROJECT_ID,
        )
        assert ms_list_empty_search["readback"]["record_count"] == 1

        # ReadWiki: selector validation, session forwarding, identity checks
        with pytest.raises(ACTIONS.ActionError, match=r"^slug_required$"):
            READ.ReadWiki(
                action=READ.ResourceReadAction(
                    kind="gitlab_wiki", operation="get", resource_id="   "
                )
            ).execute(_session_get_api({}, session), session, PROJECT_ID)

        wiki_get_ok = READ.ReadWiki(
            action=READ.ResourceReadAction(
                kind="gitlab_wiki", operation="get", resource_id="ops/runbook"
            )
        ).execute(
            _session_get_api(
                {f"projects/{PROJECT_ID}/wikis/ops%2Frunbook": [_native_wiki()]},
                session,
            ),
            session,
            PROJECT_ID,
        )
        assert wiki_get_ok["readback"]["truncated"] is False

        with pytest.raises(ACTIONS.ActionError, match=r"^wiki_identity_mismatch$"):
            READ.ReadWiki(
                action=READ.ResourceReadAction(
                    kind="gitlab_wiki", operation="get", resource_id="ops/runbook"
                )
            ).execute(
                _session_get_api(
                    {
                        f"projects/{PROJECT_ID}/wikis/ops%2Frunbook": [
                            _native_wiki(slug="other")
                        ]
                    },
                    session,
                ),
                session,
                PROJECT_ID,
            )

    def test_build_resource_parser_and_execute_command_boundaries(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with pytest.raises(
            ACTIONS.ActionError, match=r"^unsupported_resource_read_kind$"
        ):
            READ.build_resource_parser("gitlab_unknown")

        # Verify parser choices and help strings across all 4 kinds
        mr_parser = READ.build_resource_parser("gitlab_merge_request")
        mr_actions = {a.dest: a for a in mr_parser._actions}
        assert mr_actions["action"].choices == ("get", "list", "create", "update")
        assert mr_actions["state"].choices == READ.MR_READ_STATES
        assert mr_actions["limit"].default is None

        issue_parser = READ.build_resource_parser("gitlab_issue")
        issue_actions = {a.dest: a for a in issue_parser._actions}
        assert issue_actions["action"].choices == (
            "get",
            "list",
            "open-bug",
            "create-bug",
        )
        assert issue_actions["state"].choices == READ.ISSUE_READ_STATES
        assert issue_actions["issue_iid"].type is int

        ms_parser = READ.build_resource_parser("gitlab_milestone")
        ms_actions = {a.dest: a for a in ms_parser._actions}
        assert ms_actions["action"].choices == (
            "get",
            "list",
            "create",
            "update",
            "adjust-time",
        )
        assert ms_actions["state"].choices == READ.MILESTONE_READ_STATES
        assert "all for list" in (ms_actions["state"].help or "")

        wiki_parser = READ.build_resource_parser("gitlab_wiki")
        wiki_actions = {a.dest: a for a in wiki_parser._actions}
        assert wiki_actions["action"].choices == ("get", "list", "create", "update")
        assert "get or update" in (wiki_actions["slug"].help or "")

        # --describe delegates to catalog contract without touching network
        code, contract = _run_cli(MR_CMD, ["--describe"], capsys)
        assert code == 0
        assert contract["command"] == "gitlab_mr.py"
        assert {"get", "list", "audit", "create", "update"} == set(
            contract["subcommands"]
        )

        # Missing action still reports action_required via GitLabWorkflow
        target = _write_target(tmp_path)
        monkeypatch.setenv(TARGET_ENV, str(target))
        code, no_action = _run_cli(MR_CMD, [], capsys)
        assert code == 2
        assert no_action["errors"][0]["reason"] == "action_required"

        # Valid mutating dry-run passes through cleanly without read-only flags
        code, mut_plan = _run_cli(
            MILESTONE_CMD, ["create", "--title", "S1", "--dry-run"], capsys
        )
        assert code == 0
        assert mut_plan["status"] == STATUS.DRY_RUN
        assert mut_plan["operation"] == "create"

        # Read mode validation: invalid timeout, dry-run with receipt/output/log, live_plan
        code, bad_timeout = _run_cli(
            MR_CMD, ["list", "--dry-run", "--timeout", "0"], capsys
        )
        assert code == 2
        assert bad_timeout["status"] == STATUS.BLOCKED
        assert "timeout" in bad_timeout["errors"][0]["reason"]

        code, dry_receipt = _run_cli(
            MR_CMD,
            ["list", "--dry-run", "--receipt-out", str(tmp_path / "r.json")],
            capsys,
        )
        assert code == 2
        assert dry_receipt["status"] == STATUS.BLOCKED

        code, dry_out = _run_cli(
            MR_CMD,
            ["list", "--dry-run", "--output-dir", str(tmp_path / "out")],
            capsys,
        )
        assert code == 2
        assert dry_out["status"] == STATUS.BLOCKED

        code, dry_log = _run_cli(
            MR_CMD,
            ["list", "--dry-run", "--log-file", str(tmp_path / "run.log")],
            capsys,
        )
        assert code == 2
        assert dry_log["status"] == STATUS.BLOCKED

        live_plan_args = mr_parser.parse_args(["list", "--json"])
        live_plan_args.live_plan = True
        code = READ.execute_resource_command(live_plan_args)
        live_plan_report = json.loads(capsys.readouterr().out)
        assert code == 2
        assert (
            live_plan_report["errors"][0]["reason"]
            == "read_operation_rejects_apply_options"
        )

        # Revision forwarding and non-dry-run live report fields
        rev = "a" * 40
        code, rev_report = _run_cli(
            WIKI_CMD, ["list", "--dry-run", "--revision", rev], capsys
        )
        assert code == 0
        assert rev_report["tested_revision"] == rev
