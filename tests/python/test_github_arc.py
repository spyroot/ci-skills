"""Focused unit and contract tests for CI15 PR-003 GitHub ARC ephemeral runners.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from uuid import UUID

import pytest
from conftest import import_script_module, load_module, render_target

ARC = import_script_module("lib.python.core.github.arc")
DELIVERY_STATE = import_script_module("lib.python.core.delivery_state")
ENDPOINTS = import_script_module("lib.python.core.endpoints")
HELM = import_script_module("lib.python.core.helm.native")
HELM_RESOURCES = import_script_module("lib.python.core.helm.resources")
HELM_STORAGE = import_script_module("lib.python.core.helm.storage")
KUBERNETES = import_script_module("lib.python.core.kubernetes.kubernetes")
OPTIONS = import_script_module("lib.python.core.runner_options")
RESOURCES = import_script_module("lib.python.core.kubernetes.resources")
RUN_SCOPE = import_script_module("lib.python.core.kubernetes.run_scope")
RUNTIME = import_script_module("lib.python.core.runtime")
STATUS = import_script_module("lib.python.sys.status")
SCHEMA = import_script_module("lib.python.core.schema")
SKILL_ACTION = import_script_module("lib.python.core.abstract.skill_action")
TARGET = import_script_module("lib.python.core.target")
WORKFLOWS = import_script_module("lib.python.core.toolbox_actions")
CLI = load_module(
    "create_selfhosted_runner_arc_test",
    Path(__file__).resolve().parents[2]
    / "ci-skills"
    / "bin"
    / "create_selfhosted_runner.py",
)

FAKE_ARC_TOKEN = "arc-fixture-" + "token-value"
FAKE_DIGEST = "sha256:" + "a" * 64
FAKE_IMAGE = f"harbor.example.test/toolbox/runner@{FAKE_DIGEST}"
OWNERSHIP_ID = "run-arc-001"
OTHER_OWNERSHIP_ID = "run-other-999"


def _owned_labels(run_id: str = OWNERSHIP_ID) -> dict[str, str]:
    return {
        RESOURCES.MANAGER_LABEL: RESOURCES.MANAGER_VALUE,
        RESOURCES.OPERATION_LABEL: run_id,
        RUN_SCOPE.RUN_ID_LABEL: run_id,
    }


def _controller_owned_labels(run_id: str = OWNERSHIP_ID) -> dict[str, str]:
    return {
        ARC.ARC_MANAGED_BY_LABEL: RESOURCES.MANAGER_VALUE,
        RESOURCES.OPERATION_LABEL: run_id,
        RUN_SCOPE.RUN_ID_LABEL: run_id,
    }


def _assert_install_labels(labels, stable):
    """Verify that only the attempt identity varies across fresh installs."""
    marker = labels["ci-skills.spyroot.dev/arc-install-id"]
    assert UUID(hex=marker).version == 4
    assert labels == {**stable, "ci-skills.spyroot.dev/arc-install-id": marker}
    return marker


def _arc_action(
    tmp_path: Optional[Path] = None,
    *,
    namespace: str = "runner-ns",
    scale_set_name: str = "example-runner",
    source_root: str = "/opt/actions-runner",
    timeout: int = 30,
    ownership_id: str = OWNERSHIP_ID,
    controller_namespace: str = "runner-ns",
    controller_namespace_explicit: bool = False,
    controller_release: str = OPTIONS.DEFAULT_ARC_CONTROLLER_RELEASE,
    requested_chart_version: Optional[str] = None,
    min_runners: int = 0,
    max_runners: int = 1,
    token_file: Optional[Path] = None,
) -> Any:
    resolved_token = token_file
    if resolved_token is None and tmp_path is not None:
        resolved_token = tmp_path / "arc.token"
        resolved_token.write_text(FAKE_ARC_TOKEN + "\n", encoding="utf-8")
    return ARC.ArcAction(
        namespace=namespace,
        scale_set_name=scale_set_name,
        source_root=source_root,
        timeout=timeout,
        ownership_id=ownership_id,
        controller_namespace=controller_namespace,
        controller_namespace_explicit=controller_namespace_explicit,
        controller_release=controller_release,
        requested_chart_version=requested_chart_version,
        min_runners=min_runners,
        max_runners=max_runners,
        token_file=resolved_token,
    )


def _fake_k8s_target() -> Any:
    return SimpleNamespace(
        sources=HELM.Sources(
            github="gh",
            gitlab="glab",
            kubernetes="kubeconfig",
            execution_host="host",
            kubeconfig_files=(Path("/tmp/fake.kube"),),
            kubeconfig_digests=("a" * 64,),
        ),
        kubernetes=SimpleNamespace(context="ctx"),
    )


class _FakeK8S:
    """In-memory KubernetesService stand-in for ARC callback tests."""

    def __init__(self) -> None:
        self.target = _fake_k8s_target()
        self.configuration = SimpleNamespace(context="ctx")
        self.timeout = 30
        self.objects: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.deployments: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.pods: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.pod_polls: list[list[dict[str, Any]]] = []
        self.scale_set_polls: list[Optional[dict[str, Any]]] = []
        self.waited_rollouts: list[tuple[str, str, str]] = []
        self.applied: list[dict[str, Any]] = []
        self.deleted: list[tuple[str, str, str]] = []

    def put(self, kind: str, name: str, namespace: str, doc: dict[str, Any]) -> None:
        self.objects[(kind.lower(), name, namespace)] = doc

    def read(
        self, kind: str, name: str, namespace: str, *, timeout: Optional[float] = None
    ) -> Optional[dict[str, Any]]:
        if kind.lower() == ARC.ARC_SCALE_SET_RESOURCE and self.scale_set_polls:
            return self.scale_set_polls.pop(0)
        return self.objects.get((kind.lower(), name, namespace))

    def command(self, *args: str) -> Any:
        assert args[:2] == ("get", "autoscalingrunnersets.actions.github.com")
        assert args[-2:] == ("-o", "json")
        namespace = args[3] if args[2] == "--namespace" else None
        if namespace is None:
            assert args[2] == "--all-namespaces"
        if "--field-selector" in args:
            selector = args[args.index("--field-selector") + 1]
            assert selector.startswith("metadata.name=") and namespace
            item = self.read(args[1], selector.split("=")[1], namespace)
            items = [item] if item else []
        else:
            items = [
                item
                for (kind, _, ns), item in self.objects.items()
                if kind == args[1] and namespace in (None, ns)
            ]
        return RUNTIME.CommandResult(args, 0, json.dumps({"items": items}), "")

    def json(self, *args: str, **kwargs: Any) -> dict[str, Any]:
        assert len(args) == 8 and args[2] == "-n" and args[4] == "-l"
        assert args[6:] == ("-o", "json")
        if args[:2] == ("get", "deployments"):
            ns = args[args.index("-n") + 1]
            selector = args[args.index("-l") + 1]
            instance, part = selector.split(",")
            assert part == "app.kubernetes.io/part-of=gha-rs-controller"
            return {"items": list(self.deployments.get((ns, instance), []))}
        if args[:2] == ("get", "pods"):
            if self.pod_polls:
                return {"items": self.pod_polls.pop(0)}
            ns = args[args.index("-n") + 1]
            selector = args[args.index("-l") + 1]
            return {"items": list(self.pods.get((ns, selector), []))}
        raise AssertionError(f"unexpected kubernetes.json call: {args}")

    def apply(self, document: dict[str, Any]) -> dict[str, Any]:
        meta = dict(document.get("metadata") or {})
        name = str(meta["name"])
        ns = str(meta.get("namespace", ""))
        kind = str(document["kind"])
        stored = dict(document)
        stored_meta = dict(meta)
        stored_meta.setdefault("uid", f"uid-{kind.lower()}-{name}")
        stored["metadata"] = stored_meta
        self.objects[(kind.lower(), name, ns)] = stored
        self.applied.append(stored)
        return stored

    def delete(self, kind: str, name: str, namespace: str) -> None:
        self.objects.pop((kind.lower(), name, namespace), None)
        self.deleted.append((kind.lower(), name, namespace))

    def wait_rollout(self, kind: str, name: str, namespace: str) -> None:
        self.waited_rollouts.append((kind, name, namespace))


def _state(
    k8s: _FakeK8S,
    *,
    controller: Any = None,
    image: str = FAKE_IMAGE,
) -> Any:
    state = DELIVERY_STATE.DeliveryState()
    state.kubernetes = k8s
    state.github = SimpleNamespace(host="github.com", repository="owner/repo")
    state.harbor = SimpleNamespace(dockerconfig=b'{"auths":{}}')
    state.published_image = image
    state.arc_controller = controller
    return state


# --- Option parsers & target.toml [github.arc] contract ----------------------


def test_runner_mode_and_arc_option_parsers() -> None:
    assert OPTIONS.parse_runner_mode(None) == OPTIONS.RUNNER_MODE_PERSISTENT
    assert OPTIONS.parse_runner_mode("persistent") == OPTIONS.RUNNER_MODE_PERSISTENT
    assert OPTIONS.parse_runner_mode(" EPHEMERAL ") == OPTIONS.RUNNER_MODE_EPHEMERAL
    with pytest.raises(ValueError, match="runner_mode_must_be_persistent_or_ephemeral"):
        OPTIONS.parse_runner_mode("spot")

    assert OPTIONS.parse_arc_capacity(None, None) == (0, 1)
    assert OPTIONS.parse_arc_capacity(1, 3) == (1, 3)
    assert OPTIONS.parse_arc_capacity(2, 2) == (2, 2)
    for bad_min, bad_max in (
        (-1, 1),
        (0, 0),
        (3, 2),
        (True, 1),
        (False, 1),
        (0, True),
        (0, False),
        ("not-int", 1),
        (0, "not-int"),
    ):
        with pytest.raises(ValueError, match=f"^{OPTIONS.ARC_CAPACITY_INVALID}$"):
            OPTIONS.parse_arc_capacity(bad_min, bad_max)

    assert OPTIONS.parse_arc_chart_version(None) is None
    assert OPTIONS.parse_arc_chart_version(" 0.15.1 ") == "0.15.1"
    assert OPTIONS.parse_arc_chart_version("X0.15.1+build-1") == "X0.15.1+build-1"
    for bad_ver in (" ", "../bad", ".0.15.1", "-0.15.1", "+0.15.1", "0..1", "0.15/1"):
        with pytest.raises(ValueError, match=f"^{OPTIONS.ARC_CHART_VERSION_INVALID}$"):
            OPTIONS.parse_arc_chart_version(bad_ver)

    assert OPTIONS.parse_arc_controller_release(" a-1b ") == "a-1b"
    assert OPTIONS.parse_arc_controller_release("a-b") == "a-b"
    assert OPTIONS.parse_arc_controller_release("0-9") == "0-9"
    for bad_rel in (
        "",
        "   ",
        "-abc",
        "abc-",
        "Abc",
        "a_b",
        "a.b",
        "a\u00e9",
        "a" * 54,
    ):
        with pytest.raises(
            ValueError, match=f"^{OPTIONS.ARC_CONTROLLER_RELEASE_INVALID}$"
        ):
            OPTIONS.parse_arc_controller_release(bad_rel)

    identity_mod = import_script_module("lib.python.core.runner_identity")
    exact_limit = identity_mod.ResolvedName(
        "a" * OPTIONS.RUNNER_NAME_LIMIT, identity_mod.NameSource.EXPLICIT
    )
    assert OPTIONS.kubernetes_runner_name(exact_limit) == exact_limit


def test_target_parses_github_arc_token_file_and_rejects_unknown_keys(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "arc.token"
    token_file.write_text(FAKE_ARC_TOKEN, encoding="utf-8")
    target_path = tmp_path / "target.toml"
    target_path.write_text(
        render_target(
            {
                "github": {"host": "github.com", "repository": "owner/repo"},
                "github.arc": {"token_file": str(token_file)},
            }
        ),
        encoding="utf-8",
    )
    loaded = TARGET.load_target(target_path, required_surfaces=("github",))
    assert loaded.github is not None
    assert loaded.github.arc_token_file == token_file.resolve()
    assert (
        ENDPOINTS.TARGET_CONTRACT.role("github.arc.token_file") is ENDPOINTS.Role.ACCESS
    )

    bad_target = tmp_path / "bad.toml"
    bad_target.write_text(
        '[github]\nhost = "github.com"\nrepository = "owner/repo"\n'
        '[github.arc]\ntoken_file = "arc.token"\ncontroller_namespace = "nope"\n',
        encoding="utf-8",
    )
    with pytest.raises(TARGET.TargetError, match="unsupported fields"):
        TARGET.load_target(bad_target, required_surfaces=("github",))


# --- Chart version, token file, and values helpers ---------------------------


def test_parse_installed_chart_version_and_read_arc_token_file(tmp_path: Path) -> None:
    assert (
        ARC.parse_installed_chart_version(
            "gha-runner-scale-set-controller-0.15.1", ARC.ARC_CONTROLLER_CHART
        )
        == "0.15.1"
    )
    assert (
        ARC.parse_installed_chart_version(
            "gha-runner-scale-set-0.15.1", ARC.ARC_SCALE_SET_CHART
        )
        == "0.15.1"
    )
    for bad in (
        "",
        "gha-runner-scale-set-controller-",
        "other-chart-0.15.1",
    ):
        with pytest.raises(ValueError, match=ARC.ARC_CONTROLLER_CHART_UNRECOGNIZED):
            ARC.parse_installed_chart_version(bad, ARC.ARC_CONTROLLER_CHART)

    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_REQUIRED):
        ARC.read_arc_token_file(None)

    missing = tmp_path / "missing.token"
    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_INVALID):
        ARC.read_arc_token_file(missing)

    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_INVALID):
        ARC.read_arc_token_file(directory)

    blank = tmp_path / "blank.token"
    blank.write_text("   \n", encoding="utf-8")
    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_INVALID):
        ARC.read_arc_token_file(blank)

    valid = tmp_path / "valid.token"
    valid.write_text(f"  {FAKE_ARC_TOKEN}\n", encoding="utf-8")
    assert ARC.read_arc_token_file(valid) == FAKE_ARC_TOKEN


def test_arc_values_builders_are_nonsecret_and_match_chart_contract() -> None:
    ctrl_values = ARC.arc_controller_values(OWNERSHIP_ID)
    assert ctrl_values == {"labels": _controller_owned_labels()}
    assert RESOURCES.MANAGER_LABEL not in ctrl_values["labels"]

    ss_values = ARC.arc_scale_set_values(
        github_host="github.com",
        repository="owner/repo",
        scale_set_name="my-scale-set",
        token_secret_name="my-scale-set-arc-token",
        registry_secret_name="my-scale-set-registry",
        image=FAKE_IMAGE,
        source_root="/opt/actions-runner/",
        min_runners=0,
        max_runners=2,
        controller_namespace="arc-systems",
        controller_service_account="arc-gha-rs-controller",
        ownership_id=OWNERSHIP_ID,
    )
    assert ss_values["githubConfigUrl"] == "https://github.com/owner/repo"
    assert ss_values["githubConfigSecret"] == "my-scale-set-arc-token"
    assert ss_values["runnerScaleSetName"] == "my-scale-set"
    assert ss_values["minRunners"] == 0
    assert ss_values["maxRunners"] == 2
    assert "containerMode" not in ss_values
    assert ss_values["controllerServiceAccount"] == {
        "namespace": "arc-systems",
        "name": "arc-gha-rs-controller",
    }
    container = ss_values["template"]["spec"]["containers"][0]
    assert container == {
        "name": "runner",
        "image": FAKE_IMAGE,
        "imagePullPolicy": "IfNotPresent",
        "command": ["/opt/actions-runner/run.sh"],
    }
    assert ss_values["template"]["spec"]["automountServiceAccountToken"] is False
    assert ss_values["template"]["spec"]["imagePullSecrets"] == [
        {"name": "my-scale-set-registry"}
    ]
    assert ss_values["template"]["metadata"]["labels"] == _owned_labels()
    assert FAKE_ARC_TOKEN not in json.dumps(ss_values)


def test_default_controller_sa_helper() -> None:
    assert (
        ARC._default_controller_sa("gha-runner-scale-set-controller")
        == "gha-runner-scale-set-controller-gha-rs-controller"
    )
    assert (
        ARC._default_controller_sa("custom-gha-rs-controller")
        == "custom-gha-rs-controller"
    )


def test_rendered_resources_accepts_empty_yaml_annotations() -> None:
    manifest = """---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: my-scale-set-gha-rs-no-permission
  namespace: runner-ns
  annotations:
