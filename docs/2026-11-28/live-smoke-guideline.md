# Live Smoke Guideline

A live smoke proves one changed capability on its exact candidate. It is not a release regression run or an invitation
to investigate unrelated behavior.

## Required contract

1. Select the capability's target from the [approved asset inventory](../2026-10-31/live-smoke-inventory.md); never
   improvise a repository, project, cluster or image.
2. Run the capability's checked-in case script through the shared smoke workflow.
3. Bind the candidate revision and case digest, exercise only the changed capability, and read back the real result.
4. A read-only case proves zero writes. A mutating case uses a confirmed plan and deletes only same-run native IDs/UIDs.
5. Preserve reusable and borrowed assets. Prove owned-resource absence and repeat-delete no-op when cleanup applies.
6. Stop at the row's total time. A timeout means the smoke design must be split, reused, parallelized or simplified;
   increasing the budget is a reviewed contract change, not a runtime retry.
7. Deliver the complete pointer chain: feature, coverage/mutation evidence, smoke case, checked-in runner, inventory
   asset, lifecycle policy and resulting evidence. A new asset must be allocated in the inventory before the case runs.

## Delivery map

| Feature | Coverage/mutation evidence | Live-smoke case |
| --- | --- | --- |
| #174 offline discovery | Installed-package tests; focused mutation | `offline-discovery` |
| Authority access | Access-core tests; focused mutation | `access-readback` |
| GitLab Agent | Agent tests; focused mutation | `agent-lifecycle` |
| GitLab mirror | Mirror tests; focused mutation | `mirror-lifecycle` |
| #173 Kubernetes executor | Helm/runner-manager tests; focused mutation | `kubernetes-executor` |

Checked-in runners:

- `offline-discovery`: `tools/live-smoke-cases/offline-discovery/run.py`
- `access-readback`: `tools/live-smoke-cases/access-readback/run.py`
- `agent-lifecycle`: `tools/live-smoke-cases/agent-lifecycle/run.py`
- `mirror-lifecycle`: `tools/live-smoke-cases/mirror-lifecycle/run.py`
- `kubernetes-executor`: `tools/live-smoke-cases/kubernetes-executor/run.py`

Inventory assets and lifecycle:

- `offline-discovery`: no external asset; use a local temporary installation only.
- `access-readback`: reuse protected authority assets without writes.
- `agent-lifecycle`: reuse dcloud project 123 and selected Kubernetes; delete only run-owned resources.
- `mirror-lifecycle`: reuse dcloud source 261; create and delete the approved GitHub destination.
- `kubernetes-executor`: reuse dcloud project 262, selected Kubernetes and the retained toolbox; delete only run-owned
  Helm resources.

## Deterministic input and output

Each case binds feature ID, candidate revision/package digest, case digest, inventory key/native identity, lifecycle,
concurrency key and budget. The CP2 smoke-result schema records status, actual duration, plan digest, operations,
IDs/UIDs, before/after observations, no-op evidence, cleanup/absence, protected survivors and evidence paths. Drift in
any bound input requires a new plan and result.

## Mandatory mutation plan

Every operation that creates, updates, releases or deletes a live GitHub, private/public GitLab or Kubernetes entity
must implement read-only `--plan`. The plan records the selected authority, feature/case/run IDs, exact candidate and
case digests, observed current objects and native IDs/UIDs, intended creates/updates/deletes, protected survivors,
cleanup policy, time budget and plan digest. It also names the resource kinds expected to require later cleanup.
Each checked-in case runner exposes this common `--plan` interface even when an installed product command retains its
existing `--live-plan` spelling internally.

Apply requires `--apply --confirm-plan DIGEST`, repeats the authoritative reads, and blocks on drift, ambiguity or a
mismatched digest before any write. Cleanup requires a fresh plan that binds the actual created native IDs/UIDs and
dependency order. Never delete by name or prefix: deletion requires the same-run ownership ledger, exact native
identity and fresh read-back.

## Smoke-owned naming

New smoke-owned entities use `ci-skills-smoke-<kind>-<feature>-<case>-<run-id>`, normalized to the provider limit with
a stable hash suffix when truncation is required. Examples include `ci-skills-smoke-repo-mirror-create-a1b2`,
`ci-skills-smoke-runner-k8s-executor-a1b2` and `ci-skills-smoke-k8s-agent-connect-a1b2`. Where the provider supports
metadata, also record `managed-by` as `ci-skills-live-smoke` plus feature, case and run ID. This namespace is dedicated
to test assets and must not be reused as a production capability default.

Existing reusable inventory assets keep their approved names and identities; do not rename, relabel or delete them.
The smoke prefix communicates purpose but never proves ownership by itself. Historical smoke entities are not adopted
or deleted unless their native identity and same-run ledger satisfy the current plan. Reconciliation may search the
prefix and metadata to report likely leftovers, but it may delete only objects bound by that verified ledger.

## Locked capability budgets

| Capability smoke | Approved target | Required proof | Total time |
| --- | --- | --- | ---: |
| Offline discovery | Candidate only | Help/describe; zero writes | 2m |
| Authority access | Protected authority assets | Read; identities unchanged | 2m |
| Agent lifecycle | dcloud project 123 + Kubernetes | Apply/read/no-op/cleanup/absence | 10m |
| GitLab mirror | dcloud source 261 + GitHub | Ref/no-op/exact-ID cleanup/absence | 5m |
| Kubernetes executor | dcloud project 262 + Kubernetes | Job read-back/Helm cleanup/repeat delete | 10m |
| Release aggregate | Approved release candidate | All rows; independent targets parallel | 12m wall |

Only the changed capability's row runs during development. The release aggregate is manual and runs once at the release
checkpoint; it is never a scheduled full rerun.
