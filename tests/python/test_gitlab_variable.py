"""Unit and contract tests for GitLab project CI/CD variable get, list, and update.

Why this suite exists:
    Verifies every project-variable verb (``get``, ``list``, ``update``) against
    the approved JSON result schema, offline discovery rules, live-plan
    confirmation digest binding, masked-secret redaction invariants, idempotent
    ``NO_OP`` handling, attribute preservation on ``PUT``, ambiguous-scope
    refusal, and independent post-write ``GET`` read-back.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import random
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
LOGGING = import_script_module("lib.python.core.logging")
VAR = import_script_module("lib.python.core.gitlab.gitlab_variable")
VAR_OPTIONS = import_script_module("lib.python.core.gitlab.variable_options")
VAR_COMMAND = import_script_module("gitlab_variable")
STATUS = import_script_module("lib.python.sys.status")
EXECUTOR = import_script_module("lib.python.core.executor")
CALLBACKS = import_script_module("lib.python.core.abstract.callbacks")
CALLBACK_STATE = import_script_module("lib.python.core.gitlab.callback")
SESSION = import_script_module("lib.python.core.gitlab.gitlab_session")

RESULT_SCHEMA: Final[str] = VAR_OPTIONS.VARIABLE_RESULT_SCHEMA
VARIABLE_KIND: Final[str] = VAR_OPTIONS.VARIABLE_KIND
GITLAB_HOST: Final[str] = "gitlab.example.test"
GITLAB_ORIGIN: Final[str] = f"https://{GITLAB_HOST}"
PROJECT_PATH: Final[str] = "team/repo"
PROJECT_ID: Final[int] = 42
DEFAULT_KEY: Final[str] = "APP_CONFIG"
MASKED_KEY: Final[str] = "KUBECONFIG_B64"
OLD_SECRET: Final[str] = "OldMaskedSecretValue1234"
NEW_SECRET: Final[str] = "NewMaskedSecretValue5678"
STAR_QUERY: Final[str] = "filter%5Benvironment_scope%5D=%2A"


@pytest.fixture(autouse=True)
def isolated_create_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep shared local write guards isolated inside the pytest tmp directory.

    :param monkeypatch: Fixture replacing the lock root resolver.
    :param tmp_path: Unique temporary directory owned by this test.
    """
    monkeypatch.setattr(API, "_lock_root", lambda: tmp_path / "locks")


def _native_variable(
    key: str = DEFAULT_KEY,
    *,
    value: Optional[str] = "v1",
    variable_type: str = "env_var",
    protected: bool = False,
    masked: bool = False,
    raw: bool = False,
    hidden: bool = False,
    environment_scope: str = "*",
    description: Optional[str] = None,
) -> JSONObject:
    """Build a realistic native GitLab project CI/CD variable payload.

    :param key: Variable key name.
    :param value: Variable value (or ``None`` when ``hidden=True``).
    :param variable_type: ``env_var`` or ``file``.
    :param protected: Whether the variable is restricted to protected refs.
    :param masked: Whether GitLab masks the variable in job logs.
    :param raw: Whether GitLab disables variable expansion.
    :param hidden: Whether GitLab hides the variable even from API reads.
    :param environment_scope: GitLab environment scope selector.
    :param description: Optional variable description.
    :returns: Native JSON object matching GitLab's project variables endpoint.
    """
    payload: dict[str, JSONValue] = {
        "variable_type": variable_type,
        "key": key,
        "value": value,
        "protected": protected,
        "masked": masked,
        "hidden": hidden,
        "raw": raw,
        "environment_scope": environment_scope,
        "description": description,
    }
    return payload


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


def _access_payload() -> JSONObject:
    """Return a passing GitLab project access payload matching ``PROJECT_PATH``."""
    return {
        "status": STATUS.PASS,
        "identity": {
            "id": 9,
            "username": "ci-bot",
            "web_url": f"{GITLAB_ORIGIN}/ci-bot",
        },
        "target": {
            "kind": "project",
            "id": PROJECT_ID,
            "full_path": PROJECT_PATH,
            "web_url": f"{GITLAB_ORIGIN}/{PROJECT_PATH}",
        },
    }


def _patch_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    api: FakeAPI,
) -> Path:
    """Patch CLI target env, access check, and GlabAPIClient for live-path tests.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temporary directory for target and token files.
    :param api: Scripted fake GitLab API client.
    :returns: Target file path configured in ``TARGET_ENV``.
    """
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))
    monkeypatch.setattr(
        GITLAB_ACTION,
        "check_gitlab_operation_access",
        lambda session, api_client=None: _access_payload(),
    )
    monkeypatch.setattr(GITLAB_ACTION, "GlabAPIClient", lambda timeout=30: api)
    return target


def _run_cli(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, JSONObject, str]:
    """Invoke ``gitlab_variable.main`` and decode its JSON stdout document.

    :param capsys: Pytest output capture fixture.
    :param argv: CLI argument list.
    :returns: Tuple of ``(exit_code, decoded_json, raw_stdout)``.
    """
    code = VAR_COMMAND.main(argv)
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.out