"""
    items = HELM_RESOURCES.rendered_resources(
        manifest,
        namespace="runner-ns",
        accepted={("v1", "ServiceAccount"): True},
    )
    assert len(items) == 1
    assert items[0].name == "my-scale-set-gha-rs-no-permission"
    assert items[0].namespace == "runner-ns"


# --- Helm OCI pull & upgrade_existing ----------------------------------------


def test_pull_oci_chart_validates_inputs_and_cleans_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = b"oci chart bytes"
    workspaces: list[Path] = []

    def fake_pull(argv: Sequence[str], *, timeout: int, env: Mapping[str, str]) -> Any:
        assert argv[:6] == (
            "helm",
            "pull",
            "oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set",
            "--version",
            "0.15.1",
            "--destination",
        )
        assert timeout == 12
        ws = Path(argv[6])
        workspaces.append(ws)
        (ws / "gha-runner-scale-set-0.15.1.tgz").write_bytes(archive)
        return RUNTIME.CommandResult(argv, 0, "", "")

    monkeypatch.setattr(HELM, "run_command_bounded", fake_pull)
    with HELM.pull_oci_chart(
        ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "0.15.1", timeout=12
    ) as chart:
        assert chart.path.read_bytes() == archive
        assert len(chart.sha256) == 64
    assert len(workspaces) == 1
    assert not workspaces[0].exists()

    with (
        pytest.raises(HELM.HelmError, match="helm_oci_chart_invalid"),
        HELM.pull_oci_chart("https://bad", "chart", "0.15.1", timeout=10),
    ):
        pytest.fail("non-oci registry accepted")

    with (
        pytest.raises(HELM.HelmError, match="helm_oci_chart_invalid"),
        HELM.pull_oci_chart(ARC.ARC_CHART_REGISTRY, "../bad", "0.15.1", timeout=10),
    ):
        pytest.fail("bad chart name accepted")

    with (
        pytest.raises(HELM.HelmError, match="helm_oci_chart_invalid"),
        HELM.pull_oci_chart(
            ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "../bad", timeout=10
        ),
    ):
        pytest.fail("bad chart version accepted")


def test_helm_upgrade_existing_verifies_revision_advance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_chart = HELM.VerifiedChart(
        path=tmp_path / "chart.tgz",
        sha256=hashlib.sha256(b"tgz").hexdigest(),
    )
    fake_chart.path.write_bytes(b"tgz")
    k8s = SimpleNamespace(
        target=_fake_k8s_target(),
        configuration=SimpleNamespace(context="ctx"),
        timeout=30,
    )
    client = HELM.HelmClient(k8s)
    calls: list[tuple[str, ...]] = []
    status_seq = [
        HELM.HelmRelease(
            name="my-ss",
            namespace="runner-ns",
            revision=1,
            status="deployed",
            chart="gha-runner-scale-set-0.15.1",
        ),
        HELM.HelmRelease(
            name="my-ss",
            namespace="runner-ns",
            revision=2,
            status="deployed",
            chart="gha-runner-scale-set-0.15.1",
        ),
    ]

    def fake_run(
        namespace: str,
        *args: str,
        deadline: float,
        values: Optional[bytes] = None,
        native_timeout: bool = False,
    ) -> Any:
        calls.append((namespace, *args))
        return RUNTIME.CommandResult(("helm", *args), 0, "ok", "")

    monkeypatch.setattr(client, "_run", fake_run)
    monkeypatch.setattr(client, "_verify_target", lambda deadline: None)
    monkeypatch.setattr(client, "_status", lambda *a, **k: status_seq.pop(0))

    upgraded = client.upgrade_existing(
        "my-ss",
        "runner-ns",
        fake_chart,
        {"minRunners": 0, "maxRunners": 2},
        expected_revision=1,
        timeout=30,
    )
    assert upgraded.revision == 2
    assert upgraded.chart == "gha-runner-scale-set-0.15.1"
    assert upgraded == HELM.HelmRelease("my-ss", "runner-ns", 2, "deployed")
    assert calls[0][:3] == ("runner-ns", "upgrade", "my-ss")
    assert "--values" in calls[0]


# --- ObserveArcController ----------------------------------------------------


def test_observe_arc_controller_absent_and_explicit_namespace_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: None)

    cb = ARC.ObserveArcController(action)
    state = _state(k8s)
    cb.bind(state)
    result = cb.run()
    assert result["verified"] is True
    assert result["action"] == STATUS.VERIFIED
    assert result["present"] is False
    assert result["ownership"] == "planned_owned"
    assert result["chart_version"] == OPTIONS.DEFAULT_ARC_CHART_VERSION
    assert state.arc_controller is not None
    assert state.arc_controller.present is False
    assert state.arc_controller.borrowed is False
    assert state.arc_controller.owned is False

    explicit_missing = replace(
        action,
        controller_namespace="missing-arc-ns",
        controller_namespace_explicit=True,
    )
    cb2 = ARC.ObserveArcController(explicit_missing)
    cb2.bind(_state(k8s))
    with pytest.raises(ValueError, match=ARC.ARC_CONTROLLER_NAMESPACE_MISSING):
        cb2.run()


def test_observe_arc_controller_borrowed_preserves_and_rejects_version_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    k8s.put("namespace", "arc-systems", "", {"metadata": {"name": "arc-systems"}})
    k8s.deployments[("arc-systems", f"{ARC.ARC_HELM_INSTANCE_LABEL}=shared-arc")] = [
        {
            "metadata": {
                "name": "shared-arc-gha-rs-controller",
                "uid": "uid-borrowed-deploy",
                "labels": {"app": "external"},
            },
            "spec": {
                "template": {"spec": {"serviceAccountName": "custom-controller-sa"}}
            },
        }
    ]
    release = HELM.HelmRelease(
        name="shared-arc",
        namespace="arc-systems",
        revision=3,
        status="deployed",
        chart="gha-runner-scale-set-controller-0.14.0",
    )
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: release)
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, rel: SimpleNamespace(uid="uid-storage-borrowed"),
    )

    action = _arc_action(
        tmp_path,
        controller_namespace="arc-systems",
        controller_namespace_explicit=True,
        controller_release="shared-arc",
        requested_chart_version=None,
    )
    cb = ARC.ObserveArcController(action)
    state = _state(k8s)
    cb.bind(state)
    res = cb.run()
    assert res["present"] is True
    assert res["ownership"] == "borrowed"
    assert res["chart_version"] == "0.14.0"
    assert res["service_account"] == "custom-controller-sa"
    assert state.arc_controller.borrowed is True
    assert state.arc_controller.owned is False
    assert state.arc_controller.storage_uid == "uid-storage-borrowed"

    # Matching explicit chart version succeeds.
    matching = replace(action, requested_chart_version="0.14.0")
    cb_ok = ARC.ObserveArcController(matching)
    cb_ok.bind(_state(k8s))
    assert cb_ok.run()["chart_version"] == "0.14.0"

    # Mismatched explicit chart version blocks.
    mismatch = replace(action, requested_chart_version="0.15.1")
    cb_bad = ARC.ObserveArcController(mismatch)
    cb_bad.bind(_state(k8s))
    with pytest.raises(ValueError, match=ARC.ARC_CONTROLLER_VERSION_MISMATCH):
        cb_bad.run()


def test_observe_arc_controller_identifies_owned_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    release_name = OPTIONS.DEFAULT_ARC_CONTROLLER_RELEASE
    k8s.deployments[("runner-ns", f"{ARC.ARC_HELM_INSTANCE_LABEL}={release_name}")] = [
        {
            "metadata": {
                "name": f"{release_name}-gha-rs-controller",
                "uid": "uid-owned-ctrl",
                "labels": _controller_owned_labels(),
            },
            "spec": {"template": {"spec": {}}},
        }
    ]
    release = HELM.HelmRelease(
        name=release_name,
        namespace="runner-ns",
        revision=1,
        status="deployed",
        chart="gha-runner-scale-set-controller-0.15.1",
    )
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: release)
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, rel: SimpleNamespace(uid="uid-storage-owned"),
    )

    action = _arc_action(tmp_path)
    cb = ARC.ObserveArcController(action)
    state = _state(k8s)
    cb.bind(state)
    res = cb.run()
    assert res["ownership"] == "owned"
    assert res["service_account"] == f"{release_name}-gha-rs-controller"
    assert state.arc_controller.owned is True
    assert state.arc_controller.borrowed is False


# --- DeployArcController & DeleteArcController -------------------------------


def test_deploy_and_delete_arc_controller_preserves_borrowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    borrowed = ARC.ArcControllerObservation(
        namespace="arc-systems",
        release="shared-arc",
        present=True,
        owned=False,
        borrowed=True,
        chart_version="0.15.1",
        revision=2,
        service_account="shared-arc-gha-rs-controller",
        storage_uid="uid-borrowed-storage",
    )
    k8s.deployments[("arc-systems", f"{ARC.ARC_HELM_INSTANCE_LABEL}=shared-arc")] = [
        {"metadata": {"name": "shared-arc-gha-rs-controller", "uid": "uid-d"}}
    ]
    action = _arc_action(
        tmp_path,
        controller_namespace="arc-systems",
        controller_release="shared-arc",
    )

    def fail_install(*a: Any, **k: Any) -> Any:
        pytest.fail("borrowed controller must not be installed")

    def fail_uninstall(*a: Any, **k: Any) -> Any:
        pytest.fail("borrowed controller must not be uninstalled")

    monkeypatch.setattr(ARC.HelmClient, "install_fresh", fail_install)
    monkeypatch.setattr(ARC.HelmClient, "uninstall", fail_uninstall)
    borrowed_rel = HELM.HelmRelease(
        name="shared-arc",
        namespace="arc-systems",
        revision=2,
        status="deployed",
        chart="gha-runner-scale-set-controller-0.14.0",
    )
    monkeypatch.setattr(
        ARC.HelmClient, "status", lambda self, r, n, timeout: borrowed_rel
    )
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, rel: SimpleNamespace(uid="uid-borrowed-st")
    )

    deploy = ARC.DeployArcController(action)
    state = _state(k8s, controller=borrowed)
    deploy.bind(state)
    dep_res = deploy.run()
    assert dep_res == {
        "verified": True,
        "action": STATUS.NO_OP,
        "ownership": "borrowed",
        "namespace": "arc-systems",
        "release": "shared-arc",
        "chart_version": "0.15.1",
        "revision": 2,
        "service_account": "shared-arc-gha-rs-controller",
        "storage_uid": "uid-borrowed-storage",
    }
    assert dep_res["action"] == STATUS.NO_OP
    assert dep_res["ownership"] == "borrowed"
    assert k8s.waited_rollouts == [
        ("deployment", "shared-arc-gha-rs-controller", "arc-systems")
    ]

    delete = ARC.DeleteArcController(action)
    delete.bind(state)
    del_res = delete.run()
    assert del_res["action"] == STATUS.NO_OP
    assert del_res == {
        "verified": True,
        "action": STATUS.NO_OP,
        "ownership": "borrowed",
        "namespace": "arc-systems",
        "release": "shared-arc",
        "chart_version": "0.14.0",
        "preserved": True,
    }
    assert del_res["ownership"] == "borrowed"
    assert del_res["preserved"] is True


def test_deploy_and_delete_owned_arc_controller(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    rel_name = action.controller_release
    planned = ARC.ArcControllerObservation(
        namespace="runner-ns",
        release=rel_name,
        present=False,
        owned=False,
        borrowed=False,
        chart_version="0.15.1",
        revision=None,
        service_account=f"{rel_name}-gha-rs-controller",
        storage_uid=None,
    )
    fake_chart = HELM.VerifiedChart(tmp_path / "c.tgz", "c" * 64)

    class _ChartCtx:
        def __enter__(self) -> Any:
            return fake_chart

        def __exit__(self, *a: object) -> None:
            return None

    def pull(registry, name, version, *, timeout):
        assert (registry, name, version, timeout) == (
            ARC.ARC_CHART_REGISTRY,
            ARC.ARC_CONTROLLER_CHART,
            "0.15.1",
            30,
        )
        return _ChartCtx()

    monkeypatch.setattr(ARC, "pull_oci_chart", pull)

    installed_rel = HELM.HelmRelease(
        name=rel_name,
        namespace="runner-ns",
        revision=1,
        status="deployed",
        chart="gha-runner-scale-set-controller-0.15.1",
    )

    def fake_install_fresh(
        self: Any,
        release: str,
        namespace: str,
        chart: Any,
        values: Mapping[str, Any],
        *,
        verify_absent: Any,
        on_dispatch: Any,
        timeout: int,
        server_dry_run: bool = True,
    ) -> Any:
        assert server_dry_run is False
        assert (release, namespace, chart, timeout) == (
            rel_name,
            "runner-ns",
            fake_chart,
            30,
        )
        _assert_install_labels(values["labels"], _controller_owned_labels())
        assert set(values) == {"labels"}
        verify_absent(
            f"""---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {rel_name}-gha-rs-controller
  namespace: {namespace}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: {rel_name}-gha-rs-controller
"""
        )
        on_dispatch()
        k8s.deployments[(namespace, f"{ARC.ARC_HELM_INSTANCE_LABEL}={release}")] = [
            {
                "metadata": {
                    "name": f"{rel_name}-gha-rs-controller",
                    "uid": "uid-ctrl-1",
                    "labels": _controller_owned_labels(),
                },
                "spec": {
                    "template": {
                        "spec": {"serviceAccountName": f"{rel_name}-gha-rs-controller"}
                    }
                },
            }
        ]
        return installed_rel

    monkeypatch.setattr(ARC.HelmClient, "install_fresh", fake_install_fresh)
    monkeypatch.setattr(
        ARC.HelmClient, "status", lambda self, r, n, timeout: installed_rel
    )
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, rel: SimpleNamespace(uid="uid-ctrl-storage"),
    )

    deploy = ARC.DeployArcController(action)
    state = _state(k8s, controller=planned)
    deploy.bind(state)
    res = deploy.run()
    assert res["action"] == STATUS.APPLIED
    assert res["ownership"] == "owned"
    assert res == {
        "verified": True,
        "action": STATUS.APPLIED,
        "ownership": "owned",
        "namespace": "runner-ns",
        "release": rel_name,
        "chart_version": "0.15.1",
        "revision": 1,
        "service_account": f"{rel_name}-gha-rs-controller",
        "storage_uid": "uid-ctrl-storage",
        "deployment_uid": "uid-ctrl-1",
    }
    assert k8s.waited_rollouts == [
        ("deployment", f"{rel_name}-gha-rs-controller", "runner-ns")
    ]
    assert res["deployment_uid"] == "uid-ctrl-1"
    assert res["storage_uid"] == "uid-ctrl-storage"
    assert state.arc_controller.owned is True

    # Delete owned controller removes release.
    uninstalled: list[tuple[str, str]] = []

    def fake_uninstall(
        self: Any, release: str, namespace: str, *, timeout: int
    ) -> bool:
        uninstalled.append((release, namespace))
        return True

    monkeypatch.setattr(ARC.HelmClient, "uninstall", fake_uninstall)
    state.failed = False
    assert deploy.cleanup() == {}
    assert uninstalled == []
    state.failed = True
    monkeypatch.setattr(
        ARC.HelmClient,
        "values_match",
        lambda self, rel, values, timeout: (
            rel == installed_rel and values == deploy._install.values
        ),
    )
    rollback_res = deploy.cleanup()
    assert rollback_res["action"] == STATUS.APPLIED
    assert uninstalled == [(rel_name, "runner-ns")]
    uninstalled.clear()
    state.failed = False
    delete = ARC.DeleteArcController(action)
    delete.bind(state)
    del_res = delete.run()
    assert del_res["action"] == STATUS.APPLIED
    assert del_res["ownership"] == "owned"
    assert del_res["preserved"] is False
    assert uninstalled == [(rel_name, "runner-ns")]

    # Delete when absent returns NO_OP.
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: None)
    state.arc_controller = planned
    del_absent = ARC.DeleteArcController(action)
    del_absent.bind(state)
    absent_res = del_absent.run()
    assert absent_res["action"] == STATUS.NO_OP
    assert absent_res == {
        "verified": True,
        "action": STATUS.NO_OP,
        "ownership": "absent",
        "namespace": "runner-ns",
        "release": rel_name,
        "preserved": False,
    }
    assert absent_res["ownership"] == "absent"
    assert absent_res["preserved"] is False


# --- DeployArcScaleSet & DeleteArcScaleSet -----------------------------------


def test_deploy_arc_scale_set_fresh_repeat_upgrade_and_unowned_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    controller = ARC.ArcControllerObservation(
        namespace="runner-ns",
        release=action.controller_release,
        present=True,
        owned=True,
        borrowed=False,
        chart_version="0.15.1",
        revision=1,
        service_account=f"{action.controller_release}-gha-rs-controller",
        storage_uid="uid-ctrl-storage",
    )
    fake_chart = HELM.VerifiedChart(tmp_path / "ss.tgz", "d" * 64)

    class _ChartCtx:
        def __enter__(self) -> Any:
            return fake_chart

        def __exit__(self, *a: object) -> None:
            return None

    def pull(registry, name, version, *, timeout):
        assert (registry, name, version, timeout) == (
            ARC.ARC_CHART_REGISTRY,
            ARC.ARC_SCALE_SET_CHART,
            "0.15.1",
            30,
        )
        return _ChartCtx()

    monkeypatch.setattr(ARC, "pull_oci_chart", pull)
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, rel: SimpleNamespace(uid="uid-ss-storage"),
    )

    state_release: list[Optional[Any]] = [None]
    captured_values: list[Mapping[str, Any]] = []

    def fake_status(self: Any, release: str, namespace: str, *, timeout: int) -> Any:
        assert (release, namespace, timeout) == ("example-runner", "runner-ns", 30)
        return state_release[0]

    def fake_install_fresh(
        self: Any,
        release: str,
        namespace: str,
        chart: Any,
        values: Mapping[str, Any],
        *,
        verify_absent: Any,
        on_dispatch: Any,
        timeout: int,
        server_dry_run: bool = True,
    ) -> Any:
        assert server_dry_run is False
        assert (release, namespace, chart, timeout) == (
            "example-runner",
            "runner-ns",
            fake_chart,
            30,
        )
        captured_values.append(values)
        verify_absent(
            f"""---
