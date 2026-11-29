# PARTIALLY_IMPLEMENTED: CI16 — Enable an OLM operator on OpenShift and apply its shipped resources

- grounding: GROUNDED
- verification: PARTIALLY_VERIFIED
- planningStage: PLANNED
- reconciled: 2026-11-29 — CI16-M1 delivered in PR #162 (ac279af) with M1 unit tests and live-plan evidence
  (af6ef55); CI16-M2..M5 (--apply, remove, references, G-CI16-02..04) remain open.

## Authority

Main at `92ce002` started without OLM code; [PR #162](https://github.com/spyroot/ci-skills/pull/162) (`ac279af`)
delivered CI16-M1 (`ocp_operator.py --live-plan`, `[registry.<name>]`, `olm-operator.schema.json`, M1 unit tests,
and live-plan evidence from `af6ef55`). The team requests (A1) one command
that enables the NVIDIA Network Operator on an OpenShift cluster in any state and applies the resource the package
ships so the operator works, (A2) the same command for any other OLM package with no code change, and (A3) an answer
that states what is needed whenever only the caller can decide. [The capability model](../capability-model.md) and
[the contribution guide](../contribution_guide.md) govern reusable Python ownership, the command contract and result
schemas (A4). The [live-smoke inventory](../2026-10-31/live-smoke-inventory.md) governs live runs (A5). The
[ExecPlan][exec] holds the decisions, interfaces and steps.

## Consumer

An administrator installs ci-skills, selects the OpenShift cluster through the `[kubernetes]` table of
`~/.ci-skills/target.toml`, and tells an agent "enable the network operator". The agent finds the command in
`ci-skills/tools.json`, reads the worked-example reference, and runs the golden path. The package name and the
namespace come from the request. Channel, catalog source, install mode and the resource to apply come from the
cluster. A value only the caller knows comes from the caller, as a flag or a file.

## Motivation

OpenShift ships without a network operator. Without this command an agent finds out by trial and error whether the
package is already there, which catalog and channel to use, when the install is finished and what to create next.
One command with a plan, a confirmed apply and an independent read-back lets the agent report `APPLIED`, `NO_OP`,
`PARTIAL` or `BLOCKED`, and a `BLOCKED` answer says what is needed and how to supply it.

## Diagram

```mermaid
sequenceDiagram
    participant C as Caller
    participant S as ocp_operator.py
    participant K as Cluster API
    C->>S: install --package P --namespace N --live-plan
    S->>K: read PackageManifest, Namespace, OperatorGroups, Subscription, CSV
    alt already enabled
        S-->>C: NO_OP with channel, source, CSV
    else absent
        S-->>C: plan + plan_digest
        C->>S: install ... --apply --confirm-plan digest
        S->>K: create Namespace, OperatorGroup, Subscription
        S->>K: poll CSV phase
        S-->>C: APPLIED, CSV Succeeded
    end
    C->>S: apply --kind K --shipped-default --wait-for field=value
    S->>K: read shipped example, existing objects, server-side dry run
    S-->>C: plan + plan_digest, or needs
    C->>S: apply ... --apply --confirm-plan digest
    S->>K: create the resource, poll the status field
    S-->>C: status as the operator wrote it
```

## Implementation Plan

### PARTIALLY_IMPLEMENTED: OLM operator command

`ci-skills/bin/ocp_operator.py` and `ci-skills/lib/python/core/kubernetes/olm_{models,callbacks,resources,cli}.py`
shipped in `PR #162` (`ac279af`) for `--live-plan` (`install` and `apply` read-only resolve); `--apply` and `remove`
chains remain gated with `olm_apply_not_delivered_until_ci16_m2` until `CI16-M2..M4`. Generic over package, namespace
and kind; reuses `K8SAuth`, `KubernetesService` and `ResourceSet`.

| Step | Action | What it creates | Needed for a working operator |
| --- | --- | --- | --- |
| enable | `install` | Namespace, OperatorGroup, Subscription | yes |
| install | `apply --kind <Kind> --shipped-default` | the resource the package ships as its example | yes |
| use | `apply --kind <Kind> --spec <file>` | a resource with the caller's site values | no |

Three rules decide every case. The command reads the cluster and holds no cluster value. It does the least that
works with what the package ships and does not re-implement the operator. Where only the caller can decide, it
states the need and stops.

### Contracts and open decisions

`PR #162` (`ac279af`) registered `ocp_operator.py` in `core/catalog.py` / `ci-skills/tools.json`, added
`ci-skills/schemas/results/olm-operator.schema.json`, and added `[registry.<name>]` to `TARGET_CONTRACT` (with the
keys and rules of `[harbor]`). Two references remain pending `CI16-M5`: "OLM package install" (`olm-package.md`) and
"NVIDIA Network Operator" (`nvidia-network-operator.md`).

Open until the live install/apply steps (`CI16-M2`/`M3`) run: whether the shipped `NicClusterPolicy` reaches
`status.state: ready`, whether its driver image needs a registry login, and which policy name the operator accepts.

## PR Order

Planning PR IDs are not forge PR numbers.

| PR / wave | Coherent deliverable | Dependency |
| --- | --- | --- |
| PR-001 / W-001 | Delivered: phase document, ExecPlan and index row | none |
| PR-002 / W-002 | Delivered (`PR #162` `ac279af`): M1 target, schema, `--live-plan` | PR-001 |
| PR-003 / W-003 | Open (CI16-M2): `install` chain, qualified names, `wait_field` | PR-002 |
| PR-004 / W-004 | Open (CI16-M3/M4): `apply`/`remove` chains, registry Secret | PR-003 |
| PR-005 / W-005 | Open (CI16-M5): two references, golden path, evidence, receipts | PR-004 |

## Gates

The gates are proposed and are defined once, in the [ExecPlan gates table][exec-gates]: `G-CI16-01` unit and contract
tests, `G-CI16-02` live enable read-back, `G-CI16-03` live apply of the shipped policy, `G-CI16-04` live remove of
the applied object.

[exec]: ../exec-plans/active/ci16-olm-operator.md
[exec-gates]: ../exec-plans/active/ci16-olm-operator.md#verification-gates
