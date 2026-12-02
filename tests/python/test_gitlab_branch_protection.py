"""Unit and contract tests for GitLab branch protection read, protect, and unprotect.

Why this suite exists:
    Verifies every branch-protection verb (``get``, ``list``, ``protect``,
    ``unprotect``) against the approved JSON result schema, offline discovery
    rules, live-plan confirmation digest binding, idempotent ``NO_OP`` handling,
    complex-rule protection, rollback restoration on replace failure, and
    independent post-write ``GET`` read-back.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Final, Optional

import pytest
from conftest import import_script_module
from lib.python.core.json_types import JSONObject, JSONValue
from lib.python.core.project_binding import TARGET_ENV
from test_gitlab_actions import FakeAPI

SCHEMA = import_script_module("lib.python.core.schema")
API = import_script_module("lib.python.core.gitlab.gitlab_api")
ACTIONS = import_script_module("lib.python.core.gitlab.gitlab_actions")
GITLAB_ACTION = import_script_module("lib.python.core.gitlab.gitlab_action")
BP = import_script_module("lib.python.core.gitlab.gitlab_branch_protection")
BP_COMMAND = import_script_module("gitlab_branch_protection")
STATUS = import_script_module("lib.python.sys.status")

RESULT_SCHEMA: Final[str] = "results/gitlab-branch-protection.schema.json"
GITLAB_HOST: Final[str] = "gitlab.example.test"
GITLAB_ORIGIN: Final[str] = f"https://{GITLAB_HOST}"
PROJECT_PATH: Final[str] = "team/repo"
PROJECT_ID: Final[int] = 42
DEFAULT_BRANCH: Final[str] = "main"


@pytest.fixture(autouse=True)
def isolated_create_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep shared local create guards isolated inside the pytest tmp directory.

    :param monkeypatch: Fixture replacing the lock root resolver.
    :param tmp_path: Unique temporary directory owned by this test.
    """
    monkeypatch.setattr(API, "_lock_root", lambda: tmp_path / "locks")


def _native_rule(
    branch: str = DEFAULT_BRANCH,
    *,
    push_level: int = 40,
    merge_level: int = 40,
    allow_force_push: bool = False,
    rule_id: int = 7,
    unprotect_levels: Optional[Sequence[JSONObject]] = None,
    code_owner: Optional[bool] = False,
    extra_push_entries: Sequence[JSONObject] = (),
) -> JSONObject:
    """Build a realistic native GitLab protected-branch REST API payload.

    :param branch: Exact branch name or wildcard pattern.
    :param push_level: GitLab numeric push access level.
    :param merge_level: GitLab numeric merge access level.
    :param allow_force_push: Whether force push is allowed on the rule.
    :param rule_id: Native numeric protected-branch ID.
    :param unprotect_levels: Optional native ``unprotect_access_levels`` array.
    :param code_owner: Optional ``code_owner_approval_required`` boolean.
    :param extra_push_entries: Additional push entries for complex-rule tests.
    :returns: Native JSON object matching GitLab's protected-branches endpoint.
    """
    rule: dict[str, JSONValue] = {
        "id": rule_id,
        "name": branch,
        "push_access_levels": [
            {
                "id": 101,
                "access_level": push_level,
                "access_level_description": "Maintainers",
                "user_id": None,
                "group_id": None,
                "deploy_key_id": None,
            },
            *extra_push_entries,
        ],
        "merge_access_levels": [
            {
                "id": 102,
                "access_level": merge_level,
                "access_level_description": "Maintainers",
                "user_id": None,
                "group_id": None,
            }
        ],
        "allow_force_push": allow_force_push,
        "code_owner_approval_required": code_owner,
    }
    if unprotect_levels is not None:
        rule["unprotect_access_levels"] = list(unprotect_levels)
    return rule


def _write_target(tmp_path: Path) -> Path:
    """Write a minimal GitLab target TOML and private token file for CLI tests.

    :param tmp_path: Temporary directory for target and token files.
    :returns: Path to the created target TOML file.
    """
    token = tmp_path / "gitlab.token"
    token.write_text("glpat-test-token\n", encoding="utf-8")
    token.chmod(0o600)
    target = tmp_path / "target.toml"
    target.write_text(
        "[gitlab]\n"
        f'url = "{GITLAB_ORIGIN}"\n'
        f'project = "{PROJECT_PATH}"\n'
        f'token_file = "{token}"\n',
        encoding="utf-8",
    )
    return target


