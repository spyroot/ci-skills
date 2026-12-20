"""Unit tests for CI17-M1 NVIDIA GPU Operator callbacks (NvidiaHealthCheck, NvidiaPauseOperator).

All Kubernetes reads and writes run against an in-memory fake service; no test
touches a live cluster.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_ROOT = REPO_ROOT / "ci-skills"
if str(SKILL_ROOT) not in sys.path:
    sys.path.insert(0, str(SKILL_ROOT))

from lib.python.core.action_modes import ActionMode
from lib.python.core.kubernetes.kubernetes import KubernetesError
from lib.python.core.kubernetes.nvidia_gpu.callbacks import (
    NvidiaHealthCheck,
    NvidiaPauseOperator,
)
from lib.python.core.kubernetes.nvidia_gpu.cli import (
    NvidiaGPUOperator,
    build_parser,
    resolve_gpu_mode,
)
from lib.python.core.kubernetes.nvidia_gpu.discovery import (
    collect_health_snapshot,
)
from lib.python.core.kubernetes.nvidia_gpu.models import (
    ALLOCATION_CONFLICT,
    ALLOCATION_DEVICE_PLUGIN,
    ALLOCATION_DRA,
    CLUSTER_POLICIES,
    DAEMONSETS,
    DEFAULT_GPU_NAMESPACE,
    DEVICE_CLASSES,
    GPU_CLUSTERS,
    LABEL_CUDA_DRIVER_FULL,
    LABEL_CUDA_RUNTIME_FULL,
    LABEL_DEPLOY_DRIVER,
    LABEL_DEPLOY_OPERANDS,
    LABEL_GPU_PRESENT,
    LABEL_GPU_PRODUCT,
    LABEL_KERNEL_FULL,
    LABEL_OSTREE_VERSION,
    LABEL_PCI_NVIDIA,
    LABEL_UPGRADE_SKIP,
    LABEL_UPGRADE_STATE,
    MACHINE_CONFIG_POOLS,
    MACHINE_CONFIGS,
    NEED_ALLOCATION_CONFLICT,
    NEED_DRIVER_CR_REQUIRED,
    NEED_MCP_DEGRADED,
    NEED_MCP_REQUIRED,
    NEED_NODE_REQUIRED,
    NODES,
    NVIDIA_DRA_DEVICE_CLASS,
    NVIDIA_DRIVERS,
    NVIDIA_GPU_RESOURCE,
    PAUSE_SCOPE_AUTO_UPGRADE,
    PAUSE_SCOPE_DRIVER,
    PAUSE_SCOPE_MCP,
    PAUSE_SCOPE_OPERANDS,
    PAUSE_SCOPE_UPGRADE_SKIP,
    PODS,
    RESOURCE_SLICES,
    GPUOperatorAction,
    GPUOperatorState,
)
from lib.python.core.kubernetes.nvidia_gpu.preflight import (
    CONFIRM_MISMATCH,
    PauseApplyError,
    apply_pause_plan,
    build_pause_plan,
    pause_plan_evidence,
)
from lib.python.core.report import plan_digest


class FakeResult:
    """Minimal command result stand-in."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        """Store exit status and stream text."""
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeK8SService:
    """In-memory Kubernetes service covering qualified reads, dry-runs, and writes."""

    def __init__(self) -> None:
        """Initialize empty cluster resource tables."""
        self.resources: dict[str, dict[str, dict[str, Any]]] = {
            CLUSTER_POLICIES: {},
            GPU_CLUSTERS: {},
            NVIDIA_DRIVERS: {},
            DEVICE_CLASSES: {},
            RESOURCE_SLICES: {},
            MACHINE_CONFIGS: {},
            MACHINE_CONFIG_POOLS: {},
            DAEMONSETS: {},
            PODS: {},
            NODES: {},
        }
        self.missing_apis: set[str] = set()
        self.forbidden_apis: set[str] = set()
        self.corrupt_json_apis: set[str] = set()
        self.get_calls: list[tuple[str, ...]] = []
        self.mutations: list[tuple[str, ...]] = []
        self.dry_run_reject: set[str] = set()

    def seed(self, resource: str, obj: dict[str, Any]) -> None:
        """Insert one object into the in-memory cluster table."""
        name = obj["metadata"]["name"]
        obj["metadata"].setdefault("resourceVersion", "1")
        self.resources.setdefault(resource, {})[name] = obj

    def command(self, *args: str, **_: Any) -> FakeResult:
        """Handle bounded kubectl get, label, and patch calls."""
        verb = args[0]
        if verb == "get":
            return self._handle_get(args)
        if verb == "label":
            return self._handle_label(args)
        if verb == "patch":
            return self._handle_patch(args)
        return FakeResult(1, stderr=f"unsupported verb {verb}")

    def json(self, *args: str, **_: Any) -> dict[str, Any]:
        """Return parsed JSON for one ``kubectl get`` call."""
        res = self._handle_get(args)
        if res.returncode:
            raise KubernetesError(res.stderr)
        return json.loads(res.stdout)

    def _handle_get(self, args: tuple[str, ...]) -> FakeResult:
        self.get_calls.append(args)
        resource = args[1]
        if resource in self.missing_apis:
            return FakeResult(
                1,
                stderr=f'error: the server doesn\'t have a resource type "{resource}"',
            )
        if resource in self.forbidden_apis:
            return FakeResult(
                1,
                stderr=f"Error from server (Forbidden): {resource} is forbidden",
            )
        if resource in self.corrupt_json_apis:
            return FakeResult(0, stdout="{not-valid-json")
        table = self.resources.get(resource, {})
        if "-o" in args:
            fmt_index = args.index("-o") + 1
            if fmt_index < len(args) and args[fmt_index] == "name":
                kind_prefix = resource.rstrip("s")
                lines = [f"{kind_prefix}/{name}" for name in sorted(table)]
                return FakeResult(0, stdout="\n".join(lines) + ("\n" if lines else ""))
        positional: list[str] = []
        skip_next = False
        for a in args[2:]:
            if skip_next:
                skip_next = False
                continue
            if a in {"-n", "-o", "--namespace", "--output"}:
                skip_next = True
                continue
            if not a.startswith("-"):
                positional.append(a)
        if positional:
            name = positional[0]
            obj = table.get(name)
            if obj is None:
                return FakeResult(1, stderr=f"{resource} {name!r} not found")
            return FakeResult(0, stdout=json.dumps(obj))
        return FakeResult(0, stdout=json.dumps({"items": list(table.values())}))

    def _handle_label(self, args: tuple[str, ...]) -> FakeResult:
        resource = args[1]
        name = args[2]
        label_expr = args[3]
        dry_run = "--dry-run=server" in args
        if f"{resource}/{name}" in self.dry_run_reject:
            return FakeResult(1, stderr="rejected by server dry-run")
        obj = self.resources.get(resource, {}).get(name)
        if obj is None:
            return FakeResult(1, stderr="not found")
        if dry_run:
            return FakeResult(0, stdout=json.dumps(obj))
        labels = obj.setdefault("metadata", {}).setdefault("labels", {})
        if label_expr.endswith("-"):
            labels.pop(label_expr[:-1], None)
        else:
            key, _, value = label_expr.partition("=")
            labels[key] = value
        self.mutations.append(args)
        return FakeResult(0, stdout=json.dumps(obj))

    def _handle_patch(self, args: tuple[str, ...]) -> FakeResult:
        resource = args[1]
        name = args[2]
        dry_run = "--dry-run=server" in args
        if f"{resource}/{name}" in self.dry_run_reject:
            return FakeResult(1, stderr="rejected by server dry-run")
        obj = self.resources.get(resource, {}).get(name)
        if obj is None:
            return FakeResult(1, stderr="not found")
        patch_idx = args.index("--patch") + 1
        ops = json.loads(args[patch_idx])
        working = json.loads(json.dumps(obj))
        for op in ops:
            parts = [_pointer_unescape(p) for p in op["path"].split("/") if p]
            if op["op"] == "test":
                cursor: Any = working
                for part in parts[:-1]:
                    if isinstance(cursor, dict) and part in cursor:
                        cursor = cursor[part]
                    else:
                        return FakeResult(
                            1,
                            stderr=f"jsonpatch test operation failed: {op['path']}",
                        )
                if (
                    not isinstance(cursor, dict)
                    or parts[-1] not in cursor
                    or cursor[parts[-1]] != op.get("value")
                ):
                    return FakeResult(
                        1, stderr=f"jsonpatch test operation failed: {op['path']}"
                    )
            elif op["op"] in {"add", "replace"}:
                cursor = working
                for part in parts[:-1]:
                    cursor = cursor.setdefault(part, {})
                cursor[parts[-1]] = op["value"]
            elif op["op"] == "remove":
                cursor = working
                for part in parts[:-1]:
                    cursor = cursor[part]
                cursor.pop(parts[-1], None)
        if dry_run:
            return FakeResult(0, stdout=json.dumps(working))
        metadata = working.setdefault("metadata", {})
        metadata["resourceVersion"] = str(int(metadata.get("resourceVersion", "1")) + 1)
        self.resources[resource][name] = working
        self.mutations.append(args)
        return FakeResult(0, stdout=json.dumps(working))


def _pointer_unescape(token: str) -> str:
    """Reverse RFC 6901 escaping for one JSON Pointer path token."""
    return token.replace("~1", "/").replace("~0", "~")


def _run_cb(callback_cls: type[Any], action: GPUOperatorAction) -> dict[str, Any]:
    cb = callback_cls(action)
    cb.state = action.state
    return cb.run()


def _make_action(
    operation: str,
    *,
    node: str = "*",
    scope: str | None = None,
    nvidia_driver: str | None = None,
    mcp: str | None = None,
    mode: ActionMode = ActionMode.LIVE_PLAN,
    confirm_plan: str | None = None,
) -> GPUOperatorAction:
    args = Namespace(
        operation=operation,
        namespace=DEFAULT_GPU_NAMESPACE,
        node=node,
        scope=scope,
        nvidia_driver=nvidia_driver,
        mcp=mcp,
        timeout=300,
        confirm_plan=confirm_plan,
        _resolved_mode=mode,
    )
    state = GPUOperatorState(namespace=DEFAULT_GPU_NAMESPACE)
    return GPUOperatorAction(
        args=args,
        state=state,
        target=None,  # type: ignore[arg-type]
        operation=operation,
        namespace=DEFAULT_GPU_NAMESPACE,
        node=node,
        scope=scope,
        nvidia_driver=nvidia_driver,
        mcp=mcp,
    )


def _seed_standard_cluster(service: FakeK8SService) -> None:
    service.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "gpu-cluster-policy", "uid": "cp-uid-1"},
            "spec": {
                "driver": {
                    "enabled": True,
                    "repository": "nvcr.io/nvidia",
                    "image": "driver",
                    "version": "570.158.01",
                    "useNvidiaDriverCRD": True,
                    "usePrecompiled": False,
                    "kernelModuleType": "auto",
                    "upgradePolicy": {"autoUpgrade": True, "maxParallelUpgrades": 1},
                },
                "operator": {"use_ocp_driver_toolkit": True, "runtimeClass": "nvidia"},
                "toolkit": {"enabled": True},
                "cdi": {"enabled": True, "default": False},
                "gfd": {"enabled": True},
                "dcgmExporter": {"serviceMonitor": {"enabled": True}},
            },
            "status": {"state": "ready"},
        },
    )
    service.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-stock", "uid": "drv-uid-1"},
            "spec": {
                "repository": "nvcr.io/nvidia",
                "image": "driver",
                "version": "580.159.03",
                "usePrecompiled": False,
                "kernelModuleType": "auto",
                "nodeSelector": {"pool": "stock"},
                "upgradePolicy": {"autoUpgrade": True},
            },
            "status": {"state": "ready"},
        },
    )
    service.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-custom-precompiled", "uid": "drv-uid-2"},
            "spec": {
                "repository": "quay.io/example/custom-driver",
                "image": "gpu-precompiled",
                "version": "570.158.01",
                "usePrecompiled": True,
                "kernelModuleType": "auto",
                "nodeSelector": {"pool": "edge"},
            },
            "status": {"state": "ready"},
        },
    )
    service.seed(
        MACHINE_CONFIGS,
        {"metadata": {"name": "99-worker-nvidia-mok-key"}},
    )
    service.seed(
        MACHINE_CONFIG_POOLS,
        {
            "metadata": {"name": "worker", "uid": "mcp-uid-1"},
            "spec": {"paused": False},
            "status": {
                "machineCount": 2,
                "readyMachineCount": 2,
                "conditions": [
                    {"type": "Updated", "status": "True"},
                    {"type": "Updating", "status": "False"},
                    {"type": "Degraded", "status": "False"},
                ],
            },
        },
    )
    service.seed(
        DAEMONSETS,
        {
            "metadata": {"name": "nvidia-mig-manager"},
            "status": {
                "desiredNumberScheduled": 0,
                "currentNumberScheduled": 0,
                "numberReady": 0,
                "updatedNumberScheduled": 0,
                "numberAvailable": 0,
            },
        },
    )
    service.seed(
        PODS,
        {
            "metadata": {"name": "nvidia-cuda-validator-abc"},
            "status": {"phase": "Succeeded", "containerStatuses": [{"ready": False}]},
        },
    )
    service.seed(
        PODS,
        {
            "metadata": {"name": "nvidia-operator-validator-xyz"},
            "status": {"phase": "Running", "containerStatuses": [{"ready": True}]},
        },
    )
    service.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-worker-1",
                "uid": "node-uid-1",
                "labels": {
                    LABEL_PCI_NVIDIA: "true",
                    LABEL_GPU_PRESENT: "true",
                    LABEL_GPU_PRODUCT: "NVIDIA-H100-NVL",
                    LABEL_CUDA_DRIVER_FULL: "570.211.01",
                    LABEL_CUDA_RUNTIME_FULL: "12.8",
                    LABEL_UPGRADE_STATE: "upgrade-done",
                    LABEL_KERNEL_FULL: "5.14.0-427.el9.x86_64",
                    LABEL_OSTREE_VERSION: "419.94.20260101",
                    "pool": "stock",
                },
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "4"}},
        },
    )
    service.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-edge-1",
                "uid": "node-uid-2",
                "labels": {
                    LABEL_PCI_NVIDIA: "true",
                    LABEL_GPU_PRESENT: "true",
                    LABEL_GPU_PRODUCT: "NVIDIA-L4",
                    LABEL_CUDA_DRIVER_FULL: "570.158.01",
                    LABEL_CUDA_RUNTIME_FULL: "12.8",
                    LABEL_UPGRADE_STATE: "upgrade-failed",
                    LABEL_UPGRADE_SKIP: "true",
                    "pool": "edge",
                },
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )


def test_health_check_surfaces_drift_non_standard_mok_and_skip() -> None:
    """NvidiaHealthCheck reports drift, non-standard pool, MOK MC, and skip/failed nodes."""
    service = FakeK8SService()
    _seed_standard_cluster(service)

    snapshot, needs = collect_health_snapshot(service, DEFAULT_GPU_NAMESPACE)
    assert needs == []
    assert snapshot["allocation_mode"] == ALLOCATION_DEVICE_PLUGIN
    assert snapshot["daemonsets"][0]["healthy"] is True
    assert all(p["ready"] for p in snapshot["pods"])

    findings = set(snapshot["findings"])
    assert "non_standard_driver_pool:pool-custom-precompiled" in findings
    assert "secure_boot_mok_machine_config:99-worker-nvidia-mok-key" in findings
    assert (
        "driver_drift:gpu-worker-1:desired=580.159.03:observed=570.211.01" in findings
    )
    assert "upgrade_failed:gpu-edge-1" in findings
    assert "upgrade_skip:gpu-edge-1" in findings


def test_health_check_dra_mode_and_conflict_detection() -> None:
    """NvidiaHealthCheck classifies DRA mode and blocks on ClusterPolicy+GPUCluster conflict."""
    service = FakeK8SService()
    service.seed(
        GPU_CLUSTERS,
        {
            "metadata": {"name": "gpu-cluster", "uid": "gc-uid-1"},
            "status": {"state": "ready"},
        },
    )
    service.seed(DEVICE_CLASSES, {"metadata": {"name": NVIDIA_DRA_DEVICE_CLASS}})
    service.seed(
        RESOURCE_SLICES,
        {
            "metadata": {"name": "slice-1"},
            "spec": {"driver": "gpu.nvidia.com", "nodeName": "gpu-worker-1"},
        },
    )
    snapshot, needs = collect_health_snapshot(service, DEFAULT_GPU_NAMESPACE)
    assert snapshot["allocation_mode"] == ALLOCATION_DRA
    assert snapshot["dra"]["device_class_present"] is True
    assert snapshot["dra"]["resource_slice_nodes"] == ["gpu-worker-1"]
    assert needs == []

    # Adding ClusterPolicy alongside GPUCluster triggers mutual-exclusion need.
    service.seed(
        CLUSTER_POLICIES,
        {"metadata": {"name": "gpu-cluster-policy", "uid": "cp-uid-1"}, "spec": {}},
    )
    conflict_snapshot, conflict_needs = collect_health_snapshot(
        service, DEFAULT_GPU_NAMESPACE
    )
    assert conflict_snapshot["allocation_mode"] == ALLOCATION_CONFLICT
    assert [n.need for n in conflict_needs] == [NEED_ALLOCATION_CONFLICT]


def test_health_check_callback_populates_state_and_survives_absent_optional_crds() -> (
    None
):
    """NvidiaHealthCheck handles absent DRA/MCO/GPUCluster APIs cleanly."""
    service = FakeK8SService()
    service.missing_apis.update(
        {GPU_CLUSTERS, DEVICE_CLASSES, RESOURCE_SLICES, MACHINE_CONFIG_POOLS}
    )
    action = _make_action("health-check")
    action.state.kubernetes = service

    result = _run_cb(NvidiaHealthCheck, action)
    assert result["verified"] is True
    assert action.state.health is not None
    assert action.state.health["machine_config_pools"] == []


@pytest.mark.parametrize(
    ("scope", "label_key", "pause_val", "resume_val"),
    [
        (PAUSE_SCOPE_UPGRADE_SKIP, LABEL_UPGRADE_SKIP, "true", None),
        (PAUSE_SCOPE_OPERANDS, LABEL_DEPLOY_OPERANDS, "false", None),
        (PAUSE_SCOPE_DRIVER, LABEL_DEPLOY_DRIVER, "false", "true"),
    ],
)
def test_pause_operator_node_scopes_plan_apply_noop_and_resume(
    scope: str,
    label_key: str,
    pause_val: str,
    resume_val: str | None,
) -> None:
    """NvidiaPauseOperator supports live-plan, digest verify, apply, NO_OP, and resume."""
    service = FakeK8SService()
    _seed_standard_cluster(service)

    # Plan pause on gpu-worker-1
    plan_action = _make_action("pause", node="gpu-worker-1", scope=scope)
    plan_action.state.kubernetes = service
    planned = _run_cb(NvidiaPauseOperator, plan_action)
    assert planned["action"] == "PLANNED"
    assert service.mutations == []
    digest = planned["plan_digest"]

    # Wrong digest must fail closed without writing
    bad_apply = _make_action(
        "pause",
        node="gpu-worker-1",
        scope=scope,
        mode=ActionMode.APPLY,
        confirm_plan="0" * 64,
    )
    bad_apply.state.kubernetes = service
    with pytest.raises(ValueError, match=CONFIRM_MISMATCH):
        _run_cb(NvidiaPauseOperator, bad_apply)
    assert service.mutations == []

    # Confirmed apply writes and reads back
    apply_action = _make_action(
        "pause",
        node="gpu-worker-1",
        scope=scope,
        mode=ActionMode.APPLY,
        confirm_plan=digest,
    )
    apply_action.state.kubernetes = service
    applied = _run_cb(NvidiaPauseOperator, apply_action)
    assert applied["action"] == "APPLIED"
    assert applied["mutated"] is True
    assert applied["observed"] == {label_key: pause_val}

    # Repeat pause is NO_OP
    repeat_action = _make_action("pause", node="gpu-worker-1", scope=scope)
    repeat_action.state.kubernetes = service
    repeat_res = _run_cb(NvidiaPauseOperator, repeat_action)
    assert repeat_res["action"] == "NO_OP"

    # Resume back to desired value
    res_plan_action = _make_action("resume", node="gpu-worker-1", scope=scope)
    res_plan_action.state.kubernetes = service
    res_planned = _run_cb(NvidiaPauseOperator, res_plan_action)
    res_apply = _make_action(
        "resume",
        node="gpu-worker-1",
        scope=scope,
        mode=ActionMode.APPLY,
        confirm_plan=res_planned["plan_digest"],
    )
    res_apply.state.kubernetes = service
    resumed = _run_cb(NvidiaPauseOperator, res_apply)
    assert resumed["action"] == "APPLIED"
    assert resumed["observed"] == {label_key: resume_val}


def test_pause_operator_auto_upgrade_guards_nvidia_driver_crd() -> None:
    """auto-upgrade scope blocks on useNvidiaDriverCRD=true without --nvidia-driver."""
    service = FakeK8SService()
    _seed_standard_cluster(service)

    missing_cr_action = _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE)
    plan, needs = build_pause_plan(missing_cr_action, service)
    assert plan is None
    assert [n.need for n in needs] == [NEED_DRIVER_CR_REQUIRED]

    # Targeting named NVIDIADriver CR succeeds and applies cleanly
    cr_action = _make_action(
        "pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="pool-stock"
    )
    cr_plan, cr_needs = build_pause_plan(cr_action, service)
    assert cr_needs == []
    assert cr_plan is not None
    assert cr_plan.before == {"autoUpgrade": True}
    assert cr_plan.after == {"autoUpgrade": False}

    apply_action = _make_action(
        "pause",
        scope=PAUSE_SCOPE_AUTO_UPGRADE,
        nvidia_driver="pool-stock",
        mode=ActionMode.APPLY,
        confirm_plan=plan_digest(pause_plan_evidence(cr_plan)),
    )
    apply_action.state.kubernetes = service
    res = _run_cb(NvidiaPauseOperator, apply_action)
    assert res["action"] == "APPLIED"
    assert res["observed"] == {"autoUpgrade": False}


def test_pause_operator_mcp_blocks_degraded_and_applies_cleanly() -> None:
    """mcp scope blocks missing --mcp or Degraded=True MCP, and pauses/resumes healthy MCP."""
    service = FakeK8SService()
    _seed_standard_cluster(service)

    no_mcp = _make_action("pause", scope=PAUSE_SCOPE_MCP)
    plan, needs = build_pause_plan(no_mcp, service)
    assert plan is None
    assert [n.need for n in needs] == [NEED_MCP_REQUIRED]

    # Healthy worker MCP pause & resume
    mcp_plan_action = _make_action("pause", scope=PAUSE_SCOPE_MCP, mcp="worker")
    mcp_plan, mcp_needs = build_pause_plan(mcp_plan_action, service)
    assert mcp_needs == []
    assert mcp_plan is not None
    assert mcp_plan.before == {"paused": False}
    assert mcp_plan.after == {"paused": True}

    apply_action = _make_action(
        "pause",
        scope=PAUSE_SCOPE_MCP,
        mcp="worker",
        mode=ActionMode.APPLY,
        confirm_plan=plan_digest(pause_plan_evidence(mcp_plan)),
    )
    apply_action.state.kubernetes = service
    res = _run_cb(NvidiaPauseOperator, apply_action)
    assert res["action"] == "APPLIED"
    assert res["observed"] == {"paused": True}

    # Degraded MCP blocks
    service.resources[MACHINE_CONFIG_POOLS]["worker"]["status"]["conditions"][2][
        "status"
    ] = "True"
    deg_plan, deg_needs = build_pause_plan(
        _make_action("resume", scope=PAUSE_SCOPE_MCP, mcp="worker"), service
    )
    assert deg_plan is None
    assert [n.need for n in deg_needs] == [NEED_MCP_DEGRADED]


def test_pause_operator_node_scope_requires_explicit_node() -> None:
    """Node-level pause scopes block when --node is wildcard '*'."""
    service = FakeK8SService()
    _seed_standard_cluster(service)
    plan, needs = build_pause_plan(
        _make_action("pause", node="*", scope=PAUSE_SCOPE_UPGRADE_SKIP), service
    )
    assert plan is None
    assert [n.need for n in needs] == [NEED_NODE_REQUIRED]


def test_cli_mode_resolution() -> None:
    """CLI defaults health-check to READ and pause/resume to LIVE_PLAN."""
    parser = build_parser()
    assert resolve_gpu_mode(parser.parse_args(["health-check"])) == ActionMode.READ
    assert (
        resolve_gpu_mode(
            parser.parse_args(["pause", "--scope", "mcp", "--mcp", "worker"])
        )
        == ActionMode.LIVE_PLAN
    )
    assert (
        resolve_gpu_mode(parser.parse_args(["pause", "--dry-run"]))
        == ActionMode.OFFLINE
    )


def test_pause_operator_blocked_by_preexisting_health_needs() -> None:
    """A ClusterPolicy/GPUCluster conflict recorded by the health read blocks pause."""
    service = FakeK8SService()
    _seed_standard_cluster(service)
    service.seed(
        GPU_CLUSTERS,
        {
            "metadata": {"name": "gpu-cluster", "uid": "gc-uid-1"},
            "status": {"state": "ready"},
        },
    )
    action = _make_action("pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP)
    action.state.kubernetes = service
    health = _run_cb(NvidiaHealthCheck, action)
    assert [n["need"] for n in health["needs"]] == [NEED_ALLOCATION_CONFLICT]

    result = _run_cb(NvidiaPauseOperator, action)
    assert result["verified"] is False
    assert [n["need"] for n in result["needs"]] == [NEED_ALLOCATION_CONFLICT]
    assert action.state.pause_plan is None
    assert service.mutations == []


def test_pause_plan_digest_binds_selector_and_node_set() -> None:
    """Selector edits and node-set changes invalidate the confirmation digest."""
    service = FakeK8SService()
    _seed_standard_cluster(service)
    plan, needs = build_pause_plan(
        _make_action(
            "pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="pool-stock"
        ),
        service,
    )
    assert needs == []
    assert plan is not None
    assert plan.selector == {"pool": "stock"}
    assert plan.node_uids == ("node-uid-1",)
    baseline = plan_digest(pause_plan_evidence(plan))

    service.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-worker-2",
                "uid": "node-uid-3",
                "labels": {LABEL_PCI_NVIDIA: "true", "pool": "stock"},
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "2"}},
        },
    )
    grown, _ = build_pause_plan(
        _make_action(
            "pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="pool-stock"
        ),
        service,
    )
    assert grown is not None
    assert grown.node_uids == ("node-uid-1", "node-uid-3")
    assert plan_digest(pause_plan_evidence(grown)) != baseline

    service.resources[NVIDIA_DRIVERS]["pool-stock"]["spec"]["nodeSelector"] = {
        "pool": "edge"
    }
    moved, _ = build_pause_plan(
        _make_action(
            "pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="pool-stock"
        ),
        service,
    )
    assert moved is not None
    assert moved.selector == {"pool": "edge"}
    assert plan_digest(pause_plan_evidence(moved)) != baseline


def test_apply_enforces_uid_and_resource_version_preconditions() -> None:
    """A concurrent write fails the guarded patch instead of being overwritten."""
    service = FakeK8SService()
    _seed_standard_cluster(service)
    plan, needs = build_pause_plan(
        _make_action("pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP),
        service,
    )
    assert needs == []
    assert plan is not None and not plan.no_op

    node = service.resources[NODES]["gpu-worker-1"]
    node["metadata"]["resourceVersion"] = "99"
    with pytest.raises(PauseApplyError) as excinfo:
        apply_pause_plan(plan, service)
    assert excinfo.value.mutated is False
    assert "k8s_precondition_failed" in str(excinfo.value)
    assert LABEL_UPGRADE_SKIP not in node["metadata"]["labels"]

    fresh_plan, _ = build_pause_plan(
        _make_action("pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP),
        service,
    )
    assert fresh_plan is not None
    applied = apply_pause_plan(fresh_plan, service)
    assert applied["mutated"] is True
    stored = service.resources[NODES]["gpu-worker-1"]
    assert stored["metadata"]["labels"][LABEL_UPGRADE_SKIP] == "true"


def test_readback_failure_preserves_mutated_state() -> None:
    """A landed write followed by a failed read-back still reports mutated."""

    class TamperingService(FakeK8SService):
        def command(self, *args: str, **kwargs: Any) -> FakeResult:
            result = super().command(*args, **kwargs)
            if (
                args[0] == "patch"
                and "--dry-run=server" not in args
                and result.returncode == 0
            ):
                self.resources[args[1]][args[2]]["metadata"]["labels"].pop(
                    LABEL_UPGRADE_SKIP, None
                )
            return result

    service = TamperingService()
    _seed_standard_cluster(service)
    plan, _ = build_pause_plan(
        _make_action("pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP),
        service,
    )
    assert plan is not None
    action = _make_action(
        "pause",
        node="gpu-worker-1",
        scope=PAUSE_SCOPE_UPGRADE_SKIP,
        mode=ActionMode.APPLY,
        confirm_plan=plan_digest(pause_plan_evidence(plan)),
    )
    action.state.kubernetes = service
    with pytest.raises(PauseApplyError) as excinfo:
        _run_cb(NvidiaPauseOperator, action)
    assert excinfo.value.mutated is True
    assert action.state.mutated is True


def test_offline_output_is_forbidden_by_mode_policy() -> None:
    """--dry-run combined with report or log persistence violates the mode policy."""
    parser = build_parser()
    with pytest.raises(ValueError, match="dry_run_cannot_write_output"):
        resolve_gpu_mode(parser.parse_args(["pause", "--dry-run", "--output-dir", "r"]))
    with pytest.raises(ValueError, match="dry_run_cannot_write_output"):
        resolve_gpu_mode(parser.parse_args(["pause", "--dry-run", "--log-file", "l"]))


def test_argument_failure_envelope_conforms_to_result_schema(capsys) -> None:
    """Mode-validation failures emit a BLOCKED envelope with the required fields."""
    args = build_parser().parse_args(["pause", "--apply", "--dry-run", "--json"])
    assert NvidiaGPUOperator(args).execute() == 2
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["status"] == "BLOCKED"
    assert envelope["operation"] == "pause"
    assert isinstance(envelope["tested_revision"], str)
    for key in (
        "schema_version",
        "kind",
        "status",
        "operation",
        "captured_at",
        "errors",
        "summary",
    ):
        assert key in envelope


def test_missing_operation_is_a_usage_error(capsys) -> None:
    """An invocation without an operation is a usage error, not a result envelope."""
    args = build_parser().parse_args(["--json"])
    assert NvidiaGPUOperator(args).execute() == 2
    captured = capsys.readouterr()
    assert "gpu_operator_operation_required" in captured.err
    assert captured.out == ""


def test_optional_list_propagates_unexpected_errors() -> None:
    """Forbidden or unparsable list responses fail instead of reading as empty."""
    service = FakeK8SService()
    _seed_standard_cluster(service)
    service.forbidden_apis.add(DAEMONSETS)
    with pytest.raises(KubernetesError, match="k8s_list_failed"):
        collect_health_snapshot(service, DEFAULT_GPU_NAMESPACE)
    service.forbidden_apis.clear()
    service.corrupt_json_apis.add(PODS)
    with pytest.raises(KubernetesError, match="k8s_list_parse_failed"):
        collect_health_snapshot(service, DEFAULT_GPU_NAMESPACE)


def test_empty_driver_selector_matches_all_gpu_nodes() -> None:
    """An NVIDIADriver without nodeSelector governs every GPU node."""
    service = FakeK8SService()
    service.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "gpu-cluster-policy", "uid": "cp-uid-1"},
            "spec": {"driver": {"enabled": True, "useNvidiaDriverCRD": True}},
            "status": {"state": "ready"},
        },
    )
    service.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-all", "uid": "drv-uid-3"},
            "spec": {"version": "580.159.03"},
            "status": {"state": "ready"},
        },
    )
    service.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-worker-1",
                "uid": "node-uid-1",
                "labels": {
                    LABEL_PCI_NVIDIA: "true",
                    LABEL_CUDA_DRIVER_FULL: "570.158.01",
                },
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "4"}},
        },
    )
    snapshot, _ = collect_health_snapshot(service, DEFAULT_GPU_NAMESPACE)
    node = snapshot["nodes"][0]
    assert node["matched_driver_crs"] == ["pool-all"]
    assert node["desired_driver_version"] == "580.159.03"
    assert node["driver_drift"] is True


def test_cluster_policy_version_wins_when_driver_crd_disabled() -> None:
    """Leftover NVIDIADriver CRs do not override the active ClusterPolicy version."""
    service = FakeK8SService()
    service.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "gpu-cluster-policy", "uid": "cp-uid-1"},
            "spec": {
                "driver": {
                    "enabled": True,
                    "version": "570.158.01",
                    "useNvidiaDriverCRD": False,
                }
            },
            "status": {"state": "ready"},
        },
    )
    service.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-leftover", "uid": "drv-uid-9"},
            "spec": {"version": "999.99.99", "nodeSelector": {"pool": "stock"}},
            "status": {"state": "ready"},
        },
    )
    service.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-worker-1",
                "uid": "node-uid-1",
                "labels": {
                    LABEL_PCI_NVIDIA: "true",
                    LABEL_CUDA_DRIVER_FULL: "570.158.01",
                    "pool": "stock",
                },
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "4"}},
        },
    )
    snapshot, _ = collect_health_snapshot(service, DEFAULT_GPU_NAMESPACE)
    node = snapshot["nodes"][0]
    assert node["matched_driver_crs"] == ["pool-leftover"]
    assert node["desired_driver_version"] == "570.158.01"
    assert node["driver_drift"] is False


def test_cli_accepts_first_explicit_node_and_namespace_overriding_defaults(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Issue #202: SingleValue must allow overriding non-None defaults while rejecting conflicts."""
    from uuid import uuid4

    from lib.python.core.runner_options import SINGULAR_CONFLICT

    cli = build_parser()
    node_a = f"gpu-node-{uuid4().hex[:8]}"
    node_b = f"gpu-node-{uuid4().hex[:8]}"
    ns_a = f"gpu-ns-{uuid4().hex[:8]}"
    ns_b = f"gpu-ns-{uuid4().hex[:8]}"

    # 1. Defaults apply when options are omitted.
    defaults = cli.parse_args(["health-check"])
    assert defaults.node == "*"
    assert defaults.namespace == DEFAULT_GPU_NAMESPACE

    # 2. First explicit --node and non-default --namespace succeed without polluting vars(args).
    explicit = cli.parse_args(["health-check", "--node", node_a, "--namespace", ns_a])
    assert explicit.node == node_a
    assert explicit.namespace == ns_a
    assert set(vars(explicit)) == set(vars(defaults))

    # 3. Equal repeats are accepted.
    repeated = cli.parse_args(
        [
            "health-check",
            "--node",
            node_a,
            "--node",
            node_a,
            "--namespace",
            ns_a,
            "--namespace",
            ns_a,
        ]
    )
    assert repeated.node == node_a
    assert repeated.namespace == ns_a

    # 4. Conflicting explicit values still fail with SINGULAR_CONFLICT.
    with pytest.raises(SystemExit) as conflict:
        cli.parse_args(["health-check", "--node", node_a, "--node", node_b])
    assert conflict.value.code == 2
    assert f"{SINGULAR_CONFLICT}--node" in capsys.readouterr().err

    # 5. Explicit default followed by a different value still conflicts.
    with pytest.raises(SystemExit) as default_then_other:
        cli.parse_args(["health-check", "--node", "*", "--node", node_a])
    assert default_then_other.value.code == 2
    assert f"{SINGULAR_CONFLICT}--node" in capsys.readouterr().err

    # 6. Conflicting non-default --namespace values fail with SINGULAR_CONFLICT.
    with pytest.raises(SystemExit) as ns_conflict:
        cli.parse_args(["health-check", "--namespace", ns_a, "--namespace", ns_b])
    assert ns_conflict.value.code == 2
    assert f"{SINGULAR_CONFLICT}--namespace" in capsys.readouterr().err


