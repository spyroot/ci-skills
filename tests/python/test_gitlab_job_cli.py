"""GitLab job CLI uses only the selected GitLab target and bound session.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
from argparse import Namespace
from collections.abc import Mapping, MutableMapping, Sequence
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Optional, Union

import pytest
import yaml
from conftest import import_script_module
from jsonschema import Draft202012Validator

type JobReadObservation = tuple[SimpleNamespace, int, Optional[int]]

CLI = import_script_module("lib.python.core.gitlab.cli")
COLLECT = import_script_module("lib.python.core.gitlab.job_read")
COLLECTION = import_script_module("lib.python.core.collection")
REPORT = import_script_module("lib.python.core.report")
RUNTIME = import_script_module("lib.python.core.runtime")
JOBS = import_script_module("lib.python.core.gitlab.gitlab_jobs")
JOB_FIELDS = import_script_module("lib.python.core.gitlab.gitlab_job_fields")
SCRIPT = import_script_module("gitlab_job")
TARGET = import_script_module("lib.python.core.target")
ENDPOINTS = import_script_module("lib.python.core.endpoints")

JOB_URL = "https://gitlab.example.test/unit/repo/-/jobs/123"


if TYPE_CHECKING:
    from lib.python.core.json_types import JSONValue
    from lib.python.core.target import Target


def _target(tmp_path: Path) -> Path:
    """Write a GitLab-only fixture target with an exact project path.

    :param tmp_path: Directory receiving the target TOML file.
    :returns: Path to the written target.
    """
    path = tmp_path / "target.toml"
    path.write_text(
        f'[{ENDPOINTS.GITHUB_AUTHORITY}]\ninvalid = "ignored"\n'
        f'[{ENDPOINTS.GITLAB_AUTHORITY}]\nurl = "https://gitlab.example.test"\n'
        'project = "unit/repo"\n'
        f'[{ENDPOINTS.KUBERNETES_AUTHORITY}]\ninvalid = "ignored"\n',
        encoding="utf-8",
    )
    return path


def _args(path: Path, *extra: str) -> Namespace:
    """Parse the job command's inputs for one selected target.

    :param path: Target file selected through ``CI_SKILLS_TARGET``.
    :param *extra: Additional command arguments appended by the fixture.
    :returns: Namespace parsed by the job entrypoint's own parser.

    """
    return SCRIPT.build_parser().parse_args(["--job-url", JOB_URL, "--json", *extra])


def _list_session() -> SimpleNamespace:
    """Build valid skill evidence for a project job-list read.

    :returns: Bound-session fixture with verified skill metadata.
    """
    return SimpleNamespace(
        environment={"GITLAB_TOKEN": "selected-token"},
        execution_host="worker.example.test",
        target_source="env:CI_SKILLS_TARGET;argv:--project",
        skill={
            "algorithm": "sha256-tree-v1",
            "digest": "a" * 64,
            "file_count": 1,
            "revision": {"value": "b" * 40, "source": "test", "verified": True},
            "consuming_project": {"commit": None, "source": None},
        },
    )


def test_shared_job_fields_convert_one_gitlab_api_record() -> None:
    """Expose fields common to project job and pipeline job responses.

    :returns: None; assertions in the body validate the direct conversion contract.
    """
    fields = JOB_FIELDS.GitLabJobFields.from_api(
        {
            "id": 123,
            "name": "build",
            "stage": "test",
            "status": "success",
            "failure_reason": None,
        }
    )

    assert fields.public() == {
        "id": 123,
        "name": "build",
        "stage": "test",
        "status": "success",
        "failure_reason": None,
    }


def test_live_job_uses_exact_gitlab_project_access_and_bound_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Use project-scoped access and the same selected GitLab token for collection.

    :param tmp_path: Directory receiving a GitLab-only target.
    :param monkeypatch: Pytest fixture replacing session bind, gate, and collector.
    :param capsys: Pytest fixture capturing the machine report.

    :returns: None; assertions in the body validate the regression.
    """
    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    assert TARGET.load_gitlab_target(path).gitlab.project == "unit/repo"
    with pytest.raises(TARGET.TargetError):
        TARGET.load_target(path)
    observed = {}
    session = _list_session()
    session.target_source = "env:CI_SKILLS_TARGET;argv:--job-url"

    def bind(
        _target: Target,
        **kwargs: Union[str, int, bool, Path, Sequence[str], Mapping[str, str], None],
    ) -> SimpleNamespace:
        """Record project binding options and return the selected session.

        :param _target: GitLab operation target accepted by the fake binder.
        :param **kwargs: Keyword arguments forwarded to the fake command boundary.
        :returns: Bound fixture session carrying the selected token environment.

        """
        observed["binding"] = kwargs
        return session

    def collect(target: Target, args: Sequence[str], *, credential: str) -> JSONValue:
        """Record collector inputs and return a passing selected-job report.

        :param target: GitLab operation target selected from the job URL.
        :param args: Parsed job command arguments.
        :param credential: Selected child token environment from the bound session.
        :returns: Minimal job report with the requested job ID.
        """
        observed["target"] = target
        observed["credential"] = credential
        return REPORT.report("gitlab_job", target.gitlab.url, {}, [{"job_id": 123}], [])

    monkeypatch.setattr(CLI, "bind_gitlab_session", bind)
    monkeypatch.setattr(
        CLI,
        "check_gitlab_operation_access",
        lambda bound: {
            "status": "PASS",
            "errors": [],
            "identity": {"id": 17},
            "target": {"kind": "project", "id": 42, "full_path": "unit/repo"},
        },
    )
    monkeypatch.setattr(COLLECT, "collect_gitlab_job", collect)

    result = CLI.execute_gitlab_job(_args(path))
    data = json.loads(capsys.readouterr().out)

    assert result == 0
    assert data["status"] == "PASS"
    assert data["access"]["target"]["id"] == 42
    assert observed["binding"]["target_kind"] == "project"
    assert observed["binding"]["target_reference"] == "unit/repo"
    assert observed["credential"] == {"GITLAB_TOKEN": "selected-token"}
    assert isinstance(observed["target"], TARGET.GitLabOperationTarget)
    assert "selected-token" not in json.dumps(data)