def _patch_live_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    api: FakeAPI,
) -> Path:
    """Bind ``GitLabWorkflow`` to ``FakeAPI`` and a deterministic access check.

    :param monkeypatch: Fixture patching session binding and transport.
    :param tmp_path: Temporary directory for target configuration.
    :param api: Fake GitLab API client recording requests and returning responses.
    :returns: Path to the written target TOML file.
    """
    target_path = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target_path))

    class _FakeSession:
        origin = GITLAB_ORIGIN
        host = GITLAB_HOST
        target_reference = PROJECT_PATH
        credential_source = "file:gitlab.token"
        credential_digest = "a" * 64
        skill: Mapping[str, JSONValue] = {
            "algorithm": "sha256-tree-v1",
            "digest": "b" * 64,
            "functional_digest": "c" * 64,
            "file_count": 10,
            "revision": {"value": "d" * 40, "source": "git", "verified": True},
            "consuming_project": {"commit": None, "source": None},
        }

    def _fake_bind(*_args: object, **_kwargs: object) -> _FakeSession:
        return _FakeSession()

    def _fake_access(*_args: object, **_kwargs: object) -> JSONObject:
        return {
            "status": STATUS.PASS,
            "identity": {
                "username": "ci-bot",
                "id": 9,
                "web_url": f"{GITLAB_ORIGIN}/ci-bot",
            },
            "target": {
                "kind": "project",
                "id": PROJECT_ID,
                "full_path": PROJECT_PATH,
                "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}",
            },
        }

    monkeypatch.setattr(GITLAB_ACTION, "bind_gitlab_session", _fake_bind)
    monkeypatch.setattr(GITLAB_ACTION, "check_gitlab_operation_access", _fake_access)
    monkeypatch.setattr(GITLAB_ACTION, "GlabAPIClient", lambda *_a, **_kw: api)
    return target_path


def _run_cli(
    capsys: pytest.CaptureFixture[str], argv: Sequence[str]
) -> tuple[int, JSONObject]:
    """Execute ``gitlab_branch_protection.main`` and decode its JSON stdout.

    :param capsys: Pytest stdout/stderr capture fixture.
    :param argv: CLI arguments to pass to ``main``.
    :returns: Tuple of ``(exit_code, decoded_json_envelope)``.
    """
    code = BP_COMMAND.main(list(argv))
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def test_describe_and_help_are_offline(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify ``--describe`` and ``--help`` work without network or target files.

    :param capsys: Pytest output capture fixture.
    """
    code, payload = _run_cli(capsys, ["--describe", "--json"])
    assert code == 0
    assert payload["command"] == "gitlab_branch_protection.py"
    assert set(payload["subcommands"]) == {"get", "list", "protect", "unprotect"}
    assert "glab" in payload["required_tools"]

    with pytest.raises(SystemExit) as exc:
        BP_COMMAND.build_parser().parse_args(["--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "protect" in help_text
    assert "--push-access-level" in help_text


@pytest.mark.parametrize(
    ("argv", "expected_reason"),
    [
        (
            ["get", "--branch", "main", "--apply"],
            "read_operation_rejects_apply_options",
        ),
        (
            ["list", "--live-plan"],
            "read_operation_rejects_apply_options",
        ),
        (["list", "--branch", "main", "--dry-run"], "list_rejects_branch"),
        (
            ["get", "--branch", "main", "--allow-force-push", "false", "--dry-run"],
            "get_rejects_protect_options",
        ),
        (
            [
                "unprotect",
                "--branch",
                "main",
                "--push-access-level",
                "admin",
                "--dry-run",
            ],
            "unprotect_rejects_protect_options",
        ),
        (["get", "--dry-run"], "branch_required"),
        (["protect", "--dry-run"], "branch_required"),
        (
            ["protect", "--branch", "main", "--apply"],
            "confirm_plan_mismatch_rerun_live_plan",
        ),
    ],
)
def test_invalid_inputs_fail_closed_with_schema_valid_blocked_report(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: Sequence[str],
    expected_reason: str,
) -> None:
    """Reject invalid verb/flag combinations with canonical BLOCKED JSON.

    :param monkeypatch: Fixture pointing target env at a test TOML.
    :param tmp_path: Temporary directory for target TOML.
    :param capsys: Pytest output capture fixture.
    :param argv: Invalid CLI invocation.
    :param expected_reason: Expected machine-readable error token.
    """
    target_path = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target_path))
    code, report = _run_cli(capsys, [*argv, "--json"])
    assert code == 2
    assert report["status"] == STATUS.BLOCKED
    SCHEMA.validate_specification(report, RESULT_SCHEMA)
    assert any(expected_reason in err["reason"] for err in report["errors"])


def test_offline_dry_run_protect_defaults_to_maintainer_no_force_push(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Confirm offline ``protect --dry-run`` reports non-confirmable plan cleanly.

    :param monkeypatch: Fixture setting target TOML environment variable.
    :param tmp_path: Temporary directory for target TOML.
    :param capsys: Pytest output capture fixture.
    """
    target_path = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target_path))
    code, report = _run_cli(
        capsys, ["protect", "--branch", "main", "--dry-run", "--json"]
    )
    assert code == 0
    assert report["status"] == STATUS.DRY_RUN
    assert report["mutated"] is False
    assert report["plan"]["confirmation_ready"] is False
    assert report["plan"]["fields"] == [
        "allow_force_push",
        "merge_access_level",
        "name",
        "push_access_level",
    ]
    SCHEMA.validate_specification(report, RESULT_SCHEMA)