def test_machine_configs_fetched_as_names_only_and_deadline_bounded() -> None:
    """Issue #203: MachineConfigs use -o name, share error_class absent detection, and honor deadline."""
    from uuid import uuid4

    from lib.python.core.cli_api import APIError, RequestDeadline
    from lib.python.core.kubernetes.nvidia_gpu.discovery import _optional_names
    from lib.python.core.kubernetes.nvidia_gpu.models import ERR_K8S_LIST_FAILED
    from lib.python.core.kubernetes.nvidia_gpu.preflight import (
        _get_first_cluster_policy,
    )

    suffix = uuid4().hex[:8]
    mc_plain = f"00-worker-{suffix}"
    mc_mok = f"99-worker-nvidia-mok-{suffix}"
    mc_cdi = f"50-gpu-cdi-{suffix}"
    ns_custom = f"gpu-ns-{suffix}"

    svc = FakeK8SService()
    svc.seed(MACHINE_CONFIGS, {"metadata": {"name": mc_plain}})
    svc.seed(MACHINE_CONFIGS, {"metadata": {"name": mc_mok}})
    svc.seed(MACHINE_CONFIGS, {"metadata": {"name": mc_cdi}})
    snapshot, needs = collect_health_snapshot(svc, namespace=DEFAULT_GPU_NAMESPACE)
    assert needs == []
    assert snapshot["machine_configs"] == sorted([mc_cdi, mc_mok])
    assert f"secure_boot_mok_machine_config:{mc_mok}" in snapshot["findings"]
    mc_calls = [call for call in svc.get_calls if call[1] == MACHINE_CONFIGS]
    assert mc_calls == [("get", MACHINE_CONFIGS, "-o", "name")]

    class _RawNamesService:
        def __init__(self, result: FakeResult) -> None:
            self.result = result
            self.calls: list[tuple[str, ...]] = []
            self.timeouts: list[float | None] = []

        def command(self, *args: str, timeout: float | None = None) -> FakeResult:
            self.calls.append(args)
            self.timeouts.append(timeout)
            return self.result

    raw_ok = _RawNamesService(
        FakeResult(0, stdout=f"\nkind/{mc_cdi}\n  {mc_mok}  \n\n")
    )
    deadline = RequestDeadline(expires_at=500.0, monotonic=lambda: 410.0)
    assert _optional_names(
        raw_ok, MACHINE_CONFIGS, namespace=ns_custom, deadline=deadline
    ) == [mc_cdi, mc_mok]
    assert raw_ok.calls == [("get", MACHINE_CONFIGS, "-n", ns_custom, "-o", "name")]
    assert raw_ok.timeouts == [90.0]

    # Exercise error_class("resource_unavailable") and 404/notfound variants, plus preflight reuse.
    for missing_msg in (
        'the server doesn\'t have a resource type "mc"',
        'the server does not have a resource type "mc"',
        "Error from server (NotFound): the server could not find the requested resource",
        "Error from server (NotFound): not found",
        "server returned status 404",
    ):
        raw_missing = _RawNamesService(FakeResult(1, stderr=missing_msg))
        assert _optional_names(raw_missing, MACHINE_CONFIGS) == []
        assert _get_first_cluster_policy(raw_missing) is None

    raw_err = _RawNamesService(FakeResult(1, stderr="connection refused"))
    with pytest.raises(
        KubernetesError, match=f"{ERR_K8S_LIST_FAILED}:{MACHINE_CONFIGS}"
    ):
        _optional_names(raw_err, MACHINE_CONFIGS)

    # Expired shared deadline stops subsequent discovery reads immediately.
    expired = RequestDeadline(expires_at=100.0, monotonic=lambda: 100.0)
    with pytest.raises(APIError, match="request_deadline_exceeded"):
        collect_health_snapshot(svc, namespace=DEFAULT_GPU_NAMESPACE, deadline=expired)