apiVersion: actions.github.com/v1alpha1
kind: AutoscalingRunnerSet
metadata:
  name: {release}
  namespace: {namespace}
  annotations:
"""
        )
        on_dispatch()
        k8s.put(
            ARC.ARC_SCALE_SET_RESOURCE,
            release,
            namespace,
            {
                "metadata": {"name": release, "uid": "uid-ss-1"},
                "spec": {
                    "githubConfigUrl": values["githubConfigUrl"],
                    "minRunners": values["minRunners"],
                    "maxRunners": values["maxRunners"],
                    "template": values["template"],
                },
            },
        )
        rel = HELM.HelmRelease(
            name=release,
            namespace=namespace,
            revision=1,
            status="deployed",
            chart="gha-runner-scale-set-0.15.1",
        )
        state_release[0] = rel
        return rel

    def fake_values_match(
        self: Any, release: Any, values: Mapping[str, Any], *, timeout: int
    ) -> bool:
        assert release is state_release[0] and timeout == 30
        return captured_values[-1] == values

    def fake_upgrade_existing(
        self: Any,
        release: str,
        namespace: str,
        chart: Any,
        values: Mapping[str, Any],
        *,
        expected_revision: int,
        timeout: int,
    ) -> Any:
        assert (release, namespace, chart, timeout) == (
            "example-runner",
            "runner-ns",
            fake_chart,
            30,
        )
        assert expected_revision == 1
        captured_values.append(values)
        k8s.put(
            ARC.ARC_SCALE_SET_RESOURCE,
            release,
            namespace,
            {
                "metadata": {"name": release, "uid": "uid-ss-1"},
                "spec": {
                    "githubConfigUrl": values["githubConfigUrl"],
                    "minRunners": values["minRunners"],
                    "maxRunners": values["maxRunners"],
                    "template": values["template"],
                },
            },
        )
        rel = HELM.HelmRelease(
            name=release,
            namespace=namespace,
            revision=2,
            status="deployed",
            chart="gha-runner-scale-set-0.15.1",
        )
        state_release[0] = rel
        return rel

    monkeypatch.setattr(ARC.HelmClient, "status", fake_status)
    monkeypatch.setattr(ARC.HelmClient, "install_fresh", fake_install_fresh)
    monkeypatch.setattr(ARC.HelmClient, "values_match", fake_values_match)
    monkeypatch.setattr(ARC.HelmClient, "upgrade_existing", fake_upgrade_existing)

    # 1. Fresh install -> APPLIED, token encoded in Secret, never in values or result.
    state = _state(k8s, controller=controller)
    deploy = ARC.DeployArcScaleSet(action)
    deploy.bind(state)
    res1 = deploy.run()
    assert res1["action"] == STATUS.APPLIED
    assert res1 == {
        "verified": True,
        "action": STATUS.APPLIED,
        "runner_mode": "ephemeral",
        "namespace": "runner-ns",
        "scale_set_name": "example-runner",
        "scale_set_uid": "uid-ss-1",
        "github_config_url": "https://github.com/owner/repo",
        "chart_version": "0.15.1",
        "revision": 1,
        "storage_uid": "uid-ss-storage",
        "min_runners": 0,
        "max_runners": 1,
        "image": FAKE_IMAGE,
        "controller_namespace": "runner-ns",
        "controller_release": action.controller_release,
        "controller_ownership": "owned",
        "secret_types": ["kubernetes.io/dockerconfigjson", "Opaque"],
    }
    assert state.deployment_result == res1
    marker = _assert_install_labels(
        captured_values[0]["template"]["metadata"]["labels"], _owned_labels()
    )
    assert captured_values[0] == ARC.arc_scale_set_values(
        install_id=marker,
        github_host="github.com",
        repository="owner/repo",
        scale_set_name="example-runner",
        token_secret_name="example-runner-arc-token",
        registry_secret_name="example-runner-registry",
        image=FAKE_IMAGE,
        source_root=action.source_root,
        min_runners=0,
        max_runners=1,
        controller_namespace="runner-ns",
        controller_service_account=controller.service_account,
        ownership_id=OWNERSHIP_ID,
    )
    assert res1["runner_mode"] == "ephemeral"
    assert res1["scale_set_uid"] == "uid-ss-1"
    assert res1["github_config_url"] == "https://github.com/owner/repo"
    assert res1["chart_version"] == "0.15.1"
    assert res1["revision"] == 1
    assert FAKE_ARC_TOKEN not in json.dumps(res1)
    assert FAKE_ARC_TOKEN not in json.dumps(captured_values[-1])
    secret = k8s.read("secret", "example-runner-arc-token", "runner-ns")
    assert secret is not None
    assert secret["apiVersion"] == "v1" and secret["type"] == "Opaque"
    assert secret["metadata"]["labels"] == _owned_labels()
    assert (
        k8s.read("secret", "example-runner-registry", "runner-ns")["metadata"]["labels"]
        == _owned_labels()
    )
    assert (
        base64.b64decode(secret["data"]["github_token"]).decode("utf-8")
        == FAKE_ARC_TOKEN
    )

    # 2. Repeat identical -> NO_OP.
    deploy_repeat = ARC.DeployArcScaleSet(action)
    deploy_repeat.bind(_state(k8s, controller=controller))
    res2 = deploy_repeat.run()
    assert res2["action"] == STATUS.NO_OP
    assert res2["revision"] == 1

    k8s.objects.pop(("secret", "example-runner-arc-token", "runner-ns"))
    repair = ARC.DeployArcScaleSet(action)
    repair.bind(_state(k8s, controller=replace(controller, borrowed=True, owned=False)))
    assert repair.run() == res1 | {"controller_ownership": "borrowed"}
    assert len(captured_values) == 1

    # 3. Update max_runners -> APPLIED via upgrade_existing.
    updated_action = replace(action, max_runners=2)
    deploy_update = ARC.DeployArcScaleSet(updated_action)
    deploy_update.bind(_state(k8s, controller=controller))
    res3 = deploy_update.run()
    assert res3["action"] == STATUS.APPLIED
    assert res3["revision"] == 2
    assert res3["max_runners"] == 2
    assert (
        captured_values[-1]["template"]["metadata"]["labels"][ARC.ARC_INSTALL_LABEL]
        == marker
    )

    # 4. Unowned existing scale set is rejected BEFORE touching secrets or upgrading.
    other_action = replace(action, ownership_id=OTHER_OWNERSHIP_ID)
    applied_before = len(k8s.applied)
    deploy_unowned = ARC.DeployArcScaleSet(other_action)
    deploy_unowned.bind(_state(k8s, controller=controller))
    with pytest.raises(KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_UNOWNED):
        deploy_unowned.run()
    assert len(k8s.applied) == applied_before

    # A corrupted attempt marker must not be adopted during the next update.
    current = k8s.read(ARC.ARC_SCALE_SET_RESOURCE, "example-runner", "runner-ns")
    current["spec"]["template"]["metadata"]["labels"][ARC.ARC_INSTALL_LABEL] = 1
    invalid = ARC.DeployArcScaleSet(updated_action)
    invalid.bind(_state(k8s, controller=controller))
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_READBACK_MISMATCH
    ):
        invalid.run()
    assert len(k8s.applied) == applied_before

    # 5. Missing AutoscalingRunnerSet read-back raises explicit error.
    k8s.objects.pop((ARC.ARC_SCALE_SET_RESOURCE, "example-runner", "runner-ns"))
    deploy_missing_rb = ARC.DeployArcScaleSet(updated_action)
    deploy_missing_rb.bind(_state(k8s, controller=controller))
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_READBACK_MISSING
    ):
        deploy_missing_rb.run()


def test_delete_arc_scale_set_waits_for_finalizer_and_pods_and_rejects_unowned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    k8s.put(
        "secret",
        "example-runner-arc-token",
        "runner-ns",
        {"metadata": {"name": "example-runner-arc-token", "labels": _owned_labels()}},
    )
    k8s.put(
        "secret",
        "example-runner-registry",
        "runner-ns",
        {"metadata": {"name": "example-runner-registry", "labels": _owned_labels()}},
    )
    k8s.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "example-runner",
        "runner-ns",
        {
            "metadata": {"name": "example-runner"},
            "spec": {"template": {"metadata": {"labels": _owned_labels()}}},
        },
    )
    present_release = HELM.HelmRelease(
        name="example-runner",
        namespace="runner-ns",
        revision=1,
        status="deployed",
        chart="gha-runner-scale-set-0.15.1",
    )
    current: list[Optional[Any]] = [present_release]
    monkeypatch.setattr(
        ARC.HelmClient, "status", lambda self, r, n, timeout: current[0]
    )
    clock = [0.0]
    monkeypatch.setattr(ARC.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ARC.time,
        "sleep",
        lambda secs: clock.__setitem__(0, clock[0] + max(float(secs), 1.0)),
    )

    # Unowned caller cannot delete an owned scale set.
    unowned_delete = ARC.DeleteArcScaleSet(
        replace(action, ownership_id=OTHER_OWNERSHIP_ID)
    )
    unowned_delete.bind(_state(k8s))
    with pytest.raises(KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_UNOWNED):
        unowned_delete.run()

    # Owned delete uninstalls, waits for scale set + pods to clear, removes secrets.
    def fake_uninstall(
        self: Any, release: str, namespace: str, *, timeout: int
    ) -> bool:
        current[0] = None
        k8s.objects.pop((ARC.ARC_SCALE_SET_RESOURCE, release, namespace), None)
        k8s.scale_set_polls = [{"metadata": {"name": "example-runner"}}, None]
        k8s.pod_polls = [[{"metadata": {"name": "runner-pod-1"}}], []]
        return True

    monkeypatch.setattr(ARC.HelmClient, "uninstall", fake_uninstall)

    delete_cb = ARC.DeleteArcScaleSet(action)
    delete_cb.bind(_state(k8s))
    res = delete_cb.run()
    assert res["action"] == STATUS.APPLIED
    assert res["release_removed"] is True
    assert res["secrets_removed"] is True
    assert k8s.read("secret", "example-runner-arc-token", "runner-ns") is None
    assert k8s.read("secret", "example-runner-registry", "runner-ns") is None

    # Repeat delete when absent returns NO_OP.
    delete_repeat = ARC.DeleteArcScaleSet(action)
    delete_repeat.bind(_state(k8s))
    res_repeat = delete_repeat.run()
    assert res_repeat["action"] == STATUS.NO_OP
    assert res_repeat["release_removed"] is False
    assert res_repeat["secrets_removed"] is False


# --- WorkflowAction & CLI offline dry-run contracts --------------------------


def _write_offline_fixtures(
    tmp_path: Path, *, include_arc_token: bool = True
) -> tuple[Path, Path]:
    kube = tmp_path / "kubeconfig"
    kube.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
    harbor_token = tmp_path / "harbor.token"
    harbor_token.write_text("harbor-user:harbor-pass\n", encoding="utf-8")
    arc_token = tmp_path / "arc.token"
    arc_token.write_text(FAKE_ARC_TOKEN + "\n", encoding="utf-8")

    tables: dict[str, Any] = {
        "github": {"host": "github.com", "repository": "owner/repo"},
        "harbor": {
            "url": "https://harbor.example.test",
            "project": "toolbox",
            "credential_file": str(harbor_token),
        },
        "kubernetes": {
            "context": "test-ctx",
            "server": "https://api.cluster.example.test:6443",
            "kubeconfig": str(kube),
        },
    }
    if include_arc_token:
        tables["github.arc"] = {"token_file": str(arc_token)}
    target_path = tmp_path / "target.toml"
    target_path.write_text(render_target(tables), encoding="utf-8")

    spec_path = tmp_path / "toolbox.json"
    spec_path.write_text(
        json.dumps(
            {
                "apiVersion": "ci-skills/v1",
                "kind": "ToolboxSpec",
                "metadata": {"name": "runner-toolbox"},
                "spec": {
                    "baseImage": "docker.io/library/ubuntu:24.04",
                    "image": {"repository": "runner-toolbox", "tag": "v1"},
                    "build": {"namespace": "toolbox-build", "app": "runner-toolbox"},
                    "dependencies": [],
                    "requiredCommands": ["bash"],
                },
            }
        ),
        encoding="utf-8",
    )
    return target_path, spec_path


def test_persistent_mode_rejects_arc_only_flags_and_preserves_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target_path, spec_path = _write_offline_fixtures(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(target_path))

    code1 = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--name",
            "my-runner",
            "--run-id",
            "run-01",
            "--dry-run",
            "--json",
        ]
    )
    assert code1 == 0
    p1 = json.loads(capsys.readouterr().out)

    code2 = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--name",
            "my-runner",
            "--run-id",
            "run-01",
            "--runner-mode",
            "persistent",
            "--dry-run",
            "--json",
        ]
    )
    assert code2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p1["status"] == STATUS.DRY_RUN
    assert p1["plan_digest"] == p2["plan_digest"]

    bad_code = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--chart-version",
            "0.15.1",
            "--dry-run",
            "--json",
        ]
    )
    assert bad_code == 2
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["status"] == STATUS.BLOCKED
    assert any(
        OPTIONS.ARC_OPTIONS_REQUIRE_EPHEMERAL in str(err.get("reason", ""))
        for err in bad_payload["errors"]
    )


def test_ephemeral_mode_dry_run_plan_and_missing_arc_token_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target_path, spec_path = _write_offline_fixtures(tmp_path, include_arc_token=True)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(target_path))
    code = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--name",
            "arc-runner",
            "--runner-mode",
            "ephemeral",
            "--chart-version",
            "0.15.1",
            "--min-runners",
            "0",
            "--max-runners",
            "2",
            "--run-id",
            "run-arc",
            "--dry-run",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    SCHEMA.validate_specification(payload, "results/toolbox-workflow.schema.json")
    assert payload["status"] == STATUS.DRY_RUN
    assert isinstance(payload["plan_digest"], str) and len(payload["plan_digest"]) == 64
    assert payload["filters"]["runner_mode"] == "ephemeral"
    assert payload["filters"]["chart_version"] == "0.15.1"
    assert payload["filters"]["min_runners"] == 0
    assert payload["filters"]["max_runners"] == 2
    assert FAKE_ARC_TOKEN not in json.dumps(payload)

    # Distinct ARC inputs yield distinct plan digests.
    code_diff = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--name",
            "arc-runner",
            "--runner-mode",
            "ephemeral",
            "--chart-version",
            "0.15.1",
            "--min-runners",
            "0",
            "--max-runners",
            "3",
            "--run-id",
            "run-arc",
            "--dry-run",
            "--json",
        ]
    )
    assert code_diff == 0
    payload_diff = json.loads(capsys.readouterr().out)
    assert payload["plan_digest"] != payload_diff["plan_digest"]

    # Ephemeral delete dry-run succeeds without --spec or --runner-root.
    code_del = CLI.main(
        [
            "delete",
            "--namespace",
            "runner-ns",
            "--name",
            "arc-runner",
            "--runner-mode",
            "ephemeral",
            "--run-id",
            "run-arc",
            "--dry-run",
            "--json",
        ]
    )
    assert code_del == 0
    del_payload = json.loads(capsys.readouterr().out)
    assert del_payload["status"] == STATUS.DRY_RUN
    assert del_payload["filters"]["runner_mode"] == "ephemeral"

    # Missing [github.arc].token_file blocks ephemeral create cleanly.
    no_token_target, _ = _write_offline_fixtures(tmp_path, include_arc_token=False)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(no_token_target))
    blocked_code = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--name",
            "arc-runner",
            "--runner-mode",
            "ephemeral",
            "--dry-run",
            "--json",
        ]
    )
    assert blocked_code == 2
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == STATUS.BLOCKED
    assert any(
        ARC.ARC_TOKEN_FILE_REQUIRED in str(err.get("reason", ""))
        for err in blocked["errors"]
    )


def test_ephemeral_workflow_callback_order_for_create_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_concrete: list[list[str]] = []

    def _resolve_names(callbacks: Any, state: Any) -> list[str]:
        names: list[str] = []
        for cb in callbacks:
            factory = getattr(cb, "factory", None)
            if factory is not None:
                names.append(type(factory(state)).__name__)
            else:
                names.append(type(cb).__name__)
        return names

    class _RecordingExecutor:
        def __init__(self, *, context: Any, callbacks: Any) -> None:
            self.context = context
            self.callbacks = callbacks
            captured_concrete.append(_resolve_names(callbacks, context))

    monkeypatch.setattr(CLI, "WorkflowExecutor", _RecordingExecutor)

    class _FakeAction(SKILL_ACTION.SkillAction):
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    action_create = _FakeAction(
        runner_mode=OPTIONS.RUNNER_MODE_EPHEMERAL,
        arc=_arc_action(tmp_path),
        target=SimpleNamespace(github=SimpleNamespace(host="github.com")),
        args=SimpleNamespace(action="create", apply=True, timeout=30),
        repository="toolbox",
        spec=SimpleNamespace(image_tag="v1"),
        runner=_FakeAction(),
        context=DELIVERY_STATE.DeliveryState(),
    )
    CLI.workflow(action_create)
    assert captured_concrete[0] == [
        "K8SAuth",
        "GitHubAuth",
        "ObserveGitHubNamespace",
        "ObserveArcController",
        "HarborAuth",
        "ConfirmWorkflow",
        "EnsureNamespace",
        "HarborBuild",
        "HarborPush",
        "PullImage",
        "DeployArcController",
        "DeployArcScaleSet",
    ]

    action_delete = _FakeAction(
        runner_mode=OPTIONS.RUNNER_MODE_EPHEMERAL,
        arc=_arc_action(tmp_path),
        target=SimpleNamespace(github=SimpleNamespace(host="github.com")),
        args=SimpleNamespace(action="delete", apply=True, timeout=30),
        context=DELIVERY_STATE.DeliveryState(),
    )
    CLI.workflow(action_delete)
    assert captured_concrete[1] == [
        "K8SAuth",
        "GitHubAuth",
        "ObserveGitHubNamespace",
        "ObserveArcController",
        "ConfirmWorkflow",
        "DeleteArcScaleSet",
        "DeleteArcController",
        "DeleteGitHubNamespace",
    ]


def test_qa_hardening_contracts_for_arc_and_helm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Shared read_token_file protections: oversized, bad UTF-8, whitespace.
    oversized = tmp_path / "big.token"
    oversized.write_text("x" * 5000, encoding="utf-8")
    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_INVALID):
        ARC.read_arc_token_file(oversized)

    bad_utf8 = tmp_path / "bad.token"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_INVALID):
        ARC.read_arc_token_file(bad_utf8)

    spaced = tmp_path / "space.token"
    spaced.write_text("tok1 tok2\n", encoding="utf-8")
    with pytest.raises(ValueError, match=ARC.ARC_TOKEN_FILE_INVALID):
        ARC.read_arc_token_file(spaced)

    # 2. Shared read_rendered_resource handles core v1 and grouped API versions.
    k8s = _FakeK8S()
    k8s.put("ServiceAccount", "sa-1", "ns-1", {"metadata": {"name": "sa-1"}})
    k8s.put(
        "autoscalingrunnerset.v1alpha1.actions.github.com",
        "ss-1",
        "ns-1",
        {"metadata": {"name": "ss-1"}},
    )
    assert (
        HELM_RESOURCES.read_rendered_resource(
            k8s, HELM_RESOURCES.RenderedResource("v1", "ServiceAccount", "sa-1", "ns-1")
        )
        is not None
    )
    assert (
        HELM_RESOURCES.read_rendered_resource(
            k8s,
            HELM_RESOURCES.RenderedResource(
                "actions.github.com/v1alpha1", "AutoscalingRunnerSet", "ss-1", "ns-1"
            ),
        )
        is not None
    )

    # 3. pull_oci_chart rejects invalid URLs, "..", bad timeout, oversized archive.
    for bad_reg, ver in (
        ("oci://user:pass@ghcr.io/org", "0.15.1"),
        ("oci://ghcr.io/org?x=1", "0.15.1"),
        ("oci://ghcr.io/org?", "0.15.1"),
        ("oci://ghcr.io/org#frag", "0.15.1"),
        ("oci://ghcr.io/org#", "0.15.1"),
        (ARC.ARC_CHART_REGISTRY, "0..1"),
    ):
        with (
            pytest.raises(HELM.HelmError, match=HELM.HELM_OCI_CHART_INVALID),
            HELM.pull_oci_chart(bad_reg, ARC.ARC_SCALE_SET_CHART, ver, timeout=10),
        ):
            pytest.fail("invalid OCI ref accepted")

    with (
        pytest.raises(HELM.HelmError, match="helm_timeout_invalid"),
        HELM.pull_oci_chart(
            ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "0.15.1", timeout=0
        ),
    ):
        pytest.fail("non-positive timeout accepted")

    # 4. parse_arc_controller_release enforces Helm 53-char limit.
    assert (
        OPTIONS.parse_arc_controller_release(None)
        == OPTIONS.DEFAULT_ARC_CONTROLLER_RELEASE
    )
    assert OPTIONS.parse_arc_controller_release("a" * 53) == "a" * 53
    with pytest.raises(ValueError, match=OPTIONS.ARC_CONTROLLER_RELEASE_INVALID):
        OPTIONS.parse_arc_controller_release("a" * 54)

    # 5. Ephemeral mode rejects explicit --label and 54-char controller release.
    target_path, spec_path = _write_offline_fixtures(tmp_path, include_arc_token=True)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(target_path))
    label_code = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--runner-mode",
            OPTIONS.RUNNER_MODE_EPHEMERAL,
            "--label",
            "custom-label",
            "--dry-run",
            "--json",
        ]
    )
    assert label_code == 2
    assert OPTIONS.ARC_REJECTS_RUNNER_LABELS in capsys.readouterr().out

    # 6. Ephemeral --apply without --confirm-plan is rejected before mutation.
    no_confirm_code = CLI.main(
        [
            "create",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--namespace",
            "runner-ns",
            "--runner-mode",
            OPTIONS.RUNNER_MODE_EPHEMERAL,
            "--apply",
            "--json",
        ]
    )
    assert no_confirm_code == 2
    capsys.readouterr()

    # 7. Owned controller also rejects mismatched explicit --chart-version.
    rel_name = OPTIONS.DEFAULT_ARC_CONTROLLER_RELEASE
    k8s.deployments[("runner-ns", f"{ARC.ARC_HELM_INSTANCE_LABEL}={rel_name}")] = [
        {
            "metadata": {
                "name": f"{rel_name}-gha-rs-controller",
                "uid": "uid-owned-c",
                "labels": _controller_owned_labels(),
            },
            "spec": {"template": {"spec": {}}},
        }
    ]
    owned_rel = HELM.HelmRelease(
        name=rel_name,
        namespace="runner-ns",
        revision=1,
        status="deployed",
        chart="gha-runner-scale-set-controller-0.14.0",
    )
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: owned_rel)
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, rel: SimpleNamespace(uid="uid-st")
    )
    with pytest.raises(ValueError, match=ARC.ARC_CONTROLLER_VERSION_MISMATCH):
        ARC.observe_arc_controller(
            k8s, _arc_action(tmp_path, requested_chart_version="0.15.1")
        )

    # 8. _owned_scale_set_labels refuses unowned AutoscalingRunnerSet even if Secret is owned.
    k8s.put(
        "secret",
        "example-runner-arc-token",
        "runner-ns",
        {"metadata": {"name": "example-runner-arc-token", "labels": _owned_labels()}},
    )
    k8s.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "example-runner",
        "runner-ns",
        {
            "metadata": {"name": "example-runner"},
            "spec": {"template": {"metadata": {"labels": {"other": "owner"}}}},
        },
    )
    res_set = RESOURCES.ResourceSet(k8s, "runner-ns", OWNERSHIP_ID)
    assert (
        ARC._owned_scale_set_labels(k8s, res_set, "example-runner", "runner-ns") is None
    )

    # 9. DeployArcScaleSet.cleanup() rolls back release & Secrets on state.failed.
    uninstalled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ARC.HelmClient,
        "uninstall",
        lambda self, r, n, *, timeout: uninstalled.append((r, n)) or True,
    )
    k8s.objects.pop((ARC.ARC_SCALE_SET_RESOURCE, "example-runner", "runner-ns"), None)
    deploy_ss = ARC.DeployArcScaleSet(_arc_action(tmp_path))
    st = _state(k8s)
    deploy_ss.bind(st)
    deploy_ss._resources = res_set
    ss_chart = "gha-runner-scale-set-0.15.1"
    ss_release = HELM.HelmRelease(
        "example-runner", "runner-ns", 1, "deployed", ss_chart
    )
    monkeypatch.setattr(
        ARC.HelmClient, "status", lambda self, r, n, timeout: ss_release
    )
    monkeypatch.setattr(ARC.HelmClient, "values_match", lambda *a, **kw: True)
    deploy_ss._install = ARC._FreshArcInstall(
        "example-runner", "runner-ns", ss_chart, {}, dispatched=True
    )
    st.failed = False
    assert deploy_ss.cleanup() == {}
    assert uninstalled == []
    st.failed = True
    rb = deploy_ss.cleanup()
    assert rb["action"] == STATUS.APPLIED
    assert rb["release_removed"] is True
    assert uninstalled == [("example-runner", "runner-ns")]

    # 10. Distinguish a missing scale set from mismatched live values.
    deploy_rb = ARC.DeployArcScaleSet(
        _arc_action(tmp_path, min_runners=0, max_runners=1)
    )
    with pytest.raises(KUBERNETES.KubernetesError) as missing:
        deploy_rb._verify_scale_set_readback(
            None,
            expected_url="https://github.com/owner/repo",
            expected_image=FAKE_IMAGE,
        )
    assert str(missing.value) == ARC.ARC_SCALE_SET_READBACK_MISSING
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_READBACK_MISMATCH
    ):
        deploy_rb._verify_scale_set_readback(
            {
                "metadata": {"uid": "uid-1"},
                "spec": {
                    "githubConfigUrl": "https://github.com/owner/repo",
                    "minRunners": 0,
                    "maxRunners": 99,
                    "template": {
                        "spec": {
                            "containers": [{"name": "runner", "image": FAKE_IMAGE}]
                        }
                    },
                },
            },
            expected_url="https://github.com/owner/repo",
            expected_image=FAKE_IMAGE,
        )


def test_arc_edge_guards_and_timeouts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    k8s = _FakeK8S()
    # Core v1 kind + CRD skip + collision refusal in _verify_rendered_absent.
    k8s.put(
        "ServiceAccount",
        "existing-sa",
        "runner-ns",
        {"metadata": {"name": "existing-sa"}},
    )
    crd_manifest = """---
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: autoscalingrunnersets.actions.github.com
"""
    ARC._verify_rendered_absent(
        k8s, "runner-ns", crd_manifest, ARC._ARC_CONTROLLER_TYPES
    )
    sa_manifest = """---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: existing-sa
  namespace: runner-ns