def test_get_protected_and_unprotected_branch_and_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Read protected, unprotected (404), and listed rules with URL-encoded branch.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    slash_branch = "release/1.0"
    rule = _native_rule(
        slash_branch, push_level=40, merge_level=40, allow_force_push=False
    )
    second_rule = _native_rule(
        DEFAULT_BRANCH,
        push_level=40,
        merge_level=40,
        allow_force_push=False,
        rule_id=8,
    )
    api = FakeAPI(
        {
            (
                "GET",
                f"projects/{PROJECT_ID}/protected_branches/release%2F1.0",
            ): [deepcopy(rule)],
            ("GET", f"projects/{PROJECT_ID}/protected_branches/unprotected"): [
                API.GitLabAPIError("provider_404")
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/protected_branches?per_page=100&page=1",
            ): [[deepcopy(rule), deepcopy(second_rule)]],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api)

    code, report = _run_cli(capsys, ["get", "--branch", slash_branch, "--json"])
    assert code == 0
    assert report["status"] == STATUS.PASS
    assert report["mutated"] is False
    assert report["readback"]["protected"] is True
    assert report["readback"]["rule"]["name"] == slash_branch
    assert report["readback"]["rule"]["allow_force_push"] is False
    SCHEMA.validate_specification(report, RESULT_SCHEMA)

    code, absent = _run_cli(capsys, ["get", "--branch", "unprotected", "--json"])
    assert code == 0
    assert absent["status"] == STATUS.PASS
    assert absent["readback"]["protected"] is False
    assert absent["readback"]["rule"] is None
    assert absent["records"] == []
    SCHEMA.validate_specification(absent, RESULT_SCHEMA)

    code, listed = _run_cli(capsys, ["list", "--json"])
    assert code == 0
    assert listed["status"] == STATUS.PASS
    assert listed["readback"]["count"] == 2
    assert listed["summary"]["record_count"] == 2
    assert [item["name"] for item in listed["records"]] == [
        slash_branch,
        DEFAULT_BRANCH,
    ]
    SCHEMA.validate_specification(listed, RESULT_SCHEMA)


def test_protect_live_plan_apply_noop_and_unprotect_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise full live-plan -> protect APPLIED -> NO_OP -> unprotect APPLIED -> NO_OP.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    rule = _native_rule(
        DEFAULT_BRANCH, push_level=40, merge_level=40, allow_force_push=False
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    post_ep = f"projects/{PROJECT_ID}/protected_branches"
    api = FakeAPI(
        {
            ("GET", get_ep): [
                # 1. live-plan snapshot (absent)
                API.GitLabAPIError("provider_404"),
                # 2. apply snapshot (absent)
                API.GitLabAPIError("provider_404"),
                # 3. apply pre-create before read (absent)
                API.GitLabAPIError("provider_404"),
                # 4. post-create independent GET read-back (present)
                deepcopy(rule),
                # 5. repeat live-plan snapshot (present, matching)
                deepcopy(rule),
                # 6. repeat apply snapshot (present, matching)
                deepcopy(rule),
                # 7. repeat apply before read -> NO_OP
                deepcopy(rule),
                # 8. unprotect live-plan snapshot (present)
                deepcopy(rule),
                # 9. unprotect apply snapshot (present)
                deepcopy(rule),
                # 10. unprotect before read (present)
                deepcopy(rule),
                # 11. unprotect independent GET read-back (404)
                API.GitLabAPIError("provider_404"),
                # 12. repeat unprotect live-plan snapshot (absent)
                API.GitLabAPIError("provider_404"),
                # 13. repeat unprotect apply snapshot (absent)
                API.GitLabAPIError("provider_404"),
                # 14. repeat unprotect before read -> NO_OP
                API.GitLabAPIError("provider_404"),
            ],
            ("POST", post_ep): [deepcopy(rule)],
            ("DELETE", get_ep): [{}],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api)

    base_args = [
        "protect",
        "--branch",
        DEFAULT_BRANCH,
        "--push-access-level",
        "maintainer",
        "--merge-access-level",
        "maintainer",
        "--allow-force-push",
        "false",
        "--json",
    ]
    code, planned = _run_cli(capsys, [*base_args, "--live-plan"])
    assert code == 0
    assert planned["status"] == STATUS.PLANNED
    assert planned["plan"]["confirmation_ready"] is True
    assert planned["readback"]["branch_protection"]["before"] is None
    SCHEMA.validate_specification(planned, RESULT_SCHEMA)

    code, applied = _run_cli(
        capsys,
        [*base_args, "--apply", "--confirm-plan", planned["plan_digest"]],
    )
    assert code == 0
    assert applied["status"] == STATUS.PASS
    assert applied["result_action"] == STATUS.APPLIED
    assert applied["mutated"] is True
    assert applied["readback"]["observed"]["allow_force_push"] is False
    SCHEMA.validate_specification(applied, RESULT_SCHEMA)

    # Repeat protect -> NO_OP without issuing a second POST
    code, plan2 = _run_cli(capsys, [*base_args, "--live-plan"])
    assert code == 0
    code, noop = _run_cli(
        capsys, [*base_args, "--apply", "--confirm-plan", plan2["plan_digest"]]
    )
    assert code == 0
    assert noop["status"] == STATUS.PASS
    assert noop["result_action"] == STATUS.NO_OP
    assert noop["mutated"] is False
    SCHEMA.validate_specification(noop, RESULT_SCHEMA)

    # Unprotect -> APPLIED + independent 404 read-back
    unprotect_args = ["unprotect", "--branch", DEFAULT_BRANCH, "--json"]
    code, uplan = _run_cli(capsys, [*unprotect_args, "--live-plan"])
    assert code == 0
    assert uplan["status"] == STATUS.PLANNED
    SCHEMA.validate_specification(uplan, RESULT_SCHEMA)

    code, uapplied = _run_cli(
        capsys, [*unprotect_args, "--apply", "--confirm-plan", uplan["plan_digest"]]
    )
    assert code == 0
    assert uapplied["status"] == STATUS.PASS
    assert uapplied["result_action"] == STATUS.APPLIED
    assert uapplied["readback"]["protected"] is False
    assert uapplied["readback"]["observed"] is None
    SCHEMA.validate_specification(uapplied, RESULT_SCHEMA)

    # Repeat unprotect -> NO_OP
    code, uplan2 = _run_cli(capsys, [*unprotect_args, "--live-plan"])
    assert code == 0
    code, unoop = _run_cli(
        capsys, [*unprotect_args, "--apply", "--confirm-plan", uplan2["plan_digest"]]
    )
    assert code == 0
    assert unoop["status"] == STATUS.PASS
    assert unoop["result_action"] == STATUS.NO_OP
    assert unoop["mutated"] is False
    SCHEMA.validate_specification(unoop, RESULT_SCHEMA)


def test_protect_replaces_different_simple_rule_and_rolls_back_on_post_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Replace a differing simple rule cleanly, and restore prior rule on POST failure.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    before_rule = _native_rule(
        DEFAULT_BRANCH, push_level=30, merge_level=40, allow_force_push=True
    )
    after_rule = _native_rule(
        DEFAULT_BRANCH, push_level=40, merge_level=40, allow_force_push=False
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    post_ep = f"projects/{PROJECT_ID}/protected_branches"

    # Case 1: successful replacement DELETE -> POST -> GET
    api_ok = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(before_rule),
                deepcopy(before_rule),
                deepcopy(before_rule),
                deepcopy(after_rule),
            ],
            ("DELETE", get_ep): [{}],
            ("POST", post_ep): [deepcopy(after_rule)],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_ok)
    args = [
        "protect",
        "--branch",
        DEFAULT_BRANCH,
        "--push-access-level",
        "maintainer",
        "--merge-access-level",
        "maintainer",
        "--allow-force-push",
        "false",
        "--json",
    ]
    code, planned = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, replaced = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned["plan_digest"]]
    )
    assert code == 0
    assert replaced["status"] == STATUS.PASS
    assert replaced["result_action"] == STATUS.APPLIED
    assert replaced["readback"]["observed"]["allow_force_push"] is False
    SCHEMA.validate_specification(replaced, RESULT_SCHEMA)

    # Case 2: POST fails with 422 -> rollback restores before_rule and reports PARTIAL
    api_fail = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(before_rule),
                deepcopy(before_rule),
                deepcopy(before_rule),
                deepcopy(before_rule),
            ],
            ("DELETE", get_ep): [{}],
            ("POST", post_ep): [
                API.GitLabAPIError("provider_422"),
                deepcopy(before_rule),
            ],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_fail)
    code, planned2 = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, partial = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned2["plan_digest"]]
    )
    assert code == 2
    assert partial["status"] == STATUS.PARTIAL
    assert partial["cleanup"]["status"] == STATUS.PASS
    assert partial["cleanup"]["restored"] is True
    assert partial["readback"]["observed"]["allow_force_push"] is True
    SCHEMA.validate_specification(partial, RESULT_SCHEMA)


