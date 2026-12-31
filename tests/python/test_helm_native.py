"""Bounded public Helm chart retrieval and checksum enforcement."""

from __future__ import annotations

import json
import math
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest
from conftest import import_script_module

HELM = import_script_module("lib.python.core.helm.native")
KUBERNETES = import_script_module("lib.python.core.kubernetes.kubernetes")
RUNTIME = import_script_module("lib.python.core.runtime")
SOURCES = import_script_module("lib.python.access.sources")
ARCHIVE = b"exact chart archive bytes"
DIGEST = sha256(ARCHIVE).hexdigest()
BASELINE = MappingProxyType(
    {
        "url": "https://charts.example.test/approved-2.20.1.tgz",
        "sha256": DIGEST,
        "timeout": 8,
    }
)


def _bound_service(timeout: float = 30.0) -> object:
    sources = SOURCES.Sources(
        github="test",
        gitlab="test",
        kubernetes="test",
        execution_host="test",
        kubeconfig_files=("/tmp/fake.kubeconfig",),
        kubeconfig_digests=("a" * 64,),
    )
    target = SimpleNamespace(
        sources=sources,
        kubeconfig="/tmp/fake.kubeconfig",
        context="demo-ctx",
    )
    return SimpleNamespace(target=target, timeout=timeout)


@pytest.mark.parametrize(
    ("field", "value", "dispatched"),
    [
        (None, None, True),
        ("url", "http://charts.example.test/chart.tgz", False),
        ("sha256", "0" * 64, True),
    ],
)
def test_chart_pull_requires_immutable_archive(monkeypatch, field, value, dispatched):
    args = dict(BASELINE)
    if field is not None:
        args[field] = value
    workspaces = []

    def native_pull(argv, *, timeout, env):
        assert argv[:4] == ("helm", "pull", BASELINE["url"], "--destination")
        assert timeout == BASELINE["timeout"]
        workspace = Path(argv[4])
        workspaces.append(workspace)
        assert Path(env["HELM_REGISTRY_CONFIG"]).is_relative_to(workspace)
        assert Path(env["DOCKER_CONFIG"]).is_relative_to(workspace)
        (workspace / "approved-2.20.1.tgz").write_bytes(ARCHIVE)
        return RUNTIME.CommandResult(argv, 0, "", "")

    monkeypatch.setattr(HELM, "run_command_bounded", native_pull)
    if field is None:
        with HELM.pull_verified_chart(**args) as chart:
            assert chart.path.read_bytes() == ARCHIVE
            assert chart.sha256 == BASELINE["sha256"]
        assert not chart.path.exists()
    else:
        with pytest.raises(HELM.HelmError), HELM.pull_verified_chart(**args):
            pytest.fail("An unverified archive was yielded")
    assert len(workspaces) == int(dispatched)
    assert not any(workspace.exists() for workspace in workspaces)


def test_public_archive_validation_and_pull_environment(tmp_path: Path) -> None:
    """Validate public chart URLs, digests, and isolated Helm pull env."""
    with pytest.raises(HELM.HelmError) as digest_err:
        HELM._require_chart_digest("A" * 64)
    assert str(digest_err.value) == "helm_chart_digest_invalid"

    assert (
        HELM._public_archive_name("https://charts.example.test:1/sub/approved-1.0.tgz")
        == "approved-1.0.tgz"
    )
    bad_urls = [
        "https://charts.example.test/sub\x07dir/chart.tgz",
        "https://charts.example.test/sub dir/chart.tgz",
        "https://charts.example.test/chart.tgz\n",
        "https://charts.example.test/chart 1.tgz",
        "https://charts.example.test:99999/chart.tgz",
        "https://charts.example.test:0/chart.tgz",
        "https://charts.example.test",
        "http://charts.example.test/chart.tgz",
        "https:///chart.tgz",
        "https://user@charts.example.test/chart.tgz",
        "https://charts.example.test/chart.tgz?a=1",
        "https://charts.example.test/chart.tgz#frag",
        "https://charts.example.test/chart.zip",
    ]
    for url in bad_urls:
        with pytest.raises(HELM.HelmError) as url_err:
            HELM._public_archive_name(url)
        assert str(url_err.value) == "helm_chart_url_invalid"

    env = HELM._public_pull_environment(tmp_path)
    expected_env = {
        **HELM._ENVIRONMENT_OVERRIDES,
        "HELM_CACHE_HOME": str(tmp_path / "cache"),
        "HELM_CONFIG_HOME": str(tmp_path / "config"),
        "HELM_CONTENT_CACHE": str(tmp_path / "cache" / "content"),
        "HELM_DATA_HOME": str(tmp_path / "data"),
        "HELM_PLUGINS": str(tmp_path / "data" / "plugins"),
        "HELM_REGISTRY_CONFIG": str(tmp_path / "config" / "registry.json"),
        "HELM_REPOSITORY_CACHE": str(tmp_path / "cache" / "repository"),
        "HELM_REPOSITORY_CONFIG": str(tmp_path / "config" / "repositories.yaml"),
        "DOCKER_CONFIG": str(tmp_path / "config" / "docker"),
        "REGISTRY_AUTH_FILE": None,
        "KUBECONFIG": str(tmp_path / "config" / "kubeconfig"),
    }
    assert env == expected_env