def test_job_access_failure_preserves_failed_subcheck_and_skips_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Preserve a project-path refusal without reading the job.

    :param tmp_path: Directory receiving a GitLab-only target.
    :param monkeypatch: Pytest fixture replacing access and fail-fast collector.
    :param capsys: Pytest fixture capturing the blocked report.

    :returns: None; assertions in the body validate the regression.
    """
    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    session = _list_session()
    session.target_source = "env:CI_SKILLS_TARGET;argv:--job-url"
    monkeypatch.setattr(CLI, "bind_gitlab_session", lambda *_args, **_kwargs: session)
    monkeypatch.setattr(
        CLI,
        "check_gitlab_operation_access",
        lambda _session: {
            "status": "BLOCKED",
            "errors": [{"source": "target", "reason": "target_path_mismatch"}],
        },
    )
    monkeypatch.setattr(
        COLLECT,
        "collect_gitlab_job",
        lambda *_args, **_kwargs: pytest.fail("job read ran after access failure"),
    )

    result = CLI.execute_gitlab_job(_args(path))
    data = json.loads(capsys.readouterr().out)

    assert result == 2
    assert data["status"] == "BLOCKED"
    assert data["kind"] == "gitlab_job"
    assert data["target"] == "https://gitlab.example.test"
    assert data["filters"] == {"job_url": JOB_URL, "search": None}
    assert data["errors"] == [{"source": "target", "reason": "target_path_mismatch"}]


def test_job_dry_run_never_binds_or_reads_gitlab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Publish job access intent without binding credentials or reading GitLab.

    :param tmp_path: Directory receiving a GitLab-only target.
    :param monkeypatch: Pytest fixture rejecting live bind and access calls.
    :param capsys: Pytest fixture capturing the dry-run report.

    :returns: None; assertions in the body validate the regression.
    """
    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    monkeypatch.setattr(
        CLI,
        "bind_gitlab_session",
        lambda *_args, **_kwargs: pytest.fail("dry run bound credentials"),
    )
    monkeypatch.setattr(
        CLI,
        "check_gitlab_operation_access",
        lambda *_args: pytest.fail("dry run read access"),
    )

    result = CLI.execute_gitlab_job(_args(path, "--dry-run"))
    data = json.loads(capsys.readouterr().out)

    assert result == 0
    assert data["status"] == "DRY_RUN"
    assert data["kind"] == "gitlab_job"
    assert data["access"]["target"] == {
        "kind": "project",
        "reference": "unit/repo",
    }
    assert data["access"]["observed_capability"] == []
    assert data["access"]["status"] == "DRY_RUN"
    assert data["target"] == "https://gitlab.example.test"
    assert data["target_source"]
    assert data["filters"] == {"job_url": JOB_URL, "search": None}
    assert data["collection_probes"] == [
        "exact GitLab identity and project reads",
        "job, pipeline, runner and bounded trace reads",
    ]
    assert data["records"] == data["errors"] == []


