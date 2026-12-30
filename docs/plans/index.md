# Plans and delivery map

Follow the requested outcome to its execution plan, phase or design, then the gates and evidence owned there.
Statuses below describe the recorded delivery; they do not certify a new candidate or live environment.
[PLANS.md](../PLANS.md) defines the common ExecPlan standard and skeleton. An active phase may contain completed
deliveries; resume only unchecked Progress items and the stated next action. A completed record closes only its
explicit scope, including any documented acceptance exception.

## Phase map

Each row maps a phase to its ExecPlan, source reconciliation and original gate authority.
Code was inspected at `57accb0201d8c0849f45b67b1e87b3cc185d461d`; source presence is distinct from execution proof.
These links organize interface topics; their list order is not an implementation dependency. The
[capability model](../capability-model.md#architecture-and-dependency-direction) traces the actual command path.
The [CI11-TOOLS plan](../phases/CI11-TOOLS.md) distinguishes installed commands from remaining delivery; the generated
[`tools.json`](../../ci-skills/tools.json) is the installed command contract.

| Source phase | ExecPlan | Code status | Proof status | Gates |
| --- | --- | --- | --- | --- |
| [CI01][ci01] | [Active][exec-ci01] | PARTIAL (installer) | UNVERIFIED | [Catalog][ci01-gates] |
| [CI02][ci02] | [Active][exec-ci02] | PARTIAL (Python ports) | UNVERIFIED | [Interface][ci02-gates] |
| [CI07][ci07] | [Active][exec-ci07] | PARTIAL (schemas) | UNVERIFIED | [Validation][ci07-gates] |
| [CI08][ci08] | [Active][exec-ci08] | PARTIAL (local nav) | UNVERIFIED | [Routing][ci08-gates] |
| [CI09][ci09] | [Active][exec-ci09] | PARTIAL (local read) | UNVERIFIED | [References][ci09-gates] |
| [CI11][ci11] | [Active][exec-ci11] | PARTIAL (help/ports) | PARTIAL (runner) | [Tools][ci11-gates] |
| [CI12][ci12] | [Completed][exec-ci12] | IMPLEMENTED | VERIFIED (mock CSR/join) | [Onboarding][ci12-gates] |
| [CI13][ci13] | [Completed][exec-ci13] | IMPLEMENTED | VERIFIED (PR #161 96602b5) | [Readiness][ci13-gates] |
| [CI14][ci14] | [Completed][exec-ci14] | IMPLEMENTED | VERIFIED (mirror + Agent) | [Connections][ci14-gates] |
| [CI15][ci15] | [Completed][exec-ci15] | IMPLEMENTED | VERIFIED (#127,173,177,240) | [Runners][ci15-gates] |
| [CI16][ci16] | [Active][exec-ci16] | PARTIAL (M1 PR #162) | PARTIAL (M1 plans; G-02..04) | [Operator][ci16-gates] |
| [CI17][ci17] | [Active][exec-ci17] | PARTIAL (M1 PR #165) | UNVERIFIED (unit; G-02..05) | [GPU][ci17-gates] |

The ExecPlans retain each phase's existing decisions and requirement boundaries. Source-phase status prose is
reconciled without changing normative requirements.
Historical structured phase snapshots can lag code; current delivery status is recorded in each ExecPlan Progress
section; the [debt tracker](../exec-plans/tech-debt-tracker.md) points to those discrepancies without changing the
phases.
[CI12 live evidence][ci12-evidence] retains its accepted mocked-join boundary;
[CI13 evidence][ci13-evidence] is completed in [PR #161](https://github.com/spyroot/ci-skills/pull/161) (`96602b5`
chain, consumer job, and interruption receipts), and CI13 is filed under completed.

The completed [CI14 evidence][mirror-proof] and completed [CI15 evidence][baseline] record the completed PRs and actual
consumer job IDs and cleanup. CI14 and CI15 are both filed under completed: CI15 closed with `--project-name`
([PR #145](https://github.com/spyroot/ci-skills/pull/145)), the `#131` fix
([PR #172](https://github.com/spyroot/ci-skills/pull/172)), PR-004 Kubernetes executor
([PR #173](https://github.com/spyroot/ci-skills/pull/173), `e8944d3`, `G-005` job `164449`), PR-002 Conda bootstrap
([PR #177](https://github.com/spyroot/ci-skills/pull/177), `f90ee57`, `G-003` jobs `141498628111` / `176173`),
PR-003 ARC ephemeral runners ([PR #240](https://github.com/spyroot/ci-skills/pull/240), `ea334c0`, `G-004` jobs
`161426379686` / `161426579971`), the live `G-002` matrix, and `G-006` GitLab.com shell and Kubernetes manager
lifecycles.
CI16-M1 (`--live-plan` and `[registry.*]`) shipped in [PR #162](https://github.com/spyroot/ci-skills/pull/162)
(`ac279af`) with live-plan evidence (`af6ef55`), leaving `G-CI16-02..04` open. CI17-M1 (`health-check`, `pause`,
`resume`, `G-CI17-01` unit tests) shipped in [PR #165](https://github.com/spyroot/ci-skills/pull/165) (`47c55eb`),
leaving `G-CI17-02..05` live proofs open.

Completed records live in [completed/](../exec-plans/completed/); unfinished plans live in
[active/](../exec-plans/active/).

## Other delivery plans

| Outcome | Plan & status | Gate authority |
| --- | --- | --- |
| GitLab operations | [Completed][exec-toolbelt]; 6-step chain done (#161); TD-16 | [Proof per block][toolbelt-gates] |
| Lifecycle integration | [Hooks][exec-hooks]; implementation/proof pending | [G1–G4 and R1][hooks-gates] |
| GitLab targets ([#133][i133]) | [Completed][exec-gitlab-targets]; PR #141/#142 | [Gates][gitlab-targets-gates] |
| Low-context CI cmds | [Active][exec-low-context]; H1 pending on main at `3d868ac` | [Gates][low-context-gates] |
| Phase closure | [Active][exec-closure]; one slice per unticked item | [Owning plans' gates][closure-gates] |
| Range combos & RTT | [Active][exec-range-rtt]; M1–M5 (#236/#240 baseline) | [Gates][range-rtt-gates] |

The [architecture index](../architecture/index.md) points to the existing design;
[use cases](../use-cases.md) and [combos](../combos.md) map user outcomes to operations.
Gate identifiers are scoped to their owning document. A planned gate listed here is not an enforced pass.

## Repository gates

The [validation workflow][workflow] defines jobs; the [smoke inventory][smoke] declares required steps and evidence
paths.
[README validation][validation] explains the execution surfaces and the required `ci-skills/required` result.

| From: required job | To: checks and evidence producer |
| --- | --- |
| `validate` | [Static checks][static], API style, schemas, Python/Bats, [live receipts][live-check] |
| `gate-ci-skills-endpoints` | [Endpoint gate][endpoints], schema and endpoint unit checks |
| `test-install` | [Installed-package checks][install-tests], toolchain schema and API documentation |
| `required-result` | [Aggregate evidence and publish/read back required status][aggregate] |

Both [bless.sh](../../bless.sh) and [the CI static entrypoint][static] use the
[shared static check list][static-library]: `whitespace`, `json`, `schemas`, `yaml`, `markdown`, `bash_syntax`,
`shell`, `shfmt`, `actionlint`, `gitleaks`, `python`, `endpoints`, `portability`, `source_cycle` and `runtime_sync`.
The [portability gate][portability] and [endpoint gate][endpoints] retain their own implementations.

[Live-acceptance policy][live-policy] selects the receipt requirements; [receipt evaluation][live-check] checks them.
[Installed-behavior verification][verification] explains command-level proof, and
[acceptance evidence](../../tests/acceptance/) holds candidate and historical records.
[References](../references/index.md) links supporting material without replacing these authorities.

[exec-ci01]: ../exec-plans/active/ci01-skill-catalog.md
[exec-ci02]: ../exec-plans/active/ci02-command-line-contract.md
[exec-ci07]: ../exec-plans/active/ci07-record-schemas.md
[exec-ci08]: ../exec-plans/active/ci08-routing.md
[exec-ci09]: ../exec-plans/active/ci09-reference-navigation.md
[exec-ci11]: ../exec-plans/active/ci11-tool-delivery.md
[exec-ci14]: ../exec-plans/completed/ci14-gitlab-connections.md
[exec-ci15]: ../exec-plans/completed/ci15-runner-workflows.md
[exec-ci16]: ../exec-plans/active/ci16-olm-operator.md
[exec-ci17]: ../exec-plans/active/ci17-nvidia-gpu-operator.md
[exec-ci12]: ../exec-plans/completed/ci12-node-onboarding.md
[exec-ci13]: ../exec-plans/completed/ci13-image-build-readiness.md
[exec-toolbelt]: ../exec-plans/completed/gitlab-toolbelt-plan.md
[exec-hooks]: ../exec-plans/active/skill-session-hook.md
[exec-gitlab-targets]: ../exec-plans/completed/gitlab-private-public-targets.md
[exec-low-context]: ../exec-plans/active/low-context-ci-commands.md
[i133]: https://github.com/spyroot/ci-skills/issues/133
[ci01]: ../phases/CI01-CATALOG.md
[ci01-gates]: ../phases/CI01-CATALOG.md#gates
[ci02]: ../phases/CI02-CLI.md
[ci02-gates]: ../phases/CI02-CLI.md#interface-gate
[ci07]: ../phases/CI07-SCHEMA.md
[ci07-gates]: ../phases/CI07-SCHEMA.md#validation
[ci08]: ../phases/CI08-ROUTING.md
[ci08-gates]: ../phases/CI08-ROUTING.md#gates
[ci09]: ../phases/CI09-REFERENCE.md
[ci09-gates]: ../phases/CI09-REFERENCE.md#gates
[ci11]: ../phases/CI11-TOOLS.md
[ci11-gates]: ../phases/CI11-TOOLS.md#gates
[ci12]: ../phases/CI12-NODE-ONBOARDING.md
[ci12-gates]: ../phases/CI12-NODE-ONBOARDING.md#gates
[ci12-evidence]: ../phases/CI12-NODE-ONBOARDING.md#live-smoke-evidence
[ci13]: ../phases/CI13-IMAGE-BUILD-READINESS.md
[ci13-gates]: ../phases/CI13-IMAGE-BUILD-READINESS.md#gates
[ci13-evidence]: ../phases/CI13-IMAGE-BUILD-READINESS.md#live-smoke-evidence
[ci14]: ../phases/CI14-GITLAB-CONNECTIONS.md
[ci14-gates]: ../phases/CI14-GITLAB-CONNECTIONS.md#gates
[ci15]: ../phases/CI15-RUNNER-WORKFLOWS.md
[ci15-gates]: ../phases/CI15-RUNNER-WORKFLOWS.md#gates
[ci16]: ../phases/CI16-OLM-OPERATOR.md
[ci16-gates]: ../phases/CI16-OLM-OPERATOR.md#gates
[ci17]: ../phases/CI17-NVIDIA-GPU-OPERATOR.md
[ci17-gates]: ../phases/CI17-NVIDIA-GPU-OPERATOR.md#gates
[toolbelt-gates]: ../exec-plans/completed/gitlab-toolbelt-plan.md#gates-and-proof-per-block
[hooks-gates]: ../exec-plans/active/skill-session-hook.md#gates
[gitlab-targets-gates]: ../exec-plans/completed/gitlab-private-public-targets.md#concrete-steps
[low-context-gates]: ../exec-plans/active/low-context-ci-commands.md#verification-gates
[workflow]: ../../.github/workflows/validate.yml
[smoke]: ../../inventory/ci/smoke-tests.yaml
[validation]: ../../README.md#validation
[static]: ../../scripts/ci/static.sh
[static-library]: ../../lib/bash/automation/bless.bash
[endpoints]: ../../gates/gate-ci-skills-endpoints.py
[portability]: ../../gates/gate-ci-skills-portability.py
[install-tests]: ../../tests/python/test_installed_package.py
[aggregate]: ../../tools/ci_required_result.py
[live-policy]: ../../inventory/ci/live-acceptance.json
[live-check]: ../../tools/check_live_acceptance.py
[verification]: ../contribution_guide.md#5-verify-the-installed-behavior

## Publication reconciliation

PR #135 already published all phase plans in the map. PRs #126/#128/#129 published the naming specification,
shared smoke allocations and profile/evidence foundation. The active plans above add the actual merged
runner/mirror qualification and the active CI14/CI15 plans retain the previously approved remaining interfaces.

Older CI03/CI04/CI05/CI06/CI10 files were published and later removed in commits `eb072f39`, `cee308e5` and
`059fcc6a`; they are not lost unpublished work. Local older variants reference superseded source layouts and gate
routes and must not replace the current implementation by a wholesale branch merge. The debt tracker retains
the historical reference gaps. This reconciliation preserves those removals and publishes current remaining
scope through the active ExecPlans.

[baseline]: ../exec-plans/completed/ci15-runner-workflows.md#artifacts-and-notes
[mirror-proof]: ../exec-plans/completed/ci14-gitlab-connections.md#artifacts-and-notes
[exec-closure]: ../exec-plans/active/phase-closure.md
[closure-gates]: ../exec-plans/active/phase-closure.md#verification-gates
[exec-range-rtt]: ../exec-plans/active/range-combos-and-rtt-optimization.md
[range-rtt-gates]: ../exec-plans/active/range-combos-and-rtt-optimization.md#verification-gates