def test_describe_and_offline_dry_run_never_emit_secret(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Offline dry-run binds value_sha256 without ever exposing raw update value."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    code, contract, _ = _run_cli(capsys, ["--describe"])
    assert code == 0
    assert contract["command"] == "gitlab_variable.py"
    assert set(contract["subcommands"]) == {"get", "list", "update"}

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text(NEW_SECRET, encoding="utf-8")
    code, report, raw_out = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value-file",
            str(secret_file),
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(report, RESULT_SCHEMA)
    assert report["status"] == STATUS.DRY_RUN
    assert report["phase"] == "OFFLINE_PLAN"
    assert report["plan"]["confirmation_ready"] is False
    assert report["plan"]["fields"] == ["key", "value_sha256"]
    assert NEW_SECRET not in raw_out


@pytest.mark.parametrize(
    ("argv", "expected_reason"),
    [
        (["update", "--key", DEFAULT_KEY, "--json"], "value_or_value_file_required"),
        (
            [
                "update",
                "--key",
                DEFAULT_KEY,
                "--value",
                "a",
                "--value-file",
                "/nonexistent",
                "--json",
            ],
            "value_and_value_file_are_mutually_exclusive",
        ),
        (["update", "--key", "123BAD", "--value", "a", "--json"], "key_invalid"),
        (
            ["get", "--key", DEFAULT_KEY, "--value", "a", "--json"],
            "get_rejects_value_options",
        ),
        (["list", "--key", DEFAULT_KEY, "--json"], "list_rejects_key"),
        (
            ["list", "--environment-scope", "prod", "--json"],
            "list_rejects_environment_scope",
        ),
        (
            ["get", "--key", DEFAULT_KEY, "--apply", "--json"],
            "read_operation_rejects_apply_options",
        ),
        (
            ["list", "--live-plan", "--json"],
            "read_operation_rejects_apply_options",
        ),
    ],
)
def test_argument_validation_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected_reason: str,
) -> None:
    """Invalid verbs, keys, scope combinations, or mode flags fail closed."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))
    code, report, _ = _run_cli(capsys, argv)
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(report, RESULT_SCHEMA)
    assert report["status"] == STATUS.BLOCKED
    assert any(err["reason"] == expected_reason for err in report["errors"])


def test_get_unmasked_masked_absent_and_ambiguous_scope(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify read-only get for unmasked, masked, hidden, absent, and 409 ambiguous."""
    api = FakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}"): [
                _native_variable(
                    DEFAULT_KEY, value="plain-value", description="app setting"
                ),
                API.GitLabAPIError("provider_409"),
            ],
            ("GET", f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"): [
                _native_variable(
                    MASKED_KEY, value=OLD_SECRET, masked=True, protected=True
                ),
            ],
            ("GET", f"projects/{PROJECT_ID}/variables/HIDDEN_KEY"): [
                _native_variable("HIDDEN_KEY", value=None, masked=True, hidden=True),
            ],
            ("GET", f"projects/{PROJECT_ID}/variables/NO_SUCH_VAR"): [
                API.GitLabAPIError("provider_404"),
            ],
            (
                "GET",
                f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}?filter%5Benvironment_scope%5D=production",
            ): [
                _native_variable(
                    DEFAULT_KEY, value="prod-val", environment_scope="production"
                ),
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api)

    code, unmasked, _ = _run_cli(
        capsys, ["get", "--project", PROJECT_PATH, "--key", DEFAULT_KEY, "--json"]
    )
    assert code == 0
    SCHEMA.validate_specification(unmasked, RESULT_SCHEMA)
    assert unmasked["status"] == STATUS.PASS
    assert unmasked["phase"] == "READ"
    assert unmasked["mutated"] is False
    assert unmasked["readback"]["present"] is True
    assert unmasked["records"][0]["value"] == "plain-value"
    assert unmasked["records"][0]["value_sha256"] == VAR.sha256_text("plain-value")

    code, masked, masked_raw = _run_cli(
        capsys, ["get", "--project", PROJECT_PATH, "--key", MASKED_KEY, "--json"]
    )
    assert code == 0
    SCHEMA.validate_specification(masked, RESULT_SCHEMA)
    assert masked["records"][0]["masked"] is True
    assert masked["records"][0]["value"] is None
    assert masked["records"][0]["value_sha256"] == VAR.sha256_text(OLD_SECRET)
    assert OLD_SECRET not in masked_raw

    code, hidden, _ = _run_cli(
        capsys, ["get", "--project", PROJECT_PATH, "--key", "HIDDEN_KEY", "--json"]
    )
    assert code == 0
    SCHEMA.validate_specification(hidden, RESULT_SCHEMA)
    assert hidden["records"][0]["masked"] is True
    assert hidden["records"][0]["value"] is None

    code, absent, _ = _run_cli(
        capsys, ["get", "--project", PROJECT_PATH, "--key", "NO_SUCH_VAR", "--json"]
    )
    assert code == 0
    SCHEMA.validate_specification(absent, RESULT_SCHEMA)
    assert absent["readback"]["present"] is False
    assert absent["records"] == []

    code, ambiguous, _ = _run_cli(
        capsys, ["get", "--project", PROJECT_PATH, "--key", DEFAULT_KEY, "--json"]
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(ambiguous, RESULT_SCHEMA)
    assert ambiguous["status"] == STATUS.BLOCKED
    assert any(
        err["reason"] == "variable_environment_scope_ambiguous"
        for err in ambiguous["errors"]
    )

    code, scoped, _ = _run_cli(
        capsys,
        [
            "get",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--environment-scope",
            "production",
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(scoped, RESULT_SCHEMA)
    assert scoped["records"][0]["environment_scope"] == "production"


def test_list_multiple_variables_and_empty_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """List redacts masked variables across multiple records and handles empty lists."""
    list_endpoint = f"projects/{PROJECT_ID}/variables?per_page=100&page=1"
    api = FakeAPI(
        {
            ("GET", list_endpoint): [
                [
                    _native_variable("PUBLIC_TAG", value="v1.2.3"),
                    _native_variable(
                        MASKED_KEY,
                        value=OLD_SECRET,
                        variable_type="file",
                        masked=True,
                        protected=True,
                        raw=True,
                        environment_scope="production",
                    ),
                ],
                [],
            ]
        }
    )
    _patch_live(monkeypatch, tmp_path, api)

    code, listed, raw_out = _run_cli(
        capsys, ["list", "--project", PROJECT_PATH, "--json"]
    )
    assert code == 0
    SCHEMA.validate_specification(listed, RESULT_SCHEMA)
    assert listed["summary"]["record_count"] == 2
    assert listed["readback"]["count"] == 2
    assert listed["records"][0]["value"] == "v1.2.3"
    assert listed["records"][1]["value"] is None
    assert listed["records"][1]["variable_type"] == "file"
    assert OLD_SECRET not in raw_out

    code, empty, _ = _run_cli(capsys, ["list", "--project", PROJECT_PATH, "--json"])
    assert code == 0
    SCHEMA.validate_specification(empty, RESULT_SCHEMA)
    assert empty["summary"]["record_count"] == 0
    assert empty["records"] == []


def test_update_unmasked_live_plan_apply_noop_and_drift_refusal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Update preserves attributes, proves read-back, returns NO_OP on repeat, blocks drift."""
    before_var = _native_variable(
        DEFAULT_KEY,
        value="old-val",
        variable_type="file",
        protected=True,
        masked=False,
        raw=True,
        environment_scope="staging",
        description="cluster config",
    )
    after_var = deepcopy(before_var)
    after_var["value"] = "new-val\nline2\n"
    value_file = tmp_path / "new-val.txt"
    value_file.write_text("new-val\nline2\n", encoding="utf-8")
    scoped_ep = f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}?filter%5Benvironment_scope%5D=staging"

    # 1. Live plan
    plan_api = FakeAPI({("GET", scoped_ep): [deepcopy(before_var)]})
    _patch_live(monkeypatch, tmp_path, plan_api)
    code, planned, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--environment-scope",
            "staging",
            "--value-file",
            str(value_file),
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(planned, RESULT_SCHEMA)
    assert planned["status"] == STATUS.PLANNED
    assert planned["plan"]["confirmation_ready"] is True
    assert planned["plan"]["variable"]["before"]["value"] == "old-val"
    assert planned["plan"]["variable"]["desired"]["value"] == "new-val\nline2\n"
    plan_digest = planned["plan_digest"]

    # 2. Confirmed apply -> APPLIED
    apply_api = FakeAPI(
        {
            ("GET", scoped_ep): [
                deepcopy(before_var),  # snapshot GET
                deepcopy(before_var),  # guarded pre-write GET
                deepcopy(after_var),  # independent post-write read-back GET
            ],
            ("PUT", scoped_ep): [deepcopy(after_var)],
        }
    )
    _patch_live(monkeypatch, tmp_path, apply_api)
    code, applied, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--environment-scope",
            "staging",
            "--value-file",
            str(value_file),
            "--apply",
            "--confirm-plan",
            plan_digest,
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(applied, RESULT_SCHEMA)
    assert applied["status"] == STATUS.PASS
    assert applied["result_action"] == STATUS.APPLIED
    assert applied["mutated"] is True
    assert applied["readback"]["verified"] is True
    put_calls = [call for call in apply_api.calls if call[0] == "PUT"]
    assert len(put_calls) == 1
    assert put_calls[0][2] == {
        "value": "new-val\nline2\n",
        "variable_type": "file",
        "protected": True,
        "masked": False,
        "raw": True,
        "environment_scope": "staging",
        "description": "cluster config",
    }

    # 3. Repeat live-plan + apply when live already matches -> NO_OP (zero PUT!)
    noop_plan_api = FakeAPI({("GET", scoped_ep): [deepcopy(after_var)]})
    _patch_live(monkeypatch, tmp_path, noop_plan_api)
    code, noop_plan, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--environment-scope",
            "staging",
            "--value-file",
            str(value_file),
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0
    noop_apply_api = FakeAPI(
        {("GET", scoped_ep): [deepcopy(after_var), deepcopy(after_var)]}
    )
    _patch_live(monkeypatch, tmp_path, noop_apply_api)
    code, noop_result, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--environment-scope",
            "staging",
            "--value-file",
            str(value_file),
            "--apply",
            "--confirm-plan",
            noop_plan["plan_digest"],
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(noop_result, RESULT_SCHEMA)
    assert noop_result["status"] == STATUS.PASS
    assert noop_result["result_action"] == STATUS.NO_OP
    assert noop_result["mutated"] is False
    assert not any(call[0] == "PUT" for call in noop_apply_api.calls)

    # 4. Drift between live-plan and apply -> fails closed with zero PUT
    drifted_var = deepcopy(before_var)
    drifted_var["value"] = "concurrently-edited"
    drift_api = FakeAPI({("GET", scoped_ep): [drifted_var]})
    _patch_live(monkeypatch, tmp_path, drift_api)
    code, drifted, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--environment-scope",
            "staging",
            "--value-file",
            str(value_file),
            "--apply",
            "--confirm-plan",
            plan_digest,
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(drifted, RESULT_SCHEMA)
    assert drifted["status"] == STATUS.BLOCKED
    assert any(
        err["reason"] == "confirm_plan_mismatch_rerun_live_plan"
        for err in drifted["errors"]
    )
    assert not any(call[0] == "PUT" for call in drift_api.calls)


def test_update_masked_variable_never_leaks_old_or_new_secret(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Masked variable live-plan, apply, receipt, and provider 400 never echo secrets."""
    secret_file = tmp_path / "new-secret.txt"
    secret_file.write_text(NEW_SECRET, encoding="utf-8")
    before_masked = _native_variable(
        MASKED_KEY, value=OLD_SECRET, masked=True, protected=True, raw=True
    )
    after_masked = deepcopy(before_masked)
    after_masked["value"] = NEW_SECRET
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"
    star_ep = f"{unscoped_ep}?{STAR_QUERY}"

    plan_api = FakeAPI({("GET", unscoped_ep): [deepcopy(before_masked)]})
    _patch_live(monkeypatch, tmp_path, plan_api)
    code, planned, planned_raw = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value-file",
            str(secret_file),
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(planned, RESULT_SCHEMA)
    assert OLD_SECRET not in planned_raw
    assert NEW_SECRET not in planned_raw
    assert planned["plan"]["variable"]["before"]["value"] is None
    assert planned["plan"]["variable"]["desired"]["value"] is None
    assert planned["plan"]["variable"]["desired"]["value_sha256"] == VAR.sha256_text(
        NEW_SECRET
    )

    receipt_path = tmp_path / "masked-update-receipt.json"
    apply_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_masked)],
            ("GET", star_ep): [deepcopy(before_masked), deepcopy(after_masked)],
            ("PUT", star_ep): [deepcopy(after_masked)],
        }
    )
    _patch_live(monkeypatch, tmp_path, apply_api)
    code, applied, applied_raw = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value-file",
            str(secret_file),
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--receipt-out",
            str(receipt_path),
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(applied, RESULT_SCHEMA)
    receipt_text = receipt_path.read_text(encoding="utf-8")
    assert OLD_SECRET not in applied_raw and OLD_SECRET not in receipt_text
    assert NEW_SECRET not in applied_raw and NEW_SECRET not in receipt_text
    assert applied["readback"]["observed"]["value"] is None
    assert applied["readback"]["observed"]["value_sha256"] == VAR.sha256_text(
        NEW_SECRET
    )
    put_call = next(call for call in apply_api.calls if call[0] == "PUT")
    assert put_call[2]["value"] == NEW_SECRET
    assert put_call[2]["masked"] is True
    assert put_call[2]["protected"] is True

    # Provider 400 on masked update never leaks the secret
    bad_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_masked)],
            ("GET", star_ep): [deepcopy(before_masked)],
            ("PUT", star_ep): [API.GitLabAPIError("provider_400")],
        }
    )
    _patch_live(monkeypatch, tmp_path, bad_api)
    code, blocked, blocked_raw = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value-file",
            str(secret_file),
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(blocked, RESULT_SCHEMA)
    assert OLD_SECRET not in blocked_raw
    assert NEW_SECRET not in blocked_raw
    assert any(err["reason"] == "provider_400" for err in blocked["errors"])


