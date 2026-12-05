# NVIDIA GPU Operator

## When To Use

Use `nvidia_gpu_operator.py` to inspect GPU Operator health (`ClusterPolicy`,
`GPUCluster`, `NVIDIADriver` pools, DaemonSets, validators, nodes, and OpenShift
`MachineConfigPool`s) or symmetrically `pause` / `resume` reconciliation before
driver or operator maintenance.

Use this reference when:

- Debugging GPU Operator, validator, or stuck driver upgrades on a node or cluster.
- Planning or running a per-node or cluster-wide CUDA driver upgrade via `NVIDIADriver` CRs or `ClusterPolicy`.
- Upgrading the GPU Operator Helm release and its CRDs without unintended `NVIDIADriver` CR drift.
- Checking CUDA Toolkit (CTK) to NVIDIA driver branch compatibility before picking a driver version.

## CLI Operations (`nvidia_gpu_operator.py`)

### 1. Read-Only Health Check

```bash
# Inspect all GPU nodes in the default namespace (nvidia-gpu-operator)
nvidia_gpu_operator.py health-check --json

# Inspect one specific node or a non-default namespace (for example Helm's gpu-operator)
nvidia_gpu_operator.py health-check --node <node-name> --json
nvidia_gpu_operator.py health-check --namespace gpu-operator --node <node-name> --json
```

### 2. Symmetric Pause And Resume (`--live-plan` -> `--apply --confirm-plan`)

Supported `--scope` values:

- `upgrade-skip` — sets `nvidia.com/gpu-driver-upgrade.skip=true` on `--node <node>` (clears label on resume).
- `operands` — sets `nvidia.com/gpu.deploy.operands=false` on `--node <node>` (clears label on resume).
- `driver` — sets `nvidia.com/gpu.deploy.driver=false` on `--node <node>` (sets `true` on resume).
- `auto-upgrade` — toggles `spec.upgradePolicy.autoUpgrade` on `--nvidia-driver <cr-name>` (required when
  `useNvidiaDriverCRD: true`), or `spec.driver.upgradePolicy.autoUpgrade` on `ClusterPolicy` when
  `useNvidiaDriverCRD: false`.
- `mcp` — toggles `spec.paused` on OpenShift `--mcp <pool-name>` (`MachineConfigPool`).

```bash
# 1. Capture live before-state and confirmation digest
PLAN_DIGEST=$(nvidia_gpu_operator.py pause \
  --scope upgrade-skip --node <node-name> --live-plan --json | jq -r '.plan_digest')

# 2. Apply using the exact live-plan digest and verify via read-back
nvidia_gpu_operator.py pause \
  --scope upgrade-skip --node <node-name> --apply --confirm-plan "$PLAN_DIGEST" --json

# 3. Resume symmetrically when maintenance completes
RESUME_DIGEST=$(nvidia_gpu_operator.py resume \
  --scope upgrade-skip --node <node-name> --live-plan --json | jq -r '.plan_digest')
nvidia_gpu_operator.py resume \
  --scope upgrade-skip --node <node-name> --apply --confirm-plan "$RESUME_DIGEST" --json
```

## CUDA Toolkit And Driver Compatibility

### CUDA Toolkit To Driver Branch Mapping

| CUDA Toolkit | Corresponding Driver Branch |
| --- | --- |
| CUDA 13.5 | R620 |
| CUDA 13.4 | R615 |
| CUDA 13.3 | R610 |
| CUDA 13.2 | R595 |
| CUDA 13.1 | R590 |
| CUDA 13.0 | R580 |

### CTK Minor Version Compatibility Driver Range

| CTK Version | Min Driver | Max Driver |
| --- | --- | --- |
| 13.x | >= 580 | N/A |
| 12.x | >= 525 | < 580 |
| 11.x | >= 450 | < 525 |

Check node labels `nvidia.com/cuda.driver-version.full` and
`nvidia.com/cuda.runtime-version.full` (also reported by `health-check`) before
choosing a target driver version so workload CTK images stay within the
compatible driver range.