"""
    with pytest.raises(
        KUBERNETES.KubernetesError,
        match="helm_resource_already_exists:ServiceAccount/existing-sa",
    ):
        ARC._verify_rendered_absent(
            k8s, "runner-ns", sa_manifest, ARC._ARC_CONTROLLER_TYPES
        )

    # _wait_scale_set_absent and _wait_pods_absent raise on deadline expiration.
    k8s.put(
        ARC.ARC_SCALE_SET_RESOURCE, "ss-1", "runner-ns", {"metadata": {"name": "ss-1"}}
    )
    k8s.pods[("runner-ns", f"{ARC.ARC_LISTENER_LABEL}=ss-1")] = [
        {"metadata": {"name": "pod-1"}}
    ]
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_STILL_PRESENT
    ):
        ARC._wait_scale_set_absent(k8s, "runner-ns", "ss-1", timeout=0)
    with pytest.raises(KUBERNETES.KubernetesError, match=ARC.ARC_PODS_STILL_PRESENT):
        ARC._wait_pods_absent(k8s, "runner-ns", "ss-1", timeout=0)

    # DeployArcScaleSet without prior ObserveArcController raises explicit ValueError.
    action = _arc_action(tmp_path)
    deploy_ss = ARC.DeployArcScaleSet(action)
    deploy_ss.bind(_state(k8s, controller=None))
    with pytest.raises(
        ValueError, match=DELIVERY_STATE.ARC_CONTROLLER_OBSERVATION_REQUIRED
    ):
        deploy_ss.run()

    # _owned_scale_set_labels returns None when neither secret nor scale set exists.
    res_set = RESOURCES.ResourceSet(k8s, "runner-ns", OWNERSHIP_ID)
    assert ARC._owned_scale_set_labels(k8s, res_set, "absent-ss", "runner-ns") is None


def test_observe_github_namespace_ephemeral_arc_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ObserveGitHubNamespace discovers AutoscalingRunnerSets and rebinds workflow.arc."""
    runner_scope_mod = import_script_module("lib.python.core.kubernetes.runner_scope")
    target_path, spec_path = _write_offline_fixtures(tmp_path, include_arc_token=True)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(target_path))

    class _ScopeK8S(_FakeK8S):
        def __init__(self) -> None:
            super().__init__()
            self.namespaces: list[dict[str, Any]] = []
            self.scale_sets: dict[str, list[dict[str, Any]]] = {}
            self.scale_set_error: Optional[tuple[int, str]] = None

        def command(self, *args: str, **kwargs: Any) -> Any:
            if args[:2] == ("get", ARC.ARC_SCALE_SET_RESOURCE):
                if self.scale_set_error is not None:
                    code, err = self.scale_set_error
                    return RUNTIME.CommandResult(("kubectl", *args), code, "", err)
                ns = args[args.index("--namespace") + 1]
                payload = json.dumps({"items": list(self.scale_sets.get(ns, []))})
                return RUNTIME.CommandResult(("kubectl", *args), 0, payload, "")
            raise AssertionError(f"unexpected kubernetes.command call: {args}")

        def json(self, *args: str, **kwargs: Any) -> dict[str, Any]:
            if args[:2] == ("get", "namespaces"):
                return {"items": list(self.namespaces)}
            if args[:2] == ("get", "deployments"):
                raise AssertionError(
                    "ephemeral mode must not query persistent deployments"
                )
            return super().json(*args, **kwargs)

    # 1. Owned namespace discovery rebinds workflow.arc (default controller ns).
    k8s = _ScopeK8S()
    existing_ns = "repo-owned-abc123"
    prior_op = "prior-arc-op"
    ns_doc = {
        "metadata": {
            "name": existing_ns,
            "uid": "uid-ns-owned",
            "labels": {
                RESOURCES.MANAGER_LABEL: RESOURCES.MANAGER_VALUE,
                RESOURCES.OPERATION_LABEL: prior_op,
            },
        }
    }
    ss_doc = {
        "metadata": {"name": "custom-arc-set", "namespace": existing_ns, "uid": "u-ss"},
        "spec": {
            "githubConfigUrl": "https://github.com/owner/repo",
            "template": {"metadata": {"labels": _owned_labels(prior_op)}},
        },
    }
    k8s.namespaces = [ns_doc]
    k8s.put("namespace", existing_ns, "", ns_doc)
    k8s.scale_sets[existing_ns] = [ss_doc]
    k8s.put(ARC.ARC_SCALE_SET_RESOURCE, "custom-arc-set", existing_ns, ss_doc)

    parser = CLI.build_parser()
    args = parser.parse_args(
        [
            "update",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--runner-mode",
            OPTIONS.RUNNER_MODE_EPHEMERAL,
            "--dry-run",
            "--json",
        ]
    )
    wf = WORKFLOWS.WorkflowAction(args)
    wf.prepare()
    st = _state(k8s)
    obs = runner_scope_mod.ObserveGitHubNamespace(wf)
    obs.bind(st)
    obs.run()
    assert wf.runner.namespace == existing_ns
    assert wf.runner.name == "custom-arc-set"
    assert wf.runner.ownership_id == prior_op
    assert wf.arc is not None
    assert wf.arc.namespace == existing_ns
    assert wf.arc.scale_set_name == "custom-arc-set"
    assert wf.arc.ownership_id == prior_op
    assert wf.arc.controller_namespace == existing_ns

    # 2. Explicit --arc-controller-namespace is preserved when workflow.arc rebinds.
    args_explicit_ctrl = parser.parse_args(
        [
            "update",
            "--spec",
            str(spec_path),
            "--runner-root",
            "/opt/actions-runner",
            "--runner-mode",
            OPTIONS.RUNNER_MODE_EPHEMERAL,
            "--arc-controller-namespace",
            "shared-arc-ns",
            "--dry-run",
            "--json",
        ]
    )
    wf2 = WORKFLOWS.WorkflowAction(args_explicit_ctrl)
    wf2.prepare()
    obs2 = runner_scope_mod.ObserveGitHubNamespace(wf2)
    obs2.bind(_state(k8s))
    obs2.run()
    assert wf2.arc is not None
    assert wf2.arc.namespace == existing_ns
    assert wf2.arc.controller_namespace == "shared-arc-ns"

    # 3. Update without --name fails closed when no owned AutoscalingRunnerSet exists.
    k8s.scale_sets[existing_ns] = []
    k8s.objects.pop((ARC.ARC_SCALE_SET_RESOURCE, "custom-arc-set", existing_ns), None)
    wf3 = WORKFLOWS.WorkflowAction(args)
    wf3.prepare()
    obs3 = runner_scope_mod.ObserveGitHubNamespace(wf3)
    obs3.bind(_state(k8s))
    with pytest.raises(
        KUBERNETES.KubernetesError, match="runner_update_identity_missing"
    ):
        obs3.run()

    # 4. Absent ARC CRD returns empty discovery (clean fresh cluster) while RBAC errors raise.
    k8s.scale_set_error = (
        1,
        'error: the server doesn\'t have a resource type "autoscalingrunnersets"',
    )
    assert obs3._owned_arc_scale_sets(existing_ns, prior_op) == ()
    k8s.scale_set_error = (1, 'no matches for kind "AutoscalingRunnerSet"')
    assert obs3._owned_arc_scale_sets(existing_ns, prior_op) == ()
    k8s.scale_set_error = (1, "Error from server (Forbidden): access denied")
    with pytest.raises(KUBERNETES.KubernetesError):
        obs3._owned_arc_scale_sets(existing_ns, prior_op)
    k8s.scale_set_error = None
    wf3.target = replace(wf3.target, github=None)
    assert obs3._owned_arc_scale_sets(existing_ns, prior_op) == ()