def test_protect_refuses_to_overwrite_complex_user_or_group_rules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fail closed before DELETE when existing rule contains user/group/deploy-key entries.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    complex_rule = _native_rule(
        DEFAULT_BRANCH,
        push_level=30,
        merge_level=40,
        allow_force_push=True,
        extra_push_entries=(
            {
                "id": 202,
                "access_level": None,
                "access_level_description": "Release bot",
                "user_id": 77,
                "group_id": None,
                "deploy_key_id": None,
            },
        ),
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    api = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(complex_rule),
                deepcopy(complex_rule),
                deepcopy(complex_rule),
            ]
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api)
    args = [
        "protect",
        "--branch",
        DEFAULT_BRANCH,
        "--push-access-level",
        "maintainer",
        "--merge-access-level",
        "maintainer",
        "--allow-force-push",
        "false",
        "--json",
    ]
    code, planned = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, blocked = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned["plan_digest"]]
    )
    assert code == 2
    assert blocked["status"] == STATUS.BLOCKED
    assert any(
        "branch_protection_complex_rules_present" in err["reason"]
        for err in blocked["errors"]
    )
    # Verify zero mutating API calls were issued
    assert all(method == "GET" for method, _ep, _body in api.calls)
    SCHEMA.validate_specification(blocked, RESULT_SCHEMA)