def test_verified_chart_snapshot_and_pull_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise VerifiedChart snapshot boundaries and pull error paths."""
    missing = HELM.VerifiedChart(tmp_path / "missing.tgz", DIGEST)
    with pytest.raises(HELM.HelmError) as exc, missing.snapshot():
        pass
    assert str(exc.value) == "helm_chart_archive_unavailable"

    archive_path = tmp_path / "chart.tgz"
    archive_path.write_bytes(ARCHIVE)
    monkeypatch.setattr(HELM, "_MAX_ARCHIVE_BYTES", len(ARCHIVE))
    with HELM.VerifiedChart(archive_path, DIGEST).snapshot() as snap:
        assert snap.name == "chart.tgz"
        assert snap.parent.name.startswith("ci-skills-helm-")
        assert snap.read_bytes() == ARCHIVE

    archive_path.write_bytes(ARCHIVE + b"x")
    with (
        pytest.raises(HELM.HelmError) as big_err,
        HELM.VerifiedChart(archive_path, sha256(ARCHIVE + b"x").hexdigest()).snapshot(),
    ):
        pass
    assert str(big_err.value) == "helm_chart_archive_too_large"

    monkeypatch.setattr(HELM, "_MAX_ARCHIVE_BYTES", 1024)
    archive_path.write_bytes(ARCHIVE)

    def _boom_write(_self: Path, _data: bytes) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", _boom_write)
    with (
        pytest.raises(HELM.HelmError) as write_err,
        HELM.VerifiedChart(archive_path, DIGEST).snapshot(),
    ):
        pass
    assert str(write_err.value) == "helm_chart_snapshot_unavailable"
    monkeypatch.undo()

    for bad_timeout in (0, -1, math.nan, math.inf):
        with (
            pytest.raises(HELM.HelmError) as t_err,
            HELM.pull_verified_chart(BASELINE["url"], DIGEST, timeout=bad_timeout),
        ):
            pass
        assert str(t_err.value) == "helm_timeout_invalid"

    monkeypatch.setattr(
        HELM,
        "run_command_bounded",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no helm")),
    )
    with (
        pytest.raises(HELM.HelmError) as os_err,
        HELM.pull_verified_chart(BASELINE["url"], DIGEST, timeout=5),
    ):
        pass
    assert str(os_err.value) == "helm_command_unavailable"

    monkeypatch.setattr(
        HELM,
        "run_command_bounded",
        lambda argv, **_kw: RUNTIME.CommandResult(argv, 1, "", "boom"),
    )
    with (
        pytest.raises(HELM.HelmError) as rc_err,
        HELM.pull_verified_chart(BASELINE["url"], DIGEST, timeout=5),
    ):
        pass
    assert str(rc_err.value) == "helm_pull_command_failed"

    def _symlink_pull(argv, **_kw):
        ws = Path(argv[4])
        (ws / "approved-2.20.1.tgz").symlink_to(archive_path)
        return RUNTIME.CommandResult(argv, 0, "", "")

    monkeypatch.setattr(HELM, "run_command_bounded", _symlink_pull)
    with (
        pytest.raises(HELM.HelmError) as sym_err,
        HELM.pull_verified_chart(BASELINE["url"], DIGEST, timeout=5),
    ):
        pass
    assert str(sym_err.value) == "helm_pulled_chart_missing"


def test_helm_client_init_deadline_selection_run_and_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise HelmClient initialization, budgets, validation, _run, and _verify_target."""
    bad_targets = [
        SimpleNamespace(target=SimpleNamespace(sources="not-sources"), timeout=10.0),
        SimpleNamespace(
            target=SimpleNamespace(
                sources=SOURCES.Sources(
                    github="test",
                    gitlab="test",
                    kubernetes="test",
                    execution_host="test",
                    kubeconfig_files=(),
                    kubeconfig_digests=(),
                )
            ),
            timeout=10.0,
        ),
        SimpleNamespace(
            target=SimpleNamespace(
                sources=SOURCES.Sources(
                    github="test",
                    gitlab="test",
                    kubernetes="test",
                    execution_host="test",
                    kubeconfig_files=("/a", "/b"),
                    kubeconfig_digests=("c" * 64,),
                )
            ),
            timeout=10.0,
        ),
    ]
    for svc in bad_targets:
        with pytest.raises(HELM.HelmError) as init_err:
            HELM.HelmClient(svc)  # type: ignore[arg-type]
        assert str(init_err.value) == "helm_kubeconfig_binding_required"

    clock = [100.0]
    monkeypatch.setattr(HELM.time, "monotonic", lambda: clock[0])
    client = HELM.HelmClient(_bound_service(timeout=20.0))  # type: ignore[arg-type]
    assert client._deadline(None) == 120.0
    assert client._deadline(0.5) == 100.5
    assert client._deadline(5.0) == 105.0
    assert client._deadline(40.0) == 120.0
    assert HELM.HelmClient(_bound_service(timeout=0.5))._deadline(None) == 100.5  # type: ignore[arg-type]
    for bad in (0, -2, math.nan, math.inf):
        with pytest.raises(HELM.HelmError) as d_err:
            client._deadline(bad)
        assert str(d_err.value) == "helm_timeout_invalid"

    for bad_svc_timeout in (0, -1, math.nan, math.inf):
        bad_client = HELM.HelmClient(_bound_service(timeout=bad_svc_timeout))  # type: ignore[arg-type]
        with pytest.raises(HELM.HelmError) as d_err:
            bad_client._deadline(None)
        assert str(d_err.value) == "helm_timeout_invalid"

    assert client._remaining(105.0) == 5.0
    for expired in (100.0, 99.0):
        with pytest.raises(HELM.HelmError) as r_err:
            client._remaining(expired)
        assert str(r_err.value) == "helm_timeout"

    client._validate_selection("a" * 53, "b" * 63)
    for bad_rel in ("", "A", "-bad", "a" * 54):
        with pytest.raises(HELM.HelmError) as sel_err:
            client._validate_selection(bad_rel, "valid-ns")
        assert str(sel_err.value) == "helm_release_name_invalid"
    for bad_ns in ("", "B", "bad-", "b" * 64):
        with pytest.raises(HELM.HelmError) as sel_err:
            client._validate_selection("valid-rel", bad_ns)
        assert str(sel_err.value) == "helm_namespace_invalid"

    captured_calls: list[dict[str, object]] = []

    def _fake_kubectl_argv(target: object) -> list[str]:
        assert target is client._kubernetes.target
        return [
            "kubectl",
            "--kubeconfig",
            "/tmp/fake.kubeconfig",
            "--request-timeout",
            "10s",
            "--context",
            "demo-ctx",
        ]

    def _fake_k8s_env(target: object) -> dict[str, str]:
        assert target is client._kubernetes.target
        return {"KUBE_EXTRA": "1"}

    monkeypatch.setattr(HELM, "kubectl_argv", _fake_kubectl_argv)
    monkeypatch.setattr(HELM, "kubernetes_env", _fake_k8s_env)

    def _fake_run(command, *, timeout, env, input_data=None):
        captured_calls.append(
            {
                "command": list(command),
                "timeout": timeout,
                "env": dict(env),
                "input_data": input_data,
            }
        )
        return RUNTIME.CommandResult(tuple(command), 0, "ok", "")

    monkeypatch.setattr(HELM, "run_command_bounded", _fake_run)
    launches: list[int] = []
    res = client._run(
        "ns-1",
        "status",
        "rel-1",
        deadline=100.0002,
        values=b"{}",
        native_timeout=True,
        on_dispatch=lambda: launches.append(len(captured_calls)),
    )
    assert launches == [0]
    assert res.stdout == "ok"
    assert captured_calls[0]["command"] == [
        "helm",
        "--kubeconfig",
        "/tmp/fake.kubeconfig",
        "--request-timeout",
        "10s",
        "--kube-context",
        "demo-ctx",
        "--namespace",
        "ns-1",
        "status",
        "rel-1",
        "--timeout",
        "1ms",
    ]
    assert captured_calls[0]["timeout"] == pytest.approx(0.0002)
    assert captured_calls[0]["env"] == {
        "KUBE_EXTRA": "1",
        **HELM._ENVIRONMENT_OVERRIDES,
    }
    assert captured_calls[0]["input_data"] == b"{}"

    monkeypatch.setattr(
        HELM,
        "kubernetes_env",
        lambda t: None if t is client._kubernetes.target else {"BAD": "1"},
    )
    client._run("ns-1", "history", "rel-1", deadline=102.5, native_timeout=True)
    assert captured_calls[1]["command"][-2:] == ["--timeout", "2500ms"]
    assert captured_calls[1]["timeout"] == pytest.approx(2.5)
    assert captured_calls[1]["env"] == dict(HELM._ENVIRONMENT_OVERRIDES)

    client._run("ns-1", "history", "rel-1", deadline=102.5)
    assert "--timeout" not in captured_calls[2]["command"]
    assert captured_calls[2]["timeout"] == pytest.approx(2.5)

    monkeypatch.setattr(
        HELM,
        "run_command_bounded",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("exec failed")),
    )
    with pytest.raises(HELM.HelmError) as run_err:
        client._run("ns-1", "history", "rel-1", deadline=105.0)
    assert str(run_err.value) == "helm_command_unavailable"

    verified_timeouts: list[int] = []

    class _FakeKube:
        def __init__(self, target, *, timeout: int) -> None:
            assert target is client._kubernetes.target
            verified_timeouts.append(timeout)

        def verify(self) -> None:
            verified_timeouts.append(-1)

    monkeypatch.setattr(HELM, "KubernetesService", _FakeKube)
    with pytest.raises(HELM.HelmError) as v_err:
        client._verify_target(101.9)
    assert str(v_err.value) == "helm_timeout"
    client._verify_target(102.0)
    client._verify_target(110.0)
    assert verified_timeouts == [1, -1, 5, -1]