def test_arc_cleanup_secret_rollback_and_delete_controller_barriers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify real Secret rollback, unmutated no-op cleanup, try/finally, and delete barriers."""
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    controller = ARC.ArcControllerObservation(
        namespace="runner-ns",
        release=action.controller_release,
        present=True,
        owned=True,
        borrowed=False,
        chart_version="0.15.1",
        revision=1,
        service_account=f"{action.controller_release}-gha-rs-controller",
        storage_uid="uid-ctrl-storage",
    )

    # 1. Pre-mutation failure (unowned scale set) leaves cleanup() returning {} (not APPLIED).
    existing_rel = HELM.HelmRelease(
        name="example-runner",
        namespace="runner-ns",
        revision=1,
        status="deployed",
        chart="gha-runner-scale-set-0.15.1",
    )
    monkeypatch.setattr(
        ARC.HelmClient, "status", lambda self, r, n, timeout: existing_rel
    )
    k8s.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "example-runner",
        "runner-ns",
        {"metadata": {"name": "example-runner"}, "spec": {}},
    )
    deploy_unowned = ARC.DeployArcScaleSet(action)
    st_unowned = _state(k8s, controller=controller)
    deploy_unowned.bind(st_unowned)
    with pytest.raises(KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_UNOWNED):
        deploy_unowned.run()
    st_unowned.failed = True
    assert deploy_unowned.cleanup() == {}

    deploy_never_ran = ARC.DeployArcScaleSet(action)
    st_never = _state(k8s, controller=controller)
    deploy_never_ran.bind(st_never)
    st_never.failed = True
    assert deploy_never_ran.cleanup() == {}

    # 2. Failed run after _apply_secrets + install_fresh deletes BOTH Secrets & waits for Pods.
    k8s2 = _FakeK8S()
    fake_chart = HELM.VerifiedChart(tmp_path / "ss.tgz", "e" * 64)

    class _ChartCtx:
        def __enter__(self) -> Any:
            return fake_chart

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(ARC, "pull_oci_chart", lambda *a, **k: _ChartCtx())
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: None)

    def dispatch(*args, on_dispatch, **kwargs):
        on_dispatch()
        return existing_rel

    monkeypatch.setattr(ARC.HelmClient, "install_fresh", dispatch)
    monkeypatch.setattr(ARC.HelmClient, "values_match", lambda *a, **kw: True)
    # Trigger read-back failure after install_fresh so workflow fails with real applied Secrets.
    monkeypatch.setattr(ARC, "read_helm_storage", lambda k, rel: None)
    uninstalled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ARC.HelmClient,
        "uninstall",
        lambda self, r, n, *, timeout: uninstalled.append((r, n)) or True,
    )
    clock = [0.0]
    monkeypatch.setattr(ARC.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ARC.time,
        "sleep",
        lambda secs: clock.__setitem__(0, clock[0] + max(float(secs), 1.0)),
    )
    k8s2.pod_polls = [[{"metadata": {"name": "runner-pod"}}], []]

    deploy_fail = ARC.DeployArcScaleSet(action)
    st_fail = _state(k8s2, controller=controller)
    deploy_fail.bind(st_fail)
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_READBACK_MISMATCH
    ):
        deploy_fail.run()
    assert k8s2.read("secret", "example-runner-arc-token", "runner-ns") is not None
    assert k8s2.read("secret", "example-runner-registry", "runner-ns") is not None

    st_fail.failed = True
    monkeypatch.setattr(
        ARC.HelmClient, "status", lambda self, r, n, timeout: existing_rel
    )
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, rel: SimpleNamespace(uid="recovered")
    )
    rb = deploy_fail.cleanup()
    assert rb["action"] == STATUS.APPLIED
    assert rb["release_removed"] is True
    assert uninstalled == [("example-runner", "runner-ns")]
    assert k8s2.read("secret", "example-runner-arc-token", "runner-ns") is None
    assert k8s2.read("secret", "example-runner-registry", "runner-ns") is None
    assert k8s2.pod_polls == []

    # 3. Even if _wait_scale_set_absent raises during cleanup, finally still recovers Secrets.
    k8s3 = _FakeK8S()
    k8s3.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "example-runner",
        "runner-ns",
        {"metadata": {"name": "example-runner"}},
    )
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: None)
    monkeypatch.setattr(ARC, "read_helm_storage", lambda k, rel: None)
    deploy_wait_fail = ARC.DeployArcScaleSet(replace(action, timeout=0))
    st_wf = _state(k8s3, controller=controller)
    deploy_wait_fail.bind(st_wf)
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_READBACK_MISMATCH
    ):
        deploy_wait_fail.run()
    assert k8s3.read("secret", "example-runner-arc-token", "runner-ns") is not None
    st_wf.failed = True
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_STILL_PRESENT
    ):
        deploy_wait_fail.cleanup()
    assert k8s3.read("secret", "example-runner-arc-token", "runner-ns") is None
    assert k8s3.read("secret", "example-runner-registry", "runner-ns") is None

    # 4. DeleteArcController barriers: scale set present, pods present, storage_uid drift, borrowed swap.
    k8s4 = _FakeK8S()
    rel_name = action.controller_release
    ctrl_rel = HELM.HelmRelease(
        name=rel_name,
        namespace="runner-ns",
        revision=1,
        status="deployed",
        chart="gha-runner-scale-set-controller-0.15.1",
    )
    k8s4.deployments[("runner-ns", f"{ARC.ARC_HELM_INSTANCE_LABEL}={rel_name}")] = [
        {
            "metadata": {
                "name": f"{rel_name}-gha-rs-controller",
                "uid": "uid-c",
                "labels": _controller_owned_labels(),
            },
            "spec": {"template": {"spec": {}}},
        }
    ]
    monkeypatch.setattr(ARC.HelmClient, "status", lambda self, r, n, timeout: ctrl_rel)
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, rel: SimpleNamespace(uid="uid-ctrl-storage")
    )

    # Scale set still present blocks uninstall.
    k8s4.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "example-runner",
        "runner-ns",
        {"metadata": {"name": "example-runner"}},
    )
    del_ctrl = ARC.DeleteArcController(action)
    del_ctrl.bind(_state(k8s4, controller=controller))
    with pytest.raises(
        KUBERNETES.KubernetesError, match=ARC.ARC_SCALE_SET_STILL_PRESENT
    ):
        del_ctrl.run()

    # Runner Pods still present blocks uninstall.
    k8s4.objects.pop((ARC.ARC_SCALE_SET_RESOURCE, "example-runner", "runner-ns"))
    k8s4.pods[("runner-ns", f"{ARC.ARC_LISTENER_LABEL}=example-runner")] = [
        {"metadata": {"name": "pod-still-alive"}}
    ]
    with pytest.raises(KUBERNETES.KubernetesError, match=ARC.ARC_PODS_STILL_PRESENT):
        del_ctrl.run()

    # storage_uid changed since observation blocks uninstall.
    k8s4.pods.clear()
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, rel: SimpleNamespace(uid="uid-different")
    )
    with pytest.raises(KUBERNETES.KubernetesError, match=ARC.ARC_CONTROLLER_UNVERIFIED):
        del_ctrl.run()

    # Replaced by borrowed controller since observation -> preserved NO_OP.
    k8s4.deployments[("runner-ns", f"{ARC.ARC_HELM_INSTANCE_LABEL}={rel_name}")] = [
        {
            "metadata": {
                "name": f"{rel_name}-gha-rs-controller",
                "uid": "uid-other",
                "labels": {"app": "external"},
            },
            "spec": {"template": {"spec": {}}},
        }
    ]
    res_borrowed = del_ctrl.run()
    assert res_borrowed["action"] == STATUS.NO_OP
    assert res_borrowed["ownership"] == "borrowed"
    assert res_borrowed["preserved"] is True
    assert del_ctrl.state.arc_retained_namespaces == {"runner-ns"}


def test_helm_pull_oci_and_upgrade_existing_negative_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cover negative error paths for pull_oci_chart, upgrade_existing, and chart version."""
    with pytest.raises(ValueError, match=OPTIONS.ARC_CHART_VERSION_INVALID):
        OPTIONS.parse_arc_chart_version("0.15.\u00e9")

    # pull_oci_chart: OSError -> helm_command_unavailable
    def raise_oserror(*a: Any, **k: Any) -> Any:
        raise OSError("missing helm")

    monkeypatch.setattr(HELM, "run_command_bounded", raise_oserror)
    with (
        pytest.raises(HELM.HelmError, match="helm_command_unavailable"),
        HELM.pull_oci_chart(
            ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "0.15.1", timeout=10
        ),
    ):
        pytest.fail("OSError must raise")

    # pull_oci_chart: non-zero exit -> helm_pull_*
    monkeypatch.setattr(
        HELM,
        "run_command_bounded",
        lambda *a, **k: RUNTIME.CommandResult(("helm",), 1, "", "network error"),
    )
    with (
        pytest.raises(HELM.HelmError, match="helm_pull_"),
        HELM.pull_oci_chart(
            ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "0.15.1", timeout=10
        ),
    ):
        pytest.fail("non-zero pull must raise")

    # pull_oci_chart: missing archive -> helm_pulled_chart_missing
    monkeypatch.setattr(
        HELM,
        "run_command_bounded",
        lambda *a, **k: RUNTIME.CommandResult(("helm",), 0, "", ""),
    )
    with (
        pytest.raises(HELM.HelmError, match="helm_pulled_chart_missing"),
        HELM.pull_oci_chart(
            ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "0.15.1", timeout=10
        ),
    ):
        pytest.fail("missing archive must raise")

    # pull_oci_chart: oversized archive -> helm_chart_archive_too_large
    monkeypatch.setattr(HELM, "_MAX_ARCHIVE_BYTES", 8)

    def write_big_archive(cmd: Sequence[str], **k: Any) -> Any:
        dest = Path(cmd[cmd.index("--destination") + 1])
        (dest / f"{ARC.ARC_SCALE_SET_CHART}-0.15.1.tgz").write_bytes(b"0123456789")
        return RUNTIME.CommandResult(("helm",), 0, "", "")

    monkeypatch.setattr(HELM, "run_command_bounded", write_big_archive)
    with (
        pytest.raises(HELM.HelmError, match="helm_chart_archive_too_large"),
        HELM.pull_oci_chart(
            ARC.ARC_CHART_REGISTRY, ARC.ARC_SCALE_SET_CHART, "0.15.1", timeout=10
        ),
    ):
        pytest.fail("oversized archive must raise")

    # HelmClient.upgrade_existing negative paths
    k8s = _FakeK8S()
    client = HELM.HelmClient(k8s)
    archive = tmp_path / "chart.tgz"
    archive.write_bytes(b"tgz")
    digest = hashlib.sha256(b"tgz").hexdigest()
    chart = HELM.VerifiedChart(archive, digest)
    monkeypatch.setattr(client, "_verify_target", lambda deadline: None)

    for bad_rev in (0, True):
        with pytest.raises(HELM.HelmError, match="helm_upgrade_revision_invalid"):
            client.upgrade_existing(
                "rel", "ns", chart, {}, expected_revision=bad_rev, timeout=10
            )

    monkeypatch.setattr(
        client,
        "_status",
        lambda r, n, d: HELM.HelmRelease("rel", "ns", 2, "deployed"),
    )
    with pytest.raises(HELM.HelmError, match="helm_upgrade_revision_mismatch"):
        client.upgrade_existing("rel", "ns", chart, {}, expected_revision=1, timeout=10)

    monkeypatch.setattr(
        client,
        "_status",
        lambda r, n, d: HELM.HelmRelease("rel", "ns", 1, "deployed"),
    )
    monkeypatch.setattr(
        client,
        "_run",
        lambda *a, **k: RUNTIME.CommandResult(("helm",), 1, "", "upgrade boom"),
    )
    with pytest.raises(HELM.HelmError, match="helm_upgrade_"):
        client.upgrade_existing("rel", "ns", chart, {}, expected_revision=1, timeout=10)

    statuses = iter(
        [
            HELM.HelmRelease("rel", "ns", 1, "deployed"),
            HELM.HelmRelease("rel", "ns", 2, "failed"),
        ]
    )
    monkeypatch.setattr(client, "_status", lambda r, n, d: next(statuses))
    monkeypatch.setattr(
        client, "_run", lambda *a, **k: RUNTIME.CommandResult(("helm",), 0, "", "")
    )
    with pytest.raises(HELM.HelmError, match="helm_upgrade_unverified"):
        client.upgrade_existing("rel", "ns", chart, {}, expected_revision=1, timeout=10)