def test_job_url_must_match_selected_gitlab_host_before_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject a job URL on a different host before token binding.

    :param tmp_path: Directory receiving the selected GitLab target.
    :param monkeypatch: Pytest fixture rejecting credential bind calls.
    :param capsys: Pytest fixture capturing the argument failure.

    :returns: None; assertions in the body validate the regression.
    """
    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    monkeypatch.setattr(
        CLI,
        "bind_gitlab_session",
        lambda *_args, **_kwargs: pytest.fail("wrong host bound credentials"),
    )
    args = SCRIPT.build_parser().parse_args(
        [
            "--job-url",
            "https://other.example.test/unit/repo/-/jobs/123",
            "--json",
        ]
    )

    result = CLI.execute_gitlab_job(args)
    data = json.loads(capsys.readouterr().out)

    assert result == 2
    assert data["errors"][0]["source"] == "arguments"
    assert "exact selected GitLab FQDN" in data["errors"][0]["reason"]


def test_bound_job_collector_checks_runner_on_exact_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read job, pipeline, runner, and trace on one selected host/session.

    :param tmp_path: Directory receiving the GitLab-only target.
    :param monkeypatch: Pytest fixture replacing API and trace commands.

    :returns: None; assertions in the body validate the regression.
    """
    target = TARGET.load_gitlab_target(_target(tmp_path))
    calls = []

    def read(
        argv: Sequence[str],
        **kwargs: Union[str, int, bool, Path, Sequence[str], Mapping[str, str], None],
    ) -> RUNTIME.CommandResult:
        """Answer exact job, pipeline, and runner JSON requests.

        :param argv: glab API command whose endpoint chooses fixture payload.
        :param **kwargs: Keyword arguments forwarded to the fake command boundary.
        :returns: Successful native result with the selected endpoint payload.

        """
        calls.append((tuple(argv), kwargs["env"]))
        endpoint = argv[-1]
        payload = {
            "projects/unit%2Frepo/jobs/123": {
                "id": 123,
                "runner": {"id": 9},
                "pipeline": {"id": 77},
            },
            "projects/unit%2Frepo/pipelines/77": {"id": 77, "status": "failed"},
            "runners/9": {"id": 9, "description": "selected-runner"},
        }[endpoint]
        return RUNTIME.CommandResult(tuple(argv), 0, json.dumps(payload), "")

    def trace(
        argv: Sequence[str],
        **kwargs: Union[str, int, bool, Path, Sequence[str], Mapping[str, str], None],
    ) -> RUNTIME.CommandResult:
        """Answer the selected job trace request.

        :param argv: glab trace command issued by the collector.
        :param **kwargs: Keyword arguments forwarded to the fake command boundary.
        :returns: Successful native result containing one trace line.

        """
        calls.append((tuple(argv), kwargs["env"]))
        return RUNTIME.CommandResult(tuple(argv), 0, "trace line\n", "")

    monkeypatch.setattr(COLLECTION, "run_command", read)
    monkeypatch.setattr(COLLECT, "run_command_tail", trace)
    result = COLLECT.collect_gitlab_job(
        target,
        SimpleNamespace(job_url=JOB_URL, search=None),
        credential={"GITLAB_TOKEN": "selected-token"},
    )

    assert result["status"] == "PASS"
    assert result["records"][0]["runner"]["id"] == 9
    assert {argv[-1] for argv, _env in calls} == {
        "projects/unit%2Frepo/jobs/123",
        "projects/unit%2Frepo/pipelines/77",
        "runners/9",
        "projects/unit%2Frepo/jobs/123/trace",
    }
    assert all(
        argv[argv.index("--hostname") + 1] == "gitlab.example.test"
        and env == {"GITLAB_TOKEN": "selected-token"}
        for argv, env in calls
    )
    assert "selected-token" not in json.dumps(result)


@pytest.mark.parametrize("mode", ("--json", "--yaml"))
def test_list_uses_bound_project_and_emits_schema_valid_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    """Read the selected project once and emit the declared agent result.

    :param tmp_path: Isolated target file directory.
    :param monkeypatch: Replacement for live GitLab access.
    :param capsys: Captured command output.
    :param mode: Requested machine output mode.

    :returns: None; assertions in the body validate the regression.
    """
    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    session = _list_session()
    observed: MutableMapping[
        str, Union[Mapping[str, JSONValue], JobReadObservation]
    ] = {}

    def bind(_target: TARGET.Target, **kwargs: JSONValue) -> SimpleNamespace:
        """Return the same bound session the command must use.

        :param _target: Parsed target configuration.
        :param **kwargs: Keyword arguments forwarded to the fake command boundary.
        :returns: Test session for this invocation.

        """
        observed["binding"] = kwargs
        return session

    def list_selected(
        bound: SimpleNamespace, project_id: int, query: JOBS.JobQuery
    ) -> JOBS.JobListResult:
        """Capture the exact selected project job read.

        :param bound: Bound GitLab session.
        :param project_id: Verified project ID.
        :param query: Validated job-list query.
        :returns: Empty valid job-list result.
        """
        observed["read"] = (bound, project_id, query.limit)
        return JOBS.JobListResult([], [], False)

    monkeypatch.setattr(CLI, "bind_gitlab_session", bind)
    monkeypatch.setattr(
        CLI,
        "check_gitlab_operation_access",
        lambda _bound: {
            "status": "PASS",
            "errors": [],
            "identity": {
                "id": 17,
                "username": "operator",
                "web_url": "https://gitlab.example.test/operator",
            },
            "target": {
                "kind": "project",
                "id": 42,
                "full_path": "unit/repo",
                "web_url": "https://gitlab.example.test/unit/repo",
            },
            "observed_capability": ["identity_read", "target_read"],
        },
    )
    monkeypatch.setattr(JOBS, "list_jobs", list_selected)
    args = SCRIPT.build_parser().parse_args(
        ["list", "--project", "unit/repo", "--limit", "7", mode]
    )

    assert CLI.execute_gitlab_job(args) == 0
    output = capsys.readouterr().out
    data = json.loads(output) if mode == "--json" else yaml.safe_load(output)
    schema = json.loads(
        (
            Path(__file__).parents[2]
            / "ci-skills/schemas/results/gitlab-job-list.schema.json"
        ).read_text(encoding="utf-8")
    )
    Draft202012Validator(schema).validate(data)
    assert data["status"] == "PASS"
    assert data["operation"] == "list"
    assert observed["binding"]["target_reference"] == "unit/repo"
    assert observed["read"] == (session, 42, 7)
    assert "selected-token" not in output

    validator = Draft202012Validator(schema)
    for path, value in (
        (("access", "identity", "unexpected"), "undeclared"),
        (("skill", "unexpected"), "undeclared"),
        (("access", "target", "id"), "42"),
        (("skill", "revision", "verified"), False),
    ):
        invalid = deepcopy(data)
        field = invalid
        for key in path[:-1]:
            field = field[key]
        field[path[-1]] = value
        assert not validator.is_valid(invalid)
    missing = deepcopy(data)
    del missing["access"]["identity"]["username"]
    assert not validator.is_valid(missing)

    session.skill["revision"]["verified"] = False
    assert CLI.execute_gitlab_job(args) == 0
    unverified_output = capsys.readouterr().out
    unverified = (
        json.loads(unverified_output)
        if mode == "--json"
        else yaml.safe_load(unverified_output)
    )
    validator.validate(unverified)
    assert unverified["tested_revision"] is None