def test_update_missing_or_hidden_variable_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Update refuses to create absent variables and refuses unverifiable hidden vars."""
    api = FakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/variables/DOES_NOT_EXIST"): [
                API.GitLabAPIError("provider_404")
            ],
            ("GET", f"projects/{PROJECT_ID}/variables/HIDDEN_SECRET"): [
                _native_variable("HIDDEN_SECRET", value=None, masked=True, hidden=True)
            ],
        }
    )
    _patch_live(monkeypatch, tmp_path, api)

    code, missing, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            "DOES_NOT_EXIST",
            "--value",
            "v1",
            "--live-plan",
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(missing, RESULT_SCHEMA)
    assert any(err["reason"] == "variable_not_found" for err in missing["errors"])

    code, hidden, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            "HIDDEN_SECRET",
            "--value",
            "NewHiddenSecret1234",
            "--live-plan",
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(hidden, RESULT_SCHEMA)
    assert any(
        err["reason"] == "variable_hidden_cannot_verify_readback"
        for err in hidden["errors"]
    )


def test_update_uncertain_write_reconciles_and_readback_mismatch_returns_partial(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Uncertain 5xx PUT reconciles via GET; drifted post-write GET returns PARTIAL."""
    before_var = _native_variable(DEFAULT_KEY, value="v1", protected=True)
    after_var = deepcopy(before_var)
    after_var["value"] = "v2"
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}"
    star_ep = f"{unscoped_ep}?{STAR_QUERY}"

    plan_api = FakeAPI({("GET", unscoped_ep): [deepcopy(before_var)]})
    _patch_live(monkeypatch, tmp_path, plan_api)
    code, planned, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0

    reconcile_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_var)],
            ("GET", star_ep): [deepcopy(before_var), deepcopy(after_var)],
            ("PUT", star_ep): [API.GitLabAPIError("provider_5xx")],
        }
    )
    _patch_live(monkeypatch, tmp_path, reconcile_api)
    code, reconciled, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(reconciled, RESULT_SCHEMA)
    assert reconciled["result_action"] == STATUS.APPLIED
    assert reconciled["readback"]["reconciled"] is True

    # Post-write read-back shows protected flipped -> PARTIAL (exit 2)
    mutated_attr = deepcopy(after_var)
    mutated_attr["protected"] = False
    partial_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_var)],
            ("GET", star_ep): [deepcopy(before_var), mutated_attr],
            ("PUT", star_ep): [deepcopy(after_var)],
        }
    )
    _patch_live(monkeypatch, tmp_path, partial_api)
    code, partial, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.PARTIAL)
    SCHEMA.validate_specification(partial, RESULT_SCHEMA)
    assert partial["status"] == STATUS.PARTIAL
    assert partial["result_action"] == STATUS.UNVERIFIED
    assert partial["readback"]["verified"] is False
    assert partial["mutated"] is True