def test_arc_mutation_hardening_all_contracts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise every exact contract, forwarding argument, and return payload in ``core.github.arc``."""
    action = _arc_action(tmp_path)

    # _controller_owned requires all three labels simultaneously.
    assert (
        ARC._controller_owned(
            {
                "metadata": {
                    "labels": {
                        ARC.ARC_MANAGED_BY_LABEL: RESOURCES.MANAGER_VALUE,
                        RESOURCES.OPERATION_LABEL: "other",
                        ARC.RUN_ID_LABEL: OWNERSHIP_ID,
                    }
                }
            },
            OWNERSHIP_ID,
        )
        is False
    )
    assert (
        ARC._controller_owned(
            {
                "metadata": {
                    "labels": {
                        ARC.ARC_MANAGED_BY_LABEL: "other",
                        RESOURCES.OPERATION_LABEL: OWNERSHIP_ID,
                        ARC.RUN_ID_LABEL: OWNERSHIP_ID,
                    }
                }
            },
            OWNERSHIP_ID,
        )
        is False
    )

    # arc_scale_set_values strips only trailing '/', never trailing 'X'.
    vals_x = ARC.arc_scale_set_values(
        github_host="github.com",
        repository="owner/repo",
        scale_set_name="ss-1",
        token_secret_name="tok-sec",
        registry_secret_name="reg-sec",
        image="reg/img:v1",
        source_root="/opt/runnerX/",
        min_runners=0,
        max_runners=2,
        controller_namespace="ctrl-ns",
        controller_service_account="ctrl-sa",
        ownership_id=OWNERSHIP_ID,
    )
    assert vals_x["template"]["spec"]["containers"][0]["command"] == [
        "/opt/runnerX/run.sh"
    ]

    # _controller_deployments and _scale_set_pods pass exact -o json argv and handle missing items key.
    json_argvs: list[tuple[str, ...]] = []

    class _JsonSpyK8S(_FakeK8S):
        def json(self, *args: str) -> Any:
            json_argvs.append(args)
            return {}

    spy_k8s = _JsonSpyK8S()
    with pytest.raises(KeyError, match="items"):
        ARC._controller_deployments(spy_k8s, "ctrl-ns", "ctrl-rel")
    assert json_argvs[-1] == (
        "get",
        "deployments",
        "-n",
        "ctrl-ns",
        "-l",
        "app.kubernetes.io/instance=ctrl-rel,app.kubernetes.io/part-of=gha-rs-controller",
        "-o",
        "json",
    )
    with pytest.raises(KeyError, match="items"):
        ARC._scale_set_pods(spy_k8s, "run-ns", "ss-1")
    assert json_argvs[-1] == (
        "get",
        "pods",
        "-n",
        "run-ns",
        "-l",
        f"{ARC.ARC_LISTENER_LABEL}=ss-1",
        "-o",
        "json",
    )

    # _verify_rendered_absent skips CRD via continue (not break) and still checks later objects.
    k8s_crd = _FakeK8S()
    k8s_crd.put(
        "deployment.v1.apps",
        "existing-dep",
        "ctrl-ns",
        {"metadata": {"name": "existing-dep"}},
    )
    manifest_crd_then_dep = (
        "apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\nmetadata:\n  name: x.example.com\n---\n"
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: existing-dep\n"
    )
    with pytest.raises(
        KUBERNETES.KubernetesError, match="helm_resource_already_exists"
    ):
        ARC._verify_rendered_absent(
            k8s_crd, "ctrl-ns", manifest_crd_then_dep, ARC._ARC_CONTROLLER_TYPES
        )

    # _wait_scale_set_absent and _wait_pods_absent exact sleep clamp and == deadline boundary.
    clock = [0.0]
    sleeps: list[float] = []
    monkeypatch.setattr(ARC.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        ARC.time,
        "sleep",
        lambda secs: (sleeps.append(float(secs)), clock.__setitem__(0, 1.0)),
    )
    k8s_wait = _FakeK8S()
    k8s_wait.put(
        ARC.ARC_SCALE_SET_RESOURCE, "ss-1", "run-ns", {"metadata": {"name": "ss-1"}}
    )
    # First call at t=0.0 sets deadline=1.0, advance to 0.8 before sleep calculation via custom clock sequence.
    clock_seq = iter([0.0, 0.8, 0.8, 1.0])
    monkeypatch.setattr(ARC.time, "monotonic", lambda: next(clock_seq))
    with pytest.raises(KUBERNETES.KubernetesError) as ss_wait_err:
        ARC._wait_scale_set_absent(k8s_wait, "run-ns", "ss-1", 1)
    assert str(ss_wait_err.value) == ARC.ARC_SCALE_SET_STILL_PRESENT
    assert sleeps == [pytest.approx(0.2)]

    sleeps.clear()
    k8s_wait.pod_polls = [
        [{"metadata": {"name": "p1"}}],
        [{"metadata": {"name": "p1"}}],
    ]
    clock_seq_p = iter([0.0, 0.8, 0.8, 1.0])
    monkeypatch.setattr(ARC.time, "monotonic", lambda: next(clock_seq_p))
    with pytest.raises(KUBERNETES.KubernetesError) as pod_wait_err:
        ARC._wait_pods_absent(k8s_wait, "run-ns", "ss-1", 1)
    assert str(pod_wait_err.value) == ARC.ARC_PODS_STILL_PRESENT
    assert sleeps == [pytest.approx(0.2)]
    monkeypatch.undo()

    # observe_arc_controller: exact status args, absent fields, present with empty deployments and storage=None.
    k8s_obs = _FakeK8S()
    status_calls: list[tuple[Any, Any, Any]] = []
    fake_helm = SimpleNamespace(
        status=lambda rel, ns, timeout=None: (
            status_calls.append((rel, ns, timeout)) or None
        )
    )
    absent_obs = ARC.observe_arc_controller(k8s_obs, action, helm=fake_helm)  # type: ignore[arg-type]
    assert status_calls == [
        (action.controller_release, action.controller_namespace, action.timeout)
    ]
    assert absent_obs == ARC.ArcControllerObservation(
        namespace=action.controller_namespace,
        release=action.controller_release,
        present=False,
        owned=False,
        borrowed=False,
        chart_version="0.15.1",
        revision=None,
        service_account=ARC._default_controller_sa(action.controller_release),
        storage_uid=None,
    )

    present_rel = HELM.HelmRelease(
        name=action.controller_release,
        namespace=action.controller_namespace,
        revision=4,
        status="deployed",
        chart=f"{ARC.ARC_CONTROLLER_CHART}-0.15.1",
    )
    storage_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, r: storage_calls.append((k, r)) or None,
    )
    fake_helm_present = SimpleNamespace(status=lambda _r, _n, timeout=None: present_rel)
    present_obs = ARC.observe_arc_controller(k8s_obs, action, helm=fake_helm_present)  # type: ignore[arg-type]
    assert storage_calls == [(k8s_obs, present_rel)]
    assert present_obs == ARC.ArcControllerObservation(
        namespace=action.controller_namespace,
        release=action.controller_release,
        present=True,
        owned=False,
        borrowed=True,
        chart_version="0.15.1",
        revision=4,
        service_account=ARC._default_controller_sa(action.controller_release),
        storage_uid=None,
    )

    # ObserveArcController.run: exact lowercase "namespace" read and full result dict.
    read_kinds: list[tuple[str, str, str]] = []
    orig_read = k8s_obs.read

    def _spy_read(kind: str, name: str, namespace: str) -> Any:
        read_kinds.append((kind, name, namespace))
        return orig_read(kind, name, namespace)

    monkeypatch.setattr(k8s_obs, "read", _spy_read)
    k8s_obs.put(
        "namespace", "explicit-ctrl-ns", "", {"metadata": {"name": "explicit-ctrl-ns"}}
    )
    explicit_action = replace(
        action,
        controller_namespace="explicit-ctrl-ns",
        controller_namespace_explicit=True,
    )
    monkeypatch.setattr(ARC, "observe_arc_controller", lambda _k, _a: absent_obs)
    obs_cb = ARC.ObserveArcController(explicit_action)
    obs_cb.bind(_state(k8s_obs))
    assert obs_cb.run() == {
        "verified": True,
        "action": STATUS.VERIFIED,
        "namespace": absent_obs.namespace,
        "release": absent_obs.release,
        "present": False,
        "ownership": ARC.ArcControllerOwnership.PLANNED_OWNED.value,
        "chart_version": "0.15.1",
        "service_account": absent_obs.service_account,
    }
    assert read_kinds == [("namespace", "explicit-ctrl-ns", "")]
    monkeypatch.undo()

    # DeployArcController: __init__, present owned NO_OP, missing deployment, fresh install, unverified checks, cleanup.
    k8s_ctrl = _FakeK8S()
    deploy_ctrl = ARC.DeployArcController(action)
    assert deploy_ctrl._install is None

    # Present owned controller when state.arc_controller is None -> observes, verifies rollout, returns exact dict.
    owned_present = ARC.ArcControllerObservation(
        namespace="ctrl-ns",
        release="ctrl-rel",
        present=True,
        owned=True,
        borrowed=False,
        chart_version="0.15.1",
        revision=2,
        service_account="ctrl-sa",
        storage_uid="st-uid-1",
    )
    obs_args: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        ARC,
        "observe_arc_controller",
        lambda k, a, helm=None: obs_args.append((k, a, helm)) or owned_present,
    )
    st_ctrl = _state(k8s_ctrl)
    deploy_ctrl.bind(st_ctrl)
    with pytest.raises(KUBERNETES.KubernetesError) as dep_miss:
        deploy_ctrl.run()
    assert str(dep_miss.value) == ARC.ARC_CONTROLLER_DEPLOYMENT_MISSING
    assert obs_args == [(k8s_ctrl, action, None)]
    assert st_ctrl.arc_controller == owned_present

    ctrl_dep_key = ("ctrl-ns", f"{ARC.ARC_HELM_INSTANCE_LABEL}=ctrl-rel")
    k8s_ctrl.deployments[ctrl_dep_key] = [
        {
            "metadata": {
                "name": "arc-ctrl-dep",
                "uid": "dep-uid-1",
                "labels": _controller_owned_labels(),
            }
        }
    ]
    rollout_calls: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        k8s_ctrl, "wait_rollout", lambda k, n, ns: rollout_calls.append((k, n, ns))
    )
    st_ctrl2 = _state(k8s_ctrl)
    deploy_ctrl2 = ARC.DeployArcController(action)
    deploy_ctrl2.bind(st_ctrl2)
    assert deploy_ctrl2.run() == {
        "verified": True,
        "action": STATUS.NO_OP,
        "ownership": ARC.ArcControllerOwnership.OWNED.value,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
        "chart_version": "0.15.1",
        "revision": 2,
        "service_account": "ctrl-sa",
        "storage_uid": "st-uid-1",
    }
    assert rollout_calls == [("deployment", "arc-ctrl-dep", "ctrl-ns")]

    # Fresh controller install path: exact pull_oci_chart args, verify_absent invoked, post-install checks.
    from contextlib import contextmanager

    pull_calls: list[tuple[Any, Any, Any, Any]] = []
    fake_chart_obj = SimpleNamespace(path=tmp_path / "c.tgz", sha256="a" * 64)

    @contextmanager
    def _spy_pull(reg: Any, chart: Any, ver: Any, *, timeout: Any = None) -> Any:
        pull_calls.append((reg, chart, ver, timeout))
        yield fake_chart_obj

    monkeypatch.setattr(ARC, "pull_oci_chart", _spy_pull)
    install_calls: list[dict[str, Any]] = []
    ctrl_installed_rel = HELM.HelmRelease(
        "ctrl-rel", "ctrl-ns", 1, "deployed", "gha-runner-scale-set-controller-0.15.1"
    )

    def _spy_install_fresh(
        self_c: Any,
        rel: Any,
        ns: Any,
        chart: Any,
        values: Any,
        *,
        verify_absent: Any,
        on_dispatch: Any,
        timeout: Any = None,
        server_dry_run: Any = True,
    ) -> Any:
        install_calls.append(
            {
                "client": self_c,
                "rel": rel,
                "ns": ns,
                "chart": chart,
                "values": values,
                "verify_absent": verify_absent,
                "timeout": timeout,
                "server_dry_run": server_dry_run,
            }
        )
        # Prove verify_absent actually calls _verify_rendered_absent (not lambda m: None).
        k8s_ctrl.put(
            "deployment.v1.apps",
            "preexisting-ctrl",
            "ctrl-ns",
            {"metadata": {"name": "preexisting-ctrl"}},
        )
        with pytest.raises(
            KUBERNETES.KubernetesError, match="helm_resource_already_exists"
        ):
            verify_absent(
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: preexisting-ctrl\n"
            )
        k8s_ctrl.objects.pop(
            ("deployment.v1.apps", "preexisting-ctrl", "ctrl-ns"), None
        )
        on_dispatch()
        return ctrl_installed_rel

    monkeypatch.setattr(ARC.HelmClient, "install_fresh", _spy_install_fresh)
    absent_ctrl = ARC.ArcControllerObservation(
        namespace="ctrl-ns",
        release="ctrl-rel",
        present=False,
        owned=False,
        borrowed=False,
        chart_version="0.15.1",
        revision=None,
        service_account="ctrl-sa",
        storage_uid=None,
    )
    # Post-install deployments missing -> exact ARC_CONTROLLER_DEPLOYMENT_MISSING.
    k8s_ctrl.deployments[ctrl_dep_key] = []
    deploy_missing_dep = ARC.DeployArcController(action)
    deploy_missing_dep.bind(_state(k8s_ctrl, controller=absent_ctrl))
    with pytest.raises(KUBERNETES.KubernetesError) as miss_post:
        deploy_missing_dep.run()
    assert str(miss_post.value) == ARC.ARC_CONTROLLER_DEPLOYMENT_MISSING

    # Post-install unverified permutations (not present, not owned, no storage_uid).
    ctrl_dep_key = ("ctrl-ns", f"{ARC.ARC_HELM_INSTANCE_LABEL}=ctrl-rel")
    k8s_ctrl.deployments[ctrl_dep_key] = [
        {
            "metadata": {
                "name": "arc-ctrl-dep",
                "uid": "dep-uid-1",
                "labels": _controller_owned_labels(),
            }
        }
    ]
    for bad_refreshed in (
        replace(owned_present, present=False),
        replace(owned_present, owned=False),
        replace(owned_present, storage_uid=None),
    ):
        monkeypatch.setattr(
            ARC, "observe_arc_controller", lambda _k, _a, helm=None, r=bad_refreshed: r
        )
        cb_bad = ARC.DeployArcController(action)
        cb_bad.bind(_state(k8s_ctrl, controller=absent_ctrl))
        with pytest.raises(KUBERNETES.KubernetesError) as unv_err:
            cb_bad.run()
        assert str(unv_err.value) == ARC.ARC_CONTROLLER_UNVERIFIED

    # Full fresh controller install success + exact return payload + cleanup (True and False).
    obs_args.clear()
    rollout_calls.clear()
    pull_calls.clear()
    install_calls.clear()
    monkeypatch.setattr(
        ARC,
        "observe_arc_controller",
        lambda k, a, helm=None: obs_args.append((k, a, helm)) or owned_present,
    )
    cb_fresh = ARC.DeployArcController(action)
    st_fresh = _state(k8s_ctrl, controller=absent_ctrl)
    cb_fresh.bind(st_fresh)
    res_fresh = cb_fresh.run()
    assert pull_calls == [
        (ARC.ARC_CHART_REGISTRY, ARC.ARC_CONTROLLER_CHART, "0.15.1", action.timeout)
    ]
    assert install_calls[-1]["chart"] is fake_chart_obj
    assert install_calls[-1]["timeout"] == action.timeout
    assert rollout_calls == [("deployment", "arc-ctrl-dep", "ctrl-ns")]
    assert obs_args[-1][2] is install_calls[-1]["client"]
    assert res_fresh == {
        "verified": True,
        "action": STATUS.APPLIED,
        "ownership": ARC.ArcControllerOwnership.OWNED.value,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
        "chart_version": "0.15.1",
        "revision": 1,
        "service_account": "ctrl-sa",
        "storage_uid": "st-uid-1",
        "deployment_uid": "dep-uid-1",
    }

    uninstall_calls: list[tuple[Any, Any, Any]] = []
    uninstall_returns = [False, True]
    monkeypatch.setattr(
        ARC.HelmClient,
        "uninstall",
        lambda _s, rel, ns, timeout=None: (
            uninstall_calls.append((rel, ns, timeout)) or uninstall_returns.pop(0)
        ),
    )
    ctrl_install = cb_fresh._install
    assert ctrl_install is not None and ctrl_install.dispatched
    assert ctrl_install.storage_uid == "st-uid-1"
    monkeypatch.setattr(ARC.HelmClient, "status", lambda *a, **kw: ctrl_installed_rel)
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, r: SimpleNamespace(uid="st-uid-1")
    )
    monkeypatch.setattr(
        ARC.HelmClient,
        "values_match",
        lambda _, r, v, timeout: (
            r == ctrl_installed_rel
            and v == install_calls[-1]["values"]
            and timeout == action.timeout
        ),
    )
    st_fresh.failed = True
    assert cb_fresh.cleanup() == {
        "action": STATUS.NO_OP,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
    }
    assert cb_fresh._install is None
    assert uninstall_calls[-1] == ("ctrl-rel", "ctrl-ns", action.timeout)
    cb_fresh._install = ctrl_install
    assert cb_fresh.cleanup() == {
        "action": STATUS.APPLIED,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
    }
    monkeypatch.undo()

    # DeployArcScaleSet: __init__, _apply_secrets, _verify_scale_set_readback, run (NO_OP/APPLIED/upgrade/fresh), cleanup.
    k8s_ss = _FakeK8S()
    ss_cb = ARC.DeployArcScaleSet(action)
    assert ss_cb._resources is None
    st_ss = _state(k8s_ss, controller=owned_present)
    ss_cb.bind(st_ss)

    # _apply_secrets checks exact registry_secret labels and Opaque token secret document.
    rs_sec = RESOURCES.ResourceSet(k8s_ss, action.namespace, action.ownership_id)
    reg_name, tok_name = ss_cb._apply_secrets(rs_sec, "tok-secret-val")
    assert reg_name == action.scale_set_name + ARC.REGISTRY_SECRET_SUFFIX
    assert tok_name == action.scale_set_name + ARC.ARC_TOKEN_SECRET_SUFFIX
    reg_doc = k8s_ss.read("secret", reg_name, action.namespace)
    tok_doc = k8s_ss.read("secret", tok_name, action.namespace)
    assert (
        reg_doc["metadata"]["labels"][RESOURCES.OPERATION_LABEL] == action.ownership_id
    )
    assert reg_doc["metadata"]["labels"][ARC.RUN_ID_LABEL] == action.ownership_id
    assert tok_doc["apiVersion"] == ARC.POD_API
    assert tok_doc["type"] == "Opaque"
    assert (
        tok_doc["metadata"]["labels"][RESOURCES.OPERATION_LABEL] == action.ownership_id
    )
    assert tok_doc["metadata"]["labels"][ARC.RUN_ID_LABEL] == action.ownership_id

    # _verify_scale_set_readback boundaries: valid min/max/containers so only uid or url fails.
    valid_tail = {
        "minRunners": action.min_runners,
        "maxRunners": action.max_runners,
        "template": {
            "spec": {"containers": [{"name": ARC.RUNNER_CONTAINER, "image": "img:1"}]}
        },
    }
    for bad_obj, exp_url, exp_img in (
        (
            {
                "metadata": {},
                "spec": {
                    "githubConfigUrl": "https://github.com/owner/repo",
                    **valid_tail,
                },
            },
            "https://github.com/owner/repo",
            "img:1",
        ),
        ({"metadata": {"uid": "u1"}, "spec": dict(valid_tail)}, "None", "img:1"),
        ({"metadata": {"uid": "u1"}, "spec": dict(valid_tail)}, "XXXX", "img:1"),
        (
            {
                "metadata": {"uid": "u1"},
                "spec": {
                    "githubConfigUrl": "https://github.com/owner/repo",
                    "minRunners": action.min_runners,
                    "maxRunners": action.max_runners,
                    "template": {
                        "spec": {"containers": [{"name": ARC.RUNNER_CONTAINER}]}
                    },
                },
            },
            "https://github.com/owner/repo",
            "None",
        ),
        (
            {
                "metadata": {"uid": "u1"},
                "spec": {
                    "githubConfigUrl": "https://github.com/owner/repo",
                    "minRunners": action.min_runners,
                    "maxRunners": action.max_runners,
                    "template": {
                        "spec": {"containers": [{"name": ARC.RUNNER_CONTAINER}]}
                    },
                },
            },
            "https://github.com/owner/repo",
            "XXXX",
        ),
    ):
        with pytest.raises(KUBERNETES.KubernetesError) as rb_err:
            ss_cb._verify_scale_set_readback(
                bad_obj, expected_url=exp_url, expected_image=exp_img
            )
        assert str(rb_err.value) == ARC.ARC_SCALE_SET_READBACK_MISMATCH

    # DeployArcScaleSet.run: fresh install, existing matching (secrets changed -> APPLIED, unchanged -> NO_OP), upgrade, borrowed controller.
    expected_runner_image = f"harbor.example.test/toolbox/runner@sha256:{'a' * 64}"
    ss_obj_valid = {
        "metadata": {"name": action.scale_set_name, "uid": "ss-uid-1"},
        "spec": {
            "githubConfigUrl": "https://github.com/owner/repo",
            "minRunners": action.min_runners,
            "maxRunners": action.max_runners,
            "template": {
                "metadata": {"labels": _owned_labels()},
                "spec": {
                    "containers": [
                        {"name": ARC.RUNNER_CONTAINER, "image": expected_runner_image}
                    ]
                },
            },
        },
    }
    k8s_ss.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        action.scale_set_name,
        action.namespace,
        ss_obj_valid,
    )
    ss_rel_1 = HELM.HelmRelease(
        action.scale_set_name,
        action.namespace,
        1,
        "deployed",
        f"{ARC.ARC_SCALE_SET_CHART}-0.15.1",
    )
    ss_rel_2 = HELM.HelmRelease(
        action.scale_set_name,
        action.namespace,
        2,
        "deployed",
        f"{ARC.ARC_SCALE_SET_CHART}-0.15.1",
    )
    ss_status_calls: list[tuple[Any, Any, Any]] = []
    ss_status_ret: list[Any] = [None, ss_rel_1, ss_rel_1, ss_rel_1]
    monkeypatch.setattr(
        ARC.HelmClient,
        "status",
        lambda _s, r, n, timeout=None: (
            ss_status_calls.append((r, n, timeout)) or ss_status_ret.pop(0)
        ),
    )
    ss_pull_calls: list[tuple[Any, Any, Any, Any]] = []

    @contextmanager
    def _spy_ss_pull(reg: Any, chart: Any, ver: Any, *, timeout: Any = None) -> Any:
        ss_pull_calls.append((reg, chart, ver, timeout))
        yield fake_chart_obj

    monkeypatch.setattr(ARC, "pull_oci_chart", _spy_ss_pull)
    ss_storage_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, r: (
            ss_storage_calls.append((k, r)) or SimpleNamespace(uid="ss-st-uid")
        ),
    )
    ss_install_calls: list[dict[str, Any]] = []

    def _spy_ss_install(
        _s: Any,
        rel: Any,
        ns: Any,
        chart: Any,
        values: Any,
        *,
        verify_absent: Any,
        on_dispatch: Any,
        timeout: Any = None,
        server_dry_run: Any = True,
    ) -> Any:
        ss_install_calls.append({"chart": chart, "values": values, "timeout": timeout})
        k8s_ss.put(
            "serviceaccount",
            "preexisting-sa",
            action.namespace,
            {"metadata": {"name": "preexisting-sa"}},
        )
        with pytest.raises(
            KUBERNETES.KubernetesError, match="helm_resource_already_exists"
        ):
            verify_absent(
                "apiVersion: v1\nkind: ServiceAccount\nmetadata:\n  name: preexisting-sa\n"
            )
        k8s_ss.objects.pop(("serviceaccount", "preexisting-sa", action.namespace), None)
        on_dispatch()
        return ss_rel_1

    monkeypatch.setattr(ARC.HelmClient, "install_fresh", _spy_ss_install)
    ss_values_match_calls: list[tuple[Any, Any, Any]] = []
    ss_values_match_ret = [True, True, False]
    monkeypatch.setattr(
        ARC.HelmClient,
        "values_match",
        lambda _s, rel, vals, timeout=None: (
            ss_values_match_calls.append((rel, vals, timeout))
            or ss_values_match_ret.pop(0)
        ),
    )
    ss_upgrade_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ARC.HelmClient,
        "upgrade_existing",
        lambda _s, r, n, ch, vals, *, expected_revision, timeout=None: (
            ss_upgrade_calls.append(
                {"chart": ch, "timeout": timeout, "rev": expected_revision}
            )
            or ss_rel_2
        ),
    )

    # 1) Fresh install
    k8s_ss.objects.pop(("secret", reg_name, action.namespace), None)
    k8s_ss.objects.pop(("secret", tok_name, action.namespace), None)
    st_fresh_ss = _state(k8s_ss, controller=owned_present)
    cb_ss_fresh = ARC.DeployArcScaleSet(action)
    cb_ss_fresh.bind(st_fresh_ss)
    res_ss_fresh = cb_ss_fresh.run()
    assert ss_status_calls[-1] == (
        action.scale_set_name,
        action.namespace,
        action.timeout,
    )
    assert ss_pull_calls[-1] == (
        ARC.ARC_CHART_REGISTRY,
        ARC.ARC_SCALE_SET_CHART,
        "0.15.1",
        action.timeout,
    )
    assert ss_install_calls[-1]["chart"] is fake_chart_obj
    assert ss_install_calls[-1]["timeout"] == action.timeout
    assert ss_install_calls[-1]["values"]["runnerScaleSetName"] == action.scale_set_name
    assert ss_install_calls[-1]["values"]["githubConfigSecret"] == tok_name
    assert ss_install_calls[-1]["values"]["template"]["spec"]["imagePullSecrets"] == [
        {"name": reg_name}
    ]
    assert ss_install_calls[-1]["values"]["controllerServiceAccount"] == {
        "namespace": "ctrl-ns",
        "name": "ctrl-sa",
    }
    assert ss_storage_calls[-1] == (k8s_ss, ss_rel_1)
    assert res_ss_fresh == {
        "verified": True,
        "action": STATUS.APPLIED,
        "runner_mode": ARC.RUNNER_MODE_EPHEMERAL,
        "namespace": action.namespace,
        "scale_set_name": action.scale_set_name,
        "scale_set_uid": "ss-uid-1",
        "github_config_url": "https://github.com/owner/repo",
        "chart_version": "0.15.1",
        "revision": 1,
        "storage_uid": "ss-st-uid",
        "min_runners": action.min_runners,
        "max_runners": action.max_runners,
        "image": expected_runner_image,
        "controller_namespace": "ctrl-ns",
        "controller_release": "ctrl-rel",
        "controller_ownership": ARC.ArcControllerOwnership.OWNED.value,
        "secret_types": [ARC.PULL_SECRET_TYPE, "Opaque"],
    }
    assert st_fresh_ss.deployment_result == res_ss_fresh

    # 2) Existing matching values, secrets unchanged -> NO_OP, borrowed controller -> controller_ownership=borrowed.
    borrowed_ctrl = replace(owned_present, owned=False, borrowed=True)
    cb_ss_noop = ARC.DeployArcScaleSet(action)
    cb_ss_noop.bind(_state(k8s_ss, controller=borrowed_ctrl))
    res_ss_noop = cb_ss_noop.run()
    assert res_ss_noop["action"] == STATUS.NO_OP
    assert (
        res_ss_noop["controller_ownership"] == ARC.ArcControllerOwnership.BORROWED.value
    )
    assert ss_values_match_calls[-1][0] is ss_rel_1
    assert ss_values_match_calls[-1][2] == action.timeout

    # 3) Existing matching values, secrets changed -> APPLIED (not NO_OP!).
    k8s_ss.objects.pop(("secret", tok_name, action.namespace), None)
    cb_ss_sec = ARC.DeployArcScaleSet(action)
    cb_ss_sec.bind(_state(k8s_ss, controller=owned_present))
    assert cb_ss_sec.run()["action"] == STATUS.APPLIED

    # 4) Existing non-matching values -> upgrade_existing receives exact chart + timeout.
    ss_pull_calls.clear()
    cb_ss_upg = ARC.DeployArcScaleSet(action)
    cb_ss_upg.bind(_state(k8s_ss, controller=owned_present))
    assert cb_ss_upg.run()["revision"] == 2
    assert ss_pull_calls[-1] == (
        ARC.ARC_CHART_REGISTRY,
        ARC.ARC_SCALE_SET_CHART,
        "0.15.1",
        action.timeout,
    )
    assert ss_upgrade_calls[-1] == {
        "chart": fake_chart_obj,
        "timeout": action.timeout,
        "rev": 1,
    }

    # DeployArcScaleSet.cleanup all combinations (created only, evidence APPLIED only, evidence NO_OP only, release + waits).
    wait_ss_calls: list[tuple[Any, Any, Any, Any]] = []
    wait_pod_calls: list[tuple[Any, Any, Any, Any]] = []
    monkeypatch.setattr(
        ARC,
        "_wait_scale_set_absent",
        lambda k, ns, n, t: wait_ss_calls.append((k, ns, n, t)),
    )
    monkeypatch.setattr(
        ARC,
        "_wait_pods_absent",
        lambda k, ns, n, t: wait_pod_calls.append((k, ns, n, t)),
    )
    cl_uninstall: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        ARC.HelmClient,
        "uninstall",
        lambda _s, r, n, timeout=None: cl_uninstall.append((r, n, timeout)) or False,
    )

    monkeypatch.setattr(ARC.HelmClient, "status", lambda *a, **kw: ss_rel_1)
    monkeypatch.setattr(
        ARC.HelmClient,
        "values_match",
        lambda _, r, v, timeout: (
            r == ss_rel_1
            and v == ss_install_calls[-1]["values"]
            and timeout == action.timeout
        ),
    )

    def _cleanup_case(
        created: list[Any], evidence: list[dict[str, str]], installed: Any
    ) -> dict[str, Any]:
        rec_called: list[bool] = []
        cb_c = ARC.DeployArcScaleSet(action)
        st_c = _state(k8s_ss)
        st_c.failed = True
        cb_c.bind(st_c)
        if installed is not None:
            cb_c._install = cb_ss_fresh._install
            assert cb_c._install is not None and cb_c._install.dispatched
            assert (cb_c._install.name, cb_c._install.namespace) == installed
            assert cb_c._install.storage_uid == "ss-st-uid"
        cb_c._resources = SimpleNamespace(
            created=created,
            evidence=evidence,
            owns=rs_sec.owns,
            recover=lambda: rec_called.append(True),
        )  # type: ignore[assignment]
        out = cb_c.cleanup()
        assert cb_c._install is None
        return {"out": out, "recovered": bool(rec_called)}

    c_noop = _cleanup_case([], [{"action": STATUS.NO_OP}], None)
    assert c_noop == {"out": {}, "recovered": False}
    c_created = _cleanup_case(
        [("Secret", "s1")], [], (action.scale_set_name, action.namespace)
    )
    assert c_created == {
        "out": {
            "action": STATUS.APPLIED,
            "namespace": action.namespace,
            "scale_set_name": action.scale_set_name,
            "release_removed": False,
        },
        "recovered": True,
    }
    assert cl_uninstall[-1] == (action.scale_set_name, action.namespace, action.timeout)
    assert wait_ss_calls == [
        (k8s_ss, action.namespace, action.scale_set_name, action.timeout)
    ]
    assert wait_pod_calls[-1] == (
        k8s_ss,
        action.namespace,
        action.scale_set_name,
        action.timeout,
    )
    c_ev = _cleanup_case([], [{"action": STATUS.APPLIED}], None)
    assert c_ev["recovered"] is True
    assert c_ev["out"]["release_removed"] is False

    # DeleteArcScaleSet.run: exact args, single-secret removal, release-only removal, exact dict.
    del_status_calls: list[tuple[Any, Any, Any]] = []
    del_status_seq = [None, ss_rel_1]
    monkeypatch.setattr(
        ARC.HelmClient,
        "status",
        lambda _s, r, n, timeout=None: (
            del_status_calls.append((r, n, timeout)) or del_status_seq.pop(0)
        ),
    )
    del_uninst_calls: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        ARC.HelmClient,
        "uninstall",
        lambda _s, r, n, timeout=None: del_uninst_calls.append((r, n, timeout)) or True,
    )
    # Case 1: only token secret exists (release absent, registry absent) -> APPLIED, secrets_removed=True.
    k8s_ss.objects.pop(("secret", reg_name, action.namespace), None)
    k8s_ss.put(
        "secret",
        tok_name,
        action.namespace,
        {"metadata": {"name": tok_name, "labels": _owned_labels()}},
    )
    wait_ss_calls.clear()
    wait_pod_calls.clear()
    del_ss1 = ARC.DeleteArcScaleSet(action)
    del_ss1.bind(_state(k8s_ss))
    assert del_ss1.run() == {
        "verified": True,
        "action": STATUS.APPLIED,
        "runner_mode": ARC.RUNNER_MODE_EPHEMERAL,
        "namespace": action.namespace,
        "scale_set_name": action.scale_set_name,
        "release_removed": False,
        "secrets_removed": True,
    }
    assert del_status_calls[-1] == (
        action.scale_set_name,
        action.namespace,
        action.timeout,
    )
    assert wait_ss_calls[-1] == (
        k8s_ss,
        action.namespace,
        action.scale_set_name,
        action.timeout,
    )
    assert wait_pod_calls[-1] == (
        k8s_ss,
        action.namespace,
        action.scale_set_name,
        action.timeout,
    )

    # Case 2: only release exists (no secrets) -> APPLIED, release_removed=True, secrets_removed=False.
    del_ss2 = ARC.DeleteArcScaleSet(action)
    del_ss2.bind(_state(k8s_ss))
    assert del_ss2.run() == {
        "verified": True,
        "action": STATUS.APPLIED,
        "runner_mode": ARC.RUNNER_MODE_EPHEMERAL,
        "namespace": action.namespace,
        "scale_set_name": action.scale_set_name,
        "release_removed": True,
        "secrets_removed": False,
    }
    assert del_uninst_calls[-1] == (
        action.scale_set_name,
        action.namespace,
        action.timeout,
    )

    # DeleteArcController.run: helm=client forwarded, exact dicts for absent, borrowed, owned (APPLIED and NO_OP).
    ctrl_del_obs_calls: list[Any] = []
    ctrl_del_seq = [absent_ctrl, borrowed_ctrl, owned_present, owned_present]
    monkeypatch.setattr(
        ARC,
        "observe_arc_controller",
        lambda _k, _a, helm=None: (
            ctrl_del_obs_calls.append(helm) or ctrl_del_seq.pop(0)
        ),
    )
    ctrl_uninst_calls: list[tuple[Any, Any, Any]] = []
    ctrl_uninst_ret = [True, False]
    monkeypatch.setattr(
        ARC.HelmClient,
        "uninstall",
        lambda _s, r, n, timeout=None: (
            ctrl_uninst_calls.append((r, n, timeout)) or ctrl_uninst_ret.pop(0)
        ),
    )
    monkeypatch.setattr(ARC, "_scale_set_pods", lambda *_a: [])

    dc1 = ARC.DeleteArcController(action)
    dc1.bind(_state(k8s_ss))
    assert dc1.run() == {
        "verified": True,
        "action": STATUS.NO_OP,
        "ownership": ARC.ArcControllerOwnership.ABSENT.value,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
        "preserved": False,
    }
    assert isinstance(ctrl_del_obs_calls[-1], ARC.HelmClient)

    dc2 = ARC.DeleteArcController(action)
    dc2.bind(_state(k8s_ss))
    assert dc2.run() == {
        "verified": True,
        "action": STATUS.NO_OP,
        "ownership": ARC.ArcControllerOwnership.BORROWED.value,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
        "chart_version": "0.15.1",
        "preserved": True,
    }

    k8s_ss.objects.pop(
        (ARC.ARC_SCALE_SET_RESOURCE, action.scale_set_name, action.namespace), None
    )
    k8s_ss.deployments[ctrl_dep_key] = k8s_ctrl.deployments[ctrl_dep_key]
    for missing in ("storage", "deployment"):
        missing_ctrl = ARC.DeleteArcController(action)
        missing_ctrl.bind(_state(k8s_ss))
        with monkeypatch.context() as patch:
            observed = (
                replace(owned_present, storage_uid=None)
                if missing == "storage"
                else owned_present
            )
            patch.setattr(
                ARC, "observe_arc_controller", lambda *a, result=observed, **kw: result
            )
            if missing == "deployment":
                patch.setattr(k8s_ss, "deployments", {})
            with pytest.raises(
                KUBERNETES.KubernetesError, match=ARC.ARC_CONTROLLER_UNVERIFIED
            ):
                missing_ctrl.run()
    assert ctrl_uninst_calls == []
    dc3 = ARC.DeleteArcController(action)
    dc3.bind(_state(k8s_ss))
    assert dc3.run() == {
        "verified": True,
        "action": STATUS.APPLIED,
        "ownership": ARC.ArcControllerOwnership.OWNED.value,
        "namespace": "ctrl-ns",
        "release": "ctrl-rel",
        "preserved": False,
    }
    assert ctrl_uninst_calls[-1] == ("ctrl-rel", "ctrl-ns", action.timeout)

    dc4 = ARC.DeleteArcController(action)
    dc4.bind(_state(k8s_ss))
    assert dc4.run()["action"] == STATUS.NO_OP


@pytest.mark.parametrize(
    ("mode", "length", "accepted"),
    [
        ("persistent", 50, True),
        ("ephemeral", 45, True),
        ("ephemeral", 46, False),
    ],
)
def test_scale_set_name_limit_during_prepare(
    tmp_path, monkeypatch, mode, length, accepted
):
    target, spec = _write_offline_fixtures(tmp_path)
    monkeypatch.setenv("CI_SKILLS_TARGET", str(target))
    args = CLI.build_parser().parse_args(
        [
            "create",
            "--runner-mode",
            mode,
            "--spec",
            str(spec),
            "--name",
            "a" * length,
            "--namespace",
            "runner-ns",
            "--runner-root",
            "/opt/actions-runner",
            "--dry-run",
        ]
    )
    workflow = WORKFLOWS.WorkflowAction(args)
    if not accepted:
        with pytest.raises(ValueError, match="^arc_scale_set_name_too_long$"):
            workflow.prepare()
        return
    workflow.prepare()
    assert workflow.runner.name == "a" * length
    if mode == "ephemeral":
        assert workflow.arc.scale_set_name == "a" * length
        with pytest.raises(ValueError, match="^arc_scale_set_name_too_long$"):
            replace(workflow.arc, scale_set_name="a" * 46)


@pytest.mark.parametrize(
    ("error", "absent"),
    [
        (
            'error: the server doesn\'t have a resource type "autoscalingrunnersets.actions.github.com"',
            True,
        ),
        (
            'NO MATCHES FOR KIND "AutoscalingRunnerSet" in version "actions.github.com/v1alpha1"',
            True,
        ),
        ("Forbidden", False),
        ('no matches for kind "AutoscalingRunnerSet"\nconnection timed out', False),
        ('forbidden: no matches for kind "AutoscalingRunnerSet"', False),
        (
            '  error: the server doesn\'t have a resource type "autoscalingrunnersets"  ',
            True,
        ),
        ("connection timed out", False),
        ('error: no matches for kind "SomethingElse"', False),
        ('unauthorized\nno matches for kind "AutoscalingRunnerSet"', False),
    ],
)
def test_scale_set_delete_confirmed_crd_absence(monkeypatch, error, absent):
    k8s = _FakeK8S()
    action = _arc_action()

    def listing(*args):
        assert args == (
            "get",
            ARC.ARC_SCALE_SET_RESOURCE,
            "--namespace",
            "runner-ns",
            "--field-selector",
            "metadata.name=example-runner",
            "-o",
            "json",
        )
        return RUNTIME.CommandResult(args, 1, "", error)

    monkeypatch.setattr(k8s, "command", listing)
    monkeypatch.setattr(HELM.HelmClient, "status", lambda *a, **kw: None)
    cb = ARC.DeleteArcScaleSet(action)
    cb.bind(_state(k8s))
    if absent:
        assert cb.run() == {
            "verified": True,
            "action": STATUS.NO_OP,
            "runner_mode": "ephemeral",
            "namespace": "runner-ns",
            "scale_set_name": "example-runner",
            "release_removed": False,
            "secrets_removed": False,
        }
    else:
        with pytest.raises(KUBERNETES.KubernetesError):
            cb.run()
    assert k8s.deleted == []


@pytest.mark.parametrize("body", ["bad", "{}", '{"items":null}', '{"items":[1]}'])
def test_arc_inventory_requires_complete_list(monkeypatch, body):
    k8s = _FakeK8S()
    monkeypatch.setattr(
        k8s, "command", lambda *a: RUNTIME.CommandResult(a, 0, body, "")
    )
    with pytest.raises(
        KUBERNETES.KubernetesError, match="^arc_scale_set_inventory_invalid$"
    ):
        ARC.arc_scale_sets(k8s, None)


def _live_controller(monkeypatch, k8s, action):
    release = HELM.HelmRelease(
        action.controller_release,
        action.controller_namespace,
        1,
        "deployed",
        "gha-runner-scale-set-controller-0.15.1",
    )

    def status(client, name, namespace, *, timeout):
        assert (name, namespace, timeout) == (
            release.name,
            release.namespace,
            action.timeout,
        )
        return release

    monkeypatch.setattr(HELM.HelmClient, "status", status)
    monkeypatch.setattr(
        ARC, "read_helm_storage", lambda k, rel: SimpleNamespace(uid="storage")
    )
    labels = _controller_owned_labels()
    k8s.deployments[
        (release.namespace, f"app.kubernetes.io/instance={release.name}")
    ] = [
        {"metadata": {"name": "controller", "uid": "uid", "labels": labels}},
    ]
    return labels


@pytest.mark.parametrize(
    ("watch", "tenant", "preserve"),
    [
        (None, "other", True),
        ("other", "other", True),
        ("runner-ns", "other", False),
        (None, "runner-ns", True),
    ],
)
def test_controller_checks_all_watched_consumers(monkeypatch, watch, tenant, preserve):
    k8s = _FakeK8S()
    action = _arc_action()
    labels = _live_controller(monkeypatch, k8s, action)
    if watch is not None:
        labels["actions.github.com/controller-watch-single-namespace"] = watch
    k8s.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "foreign",
        tenant,
        {"metadata": {"name": "foreign", "namespace": tenant}},
    )
    removed = []
    monkeypatch.setattr(
        HELM.HelmClient,
        "uninstall",
        lambda self, r, n, *, timeout: removed.append((r, n, timeout)) or True,
    )
    delete = ARC.DeleteArcController(action)
    state = _state(k8s)
    delete.bind(state)
    assert delete.run() == {
        "verified": True,
        "action": STATUS.NO_OP if preserve else STATUS.APPLIED,
        "ownership": "owned",
        "preserved": preserve,
        "namespace": "runner-ns",
        "release": action.controller_release,
    }
    assert removed == (
        [] if preserve else [(action.controller_release, "runner-ns", 30)]
    )
    assert state.arc_retained_namespaces == ({"runner-ns"} if preserve else set())


@pytest.mark.parametrize(
    "consumer",
    [
        "partial",
        "set",
        "pods",
        "foreign",
        "failed-drain",
        "foreign-without-deployment",
        "replaced",
        "collision",
        "absent",
        "empty-watch",
        "invalid-watch",
    ],
)
def test_controller_rollback_after_dispatch(monkeypatch, consumer):
    k8s = _FakeK8S()
    action = _arc_action(controller_namespace="system")
    state = _state(k8s)
    cb = ARC.DeployArcController(action)
    cb.bind(state)
    monkeypatch.setattr(HELM.HelmClient, "status", lambda *a, **kw: None)
    monkeypatch.setattr(ARC, "pull_oci_chart", lambda *a, **kw: nullcontext("chart"))
    removed = []

    def partial(
        self,
        release,
        namespace,
        chart,
        values,
        *,
        verify_absent,
        on_dispatch,
        timeout,
        server_dry_run,
    ):
        assert (release, namespace, chart, timeout, server_dry_run) == (
            action.controller_release,
            "system",
            "chart",
            30,
            False,
        )
        _assert_install_labels(values["labels"], _controller_owned_labels())
        assert set(values) == {"labels"}
        if consumer != "collision":
            on_dispatch()
        raise HELM.HelmError("helm_install_unverified")

    monkeypatch.setattr(HELM.HelmClient, "install_fresh", partial)
    with pytest.raises(HELM.HelmError, match="helm_install_unverified"):
        cb.run()
    assert cb.cleanup() == {}
    state.failed = True
    if consumer == "collision":
        monkeypatch.setattr(
            HELM.HelmClient,
            "status",
            lambda *a, **kw: pytest.fail("undispatched release"),
        )
        assert cb.cleanup() == {}
        assert state.arc_retained_namespaces == set()
        return
    if consumer == "absent":
        assert cb.cleanup() == {
            "action": STATUS.NO_OP,
            "namespace": "system",
            "release": action.controller_release,
        }
        assert state.arc_retained_namespaces == set()
        return
    labels = _live_controller(monkeypatch, k8s, action)
    monkeypatch.setattr(
        HELM.HelmClient,
        "values_match",
        lambda self, rel, values, timeout: (
            values == cb._install.values and timeout == 30
        ),
    )
    monkeypatch.setattr(
        HELM.HelmClient,
        "uninstall",
        lambda self, r, n, *, timeout: removed.append((r, n, timeout)) or True,
    )
    if consumer == "set":
        k8s.put(
            ARC.ARC_SCALE_SET_RESOURCE,
            action.scale_set_name,
            "runner-ns",
            {"metadata": {"name": action.scale_set_name}},
        )
    elif consumer == "pods":
        k8s.pods[("runner-ns", "actions.github.com/scale-set-name=example-runner")] = [
            {"metadata": {"name": "terminating"}}
        ]
    elif consumer in ("foreign", "foreign-without-deployment"):
        if consumer == "foreign-without-deployment":
            k8s.deployments.clear()
        k8s.put(
            ARC.ARC_SCALE_SET_RESOURCE,
            "foreign",
            "other",
            {"metadata": {"name": "foreign"}},
        )
    elif consumer in ("empty-watch", "invalid-watch"):
        labels[ARC.ARC_WATCH_NAMESPACE] = "" if consumer == "empty-watch" else 1
    elif consumer == "replaced":
        labels[RUN_SCOPE.RUN_ID_LABEL] = "foreign"
    elif consumer == "failed-drain":
        state.arc_retained_namespaces.add("runner-ns")
    else:
        k8s.deployments.clear()
    if consumer in ("set", "pods", "replaced", "empty-watch", "invalid-watch"):
        reason = {
            "set": ARC.ARC_SCALE_SET_STILL_PRESENT,
            "pods": ARC.ARC_PODS_STILL_PRESENT,
            "replaced": ARC.ARC_CONTROLLER_UNVERIFIED,
            "empty-watch": ARC.ARC_CONTROLLER_UNVERIFIED,
            "invalid-watch": ARC.ARC_CONTROLLER_UNVERIFIED,
        }[consumer]
        with pytest.raises(KUBERNETES.KubernetesError, match=reason):
            cb.cleanup()
    elif consumer == "partial":
        assert cb.cleanup() == {
            "action": STATUS.APPLIED,
            "namespace": "system",
            "release": action.controller_release,
        }
        assert cb.cleanup() == {}
        assert removed == [(action.controller_release, "system", 30)]
        assert not state.arc_retained_namespaces
        return
    else:
        assert cb.cleanup() == {"action": STATUS.NO_OP, "preserved": True}
    assert "system" in state.arc_retained_namespaces
    assert removed == []


@pytest.mark.parametrize(
    "fault",
    [
        "before",
        "absent",
        "partial",
        "revision",
        "chart",
        "uid",
        "values",
        "storage",
        "foreign",
        "unbound",
        "uninstall",
    ],
)
def test_partial_scale_set_rollback_checks_live_release(tmp_path, monkeypatch, fault):
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    controller = ARC.ArcControllerObservation(
        "system", "arc", True, False, True, "0.15.1", 1, "sa", "uid"
    )
    state = _state(k8s, controller=controller)
    cb = ARC.DeployArcScaleSet(action)
    cb.bind(state)
    monkeypatch.setattr(HELM.HelmClient, "status", lambda *a, **kw: None)
    monkeypatch.setattr(ARC, "pull_oci_chart", lambda *a, **kw: nullcontext("chart"))

    def partial(
        self,
        r,
        n,
        chart,
        values,
        *,
        verify_absent,
        on_dispatch,
        timeout,
        server_dry_run,
    ):
        assert (r, n, chart, timeout, server_dry_run) == (
            "example-runner",
            "runner-ns",
            "chart",
            30,
            False,
        )
        if fault != "before":
            on_dispatch()
        raise HELM.HelmError("failed")

    monkeypatch.setattr(HELM.HelmClient, "install_fresh", partial)
    with pytest.raises(HELM.HelmError, match="failed"):
        cb.run()
    state.failed = True
    if fault == "unbound":
        cb._resources = None
    if fault == "uid":
        cb._install.storage_uid = "first"
    release = HELM.HelmRelease(
        "example-runner",
        "runner-ns",
        2 if fault == "revision" else 1,
        "failed",
        "wrong" if fault == "chart" else "gha-runner-scale-set-0.15.1",
    )

    def status(self, r, n, *, timeout):
        assert fault != "before"
        assert (r, n, timeout) == ("example-runner", "runner-ns", 30)
        return None if fault == "absent" else release

    def values_match(self, rel, values, *, timeout):
        assert (
            rel is release
            and timeout == 30
            and _assert_install_labels(
                values["template"]["metadata"]["labels"], _owned_labels()
            )
        )
        return fault != "values"

    def uninstall(self, r, n, *, timeout):
        assert (r, n, timeout) == ("example-runner", "runner-ns", 30)
        assert fault in ("uninstall", "partial")
        if fault == "uninstall":
            raise HELM.HelmError("uninstall failed")
        return True

    monkeypatch.setattr(HELM.HelmClient, "status", status)
    monkeypatch.setattr(HELM.HelmClient, "values_match", values_match)
    monkeypatch.setattr(HELM.HelmClient, "uninstall", uninstall)
    monkeypatch.setattr(
        ARC,
        "read_helm_storage",
        lambda k, rel: None if fault == "storage" else SimpleNamespace(uid="second"),
    )
    if fault == "foreign":
        k8s.put(ARC.ARC_SCALE_SET_RESOURCE, "example-runner", "runner-ns", {"spec": {}})
    if fault in ("before", "absent", "partial"):
        assert cb.cleanup() == {
            "action": STATUS.APPLIED,
            "namespace": "runner-ns",
            "scale_set_name": "example-runner",
            "release_removed": fault == "partial",
        }
        assert len(k8s.deleted) == 2 and not state.arc_retained_namespaces
        return
    expected = {
        "foreign": ARC.ARC_SCALE_SET_UNOWNED,
        "unbound": ARC.ARC_SCALE_SET_UNOWNED,
        "uninstall": "uninstall failed",
    }.get(fault, "arc_rollback_identity_mismatch")
    with pytest.raises(
        HELM.HelmError if fault == "uninstall" else KUBERNETES.KubernetesError,
        match=expected,
    ):
        cb.cleanup()
    assert state.arc_retained_namespaces == {"runner-ns"}
    assert k8s.deleted == []


@pytest.mark.parametrize("controller", (True, False))
def test_losing_arc_install_does_not_remove_winner(tmp_path, monkeypatch, controller):
    """Two callers can dispatch against the same initially absent release."""
    k8s = _FakeK8S()
    action = _arc_action(tmp_path)
    observed = ARC.ArcControllerObservation(
        "runner-ns",
        action.controller_release,
        not controller,
        False,
        not controller,
        "0.15.1",
        None,
        "sa",
        None,
    )
    attempts = []
    monkeypatch.setattr(HELM.HelmClient, "status", lambda *a, **kw: None)
    monkeypatch.setattr(ARC, "pull_oci_chart", lambda *a, **kw: nullcontext("chart"))

    def dispatch(self, name, ns, chart, values, *, on_dispatch, **kwargs):
        on_dispatch()
        attempts.append(values)
        raise HELM.HelmError("lost install response")

    monkeypatch.setattr(HELM.HelmClient, "install_fresh", dispatch)
    for _ in range(2):
        callback = (
            ARC.DeployArcController(action)
            if controller
            else ARC.DeployArcScaleSet(action)
        )
        state = _state(k8s, controller=observed)
        callback.bind(state)
        with pytest.raises(HELM.HelmError, match="lost install response"):
            callback.run()
    first, second = attempts
    assert first != second
    assert callback._install.storage_uid is None
    release = HELM.HelmRelease(
        callback._install.name, action.namespace, 1, "deployed", callback._install.chart
    )
    monkeypatch.setattr(HELM.HelmClient, "status", lambda *a, **kw: release)

    def read_winner_storage(
        service: _FakeK8S, observed_release: Any
    ) -> SimpleNamespace:
        assert service is k8s
        assert observed_release is release
        return SimpleNamespace(uid="winner")

    monkeypatch.setattr(ARC, "read_helm_storage", read_winner_storage)
    monkeypatch.setattr(
        HELM.HelmClient,
        "values_match",
        lambda self, rel, values, timeout: values == first,
    )
    monkeypatch.setattr(
        HELM.HelmClient, "uninstall", lambda *a, **kw: pytest.fail("competing release")
    )
    state.failed = True
    with pytest.raises(
        KUBERNETES.KubernetesError, match="^arc_rollback_identity_mismatch$"
    ):
        callback.cleanup()
    assert state.arc_retained_namespaces == {action.namespace}
    assert k8s.deleted == []


@pytest.mark.parametrize("residual", ("set", "pod", "empty", "denied"))
def test_arc_runner_inventory_is_unfiltered(monkeypatch, residual):
    """Namespace cleanup must include Pods and scale sets of unrelated callers."""
    k8s = _FakeK8S()
    k8s.put(
        ARC.ARC_SCALE_SET_RESOURCE,
        "unrelated",
        "different-ns",
        {"metadata": {"name": "unrelated"}},
    )
    if residual == "set":
        k8s.put(
            ARC.ARC_SCALE_SET_RESOURCE,
            "other",
            "runner-ns",
            {"metadata": {"name": "other"}},
        )
    if residual == "pod":
        k8s.pods[("runner-ns", "actions.github.com/scale-set-name")] = [
            {"metadata": {"name": "other"}}
        ]
    if residual == "denied":
        monkeypatch.setattr(
            k8s, "command", lambda *a: RUNTIME.CommandResult(a, 1, "", "forbidden")
        )
        with pytest.raises(KUBERNETES.KubernetesError):
            ARC.arc_namespace_in_use(k8s, "runner-ns")
        return
    assert ARC.arc_namespace_in_use(k8s, "runner-ns") is (residual != "empty")


def test_named_arc_delete_does_not_select_a_neighbour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Select only the requested set both for ownership and for the finalizer wait."""
    k8s = _FakeK8S()
    action = _arc_action(timeout=0)
    key = (ARC.ARC_SCALE_SET_RESOURCE, action.scale_set_name, action.namespace)
    other = (ARC.ARC_SCALE_SET_RESOURCE, "other", action.namespace)
    k8s.put(*key, {"spec": {"template": {"metadata": {"labels": _owned_labels()}}}})
    k8s.put(
        *other,
        {
            "spec": {
                "template": {"metadata": {"labels": _owned_labels(OTHER_OWNERSHIP_ID)}}
            }
        },
    )
    release = HELM.HelmRelease(
        action.scale_set_name,
        action.namespace,
        1,
        "deployed",
        "gha-runner-scale-set-0.15.1",
    )
    monkeypatch.setattr(HELM.HelmClient, "status", lambda *a, **kw: release)

    def uninstall(_client: Any, name: str, namespace: str, *, timeout: int) -> bool:
        assert (name, namespace, timeout) == (
            action.scale_set_name,
            action.namespace,
            action.timeout,
        )
        del k8s.objects[key]
        return True

    monkeypatch.setattr(HELM.HelmClient, "uninstall", uninstall)
    delete = ARC.DeleteArcScaleSet(action)
    delete.bind(_state(k8s))
    assert delete.run()["release_removed"] is True
    assert list(k8s.objects) == [other]