@pytest.mark.parametrize("explicit", [False, True])
def test_list_access_refusal_skips_job_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    explicit: bool,
) -> None:
    """Preserve a GitLab access refusal without reading project jobs.

    :param tmp_path: Isolated target file directory.
    :param monkeypatch: Replacement for live GitLab access.
    :param capsys: Captured blocked result.
    :param explicit: Select the project through the CLI or the target file.

    :returns: None; assertions in the body validate the regression.
    """
    from unittest.mock import Mock

    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    session = _list_session()
    if not explicit:
        session.target_source = "env:CI_SKILLS_TARGET"
    bind = Mock(return_value=session)
    monkeypatch.setattr(CLI, "bind_gitlab_session", bind)
    monkeypatch.setattr(
        CLI,
        "check_gitlab_operation_access",
        lambda _bound: {
            "status": "BLOCKED",
            "errors": [{"source": "target", "reason": "target_path_mismatch"}],
            "identity": None,
            "target": None,
            "observed_capability": [],
        },
    )
    monkeypatch.setattr(
        JOBS,
        "list_jobs",
        lambda *_args: pytest.fail("job read ran after access refusal"),
    )
    options = ["--project", "unit/repo"] if explicit else []
    args = SCRIPT.build_parser().parse_args(["list", *options, "--json"])

    assert CLI.execute_gitlab_job(args) == 2
    assert bind.call_args.kwargs["target_source"] == session.target_source
    assert bind.call_args.kwargs["target_reference"] == "unit/repo"
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "BLOCKED"
    assert data["kind"] == "gitlab_job"
    assert data["target"] == "https://gitlab.example.test"
    assert data["filters"]["project"] == "unit/repo"
    assert data["records"] == []
    assert data["errors"] == [{"source": "target", "reason": "target_path_mismatch"}]


@pytest.mark.parametrize(
    ("first_page_failed", "expected_status"),
    [(True, "BLOCKED"), (False, "PARTIAL")],
)
def test_list_reports_first_page_failure_as_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_page_failed: bool,
    expected_status: str,
) -> None:
    """Render a total jobs read failure differently from a later page failure.

    :param tmp_path: Isolated target file directory.
    :param monkeypatch: Replacement for live GitLab access.
    :param capsys: Captured command output.
    :param first_page_failed: Whether no jobs page could be read.
    :param expected_status: Status required for this read state.

    :returns: None; assertions in the body validate the regression.
    """
    path = _target(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(path))
    session = _list_session()
    monkeypatch.setattr(CLI, "bind_gitlab_session", lambda *_args, **_kwargs: session)
    monkeypatch.setattr(
        CLI,
        "check_gitlab_operation_access",
        lambda _bound: {
            "status": "PASS",
            "errors": [],
            "identity": {"id": 17},
            "target": {"kind": "project", "id": 42, "full_path": "unit/repo"},
            "observed_capability": ["identity_read", "target_read"],
        },
    )
    monkeypatch.setattr(
        JOBS,
        "list_jobs",
        lambda *_args: JOBS.JobListResult(
            [],
            [{"source": "jobs", "reason": "transport"}],
            True,
            first_page_failed=first_page_failed,
        ),
    )
    args = SCRIPT.build_parser().parse_args(
        ["list", "--project", "unit/repo", "--json"]
    )

    assert CLI.execute_gitlab_job(args) == 2
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == expected_status
    assert data["errors"] == [{"source": "jobs", "reason": "transport"}]