def test_helm_client_status_values_render_install_upgrade_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise all high-level HelmClient operations and failure branches."""
    clock = [50.0]
    monkeypatch.setattr(HELM.time, "monotonic", lambda: clock[0])
    client = HELM.HelmClient(_bound_service(timeout=30.0))  # type: ignore[arg-type]
    verify_calls: list[float] = []
    monkeypatch.setattr(client, "_verify_target", lambda d: verify_calls.append(d))

    archive = tmp_path / "demo.tgz"
    archive.write_bytes(ARCHIVE)
    chart = HELM.VerifiedChart(archive, DIGEST)

    # _status / status
    run_queue: list[RUNTIME.CommandResult] = []
    run_log: list[tuple[str, tuple[str, ...], float, bytes | None, bool]] = []

    def _fake_run(
        namespace, *args, deadline, values=None, native_timeout=False, on_dispatch=None
    ):
        if on_dispatch is not None:
            assert args[0] == "install"
            on_dispatch()
        run_log.append((namespace, args, deadline, values, native_timeout))
        return run_queue.pop(0)

    monkeypatch.setattr(client, "_run", _fake_run)

    run_queue.append(
        RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found\n")
    )
    assert client.status("rel-a", "ns-a", timeout=10.0) is None
    assert verify_calls[-1] == 60.0
    assert run_log[-1] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        60.0,
        None,
        False,
    )

    # rc=1 with stdout or wrong stderr or rc=2 must NOT return None.
    for bad_rc, out, err in (
        (1, "unexpected", "Error: release: not found"),
        (1, "", "Error: other"),
        (2, "", "Error: release: not found"),
    ):
        run_queue.append(RUNTIME.CommandResult(("helm",), bad_rc, out, err))
        with pytest.raises(HELM.HelmError) as st_err:
            client.status("rel-a", "ns-a")
        assert str(st_err.value) == "helm_history_command_failed"

    for bad_stdout in (
        "not-json",
        "{}",
        "[]",
        json.dumps(
            [
                {"revision": 1, "status": "deployed"},
                {"revision": 2, "status": "deployed"},
            ]
        ),
        json.dumps([{"revision": True, "status": "deployed"}]),
        json.dumps([{"revision": 0, "status": "deployed"}]),
        json.dumps([{"revision": 1, "status": ""}]),
        json.dumps([{"revision": 1, "status": 5}]),
        json.dumps([{"revision": 1, "status": "deployed", "chart": 99}]),
        json.dumps([{"revision": 1}]),
    ):
        run_queue.append(RUNTIME.CommandResult(("helm",), 0, bad_stdout, ""))
        with pytest.raises(HELM.HelmError) as st_err:
            client.status("rel-a", "ns-a")
        assert str(st_err.value) == "helm_history_invalid_response"

    run_queue.append(
        RUNTIME.CommandResult(
            ("helm",), 0, json.dumps([{"revision": 1, "status": "deployed"}]), ""
        )
    )
    rel_no_chart = client.status("rel-a", "ns-a")
    assert rel_no_chart == HELM.HelmRelease("rel-a", "ns-a", 1, "deployed", "")
    assert rel_no_chart.chart == ""

    run_queue.append(
        RUNTIME.CommandResult(
            ("helm",),
            0,
            json.dumps([{"revision": 2, "status": "deployed", "chart": "arc-0.15.1"}]),
            "",
        )
    )
    rel_with_chart = client.status("rel-a", "ns-a")
    assert rel_with_chart == HELM.HelmRelease(
        "rel-a", "ns-a", 2, "deployed", "arc-0.15.1"
    )
    assert rel_with_chart.chart == "arc-0.15.1"

    # values_match
    for bad_rel in (
        HELM.HelmRelease("BAD", "ns-a", 1, "deployed"),
        HELM.HelmRelease("rel-a", "ns-a", True, "deployed"),  # type: ignore[arg-type]
        HELM.HelmRelease("rel-a", "ns-a", 0, "deployed"),
    ):
        with pytest.raises(HELM.HelmError) as vm_err:
            client.values_match(bad_rel, {"a": 1})
        assert str(vm_err.value) in {
            "helm_release_name_invalid",
            "helm_values_revision_invalid",
        }

    valid_rel = HELM.HelmRelease("rel-a", "ns-a", 1, "deployed")
    for bad_values in (
        ["not-mapping"],
        {1: "non-str-key"},
        {"a": math.nan},
        {"a": object()},
    ):
        with pytest.raises(HELM.HelmError) as vm_err:
            client.values_match(valid_rel, bad_values)  # type: ignore[arg-type]
        assert str(vm_err.value) == "helm_values_invalid"

    # Exercise json.dumps allow_nan=False and except-clause error message directly.
    orig_is_json = HELM.is_json_value
    orig_copy = HELM.copy_json_object
    monkeypatch.setattr(HELM, "is_json_value", lambda _v: True)
    monkeypatch.setattr(HELM, "copy_json_object", lambda v: v)
    with pytest.raises(HELM.HelmError) as vm_err:
        client.values_match(valid_rel, {"a": math.nan})
    assert str(vm_err.value) == "helm_values_invalid"
    monkeypatch.setattr(HELM, "is_json_value", orig_is_json)
    monkeypatch.setattr(HELM, "copy_json_object", orig_copy)

    trace_states: list[object] = []

    def _trace_verify(d: float) -> None:
        trace_states.append(("verify", d))

    monkeypatch.setattr(client, "_verify_target", _trace_verify)
    run_queue.append(RUNTIME.CommandResult(("helm",), 1, "", "boom"))
    with pytest.raises(HELM.HelmError) as vm_err:
        client.values_match(valid_rel, {"b": 2, "a": 1}, timeout=12.0)
    assert str(vm_err.value) == "helm_values_command_failed"
    assert trace_states[-1] == ("verify", 62.0)
    assert run_log[-1] == (
        "ns-a",
        ("get", "values", "rel-a", "--revision", "1", "-o", "json"),
        62.0,
        None,
        False,
    )

    for bad_out in ("not-json", "[1,2]", "NaN"):
        run_queue.append(RUNTIME.CommandResult(("helm",), 0, bad_out, ""))
        with pytest.raises(HELM.HelmError) as vm_err:
            client.values_match(valid_rel, {"a": 1})
        assert str(vm_err.value) == "helm_values_invalid_response"

    # Observed JSON with non-sorted keys must match in both key-order directions,
    # and json.dumps must receive exact boolean allow_nan=False.
    real_dumps = HELM.json.dumps
    seen_allow_nan: list[object] = []

    def _spy_dumps(*args, **kwargs):
        seen_allow_nan.append(kwargs.get("allow_nan"))
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(HELM.json, "dumps", _spy_dumps)
    run_queue.append(RUNTIME.CommandResult(("helm",), 0, '{"b": 2, "a": 1}', ""))
    assert client.values_match(valid_rel, {"a": 1, "b": 2}) is True
    run_queue.append(RUNTIME.CommandResult(("helm",), 0, '{"a": 1, "b": 2}', ""))
    assert client.values_match(valid_rel, {"b": 2, "a": 1}) is True
    assert seen_allow_nan == [False, False, False, False]
    assert all(flag is False for flag in seen_allow_nan)
    run_queue.append(RUNTIME.CommandResult(("helm",), 0, '{"a": 1, "b": 3}', ""))
    assert client.values_match(valid_rel, {"b": 2, "a": 1}) is False

    # _encode_values also enforces exact boolean allow_nan=False.
    seen_allow_nan.clear()
    assert client._encode_values({"k": "v"}) == b'{"k": "v"}'
    assert seen_allow_nan == [False] and seen_allow_nan[0] is False
    monkeypatch.setattr(HELM.json, "dumps", real_dumps)

    # Observed dict containing NaN (if decoder bypassed) must be rejected by allow_nan=False.
    orig_decoder = HELM.response_decoder
    monkeypatch.setattr(
        HELM,
        "response_decoder",
        lambda: SimpleNamespace(decode=lambda _s: {"a": math.nan}),
    )
    run_queue.append(RUNTIME.CommandResult(("helm",), 0, "{}", ""))
    with pytest.raises(HELM.HelmError) as vm_err:
        client.values_match(valid_rel, {"a": 1})
    assert str(vm_err.value) == "helm_values_invalid_response"
    monkeypatch.setattr(HELM, "response_decoder", orig_decoder)

    # _encode_values
    assert client._encode_values({"k": "v"}) == b'{"k": "v"}'
    for bad_enc in ({"x": math.nan}, {"x": object()}):
        with pytest.raises(HELM.HelmError) as enc_err:
            client._encode_values(bad_enc)  # type: ignore[arg-type]
        assert str(enc_err.value) == "helm_values_invalid"

    # render / _render (default server_dry_run=True and explicit False)
    run_queue.append(RUNTIME.CommandResult(("helm",), 0, "kind: Deployment\n", ""))
    rendered = client.render("rel-a", "ns-a", chart, {"k": 1}, timeout=9.0)
    assert rendered == "kind: Deployment\n"
    assert trace_states[-1] == ("verify", 59.0)
    assert run_log[-1][0] == "ns-a"
    assert run_log[-1][1][0:2] == ("template", "rel-a")
    assert Path(run_log[-1][1][2]).name == "chart.tgz"
    assert run_log[-1][1][3:] == ("--values", "-", "--dry-run=server", "--include-crds")
    assert run_log[-1][2:] == (59.0, b'{"k": 1}', True)

    run_queue.append(RUNTIME.CommandResult(("helm",), 0, "kind: Service\n", ""))
    assert client._render("rel-a", "ns-a", archive, b"{}", 65.0) == "kind: Service\n"
    assert "--dry-run=server" in run_log[-1][1]
    assert run_log[-1][1][2] == str(archive)

    run_queue.append(RUNTIME.CommandResult(("helm",), 0, "kind: Service\n", ""))
    assert (
        client.render("rel-a", "ns-a", chart, {"k": 1}, server_dry_run=False)
        == "kind: Service\n"
    )
    assert "--dry-run=server" not in run_log[-1][1]
    assert "--include-crds" in run_log[-1][1]

    run_queue.append(RUNTIME.CommandResult(("helm",), 1, "", "err"))
    with pytest.raises(HELM.HelmError) as ren_err:
        client.render("rel-a", "ns-a", chart, {})
    assert str(ren_err.value) == "helm_render_command_failed"

    run_queue.append(RUNTIME.CommandResult(("helm",), 0, "   \n", ""))
    with pytest.raises(HELM.HelmError) as ren_err:
        client.render("rel-a", "ns-a", chart, {})
    assert str(ren_err.value) == "helm_render_empty"

    # install_fresh (default server_dry_run=True, verify all forwarded args)
    seen_manifests: list[str] = []
    launches: list[int] = []
    run_queue.extend(
        [
            RUNTIME.CommandResult(("helm",), 0, "kind: Deployment\n", ""),
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 1, "status": "deployed"}]), ""
            ),
        ]
    )
    with pytest.raises(HELM.HelmError) as inst_err:
        client.install_fresh(
            "rel-a",
            "ns-a",
            chart,
            {"a": 1},
            verify_absent=seen_manifests.append,
            on_dispatch=lambda: launches.append(len(run_log)),
            timeout=15.0,
        )
    assert launches == []
    assert str(inst_err.value) == "helm_release_already_exists"
    assert seen_manifests == ["kind: Deployment\n"]
    assert trace_states[-1] == ("verify", 65.0)
    assert run_log[-2][0] == "ns-a"
    assert run_log[-2][1][0:2] == ("template", "rel-a")
    assert Path(run_log[-2][1][2]).name == "chart.tgz"
    assert "--dry-run=server" in run_log[-2][1]
    assert run_log[-2][2:] == (65.0, b'{"a": 1}', True)
    assert run_log[-1] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        65.0,
        None,
        False,
    )

    # Install command failure
    run_queue.extend(
        [
            RUNTIME.CommandResult(("helm",), 0, "kind: Deployment\n", ""),
            RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
            RUNTIME.CommandResult(("helm",), 1, "", "install boom"),
        ]
    )
    with pytest.raises(HELM.HelmError) as inst_err:
        client.install_fresh(
            "rel-a",
            "ns-a",
            chart,
            {"a": 1},
            verify_absent=lambda _m: None,
            on_dispatch=lambda: launches.append(len(run_log)),
            server_dry_run=False,
        )
    assert launches == [len(run_log) - 1]
    assert str(inst_err.value) == "helm_install_command_failed"
    assert "--dry-run=server" not in run_log[-3][1]
    assert run_log[-1][0] == "ns-a"
    assert run_log[-1][1][0:2] == ("install", "rel-a")
    assert Path(run_log[-1][1][2]).name == "chart.tgz"
    assert run_log[-1][1][3:] == ("--values", "-")
    assert run_log[-1][2:] == (80.0, b'{"a": 1}', True)

    # Post-install unverified cases (None, revision != 1, status != deployed)
    for post_res in (
        RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
        RUNTIME.CommandResult(
            ("helm",), 0, json.dumps([{"revision": 2, "status": "deployed"}]), ""
        ),
        RUNTIME.CommandResult(
            ("helm",), 0, json.dumps([{"revision": 1, "status": "failed"}]), ""
        ),
    ):
        run_queue.extend(
            [
                RUNTIME.CommandResult(("helm",), 0, "kind: Deployment\n", ""),
                RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
                RUNTIME.CommandResult(("helm",), 0, "", ""),
                post_res,
            ]
        )
        with pytest.raises(HELM.HelmError) as inst_err:
            client.install_fresh(
                "rel-a", "ns-a", chart, {"a": 1}, verify_absent=lambda _m: None
            )
        assert str(inst_err.value) == "helm_install_unverified"

    # Install success
    run_queue.extend(
        [
            RUNTIME.CommandResult(("helm",), 0, "kind: Deployment\n", ""),
            RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
            RUNTIME.CommandResult(("helm",), 0, "", ""),
            RUNTIME.CommandResult(
                ("helm",),
                0,
                json.dumps([{"revision": 1, "status": "deployed", "chart": "c-1"}]),
                "",
            ),
        ]
    )
    installed = client.install_fresh(
        "rel-a", "ns-a", chart, {"a": 1}, verify_absent=lambda _m: None, timeout=11.0
    )
    assert installed == HELM.HelmRelease("rel-a", "ns-a", 1, "deployed", "c-1")
    assert trace_states[-1] == ("verify", 61.0)
    assert run_log[-1] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        61.0,
        None,
        False,
    )

    # upgrade_existing
    for bad_rev in (True, 0, -1):
        with pytest.raises(HELM.HelmError) as up_err:
            client.upgrade_existing(
                "rel-a", "ns-a", chart, {}, expected_revision=bad_rev
            )  # type: ignore[arg-type]
        assert str(up_err.value) == "helm_upgrade_revision_invalid"

    for before_res in (
        RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
        RUNTIME.CommandResult(
            ("helm",), 0, json.dumps([{"revision": 1, "status": "deployed"}]), ""
        ),
    ):
        run_queue.append(before_res)
        with pytest.raises(HELM.HelmError) as up_err:
            client.upgrade_existing(
                "rel-a", "ns-a", chart, {"u": 1}, expected_revision=2
            )
        assert str(up_err.value) == "helm_upgrade_revision_mismatch"

    run_queue.extend(
        [
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 2, "status": "deployed"}]), ""
            ),
            RUNTIME.CommandResult(("helm",), 1, "", "upgrade boom"),
        ]
    )
    with pytest.raises(HELM.HelmError) as up_err:
        client.upgrade_existing(
            "rel-a", "ns-a", chart, {"u": 1}, expected_revision=2, timeout=14.0
        )
    assert str(up_err.value) == "helm_upgrade_command_failed"
    assert trace_states[-1] == ("verify", 64.0)
    assert run_log[-2] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        64.0,
        None,
        False,
    )
    assert run_log[-1][0] == "ns-a"
    assert run_log[-1][1][0:2] == ("upgrade", "rel-a")
    assert Path(run_log[-1][1][2]).name == "chart.tgz"
    assert run_log[-1][1][3:] == ("--values", "-")
    assert run_log[-1][2:] == (64.0, b'{"u": 1}', True)

    for post_res in (
        RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
        RUNTIME.CommandResult(
            ("helm",), 0, json.dumps([{"revision": 2, "status": "deployed"}]), ""
        ),
        RUNTIME.CommandResult(
            ("helm",), 0, json.dumps([{"revision": 3, "status": "failed"}]), ""
        ),
    ):
        run_queue.extend(
            [
                RUNTIME.CommandResult(
                    ("helm",),
                    0,
                    json.dumps([{"revision": 2, "status": "deployed"}]),
                    "",
                ),
                RUNTIME.CommandResult(("helm",), 0, "", ""),
                post_res,
            ]
        )
        with pytest.raises(HELM.HelmError) as up_err:
            client.upgrade_existing(
                "rel-a", "ns-a", chart, {"u": 1}, expected_revision=2
            )
        assert str(up_err.value) == "helm_upgrade_unverified"

    run_queue.extend(
        [
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 2, "status": "deployed"}]), ""
            ),
            RUNTIME.CommandResult(("helm",), 0, "", ""),
            RUNTIME.CommandResult(
                ("helm",),
                0,
                json.dumps([{"revision": 3, "status": "deployed", "chart": "c-2"}]),
                "",
            ),
        ]
    )
    upgraded = client.upgrade_existing(
        "rel-a", "ns-a", chart, {"u": 1}, expected_revision=2, timeout=16.0
    )
    assert upgraded == HELM.HelmRelease("rel-a", "ns-a", 3, "deployed", "c-2")
    assert run_log[-1] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        66.0,
        None,
        False,
    )

    # uninstall
    run_queue.append(
        RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found")
    )
    assert client.uninstall("rel-a", "ns-a", timeout=7.0) is False
    assert trace_states[-1] == ("verify", 57.0)
    assert run_log[-1] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        57.0,
        None,
        False,
    )

    run_queue.extend(
        [
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 3, "status": "deployed"}]), ""
            ),
            RUNTIME.CommandResult(("helm",), 1, "", "uninstall boom"),
        ]
    )
    with pytest.raises(HELM.HelmError) as un_err:
        client.uninstall("rel-a", "ns-a")
    assert str(un_err.value) == "helm_uninstall_command_failed"
    assert run_log[-1] == ("ns-a", ("uninstall", "rel-a"), 80.0, None, True)

    run_queue.extend(
        [
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 3, "status": "deployed"}]), ""
            ),
            RUNTIME.CommandResult(("helm",), 0, "", ""),
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 3, "status": "deployed"}]), ""
            ),
        ]
    )
    with pytest.raises(HELM.HelmError) as un_err:
        client.uninstall("rel-a", "ns-a")
    assert str(un_err.value) == "helm_uninstall_unverified"

    run_queue.extend(
        [
            RUNTIME.CommandResult(
                ("helm",), 0, json.dumps([{"revision": 3, "status": "deployed"}]), ""
            ),
            RUNTIME.CommandResult(("helm",), 0, "", ""),
            RUNTIME.CommandResult(("helm",), 1, "", "Error: release: not found"),
        ]
    )
    assert client.uninstall("rel-a", "ns-a", timeout=13.0) is True
    assert run_log[-1] == (
        "ns-a",
        ("history", "rel-a", "--max", "1", "-o", "json"),
        63.0,
        None,
        False,
    )