def test_schema_rejects_masked_variable_with_non_null_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Negative contract proof: schema itself forbids non-null value when masked=true."""
    api = FakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"): [
                _native_variable(MASKED_KEY, value=OLD_SECRET, masked=True)
            ]
        }
    )
    _patch_live(monkeypatch, tmp_path, api)
    code, report, _ = _run_cli(
        capsys, ["get", "--project", PROJECT_PATH, "--key", MASKED_KEY, "--json"]
    )
    assert code == 0
    SCHEMA.validate_specification(report, RESULT_SCHEMA)

    leaked = deepcopy(report)
    leaked["records"][0]["value"] = OLD_SECRET
    with pytest.raises(SCHEMA.SpecificationError):
        SCHEMA.validate_specification(leaked, RESULT_SCHEMA)


def test_human_rendering_never_leaks_masked_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Human renderer displays key/scope/attributes/sha256 without echoing values."""
    api = FakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"): [
                _native_variable(
                    MASKED_KEY, value=OLD_SECRET, masked=True, protected=True
                )
            ]
        }
    )
    _patch_live(monkeypatch, tmp_path, api)
    code = VAR_COMMAND.main(
        ["get", "--project", PROJECT_PATH, "--key", MASKED_KEY, "--human"]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert MASKED_KEY in captured.out
    assert "masked=true" in captured.out
    assert VAR.sha256_text(OLD_SECRET)[:12] in captured.out
    assert OLD_SECRET not in captured.out


def test_direct_apply_and_workflow_executor_combo(
    tmp_path: Path,
) -> None:
    """Library callers and WorkflowExecutor chains share Read/Update callbacks."""
    target_path = _write_target(tmp_path)
    session = SESSION.BoundGitLabSession(
        origin=GITLAB_ORIGIN,
        host=GITLAB_HOST,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file=str(target_path),
        target_source="test",
        credential_source="file:test",
        credential_digest="a" * 64,
        execution_host="test-host",
        environment={},
        skill={"name": "ci-skills", "revision": {"sha": "a" * 40, "dirty": False}},
    )
    before_var = _native_variable(MASKED_KEY, value=OLD_SECRET, masked=True)
    after_var = deepcopy(before_var)
    after_var["value"] = NEW_SECRET
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"
    star_ep = f"{unscoped_ep}?{STAR_QUERY}"

    get_plan = ACTIONS.ActionPlan(
        kind=VARIABLE_KIND,
        operation="get",
        origin=GITLAB_ORIGIN,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file=str(target_path),
        target_source="test",
        body={"key": MASKED_KEY},
        resource_id=MASKED_KEY,
    )
    update_plan = ACTIONS.ActionPlan(
        kind=VARIABLE_KIND,
        operation="update",
        origin=GITLAB_ORIGIN,
        target_kind="project",
        target_reference=PROJECT_PATH,
        target_file=str(target_path),
        target_source="test",
        body={"key": MASKED_KEY, "value_sha256": VAR.sha256_text(NEW_SECRET)},
        resource_id=MASKED_KEY,
    )

    api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_var), deepcopy(before_var)],
            ("GET", star_ep): [deepcopy(before_var), deepcopy(after_var)],
            ("PUT", star_ep): [deepcopy(after_var)],
        }
    )
    state = CALLBACK_STATE.GitLabState(session=session)
    state.plan = get_plan
    state.gitlab = SESSION.GitLabService(api, session, PROJECT_ID, _access_payload())
    EXECUTOR.WorkflowExecutor(
        state, CALLBACKS.Callbacks(VAR.ReadProjectVariable(action=get_plan))
    ).run()
    assert state.operation_result["records"][0]["value"] is None

    result = VAR.apply(api, session, update_plan, PROJECT_ID, value=NEW_SECRET)
    assert result["action"] == STATUS.APPLIED
    assert result["verified"] is True
    assert result["observed"]["value"] is None
    assert result["observed"]["value_sha256"] == VAR.sha256_text(NEW_SECRET)


