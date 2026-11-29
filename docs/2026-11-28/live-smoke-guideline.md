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
6. Keep primary work and cleanup within the row's total time. Stop primary work at its cleanup-reserve boundary. A
   timeout means the smoke design must be split, reused, parallelized or simplified; increasing the budget is a reviewed
   contract change, not a runtime retry.
7. Deliver the complete pointer chain: feature, coverage/mutation evidence, smoke case, checked-in runner, inventory
   asset, lifecycle policy and resulting evidence. A new asset must be allocated in the inventory before the case runs.

## Delivery map

| Feature | Coverage/mutation evidence | Live-smoke case | Availability |
| --- | --- | --- | --- |
| #174 offline discovery | Installed tests + focused mutation | `offline-discovery` | CP3 pending |
| Authority access | Access tests + focused mutation | `access-readback` | CP2 runnable |
| GitLab Agent | Agent tests + focused mutation | `agent-lifecycle` | CP2 runnable |
| GitLab mirror | Mirror tests + focused mutation | `mirror-lifecycle` | CP2 runnable |
| #173 Kubernetes executor | Helm/manager tests + mutation | `kubernetes-executor` | CP4 pending |

Planned runner paths:

- `offline-discovery`: `tools/live-smoke-cases/offline-discovery/run.py`
- `access-readback`: `tools/live-smoke-cases/access-readback/run.py`
- `agent-lifecycle`: `tools/live-smoke-cases/agent-lifecycle/run.py`
- `mirror-lifecycle`: `tools/live-smoke-cases/mirror-lifecycle/run.py`
- `kubernetes-executor`: `tools/live-smoke-cases/kubernetes-executor/run.py`

CP2 checks in the three runnable paths. Pending case metadata is schema-valid but cannot apply or emit a passing
receipt. CP3 checks in and activates `offline-discovery`; CP4 does the same for `kubernetes-executor`.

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

## Deadline and recovery

The locked total includes the cleanup reserve in the budget table. At `total - reserve`, a mutating case stops primary
work and begins last-in-first-out cleanup. On success, error, timeout, SIGINT or SIGTERM, the runner persists the latest
ledger first, attempts every cleanup action even after one fails, records every result, and fails if a required resource
remains.

Unresolved native IDs/UIDs keep the fixture allocation blocked. Recovery starts with a fresh read-only reconciliation
plan over that ledger and live identities, then requires its confirmed digest before cleanup. It preserves borrowed
resources, independently proves absence, and repeats cleanup as a no-op. A later run cannot use the fixture until
reconciliation closes the ledger.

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
a stable hash suffix when truncation is required, unless the approved inventory locks an exact fixture name. The
inventory wins: the mirror destination must be `spyroot/test-mirror-push`, and its plan rejects any other destination.
The general prefix applies only to a new allocation whose approved inventory row does not prescribe another name.
Examples include `ci-skills-smoke-repo-capability-case-a1b2`, `ci-skills-smoke-runner-k8s-executor-a1b2` and
`ci-skills-smoke-k8s-agent-connect-a1b2`. Where the provider supports metadata, also record `managed-by` as
`ci-skills-live-smoke` plus feature, case and run ID. This namespace is dedicated to test assets and must not be reused
as a production capability default.

Existing reusable inventory assets keep their approved names and identities; do not rename, relabel or delete them.
The smoke prefix communicates purpose but never proves ownership by itself. Historical smoke entities are not adopted
or deleted unless their native identity and same-run ledger satisfy the current plan. Reconciliation may search the
prefix and metadata to report likely leftovers, but it may delete only objects bound by that verified ledger.

## Locked capability budgets

The Kubernetes executor row implements full G-005 evidence: job, Pod, image/toolbox digest, selected protection and
actual tags. Workload cleanup preserves its manager and borrowed namespaces; final teardown removes only run-owned
manager and Helm resources and proves repeat cleanup is a no-op.

| Capability smoke | Approved target | Required proof | Total | Reserve |
| --- | --- | --- | ---: | ---: |
| Offline discovery | Candidate only | Help/describe; zero writes | 2m | 0 |
| Authority access | Protected authority assets | Read; identities unchanged | 2m | 0 |
| Agent lifecycle | dcloud project 123 + Kubernetes | Apply/read/no-op/cleanup/absence | 10m | 2m |
| GitLab mirror | dcloud source 261 + GitHub | Ref/no-op/exact-ID cleanup/absence | 5m | 1m |
| Kubernetes executor | dcloud project 262 + Kubernetes | Full G-005 and two-stage cleanup | 10m | 2m |
| Release aggregate | Approved release candidate | All rows; independent targets parallel | 12m wall | Per row |

Only the changed capability's row runs during development. The release aggregate is manual and runs once at the release
checkpoint; it is never a scheduled full rerun.