def test_wrong_confirm_plan_digest_is_rejected_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject a mismatched confirmation digest before any provider write.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    api = FakeAPI({("GET", get_ep): [API.GitLabAPIError("provider_404")]})
    _patch_live_cli(monkeypatch, tmp_path, api)
    code, blocked = _run_cli(
        capsys,
        [
            "protect",
            "--branch",
            DEFAULT_BRANCH,
            "--apply",
            "--confirm-plan",
            "0" * 64,
            "--json",
        ],
    )
    assert code == 2
    assert blocked["status"] == STATUS.BLOCKED
    assert all(method == "GET" for method, _ep, _body in api.calls)
    SCHEMA.validate_specification(blocked, RESULT_SCHEMA)


def test_output_format_yaml_and_parse_helpers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Confirm YAML rendering and unit-level role/boolean validation helpers.

    :param monkeypatch: Fixture setting target TOML environment variable.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    assert BP.parse_access_level("no-one", "push") == BP.GitLabAccessLevel.NO_ONE
    assert BP.parse_access_level("developer", "push") == BP.GitLabAccessLevel.DEVELOPER
    assert (
        BP.parse_access_level("maintainer", "push") == BP.GitLabAccessLevel.MAINTAINER
    )
    assert BP.parse_access_level("admin", "push") == BP.GitLabAccessLevel.ADMIN
    assert BP.parse_bool_flag("true", "force") is True
    assert BP.parse_bool_flag("false", "force") is False
    with pytest.raises(ACTIONS.ActionError):
        BP.parse_access_level("owner", "push")
    with pytest.raises(ACTIONS.ActionError):
        BP.parse_bool_flag("yes", "force")

    target_path = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target_path))
    code = BP_COMMAND.main(["protect", "--branch", "main", "--dry-run", "--yaml"])
    assert code == 0
    rendered = capsys.readouterr().out
    assert "kind: gitlab_branch_protection" in rendered
    assert "status: DRY_RUN" in rendered


def test_default_dry_run_without_flag_makes_zero_api_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Protect and unprotect default to DRY_RUN with zero network calls when --dry-run is omitted.

    :param monkeypatch: Fixture setting target TOML environment variable.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    target_path = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target_path))
    for argv in (
        ["protect", "--branch", DEFAULT_BRANCH, "--json"],
        ["unprotect", "--branch", DEFAULT_BRANCH, "--json"],
    ):
        code, report = _run_cli(capsys, argv)
        assert code == 0
        assert report["status"] == STATUS.DRY_RUN
        assert report["phase"] == "OFFLINE_PLAN"
        assert report["mutated"] is False
        assert report["plan"]["confirmation_ready"] is False
        SCHEMA.validate_specification(report, RESULT_SCHEMA)


