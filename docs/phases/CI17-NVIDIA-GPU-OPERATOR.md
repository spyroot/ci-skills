# PARTIALLY_IMPLEMENTED: CI17 — NVIDIA GPU Operator atomic `Nvidia*` callbacks and chain combos on OpenShift

- grounding: GROUNDED
- verification: UNVERIFIED
- planningStage: PLANNED
- reconciled: 2026-11-29 — CI17-M1 code, schema, catalog, and G-CI17-01 unit tests delivered in PR #165 (47c55eb);
  live proofs G-CI17-02..04 and M2–M5 remain open.

## Authority

Main at `1ad150e` and [CI16][ci16] started without NVIDIA GPU Operator code;
[PR #165](https://github.com/spyroot/ci-skills/pull/165) (`47c55eb`) delivered `CI17-M1` (`NvidiaHealthCheck`,
`NvidiaPauseOperator`, `nvidia-gpu-operator.schema.json`, `tools.json`, and `G-CI17-01` unit tests). Mutation authority
for `NvidiaPauseOperator` (`CI17-M1`) rests on `KUBERNETES_AUTHORITY` (`[kubernetes]` in `target.toml`),
`GPU_OPERATOR_MODE_POLICY` (`LIVE_PLAN` default; `APPLY` requires `--confirm-plan`), RFC 6902 UID + `resourceVersion`
preconditions, and NVIDIA [Driver Upgrades][nvidia-driver-upgrades] / OpenShift `MachineConfigPool`; live execution
(`G-CI17-03`, `G-CI17-04`) remains **UNVERIFIED**. Teardown scope (`NvidiaCleanup`, M4) rests on NVIDIA
[Cleanup][nvidia-ocp-cleanup] / [DRA Uninstall][nvidia-ocp-dra], CI16 `DEC-CI16-11/19`, and `DEC-CI17-21` and remains
**PROPOSED / UNIMPLEMENTED / UNVERIFIED**. This phase is general-purpose for any OpenShift cluster (zero
site-specific assumptions) and is grounded in the official
[NVIDIA GPU Operator on OpenShift documentation][nvidia-ocp-docs] — including [Install][nvidia-ocp-install],
[DRA (`GPUCluster`)][nvidia-ocp-dra], [Precompiled Drivers][nvidia-ocp-precompiled],
[GPU Monitoring Dashboard][nvidia-ocp-dashboard], [Driver Upgrades][nvidia-driver-upgrades], and
[Cleanup][nvidia-ocp-cleanup] — plus live read-only inspection of OpenShift CRDs and `MachineConfig` resources and a
multi-model design brainstorm.

The team requests (A1) **atomic, domain-semantic `Nvidia*` callbacks built first**, covering OpenShift special cases
(Secure Boot / MOK `MachineConfig`, pausing/resuming operator reconciliation and MCPs, non-standard precompiled driver
health checks, OpenShift Console dashboard, `MachineSet` labeling, Device Plugin and DRA modes), (A2) **staged
confirmed chain combos** composed strictly from those callbacks plus CI16's OLM callbacks with zero duplicated logic,
and (A3) **paired skill references** (`ci-skills/references/nvidia-gpu-operator.md`) mapping every callback to its
official NVIDIA OpenShift doc page. MIG profile mutations and MPS are explicitly deferred to a later phase (low
priority). [The capability model](../capability-model.md) and [the contribution guide](../contribution_guide.md) govern
reusable Python ownership, command contracts and schemas (A4). The [ExecPlan][exec] holds all observations, callback
specs, decisions, interfaces and gates.

## Consumer

An administrator installs ci-skills, selects any OpenShift cluster through `[kubernetes]` in `~/.ci-skills/target.toml`,
and asks an agent to run `NvidiaHealthCheck` (including non-standard/precompiled driver and Secure Boot/MOK status),
pause operator/node/MCP reconciliation (`NvidiaPauseOperator`) during complex maintenance, manage `ClusterPolicy`,
`GPUCluster` (DRA), or `NVIDIADriver` pools, run a scoped `NvidiaCudaUpgrade(node, driver)` (one governing driver CR
per confirmed apply), align `NvidiaContainerToolkit` + `NvidiaMachineConfig`, enable GFD/monitoring/OpenShift Console
dashboard, configure time-slicing via ConfigMap + `MachineSet`, or run mode-specific `NvidiaCleanup`. Every mutating
stage plans with `--live-plan` (server-side dry-run + `plan_digest` + `needs`), writes only on
`--apply --confirm-plan <sha256>`, and verifies via independent read-back.