def test_dry_run_conflicts_and_missing_or_offline_confirmation_block(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Explicit --dry-run succeeds offline; --dry-run --apply and unconfirmed apply block."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    code, dry, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--dry-run",
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(dry, RESULT_SCHEMA)
    assert dry["status"] == STATUS.DRY_RUN
    offline_digest = dry["plan_digest"]

    code, conflict, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--dry-run",
            "--apply",
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(conflict, RESULT_SCHEMA)
    assert conflict["status"] == STATUS.BLOCKED

    code, no_confirm, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--apply",
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(no_confirm, RESULT_SCHEMA)
    assert no_confirm["status"] == STATUS.BLOCKED

    # Offline dry-run digest MUST NOT authorize live apply
    api = FakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}"): [
                _native_variable(DEFAULT_KEY, value="v1")
            ]
        }
    )
    _patch_live(monkeypatch, tmp_path, api)
    code, wrong_digest, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--apply",
            "--confirm-plan",
            offline_digest,
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(wrong_digest, RESULT_SCHEMA)
    assert any(
        err["reason"] == "confirm_plan_mismatch_rerun_live_plan"
        for err in wrong_digest["errors"]
    )
    assert not any(call[0] == "PUT" for call in api.calls)


def test_value_file_unreadable_and_oversized_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing and >1 MiB --value-file inputs fail closed without contacting GitLab."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))

    code, unreadable, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value-file",
            str(tmp_path / "missing.txt"),
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    assert any(err["reason"] == "value_file_unreadable" for err in unreadable["errors"])

    huge = tmp_path / "oversized.txt"
    huge.write_bytes(b"a" * (ACTIONS.ACTION_FILE_MAX_BYTES + 1))
    code, oversized, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value-file",
            str(huge),
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    assert any(err["reason"] == "value_file_too_large" for err in oversized["errors"])