def test_stale_live_plan_digest_rejected_when_before_state_drifts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject a real captured live-plan digest if live before-state changed before --apply.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    drifted_rule = _native_rule(
        DEFAULT_BRANCH, push_level=30, merge_level=40, allow_force_push=True
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    api = FakeAPI(
        {
            ("GET", get_ep): [
                API.GitLabAPIError("provider_404"),
                deepcopy(drifted_rule),
            ]
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api)
    args = ["protect", "--branch", DEFAULT_BRANCH, "--json"]
    code, planned = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0

    code, blocked = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned["plan_digest"]]
    )
    assert code == 2
    assert blocked["status"] == STATUS.BLOCKED
    assert blocked["mutated"] is False
    assert all(method == "GET" for method, _, _ in api.calls)
    SCHEMA.validate_specification(blocked, RESULT_SCHEMA)


def test_post_write_readback_mismatch_returns_partial_for_protect_and_unprotect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Return PARTIAL (exit 2) when post-write GET contradicts protect or unprotect.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    mismatched_rule = _native_rule(
        DEFAULT_BRANCH, push_level=40, merge_level=40, allow_force_push=True
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    post_ep = f"projects/{PROJECT_ID}/protected_branches"
    api_protect = FakeAPI(
        {
            ("GET", get_ep): [
                API.GitLabAPIError("provider_404"),
                API.GitLabAPIError("provider_404"),
                API.GitLabAPIError("provider_404"),
                deepcopy(mismatched_rule),
            ],
            ("POST", post_ep): [deepcopy(mismatched_rule)],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_protect)
    args = [
        "protect",
        "--branch",
        DEFAULT_BRANCH,
        "--allow-force-push",
        "false",
        "--json",
    ]
    code, planned = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, partial = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned["plan_digest"]]
    )
    assert code == 2
    assert partial["status"] == STATUS.PARTIAL
    assert partial["readback"]["verified"] is False
    SCHEMA.validate_specification(partial, RESULT_SCHEMA)

    # Pending CreateGuard marker left by the unverified write blocks a follow-up unprotect on same branch
    existing_same = _native_rule(DEFAULT_BRANCH)
    api_guarded = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(existing_same),
                deepcopy(existing_same),
                deepcopy(existing_same),
            ]
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_guarded)
    same_u_args = ["unprotect", "--branch", DEFAULT_BRANCH, "--json"]
    code, same_u_plan = _run_cli(capsys, [*same_u_args, "--live-plan"])
    assert code == 0
    code, guard_blocked = _run_cli(
        capsys, [*same_u_args, "--apply", "--confirm-plan", same_u_plan["plan_digest"]]
    )
    assert code == 2
    assert guard_blocked["status"] == STATUS.BLOCKED
    assert all(method == "GET" for method, _, _ in api_guarded.calls)

    # Unprotect on a clean branch whose read-back still finds the branch protected -> PARTIAL
    other_branch = "unprotect-check"
    other_ep = f"projects/{PROJECT_ID}/protected_branches/{other_branch}"
    existing = _native_rule(other_branch)
    api_unprotect = FakeAPI(
        {
            ("GET", other_ep): [
                deepcopy(existing),
                deepcopy(existing),
                deepcopy(existing),
                deepcopy(existing),
            ],
            ("DELETE", other_ep): [{}],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_unprotect)
    u_args = ["unprotect", "--branch", other_branch, "--json"]
    code, u_plan = _run_cli(capsys, [*u_args, "--live-plan"])
    assert code == 0
    code, u_partial = _run_cli(
        capsys, [*u_args, "--apply", "--confirm-plan", u_plan["plan_digest"]]
    )
    assert code == 2
    assert u_partial["status"] == STATUS.PARTIAL
    assert u_partial["readback"]["verified"] is False
    SCHEMA.validate_specification(u_partial, RESULT_SCHEMA)


def test_replace_rolls_back_on_uncertain_5xx_and_reports_rollback_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Restore prior rule on 5xx POST + 404 GET, and report BLOCKED cleanup if restore fails.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    before_rule = _native_rule(
        DEFAULT_BRANCH, push_level=30, merge_level=40, allow_force_push=True
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    post_ep = f"projects/{PROJECT_ID}/protected_branches"
    args = [
        "protect",
        "--branch",
        DEFAULT_BRANCH,
        "--push-access-level",
        "maintainer",
        "--merge-access-level",
        "maintainer",
        "--allow-force-push",
        "false",
        "--json",
    ]

    # Case 1: POST raises uncertain provider_5xx -> GET confirms 404 -> rollback restores before_rule
    api_uncertain = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(before_rule),
                deepcopy(before_rule),
                deepcopy(before_rule),
                API.GitLabAPIError("provider_404"),
                deepcopy(before_rule),
            ],
            ("DELETE", get_ep): [{}],
            ("POST", post_ep): [
                API.GitLabAPIError("provider_5xx"),
                deepcopy(before_rule),
            ],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_uncertain)
    code, planned = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, partial = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned["plan_digest"]]
    )
    assert code == 2
    assert partial["status"] == STATUS.PARTIAL
    assert partial["cleanup"]["status"] == STATUS.PASS
    assert partial["cleanup"]["restored"] is True
    assert partial["readback"]["observed"]["allow_force_push"] is True
    SCHEMA.validate_specification(partial, RESULT_SCHEMA)

    # Case 2: POST raises 422 AND rollback POST also fails -> cleanup.status == BLOCKED
    api_double_fail = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(before_rule),
                deepcopy(before_rule),
                deepcopy(before_rule),
                API.GitLabAPIError("provider_404"),
            ],
            ("DELETE", get_ep): [{}],
            ("POST", post_ep): [
                API.GitLabAPIError("provider_422"),
                API.GitLabAPIError("provider_5xx"),
            ],
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api_double_fail)
    code, planned2 = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, failed_cleanup = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned2["plan_digest"]]
    )
    assert code == 2
    assert failed_cleanup["status"] == STATUS.PARTIAL
    assert failed_cleanup["cleanup"]["status"] == STATUS.BLOCKED
    assert failed_cleanup["cleanup"]["restored"] is False
    assert failed_cleanup["readback"]["protected"] is False
    SCHEMA.validate_specification(failed_cleanup, RESULT_SCHEMA)