def test_callback_chains_propagate_full_caller_timeout() -> None:
    """Issue #203: K8SAuth must receive action.target and caller timeout without 30s clamping."""
    from dataclasses import replace
    from random import Random

    from lib.python.core.kubernetes.nvidia_gpu.chains import (
        health_check_callbacks,
        pause_operator_callbacks,
    )

    rng = Random(203)
    health_timeout = rng.randint(61, 300)
    pause_timeout = rng.randint(301, 600)
    sentinel_target: Any = object()

    health_action = replace(_make_action("health-check"), target=sentinel_target)
    health_action.args.timeout = health_timeout
    health_chain = health_check_callbacks(health_action)
    assert health_chain[0].action.target is sentinel_target
    assert health_chain[0].action.timeout == health_timeout

    pause_action = replace(_make_action("pause"), target=sentinel_target)
    pause_action.args.timeout = pause_timeout
    pause_chain = pause_operator_callbacks(pause_action)
    assert pause_chain[0].action.target is sentinel_target
    assert pause_chain[0].action.timeout == pause_timeout


def test_health_check_partial_status_access_proven_and_node_scoped_pods(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Issue #203: verify execute() exit 2 on PARTIAL, access_proven rules, and scoped pods."""
    from uuid import uuid4

    from lib.python.core.kubernetes.nvidia_gpu import cli as gpu_cli
    from lib.python.core.kubernetes.nvidia_gpu.models import (
        FINDING_DAEMONSET_UNHEALTHY,
        FINDING_DRIVER_CR_UNMATCHED,
        FINDING_DRIVER_DRIFT,
        FINDING_DRIVER_POD_UNHEALTHY,
        FINDING_DRIVER_POOL_NOT_READY,
        FINDING_DRIVER_SELECTOR_OVERLAP,
        FINDING_MCP_DEGRADED,
        FINDING_UPGRADE_FAILED,
        has_unhealthy_findings,
    )
    from lib.python.sys.status import BLOCKED, DRY_RUN, PARTIAL, PASS

    suffix = uuid4().hex[:8]
    node_a = f"gpu-a-{suffix}"
    node_b = f"gpu-b-{suffix}"
    master = f"master-{suffix}"
    ns_custom = f"gpu-ns-{suffix}"
    pool_bad = f"pool-bad-{suffix}"
    pool_ok = f"pool-ok-{suffix}"

    # Independent expectation of all 8 unhealthy finding prefixes (not derived from UNHEALTHY_FINDING_PREFIXES).
    independent_unhealthy = (
        f"daemonset_unhealthy:ds-{suffix}",
        f"driver_pod_unhealthy:pod-{suffix}:CrashLoopBackOff",
        f"driver_pool_not_ready:{pool_bad}:notReady",
        f"upgrade_failed:{node_a}",
        f"mcp_degraded:worker-{suffix}",
        f"driver_selector_overlap:{node_a}:p1,p2",
        f"driver_cr_unmatched:{node_a}",
        f"driver_drift:{node_a}:desired=590:observed=580",
    )
    assert (
        FINDING_DAEMONSET_UNHEALTHY,
        FINDING_DRIVER_POD_UNHEALTHY,
        FINDING_DRIVER_POOL_NOT_READY,
        FINDING_UPGRADE_FAILED,
        FINDING_MCP_DEGRADED,
        FINDING_DRIVER_SELECTOR_OVERLAP,
        FINDING_DRIVER_CR_UNMATCHED,
        FINDING_DRIVER_DRIFT,
    ) == tuple(f"{item.split(':', 1)[0]}:" for item in independent_unhealthy)
    for finding in independent_unhealthy:
        assert has_unhealthy_findings([finding]) is True
    assert (
        has_unhealthy_findings(
            [
                "cluster_policy_non_standard_driver",
                f"non_standard_driver_pool:{pool_bad}",
                f"secure_boot_mok_machine_config:99-mok-{suffix}",
                f"mcp_paused:worker-{suffix}",
                f"mcp_updating:worker-{suffix}",
                f"upgrade_skip:{node_a}",
                f"operands_paused:{node_a}",
            ]
        )
        is False
    )

    # Scoped pods: keep controller + target-node driver/validator/operand; exclude other node & unscheduled.
    svc = FakeK8SService()
    svc.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": pool_bad, "uid": f"u1-{suffix}"},
            "spec": {"driverType": "gpu", "version": "590.48.01"},
            "status": {"state": "notReady"},
        },
    )
    svc.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": pool_ok, "uid": f"u2-{suffix}"},
            "spec": {"driverType": "gpu", "version": "590.48.01"},
            "status": {"state": "Ready"},
        },
    )
    svc.seed(
        PODS,
        {
            "metadata": {"name": f"gpu-operator-ctrl-{suffix}"},
            "spec": {"nodeName": master},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"ready": True, "state": {"running": {}}}],
            },
        },
    )
    svc.seed(
        PODS,
        {
            "metadata": {"name": f"nvidia-operator-validator-a-{suffix}"},
            "spec": {"nodeName": node_a},
            "status": {
                "phase": "Running",
                "containerStatuses": [{"ready": True, "state": {"running": {}}}],
            },
        },
    )
    svc.seed(
        PODS,
        {
            "metadata": {"name": f"nvidia-driver-daemonset-a-{suffix}"},
            "spec": {"nodeName": node_a},
            "status": {
                "phase": "Pending",
                "containerStatuses": [
                    {
                        "ready": False,
                        "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                    }
                ],
            },
        },
    )
    svc.seed(
        PODS,
        {
            "metadata": {"name": f"nvidia-driver-daemonset-b-{suffix}"},
            "spec": {"nodeName": node_b},
            "status": {
                "phase": "Pending",
                "containerStatuses": [
                    {
                        "ready": False,
                        "state": {"waiting": {"reason": "ImagePullBackOff"}},
                    }
                ],
            },
        },
    )
    svc.seed(
        PODS,
        {
            "metadata": {"name": f"nvidia-dcgm-exporter-unsched-{suffix}"},
            "spec": {},
            "status": {"phase": "Pending", "containerStatuses": []},
        },
    )

    scoped, _ = collect_health_snapshot(
        svc, namespace=DEFAULT_GPU_NAMESPACE, node_filter=node_a
    )
    assert f"driver_pool_not_ready:{pool_bad}:notReady" in scoped["findings"]
    assert all(pool_ok not in f for f in scoped["findings"])
    assert (
        f"driver_pod_unhealthy:nvidia-driver-daemonset-a-{suffix}:CrashLoopBackOff"
        in scoped["findings"]
    )
    assert all(
        f"nvidia-driver-daemonset-b-{suffix}" not in f for f in scoped["findings"]
    )
    pod_map = {pod["name"]: pod for pod in scoped["pods"]}
    assert set(pod_map) == {
        f"gpu-operator-ctrl-{suffix}",
        f"nvidia-operator-validator-a-{suffix}",
        f"nvidia-driver-daemonset-a-{suffix}",
    }
    assert pod_map[f"gpu-operator-ctrl-{suffix}"]["node_name"] == master
    assert pod_map[f"nvidia-driver-daemonset-a-{suffix}"]["node_name"] == node_a

    # End-to-end execute() verification: --dry-run, PARTIAL (exit 2), PASS (exit 0),
    # post-auth BLOCKED (access_proven=False), and malformed findings fail-closed.
    fake_target: Any = Namespace(
        kubernetes=None,
        tested_revision=f"rev-{suffix}",
        source_file=None,
        source_kind="env",
        skill=None,
    )
    monkeypatch.setattr(gpu_cli, "resolve_target", lambda *a, **k: fake_target)
    monkeypatch.setattr(gpu_cli, "bind_sources", lambda target, **k: target)
    cli = build_parser()

    # 1. --dry-run -> exit 0, DRY_RUN, access_proven=False, filters.node present.
    dry_args = cli.parse_args(
        [
            "health-check",
            "--dry-run",
            "--node",
            node_a,
            "--namespace",
            ns_custom,
            "--json",
        ]
    )
    assert NvidiaGPUOperator(dry_args).execute() == 0
    dry_doc = json.loads(capsys.readouterr().out)
    assert dry_doc["status"] == DRY_RUN
    assert dry_doc["access_proven"] is False
    assert dry_doc["filters"] == {"namespace": ns_custom, "node": node_a}

    # 2. Unhealthy health-check -> exit 2, PARTIAL, access_proven=True.
    class _FakeRunner:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def run(self) -> None:
            self._fn()

    def _run_unhealthy(action: GPUOperatorAction) -> _FakeRunner:
        def _do() -> None:
            action.state.access_evidence = {"kubernetes": {"verified": True}}
            action.state.health = scoped

        return _FakeRunner(_do)

    monkeypatch.setattr(gpu_cli, "workflow", _run_unhealthy)
    partial_args = cli.parse_args(
        ["health-check", "--node", node_a, "--namespace", ns_custom, "--json"]
    )
    assert NvidiaGPUOperator(partial_args).execute() == 2
    partial_doc = json.loads(capsys.readouterr().out)
    assert partial_doc["status"] == PARTIAL
    assert partial_doc["access_proven"] is True
    assert partial_doc["filters"] == {"namespace": ns_custom, "node": node_a}

    # 3. Healthy (informational-only findings) -> exit 0, PASS, access_proven=True, no node filter when '*'.
    def _run_healthy(action: GPUOperatorAction) -> _FakeRunner:
        def _do() -> None:
            action.state.access_evidence = {"kubernetes": {"verified": True}}
            action.state.health = {
                "findings": [f"secure_boot_mok_machine_config:99-mok-{suffix}"]
            }

        return _FakeRunner(_do)

    monkeypatch.setattr(gpu_cli, "workflow", _run_healthy)
    pass_args = cli.parse_args(["health-check", "--json"])
    assert NvidiaGPUOperator(pass_args).execute() == 0
    pass_doc = json.loads(capsys.readouterr().out)
    assert pass_doc["status"] == PASS
    assert pass_doc["access_proven"] is True
    assert pass_doc["filters"] == {"namespace": DEFAULT_GPU_NAMESPACE}

    # 4. Post-auth KubernetesError (403/timeout) -> exit 2, BLOCKED, access_proven=False!
    def _run_post_auth_failure(action: GPUOperatorAction) -> _FakeRunner:
        def _do() -> None:
            action.state.access_evidence = {"kubernetes": {"verified": True}}
            raise KubernetesError(f"{FINDING_DAEMONSET_UNHEALTHY}forbidden")

        return _FakeRunner(_do)

    monkeypatch.setattr(gpu_cli, "workflow", _run_post_auth_failure)
    blocked_args = cli.parse_args(["health-check", "--json"])
    assert NvidiaGPUOperator(blocked_args).execute() == 2
    blocked_doc = json.loads(capsys.readouterr().out)
    assert blocked_doc["status"] == BLOCKED
    assert blocked_doc["access_proven"] is False

    # 5. Malformed findings (non-list string) fails closed -> BLOCKED, access_proven=False.
    def _run_corrupt_findings(action: GPUOperatorAction) -> _FakeRunner:
        def _do() -> None:
            action.state.access_evidence = {"kubernetes": {"verified": True}}
            action.state.health = {"findings": "not-a-list"}  # type: ignore[dict-item]

        return _FakeRunner(_do)

    monkeypatch.setattr(gpu_cli, "workflow", _run_corrupt_findings)
    corrupt_args = cli.parse_args(["health-check", "--json"])
    assert NvidiaGPUOperator(corrupt_args).execute() == 2
    corrupt_doc = json.loads(capsys.readouterr().out)
    assert corrupt_doc["status"] == BLOCKED
    assert corrupt_doc["access_proven"] is False


def test_callbacks_full_contract_and_state_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NvidiaHealthCheck and NvidiaPauseOperator preserve all kwargs, keys, and state fields."""
    from lib.python.core.cli_api import RequestDeadline
    from lib.python.core.kubernetes.nvidia_gpu import callbacks as gpu_callbacks

    # 1. NvidiaHealthCheck forwards namespace, node_filter, deadline and returns all keys.
    service = FakeK8SService()
    _seed_standard_cluster(service)
    service.seed(
        GPU_CLUSTERS,
        {
            "metadata": {"name": "gpu-cluster", "uid": "gc-uid-1"},
            "status": {"state": "ready"},
        },
    )
    deadline = RequestDeadline(expires_at=999.0, monotonic=lambda: 100.0)
    captured_kwargs: list[dict[str, Any]] = []
    real_collect = gpu_callbacks.collect_health_snapshot

    def _spy_collect(*args: Any, **kwargs: Any) -> Any:
        captured_kwargs.append(dict(kwargs))
        return real_collect(*args, **kwargs)

    monkeypatch.setattr(gpu_callbacks, "collect_health_snapshot", _spy_collect)
    hc_action = _make_action("health-check", node="gpu-worker-1")
    hc_action = GPUOperatorAction(
        args=hc_action.args,
        state=hc_action.state,
        target=hc_action.target,
        operation="health-check",
        namespace="custom-gpu-ns",
        node="gpu-worker-1",
    )
    hc_action.state.kubernetes = service
    hc_action.state.deadline = deadline
    hc_res = _run_cb(NvidiaHealthCheck, hc_action)
    assert captured_kwargs == [
        {
            "namespace": "custom-gpu-ns",
            "node_filter": "gpu-worker-1",
            "deadline": deadline,
        }
    ]
    assert set(hc_res) == {
        "allocation_mode",
        "node_count",
        "driver_pool_count",
        "daemonset_count",
        "finding_count",
        "findings",
        "needs",
        "verified",
    }
    assert hc_res["allocation_mode"] == ALLOCATION_CONFLICT
    assert hc_res["node_count"] == 1
    assert hc_res["driver_pool_count"] == 2
    assert hc_res["daemonset_count"] == 1
    assert hc_res["finding_count"] == len(hc_res["findings"])
    assert hc_res["verified"] is True
    assert len(hc_res["needs"]) == 1
    assert set(hc_res["needs"][0]) == {"need", "evidence", "supply"}
    assert hc_res["needs"][0]["need"] == NEED_ALLOCATION_CONFLICT
    assert hc_res["needs"][0]["evidence"]
    assert hc_res["needs"][0]["supply"]

    # 2. NvidiaPauseOperator returns full blocked payload for preexisting needs.
    blocked_action = _make_action(
        "pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP
    )
    blocked_action.state.kubernetes = service
    blocked_action.state.needs.extend(hc_action.state.needs)
    pre_res = _run_cb(NvidiaPauseOperator, blocked_action)
    assert pre_res == {
        "action": "pause",
        "scope": PAUSE_SCOPE_UPGRADE_SKIP,
        "needs": [
            {
                "need": item.need,
                "evidence": item.evidence,
                "supply": item.supply,
            }
            for item in hc_action.state.needs
        ],
        "verified": False,
    }

    # 3. NvidiaPauseOperator records needs from build_pause_plan and returns full payload.
    clean_service = FakeK8SService()
    _seed_standard_cluster(clean_service)
    need_action = _make_action("pause", node="*", scope=PAUSE_SCOPE_UPGRADE_SKIP)
    need_action.state.kubernetes = clean_service
    need_res = _run_cb(NvidiaPauseOperator, need_action)
    assert len(need_action.state.needs) == 1
    assert need_action.state.needs[0].need == NEED_NODE_REQUIRED
    assert need_res == {
        "action": "pause",
        "scope": PAUSE_SCOPE_UPGRADE_SKIP,
        "needs": [
            {
                "need": need_action.state.needs[0].need,
                "evidence": need_action.state.needs[0].evidence,
                "supply": need_action.state.needs[0].supply,
            }
        ],
        "verified": False,
    }

    # 4. LIVE_PLAN without _resolved_mode attribute defaults to planning and returns all keys.
    plan_action = _make_action(
        "pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP
    )
    delattr(plan_action.args, "_resolved_mode")
    plan_action.state.kubernetes = clean_service
    planned = _run_cb(NvidiaPauseOperator, plan_action)
    assert plan_action.state.pause_plan is not None
    assert set(planned) == {
        "action",
        "plan",
        "plan_digest",
        "server_dry_run_ok",
        "verified",
    }
    assert planned["action"] == "PLANNED"
    assert planned["server_dry_run_ok"] is True
    assert planned["verified"] is True
    assert planned["plan"] == pause_plan_evidence(plan_action.state.pause_plan)

    # 5. APPLY records state.mutated=True and returns scope + plan_digest.
    apply_action = _make_action(
        "pause",
        node="gpu-worker-1",
        scope=PAUSE_SCOPE_UPGRADE_SKIP,
        mode=ActionMode.APPLY,
        confirm_plan=planned["plan_digest"],
    )
    apply_action.state.kubernetes = clean_service
    applied = _run_cb(NvidiaPauseOperator, apply_action)
    assert apply_action.state.mutated is True
    assert applied["scope"] == PAUSE_SCOPE_UPGRADE_SKIP
    assert applied["plan_digest"] == planned["plan_digest"]

    # 6. APPLY on already-desired state (NO_OP) records state.mutated=False.
    noop_plan_action = _make_action(
        "pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP
    )
    noop_plan_action.state.kubernetes = clean_service
    noop_planned = _run_cb(NvidiaPauseOperator, noop_plan_action)
    assert noop_planned["action"] == "NO_OP"
    noop_apply = _make_action(
        "pause",
        node="gpu-worker-1",
        scope=PAUSE_SCOPE_UPGRADE_SKIP,
        mode=ActionMode.APPLY,
        confirm_plan=noop_planned["plan_digest"],
    )
    noop_apply.state.kubernetes = clean_service
    noop_applied = _run_cb(NvidiaPauseOperator, noop_apply)
    assert noop_applied["mutated"] is False
    assert noop_apply.state.mutated is False


def test_cli_parser_spec_and_mode_resolution_all_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_parser and resolve_gpu_mode preserve every argument definition and flag."""
    from lib.python.core.kubernetes.nvidia_gpu import cli as gpu_cli
    from lib.python.core.kubernetes.nvidia_gpu.models import (
        DEFAULT_GPU_TIMEOUT,
        GPU_OPERATOR_KIND,
        GPU_OPERATOR_MODE_POLICY,
        PAUSE_SCOPES,
    )
    from lib.python.core.runner_options import SingleValue

    p_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_parser = gpu_cli.parser

    def _spy_parser(*args: Any, **kwargs: Any) -> Any:
        p_calls.append((args, dict(kwargs)))
        return real_parser(*args, **kwargs)

    monkeypatch.setattr(gpu_cli, "parser", _spy_parser)
    p = build_parser()
    assert p_calls == [
        (
            ("Inspect and manage NVIDIA GPU Operator resources on OpenShift.",),
            {"kind": GPU_OPERATOR_KIND},
        )
    ]
    assert p.description == (
        "Inspect and manage NVIDIA GPU Operator resources on OpenShift."
    )
    assert p.get_default("kind") == GPU_OPERATOR_KIND

    by_dest = {a.dest: a for a in p._actions}
    op_act = by_dest["operation"]
    assert op_act.nargs == "?"
    assert op_act.choices == ("health-check", "pause", "resume")
    assert op_act.metavar == "OPERATION"

    ns_act = by_dest["namespace"]
    assert isinstance(ns_act, SingleValue)
    assert ns_act.option_strings == ["--namespace"]
    assert ns_act.default == DEFAULT_GPU_NAMESPACE
    assert ns_act.metavar == "NAME"
    assert ns_act.help == "NVIDIA GPU Operator namespace (default: nvidia-gpu-operator)"

    node_act = by_dest["node"]
    assert isinstance(node_act, SingleValue)
    assert node_act.option_strings == ["--node"]
    assert node_act.default == "*"
    assert node_act.metavar == "NODE"
    assert node_act.help == "Target node name or '*' for all GPU nodes (default: '*')"

    scope_act = by_dest["scope"]
    assert isinstance(scope_act, SingleValue)
    assert scope_act.option_strings == ["--scope"]
    assert scope_act.choices == PAUSE_SCOPES
    assert scope_act.metavar == "SCOPE"
    assert (
        scope_act.help
        == "Pause/resume scope: upgrade-skip, operands, driver, auto-upgrade, or mcp"
    )

    drv_act = by_dest["nvidia_driver"]
    assert isinstance(drv_act, SingleValue)
    assert drv_act.option_strings == ["--nvidia-driver"]
    assert drv_act.metavar == "NAME"
    assert drv_act.help == "NVIDIADriver CR name for auto-upgrade pause/resume"

    mcp_act = by_dest["mcp"]
    assert isinstance(mcp_act, SingleValue)
    assert mcp_act.option_strings == ["--mcp"]
    assert mcp_act.metavar == "NAME"
    assert mcp_act.help == "OpenShift MachineConfigPool name for mcp pause/resume"

    to_act = by_dest["timeout"]
    assert to_act.option_strings == ["--timeout"]
    assert to_act.type is int
    assert to_act.default == DEFAULT_GPU_TIMEOUT
    assert to_act.metavar == "SECONDS"
    assert to_act.help == "Positive operation deadline in seconds (default: 600)"

    lp_act = by_dest["live_plan"]
    assert lp_act.option_strings == ["--live-plan"]
    assert lp_act.default is False
    assert (
        lp_act.help
        == "Read cluster state, server-dry-run, and emit an apply-ready digest"
    )

    ap_act = by_dest["apply"]
    assert ap_act.option_strings == ["--apply"]
    assert ap_act.default is False
    assert ap_act.help == "Execute a confirmed pause or resume mutation"

    cp_act = by_dest["confirm_plan"]
    assert cp_act.option_strings == ["--confirm-plan"]
    assert cp_act.metavar == "SHA256"
    assert cp_act.help == "Exact plan_digest returned by --live-plan"

    ro_act = by_dest["receipt_out"]
    assert ro_act.option_strings == ["--receipt-out"]
    assert ro_act.metavar == "PATH"
    assert ro_act.help == "Write one portable live receipt"

    # Spy validate_action_mode to ensure every argument is forwarded accurately.
    forwarded: list[dict[str, Any]] = []
    real_validate = gpu_cli.validate_action_mode

    def _spy_validate(**kwargs: Any) -> ActionMode:
        forwarded.append(dict(kwargs))
        return real_validate(**kwargs)

    monkeypatch.setattr(gpu_cli, "validate_action_mode", _spy_validate)
    args = p.parse_args(
        [
            "pause",
            "--apply",
            "--confirm-plan",
            "a" * 64,
            "--receipt-out",
            "/tmp/rec.json",
            "--output-dir",
            "/tmp/out",
            "--timeout",
            "120",
        ]
    )
    assert resolve_gpu_mode(args) == ActionMode.APPLY
    assert forwarded[-1] == {
        "apply": True,
        "dry_run": False,
        "live_plan": False,
        "confirmed": True,
        "receipt_requested": True,
        "output_requested": True,
        "timeout": 120,
        "policy": GPU_OPERATOR_MODE_POLICY,
        "read_only": False,
    }
    lp_args = p.parse_args(["health-check", "--live-plan"])
    assert resolve_gpu_mode(lp_args) == ActionMode.LIVE_PLAN
    assert forwarded[-1]["live_plan"] is True
    assert forwarded[-1]["read_only"] is True
    assert forwarded[-1]["confirmed"] is False
    assert forwarded[-1]["receipt_requested"] is False
    assert forwarded[-1]["output_requested"] is False


def test_cli_workflow_prepare_records_output_status_exceptions_and_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover cli.py workflow(), _prepare(), _records(), _base_output(), _attach_state(), _final_status(), execute(), and main()."""
    from dataclasses import replace

    from lib.python.core.cli_api import APIError
    from lib.python.core.kubernetes.kubernetes import K8SAuth, K8SCallback
    from lib.python.core.kubernetes.nvidia_gpu import cli as gpu_cli
    from lib.python.core.kubernetes.nvidia_gpu.models import (
        GPU_OPERATOR_KIND,
        GPUNeed,
        PausePlan,
    )
    from lib.python.core.target import TargetError
    from lib.python.sys.status import (
        APPLIED,
        BLOCKED,
        DRY_RUN,
        NO_OP,
        PARTIAL,
        PASS,
        PLANNED,
    )

    # 1. workflow() selects health_check vs pause_operator chains and passes context.
    monkeypatch.setattr(K8SAuth, "read_config", lambda self: {})
    monkeypatch.setattr(K8SCallback, "is_configured", lambda self: True)
    sentinel_target: Any = object()
    hc_action = replace(_make_action("health-check"), target=sentinel_target)
    hc_exec = gpu_cli.workflow(hc_action)
    assert hc_exec.state is hc_action.state
    assert [type(cb) for cb in hc_exec.callbacks] == [K8SAuth, NvidiaHealthCheck]

    p_action = replace(_make_action("pause"), target=sentinel_target)
    p_exec = gpu_cli.workflow(p_action)
    assert p_exec.state is p_action.state
    assert [type(cb) for cb in p_exec.callbacks] == [
        K8SAuth,
        NvidiaHealthCheck,
        NvidiaPauseOperator,
    ]

    # 2. _prepare() errors, target/binding/revision forwarding, deadline, and action fields.
    cli = build_parser()
    missing_op = NvidiaGPUOperator(cli.parse_args([]))
    with pytest.raises(ValueError, match="^gpu_operator_operation_required$"):
        missing_op._prepare(ActionMode.READ)

    ro_apply = NvidiaGPUOperator(cli.parse_args(["health-check"]))
    with pytest.raises(ValueError, match="^health_check_is_read_only$"):
        ro_apply._prepare(ActionMode.APPLY)

    resolve_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    bind_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    k8s_target = Namespace(
        kubernetes=Namespace(context="ocp-ctx", server="https://api.example:6443"),
        tested_revision="rev-123",
        source_file=Path("/tmp/target.toml"),
        source_kind="file",
        skill={"name": "ci-skills"},
    )
    bound_target = Namespace(
        kubernetes=k8s_target.kubernetes,
        tested_revision="rev-bound",
        source_file=Path("/tmp/target.toml"),
        source_kind="file",
        skill={"name": "ci-skills"},
    )

    def _spy_resolve(*args: Any, **kwargs: Any) -> Any:
        resolve_calls.append((args, dict(kwargs)))
        return k8s_target

    def _spy_bind(*args: Any, **kwargs: Any) -> Any:
        bind_calls.append((args, dict(kwargs)))
        return bound_target

    monkeypatch.setattr(gpu_cli, "resolve_target", _spy_resolve)
    monkeypatch.setattr(gpu_cli, "bind_sources", _spy_bind)
    monkeypatch.setattr(gpu_cli.time, "monotonic", lambda: 1000.0)

    offline_args = cli.parse_args(
        [
            "pause",
            "--binding",
            "/tmp/b.toml",
            "--revision",
            "sha-1",
            "--namespace",
            "gpu-custom",
            "--node",
            "gpu-n1",
            "--scope",
            "mcp",
            "--nvidia-driver",
            "drv-1",
            "--mcp",
            "worker",
            "--timeout",
            "75",
            "--log-level",
            "debug",
            "--dry-run",
        ]
    )
    offline_args.target = "/tmp/t.toml"
    offline_op = NvidiaGPUOperator(offline_args)
    assert offline_op.state.args is offline_args
    assert offline_op.state.namespace == "gpu-custom"
    assert offline_op._prepare(ActionMode.OFFLINE) == ActionMode.OFFLINE
    assert resolve_calls[-1] == (
        ("/tmp/t.toml", "/tmp/b.toml"),
        {"dry_run": True, "required_surfaces": ("kubernetes",)},
    )
    assert bind_calls == []
    assert offline_op.state.deadline is None
    assert offline_op.target is k8s_target
    assert offline_args._resolved_mode == ActionMode.OFFLINE
    assert offline_op.action.args is offline_args
    assert offline_op.action.target is k8s_target
    assert offline_op.action.operation == "pause"
    assert offline_op.action.namespace == "gpu-custom"
    assert offline_op.action.node == "gpu-n1"
    assert offline_op.action.scope == "mcp"
    assert offline_op.action.nvidia_driver == "drv-1"
    assert offline_op.action.mcp == "worker"

    live_op = NvidiaGPUOperator(offline_args)
    assert live_op._prepare(ActionMode.LIVE_PLAN) == ActionMode.LIVE_PLAN
    assert resolve_calls[-1][1]["dry_run"] is False
    assert bind_calls == [((k8s_target,), {"revision": "sha-1"})]
    assert live_op.target is bound_target
    assert live_op.state.deadline is not None
    assert live_op.state.deadline.expires_at == 1075.0

    # 3. _records() filtering, callback name, and non-JSON TypeError.
    class _DummyCB:
        pass

    live_op.state.results = {
        _DummyCB(): {"ignored": True},
        NvidiaHealthCheck(live_op.action): {"verified": True, "k": 1},
        NvidiaPauseOperator(live_op.action): {"needs": []},
    }
    recs = live_op._records()
    assert recs == [
        {"callback": "NvidiaHealthCheck", "verified": True, "k": 1},
        {"callback": "NvidiaPauseOperator", "needs": []},
    ]
    live_op.state.results[_DummyCB()] = {"verified": True, "bad": object()}
    with pytest.raises(TypeError, match="^workflow_record_requires_json$"):
        live_op._records()
    live_op.state.results.clear()

    # 4. _base_output() with full target vs minimal target.
    live_op.state.mutated = True
    base_full = live_op._base_output()
    assert base_full["target"] == "ocp-ctx@https://api.example:6443"
    assert base_full["filters"] == {"namespace": "gpu-custom", "node": "gpu-n1"}
    assert base_full["operation"] == "pause"
    assert base_full["tested_revision"] == "rev-bound"
    assert base_full["target_file"] == "/tmp/target.toml"
    assert base_full["target_source"] == "file"
    assert base_full["mutated"] is True
    assert base_full["skill"] == {"name": "ci-skills"}
    assert base_full["skill"] is not bound_target.skill

    min_args = cli.parse_args(["health-check"])
    min_op = NvidiaGPUOperator(min_args)
    min_op.target = Namespace(
        kubernetes=None,
        tested_revision=None,
        source_file=None,
        source_kind=None,
        skill=None,
    )
    base_min = min_op._base_output()
    assert base_min["target"] == "kubernetes"
    assert base_min["filters"] == {"namespace": DEFAULT_GPU_NAMESPACE}
    assert base_min["tested_revision"] == ""
    assert base_min["target_file"] == ""
    assert base_min["target_source"] == ""
    assert base_min["mutated"] is False
    assert "skill" not in base_min

    # 5. _attach_state() covering access_proven truth table, health, pause_plan, needs.
    sample_plan = PausePlan(
        action="pause",
        scope=PAUSE_SCOPE_UPGRADE_SKIP,
        resource=NODES,
        name="gpu-n1",
        uid="u1",
        resource_version="1",
        selector={"node": "gpu-n1"},
        node_uids=("u1",),
        before={LABEL_UPGRADE_SKIP: None},
        after={LABEL_UPGRADE_SKIP: "true"},
        patch_kind="json_patch",
        patch_payload={"ops": []},
        no_op=False,
        server_dry_run_ok=True,
    )
    live_op.state.access_evidence = {"kubernetes": {"verified": True}}
    live_op.state.health = {"findings": []}
    live_op.state.pause_plan = sample_plan
    live_op.state.needs = [GPUNeed("n1", "ev1", "sup1")]
    out_att: dict[str, Any] = {}
    ret_att = live_op._attach_state(out_att)
    assert ret_att is out_att
    assert out_att["access"] == {"kubernetes": {"verified": True}}
    assert out_att["access_proven"] is True
    assert out_att["mutated"] is True
    assert out_att["health"] == {"findings": []}
    assert out_att["health"] is not live_op.state.health
    assert out_att["plan"] == pause_plan_evidence(sample_plan)
    assert out_att["plan_digest"] == plan_digest(pause_plan_evidence(sample_plan))
    assert out_att["confirmable"] is True
    assert out_att["needs"] == [{"need": "n1", "evidence": "ev1", "supply": "sup1"}]

    # access_proven=False when health is None, or access_evidence is empty, or failed=True.
    out_no_health: dict[str, Any] = {}
    live_op.state.health = None
    live_op.state.pause_plan = replace(sample_plan, no_op=True)
    live_op.state.needs = []
    live_op._attach_state(out_no_health)
    assert out_no_health["access_proven"] is False
    assert out_no_health["confirmable"] is False
    assert "health" not in out_no_health
    assert "needs" not in out_no_health

    out_no_access: dict[str, Any] = {}
    live_op.state.health = {"findings": []}
    live_op.state.access_evidence = {}
    live_op.state.pause_plan = None
    live_op._attach_state(out_no_access)
    assert out_no_access["access_proven"] is False
    assert "plan" not in out_no_access

    # 6. _final_status() all branches.
    live_op.state.needs = [GPUNeed("n1", "e1", "s1")]
    assert live_op._final_status(ActionMode.LIVE_PLAN) == BLOCKED
    live_op.state.needs = []
    live_op.state.pause_plan = replace(sample_plan, no_op=True)
    assert live_op._final_status(ActionMode.LIVE_PLAN) == NO_OP
    assert live_op._final_status(ActionMode.APPLY) == NO_OP
    live_op.state.pause_plan = replace(sample_plan, no_op=False)
    live_op.state.mutated = True
    assert live_op._final_status(ActionMode.APPLY) == APPLIED
    live_op.state.mutated = False
    assert live_op._final_status(ActionMode.APPLY) == NO_OP
    assert live_op._final_status(ActionMode.LIVE_PLAN) == PLANNED

    min_op.state.health = None
    assert min_op._final_status(ActionMode.READ) == PASS
    min_op.state.health = {}
    assert min_op._final_status(ActionMode.READ) == PASS
    min_op.state.health = {"findings": ["daemonset_unhealthy:ds1"]}
    assert min_op._final_status(ActionMode.READ) == PARTIAL

    # 7. execute(): argument error includes tested_revision, offline plan payload,
    #    KeyboardInterrupt/SystemExit before & after target, and APIError/TargetError/OSError/ValueError/TypeError.
    no_op_args = cli.parse_args(["--json"])
    assert NvidiaGPUOperator(no_op_args).execute() == 2
    assert (
        capsys.readouterr().err.splitlines()[-1]
        == "nvidia_gpu_operator.py: error: gpu_operator_operation_required"
    )

    no_rev_err = cli.parse_args(["pause", "--apply", "--dry-run", "--json"])
    assert NvidiaGPUOperator(no_rev_err).execute() == 2
    no_rev_doc = json.loads(capsys.readouterr().out)
    assert no_rev_doc["tested_revision"] == ""
    assert no_rev_doc["errors"][0]["reason"] != "None"
    assert "apply" in no_rev_doc["errors"][0]["reason"]

    rev_err_args = cli.parse_args(
        ["pause", "--apply", "--dry-run", "--revision", "rev-arg", "--json"]
    )
    assert NvidiaGPUOperator(rev_err_args).execute() == 2
    rev_err_doc = json.loads(capsys.readouterr().out)
    assert rev_err_doc["errors"] == [
        {"source": "arguments", "reason": no_rev_doc["errors"][0]["reason"]}
    ]
    assert rev_err_doc["tested_revision"] == "rev-arg"
    assert rev_err_doc["kind"] == GPU_OPERATOR_KIND

    # Live APPLY execute() passes real ActionMode.APPLY into _final_status(mode).
    class _ApplyRunner:
        def __init__(self, action: GPUOperatorAction) -> None:
            self._action = action

        def run(self) -> None:
            self._action.state.access_evidence = {"kubernetes": {"verified": True}}
            self._action.state.health = {"findings": []}
            self._action.state.mutated = True

    monkeypatch.setattr(gpu_cli, "workflow", lambda act: _ApplyRunner(act))
    apply_exec_args = cli.parse_args(
        ["pause", "--apply", "--confirm-plan", "a" * 64, "--json"]
    )
    assert NvidiaGPUOperator(apply_exec_args).execute() == 2
    apply_exec_doc = json.loads(capsys.readouterr().out)
    assert apply_exec_doc["status"] == APPLIED

    dry_pause_args = cli.parse_args(
        [
            "pause",
            "--dry-run",
            "--namespace",
            "gpu-custom",
            "--node",
            "gpu-n1",
            "--scope",
            "driver",
            "--json",
        ]
    )
    assert NvidiaGPUOperator(dry_pause_args).execute() == 0
    dry_pause_doc = json.loads(capsys.readouterr().out)
    assert dry_pause_doc["status"] == DRY_RUN
    assert dry_pause_doc["plan"] == {
        "operation": "pause",
        "namespace": "gpu-custom",
        "node": "gpu-n1",
        "scope": "driver",
    }
    assert dry_pause_doc["confirmable"] is False
    assert dry_pause_doc["access"] == {}
    assert dry_pause_doc["access_proven"] is False
    assert dry_pause_doc["records"] == []
    assert dry_pause_doc["errors"] == []
    assert dry_pause_doc["summary"] == {"record_count": 0, "error_count": 0}

    # Pre-target KeyboardInterrupt & TargetError fallback to bare report.
    monkeypatch.setattr(
        gpu_cli,
        "resolve_target",
        lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()),
    )
    assert NvidiaGPUOperator(cli.parse_args(["health-check", "--json"])).execute() == 2
    ki_pre = json.loads(capsys.readouterr().out)
    assert ki_pre["status"] == BLOCKED
    assert ki_pre["target"] == "kubernetes"
    assert ki_pre["filters"] == {}
    assert ki_pre["operation"] == "health-check"
    assert ki_pre["errors"] == [{"source": GPU_OPERATOR_KIND, "reason": "interrupted"}]
    assert ki_pre["summary"] == {"record_count": 0, "error_count": 1}

    monkeypatch.setattr(
        gpu_cli,
        "resolve_target",
        lambda *a, **k: (_ for _ in ()).throw(TargetError("bad-target")),
    )
    assert NvidiaGPUOperator(cli.parse_args(["health-check", "--json"])).execute() == 2
    te_pre = json.loads(capsys.readouterr().out)
    assert te_pre["status"] == BLOCKED
    assert te_pre["target"] == "kubernetes"
    assert te_pre["filters"] == {}
    assert te_pre["operation"] == "health-check"
    assert te_pre["errors"] == [{"source": GPU_OPERATOR_KIND, "reason": "bad-target"}]

    # Post-target SystemExit, APIError, OSError, ValueError -> use _base_output() & record counts.
    monkeypatch.setattr(gpu_cli, "resolve_target", _spy_resolve)

    class _RaiseRunner:
        def __init__(self, action: GPUOperatorAction, exc: BaseException) -> None:
            self._action = action
            self._exc = exc

        def run(self) -> None:
            self._action.state.access_evidence = {"kubernetes": {"verified": True}}
            self._action.state.health = {"findings": []}
            self._action.state.results[NvidiaHealthCheck(self._action)] = {
                "verified": True
            }
            raise self._exc

    for exc_obj, expected_reason in (
        (SystemExit(1), "interrupted"),
        (APIError("api-down"), "api-down"),
        (OSError("os-fail"), "os-fail"),
        (ValueError("val-fail"), "val-fail"),
    ):
        monkeypatch.setattr(
            gpu_cli,
            "workflow",
            lambda act, e=exc_obj: _RaiseRunner(act, e),
        )
        assert (
            NvidiaGPUOperator(cli.parse_args(["health-check", "--json"])).execute() == 2
        )
        err_doc = json.loads(capsys.readouterr().out)
        assert err_doc["status"] == BLOCKED
        assert err_doc["target"] == "ocp-ctx@https://api.example:6443"
        assert err_doc["access_proven"] is False
        assert err_doc["errors"] == [
            {"source": GPU_OPERATOR_KIND, "reason": expected_reason}
        ]
        assert err_doc["summary"] == {"record_count": 1, "error_count": 1}
        assert len(err_doc["records"]) == 1

    # 8. main(): --describe and normal execution.
    assert gpu_cli.main(["--describe", "--json"]) == 0
    desc_doc = json.loads(capsys.readouterr().out)
    assert desc_doc["command"] == "nvidia_gpu_operator.py"
    assert gpu_cli.main(["health-check", "--dry-run", "--json"]) == 0
    main_doc = json.loads(capsys.readouterr().out)
    assert main_doc["status"] == DRY_RUN


def test_preflight_helpers_and_all_plan_apply_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover every helper, guard, error branch, and read-back path in preflight.py."""
    from dataclasses import replace

    from lib.python.core.kubernetes.nvidia_gpu import preflight as gpu_preflight
    from lib.python.core.kubernetes.nvidia_gpu.models import (
        NEED_SCOPE_REQUIRED,
        NEED_TARGET_MISSING,
        PAUSE_SCOPES,
        GPUNeed,
        PausePlan,
    )
    from lib.python.core.kubernetes.nvidia_gpu.preflight import (
        DRY_RUN_FAILED,
        PATCH_KIND_JSON,
        PATCH_KIND_LABEL,
        _affected_node_uids,
        _dry_run_json_patch,
        _escape_json_pointer,
        _extract_observed,
        _get_object,
        _guard_ops,
        _label_patch_ops,
    )

    # 1. _escape_json_pointer & _guard_ops & _label_patch_ops
    assert _escape_json_pointer("a~b/c~1/d") == "a~0b~1c~01~1d"
    assert _guard_ops("u-1", "42") == [
        {"op": "test", "path": "/metadata/uid", "value": "u-1"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "42"},
    ]
    assert _label_patch_ops(False, LABEL_UPGRADE_SKIP, "true", "u-1", "42") == [
        {"op": "test", "path": "/metadata/uid", "value": "u-1"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "42"},
        {
            "op": "add",
            "path": "/metadata/labels",
            "value": {LABEL_UPGRADE_SKIP: "true"},
        },
    ]

    # 2. _affected_node_uids: gpu_only True vs False, missing uid
    svc = FakeK8SService()
    _seed_standard_cluster(svc)
    svc.seed(
        NODES,
        {
            "metadata": {
                "name": "cpu-worker-1",
                "uid": "cpu-uid-1",
                "labels": {"pool": "stock"},
            },
            "status": {"allocatable": {}},
        },
    )
    svc.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-nouid-1",
                "labels": {LABEL_PCI_NVIDIA: "true", "pool": "nouid"},
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )
    assert _affected_node_uids(svc, {"pool": "stock"}, gpu_only=True) == ("node-uid-1",)
    assert _affected_node_uids(svc, {"pool": "stock"}, gpu_only=False) == (
        "cpu-uid-1",
        "node-uid-1",
    )
    assert _affected_node_uids(svc, {"pool": "nouid"}, gpu_only=True) == ("",)

    # 3. _get_object & _dry_run_json_patch exact argv & edge responses
    class _SpyCmdService:
        def __init__(self, result: FakeResult) -> None:
            self.result = result
            self.calls: list[tuple[str, ...]] = []

        def command(self, *args: str, **_: Any) -> FakeResult:
            self.calls.append(args)
            return self.result

    ok_svc = _SpyCmdService(FakeResult(0, stdout='{"metadata": {"name": "n1"}}'))
    assert _get_object(ok_svc, NODES, "n1") == {"metadata": {"name": "n1"}}
    assert ok_svc.calls == [("get", NODES, "n1", "-o", "json")]

    for nf_res in (
        FakeResult(1, stdout="Resource NOT FOUND", stderr=""),
        FakeResult(1, stdout="", stderr="Error from server (NotFound): missing"),
        FakeResult(1, stdout="", stderr="HTTP 404"),
    ):
        assert _get_object(_SpyCmdService(nf_res), NODES, "n1") is None

    with pytest.raises(KubernetesError, match=f"^k8s_get_failed:{NODES}/n1$"):
        _get_object(_SpyCmdService(FakeResult(1, stderr="Forbidden")), NODES, "n1")

    assert (
        _get_object(_SpyCmdService(FakeResult(0, stdout="   \n")), NODES, "n1") is None
    )
    assert (
        _get_object(_SpyCmdService(FakeResult(0, stdout="[1, 2]")), NODES, "n1") is None
    )
    with pytest.raises(KubernetesError, match=f"^k8s_get_parse_failed:{NODES}/n1$"):
        _get_object(_SpyCmdService(FakeResult(0, stdout="{bad")), NODES, "n1")

    dr_ok = _SpyCmdService(FakeResult(0, stdout="{}"))
    assert _dry_run_json_patch(dr_ok, NODES, "n1", [{"z": 1, "a": 2}]) is True
    assert dr_ok.calls == [
        (
            "patch",
            NODES,
            "n1",
            "--type=json",
            "--patch",
            '[{"a": 2, "z": 1}]',
            "--dry-run=server",
            "-o",
            "json",
        )
    ]
    with pytest.raises(KubernetesError, match=f"^{DRY_RUN_FAILED}:{NODES}/n1$"):
        _dry_run_json_patch(
            _SpyCmdService(FakeResult(1, stderr="denied")), NODES, "n1", []
        )

    # 4. build_pause_plan invalid scope exact GPUNeed
    bad_scope_plan, bad_scope_needs = build_pause_plan(
        _make_action("pause", scope="invalid"), svc
    )
    assert bad_scope_plan is None
    assert bad_scope_needs == [
        GPUNeed(
            need=NEED_SCOPE_REQUIRED,
            evidence="pause scope 'invalid' is missing or unsupported",
            supply=f"pass --scope with one of: {', '.join(PAUSE_SCOPES)}",
        )
    ]

    # 5. _node_label_plan exact needs, bare node without labels/uid/rv, no_op & dry_run_reject
    _, node_req_needs = build_pause_plan(
        _make_action("pause", node="*", scope=PAUSE_SCOPE_UPGRADE_SKIP), svc
    )
    assert node_req_needs == [
        GPUNeed(
            need=NEED_NODE_REQUIRED,
            evidence="pause scope 'upgrade-skip' requires one explicit --node name",
            supply="pass --node <node-name> to target one GPU node explicitly",
        )
    ]
    _, missing_node_needs = build_pause_plan(
        _make_action("pause", node="ghost-node", scope=PAUSE_SCOPE_UPGRADE_SKIP), svc
    )
    assert missing_node_needs == [
        GPUNeed(
            need=NEED_TARGET_MISSING,
            evidence="node 'ghost-node' was not found on the selected cluster",
            supply="pass --node with an existing GPU node name",
        )
    ]

    class _AcceptDryRunService(FakeK8SService):
        def _handle_patch(self, args: tuple[str, ...]) -> FakeResult:
            if (
                "--dry-run=server" in args
                and f"{args[1]}/{args[2]}" not in self.dry_run_reject
            ):
                return FakeResult(0, stdout="{}")
            return super()._handle_patch(args)

    bare_svc = _AcceptDryRunService()
    bare_svc.resources[NODES]["bare-node"] = {
        "metadata": {"name": "bare-node", "labels": "not-a-dict"}
    }
    bare_plan, bare_needs = build_pause_plan(
        _make_action("pause", node="bare-node", scope=PAUSE_SCOPE_UPGRADE_SKIP),
        bare_svc,
    )
    assert bare_needs == []
    assert bare_plan is not None
    assert bare_plan.action == "pause"
    assert bare_plan.uid == ""
    assert bare_plan.resource_version == ""
    assert bare_plan.selector == {"node": "bare-node"}
    assert bare_plan.before == {LABEL_UPGRADE_SKIP: None}
    assert bare_plan.after == {LABEL_UPGRADE_SKIP: "true"}
    assert bare_plan.patch_kind == PATCH_KIND_LABEL
    assert bare_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": "/metadata/labels",
        "value": {LABEL_UPGRADE_SKIP: "true"},
    }
    assert bare_plan.no_op is False
    assert bare_plan.server_dry_run_ok is True

    # Existing labels dict on gpu-worker-1 uses per-key label path (not replacing /metadata/labels).
    existing_lbl_plan, _ = build_pause_plan(
        _make_action("pause", node="gpu-worker-1", scope=PAUSE_SCOPE_UPGRADE_SKIP), svc
    )
    assert existing_lbl_plan is not None
    assert existing_lbl_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": f"/metadata/labels/{_escape_json_pointer(LABEL_UPGRADE_SKIP)}",
        "value": "true",
    }

    # no_op skips dry-run, whereas non-no_op fails when dry_run_reject is set.
    svc.dry_run_reject.add(f"{NODES}/gpu-edge-1")
    noop_node_plan, _ = build_pause_plan(
        _make_action("pause", node="gpu-edge-1", scope=PAUSE_SCOPE_UPGRADE_SKIP), svc
    )
    assert noop_node_plan is not None
    assert noop_node_plan.no_op is True
    assert noop_node_plan.server_dry_run_ok is True
    with pytest.raises(KubernetesError, match=f"^{DRY_RUN_FAILED}:{NODES}/gpu-edge-1$"):
        build_pause_plan(
            _make_action("resume", node="gpu-edge-1", scope=PAUSE_SCOPE_UPGRADE_SKIP),
            svc,
        )
    svc.dry_run_reject.clear()

    # 6. _auto_upgrade_plan: named NVIDIADriver missing, resume, non-dict fields, replace vs add, no_op & dry_run_reject
    _, missing_cr_needs = build_pause_plan(
        _make_action(
            "pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="missing-cr"
        ),
        svc,
    )
    assert missing_cr_needs == [
        GPUNeed(
            need=NEED_TARGET_MISSING,
            evidence="NVIDIADriver 'missing-cr' was not found",
            supply="pass --nvidia-driver with an existing NVIDIADriver CR name",
        )
    ]

    # Resume on pool-stock (currently autoUpgrade=True -> no_op=True even with dry_run_reject)
    svc.dry_run_reject.add(f"{NVIDIA_DRIVERS}/pool-stock")
    res_stock, _ = build_pause_plan(
        _make_action(
            "resume", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="pool-stock"
        ),
        svc,
    )
    assert res_stock is not None
    assert res_stock.action == "resume"
    assert res_stock.scope == PAUSE_SCOPE_AUTO_UPGRADE
    assert res_stock.resource_version == "1"
    assert res_stock.patch_kind == PATCH_KIND_JSON
    assert res_stock.no_op is True
    assert res_stock.server_dry_run_ok is True
    assert res_stock.after == {"autoUpgrade": True}
    assert res_stock.node_uids == ("node-uid-1",)
    assert res_stock.patch_payload["ops"][2] == {
        "op": "replace",
        "path": "/spec/upgradePolicy/autoUpgrade",
        "value": True,
    }
    with pytest.raises(
        KubernetesError, match=f"^{DRY_RUN_FAILED}:{NVIDIA_DRIVERS}/pool-stock$"
    ):
        build_pause_plan(
            _make_action(
                "pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="pool-stock"
            ),
            svc,
        )
    svc.dry_run_reject.clear()

    # NVIDIADriver with upgradePolicy={} (add autoUpgrade) and with missing/non-dict upgradePolicy & nodeSelector & metadata fields
    drv_svc = _AcceptDryRunService()
    drv_svc.seed(
        NODES,
        {
            "metadata": {
                "name": "g1",
                "uid": "g-uid-1",
                "labels": {LABEL_PCI_NVIDIA: "true"},
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )
    drv_svc.seed(
        NODES,
        {
            "metadata": {"name": "c1", "uid": "c-uid-1", "labels": {}},
            "status": {"allocatable": {}},
        },
    )
    drv_svc.resources[NVIDIA_DRIVERS]["empty-up"] = {
        "metadata": {"name": "empty-up", "uid": "u-empty", "resourceVersion": "3"},
        "spec": {"nodeSelector": "bad", "upgradePolicy": {}},
    }
    empty_up_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="empty-up"),
        drv_svc,
    )
    assert empty_up_plan is not None
    assert empty_up_plan.selector == {}
    assert empty_up_plan.node_uids == ("g-uid-1",)
    assert empty_up_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": "/spec/upgradePolicy/autoUpgrade",
        "value": False,
    }

    drv_svc.resources[NVIDIA_DRIVERS]["no-up"] = {
        "metadata": {},
        "spec": {"upgradePolicy": "bad"},
    }
    no_up_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE, nvidia_driver="no-up"),
        drv_svc,
    )
    assert no_up_plan is not None
    assert no_up_plan.name == ""
    assert no_up_plan.uid == ""
    assert no_up_plan.resource_version == ""
    assert no_up_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": "/spec/upgradePolicy",
        "value": {"autoUpgrade": False},
    }

    # 7. _auto_upgrade_plan ClusterPolicy branch: absent, useNvidiaDriverCRD=True, non-dict driver, empty upgradePolicy, replace + apply
    cp_svc = _AcceptDryRunService()
    cp_svc.seed(
        NODES,
        {
            "metadata": {
                "name": "g1",
                "uid": "g-uid-1",
                "labels": {LABEL_PCI_NVIDIA: "true"},
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )
    _, no_cp_needs = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE), cp_svc
    )
    assert no_cp_needs == [
        GPUNeed(
            need=NEED_TARGET_MISSING,
            evidence="no ClusterPolicy exists on the selected cluster",
            supply="create ClusterPolicy first or pass --nvidia-driver <name>",
        )
    ]

    _, crd_req_needs = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE), svc
    )
    assert crd_req_needs == [
        GPUNeed(
            need=NEED_DRIVER_CR_REQUIRED,
            evidence="ClusterPolicy sets spec.driver.useNvidiaDriverCRD=true",
            supply="pass --nvidia-driver <name> to target the governing NVIDIADriver CR",
        )
    ]

    # ClusterPolicy with non-dict driver and missing metadata.name
    cp_svc.resources[CLUSTER_POLICIES]["unnamed"] = {
        "metadata": {},
        "spec": {"driver": "bad"},
    }
    # Give _get_object lookup by empty name
    cp_svc.resources[CLUSTER_POLICIES][""] = cp_svc.resources[CLUSTER_POLICIES][
        "unnamed"
    ]
    cp_bare_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE), cp_svc
    )
    assert cp_bare_plan is not None
    assert cp_bare_plan.resource == CLUSTER_POLICIES
    assert cp_bare_plan.selector == {"cluster_policy": ""}
    assert cp_bare_plan.node_uids == ("g-uid-1",)
    assert cp_bare_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": "/spec/driver/upgradePolicy",
        "value": {"autoUpgrade": False},
    }

    # ClusterPolicy with upgradePolicy={} (add) vs {"autoUpgrade": True} (replace) + apply_pause_plan read-back
    cp_svc.resources[CLUSTER_POLICIES].clear()
    cp_svc.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "gpu-cp", "uid": "cp-u1", "resourceVersion": "5"},
            "spec": {"driver": {"upgradePolicy": {}}},
        },
    )
    cp_add_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE), cp_svc
    )
    assert cp_add_plan is not None
    assert cp_add_plan.selector == {"cluster_policy": "gpu-cp"}
    assert cp_add_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": "/spec/driver/upgradePolicy/autoUpgrade",
        "value": False,
    }
    cp_svc.resources[CLUSTER_POLICIES]["gpu-cp"]["spec"]["driver"]["upgradePolicy"] = {
        "autoUpgrade": True
    }
    cp_rep_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_AUTO_UPGRADE), cp_svc
    )
    assert cp_rep_plan is not None
    assert cp_rep_plan.patch_payload["ops"][2] == {
        "op": "replace",
        "path": "/spec/driver/upgradePolicy/autoUpgrade",
        "value": False,
    }
    cp_applied = apply_pause_plan(cp_rep_plan, cp_svc)
    assert cp_applied == {
        "action": "APPLIED",
        "mutated": True,
        "resource": CLUSTER_POLICIES,
        "name": "gpu-cp",
        "uid": "cp-u1",
        "observed": {"autoUpgrade": False},
        "verified": True,
    }

    # 8. _mcp_pause_plan exact needs, selector, non-GPU node inclusion, add vs replace, no_op & dry_run_reject
    _, mcp_req_needs = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_MCP), svc
    )
    assert mcp_req_needs == [
        GPUNeed(
            need=NEED_MCP_REQUIRED,
            evidence="pause scope 'mcp' requires an explicit --mcp pool name",
            supply="pass --mcp <pool-name>, for example --mcp worker",
        )
    ]
    _, mcp_miss_needs = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_MCP, mcp="ghost"), svc
    )
    assert mcp_miss_needs == [
        GPUNeed(
            need=NEED_TARGET_MISSING,
            evidence="MachineConfigPool 'ghost' was not found",
            supply="pass --mcp with an existing OpenShift MachineConfigPool name",
        )
    ]
    svc.resources[MACHINE_CONFIG_POOLS]["worker"]["status"]["conditions"][2][
        "status"
    ] = "True"
    _, mcp_deg_needs = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_MCP, mcp="worker"), svc
    )
    assert mcp_deg_needs == [
        GPUNeed(
            need=NEED_MCP_DEGRADED,
            evidence="MachineConfigPool 'worker' reports Degraded=True",
            supply="resolve the degraded MachineConfigPool before pausing or resuming it",
        )
    ]
    svc.resources[MACHINE_CONFIG_POOLS]["worker"]["status"]["conditions"][2][
        "status"
    ] = "False"

    mcp_svc = _AcceptDryRunService()
    _seed_standard_cluster(mcp_svc)
    mcp_svc.seed(
        NODES,
        {
            "metadata": {
                "name": "cpu-worker-1",
                "uid": "cpu-uid-1",
                "labels": {"pool": "stock"},
            },
            "status": {"allocatable": {}},
        },
    )
    mcp_svc.resources[MACHINE_CONFIG_POOLS]["custom-pool"] = {
        "metadata": {"name": "custom-pool"},
        "spec": {"nodeSelector": {"pool": "stock"}},
        "status": {"conditions": []},
    }
    affected_calls: list[dict[str, Any]] = []
    real_affected = gpu_preflight._affected_node_uids

    def _spy_affected(*args: Any, **kwargs: Any) -> tuple[str, ...]:
        affected_calls.append(dict(kwargs))
        return real_affected(*args, **kwargs)

    monkeypatch.setattr(gpu_preflight, "_affected_node_uids", _spy_affected)
    mcp_add_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_MCP, mcp="custom-pool"), mcp_svc
    )
    assert affected_calls[-1]["gpu_only"] is False
    assert mcp_add_plan is not None
    assert mcp_add_plan.action == "pause"
    assert mcp_add_plan.uid == ""
    assert mcp_add_plan.resource_version == ""
    assert mcp_add_plan.selector == {"pool": "stock"}
    assert mcp_add_plan.node_uids == ("cpu-uid-1", "node-uid-1")
    assert mcp_add_plan.before == {"paused": False}
    assert mcp_add_plan.after == {"paused": True}
    assert mcp_add_plan.patch_kind == PATCH_KIND_JSON
    assert mcp_add_plan.no_op is False
    assert mcp_add_plan.server_dry_run_ok is True
    assert mcp_add_plan.patch_payload["ops"][2] == {
        "op": "add",
        "path": "/spec/paused",
        "value": True,
    }

    mcp_svc.resources[MACHINE_CONFIG_POOLS]["custom-pool"]["spec"]["paused"] = True
    mcp_svc.dry_run_reject.add(f"{MACHINE_CONFIG_POOLS}/custom-pool")
    mcp_noop_plan, _ = build_pause_plan(
        _make_action("pause", scope=PAUSE_SCOPE_MCP, mcp="custom-pool"), mcp_svc
    )
    assert mcp_noop_plan is not None
    assert mcp_noop_plan.before == {"paused": True}
    assert mcp_noop_plan.no_op is True
    assert mcp_noop_plan.server_dry_run_ok is True
    assert mcp_noop_plan.patch_payload["ops"][2] == {
        "op": "replace",
        "path": "/spec/paused",
        "value": True,
    }
    with pytest.raises(
        KubernetesError, match=f"^{DRY_RUN_FAILED}:{MACHINE_CONFIG_POOLS}/custom-pool$"
    ):
        build_pause_plan(
            _make_action("resume", scope=PAUSE_SCOPE_MCP, mcp="custom-pool"), mcp_svc
        )
    mcp_svc.dry_run_reject.clear()

    # 9. pause_plan_evidence exact dict
    assert pause_plan_evidence(mcp_add_plan) == {
        "action": "pause",
        "scope": PAUSE_SCOPE_MCP,
        "resource": MACHINE_CONFIG_POOLS,
        "name": "custom-pool",
        "uid": "",
        "selector": {"pool": "stock"},
        "node_uids": ["cpu-uid-1", "node-uid-1"],
        "before": {"paused": False},
        "after": {"paused": True},
        "no_op": False,
    }

    # 10. apply_pause_plan: NO_OP exact dict, exact argv + sort_keys, patch errors, readback missing/uid-mismatch/mismatch
    assert apply_pause_plan(mcp_noop_plan, svc) == {
        "action": "NO_OP",
        "mutated": False,
        "resource": MACHINE_CONFIG_POOLS,
        "name": "custom-pool",
        "uid": "",
        "observed": {"paused": True},
        "verified": True,
    }

    class _ApplySpyService:
        def __init__(self, responses: list[FakeResult]) -> None:
            self.responses = list(responses)
            self.calls: list[tuple[str, ...]] = []

        def command(self, *args: str, **_: Any) -> FakeResult:
            self.calls.append(args)
            return self.responses.pop(0)

    sample_apply_plan = PausePlan(
        action="pause",
        scope=PAUSE_SCOPE_MCP,
        resource=MACHINE_CONFIG_POOLS,
        name="p1",
        uid="u1",
        resource_version="1",
        selector={},
        node_uids=(),
        before={"paused": False},
        after={"paused": True},
        patch_kind=PATCH_KIND_JSON,
        patch_payload={"ops": [{"z": 1, "a": 2}]},
        no_op=False,
        server_dry_run_ok=True,
    )
    ok_apply_spy = _ApplySpyService(
        [
            FakeResult(0, stdout="{}"),
            FakeResult(
                0,
                stdout=json.dumps(
                    {"metadata": {"uid": "u1"}, "spec": {"paused": True}}
                ),
            ),
        ]
    )
    assert apply_pause_plan(sample_apply_plan, ok_apply_spy) == {
        "action": "APPLIED",
        "mutated": True,
        "resource": MACHINE_CONFIG_POOLS,
        "name": "p1",
        "uid": "u1",
        "observed": {"paused": True},
        "verified": True,
    }
    assert ok_apply_spy.calls[0] == (
        "patch",
        MACHINE_CONFIG_POOLS,
        "p1",
        "--type=json",
        "--patch",
        '[{"a": 2, "z": 1}]',
        "-o",
        "json",
    )

    # Precondition vs generic patch failure
    for err_text, expected_prefix in (
        ("jsonpatch test failed", "k8s_precondition_failed"),
        ("test error only", "k8s_patch_failed"),
        ("write fail only", "k8s_patch_failed"),
        ("forbidden", "k8s_patch_failed"),
    ):
        with pytest.raises(PauseApplyError) as pe:
            apply_pause_plan(
                sample_apply_plan, _ApplySpyService([FakeResult(1, stderr=err_text)])
            )
        assert str(pe.value) == f"{expected_prefix}:{MACHINE_CONFIG_POOLS}/p1"
        assert pe.value.mutated is False

    # Readback missing
    with pytest.raises(PauseApplyError) as rb_miss:
        apply_pause_plan(
            sample_apply_plan,
            _ApplySpyService([FakeResult(0, stdout="{}"), FakeResult(1, stderr="404")]),
        )
    assert str(rb_miss.value) == f"k8s_readback_missing:{MACHINE_CONFIG_POOLS}/p1"
    assert rb_miss.value.mutated is True

    # Readback UID mismatch (and empty uid default "")
    with pytest.raises(PauseApplyError) as rb_uid:
        apply_pause_plan(
            sample_apply_plan,
            _ApplySpyService(
                [
                    FakeResult(0, stdout="{}"),
                    FakeResult(
                        0, stdout=json.dumps({"metadata": {"uid": "other"}, "spec": {}})
                    ),
                ]
            ),
        )
    assert str(rb_uid.value) == f"k8s_readback_uid_mismatch:{MACHINE_CONFIG_POOLS}/p1"
    assert rb_uid.value.mutated is True

    empty_uid_plan = replace(sample_apply_plan, uid="")
    empty_uid_res = apply_pause_plan(
        empty_uid_plan,
        _ApplySpyService(
            [
                FakeResult(0, stdout="{}"),
                FakeResult(
                    0, stdout=json.dumps({"metadata": {}, "spec": {"paused": True}})
                ),
            ]
        ),
    )
    assert empty_uid_res["uid"] == ""

    # Readback value mismatch
    with pytest.raises(PauseApplyError) as rb_val:
        apply_pause_plan(
            sample_apply_plan,
            _ApplySpyService(
                [
                    FakeResult(0, stdout="{}"),
                    FakeResult(
                        0,
                        stdout=json.dumps(
                            {"metadata": {"uid": "u1"}, "spec": {"paused": False}}
                        ),
                    ),
                ]
            ),
        )
    assert str(rb_val.value) == f"k8s_readback_mismatch:{MACHINE_CONFIG_POOLS}/p1"
    assert rb_val.value.mutated is True

    # 11. _extract_observed edge shapes across label, mcp, NVIDIADriver, and ClusterPolicy
    assert _extract_observed(bare_plan, {"metadata": {"labels": "bad"}}) == {
        LABEL_UPGRADE_SKIP: None
    }
    assert _extract_observed(sample_apply_plan, {"spec": {}}) == {"paused": False}
    assert _extract_observed(no_up_plan, {"spec": {"upgradePolicy": "bad"}}) == {
        "autoUpgrade": None
    }
    assert _extract_observed(cp_rep_plan, {"spec": {"driver": "bad"}}) == {
        "autoUpgrade": None
    }
    assert _extract_observed(
        cp_rep_plan, {"spec": {"driver": {"upgradePolicy": "bad"}}}
    ) == {"autoUpgrade": None}
    assert _extract_observed(
        cp_rep_plan, {"spec": {"driver": {"upgradePolicy": {"autoUpgrade": True}}}}
    ) == {"autoUpgrade": True}