def test_terminal_auth_failure_and_update_ambiguous_scope_block_with_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """401/403 access failure and 409 ambiguous scope on update block without leaking secrets."""
    target = _write_target(tmp_path)
    monkeypatch.setenv(TARGET_ENV, str(target))
    monkeypatch.setattr(
        GITLAB_ACTION,
        "check_gitlab_operation_access",
        lambda session, api_client=None: {
            "status": STATUS.BLOCKED,
            "errors": [{"source": "gitlab", "reason": "authorization"}],
        },
    )
    code, denied, denied_raw = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value",
            NEW_SECRET,
            "--live-plan",
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(denied, RESULT_SCHEMA)
    assert NEW_SECRET not in denied_raw

    ambiguous_api = FakeAPI(
        {
            ("GET", f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}"): [
                API.GitLabAPIError("provider_409")
            ]
        }
    )
    _patch_live(monkeypatch, tmp_path, ambiguous_api)
    code, ambiguous, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--live-plan",
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    assert any(
        err["reason"] == "variable_environment_scope_ambiguous"
        for err in ambiguous["errors"]
    )


def test_toctou_drift_between_snapshot_and_locked_write_blocks_with_zero_put(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Concurrent change after Auth snapshot but before locked PUT aborts with zero PUT."""
    before_1 = _native_variable(DEFAULT_KEY, value="v1", protected=True)
    before_2_drifted = deepcopy(before_1)
    before_2_drifted["value"] = "concurrent-v9"
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}"
    star_ep = f"{unscoped_ep}?{STAR_QUERY}"

    plan_api = FakeAPI({("GET", unscoped_ep): [deepcopy(before_1)]})
    _patch_live(monkeypatch, tmp_path, plan_api)
    code, planned, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0

    race_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_1)],
            ("GET", star_ep): [deepcopy(before_2_drifted)],
        }
    )
    _patch_live(monkeypatch, tmp_path, race_api)
    code, blocked, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value",
            "v2",
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.BLOCKED)
    SCHEMA.validate_specification(blocked, RESULT_SCHEMA)
    assert any(
        err["reason"] == "confirm_plan_mismatch_rerun_live_plan"
        for err in blocked["errors"]
    )
    assert not any(call[0] == "PUT" for call in race_api.calls)


def test_uncertain_write_mutated_semantics_and_recovery_without_lock_wedging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Uncertain 5xx PUT reports mutated=None/False accurately and never wedges subsequent retries."""
    rng = random.Random(198)
    key = f"ROTATE_{rng.randint(1000, 9999)}"
    old_val = f"val-{rng.randint(100000, 999999)}"
    new_val = f"val-{rng.randint(100000, 999999)}"
    before_var = _native_variable(key, value=old_val)
    after_var = deepcopy(before_var)
    after_var["value"] = new_val
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{key}"
    star_ep = f"{unscoped_ep}?{STAR_QUERY}"

    # Capture live plan
    _patch_live(
        monkeypatch, tmp_path, FakeAPI({("GET", unscoped_ep): [deepcopy(before_var)]})
    )
    code, planned, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            key,
            "--value",
            new_val,
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0

    # 1. Uncertain 5xx PUT + failed post-write GET -> PARTIAL, mutated is None
    fail_readback_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_var)],
            ("GET", star_ep): [deepcopy(before_var), API.GitLabAPIError("timeout")],
            ("PUT", star_ep): [API.GitLabAPIError("provider_5xx")],
        }
    )
    _patch_live(monkeypatch, tmp_path, fail_readback_api)
    code, unknown_outcome, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            key,
            "--value",
            new_val,
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.PARTIAL)
    SCHEMA.validate_specification(unknown_outcome, RESULT_SCHEMA)
    assert unknown_outcome["mutated"] is None
    assert unknown_outcome["readback"]["mutated"] is None

    # 2. Uncertain 5xx PUT + read-back proves still old_val -> PARTIAL, mutated is False
    unchanged_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_var)],
            ("GET", star_ep): [deepcopy(before_var), deepcopy(before_var)],
            ("PUT", star_ep): [API.GitLabAPIError("provider_5xx")],
        }
    )
    _patch_live(monkeypatch, tmp_path, unchanged_api)
    code, not_mutated, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            key,
            "--value",
            new_val,
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.PARTIAL)
    SCHEMA.validate_specification(not_mutated, RESULT_SCHEMA)
    assert not_mutated["mutated"] is False
    assert not_mutated["readback"]["mutated"] is False

    # 3. Subsequent fresh retry succeeds cleanly (lock was NOT wedged!)
    recovery_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_var)],
            ("GET", star_ep): [deepcopy(before_var), deepcopy(after_var)],
            ("PUT", star_ep): [deepcopy(after_var)],
        }
    )
    _patch_live(monkeypatch, tmp_path, recovery_api)
    code, recovered, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            key,
            "--value",
            new_val,
            "--apply",
            "--confirm-plan",
            planned["plan_digest"],
            "--json",
        ],
    )
    assert code == 0
    SCHEMA.validate_specification(recovered, RESULT_SCHEMA)
    assert recovered["status"] == STATUS.PASS
    assert recovered["result_action"] == STATUS.APPLIED