## Motivation

OpenShift GPU clusters frequently run complex states that break naive automation: Secure Boot nodes needing MOK
signing keys via `MachineConfig`, custom/non-standard precompiled driver images not shipped in stock OpenShift Driver
Toolkit, nodes paused or skipped during upgrades, heterogeneous `NVIDIADriver` pools, and mutually exclusive Device
Plugin (`ClusterPolicy`) vs DRA (`GPUCluster`) modes. Prefixing every atomic procedure as a reusable `Nvidia*`
`K8SCallback` — executed in staged, server-validated plans — gives operators safe pause/resume, accurate non-standard
health checks, and deterministic composition without hand-editing raw manifests.

## Diagram

```mermaid
flowchart LR
    subgraph Atomics["Atomic Nvidia* Callbacks (K8SCallback; cleanup() is temp-only)"]
        HC["NvidiaHealthCheck (Standard + Non-Standard/MCO/DRA)"]
        PA["NvidiaPauseOperator (Node / Policy / MCP Pause & Resume)"]
        PR["NvidiaPrerequisite"]
        CP["NvidiaClusterPolicy / NvidiaDraCluster / NvidiaDriverPool"]
        CU["NvidiaCudaUpgrade(node, driver)"]
        CT["NvidiaContainerToolkit + NvidiaMachineConfig"]
        GFD["NvidiaEnableFeatureDiscovery"]
        MON["NvidiaEnableMonitoring + NvidiaEnableConsole"]
        TS["NvidiaTimeSlicing + NvidiaMachineSetLabel"]
        UP["NvidiaUpgradePolicy"]
        CL["NvidiaCleanup (Device Plugin & DRA Modes)"]
    end
    subgraph Shared["Shared Support Modules"]
        D["discovery.py"]
        P["preflight.py"]
        W["waits.py"]
    end
    Atomics --> Shared
```

## Implementation Plan

### PARTIALLY_IMPLEMENTED: Atomic `Nvidia*` callbacks and staged chain combos

