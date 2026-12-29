"""Focused tests for target parsing and command runtime helpers.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypeAlias, Union

import pytest
from conftest import REPO_ROOT, import_script_module
from lib.python.core.endpoints import (
    GITHUB_AUTHORITY,
    GITLAB_AUTHORITY,
    GITLAB_PRIVATE_TABLE,
    HARBOR_AUTHORITY,
    KUBERNETES_AUTHORITY,
)

HarborTargetCase: TypeAlias = tuple[
    Path, tuple[Path, ...], Mapping[Path, tuple[bytes, int]]
]


@pytest.fixture(params=("combined", "pair"))
def harbor_target_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> HarborTargetCase:
    """Create combined or paired Harbor credential files beside a target.

    :param tmp_path: Scratch target, credential, and unrelated cwd directories.
    :param monkeypatch: Pytest fixture moving cwd away from the target.
    :param request: Parametrized fixture case selecting combined or paired form.
    :returns: Target path, selected credential paths, and original file state.
    """
    target_parent = tmp_path / "operator-config"
    target_parent.mkdir()
    combined = target_parent / "harbor.credential"
    username = target_parent / "harbor.username"
    password = target_parent / "harbor.password"
    combined.write_text("unit-robot:unit-secret\n", encoding="utf-8")
    username.write_text("unit-robot\n", encoding="utf-8")
    password.write_text("unit-secret\n", encoding="utf-8")
    selected = (combined,)
    declaration = 'credential_file = "harbor.credential"\n'
    if request.param == "pair":
        selected = (username, password)
        declaration = (
            'username_file = "harbor.username"\npassword_file = "harbor.password"\n'
        )
    before = {path: (path.read_bytes(), path.stat().st_mode) for path in selected}
    target_path = target_parent / "target.toml"
    target_path.write_text(
        (
            f"[{HARBOR_AUTHORITY}]\n"
            'url = "https://harbor.example.test"\n'
            'project = "unit"\n'
            f"{declaration}"
        ),
        encoding="utf-8",
    )
    unrelated_cwd = tmp_path / "unrelated-cwd"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)
    return target_path, selected, before


def test_load_target_accepts_exact_nonsecret_authorities(target_file: Path) -> None:
    """Read all declared provider hosts and cluster context without inline secrets.

    :param target_file: Fixture target with GitHub, GitLab, and Kubernetes sections.

    :returns: None; assertions in the body validate the regression.
    """
    target = import_script_module("lib.python.core.target").load_target(target_file)

    assert target.github.host == "github.example.test"
    assert target.github.repository == "unit/repo"
    assert target.gitlab.url == "https://gitlab.example.test"
    assert target.gitlab.host == "gitlab.example.test"
    assert target.kubernetes.context == "unit-context"
    assert target.kubernetes.server == "https://api.cluster.example.test:6443"
    assert target.kubernetes.kubeconfig is None


@pytest.mark.parametrize(
    ("body", "reason"),
    (
        ("", "target is missing required authority tables: gitlab"),
        ("[githb]\n", "target contains unsupported tables: githb"),
        (
            f'[{GITLAB_AUTHORITY}]\nurl = "https://gitlab.example.test"\n[extra]\n',
            "target contains unsupported tables: extra",
        ),
    ),
)
def test_load_target_distinguishes_missing_from_unsupported_authorities(
    tmp_path: Path, body: str, reason: str
) -> None:
    """Name the actual missing or unsupported table without conflating them.

    :param tmp_path: Scratch directory containing the malformed target.
    :param body: TOML with a missing required table or an unsupported table.
    :param reason: Exact corrective diagnostic expected by the calling agent.
    :returns: None; assertions verify the public target-loading error.
    """
    target_mod = import_script_module("lib.python.core.target")
    target_path = tmp_path / "target.toml"
    target_path.write_text(body, encoding="utf-8")

    with pytest.raises(target_mod.TargetError) as error:
        target_mod.load_target(target_path, required_surfaces=(GITLAB_AUTHORITY,))

    assert str(error.value) == reason


@pytest.mark.parametrize(
    ("table", "key"),
    (
        (GITHUB_AUTHORITY, "host"),
        (GITHUB_AUTHORITY, "repository"),
        (GITLAB_PRIVATE_TABLE, "url"),
        (HARBOR_AUTHORITY, "url"),
        (HARBOR_AUTHORITY, "project"),
        (KUBERNETES_AUTHORITY, "context"),
        (KUBERNETES_AUTHORITY, "server"),
        (f"{KUBERNETES_AUTHORITY}.node_diagnostics", "node"),
        (f"{KUBERNETES_AUTHORITY}.node_diagnostics.cilium", "namespace"),
        (f"{KUBERNETES_AUTHORITY}.node_diagnostics.journal", "directory"),
    ),
)
def test_load_target_qualifies_required_string_diagnostics(
    target_file: Path, table: str, key: str
) -> None:
    """Identify a missing string by its provider and complete nested table path.

    :param target_file: Existing target fixture with valid provider settings.
    :param table: Provider or nested diagnostic table whose required field is removed.
    :param key: Required field missing from that table.
    :returns: None; assertions identify the exact field the agent must supply.
    """
    target_mod = import_script_module("lib.python.core.target")
    body = target_file.read_text(encoding="utf-8") + (
        f'\n[{HARBOR_AUTHORITY}]\nurl = "https://harbor.example.test"\nproject = "unit"\n'
        'credential_file = "harbor.credential"\n'
        f'\n[{KUBERNETES_AUTHORITY}.node_diagnostics]\nnode = "worker-a"\n'
        f'\n[{KUBERNETES_AUTHORITY}.node_diagnostics.cilium]\nnamespace = "cilium"\n'
        'selector = "app=cilium"\ncontainer = "agent"\n'
        f'\n[{KUBERNETES_AUTHORITY}.node_diagnostics.journal]\nnamespace = "diagnostics"\n'
        'selector = "app=journal"\ncontainer = "reader"\n'
        'directory = "/host-journal"\nhost_path = "/var/log/journal"\n'
    )
    current_table = ""
    lines = []
    for line in body.splitlines():
        if line.startswith("["):
            current_table = line[1:-1]
        if current_table != table or not line.startswith(f"{key} ="):
            lines.append(line)
    target_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    contract = import_script_module("lib.python.core.endpoints").TARGET_CONTRACT
    authority = contract.authority_of(table.split(".")[0])

    with pytest.raises(target_mod.TargetError) as error:
        target_mod.load_target(target_file, required_surfaces=(authority,))

    assert str(error.value) == f"{table}.{key} must be a nonempty string"


@pytest.mark.parametrize("declaration", ("relative", "absolute", "tilde"))
def test_load_target_resolves_token_files_from_declared_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declaration: str
) -> None:
    """Resolve relative, absolute, and tilde token paths independent of cwd.

    :param tmp_path: Scratch target, token files, home, and unrelated cwd.
    :param monkeypatch: Pytest fixture setting HOME and cwd when needed.
    :param declaration: Path form written into the target.

    :returns: None; assertions in the body validate the regression.
    """
    target_parent = tmp_path / "operator-config"
    target_parent.mkdir()
    github_token_file = target_parent / "github.token"
    gitlab_token_file = target_parent / "gitlab.token"
    github_token_file.write_text("github-unit-token\n", encoding="utf-8")
    gitlab_token_file.write_text("gitlab-unit-token\n", encoding="utf-8")
    github_declaration = str(github_token_file)
    gitlab_declaration = str(gitlab_token_file)
    if declaration == "relative":
        github_declaration = github_token_file.name
        gitlab_declaration = gitlab_token_file.name
    elif declaration == "tilde":
        home = tmp_path / "home"
        home.mkdir()
        github_token_file = home / github_token_file.name
        gitlab_token_file = home / gitlab_token_file.name
        github_token_file.write_text("github-unit-token\n", encoding="utf-8")
        gitlab_token_file.write_text("gitlab-unit-token\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        github_declaration = f"~/{github_token_file.name}"
        gitlab_declaration = f"~/{gitlab_token_file.name}"
    unrelated_cwd = tmp_path / "unrelated-cwd"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)
    target_path = target_parent / "target.toml"
    target_path.write_text(
        (
            f"[{GITHUB_AUTHORITY}]\n"
            'host = "github.example.test"\n'
            'repository = "unit/repo"\n'
            f'token_file = "{github_declaration}"\n'
            "\n"
            f"[{GITLAB_AUTHORITY}]\n"
            'url = "https://gitlab.example.test"\n'
            f'token_file = "{gitlab_declaration}"\n'
            "\n"
            f"[{KUBERNETES_AUTHORITY}]\n"
            'context = "unit-context"\n'
            'server = "https://api.cluster.example.test:6443"\n'
        ),
        encoding="utf-8",
    )

    target = import_script_module("lib.python.core.target").load_target(target_path)

    assert target.github.token_file == github_token_file.resolve()
    assert target.gitlab.token_file == gitlab_token_file.resolve()
    assert not hasattr(target.gitlab, "token")


def test_harbor_credentials_resolve_beside_target_without_altering_files(
    harbor_target_case: HarborTargetCase,
) -> None:
    """Read combined or paired Harbor files without changing their bytes/mode.

    :param harbor_target_case: Target path, selected paths, and original file state.

    :returns: None; assertions in the body validate the regression.
    """
    target_path, selected, before = harbor_target_case
    target_mod = import_script_module("lib.python.core.target")
    credentials = import_script_module("lib.python.access.harbor_credentials")

    target = target_mod.load_target(target_path, required_surfaces=(HARBOR_AUTHORITY,))
    credential = credentials.resolve_harbor_credential(target.harbor)

    assert credential.username == "unit-robot"
    assert credential.password == "unit-secret"
    assert credential.source == " -> ".join(
        f"file:{path.resolve()}" for path in selected
    )
    assert {
        path: (path.read_bytes(), path.stat().st_mode) for path in selected
    } == before


def test_load_target_rejects_relative_token_file_resolved_inside_installed_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject a target-relative token path inside the installed skill.

    :param tmp_path: Scratch installed-skill and target directories.
    :param monkeypatch: Pytest fixture selecting the synthetic skill root.

    :returns: None; assertions in the body validate the regression.
    """
    target_mod = import_script_module("lib.python.core.target")
    skill_root = tmp_path / "installed-skill"
    skill_root.mkdir()
    (skill_root / "credential").write_text("unit-token\n", encoding="utf-8")
    target_parent = tmp_path / "operator-config"
    target_parent.mkdir()
    target_path = target_parent / "target.toml"
    target_path.write_text(
        (
            f"[{GITHUB_AUTHORITY}]\n"
            'host = "github.example.test"\n'
            'repository = "unit/repo"\n'
            'token_file = "../installed-skill/credential"\n'
            "\n"
            f"[{GITLAB_AUTHORITY}]\n"
            'url = "https://gitlab.example.test"\n'
            "\n"
            f"[{KUBERNETES_AUTHORITY}]\n"
            'context = "unit-context"\n'
            'server = "https://api.cluster.example.test:6443"\n'
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(target_mod, "SKILL_ROOT", skill_root)

    with pytest.raises(target_mod.TargetError, match="stored outside"):
        target_mod.load_target(target_path)


def test_skill_root_is_the_folder_that_holds_skill_md() -> None:
    """core.paths declares the skill root once; the boundary tests below rely on it.
    :returns: None; assertions in the body validate the regression.
    """
    skill_root = import_script_module("lib.python.core.paths").SKILL_ROOT

    assert skill_root == REPO_ROOT / "ci-skills"
    assert (skill_root / "SKILL.md").is_file()


def test_ambient_kubeconfig_cannot_point_into_installed_skill(
    monkeypatch: pytest.MonkeyPatch, target_file: Path
) -> None:
    """Reject KUBECONFIG that points inside the installed skill tree.

    :param monkeypatch: Pytest fixture setting the ambient kubeconfig path.
    :param target_file: Fixture target selecting cluster context/server.

    :returns: None; assertions in the body validate the regression.
    """
    target_mod = import_script_module("lib.python.core.target")
    credentials = import_script_module("lib.python.access.kubernetes_credentials")
    skill_root = import_script_module("lib.python.core.paths").SKILL_ROOT
    monkeypatch.setenv("KUBECONFIG", str(skill_root / "inside.kubeconfig"))

    with pytest.raises(target_mod.TargetError, match="stored outside"):
        credentials._kubernetes_source(target_mod.load_target(target_file))


def test_default_kubeconfig_cannot_point_into_installed_skill(
    monkeypatch: pytest.MonkeyPatch, target_file: Path
) -> None:
    """Reject kubectl's home default when it resolves inside installed skill.

    :param monkeypatch: Pytest fixture setting HOME and clearing KUBECONFIG.
    :param target_file: Fixture target selecting cluster context/server.

    :returns: None; assertions in the body validate the regression.
    """
    target_mod = import_script_module("lib.python.core.target")
    credentials = import_script_module("lib.python.access.kubernetes_credentials")
    skill_root = import_script_module("lib.python.core.paths").SKILL_ROOT
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.setenv("HOME", str(skill_root))

    with pytest.raises(target_mod.TargetError, match="stored outside"):
        credentials._kubernetes_source(target_mod.load_target(target_file))


@pytest.mark.parametrize(
    ("content", "message"),
    (
        (
            (
                f"[{GITHUB_AUTHORITY}]\n"
                'host = "github.example.test"\n'
                'repository = "unit/repo"\n'
                'token = "secret-value"\n'
                "\n"
                f"[{GITLAB_AUTHORITY}]\n"
                'url = "https://gitlab.example.test"\n'
                "\n"
                f"[{KUBERNETES_AUTHORITY}]\n"
                'context = "unit-context"\n'
                'server = "https://api.cluster.example.test:6443"\n'
            ),
            "unsupported fields",
        ),
        (
            (
                f"[{GITHUB_AUTHORITY}]\n"
                'host = "github"\n'
                'repository = "unit/repo"\n'
                "\n"
                f"[{GITLAB_AUTHORITY}]\n"
                'url = "https://gitlab.example.test"\n'
                "\n"
                f"[{KUBERNETES_AUTHORITY}]\n"
                'context = "unit-context"\n'
                'server = "https://api.cluster.example.test:6443"\n'
            ),
            "full hostname",
        ),
        (
            (
                f"[{GITHUB_AUTHORITY}]\n"
                'host = "github.example.test"\n'
                'repository = "unit/repo"\n'
                "\n"
                f"[{GITLAB_AUTHORITY}]\n"
                'url = "https://["\n'
                "\n"
                f"[{KUBERNETES_AUTHORITY}]\n"
                'context = "unit-context"\n'
                'server = "https://api.cluster.example.test:6443"\n'
            ),
            "invalid authority",
        ),
        (
            (
                f"[{GITHUB_AUTHORITY}]\n"
                'host = "github.example.test"\n'
                'repository = "unit/repo"\n'
                "\n"
                f"[{GITLAB_AUTHORITY}]\n"
                'url = "https://token@gitlab.example.test"\n'
                "\n"
                f"[{KUBERNETES_AUTHORITY}]\n"
                'context = "unit-context"\n'
                'server = "https://api.cluster.example.test:6443"\n'
            ),
            "HTTPS origin",
        ),
        (
            (
                f"[{GITHUB_AUTHORITY}]\n"
                'host = "github.example.test"\n'
                'repository = "unit/repo"\n'
                "\n"
                f"[{GITLAB_AUTHORITY}]\n"
                'url = "https://gitlab.example.test"\n'
                'token = "inline-token-value"\n'
                "\n"
                f"[{KUBERNETES_AUTHORITY}]\n"
                'context = "unit-context"\n'
                'server = "https://api.cluster.example.test:6443"\n'
            ),
            "unsupported fields",
        ),
    ),
)
def test_load_target_rejects_ambiguous_or_secret_authorities(
    tmp_path: Path, content: str, message: str
) -> None:
    """Reject inline secrets and malformed host/origin authorities.

    :param tmp_path: Directory receiving the invalid target TOML.
    :param content: Target text for the selected failure case.
    :param message: Expected validation error fragment.

    :returns: None; assertions in the body validate the regression.
    """
    path = tmp_path / "target.toml"
    path.write_text(content, encoding="utf-8")
    target_mod = import_script_module("lib.python.core.target")

    with pytest.raises(target_mod.TargetError, match=message):
        target_mod.load_target(path)


def test_runtime_sanitizes_secret_like_output_and_bounds_text() -> None:
    """External command output is redacted before it enters diagnostics.
    :returns: None; assertions in the body validate the regression.
    """
    runtime = import_script_module("lib.python.core.runtime")
    private_key = "-----BEGIN PRIVATE KEY-----\nabc123\n-----END PRIVATE KEY-----"
    text = (
        "Authorization: Bearer abc.def\n"
        "api_key=abc123\n"
        "password: hidden\n"
        f"{private_key}\n"
        "x" * 200
    )

    sanitized = runtime.sanitize(text, limit=120)

    assert "abc.def" not in sanitized
    assert "abc123" not in sanitized
    assert "hidden" not in sanitized
    assert "[REDACTED]" in sanitized
    assert len(sanitized) == 120


def test_run_command_uses_argument_vector_and_noninteractive_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass argv literally and disable prompts without a shell.

    :param monkeypatch: Pytest fixture replacing subprocess execution.

    :returns: None; assertions in the body validate the regression.
    """
    runtime = import_script_module("lib.python.core.runtime")
    captured = {}

    def fake_run(
        argv: Sequence[str],
        **kwargs: Union[str, int, bool, Path, Sequence[str], Mapping[str, str], None],
    ) -> subprocess.CompletedProcess[str]:
        """Capture subprocess argv/options and return a successful process.

        :param argv: Literal command vector passed by the runtime.
        :param **kwargs: Keyword arguments forwarded to the fake command boundary.
        :returns: Completed process carrying the fixture success output.

        """
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)

    result = runtime.run_command(["tool", "literal $(not-run)"])

    assert result.returncode == 0
    assert captured["argv"] == ("tool", "literal $(not-run)")
    assert captured["kwargs"].get("shell") is not True
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["env"]["GH_PROMPT_DISABLED"] == "1"
    assert captured["kwargs"]["env"]["GLAB_NO_PROMPT"] == "1"


def test_run_command_tail_keeps_only_bounded_stdout_tail() -> None:
    """Trace collection keeps recent lines without retaining full command output.
    :returns: None; assertions in the body validate the regression.
    """
    runtime = import_script_module("lib.python.core.runtime")

    result = runtime.run_command_tail(
        [
            sys.executable,
            "-c",
            "for index in range(12): print(f'line {index}')",
        ],
        max_lines=5,
        max_bytes=1000,
    )

    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        "line 7",
        "line 8",
        "line 9",
        "line 10",
        "line 11",
    ]


def test_run_command_tail_rejects_unbounded_limits() -> None:
    """Tail limits must stay positive so a trace cannot request full output.
    :returns: None; assertions in the body validate the regression.
    """
    runtime = import_script_module("lib.python.core.runtime")

    with pytest.raises(ValueError, match="tail limits"):
        runtime.run_command_tail(["tool"], max_lines=0)


def test_run_command_tail_times_out_after_child_closes_pipes_then_lingers() -> None:
    """A child that closes output pipes must still be reaped by the deadline.
    :returns: None; assertions in the body validate the regression.
    """
    runtime = import_script_module("lib.python.core.runtime")
    start = time.monotonic()

    result = runtime.run_command_tail(
        [
            sys.executable,
            "-c",
            "import os, time\nos.close(1)\nos.close(2)\ntime.sleep(2)\n",
        ],
        timeout=0.2,
        max_lines=5,
        max_bytes=1000,
    )

    assert result.returncode == 124
    assert time.monotonic() - start < 1.0


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected"),
    (
        (127, "", "missing_tool"),
        (124, "", "timeout"),
        (1, "HTTP 401 unauthorized", "authentication"),
        (1, "HTTP 403 forbidden", "authorization"),
        (1, "could not resolve host", "transport"),
        (1, "other failure", "command_failed"),
    ),
)
def test_error_class_maps_command_failures(
    returncode: int, stderr: str, expected: str
) -> None:
    """Map native exit and stderr patterns to stable failure classes.

    :param returncode: Process status for the selected failure case.
    :param stderr: Diagnostic text used by the classifier.
    :param expected: Machine-readable failure class asserted by the test.

    :returns: None; assertions in the body validate the regression.
    """
    runtime = import_script_module("lib.python.core.runtime")
    result = runtime.CommandResult(("tool",), returncode, "", stderr)

    assert runtime.error_class(result) == expected


def test_target_mutation_hardening_all_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise every target selection, routing, registry, and validation branch."""
    from argparse import Namespace
    from types import MappingProxyType

    target_mod = import_script_module("lib.python.core.target")
    endpoints = import_script_module("lib.python.core.endpoints")
    paths_mod = import_script_module("lib.python.core.paths")
    skill_root = paths_mod.SKILL_ROOT

    # 1. GitLabSelection.from_args and validate
    sel_pub = target_mod.GitLabSelection.from_args(
        Namespace(gitlab="public", gitlab_profile=None)
    )
    assert sel_pub == target_mod.GitLabSelection("public", None)
    sel_prof = target_mod.GitLabSelection.from_args(
        Namespace(gitlab=None, gitlab_profile="legacy")
    )
    assert sel_prof == target_mod.GitLabSelection(None, "legacy")
    assert target_mod.GitLabSelection.from_args(
        Namespace()
    ) == target_mod.GitLabSelection(None, None)

    sel_pub.validate()
    sel_prof.validate()
    with pytest.raises(target_mod.TargetError) as err_conf:
        target_mod.GitLabSelection("private", "legacy").validate()
    assert str(err_conf.value) == endpoints.GITLAB_SELECTOR_CONFLICT
    with pytest.raises(target_mod.TargetError) as err_unk:
        target_mod.GitLabSelection("bogus", None).validate()
    assert str(err_unk.value) == endpoints.GITLAB_SELECTOR_UNKNOWN

    # 2. GitLabRouting.parse, select, route_for, instance_required, pairing_unknown
    assert (
        target_mod.GitLabRouting.instance_required("gitlab_public")
        == "gitlab_public_target_required"
    )
    assert (
        target_mod.GitLabRouting.pairing_unknown("harbor")
        == "gitlab_routing_harbor_unknown"
    )
    default_routing = target_mod.GitLabRouting.parse(
        {}, {"gitlab_private": "gitlab_private"}
    )
    assert default_routing.default == endpoints.GITLAB_DEFAULT_INSTANCE
    assert (
        default_routing.routes["gitlab_private"].selected_by
        == endpoints.ROUTING_SELECTED_BY_DEFAULT
    )

    with pytest.raises(target_mod.TargetError) as err_rt_tbl:
        target_mod.GitLabRouting.parse(
            {"gitlab_routing": "bad"}, {"gitlab_private": "gitlab_private"}
        )
    assert (
        str(err_rt_tbl.value)
        == f"{endpoints.GITLAB_ROUTING_TABLE} must be a TOML table"
    )

    two_inst = {"gitlab_private": "gitlab_private", "gitlab_public": "gitlab.public"}
    parsed_explicit = target_mod.GitLabRouting.parse(
        {
            "kubernetes": {},
            "harbor": {},
            "gitlab_routing": {
                "default": "gitlab_public",
                "gitlab_private": {"kubernetes": "kubernetes", "harbor": "harbor"},
                "gitlab_public": {},
            },
        },
        two_inst,
    )
    assert parsed_explicit.default == "gitlab_public"
    assert (
        parsed_explicit.routes["gitlab_private"].selected_by
        == endpoints.ROUTING_SELECTED_BY_DEFAULT
    )
    assert (
        parsed_explicit.route_for("gitlab.public")
        == parsed_explicit.routes["gitlab_public"]
    )
    assert parsed_explicit.route_for("missing") is None

    parsed_implicit_default = target_mod.GitLabRouting.parse(
        {
            "gitlab_routing": {
                "gitlab_private": {},
                "gitlab_public": {},
            }
        },
        two_inst,
    )
    assert parsed_implicit_default.default == endpoints.GITLAB_DEFAULT_INSTANCE

    for bad_default in (123, "unknown"):
        with pytest.raises(target_mod.TargetError) as err_def:
            target_mod.GitLabRouting.parse(
                {
                    "gitlab_routing": {
                        "default": bad_default,
                        "gitlab_private": {},
                    }
                },
                {"gitlab_private": "gitlab_private"},
            )
        assert str(err_def.value) == endpoints.GITLAB_ROUTING_DEFAULT_UNKNOWN

    with pytest.raises(target_mod.TargetError) as err_row_unk:
        target_mod.GitLabRouting.parse(
            {"gitlab_routing": {"gitlab_private": {}, "gitlab_public": {}}},
            {"gitlab_private": "gitlab_private"},
        )
    assert str(err_row_unk.value) == endpoints.GITLAB_ROUTING_ROW_UNKNOWN

    with pytest.raises(target_mod.TargetError) as err_row_miss:
        target_mod.GitLabRouting.parse(
            {"gitlab_routing": {"gitlab_private": {}}},
            two_inst,
        )
    assert str(err_row_miss.value) == endpoints.GITLAB_ROUTING_ROW_MISSING

    with pytest.raises(target_mod.TargetError) as err_row_bad:
        target_mod.GitLabRouting.parse(
            {"gitlab_routing": {"gitlab_private": "bad"}},
            {"gitlab_private": "gitlab_private"},
        )
    assert "gitlab_routing.gitlab_private" in str(err_row_bad.value)

    # Pairing validation: wrong authority in data, missing from data, non-str in data
    for bad_pair_data, expected_pair_err in (
        (
            {
                "gitlab_private": {},
                "gitlab_routing": {"gitlab_private": {"kubernetes": "gitlab_private"}},
            },
            "gitlab_routing_kubernetes_unknown",
        ),
        (
            {
                "gitlab_routing": {"gitlab_private": {"harbor": "harbor"}},
            },
            "gitlab_routing_harbor_unknown",
        ),
        (
            {
                123: {},
                "gitlab_routing": {"gitlab_private": {"kubernetes": 123}},
            },
            "gitlab_routing_kubernetes_unknown",
        ),
    ):
        with pytest.raises(target_mod.TargetError) as err_pair:
            target_mod.GitLabRouting.parse(
                bad_pair_data, {"gitlab_private": "gitlab_private"}
            )
        assert str(err_pair.value) == expected_pair_err

    # GitLabRouting.select
    assert (
        parsed_implicit_default.select(
            target_mod.GitLabSelection("public", None)
        ).gitlab
        == "gitlab.public"
    )
    assert (
        parsed_implicit_default.select(
            target_mod.GitLabSelection("public", None)
        ).selected_by
        == "argv:--gitlab=public"
    )
    with pytest.raises(target_mod.TargetError) as err_req_inst:
        default_routing.select(target_mod.GitLabSelection("public", None))
    assert str(err_req_inst.value) == "gitlab_public_target_required"

    legacy_routing = target_mod.GitLabRouting.parse({}, {"gitlab_private": "gitlab"})
    assert (
        legacy_routing.select(target_mod.GitLabSelection(None, None)).selected_by
        == endpoints.ROUTING_SELECTED_BY_LEGACY
    )
    assert (
        default_routing.select(target_mod.GitLabSelection(None, None)).selected_by
        == endpoints.ROUTING_SELECTED_BY_DEFAULT
    )

    # 3. GitLabTarget.selection_source, Target methods, kubernetes_label
    gl_no_route = target_mod.GitLabTarget(
        url="https://gl.example.test", host="gl.example.test"
    )
    assert gl_no_route.selection_source("user:/t") == "user:/t"
    gl_with_route = target_mod.GitLabTarget(
        url="https://gl.example.test",
        host="gl.example.test",
        route=target_mod.GitLabRoute(
            "gitlab_private", None, None, "argv:--gitlab=private"
        ),
    )
    assert gl_with_route.selection_source("user:/t") == "user:/t;argv:--gitlab=private"

    reg_a = target_mod.RegistryTarget("https://a.example.test", "a.example.test")
    reg_b = target_mod.RegistryTarget("https://b.example.test", "b.example.test")
    empty_t = target_mod.Target(
        github=None,
        gitlab=None,
        kubernetes=None,
        registries=MappingProxyType({"a": reg_a, "b": reg_b}),
    )
    assert empty_t.registry_for("b.example.test") is reg_b
    assert empty_t.registry_for("missing.example.test") is None
    assert empty_t.selection_source("user:/t") == "user:/t"
    assert empty_t.selection_report() == {
        "target_file": None,
        "target_source": None,
        "target_selection": None,
    }

    populated_t = target_mod.Target(
        github=target_mod.GitHubTarget("github.example.test", "o/r"),
        gitlab=gl_with_route,
        kubernetes=target_mod.KubernetesTarget("ctx", "https://api.example.test", None),
        harbor=target_mod.HarborTarget(
            "https://h.example.test", "h.example.test", "proj"
        ),
        source_file=tmp_path / "t.toml",
        source_kind="user",
        target_reference="user:t.toml",
    )
    assert populated_t.selection_source("user:/t") == "user:/t;argv:--gitlab=private"
    assert populated_t.selection_report() == {
        "target_file": str(tmp_path / "t.toml"),
        "target_source": "user",
        "target_selection": "user:t.toml",
    }
    monkeypatch.setattr(target_mod, "TARGET_REPORT_KEYS", ("only_one",))
    with pytest.raises(ValueError):
        populated_t.selection_report()
    monkeypatch.undo()

    assert populated_t.require_github() is populated_t.github
    assert populated_t.require_gitlab() is populated_t.gitlab
    assert populated_t.require_kubernetes() is populated_t.kubernetes
    assert populated_t.require_harbor() is populated_t.harbor
    assert target_mod.kubernetes_label(populated_t) == "ctx -> https://api.example.test"

    for method_name, expected_msg in (
        ("require_github", "github_target_required"),
        ("require_gitlab", "gitlab_target_required"),
        ("require_kubernetes", "kubernetes_target_required"),
        ("require_harbor", "harbor_target_required"),
    ):
        with pytest.raises(target_mod.TargetError) as req_err:
            getattr(empty_t, method_name)()
        assert str(req_err.value) == expected_msg

    # 4. _table, _https_url, _optional_files, _optional_names, _optional_file, _optional_reference
    with pytest.raises(target_mod.TargetError) as tbl_err1:
        target_mod._table("bad", "sec", set())
    assert str(tbl_err1.value) == "sec must be a TOML table"
    with pytest.raises(target_mod.TargetError) as tbl_err2:
        target_mod._table({"b": 1, "a": 2}, "sec", set())
    assert str(tbl_err2.value) == "sec contains unsupported fields: a, b"

    assert target_mod._https_url("https://host.example.testX/", "k") == (
        "https://host.example.testX",
        "host.example.testx",
    )
    for bad_url in (
        "http://host.example.test",
        "https://",
        "https://localhost",
        "https://:pass@host.example.test",
        "https://host.example.test/path",
        "https://host.example.test?q=1",
        "https://host.example.test#frag",
    ):
        with pytest.raises(target_mod.TargetError) as url_err:
            target_mod._https_url(bad_url, "my.url")
        assert (
            str(url_err.value) == "my.url must be an HTTPS origin with a full hostname"
        )
    with pytest.raises(target_mod.TargetError) as port_err:
        target_mod._https_url("https://host.example.test:99999", "my.url")
    assert str(port_err.value) == "my.url has an invalid port"

    p1 = tmp_path / "k1.yaml"
    p2 = tmp_path / "k2.yaml"
    p1.write_text("a", encoding="utf-8")
    p2.write_text("b", encoding="utf-8")
    assert target_mod._optional_files({"k": [str(p1), str(p2)]}, "k", skill_root) == (
        p1.resolve(),
        p2.resolve(),
    )
    for bad_files, expected_files_err in (
        ("str", "k must be a nonempty list when supplied"),
        ([], "k must be a nonempty list when supplied"),
        ([123], "k entries must be nonempty paths"),
        (["   "], "k entries must be nonempty paths"),
        (["rel/file"], "k entries must be absolute paths"),
        ([str(p1), str(p1)], "k entries must be unique"),
    ):
        with pytest.raises(target_mod.TargetError) as fl_err:
            target_mod._optional_files({"k": bad_files}, "k", skill_root)
        assert str(fl_err.value) == expected_files_err
    with pytest.raises(target_mod.TargetError) as inside_fl_err:
        target_mod._optional_files(
            {"kubeconfigs": [str(skill_root / "x")]}, "kubeconfigs", skill_root
        )
    assert str(inside_fl_err.value).startswith("kubeconfigs ")

    assert target_mod._optional_names({}, "checks") == ()
    assert target_mod._optional_names({"checks": [" a ", "b"]}, "checks") == ("a", "b")
    for bad_names, expected_names_err in (
        ("str", "checks must be a nonempty list when supplied"),
        ([], "checks must be a nonempty list when supplied"),
        ([123], "checks entries must be nonempty strings"),
        (["   "], "checks entries must be nonempty strings"),
        (["a", " a "], "checks entries must be unique"),
    ):
        with pytest.raises(target_mod.TargetError) as nm_err:
            target_mod._optional_names({"checks": bad_names}, "checks")
        assert str(nm_err.value) == expected_names_err

    with pytest.raises(target_mod.TargetError) as of_err1:
        target_mod._optional_file({"tok": ""}, "tok", skill_root, name="sec")
    assert str(of_err1.value) == "sec.tok must be a nonempty path when supplied"
    with pytest.raises(target_mod.TargetError) as of_err2:
        target_mod._optional_file({"tok": 123}, "tok", skill_root, name=None)
    assert str(of_err2.value) == "tok must be a nonempty path when supplied"
    monkeypatch.chdir(tmp_path)
    assert (
        target_mod._optional_file(
            {"tok": "k1.yaml"}, "tok", skill_root, target_directory=None
        )
        == p1.resolve()
    )
    with pytest.raises(target_mod.TargetError) as of_inside:
        target_mod._optional_file(
            {"tok": str(skill_root / "x")}, "tok", skill_root, name="sec"
        )
    assert "sec.tok" in str(of_inside.value)

    assert target_mod._optional_reference({}, "project", "gl") is None
    assert target_mod._optional_reference({"project": 1}, "project", "gl") == "1"
    assert (
        target_mod._optional_reference({"project": " grp/proj "}, "project", "gl")
        == "grp/proj"
    )
    for bad_ref, expected_ref_err in (
        (True, "gl.project must be a path or positive numeric ID"),
        (1.5, "gl.project must be a path or positive numeric ID"),
        (0, "gl.project must be a positive numeric ID"),
        (-1, "gl.project must be a positive numeric ID"),
        ("   ", "gl.project must be a relative path or numeric ID"),
        ("/abs", "gl.project must be a relative path or numeric ID"),
        ("trail/", "gl.project must be a relative path or numeric ID"),
        ("https://host/p", "gl.project must be a relative path or numeric ID"),
        ("a b", "gl.project must be a relative path or numeric ID"),
    ):
        with pytest.raises(target_mod.TargetError) as ref_err:
            target_mod._optional_reference({"project": bad_ref}, "project", "gl")
        assert str(ref_err.value) == expected_ref_err

    # 5. _legacy_table, _declared_instances, _table_settings, _select_gitlab, _reject_nested
    with pytest.raises(target_mod.TargetError) as leg_err1:
        target_mod._legacy_table({"gitlab": "bad"})
    assert str(leg_err1.value) == "gitlab must be a table"
    assert (
        target_mod._legacy_table(
            {"gitlab": {"url": "https://a.b", "pub": {"url": "https://c.d"}}}
        )
        is not None
    )
    with pytest.raises(target_mod.TargetError) as leg_err2:
        target_mod._legacy_table({"gitlab": {"z": 1, "a": 2}})
    assert str(leg_err2.value) == "gitlab contains unsupported fields: a, z"

    with pytest.raises(target_mod.TargetError) as decl_dup:
        target_mod._declared_instances(
            {"gitlab": {"url": "https://a.b"}, "gitlab_private": {"url": "https://a.b"}}
        )
    assert str(decl_dup.value) == endpoints.GITLAB_PRIVATE_DECLARED_TWICE
    assert dict(target_mod._declared_instances({"gitlab_public": {}})) == {
        "gitlab_public": "gitlab_public"
    }
    assert dict(
        target_mod._declared_instances(
            {"gitlab": {endpoints.GITLAB_LEGACY_PUBLIC_KEY: {}}}
        )
    ) == {"gitlab_public": f"gitlab.{endpoints.GITLAB_LEGACY_PUBLIC_KEY}"}

    target_mod._reject_nested("not-dict", "gitlab_private")
    with pytest.raises(target_mod.TargetError) as nest_err:
        target_mod._reject_nested({"z": {}, "a": {}}, "gitlab_private")
    assert str(nest_err.value) == target_mod.NESTED_TABLE_DIAGNOSTIC.format(
        path="gitlab_private.a",
        parent="gitlab_private",
        child="a",
        advice=target_mod.GITLAB_INSTANCE_ADVICE,
    )

    with pytest.raises(target_mod.TargetError) as ts_nest:
        target_mod._table_settings({"gitlab_private": {"sub": {}}}, "gitlab_private")
    assert "gitlab_private.sub" in str(ts_nest.value)
    with pytest.raises(target_mod.TargetError) as ts_unk:
        target_mod._table_settings({"gitlab_private": {"bad": 1}}, "gitlab_private")
    assert "gitlab_private" in str(ts_unk.value)
    with pytest.raises(target_mod.TargetError) as ts_leg_bad:
        target_mod._table_settings({"gitlab": "bad"}, "gitlab")
    assert str(ts_leg_bad.value) == "gitlab must be a table"
    assert target_mod._table_settings(
        {"gitlab": {"public": {"url": "https://gitlab.com"}}}, "gitlab.public"
    ) == {"url": "https://gitlab.com"}
    with pytest.raises(target_mod.TargetError) as ts_pub_bad:
        target_mod._table_settings({"gitlab": {"public": {"bad": 1}}}, "gitlab.public")
    assert "gitlab.public" in str(ts_pub_bad.value)

    # _select_gitlab profile paths
    with pytest.raises(target_mod.TargetError) as sg_blank:
        target_mod._select_gitlab({}, target_mod.GitLabSelection(None, "   "))
    assert str(sg_blank.value) == endpoints.GITLAB_PROFILE_NAME_INVALID
    for sg_data, sg_prof in (
        ({}, "custom"),
        ({"gitlab": {"url": {}}}, "url"),
        ({"gitlab": {"url": "https://a.b"}}, "missing"),
    ):
        with pytest.raises(target_mod.TargetError) as sg_unk:
            target_mod._select_gitlab(
                sg_data, target_mod.GitLabSelection(None, sg_prof)
            )
        assert str(sg_unk.value) == endpoints.GITLAB_PROFILE_UNKNOWN

    sg_data_paired = {
        "kubernetes": {},
        "harbor": {},
        "gitlab": {
            endpoints.GITLAB_LEGACY_PUBLIC_KEY: {"url": "https://gitlab.com"},
            "alt": {"url": "https://alt.example.test"},
        },
        "gitlab_routing": {
            "gitlab_public": {"kubernetes": "kubernetes", "harbor": "harbor"},
        },
    }
    sg_tbl, sg_route = target_mod._select_gitlab(
        sg_data_paired,
        target_mod.GitLabSelection(None, endpoints.GITLAB_LEGACY_PUBLIC_KEY),
    )
    assert sg_tbl == {"url": "https://gitlab.com"}
    assert sg_route == target_mod.GitLabRoute(
        f"gitlab.{endpoints.GITLAB_LEGACY_PUBLIC_KEY}",
        "kubernetes",
        "harbor",
        f'argv:--gitlab-profile="{endpoints.GITLAB_LEGACY_PUBLIC_KEY}"',
    )
    sg_tbl2, sg_route2 = target_mod._select_gitlab(
        sg_data_paired, target_mod.GitLabSelection(None, "alt")
    )
    assert sg_tbl2 == {"url": "https://alt.example.test"}
    assert sg_route2 == target_mod.GitLabRoute(
        "gitlab.alt", None, None, 'argv:--gitlab-profile="alt"'
    )

    # 6. _parse_gitlab and _load_gitlab (deprecation logging)
    rt_priv = target_mod.GitLabRoute("gitlab_private", None, None, "default")
    with pytest.raises(target_mod.TargetError) as pg_url:
        target_mod._parse_gitlab(
            {"url": "http://bad.test"}, rt_priv, skill_root, target_directory=tmp_path
        )
    assert "gitlab_private.url" in str(pg_url.value)
    for bad_rid in (True, "1", 0, -1):
        with pytest.raises(target_mod.TargetError) as pg_rid:
            target_mod._parse_gitlab(
                {"url": "https://gl.example.test", "runner_id": bad_rid},
                rt_priv,
                skill_root,
                target_directory=tmp_path,
            )
        assert (
            str(pg_rid.value)
            == "gitlab_private.runner_id must be a positive numeric ID"
        )
    with pytest.raises(target_mod.TargetError) as pg_tok:
        target_mod._parse_gitlab(
            {"url": "https://gl.example.test", "token_file": ""},
            rt_priv,
            skill_root,
            target_directory=tmp_path,
        )
    assert "gitlab_private.token_file" in str(pg_tok.value)
    with pytest.raises(target_mod.TargetError) as pg_proj:
        target_mod._parse_gitlab(
            {"url": "https://gl.example.test", "project": "/bad"},
            rt_priv,
            skill_root,
            target_directory=tmp_path,
        )
    assert "gitlab_private.project" in str(pg_proj.value)
    with pytest.raises(target_mod.TargetError) as pg_grp:
        target_mod._parse_gitlab(
            {"url": "https://gl.example.test", "group": "/bad"},
            rt_priv,
            skill_root,
            target_directory=tmp_path,
        )
    assert "gitlab_private.group" in str(pg_grp.value)

    parsed_gl = target_mod._parse_gitlab(
        {
            "url": "https://gl.example.test",
            "project": "g/p",
            "group": "g",
            "runner_id": 1,
        },
        rt_priv,
        skill_root,
        target_directory=tmp_path,
    )
    assert parsed_gl.project == "g/p"
    assert parsed_gl.group == "g"
    assert parsed_gl.runner_id == 1

    log_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _spy_log(*a: object, **kw: object) -> None:
        log_calls.append((a, kw))

    monkeypatch.setattr(target_mod, "log_event", _spy_log)
    # Modern table: no deprecation log
    target_mod._load_gitlab(
        {"gitlab_private": {"url": "https://gl.example.test"}},
        target_mod.GitLabSelection(None, None),
        skill_root,
        target_directory=tmp_path,
    )
    assert log_calls == []

    # Legacy table with different bound_log_settings
    for log_cfg, expected_persist in (
        (Namespace(describe=False, dry_run=False), True),
        (Namespace(describe=True, dry_run=False), False),
        (Namespace(describe=False, dry_run=True), False),
        (Namespace(), True),
    ):
        log_calls.clear()
        monkeypatch.setattr(target_mod, "bound_log_settings", lambda c=log_cfg: c)
        target_mod._load_gitlab(
            {"gitlab": {"public": {"url": "https://gitlab.com"}}},
            target_mod.GitLabSelection(None, "public"),
            skill_root,
            target_directory=tmp_path,
        )
        assert len(log_calls) == 1
        args_l, kw_l = log_calls[0]
        assert args_l == (
            log_cfg,
            target_mod.GITLAB_DEPRECATION_COMPONENT,
            target_mod.GITLAB_DEPRECATION_EVENT,
            target_mod.GITLAB_DEPRECATION_STATUS,
        )
        assert kw_l["level"] == "warning"
        assert kw_l["persist"] is expected_persist
        assert kw_l["details"] == {
            target_mod.GITLAB_DEPRECATION_TABLE_KEY: "gitlab.public",
            endpoints.ROUTING_SELECTED_BY_KEY: 'argv:--gitlab-profile="public"',
            target_mod.GITLAB_DEPRECATION_REPLACEMENT_KEY: target_mod.GITLAB_REPLACEMENT,
        }

    # Non-legacy route selected while legacy [gitlab] also exists -> table key is "gitlab"
    log_calls.clear()
    monkeypatch.setattr(target_mod, "bound_log_settings", lambda: Namespace())
    target_mod._load_gitlab(
        {
            "gitlab": {"url": "https://priv.example.test"},
            "gitlab_public": {"url": "https://gitlab.com"},
        },
        target_mod.GitLabSelection("public", None),
        skill_root,
        target_directory=tmp_path,
    )
    assert (
        log_calls[0][1]["details"][target_mod.GITLAB_DEPRECATION_TABLE_KEY] == "gitlab"
    )

    # OSError in log_event is swallowed
    monkeypatch.setattr(
        target_mod,
        "log_event",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk")),
    )
    target_mod._load_gitlab(
        {"gitlab": {"url": "https://priv.example.test"}},
        target_mod.GitLabSelection(None, None),
        skill_root,
        target_directory=tmp_path,
    )
    monkeypatch.undo()

    # 7. _read_target_data, load_gitlab_target, select_gitlab_reference
    with pytest.raises(target_mod.TargetError) as rd_in:
        target_mod._read_target_data(skill_root / "target.toml", skill_root)
    assert str(rd_in.value).startswith("target file ")
    missing_path = tmp_path / "does-not-exist.toml"
    with pytest.raises(target_mod.TargetError) as rd_miss:
        target_mod._read_target_data(missing_path, skill_root)
    assert (
        str(rd_miss.value) == f"target file is unavailable or invalid: {missing_path}"
    )

    gl_tok = tmp_path / "gl.tok"
    gl_tok.write_text("tok\n", encoding="utf-8")
    gl_file = tmp_path / "gl-target.toml"
    gl_file.write_text(
        (
            '[gitlab]\nurl = "https://priv.example.test"\ntoken_file = "gl.tok"\n'
            '[gitlab.alt]\nurl = "https://alt.example.test"\n'
            '[gitlab_public]\nurl = "https://gitlab.com"\ntoken_file = "gl.tok"\n'
        ),
        encoding="utf-8",
    )
    gl_op_pub = target_mod.load_gitlab_target(gl_file, gitlab="public")
    assert gl_op_pub.gitlab.url == "https://gitlab.com"
    assert gl_op_pub.gitlab.token_file == gl_tok.resolve()
    assert gl_op_pub.source_file == gl_file.resolve()
    gl_op_alt = target_mod.load_gitlab_target(gl_file, gitlab_profile="alt")
    assert gl_op_alt.gitlab.url == "https://alt.example.test"

    gl_bad_tok = tmp_path / "gl-bad-tok.toml"
    gl_bad_tok.write_text(
        f'[gitlab_private]\nurl = "https://priv.example.test"\ntoken_file = "{skill_root / "x"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(target_mod.TargetError):
        target_mod.load_gitlab_target(gl_bad_tok)

    # select_gitlab_reference
    op_none = target_mod.GitLabOperationTarget(
        target_mod.GitLabTarget("https://gl.example.test", "gl.example.test"), gl_file
    )
    op_proj = target_mod.GitLabOperationTarget(
        target_mod.GitLabTarget(
            "https://gl.example.test", "gl.example.test", project="g/p"
        ),
        gl_file,
    )
    op_grp = target_mod.GitLabOperationTarget(
        target_mod.GitLabTarget(
            "https://gl.example.test", "gl.example.test", group="grp"
        ),
        gl_file,
    )
    op_both = target_mod.GitLabOperationTarget(
        target_mod.GitLabTarget(
            "https://gl.example.test", "gl.example.test", project="g/p", group="grp"
        ),
        gl_file,
    )
    with pytest.raises(target_mod.TargetError) as sr_conf:
        target_mod.select_gitlab_reference(op_none, project="g/p", group="grp")
    assert str(sr_conf.value) == "project_and_group_conflict"
    assert target_mod.select_gitlab_reference(op_none, project="g/p") == (
        "project",
        "g/p",
    )
    assert target_mod.select_gitlab_reference(op_none, group="grp") == ("group", "grp")
    with pytest.raises(target_mod.TargetError):
        target_mod.select_gitlab_reference(op_none, project="/bad")
    with pytest.raises(target_mod.TargetError):
        target_mod.select_gitlab_reference(op_none, group="/bad")
    assert target_mod.select_gitlab_reference(op_proj) == ("project", "g/p")
    assert target_mod.select_gitlab_reference(op_grp) == ("group", "grp")
    for bad_op in (op_none, op_both):
        with pytest.raises(target_mod.TargetError) as sr_one:
            target_mod.select_gitlab_reference(bad_op)
        assert str(sr_one.value) == "select_exactly_one_gitlab_project_or_group"

    # 8. _node_diagnostics, _node_pod_route, _absolute_path
    with pytest.raises(target_mod.TargetError) as nd_bad:
        target_mod._node_diagnostics("bad")
    assert "kubernetes.node_diagnostics" in str(nd_bad.value)
    with pytest.raises(target_mod.TargetError) as nd_ws:
        target_mod._node_diagnostics({"node": "node 1"})
    assert (
        str(nd_ws.value)
        == "kubernetes.node_diagnostics.node must not contain whitespace"
    )
    nd_min = target_mod._node_diagnostics({"node": "node-1"})
    assert nd_min.journal is None and nd_min.cilium is None
    with pytest.raises(target_mod.TargetError) as nd_jbad:
        target_mod._node_diagnostics({"node": "node-1", "journal": "bad"})
    assert "kubernetes.node_diagnostics.journal" in str(nd_jbad.value)
    with pytest.raises(target_mod.TargetError) as nd_jmiss:
        target_mod._node_diagnostics(
            {
                "node": "node-1",
                "journal": {
                    "namespace": "ns",
                    "selector": "app=j",
                    "container": "c",
                    "directory": "/var/log/j",
                },
            }
        )
    assert "kubernetes.node_diagnostics.journal" in str(nd_jmiss.value)
    for bad_field, bad_val in (
        ("directory", "rel/dir"),
        ("directory", "/var/../log"),
        ("directory", "/"),
        ("host_path", "rel/dir"),
    ):
        j_doc = {
            "namespace": "ns",
            "selector": "app=j",
            "container": "c",
            "directory": "/var/log/j",
            "host_path": "/host/log/j",
        }
        j_doc[bad_field] = bad_val
        with pytest.raises(target_mod.TargetError) as ap_err:
            target_mod._node_diagnostics({"node": "node-1", "journal": j_doc})
        assert (
            str(ap_err.value)
            == f"kubernetes.node_diagnostics.journal.{bad_field} must be an absolute directory"
        )
    nd_full = target_mod._node_diagnostics(
        {
            "node": "node-1",
            "journal": {
                "namespace": "ns",
                "selector": "app=j",
                "container": "c",
                "directory": "/var/log/j",
                "host_path": "/host/log/j",
            },
        }
    )
    assert nd_full.journal == target_mod.JournalPodRoute(
        pod=target_mod.NodePodRoute("ns", "app=j", "c"),
        directory="/var/log/j",
        host_path="/host/log/j",
    )

    with pytest.raises(target_mod.TargetError) as npr_bad:
        target_mod._node_pod_route("bad", "cilium")
    assert "kubernetes.node_diagnostics.cilium" in str(npr_bad.value)
    for miss_key in ("selector", "container"):
        route_doc = {"namespace": "ns", "selector": "app=c", "container": "cilium"}
        del route_doc[miss_key]
        with pytest.raises(target_mod.TargetError) as npr_miss:
            target_mod._node_pod_route(route_doc, "cilium")
        assert "kubernetes.node_diagnostics.cilium" in str(npr_miss.value)
    with pytest.raises(target_mod.TargetError) as npr_ws:
        target_mod._node_pod_route(
            {"namespace": "n s", "selector": "app=c", "container": "cilium"}, "cilium"
        )
    assert str(npr_ws.value) == "kubernetes.node_diagnostics.cilium has invalid name"

    # 9. _parse_github, _registry_credential_files, _parse_harbor, _parse_registry, _parse_registries, _parse_kubernetes
    with pytest.raises(target_mod.TargetError) as gh_bad:
        target_mod._parse_github("bad", skill_root, target_directory=tmp_path)
    assert "github" in str(gh_bad.value)
    for bad_host in ("gh.example/sub", "gh.example:443"):
        with pytest.raises(target_mod.TargetError) as gh_h:
            target_mod._parse_github(
                {"host": bad_host, "repository": "o/r"},
                skill_root,
                target_directory=tmp_path,
            )
        assert str(gh_h.value) == "github.host must be a full hostname"
    for bad_repo in ("o/", "a/b/c"):
        with pytest.raises(target_mod.TargetError) as gh_r:
            target_mod._parse_github(
                {"host": "github.example.test", "repository": bad_repo},
                skill_root,
                target_directory=tmp_path,
            )
        assert str(gh_r.value) == "github.repository must be owner/repository"
    with pytest.raises(target_mod.TargetError) as gh_arc_bad:
        target_mod._parse_github(
            {"host": "github.example.test", "repository": "o/r", "arc": "bad"},
            skill_root,
            target_directory=tmp_path,
        )
    assert "github.arc" in str(gh_arc_bad.value)
    gh_parsed = target_mod._parse_github(
        {
            "host": "github.example.test",
            "repository": "o/r",
            "arc": {"token_file": "gl.tok"},
            "required_checks": ["lint", "test"],
        },
        skill_root,
        target_directory=tmp_path,
    )
    assert gh_parsed.arc_token_file == gl_tok.resolve()
    assert gh_parsed.required_checks == ("lint", "test")

    for bad_cred in (
        {"username_file": "gl.tok"},
        {"credential_file": "gl.tok", "username_file": "gl.tok"},
        {},
    ):
        with pytest.raises(target_mod.TargetError) as cr_err:
            target_mod._registry_credential_files(
                bad_cred, "harbor", skill_root, target_directory=tmp_path
            )
        assert str(cr_err.value) == "harbor_credential_selection_invalid"

    with pytest.raises(target_mod.TargetError) as hb_bad:
        target_mod._parse_harbor("bad", skill_root, target_directory=tmp_path)
    assert "harbor" in str(hb_bad.value)
    with pytest.raises(target_mod.TargetError) as hb_url:
        target_mod._parse_harbor(
            {"url": "http://bad.test", "project": "p", "credential_file": str(gl_tok)},
            skill_root,
            target_directory=tmp_path,
        )
    assert str(hb_url.value).startswith("harbor.url ")
    with pytest.raises(target_mod.TargetError) as hb_cr:
        target_mod._parse_harbor(
            {"url": "https://h.example.test", "project": "p"},
            skill_root,
            target_directory=tmp_path,
        )
    assert str(hb_cr.value) == "harbor_credential_selection_invalid"
    with pytest.raises(target_mod.TargetError) as hb_rt:
        target_mod._parse_harbor(
            {
                "url": "https://h.example.test",
                "project": "p",
                "credential_file": str(gl_tok),
                "reference_toolbox": "",
            },
            skill_root,
            target_directory=tmp_path,
        )
    assert "harbor" in str(hb_rt.value)
    hb_ok = target_mod._parse_harbor(
        {
            "url": "https://h.example.test/",
            "project": "p",
            "credential_file": "gl.tok",
            "reference_toolbox": "tb:1",
        },
        skill_root,
        target_directory=tmp_path,
    )
    assert hb_ok.url == "https://h.example.test"
    assert hb_ok.host == "h.example.test"
    assert hb_ok.reference_toolbox == "tb:1"

    assert target_mod._parse_registries(
        None, skill_root, target_directory=tmp_path
    ) == MappingProxyType({})
    assert target_mod._parse_registries(
        "non-empty", skill_root, target_directory=tmp_path
    ) == MappingProxyType({})
    assert target_mod._parse_registries(
        {}, skill_root, target_directory=tmp_path
    ) == MappingProxyType({})
    with pytest.raises(target_mod.TargetError) as regs_bad_field:
        target_mod._parse_registries(
            {"quay": {"bad": 1}}, skill_root, target_directory=tmp_path
        )
    assert str(regs_bad_field.value).startswith("registry.quay ")
    for bad_reg_name in ("bad name", 123):
        with pytest.raises(target_mod.TargetError) as rn_err:
            target_mod._parse_registries(
                {bad_reg_name: {}}, skill_root, target_directory=tmp_path
            )
        assert str(rn_err.value) == "registry_profile_name_invalid"
    with pytest.raises(target_mod.TargetError) as rp_err:
        target_mod._parse_registry("quay", "bad", skill_root, target_directory=tmp_path)
    assert str(rp_err.value) == "registry_profile_invalid"
    with pytest.raises(target_mod.TargetError) as rp_unk:
        target_mod._parse_registry(
            "quay", {"bad": 1}, skill_root, target_directory=tmp_path
        )
    assert "registry.quay" in str(rp_unk.value)
    with pytest.raises(target_mod.TargetError) as rp_url:
        target_mod._parse_registry(
            "quay",
            {"url": "http://bad.test", "credential_file": str(gl_tok)},
            skill_root,
            target_directory=tmp_path,
        )
    assert "registry.quay.url" in str(rp_url.value)
    with pytest.raises(target_mod.TargetError) as rp_miss_url:
        target_mod._parse_registry(
            "quay",
            {"credential_file": str(gl_tok)},
            skill_root,
            target_directory=tmp_path,
        )
    assert "registry" in str(rp_miss_url.value)
    with pytest.raises(target_mod.TargetError) as rp_cr:
        target_mod._parse_registry(
            "quay",
            {"url": "https://quay.example.test"},
            skill_root,
            target_directory=tmp_path,
        )
    assert str(rp_cr.value) == "registry_credential_selection_invalid"
    with pytest.raises(target_mod.TargetError):
        target_mod._parse_registry(
            "quay",
            {
                "url": "https://quay.example.test",
                "credential_file": str(skill_root / "x"),
            },
            skill_root,
            target_directory=tmp_path,
        )
    regs_ok = target_mod._parse_registries(
        {"quay": {"url": "https://quay.example.test/", "credential_file": "gl.tok"}},
        skill_root,
        target_directory=tmp_path,
    )
    assert regs_ok["quay"].url == "https://quay.example.test"
    assert regs_ok["quay"].host == "quay.example.test"
    assert regs_ok["quay"].credential_file == gl_tok.resolve()

    with pytest.raises(target_mod.TargetError) as k8s_bad:
        target_mod._parse_kubernetes("bad", skill_root)
    assert "kubernetes" in str(k8s_bad.value)
    with pytest.raises(target_mod.TargetError) as k8s_srv:
        target_mod._parse_kubernetes(
            {"context": "ctx", "server": "http://bad.test"}, skill_root
        )
    assert str(k8s_srv.value).startswith("kubernetes.server ")
    k8s_kc = target_mod._parse_kubernetes(
        {"context": "ctx", "server": "https://api.example.test", "kubeconfig": str(p1)},
        skill_root,
    )
    assert k8s_kc.kubeconfig == p1.resolve()
    with pytest.raises(target_mod.TargetError) as k8s_both:
        target_mod._parse_kubernetes(
            {
                "context": "ctx",
                "server": "https://api.example.test",
                "kubeconfig": str(p1),
                "kubeconfigs": [str(p2)],
            },
            skill_root,
        )
    assert (
        str(k8s_both.value) == "declare kubernetes.kubeconfig or kubeconfigs, not both"
    )

    # 10. _select_surfaces, _legacy_compat, _routed_tables, load_target
    with pytest.raises(target_mod.TargetError) as ss_unk:
        target_mod._select_surfaces({"z": {}, "a": {}}, (), ("github",))
    assert str(ss_unk.value) == "target contains unsupported tables: a, z"
    with pytest.raises(target_mod.TargetError) as ss_miss:
        target_mod._select_surfaces({}, ("gitlab", "github"), ())
    assert str(ss_miss.value) == target_mod.MISSING_AUTHORITY_TABLES + "github, gitlab"
    assert target_mod._select_surfaces({"github": {}}, (), ("github", "gitlab")) == (
        "github",
    )
    with pytest.raises(target_mod.TargetError) as ss_empty:
        target_mod._select_surfaces({}, (), ("github",))
    assert (
        str(ss_empty.value)
        == "target has no configured authority tables for this command"
    )

    assert (
        target_mod._legacy_compat(
            {"gitlab_routing": {}}, target_mod.GitLabSelection(None, None), None
        )
        is False
    )
    assert (
        target_mod._legacy_compat({}, target_mod.GitLabSelection("private", None), None)
        is False
    )
    assert (
        target_mod._legacy_compat({}, target_mod.GitLabSelection(None, None), None)
        is True
    )
    gl_pub_target = target_mod.GitLabTarget(
        "https://gitlab.com",
        "gitlab.com",
        route=target_mod.GitLabRoute("gitlab_public", None, None, "default"),
    )
    assert (
        target_mod._legacy_compat(
            {"gitlab_public": {}}, target_mod.GitLabSelection(None, None), gl_pub_target
        )
        is False
    )

    with pytest.raises(target_mod.TargetError) as rt_err_both:
        target_mod._routed_tables(
            target_mod.GitLabRoute("gitlab_private", None, None, "default"),
            ("kubernetes", "harbor"),
            legacy_compat=True,
        )
    assert (
        str(rt_err_both.value)
        == target_mod.MISSING_AUTHORITY_TABLES + "harbor, kubernetes"
    )
    assert (
        target_mod._routed_tables(
            target_mod.GitLabRoute("gitlab_private", None, "harbor_custom", "default"),
            ("harbor",),
            legacy_compat=False,
        )["harbor"]
        == "harbor_custom"
    )

    for bad_req, bad_opt in (
        ((), ()),
        (("github", "github"), ()),
        (("bogus",), ()),
    ):
        with pytest.raises(target_mod.TargetError) as lt_surf:
            target_mod.load_target(
                gl_file, required_surfaces=bad_req, optional_surfaces=bad_opt
            )
        assert str(lt_surf.value) == "required_target_surfaces_invalid"

    gh_only_file = tmp_path / "gh-only.toml"
    gh_only_file.write_text(
        '[github]\nhost = "github.example.test"\nrepository = "o/r"\n',
        encoding="utf-8",
    )
    for bad_gl_kw in ({"gitlab": "private"}, {"gitlab_profile": "alt"}):
        with pytest.raises(target_mod.TargetError) as lt_req_gl:
            target_mod.load_target(
                gh_only_file, required_surfaces=("github",), **bad_gl_kw
            )
        assert str(lt_req_gl.value) == endpoints.GITLAB_SELECTION_REQUIRES_GITLAB

    routed_missing_k8s = tmp_path / "routed-miss.toml"
    routed_missing_k8s.write_text(
        (
            '[gitlab_private]\nurl = "https://priv.example.test"\n'
            '[kubernetes]\ncontext = "c"\nserver = "https://api.example.test"\n'
            "[gitlab_routing]\ngitlab_private = {}\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(target_mod.TargetError) as lt_rt_miss:
        target_mod.load_target(
            routed_missing_k8s, required_surfaces=("gitlab", "kubernetes")
        )
    assert str(lt_rt_miss.value) == target_mod.MISSING_AUTHORITY_TABLES + "kubernetes"

    pub_unrouted_k8s = tmp_path / "pub-unrouted.toml"
    pub_unrouted_k8s.write_text(
        (
            f'[gitlab.{endpoints.GITLAB_LEGACY_PUBLIC_KEY}]\nurl = "https://gitlab.com"\n'
            '[kubernetes]\ncontext = "c"\nserver = "https://api.example.test"\n'
        ),
        encoding="utf-8",
    )
    with pytest.raises(target_mod.TargetError) as lt_pub_miss:
        target_mod.load_target(
            pub_unrouted_k8s,
            required_surfaces=("gitlab", "kubernetes"),
            gitlab_profile=endpoints.GITLAB_LEGACY_PUBLIC_KEY,
        )
    assert str(lt_pub_miss.value) == target_mod.MISSING_AUTHORITY_TABLES + "kubernetes"

    reg_file = tmp_path / "reg-target.toml"
    reg_file.write_text(
        '[registry.quay]\nurl = "https://quay.example.test"\ncredential_file = "gl.tok"\n',
        encoding="utf-8",
    )
    loaded_reg = target_mod.load_target(reg_file, required_surfaces=("registry",))
    assert loaded_reg.active_surfaces == ("registry",)
    assert loaded_reg.registries["quay"].host == "quay.example.test"
    assert loaded_reg.registries["quay"].credential_file == gl_tok.resolve()

    reg_bad_file = tmp_path / "reg-bad.toml"
    reg_bad_file.write_text(
        f'[registry.quay]\nurl = "https://quay.example.test"\ncredential_file = "{skill_root / "x"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(target_mod.TargetError):
        target_mod.load_target(reg_bad_file, required_surfaces=("registry",))