def test_inline_value_scrubbed_from_state_repr_log_settings_and_debug_logs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Inline --value secrets never survive in repr(state), bound_log_settings, or debug logs."""
    rng = random.Random(19801)
    secret = f"InlineSecret_{rng.randint(10000000, 99999999)}"
    before_masked = _native_variable(MASKED_KEY, value=OLD_SECRET, masked=True)
    after_masked = deepcopy(before_masked)
    after_masked["value"] = secret
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"
    star_ep = f"{unscoped_ep}?{STAR_QUERY}"
    log_file = tmp_path / "debug.log"

    plan_api = FakeAPI({("GET", unscoped_ep): [deepcopy(before_masked)]})
    _patch_live(monkeypatch, tmp_path, plan_api)
    parser = VAR_COMMAND.build_parser()
    args = parser.parse_args(
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value",
            secret,
            "--live-plan",
            "--json",
        ]
    )
    workflow = GITLAB_ACTION.GitLabWorkflow.from_args(args)
    workflow.prepare()
    assert secret not in repr(workflow.state)
    assert secret not in repr(LOGGING.bound_log_settings())
    assert args.value is None

    # Complete live-plan and apply with --log-level debug --log-file
    EXECUTOR.WorkflowExecutor(workflow.state, workflow.callbacks()).run()
    workflow.finish_plan()
    plan_digest = workflow.state.report["plan_digest"]

    apply_api = FakeAPI(
        {
            ("GET", unscoped_ep): [deepcopy(before_masked)],
            ("GET", star_ep): [deepcopy(before_masked), deepcopy(after_masked)],
            ("PUT", star_ep): [deepcopy(after_masked)],
        }
    )
    _patch_live(monkeypatch, tmp_path, apply_api)
    apply_args = parser.parse_args(
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value",
            secret,
            "--apply",
            "--confirm-plan",
            plan_digest,
            "--log-level",
            "debug",
            "--log-file",
            str(log_file),
            "--json",
        ]
    )
    apply_wf = GITLAB_ACTION.GitLabWorkflow.from_args(apply_args)
    assert apply_wf.execute() == 0
    assert secret not in repr(apply_wf.state)
    assert secret not in repr(LOGGING.bound_log_settings())
    assert secret not in log_file.read_text(encoding="utf-8")
    assert OLD_SECRET not in log_file.read_text(encoding="utf-8")


def test_value_file_preserves_crlf_and_masked_unverified_redacts_unmasked_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--value-file preserves CRLF bytes, live-plan --human renders snapshot, and unverified masked drift stays redacted."""
    crlf_value = "line1\r\nline2\r\n"
    crlf_file = tmp_path / "crlf.txt"
    crlf_file.write_bytes(crlf_value.encode("utf-8"))
    before_crlf = _native_variable(
        DEFAULT_KEY, value=crlf_value, variable_type="file", raw=True
    )
    unscoped_ep = f"projects/{PROJECT_ID}/variables/{DEFAULT_KEY}"
    _patch_live(
        monkeypatch, tmp_path, FakeAPI({("GET", unscoped_ep): [deepcopy(before_crlf)]})
    )
    code, planned, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            DEFAULT_KEY,
            "--value-file",
            str(crlf_file),
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0
    assert planned["plan"]["variable"]["desired"]["value"] == crlf_value
    assert planned["plan"]["variable"]["desired"]["value_sha256"] == VAR.sha256_text(
        crlf_value
    )

    # Human live-plan renders snapshot metadata without echoing masked secret
    before_masked = _native_variable(MASKED_KEY, value=OLD_SECRET, masked=True)
    masked_ep = f"projects/{PROJECT_ID}/variables/{MASKED_KEY}"
    masked_star = f"{masked_ep}?{STAR_QUERY}"
    _patch_live(
        monkeypatch, tmp_path, FakeAPI({("GET", masked_ep): [deepcopy(before_masked)]})
    )
    code = VAR_COMMAND.main(
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value",
            NEW_SECRET,
            "--live-plan",
            "--human",
        ]
    )
    human_out = capsys.readouterr().out
    assert code == 0
    assert f"key={MASKED_KEY}" in human_out
    assert (
        f"sha256={VAR.sha256_text(OLD_SECRET)[:12]}->{VAR.sha256_text(NEW_SECRET)[:12]}"
        in human_out
    )
    assert OLD_SECRET not in human_out and NEW_SECRET not in human_out

    # Masked variable flipped to masked=False between PUT and GET must NEVER leak NEW_SECRET
    _patch_live(
        monkeypatch, tmp_path, FakeAPI({("GET", masked_ep): [deepcopy(before_masked)]})
    )
    code, mplan, _ = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value",
            NEW_SECRET,
            "--live-plan",
            "--json",
        ],
    )
    assert code == 0
    unmasked_after = deepcopy(before_masked)
    unmasked_after["masked"] = False
    unmasked_after["value"] = NEW_SECRET
    drift_api = FakeAPI(
        {
            ("GET", masked_ep): [deepcopy(before_masked)],
            ("GET", masked_star): [deepcopy(before_masked), unmasked_after],
            ("PUT", masked_star): [deepcopy(before_masked)],
        }
    )
    _patch_live(monkeypatch, tmp_path, drift_api)
    code, partial, raw_partial = _run_cli(
        capsys,
        [
            "update",
            "--project",
            PROJECT_PATH,
            "--key",
            MASKED_KEY,
            "--value",
            NEW_SECRET,
            "--apply",
            "--confirm-plan",
            mplan["plan_digest"],
            "--json",
        ],
    )
    assert code == STATUS.exit_code(STATUS.PARTIAL)
    SCHEMA.validate_specification(partial, RESULT_SCHEMA)
    assert partial["readback"]["observed"]["value"] is None
    assert NEW_SECRET not in raw_partial and OLD_SECRET not in raw_partial