def test_discovery_parsers_and_snapshot_complete_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover every parser, edge branch, finding, and snapshot field in discovery.py."""
    from lib.python.core.cli_api import RequestDeadline
    from lib.python.core.kubernetes.nvidia_gpu import discovery as gpu_discovery
    from lib.python.core.kubernetes.nvidia_gpu.models import (
        ALLOCATION_NONE,
        LABEL_MIG_CONFIG,
        DaemonSetHealth,
        DriverPoolInfo,
        GPUNeed,
        MachineConfigPoolInfo,
        PodHealth,
    )

    # 1. _optional_get isolated "not found" vs "notfound", _optional_list, _optional_names, _list_items
    class _SpyDiscService:
        def __init__(
            self,
            *,
            cmd_result: FakeResult | None = None,
            json_result: Any = None,
        ) -> None:
            self.cmd_result = cmd_result or FakeResult(0, stdout="{}")
            self.json_result = json_result
            self.cmd_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
            self.json_calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

        def command(self, *args: str, **kwargs: Any) -> FakeResult:
            self.cmd_calls.append((args, dict(kwargs)))
            return self.cmd_result

        def json(self, *args: str, **kwargs: Any) -> Any:
            self.json_calls.append((args, dict(kwargs)))
            return self.json_result

    deadline = RequestDeadline(expires_at=500.0, monotonic=lambda: 410.0)
    assert (
        gpu_discovery._optional_get(
            _SpyDiscService(cmd_result=FakeResult(1, stderr="resource not found")),
            PODS,
            "json",
        )
        is None
    )
    assert (
        gpu_discovery._optional_get(
            _SpyDiscService(cmd_result=FakeResult(1, stderr="Error (NotFound)")),
            PODS,
            "json",
        )
        is None
    )

    opt_list_svc = _SpyDiscService(
        cmd_result=FakeResult(0, stdout='{"items": [{"a": 1}, "ignore"]}')
    )
    assert gpu_discovery._optional_list(
        opt_list_svc, PODS, namespace="ns-1", deadline=deadline
    ) == [{"a": 1}]
    assert opt_list_svc.cmd_calls == [
        (("get", PODS, "-n", "ns-1", "-o", "json"), {"timeout": 90.0})
    ]
    assert (
        gpu_discovery._optional_list(
            _SpyDiscService(cmd_result=FakeResult(0, stdout="   \n")), PODS
        )
        == []
    )
    assert (
        gpu_discovery._optional_list(
            _SpyDiscService(cmd_result=FakeResult(0, stdout="[1, 2]")), PODS
        )
        == []
    )
    assert (
        gpu_discovery._optional_list(
            _SpyDiscService(cmd_result=FakeResult(0, stdout="{}")), PODS
        )
        == []
    )

    # _optional_names uses partition("/") (first slash), not rpartition("/")
    names_svc = _SpyDiscService(
        cmd_result=FakeResult(0, stdout="group/kind/my-mc\nplain-mc\n")
    )
    assert gpu_discovery._optional_names(names_svc, MACHINE_CONFIGS) == [
        "kind/my-mc",
        "plain-mc",
    ]

    # _list_items with & without namespace/deadline, plus non-dict & missing items
    li_ns = _SpyDiscService(json_result={"items": [{"k": 1}, "bad"]})
    assert gpu_discovery._list_items(
        li_ns, PODS, namespace="ns-2", deadline=deadline
    ) == [{"k": 1}]
    assert li_ns.json_calls == [
        (("get", PODS, "-n", "ns-2", "-o", "json"), {"timeout": 90.0})
    ]
    li_plain = _SpyDiscService(json_result={"items": [{"k": 2}]})
    assert gpu_discovery._list_items(li_plain, NODES) == [{"k": 2}]
    assert li_plain.json_calls == [(("get", NODES, "-o", "json"), {})]
    assert gpu_discovery._list_items(_SpyDiscService(json_result=[1, 2]), NODES) == []
    assert gpu_discovery._list_items(_SpyDiscService(json_result={}), NODES) == []

    # 2. _is_non_standard_driver
    assert gpu_discovery._is_non_standard_driver(None, True) is True
    assert gpu_discovery._is_non_standard_driver(None, False) is False
    assert gpu_discovery._is_non_standard_driver("nvcr.io/nvidia/", False) is False
    assert gpu_discovery._is_non_standard_driver("nvcr.io/nvidiaX", False) is True
    assert gpu_discovery._is_non_standard_driver("/nvcr.io/nvidia", False) is True
    assert gpu_discovery._is_non_standard_driver("quay.io/custom", False) is True
    assert gpu_discovery._is_non_standard_driver("nvcr.io/nvidia", None) is False

    # 3. _parse_driver_pool full, stock+precompiled, custom+non-precompiled, and bare {}
    full_pool = gpu_discovery._parse_driver_pool(
        {
            "metadata": {"name": "p1", "uid": "u1"},
            "spec": {
                "version": "580.1",
                "repository": "nvcr.io/nvidia",
                "image": "driver",
                "kernelModuleType": "open",
                "usePrecompiled": False,
                "nodeSelector": {"tier": "gpu"},
            },
            "status": {"state": "ready"},
        }
    )
    assert full_pool == DriverPoolInfo(
        name="p1",
        uid="u1",
        version="580.1",
        repository="nvcr.io/nvidia",
        image="driver",
        kernel_module_type="open",
        use_precompiled=False,
        node_selector={"tier": "gpu"},
        state="ready",
        non_standard_driver=False,
    )
    assert (
        gpu_discovery._parse_driver_pool(
            {
                "metadata": {"name": "p2", "uid": "u2"},
                "spec": {"repository": "nvcr.io/nvidia", "usePrecompiled": True},
            }
        ).non_standard_driver
        is True
    )
    assert (
        gpu_discovery._parse_driver_pool(
            {
                "metadata": {"name": "p3", "uid": "u3"},
                "spec": {"repository": "quay.io/custom", "usePrecompiled": False},
            }
        ).non_standard_driver
        is True
    )
    assert gpu_discovery._parse_driver_pool({}) == DriverPoolInfo(
        name="",
        uid="",
        version=None,
        repository=None,
        image=None,
        kernel_module_type=None,
        use_precompiled=None,
        node_selector={},
        state=None,
        non_standard_driver=False,
    )

    # 4. _parse_cluster_policy full, custom repo, stock+precompiled, bare {} & non-dict serviceMonitor
    full_cp = gpu_discovery._parse_cluster_policy(
        {
            "metadata": {"name": "cp-1", "uid": "cp-u1"},
            "spec": {
                "driver": {
                    "enabled": True,
                    "repository": "quay.io/custom",
                    "image": "drv",
                    "version": "580.1",
                    "kernelModuleType": "open",
                    "useNvidiaDriverCRD": True,
                    "usePrecompiled": False,
                    "upgradePolicy": {"autoUpgrade": True},
                },
                "operator": {"use_ocp_driver_toolkit": True, "runtimeClass": "nvidia"},
                "toolkit": {"enabled": True, "version": "1.17"},
                "cdi": {"enabled": True, "default": True},
                "gfd": {"enabled": True, "version": "0.17"},
                "dcgmExporter": {"serviceMonitor": {"enabled": True}},
            },
            "status": {"state": "ready"},
        }
    )
    assert full_cp == {
        "name": "cp-1",
        "uid": "cp-u1",
        "state": "ready",
        "use_nvidia_driver_crd": True,
        "use_ocp_driver_toolkit": True,
        "runtime_class": "nvidia",
        "driver": {
            "enabled": True,
            "repository": "quay.io/custom",
            "image": "drv",
            "version": "580.1",
            "kernel_module_type": "open",
            "use_precompiled": False,
            "non_standard_driver": True,
            "upgrade_policy": {"autoUpgrade": True},
        },
        "toolkit": {"enabled": True, "version": "1.17"},
        "cdi": {"enabled": True, "default": True},
        "gfd": {"enabled": True, "version": "0.17"},
        "dcgm_exporter_service_monitor": True,
    }
    precomp_cp = gpu_discovery._parse_cluster_policy(
        {"spec": {"driver": {"repository": "nvcr.io/nvidia", "usePrecompiled": True}}}
    )
    assert precomp_cp["driver"]["non_standard_driver"] is True
    bare_cp = gpu_discovery._parse_cluster_policy(
        {"spec": {"dcgmExporter": {"serviceMonitor": "bad"}}}
    )
    assert bare_cp == {
        "name": "",
        "uid": "",
        "state": None,
        "use_nvidia_driver_crd": False,
        "use_ocp_driver_toolkit": False,
        "runtime_class": None,
        "driver": {
            "enabled": False,
            "repository": None,
            "image": None,
            "version": None,
            "kernel_module_type": None,
            "use_precompiled": None,
            "non_standard_driver": False,
            "upgrade_policy": {},
        },
        "toolkit": {"enabled": False, "version": None},
        "cdi": {"enabled": False, "default": False},
        "gfd": {"enabled": False, "version": None},
        "dcgm_exporter_service_monitor": False,
    }
    assert (
        gpu_discovery._parse_cluster_policy(
            {"spec": {"dcgmExporter": {"serviceMonitor": {}}}}
        )["dcgm_exporter_service_monitor"]
        is False
    )

    # 5. _parse_gpu_cluster populated and bare {}
    assert gpu_discovery._parse_gpu_cluster(
        {"metadata": {"name": "gc1", "uid": "gcu1"}, "status": {"state": "ready"}}
    ) == {"name": "gc1", "uid": "gcu1", "state": "ready"}
    assert gpu_discovery._parse_gpu_cluster({}) == {
        "name": "",
        "uid": "",
        "state": None,
    }

    # 6. _parse_daemonsets sorting, distinct counters, and bare {}
    ds_list = gpu_discovery._parse_daemonsets(
        [
            {
                "metadata": {"name": "z-ds"},
                "status": {
                    "desiredNumberScheduled": 5,
                    "currentNumberScheduled": 4,
                    "numberReady": 3,
                    "updatedNumberScheduled": 2,
                    "numberAvailable": 1,
                },
            },
            {},
            {
                "metadata": {"name": "a-ds"},
                "status": {
                    "desiredNumberScheduled": 2,
                    "currentNumberScheduled": 2,
                    "numberReady": 2,
                    "updatedNumberScheduled": 2,
                    "numberAvailable": 2,
                },
            },
        ]
    )
    assert ds_list == [
        DaemonSetHealth(
            name="",
            desired=0,
            current=0,
            ready=0,
            updated=0,
            available=0,
            healthy=True,
        ),
        DaemonSetHealth(
            name="a-ds",
            desired=2,
            current=2,
            ready=2,
            updated=2,
            available=2,
            healthy=True,
        ),
        DaemonSetHealth(
            name="z-ds",
            desired=5,
            current=4,
            ready=3,
            updated=2,
            available=1,
            healthy=False,
        ),
    ]

    # 7. _pod_failure_reason: initContainerStatuses with non-dict skip, terminated exitCode 0/1/137/missing
    assert (
        gpu_discovery._pod_failure_reason(
            {
                "status": {
                    "initContainerStatuses": [
                        "not-a-dict",
                        {"state": {"waiting": {"reason": "InitCrash"}}},
                    ]
                }
            }
        )
        == "InitCrash"
    )
    assert (
        gpu_discovery._pod_failure_reason(
            {
                "status": {
                    "containerStatuses": [{"state": {"terminated": {"exitCode": 0}}}]
                }
            }
        )
        is None
    )
    assert (
        gpu_discovery._pod_failure_reason(
            {"status": {"containerStatuses": [{"state": {"terminated": {}}}]}}
        )
        is None
    )
    assert (
        gpu_discovery._pod_failure_reason(
            {
                "status": {
                    "containerStatuses": [
                        {
                            "state": {
                                "terminated": {"exitCode": 1, "reason": "OOMKilled"}
                            }
                        }
                    ]
                }
            }
        )
        == "OOMKilled"
    )
    assert (
        gpu_discovery._pod_failure_reason(
            {
                "status": {
                    "containerStatuses": [{"state": {"terminated": {"exitCode": 137}}}]
                }
            }
        )
        == "exit:137"
    )

    # 8. _parse_pods: every role, readiness condition, node_filter continue, and driver error fallbacks
    pods_summaries, pods_errs = gpu_discovery._parse_pods(
        [
            {},
            {
                "metadata": {"name": "nvidia-cuda-validator-ok"},
                "spec": {"nodeName": "n1"},
                "status": {"phase": "Succeeded"},
            },
            {
                "metadata": {"name": "nvidia-operator-validator-unready"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": False}],
                },
            },
            {
                "metadata": {"name": "nvidia-operator-validator-pend"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Pending",
                    "containerStatuses": [{"ready": True}],
                },
            },
            {
                "metadata": {"name": "gpu-operator-ok"},
                "spec": {"nodeName": "m1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": True}],
                },
            },
            {
                "metadata": {"name": "gpu-operator-unready"},
                "spec": {"nodeName": "m1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": False}],
                },
            },
            {
                "metadata": {"name": "gpu-operator-pend"},
                "spec": {"nodeName": "m1"},
                "status": {
                    "phase": "Pending",
                    "containerStatuses": [{"ready": True}],
                },
            },
            {
                "metadata": {"name": "nvidia-driver-ok"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": True}],
                },
            },
            {
                "metadata": {"name": "nvidia-driver-unready"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": False}],
                },
            },
            {
                "metadata": {"name": "nvidia-driver-pend"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Pending",
                    "containerStatuses": [{"ready": True}],
                },
            },
            {
                "metadata": {"name": "nvidia-driver-blank"},
                "spec": {"nodeName": "n1"},
                "status": {},
            },
            {
                "metadata": {"name": "dcgm-ok-run"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": True}],
                },
            },
            {
                "metadata": {"name": "dcgm-ok-done"},
                "spec": {"nodeName": "n1"},
                "status": {"phase": "Succeeded", "containerStatuses": []},
            },
            {
                "metadata": {"name": "dcgm-bad-run"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Running",
                    "containerStatuses": [{"ready": False}],
                },
            },
            {
                "metadata": {"name": "dcgm-bad-fail"},
                "spec": {"nodeName": "n1"},
                "status": {
                    "phase": "Failed",
                    "containerStatuses": [{"ready": True}],
                },
            },
        ]
    )
    by_pod = {p.name: p for p in pods_summaries}
    assert by_pod[""] == PodHealth(
        name="", role="operand", phase="", ready=False, reason=None, node_name=None
    )
    assert by_pod["nvidia-cuda-validator-ok"] == PodHealth(
        name="nvidia-cuda-validator-ok",
        role="validator",
        phase="Succeeded",
        ready=True,
        reason=None,
        node_name="n1",
    )
    assert by_pod["nvidia-operator-validator-unready"].ready is False
    assert by_pod["nvidia-operator-validator-pend"].ready is False
    assert by_pod["gpu-operator-ok"] == PodHealth(
        name="gpu-operator-ok",
        role="controller",
        phase="Running",
        ready=True,
        reason=None,
        node_name="m1",
    )
    assert by_pod["gpu-operator-unready"].ready is False
    assert by_pod["gpu-operator-pend"].ready is False
    assert "nvidia-driver-ok" not in by_pod
    assert "dcgm-ok-run" not in by_pod
    assert "dcgm-ok-done" not in by_pod
    assert by_pod["dcgm-bad-run"] == PodHealth(
        name="dcgm-bad-run",
        role="operand",
        phase="Running",
        ready=False,
        reason=None,
        node_name="n1",
    )
    assert by_pod["dcgm-bad-fail"].ready is False
    assert pods_errs == [
        "nvidia-driver-blank:not_ready",
        "nvidia-driver-pend:Pending",
        "nvidia-driver-unready:Running",
    ]
    # node_filter skips first pod on n2 and still inspects second pod on n1 (continue vs break)
    filtered_pods, _ = gpu_discovery._parse_pods(
        [
            {
                "metadata": {"name": "nvidia-cuda-validator-other"},
                "spec": {"nodeName": "n2"},
                "status": {"phase": "Succeeded"},
            },
            {
                "metadata": {"name": "nvidia-cuda-validator-target"},
                "spec": {"nodeName": "n1"},
                "status": {"phase": "Succeeded"},
            },
        ],
        node_filter="n1",
    )
    assert [p.name for p in filtered_pods] == ["nvidia-cuda-validator-target"]

    # 9. _parse_mcps sorting, all flags, counts, and bare {}
    mcps = gpu_discovery._parse_mcps(
        [
            {
                "metadata": {"name": "worker", "uid": "u-w"},
                "spec": {"paused": True},
                "status": {
                    "machineCount": 4,
                    "readyMachineCount": 3,
                    "conditions": [
                        {"type": "Updated", "status": "True"},
                        {"type": "Updating", "status": "True"},
                        {"type": "Degraded", "status": "True"},
                    ],
                },
            },
            {},
            {
                "metadata": {"name": "master", "uid": "u-m"},
                "spec": {"paused": False},
                "status": {"machineCount": 3, "readyMachineCount": 3, "conditions": []},
            },
        ]
    )
    assert mcps == [
        MachineConfigPoolInfo(
            name="",
            uid="",
            paused=False,
            updated=False,
            updating=False,
            degraded=False,
            machine_count=0,
            ready_machine_count=0,
        ),
        MachineConfigPoolInfo(
            name="master",
            uid="u-m",
            paused=False,
            updated=False,
            updating=False,
            degraded=False,
            machine_count=3,
            ready_machine_count=3,
        ),
        MachineConfigPoolInfo(
            name="worker",
            uid="u-w",
            paused=True,
            updated=True,
            updating=True,
            degraded=True,
            machine_count=4,
            ready_machine_count=3,
        ),
    ]

    # 10. _node_allocatable_gpus, _node_gpu_present, _parse_gpu_nodes
    assert gpu_discovery._node_allocatable_gpus({}) == 0
    assert (
        gpu_discovery._node_allocatable_gpus(
            {"status": {"allocatable": {NVIDIA_GPU_RESOURCE: "bad"}}}
        )
        == 0
    )
    assert (
        gpu_discovery._node_allocatable_gpus(
            {"status": {"allocatable": {NVIDIA_GPU_RESOURCE: "4"}}}
        )
        == 4
    )
    assert gpu_discovery._node_gpu_present({}) is False
    assert (
        gpu_discovery._node_gpu_present(
            {"metadata": {"labels": {LABEL_PCI_NVIDIA: "true"}}}
        )
        is True
    )
    assert (
        gpu_discovery._node_gpu_present(
            {"metadata": {"labels": {LABEL_GPU_PRESENT: "true"}}}
        )
        is True
    )
    assert (
        gpu_discovery._node_gpu_present(
            {"status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}}}
        )
        is True
    )

    pool_a = DriverPoolInfo(
        name="p-a",
        uid="ua",
        version="580.1",
        repository=None,
        image=None,
        kernel_module_type=None,
        use_precompiled=None,
        node_selector={"pool": "s"},
        state="ready",
        non_standard_driver=False,
    )
    pool_b = DriverPoolInfo(
        name="p-b",
        uid="ub",
        version="590.1",
        repository=None,
        image=None,
        kernel_module_type=None,
        use_precompiled=None,
        node_selector={"pool": "s"},
        state="ready",
        non_standard_driver=False,
    )
    # cluster_policy={} (falsy non-None) must NOT set use_driver_crd=True
    n_falsy_cp = gpu_discovery._parse_gpu_nodes(
        [
            {
                "metadata": {
                    "name": "g1",
                    "labels": {LABEL_PCI_NVIDIA: "true", "pool": "s"},
                }
            }
        ],
        "*",
        {},
        [pool_a],
    )
    assert n_falsy_cp[0].desired_driver_version is None

    # node_filter continue vs break, cpu-node skipped on '*' and included on exact name, bare {}, overlap, operands_paused
    n_seq = [
        {"metadata": {"name": "cpu-1", "labels": {}}},
        {
            "metadata": {
                "name": "g1",
                "labels": {
                    LABEL_PCI_NVIDIA: "true",
                    LABEL_DEPLOY_OPERANDS: "false",
                    LABEL_MIG_CONFIG: "all-1g.10gb",
                    LABEL_GPU_PRODUCT: "H100",
                    LABEL_CUDA_RUNTIME_FULL: "12.8",
                    LABEL_KERNEL_FULL: "5.14",
                    LABEL_OSTREE_VERSION: "419",
                    "pool": "s",
                },
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "2"}},
        },
        {
            "metadata": {
                "name": "g2",
                "labels": {LABEL_PCI_NVIDIA: "true", LABEL_DEPLOY_DRIVER: "false"},
            }
        },
    ]
    parsed_all = gpu_discovery._parse_gpu_nodes(
        n_seq, "*", {"use_nvidia_driver_crd": True}, [pool_a, pool_b]
    )
    assert [n.name for n in parsed_all] == ["g1", "g2"]
    assert parsed_all[0].gpu_present is True
    assert parsed_all[0].gpu_product == "H100"
    assert parsed_all[0].allocatable_gpus == 2
    assert parsed_all[0].cuda_runtime_version == "12.8"
    assert parsed_all[0].operands_paused is True
    assert parsed_all[0].rhcos_kernel == "5.14"
    assert parsed_all[0].ostree_version == "419"
    assert parsed_all[0].mig_config == "all-1g.10gb"
    assert parsed_all[0].matched_driver_crs == ("p-a", "p-b")
    assert parsed_all[0].desired_driver_version is None
    assert parsed_all[1].operands_paused is True

    parsed_exact_g2 = gpu_discovery._parse_gpu_nodes(n_seq, "g2", None, [])
    assert [n.name for n in parsed_exact_g2] == ["g2"]
    parsed_exact_cpu = gpu_discovery._parse_gpu_nodes(n_seq, "cpu-1", None, [])
    assert len(parsed_exact_cpu) == 1 and parsed_exact_cpu[0].gpu_present is False
    parsed_bare_node = gpu_discovery._parse_gpu_nodes([{}], "", None, [])
    assert parsed_bare_node[0].name == ""

    # 11. collect_health_snapshot: deadline & namespace forwarding, ALLOCATION_NONE, conflict need,
    #     DRA slice filters, ALL findings, and EVERY snapshot key!
    empty_svc = FakeK8SService()
    opt_list_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    opt_names_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    list_items_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_opt_list = gpu_discovery._optional_list
    real_opt_names = gpu_discovery._optional_names
    real_list_items = gpu_discovery._list_items

    def _spy_ol(*args: Any, **kwargs: Any) -> Any:
        opt_list_calls.append((args[1:], dict(kwargs)))
        return real_opt_list(*args, **kwargs)

    def _spy_on(*args: Any, **kwargs: Any) -> Any:
        opt_names_calls.append((args[1:], dict(kwargs)))
        return real_opt_names(*args, **kwargs)

    def _spy_li(*args: Any, **kwargs: Any) -> Any:
        list_items_calls.append((args[1:], dict(kwargs)))
        return real_list_items(*args, **kwargs)

    monkeypatch.setattr(gpu_discovery, "_optional_list", _spy_ol)
    monkeypatch.setattr(gpu_discovery, "_optional_names", _spy_on)
    monkeypatch.setattr(gpu_discovery, "_list_items", _spy_li)

    snap_none, needs_none = collect_health_snapshot(
        empty_svc, namespace="ns-spy", node_filter="*", deadline=deadline
    )
    assert snap_none["allocation_mode"] == ALLOCATION_NONE
    assert snap_none["namespace"] == "ns-spy"
    assert snap_none["node_filter"] == "*"
    assert snap_none["cluster_policy"] is None
    assert snap_none["gpu_cluster"] is None
    assert needs_none == []
    assert opt_list_calls == [
        ((CLUSTER_POLICIES,), {"deadline": deadline}),
        ((GPU_CLUSTERS,), {"deadline": deadline}),
        ((NVIDIA_DRIVERS,), {"deadline": deadline}),
        ((DEVICE_CLASSES,), {"deadline": deadline}),
        ((RESOURCE_SLICES,), {"deadline": deadline}),
        ((MACHINE_CONFIG_POOLS,), {"deadline": deadline}),
        ((DAEMONSETS, "ns-spy"), {"deadline": deadline}),
        ((PODS, "ns-spy"), {"deadline": deadline}),
    ]
    assert opt_names_calls == [((MACHINE_CONFIGS,), {"deadline": deadline})]
    assert list_items_calls == [((NODES,), {"deadline": deadline})]

    # Rich cluster exercising EVERY finding and EVERY nested snapshot key
    rich_svc = FakeK8SService()
    rich_svc.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "cp-nonstd", "uid": "cp-u"},
            "spec": {
                "driver": {
                    "repository": "quay.io/custom",
                    "useNvidiaDriverCRD": True,
                }
            },
            "status": {"state": "ready"},
        },
    )
    rich_svc.seed(
        GPU_CLUSTERS,
        {"metadata": {"name": "gc-1", "uid": "gc-u"}, "status": {"state": "ready"}},
    )
    rich_svc.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-1", "uid": "d1"},
            "spec": {"nodeSelector": {"overlap": "yes"}, "version": "580.1"},
            "status": {"state": "ready"},
        },
    )
    rich_svc.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-2", "uid": "d2"},
            "spec": {"nodeSelector": {"overlap": "yes"}, "version": "580.2"},
            "status": {"state": "ready"},
        },
    )
    rich_svc.seed(
        RESOURCE_SLICES,
        {
            "metadata": {"name": "s-ok"},
            "spec": {"driver": "gpu.nvidia.com", "nodeName": "gpu-ov"},
        },
    )
    rich_svc.seed(
        RESOURCE_SLICES,
        {
            "metadata": {"name": "s-other-drv"},
            "spec": {"driver": "other.drv", "nodeName": "gpu-other"},
        },
    )
    rich_svc.seed(
        RESOURCE_SLICES,
        {
            "metadata": {"name": "s-no-node"},
            "spec": {"driver": "gpu.nvidia.com"},
        },
    )
    rich_svc.seed(
        RESOURCE_SLICES,
        {
            "metadata": {"name": "s-no-drv"},
            "spec": {"nodeName": "gpu-nodrv"},
        },
    )
    rich_svc.seed(
        MACHINE_CONFIG_POOLS,
        {
            "metadata": {"name": "worker", "uid": "mcp-u"},
            "spec": {"paused": True},
            "status": {
                "machineCount": 2,
                "readyMachineCount": 1,
                "conditions": [
                    {"type": "Updated", "status": "False"},
                    {"type": "Updating", "status": "True"},
                    {"type": "Degraded", "status": "True"},
                ],
            },
        },
    )
    rich_svc.seed(
        DAEMONSETS,
        {
            "metadata": {"name": "ds-bad"},
            "status": {
                "desiredNumberScheduled": 2,
                "currentNumberScheduled": 2,
                "numberReady": 1,
                "updatedNumberScheduled": 2,
                "numberAvailable": 1,
            },
        },
    )
    rich_svc.seed(
        DAEMONSETS,
        {
            "metadata": {"name": "ds-good"},
            "status": {
                "desiredNumberScheduled": 2,
                "currentNumberScheduled": 2,
                "numberReady": 2,
                "updatedNumberScheduled": 2,
                "numberAvailable": 2,
            },
        },
    )
    rich_svc.seed(
        PODS,
        {
            "metadata": {"name": "nvidia-driver-bad"},
            "spec": {"nodeName": "gpu-ov"},
            "status": {
                "phase": "Pending",
                "containerStatuses": [
                    {
                        "ready": False,
                        "state": {"waiting": {"reason": "ImagePullBackOff"}},
                    }
                ],
            },
        },
    )
    rich_svc.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-ov",
                "uid": "n-ov",
                "labels": {
                    LABEL_PCI_NVIDIA: "true",
                    LABEL_DEPLOY_OPERANDS: "false",
                    "overlap": "yes",
                },
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )
    rich_svc.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-unmatched",
                "uid": "n-unm",
                "labels": {LABEL_PCI_NVIDIA: "true"},
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )

    rich_snap, rich_needs = collect_health_snapshot(
        rich_svc, namespace="ns-rich", node_filter="*"
    )
    assert rich_needs == [
        GPUNeed(
            need=NEED_ALLOCATION_CONFLICT,
            evidence="both ClusterPolicy and GPUCluster exist on the cluster",
            supply="remove either ClusterPolicy or GPUCluster; they are mutually exclusive",
        )
    ]
    assert rich_snap["dra"]["resource_slice_nodes"] == ["gpu-ov"]
    rich_findings = set(rich_snap["findings"])
    assert "cluster_policy_non_standard_driver" in rich_findings
    assert "mcp_paused:worker" in rich_findings
    assert "mcp_degraded:worker" in rich_findings
    assert "mcp_updating:worker" in rich_findings
    assert "daemonset_unhealthy:ds-bad" in rich_findings
    assert "daemonset_unhealthy:ds-good" not in rich_findings
    assert "operands_paused:gpu-ov" in rich_findings
    assert "driver_selector_overlap:gpu-ov:pool-1,pool-2" in rich_findings
    assert "driver_cr_unmatched:gpu-unmatched" in rich_findings
    assert "driver_cr_unmatched:gpu-ov" not in rich_findings

    # Verify exact nested dict keys on every list element in snapshot
    assert set(rich_snap["nvidia_drivers"][0]) == {
        "name",
        "uid",
        "version",
        "repository",
        "image",
        "kernel_module_type",
        "use_precompiled",
        "node_selector",
        "state",
        "non_standard_driver",
    }
    assert set(rich_snap["machine_config_pools"][0]) == {
        "name",
        "uid",
        "paused",
        "updated",
        "updating",
        "degraded",
        "machine_count",
        "ready_machine_count",
    }
    assert set(rich_snap["daemonsets"][0]) == {
        "name",
        "desired",
        "current",
        "ready",
        "updated",
        "available",
        "healthy",
    }
    assert set(rich_snap["pods"][0]) == {
        "name",
        "role",
        "phase",
        "ready",
        "reason",
        "node_name",
    }
    assert rich_snap["pods"][0]["reason"] == "ImagePullBackOff"
    assert set(rich_snap["nodes"][0]) == {
        "name",
        "gpu_present",
        "gpu_product",
        "allocatable_gpus",
        "cuda_driver_version",
        "cuda_runtime_version",
        "upgrade_state",
        "upgrade_skip",
        "operands_paused",
        "rhcos_kernel",
        "ostree_version",
        "mig_config",
        "matched_driver_crs",
        "desired_driver_version",
        "driver_drift",
    }

    # Verify driver_cr_unmatched is NOT emitted when use_nvidia_driver_crd=False, or cluster_policy=None, or node.gpu_present=False
    no_crd_svc = FakeK8SService()
    no_crd_svc.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "cp-nocrd", "uid": "cp-u2"},
            "spec": {"driver": {"useNvidiaDriverCRD": False}},
        },
    )
    no_crd_svc.seed(
        NODES,
        {
            "metadata": {"name": "gpu-1", "labels": {LABEL_PCI_NVIDIA: "true"}},
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )
    no_crd_snap, _ = collect_health_snapshot(
        no_crd_svc, namespace=DEFAULT_GPU_NAMESPACE
    )
    assert all("driver_cr_unmatched" not in f for f in no_crd_snap["findings"])
    assert all("driver_selector_overlap" not in f for f in no_crd_snap["findings"])

    cpu_only_svc = FakeK8SService()
    cpu_only_svc.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "cp-crd", "uid": "cp-u3"},
            "spec": {"driver": {"useNvidiaDriverCRD": True}},
        },
    )
    cpu_only_svc.seed(
        NODES,
        {"metadata": {"name": "cpu-only", "labels": {}}, "status": {"allocatable": {}}},
    )
    cpu_snap, _ = collect_health_snapshot(
        cpu_only_svc, namespace=DEFAULT_GPU_NAMESPACE, node_filter="cpu-only"
    )
    assert all("driver_cr_unmatched" not in f for f in cpu_snap["findings"])

    # Also verify single matching pool does NOT trigger driver_selector_overlap
    one_pool_svc = FakeK8SService()
    one_pool_svc.seed(
        CLUSTER_POLICIES,
        {
            "metadata": {"name": "cp-1p", "uid": "cp-u4"},
            "spec": {"driver": {"useNvidiaDriverCRD": True}},
        },
    )
    one_pool_svc.seed(
        NVIDIA_DRIVERS,
        {
            "metadata": {"name": "pool-only", "uid": "d1"},
            "spec": {"nodeSelector": {"p": "1"}},
        },
    )
    one_pool_svc.seed(
        NODES,
        {
            "metadata": {
                "name": "gpu-1p",
                "labels": {LABEL_PCI_NVIDIA: "true", "p": "1"},
            },
            "status": {"allocatable": {NVIDIA_GPU_RESOURCE: "1"}},
        },
    )
    one_pool_snap, _ = collect_health_snapshot(
        one_pool_svc, namespace=DEFAULT_GPU_NAMESPACE
    )
    assert all("driver_selector_overlap" not in f for f in one_pool_snap["findings"])
    assert all("driver_cr_unmatched" not in f for f in one_pool_snap["findings"])