## Upgrading The GPU Operator (Helm / CRDs)

```bash
helm upgrade <release-name> nvidia/gpu-operator \
    -n gpu-operator \
    --version=v26.7.3 \
    --reuse-values \
    --disable-openapi-validation \
    --set operator.upgradeCRD=true \
    --set driver.nvidiaDriverCRD.enabled=false \
    --set driver.nvidiaDriverCRD.deployDefaultCR=false \
    --wait
```

### Key Helm Upgrade Flags

| Flag / Value | Purpose |
| --- | --- |
| `--version=<tag>` | Target GPU Operator chart version (replace `v26.7.3` with the desired release). |
| `--reuse-values` | Preserves existing Helm release overrides from the previous install/upgrade. |
| `--disable-openapi-validation` | Avoids Helm OpenAPI validation errors when upgrading CRDs in the same release. |
| `operator.upgradeCRD=true` | Instructs the operator upgrade hook to update `ClusterPolicy` and `NVIDIADriver` CRDs. |
| `driver.nvidiaDriverCRD.enabled=false` | Keeps `ClusterPolicy.spec.driver` as the driver source of truth. |
| `driver.nvidiaDriverCRD.deployDefaultCR=false` | Prevents Helm from auto-creating a default `NVIDIADriver` CR. |
| `--wait` | Blocks until upgraded operator pods and hooks become ready. |

**Warning:** If the cluster already runs with `ClusterPolicy.spec.driver.useNvidiaDriverCRD: true`, set
`driver.nvidiaDriverCRD.enabled=true` instead of `false` so `NVIDIADriver` CR management is not disabled.

### OpenShift OLM-Managed Clusters (`gpu-operator-certified`)

On OpenShift clusters managed by OLM (`gpu-operator-certified` in
`nvidia-gpu-operator`), **do not** run `helm upgrade`. Use `ocp_operator.py`
for read-only inspection and `--live-plan` preview (`--apply` is not yet
delivered; apply OLM subscription updates via `oc` or OpenShift Console after
previewing), and pause the worker `MachineConfigPool` (`--scope mcp`) when
OS/kernel rollouts must wait:

```bash
# 1. Inspect current OLM Subscription / CSV state (read-only live plan)
ocp_operator.py install --package gpu-operator-certified \
  --namespace nvidia-gpu-operator --live-plan --json

# 2. Preview switching channel with Manual approval for controlled cutover
ocp_operator.py install --package gpu-operator-certified \
  --namespace nvidia-gpu-operator --channel <target-channel> \
  --approval Manual --live-plan --json
```

## Per-Node And Cluster Driver Configuration (`NVIDIADriver` CR)

When `ClusterPolicy.spec.driver.useNvidiaDriverCRD: true` (or Helm
`driver.nvidiaDriverCRD.enabled=true`), drivers are managed via
`nvidiadrivers.nvidia.com` custom resources instead of `ClusterPolicy.spec.driver`:

- **`spec.driverType`**: `gpu` (standard datacenter GPU), `vgpu` (vGPU guest), or `vgpu-host-manager` (vGPU Manager).
- **`spec.default: true`**: fallback driver pool for GPU nodes matching no other `NVIDIADriver` CR. Only **one** CR may
  set `default: true`, and a default CR **must omit `spec.nodeSelector`**.
- **`spec.nodeSelector`**: targets a node group or single node by label (all labels must match). **Never** include the
  operator-managed `nvidia.com/gpu-operator.driver.owner` label, and avoid overlapping selectors across CRs (overlaps
  trigger `ConflictingNodeSelector`).

### Cluster-Wide Default `NVIDIADriver` Example

```yaml
apiVersion: nvidia.com/v1alpha1
kind: NVIDIADriver
metadata:
  name: default-gpu-driver
spec:
  default: true
  driverType: gpu
  repository: nvcr.io/nvidia
  image: driver
  version: "580.105.08"
  upgradePolicy:
    autoUpgrade: true
    maxParallelUpgrades: 1
    maxUnavailable: 25%
    drain:
      enable: true
      force: true
      podSelector: ""
      timeoutSeconds: 300
      deleteEmptyDir: true
```