@pytest.mark.parametrize(
    "options",
    [
        ["--pipeline-range", "2:3"],
        ["--job-range", "4:4"],
        ["--download", "traces"],
        ["--limit", "50"],
        ["--stuck-after", "600"],
        ["--pipeline-id", "0"],
        ["--project", "unit/repo"],
        ["--ref", "main"],
        ["--name-glob", "build*"],
        ["--last", "1h"],
        ["--from", "2026-10-07T18:00:00Z"],
        ["--to", "2026-10-07T18:00:00Z"],
        ["--status", "pending"],
    ],
)
def test_get_rejects_explicit_list_options(
    tmp_path: Path, options: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject list-only inputs before target resolution, even at the legacy defaults.

    :param tmp_path: Unused caller location.
    :param options: Selected list flag and argument.
    :param capsys: Captured public error report.
    """
    assert CLI.execute_gitlab_job(_args(tmp_path, *options)) == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["kind"] == "gitlab_job"
    assert blocked["errors"] == [
        {"source": "arguments", "reason": "list_options_require_list"}
    ]


def test_job_range_dry_run_keeps_caller_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Parse ranges and downloads without a credential, provider or output directory.

    :param tmp_path: Read-only caller configuration.
    :param monkeypatch: Select the documented caller target.
    :param capsys: Captured plan.
    """
    monkeypatch.setenv("CI_SKILLS_TARGET", str(_target(tmp_path)))
    monkeypatch.setattr(
        CLI, "bind_gitlab_session", lambda *a, **k: pytest.fail("unexpected binding")
    )
    args = SCRIPT.build_parser().parse_args(
        [
            "list",
            "--pipeline-range",
            "9:10",
            "--job-range",
            "2:7",
            "--download",
            "traces,artifacts",
            "--dry-run",
            "--json",
        ]
    )
    assert CLI.execute_gitlab_job(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["status"] == "DRY_RUN" and plan["filters"]["limit"] is None
    assert plan["kind"] == "gitlab_job"
    assert plan["target_source"] == "env:CI_SKILLS_TARGET"
    assert plan["filters"]["download"] == ["traces", "artifacts"]
    assert plan["target"] == "https://gitlab.example.test"
    assert plan["access"] == {
        "status": "DRY_RUN",
        "target": {"kind": "project", "reference": "unit/repo"},
        "observed_capability": [],
    }
    assert plan["collection_probes"] == [
        "exact GitLab identity and project reads",
        "GitLab job pages including retries",
        "traces",
        "artifacts",
    ]
    assert plan["operation"] == "list" and plan["truncated"] is False
    assert "collection" not in plan and [path.name for path in tmp_path.iterdir()] == [
        "target.toml"
    ]


@pytest.mark.parametrize("outcome", ["terminal", "denied", "stripped"])
def test_range_binds_one_client_through_access_and_collection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    """Exercise the real range dispatcher and prove access precedes every job read.

    :param tmp_path: Isolated caller with a selected target.
    :param monkeypatch: Replace session binding and provider reads only.
    :param capsys: Machine output of the installed command's dispatcher.
    :param outcome: Valid empty page, denied access, or stripped pagination headers.
    """
    from unittest.mock import MagicMock, Mock

    denied = outcome == "denied"
    stripped = outcome == "stripped"
    monkeypatch.setenv("CI_SKILLS_TARGET", str(_target(tmp_path)))
    session = _list_session()
    session.host = "gitlab.example.test"
    binding = Mock(return_value=session)
    monkeypatch.setattr(CLI, "bind_gitlab_session", binding)
    gate = {
        "status": "BLOCKED" if denied else "PASS",
        "errors": [{"source": "target", "reason": "authorization"}] if denied else [],
        "identity": {
            "id": 17,
            "username": "operator",
            "web_url": "https://gitlab.example.test/operator",
        },
        "target": {
            "kind": "project",
            "id": 42,
            "full_path": "unit/repo",
            "web_url": "https://gitlab.example.test/unit/repo",
        },
        "observed_capability": ["identity_read", "target_read"],
    }
    access = Mock(return_value=gate)
    monkeypatch.setattr(CLI, "check_gitlab_operation_access", access)
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = 200
    response.length = 2
    response.read.side_effect = [b"[]", b""]
    headers = {"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""}
    response.getheader.side_effect = ({} if stripped else headers).get
    monkeypatch.setattr(JOBS.JobTransport, "_connection", Mock(return_value=connection))
    reads = Mock(wraps=JOBS.JobTransport.get_json)
    monkeypatch.setattr(
        JOBS.JobTransport, "get_json", lambda client, *args: reads(client, *args)
    )
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    args = SCRIPT.build_parser().parse_args(
        [
            "list",
            "--project",
            "unit/repo",
            "--job-range",
            "1:1",
            "--download",
            "traces",
            "--json",
        ]
    )
    assert CLI.execute_gitlab_job(args) == (2 if denied or stripped else 0)
    output = capsys.readouterr().out
    data = json.loads(output)
    assert "selected-token" not in output
    assert binding.call_args.kwargs["target_reference"] == "unit/repo"
    assert binding.call_args.kwargs["target_kind"] == "project"
    client = access.call_args.kwargs["api_client"]
    access.assert_called_once_with(session, api_client=client)
    assert isinstance(client, JOBS.JobTransport) and client.stopped
    assert data["access"] == {
        key: value for key, value in gate.items() if key != "errors"
    }
    assert data["tested_revision"] == "b" * 40
    assert data["execution_host"] == session.execution_host
    assert data["target_source"] == session.target_source
    assert data["operation"] == "list" and data["truncated"] is stripped
    assert data["status"] == ("BLOCKED" if stripped else gate["status"])
    if denied:
        reads.assert_not_called()
        assert "collection" not in data and not list(tmp_path.glob("gitlab-jobs-*"))
        return
    reads.assert_called_once_with(
        client, session, "projects/42/jobs?per_page=100&page=1"
    )
    manifest = Path(data["collection"]["manifest"])
    assert manifest.is_file() and manifest.parent.parent == tmp_path.resolve()
    if stripped:
        assert data["errors"] == [
            {"source": "jobs", "reason": "job_page_headers_invalid"}
        ]
        assert data["collection"]["enumerated"] is False
        assert data["collection"]["continuation"]
        return
    assert data["collection"] == {
        "manifest": str(manifest),
        "jobs": 0,
        "files": 0,
        "bytes": 0,
        "unavailable": 0,
        "enumerated": True,
        "continuation": None,
    }
    schema = (
        Path(__file__).parents[2]
        / "ci-skills/schemas/results/gitlab-job-list.schema.json"
    )
    Draft202012Validator(json.loads(schema.read_bytes())).validate(data)


def test_job_collection_human_output_keeps_preview_and_recovery_separate() -> None:
    """Keep the manifest totals distinct from the preview and surface recovery advice."""
    data = {
        "kind": "gitlab_job",
        "operation": "list",
        "status": "PARTIAL",
        "target": "unit/repo",
        "records": [
            {
                "id": 17,
                "name": "build",
                "stage": "test",
                "status": "pending",
                "ref": "main",
                "failure_reason": "waiting",
                "stuck": True,
            }
        ],
        "truncated": True,
    }
    preview = (
        "gitlab_job: PARTIAL\nTarget: unit/repo\nRecords: 1\n"
        "  id=17  name=build  stage=test  status=pending  ref=main\n"
        "    failure_reason=waiting\n    stuck=true\nTruncated: true\n"
    )
    assert REPORT.human(data) == preview
    collection = {
        "manifest": "run/manifest.csv",
        "jobs": 51,
        "files": 70,
        "bytes": 901,
        "unavailable": 2,
        "continuation": "Retry unavailable jobs.",
    }
    data["collection"] = collection
    totals = (
        "Manifest: run/manifest.csv\nJobs: 51  Files: 70  Bytes: 901  Unavailable: 2\n"
    )
    assert REPORT.human(data) == preview + totals + "Retry unavailable jobs.\n"
    collection["continuation"] = None
    assert REPORT.human(data) == preview + totals


def test_resolve_job_binding_keeps_profile_and_reports_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forward the caller's profile and reject incomplete binding resolutions.

    :param tmp_path: Root of the fake binding.
    :param monkeypatch: Observe the selector requested from the shared resolver.
    """
    from unittest.mock import Mock

    gitlab = Mock()
    gitlab.selection_source.return_value = "profile"
    resolved = SimpleNamespace(
        gitlab=gitlab,
        source_file=tmp_path / "sub" / ".." / "settings.toml",
        source_kind="binding",
        target_reference="profile.toml",
    )
    resolve = Mock(return_value=resolved)
    monkeypatch.setattr(CLI, "resolve_project_target", resolve)
    selection = object()
    target, source = CLI.resolve_gitlab_target(
        "path", "bind", dry_run=True, gitlab_selection=selection
    )
    resolve.assert_called_once_with(
        "path",
        "bind",
        dry_run=True,
        required_surfaces=("gitlab",),
        gitlab_selection=selection,
    )
    assert (
        target.gitlab is gitlab
        and target.source_file == (tmp_path / "settings.toml").resolve()
    )
    assert source == "argv:--binding -> profile.toml"
    resolve.reset_mock()
    assert (
        CLI.resolve_gitlab_target(None, None)[1]
        == f"env:{CLI.BINDING_ENV} -> profile.toml"
    )
    resolve.assert_called_once_with(
        None, None, dry_run=False, required_surfaces=("gitlab",), gitlab_selection=None
    )
    resolved.source_kind = None
    assert CLI.resolve_gitlab_target(None, None)[1] == "profile"
    gitlab.selection_source.assert_called_once_with("target")
    for resolved.gitlab, resolved.source_file in ((gitlab, None), (None, tmp_path)):
        with pytest.raises(TARGET.TargetError, match="^gitlab_target_unresolved$"):
            CLI.resolve_gitlab_target(None, None)


def test_setup_preserves_selection_and_failure_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagate the configured provider, permission result and exact setup failure.

    :param monkeypatch: Isolate target, credential and provider boundaries.
    """
    from unittest.mock import Mock

    target, session, selector, client = object(), _list_session(), object(), object()
    receipt = {"status": "BLOCKED"}
    resolve = Mock(return_value=(target, "binding"))
    select = Mock(return_value=("group", "team"))
    bind = Mock(return_value=session)
    check = Mock(return_value=receipt)
    monkeypatch.setattr(CLI, "resolve_gitlab_target", resolve)
    monkeypatch.setattr(CLI, "select_gitlab_reference", select)
    monkeypatch.setattr(CLI, "bind_gitlab_session", bind)
    monkeypatch.setattr(CLI, "check_gitlab_operation_access", check)
    options = {
        "project": None,
        "group": "team",
        "revision": "rev",
        "api_client": client,
        "gitlab_selection": selector,
    }
    actual, gate = CLI.setup_gitlab_operation("path", "binding", **options)
    assert actual is session and gate is receipt
    resolve.assert_called_once_with(
        "path", "binding", dry_run=False, gitlab_selection=selector
    )
    select.assert_called_once_with(target, project=None, group="team")
    bind.assert_called_once_with(
        target,
        target_kind="group",
        target_reference="team",
        target_source="binding",
        revision="rev",
    )
    check.assert_called_once_with(session, api_client=client)
    for step, stage in (
        (check, "access"),
        (bind, "credential"),
        (select, "target"),
        (resolve, "target"),
    ):
        error = RuntimeError("provider failed")
        step.side_effect = error
        with pytest.raises(RuntimeError) as caught:
            CLI.setup_gitlab_operation("path", "binding", **options)
        assert caught.value is error and vars(error)["gitlab_setup_source"] == stage


@pytest.mark.parametrize("action", ["get", "list"])
def test_job_cli_rejects_dry_writes_and_wrong_action(
    action: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Validate arguments before binding, including independent dry-run sinks.

    :param action: Single job or listing path.
    :param monkeypatch: Fail on target access or attempted output.
    :param capsys: Captured command result.
    """
    from unittest.mock import Mock

    parse = SCRIPT.build_parser().parse_args
    monkeypatch.setattr(
        CLI, "resolve_gitlab_target", Mock(side_effect=AssertionError("resolved"))
    )
    args = parse(
        [action, "--json"] + ([] if action == "get" else ["--job-url", JOB_URL])
    )
    assert CLI.execute_gitlab_job(args) == 2
    expected = (
        "--job-url is required for get" if action == "get" else "job_url_requires_get"
    )
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["kind"] == "gitlab_job"
    assert blocked["errors"] == [{"source": "arguments", "reason": expected}]
    if action == "get":
        missing = Mock(return_value=["--job-url", "--search"])
        monkeypatch.setattr(CLI, "missing_required_options", missing)
        assert CLI.execute_gitlab_job(args) == 2
        missing.assert_called_once_with("gitlab_job.py", args)
        assert json.loads(capsys.readouterr().out)["errors"] == [
            {"source": "arguments", "reason": "--job-url, --search is required for get"}
        ]
    failure = Mock(return_value=2)
    monkeypatch.setattr(CLI, "_failure", failure)
    for option in ("--log-file", "--output-dir"):
        args = parse([action, "--dry-run", option, "ignored"])
        assert CLI.execute_gitlab_job(args) == 2
        failure.assert_called_once_with(
            args, "gitlab_job", "arguments", "dry_run_cannot_write_output"
        )
        failure.reset_mock()


@pytest.mark.parametrize("action", ["get", "list"])
def test_dispatch_forwards_bound_identity_and_stage_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    """Bind reads to one context and preserve the source of a failing operation.

    :param monkeypatch: Replace I/O with mocks and control the elapsed timer.
    :param capsys: Inspect only standard output.
    :param action: Job command path under test.
    """
    from unittest.mock import Mock

    is_list = action == "list"
    args = SCRIPT.build_parser().parse_args(
        [action, "--json", "--search", "match"]
        + (["--project", "unit/repo"] if is_list else ["--job-url", JOB_URL])
    )
    args.revision = "b" * 40
    args.target = "config"
    args.binding = "binding"
    args.output_dir = "reports"
    session = _list_session()
    session.skill["revision"]["verified"] = False
    gitlab = SimpleNamespace(
        host="gitlab.example.test", url="https://gitlab.example.test"
    )
    target = SimpleNamespace(gitlab=gitlab)
    resolve = Mock(return_value=(target, "test"))
    bind = Mock(return_value=session)
    gate = {
        "status": "PASS",
        "identity": {"id": 9},
        "target": {"id": 42},
        "observed_capability": ["target_read"],
        "errors": [],
    }
    access = Mock(return_value=gate)
    record = {"id": 3, "name": "test"}
    collector = Mock(
        return_value=SimpleNamespace(
            records=[record],
            errors=[],
            collection=None,
            first_page_failed=False,
            truncated=True,
        )
        if is_list
        else {"status": "PASS"}
    )
    selection = object()
    profile = Mock(return_value=selection)
    project = Mock(return_value=("project", "unit/repo"))
    emit, log = Mock(return_value="result\n"), Mock()
    monkeypatch.setattr(
        CLI, "time", SimpleNamespace(monotonic=Mock(side_effect=[10.0, 12.5]))
    )
    monkeypatch.setattr(CLI.GitLabSelection, "from_args", profile)
    monkeypatch.setattr(CLI, "resolve_gitlab_target", resolve)
    monkeypatch.setattr(TARGET, "select_gitlab_reference", project)
    monkeypatch.setattr(CLI, "bind_gitlab_session", bind)
    monkeypatch.setattr(CLI, "check_gitlab_operation_access", access)
    monkeypatch.setattr(CLI, "emit", emit)
    monkeypatch.setattr(CLI, "log_event", log)
    monkeypatch.setattr(
        JOBS if is_list else COLLECT,
        "list_jobs" if is_list else "collect_gitlab_job",
        collector,
    )
    assert CLI.execute_gitlab_job(args) == 0
    assert capsys.readouterr().out == "result\n"
    profile.assert_called_once_with(args)
    resolve.assert_called_once_with(
        "config", "binding", dry_run=False, gitlab_selection=selection
    )
    bind.assert_called_once_with(
        target,
        target_kind="project",
        target_reference="unit/repo",
        target_source="test;argv:--project" if is_list else "test;argv:--job-url",
        revision=args.revision,
    )
    access.assert_called_once_with(session)
    data = emit.call_args.args[0]
    emit.assert_called_once_with(data, "json", "reports")
    log.assert_called_once_with(args, "gitlab_job", "result", "PASS", elapsed=2.5)
    assert (
        data["execution_host"] == session.execution_host
        and data["target_source"] == session.target_source
    )
    assert data["skill"] == session.skill and data["skill"] is not session.skill
    if is_list:
        project.assert_called_once_with(target, project="unit/repo")
        collector.assert_called_once_with(session, 42, JOBS.JobQuery.from_args(args))
        assert data["records"] == [record] and data["records"][0] is not record
        assert data["truncated"] is True and data["tested_revision"] is None
    else:
        collector.assert_called_once_with(target, args, credential=session.environment)
        assert collector.call_args.kwargs["credential"] is not session.environment
        assert data["tested_revision"] == args.revision and data["access"] == gate
    monkeypatch.setattr(CLI, "time", SimpleNamespace(monotonic=lambda: 0.0))
    failure = Mock(return_value=2)
    monkeypatch.setattr(CLI, "_failure", failure)
    for step, stage in (
        (collector, "list_jobs" if is_list else "collect_gitlab_job"),
        (access, "access"),
        (bind, "credential"),
        (resolve, "target"),
    ):
        for error, reason in (
            (OSError("offline"), "offline"),
            (ArithmeticError("private"), "unexpected_runtime_failure"),
        ):
            step.side_effect = error
            assert CLI.execute_gitlab_job(args) == 2
            failure.assert_called_once_with(args, "gitlab_job", stage, reason)
            failure.reset_mock()


def test_job_describe_and_list_selection_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Describe without access and distinguish argument failures from target failures.

    :param monkeypatch: Substitute only the caller's selection.
    :param capsys: Capture machine-readable errors.
    """
    from unittest.mock import Mock

    parse = SCRIPT.build_parser().parse_args
    resolve = Mock(return_value=(object(), "test"))
    monkeypatch.setattr(CLI, "resolve_gitlab_target", resolve)
    assert CLI.execute_gitlab_job(parse(["--describe"])) == 0
    assert (
        capsys.readouterr().out
        == json.dumps(CLI.describe("gitlab_job.py"), indent=2) + "\n"
    )
    assert CLI.execute_gitlab_job(parse(["list", "--job-range", "9:3", "--json"])) == 2
    assert json.loads(capsys.readouterr().out)["errors"] == [
        {"source": "arguments", "reason": "job_range_reversed"}
    ]
    resolve.assert_not_called()
    monkeypatch.setattr(
        TARGET, "select_gitlab_reference", Mock(return_value=("group", "team"))
    )
    assert CLI.execute_gitlab_job(parse(["list", "--json"])) == 2
    assert json.loads(capsys.readouterr().out)["errors"] == [
        {"source": "target", "reason": "gitlab_project_required_for_job_list"}
    ]