`ci-skills/bin/nvidia_gpu_operator.py` and `ci-skills/lib/python/core/kubernetes/nvidia_gpu/` M1 (`NvidiaHealthCheck`,
`NvidiaPauseOperator`) shipped in [PR #165](https://github.com/spyroot/ci-skills/pull/165) (`47c55eb`); M2–M5
callbacks and staged combos remain planned. OLM install/removal of `nfd` and `gpu-operator-certified` reuses CI16's
`olm_callbacks` and `olm_resources`. Note: `WorkflowExecutor` invokes `K8SCallback.cleanup()` after both success and
failure, so `cleanup()` is reserved strictly for temporary invocation-owned objects; operator teardown lives exclusively
in `NvidiaCleanup` (**PROPOSED / UNIMPLEMENTED / UNVERIFIED**).

| Atomic Callback | Scope / Args | Grounded NVIDIA OpenShift & CRD Semantics |
| --- | --- | --- |
| `NvidiaHealthCheck` | `node="*"` or pool | M1 delivered (PR #165): Pods, DS, DRA, non-std/MOK/MCP |
| `NvidiaPauseOperator` | `--scope`, target | M1 delivered (PR #165; live unverified): node/policy/MCP |
| `NvidiaPrerequisite` | registry, NLS, NFD | M2 planned: NFD check; registry & NLS secrets ([Install][i]) |
| `NvidiaClusterPolicy` | driver/spec fields | M2 planned: `ClusterPolicy` (blocks if `GPUCluster` exists) |
| `NvidiaDraCluster` | `GPUCluster` CR | M2 planned: `GPUCluster` + `DeviceClass` ([DRA][d]) |
| `NvidiaDriverPool` | `NVIDIADriver` CR | M2 planned: per-pool DTK/precompiled ([Pre][p]) |
| `NvidiaCudaUpgrade` | `node`, `driver` | M4 planned: fleet plan, 1 governing CR ([Up][u]) |
| `NvidiaContainerToolkit` | `enabled`, `cdi` | M3 planned: `toolkit`/`cdi`/`runtimeClass` + OCP MCP |
| `NvidiaMachineConfig` | `role`, preset | M3 planned: MOK/Secure Boot, IOMMU, CDI + MCP wait |
| `NvidiaEnableFeatureDiscovery` | `enabled`, tag | M3 planned: NFD, `/spec/gfd/enabled`, `gpu.*` labels |
| `NvidiaEnableMonitoring` | mode, DCGM | M3 planned: cluster-monitoring + mode-correct DCGM |
| `NvidiaEnableConsole` | OCP Console | M3 planned: OCP Console GPU dashboard ([Dash][db]) |
| `NvidiaTimeSlicing` | ConfigMap profiles | M3 planned: time-slicing ConfigMap (`small`/`med`/`large`) |
| `NvidiaMachineSetLabel` | `MachineSet`, label | M3 planned: patches `machineset` template labels |
| `NvidiaUpgradePolicy` | CR, `drain`, retry | M4 planned: `upgradePolicy` + failed-node retry |
| `NvidiaCleanup` | mode, scope | M4 proposed/unverified: teardown ([Clean][c], [DRA][d]) |

Required `NvidiaPauseOperator` scope/target argument pairs (`cli.py:84-101`):
`--scope upgrade-skip|operands|driver --node <node>`, `--scope auto-upgrade [--nvidia-driver <name>]`, and
`--scope mcp --mcp <pool>`.

Chain combos in `chains.py` use **staged confirmed plans** (each stage server-validated before apply). Both
`install-gpu-operator` and `install-gpu-dra` ensure the `nvidia-gpu-operator` `Namespace` first
(`EnsureOperatorNamespace`) before `NvidiaPrerequisite` creates `docker-registry` / `licensing-config` Secrets and
before `ci16_gpu_operator` installs the OperatorGroup/Subscription:

- `install-gpu-operator`: CI16 NFD → `EnsureOperatorNamespace(nvidia-gpu-operator)` → `NvidiaPrerequisite` →
  CI16 GPU Op → `NvidiaClusterPolicy` → `NvidiaEnableMonitoring` (`ClusterPolicy.spec.dcgmExporter.serviceMonitor`) →
  `NvidiaEnableConsole` → `NvidiaContainerToolkit` → `NvidiaEnableFeatureDiscovery` → `NvidiaHealthCheck`.
- `install-gpu-dra`: CI16 NFD → `EnsureOperatorNamespace(nvidia-gpu-operator)` → `NvidiaPrerequisite` →
  CI16 GPU Op (`v26.7+`) → `NvidiaDraCluster` → `NvidiaDriverPool` → `NvidiaEnableMonitoring` (DRA `GPUCluster` DCGM
  monitoring, never `ClusterPolicy`; field path proposed/unverified) → `NvidiaHealthCheck`.
- `upgrade-cuda`: `NvidiaHealthCheck` → optional `NvidiaPauseOperator` / `NvidiaUpgradePolicy` →
  `NvidiaCudaUpgrade(node, driver)` (one governing driver CR) → `NvidiaHealthCheck`.
- `secure-boot-driver-prep`: `NvidiaHealthCheck` → `NvidiaPauseOperator(pause)` → `NvidiaMachineConfig(mok)` (separate
  confirmation + MCP convergence) → `NvidiaDriverPool(precompiled)` → `NvidiaPauseOperator(resume)` →
  `NvidiaHealthCheck`.
- `enable-time-slicing`: `NvidiaHealthCheck` → `NvidiaTimeSlicing` → optional `NvidiaMachineSetLabel` →
  `NvidiaHealthCheck`.
- `recover-failed-upgrade`: `NvidiaHealthCheck` (report failed state, no self-blocking healthy precheck) → separately
  confirmed `NvidiaPauseOperator` / `NvidiaUpgradePolicy(retry)` → `NvidiaCudaUpgrade(wait_only)` → `NvidiaHealthCheck`.
- `cleanup-gpu-operator`: `NvidiaHealthCheck` → mode-specific `NvidiaCleanup` → `NvidiaHealthCheck`.

### Contracts and open decisions

`ci-skills/schemas/results/nvidia-gpu-operator.schema.json` and `ci-skills/tools.json` M1 entries were approved and
merged in [PR #165](https://github.com/spyroot/ci-skills/pull/165) (`47c55eb`). Any M2–M5 schema or catalog
extensions still require prior explicit operator approval before writing JSON/contract files, and paired skill
reference `ci-skills/references/nvidia-gpu-operator.md` remains planned for `CI17-M5` (registered in `reference.py`).

Explicitly deferred out of CI17: MIG profile mutation workflows (`mig-ocp.html`), MPS tuning, automatic driver rollback,
multi-pool simultaneous driver upgrades in one apply, and disconnected mirror creation (CI17 consumes existing cluster
mirror configuration).

## PR Order

Planning PR IDs are not forge PR numbers.

| PR / wave | Coherent deliverable | Dependency |
| --- | --- | --- |
| PR-001 / W-001 | Delivered: phase document, ExecPlan and index row | none |
| PR-002 / W-002 | Code delivered (`PR #165` `47c55eb`, `G-CI17-01`); `G-CI17-02..04` open | PR-001, CI16-M1 |
| PR-003 / W-003 | `NvidiaPrerequisite`, policy, `NvidiaDraCluster`, `NvidiaDriverPool` (`CI17-M2`) | PR-002, CI16-M3 |
| PR-004 / W-004 | GFD, monitoring, console, toolkit, MCO, time-slicing, `MachineSet` (`CI17-M3`) | PR-003 |
| PR-005 / W-005 | `NvidiaCudaUpgrade` (1 CR), `NvidiaUpgradePolicy`, `NvidiaCleanup` (`CI17-M4`) | PR-004, CI16-M4 |
| PR-006 / W-006 | Staged chain combos, references, live evidence and acceptance receipts (`CI17-M5`) | PR-005 |

## Gates

`G-CI17-01` M1 unit/contract tests (`tests/python/test_nvidia_gpu_operator.py`, 18 tests) pass in `PR #165`
(`47c55eb`). `G-CI17-02..05` are proposed live gates with owner, rejection, and fail-closed rules defined in the
[ExecPlan verification gates][exec-gates]: `G-CI17-02` live read-only `NvidiaHealthCheck`, `G-CI17-03` live
`--live-plan` dry-run, `G-CI17-04` bounded atomic write and restore (including pause/resume), and `G-CI17-05`
staged chain combo and live full-teardown read-back acceptance (proposed M5).

[ci16]: CI16-OLM-OPERATOR.md
[exec]: ../exec-plans/active/ci17-nvidia-gpu-operator.md
[exec-gates]: ../exec-plans/active/ci17-nvidia-gpu-operator.md#verification-gates
[nvidia-ocp-docs]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/index.html
[nvidia-ocp-install]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/install-gpu-ocp.html
[nvidia-ocp-dra]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/dra-gpu-ocp.html
[nvidia-ocp-precompiled]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/gpu-operator-with-precompiled-drivers.html
[nvidia-ocp-dashboard]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/enable-gpu-monitoring-dashboard.html
[nvidia-driver-upgrades]: https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-driver-upgrades.html
[nvidia-ocp-cleanup]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/clean-up.html
[i]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/install-gpu-ocp.html
[d]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/dra-gpu-ocp.html
[p]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/gpu-operator-with-precompiled-drivers.html
[db]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/enable-gpu-monitoring-dashboard.html
[u]: https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-driver-upgrades.html
[c]: https://docs.nvidia.com/datacenter/cloud-native/openshift/latest/clean-up.html