### Per-Node Or Node-Pool `NVIDIADriver` Example

Label the target node(s) first (for example `kubectl label node <node-name> nvidia.com/driver-pool=canary-r590`),
then create a targeted `NVIDIADriver` CR:

```yaml
apiVersion: nvidia.com/v1alpha1
kind: NVIDIADriver
metadata:
  name: canary-r590-driver
spec:
  driverType: gpu
  repository: nvcr.io/nvidia
  image: driver
  version: "590.48.01"
  nodeSelector:
    nvidia.com/driver-pool: canary-r590
  upgradePolicy:
    autoUpgrade: true
    maxParallelUpgrades: 1
    drain:
      enable: true
      force: true
      timeoutSeconds: 300
      deleteEmptyDir: true
```

### Safe Driver Upgrade Sequence

1. Run `nvidia_gpu_operator.py health-check --json` (or `--node <node-name>`) to capture current
   `cuda.driver-version.full`, `cuda.runtime-version.full`, matched `NVIDIADriver` CRs, allocation mode, and validator
   health.
2. Verify the target driver branch satisfies the CUDA/CTK compatibility tables above.
3. For controlled or canary rollouts, pause automated upgrades on unaffected nodes (`--scope upgrade-skip --node
   <node>`) or on the CR (`--scope auto-upgrade --nvidia-driver <cr>`), and on OpenShift pause the worker
   `MachineConfigPool` (`--scope mcp --mcp <pool>`) if needed.
4. Update `spec.version` on the targeted `NVIDIADriver` CR (or `ClusterPolicy.spec.driver.version` when
   `useNvidiaDriverCRD: false`).
5. Monitor node upgrade progression (`nvidia.com/gpu-driver-upgrade-state`), then resume paused scopes and re-run
   `nvidia_gpu_operator.py health-check --node <node-name> --json` to verify `driver_drift: false` and healthy
   validators.

## Debugging GPU Operator And Driver Upgrades

1. **Start with structured health evidence:**

   ```bash
   nvidia_gpu_operator.py health-check --node <node-name> --json
   ```

2. **Inspect CR status and conflicting selectors:**

   ```bash
   kubectl get clusterpolicies.nvidia.com,nvidiadrivers.nvidia.com -o wide
   kubectl describe nvidiadrivers.nvidia.com <cr-name>
   ```

   Look for `ConflictingNodeSelector` conditions when multiple `NVIDIADriver` CRs match the same node, or
   `useNvidiaDriverCRD: false` when leftover `NVIDIADriver` CRs are ignored.

3. **Check node driver upgrade state and pause labels:**

   ```bash
   kubectl get node <node-name> -L \
     nvidia.com/gpu-driver-upgrade-state,\
     nvidia.com/gpu-driver-upgrade.skip,\
     nvidia.com/cuda.driver-version.full,\
     nvidia.com/gpu.deploy.driver,\
     nvidia.com/gpu.deploy.operands
   ```

   Common `nvidia.com/gpu-driver-upgrade-state` values: `upgrade-required`, `cordon-required`,
   `wait-for-jobs-required`, `pod-restart-required`, `pod-eviction-required`, `drain-required`, `upgrade-done`,
   `upgrade-failed`, `validation-required`.

4. **Inspect operator controller, upgrade-controller, driver, and validator pods/events:**

   ```bash
   kubectl -n <gpu-operator-ns> get pods -o wide
   kubectl -n <gpu-operator-ns> get events --sort-by=.lastTimestamp
   kubectl -n <gpu-operator-ns> logs -l app=gpu-operator --tail=200
   kubectl -n <gpu-operator-ns> logs -l app=nvidia-driver-daemonset --field-selector spec.nodeName=<node-name> --tail=200
   ```

   Check `nvidia-operator-validator-*` (running) and `nvidia-cuda-validator-*` / `nvidia-device-plugin-validator-*`
   (completed) pods for runtime or CUDA validation errors.