def test_replace_refuses_silent_downgrade_of_code_owner_or_unprotect_level(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fail closed before DELETE when omitting code_owner or admin unprotect_access_level.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    strict_rule = _native_rule(
        DEFAULT_BRANCH,
        push_level=30,
        merge_level=40,
        allow_force_push=True,
        code_owner=True,
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    api = FakeAPI(
        {
            ("GET", get_ep): [
                deepcopy(strict_rule),
                deepcopy(strict_rule),
                deepcopy(strict_rule),
            ]
        }
    )
    _patch_live_cli(monkeypatch, tmp_path, api)
    args = [
        "protect",
        "--branch",
        DEFAULT_BRANCH,
        "--allow-force-push",
        "false",
        "--json",
    ]
    code, planned = _run_cli(capsys, [*args, "--live-plan"])
    assert code == 0
    code, blocked = _run_cli(
        capsys, [*args, "--apply", "--confirm-plan", planned["plan_digest"]]
    )
    assert code == 2
    assert blocked["status"] == STATUS.BLOCKED
    assert any(
        "branch_protection_replace_requires_explicit_policy" in err["reason"]
        for err in blocked["errors"]
    )
    assert all(method == "GET" for method, _, _ in api.calls)
    SCHEMA.validate_specification(blocked, RESULT_SCHEMA)


def test_terminal_auth_failure_blocks_without_writes_or_token_leak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Block on HTTP 403 without writing and never leak the private token in output.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    api = FakeAPI({("GET", get_ep): [API.GitLabAPIError("provider_403")]})
    _patch_live_cli(monkeypatch, tmp_path, api)
    code = BP_COMMAND.main(["get", "--branch", DEFAULT_BRANCH, "--json"])
    captured = capsys.readouterr()
    assert code == 2
    assert "glpat-test-token" not in captured.out
    assert "glpat-test-token" not in captured.err
    payload = json.loads(captured.out)
    assert payload["status"] == STATUS.BLOCKED
    assert all(method == "GET" for method, _, _ in api.calls)


def test_human_output_renders_branch_protection_policy_and_plan_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Render branch name, access levels, force-push, and plan digest in human mode.

    :param monkeypatch: Fixture binding ``FakeAPI``.
    :param tmp_path: Temporary directory for target config.
    :param capsys: Pytest output capture fixture.
    """
    rule = _native_rule(
        DEFAULT_BRANCH, push_level=40, merge_level=40, allow_force_push=False
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    api = FakeAPI({("GET", get_ep): [deepcopy(rule)]})
    _patch_live_cli(monkeypatch, tmp_path, api)
    code = BP_COMMAND.main(["get", "--branch", DEFAULT_BRANCH, "--human"])
    rendered = capsys.readouterr().out
    assert code == 0
    assert "Operation: get" in rendered
    assert "Protected: true" in rendered
    assert f"branch={DEFAULT_BRANCH}" in rendered
    assert "push=40" in rendered
    assert "merge=40" in rendered
    assert "allow_force_push=false" in rendered


def test_combo_callback_chaining_and_direct_apply(tmp_path: Path) -> None:
    """Verify ProtectBranch and ReadBranchProtection compose in WorkflowExecutor and apply().

    :param tmp_path: Temporary directory for isolated target configuration.
    """
    from lib.python.core.abstract.callbacks import Callbacks
    from lib.python.core.executor import WorkflowExecutor
    from lib.python.core.gitlab.callback import GitLabState
    from lib.python.core.gitlab.gitlab_session import GitLabService

    rule = _native_rule(
        DEFAULT_BRANCH, push_level=40, merge_level=40, allow_force_push=False
    )
    get_ep = f"projects/{PROJECT_ID}/protected_branches/{DEFAULT_BRANCH}"
    post_ep = f"projects/{PROJECT_ID}/protected_branches"
    api = FakeAPI(
        {
            ("GET", get_ep): [
                API.GitLabAPIError("provider_404"),
                deepcopy(rule),
                API.GitLabAPIError("provider_404"),
                deepcopy(rule),
                deepcopy(rule),
            ],
            ("POST", post_ep): [deepcopy(rule), deepcopy(rule)],
        }
    )

    class _Session:
        origin = GITLAB_ORIGIN
        host = GITLAB_HOST
        target_reference = PROJECT_PATH
        credential_source = "file:gitlab.token"
        credential_digest = "a" * 64
        skill: Mapping[str, JSONValue] = {"name": "ci-skills"}

    session = _Session()
    protect_plan = ACTIONS.ActionPlan(
        kind="gitlab_branch_protection",
        operation="protect",
        origin=session.origin,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file=str(tmp_path / "target.toml"),
        target_source="test",
        body={
            "name": DEFAULT_BRANCH,
            "push_access_level": 40,
            "merge_access_level": 40,
            "allow_force_push": False,
        },
        resource_id=DEFAULT_BRANCH,
        branch_protection_snapshot={
            "project_id": PROJECT_ID,
            "branch": DEFAULT_BRANCH,
            "before": None,
            "desired": {
                "name": DEFAULT_BRANCH,
                "push_access_level": 40,
                "merge_access_level": 40,
                "allow_force_push": False,
            },
        },
    )
    direct = BP.apply(api, session, protect_plan, PROJECT_ID)
    assert direct["action"] == STATUS.APPLIED
    assert direct["verified"] is True

    # Multi-callback WorkflowExecutor chain: ConfirmGitLabOperation -> ProtectBranch
    protect_args = BP_COMMAND.build_parser().parse_args(
        [
            "protect",
            "--branch",
            DEFAULT_BRANCH,
            "--apply",
            "--confirm-plan",
            protect_plan.digest,
        ]
    )
    protect_state = GitLabState(args=protect_args)
    protect_state.plan = protect_plan
    protect_state.access = {
        "status": STATUS.PASS,
        "target": {"kind": "project", "id": PROJECT_ID},
    }
    protect_state.gitlab = GitLabService(
        api=api,
        session=session,
        access=protect_state.access,
        target_id=PROJECT_ID,
    )
    WorkflowExecutor(
        protect_state,
        Callbacks(
            [
                GITLAB_ACTION.ConfirmGitLabOperation(action=protect_plan),
                BP.ProtectBranch(action=protect_plan),
            ]
        ),
    ).run()
    assert protect_state.operation_completed is True
    assert protect_state.operation_result["action"] == STATUS.APPLIED

    read_plan = ACTIONS.ActionPlan(
        kind="gitlab_branch_protection",
        operation="get",
        origin=session.origin,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file=str(tmp_path / "target.toml"),
        target_source="test",
        body={"name": DEFAULT_BRANCH},
        resource_id=DEFAULT_BRANCH,
    )
    state = GitLabState(
        args=BP_COMMAND.build_parser().parse_args(["get", "--branch", DEFAULT_BRANCH])
    )
    state.plan = read_plan
    state.gitlab = GitLabService(
        api=api,
        session=session,
        access={"status": STATUS.PASS, "target": {"kind": "project", "id": PROJECT_ID}},
        target_id=PROJECT_ID,
    )
    WorkflowExecutor(
        state, Callbacks([BP.ReadBranchProtection(action=read_plan)])
    ).run()
    assert state.operation_completed is True
    assert state.operation_result["readback"]["protected"] is True
