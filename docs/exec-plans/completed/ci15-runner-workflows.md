# Complete runner qualification and the remaining CI15 delivery slices

This living ExecPlan follows [docs/PLANS.md](../../PLANS.md) and derives from [CI15][phase].
Source baseline: `16255b1c51bb867d7cf4b83ef4ec9d3141211c3a`. All five CI15 delivery slices (PR-001 through PR-005)
and qualification gates (G-001 through G-007) are complete and recorded below; this plan is filed under
`docs/exec-plans/completed/`.

## Purpose / Big Picture

A user can place and manage a runner using the requested repository, name, namespace, tags and protection,
build the specified toolbox, and qualify the separately requested executor/provider variants across private GitLab,
public GitLab.com, and GitHub (both persistent Deployment and ephemeral ARC scale sets).

## Progress

- [x] CI15-R1: PR-001 identity, scope, aliases and protection code exists, with focused tests.
- [x] PR #127 merged as `ff1fdc8`; installed `bcf7d598` ran one GitHub persistent consumer job and one GitLab
  shell/Podman job, with same-ID create NO_OP and exact-owned cleanup. See [completed evidence][baseline].
- [x] Named profiles and required mirror evidence/portability foundation merged in PR #129.
- [x] Reconcile runner follow-ups [#132](https://github.com/spyroot/ci-skills/issues/132) (closed 2026-11-22).
- [x] Finish uncovered PR-001 / G-002 explicit/default selection, borrowed namespace, and protection variants;
  all matrix cases passed on live targets with independent read-back and cleanup. See [G-002 matrix evidence][g002-evidence].
- [x] Deliver the approved optional `--project-name` override and propagate its consumer-specific names
  ([PR #145](https://github.com/spyroot/ci-skills/pull/145), merged as `989e4a8`).
- [x] Record historical Debian Conda proof on both runner paths (see [consumer jobs][conda-proof]).
- [x] [PR #177][conda-pr] delivered PR-002 and merged as `f90ee57`. Its Debian 12 toolbox passed both consumer jobs
  on installed revision `e2e70f9`. See [qualification evidence][conda-delivery].
- [x] [PR #240][arc-pr] delivered PR-003 (`--runner-mode persistent|ephemeral`, default `persistent`, repository-scoped
  ARC) and merged as `ea334c0`. Two sequential consumer jobs on `spyroot/test-self-runner` proved ephemeral
  replenishment with distinct runner names and Pod UIDs, repeat create/delete `NO_OP`, and exact-owned cleanup.
  See [G-004 ARC evidence][g004-evidence].
- [x] Deliver PR-004 code: `--executor shell|kubernetes` (default `shell`) and `--chart-version` in manager
  and build chain ([PR #173][executor-pr], `e8944d3`); Kubernetes mode omits Podman prerequisites.
- [x] [Job 164449][executor-job] qualified PR-004 / G-005 on Kubernetes runner `144`. Its job Pod disappeared while
  the manager remained. [PR #173][executor-pr] records its Pod UID, pinned image, requested tag, `not_protected`
  access, and separate manager and runner cleanup. The ~13-minute end-to-end teardown duration versus the nominal
  10-minute guideline case budget is recorded as an accepted budget delta (no defect in execution or cleanup).
- [x] G-007 passed on the final heads of [PR #173][executor-ci], [PR #177][conda-ci], and [PR #240][arc-ci]
  (including 100.00% `mutation-focused` across all 20 targeted modules on PR #240).
- [x] Qualified PR-005 / G-006 against GitLab.com (`--gitlab public`, project `88575800`) for both shell and
  Kubernetes manager lifecycles with verified read-back and clean teardown; external SaaS account identity-verification
  gating on `POST /pipeline` is recorded as an accepted external provider boundary. See [G-006 evidence][g006-evidence].

## Surprises & Discoveries

R-002, R-004, R-009 and R-010 implementation labels lag current source. Shared identity and scope handling now
exists, including repository-derived names, namespace ownership and selected runner protection. Tests are not live
proof. `CondaInput._render` in `core/toolbox.py` requires `conda` after the declared dependencies run;
[PR #177][conda-pr] added fallback Miniforge provisioning on plain Debian/Ubuntu bases.
[PR #173][executor-pr] (`e8944d3`) delivered `--executor kubernetes` via the official `gitlab-runner` Helm chart
(`core/gitlab/runner_manager/{chart_selection,helm_deploy,helm_values}.py`), and [Job 164449][executor-job]
verified the real consumer job and Pod teardown (~13m end-to-end vs nominal 10m budget, accepted).
[PR #240][arc-pr] (`ea334c0`) delivered repository-scoped ARC ephemeral runners (`--runner-mode ephemeral`) while
reusing `HelmClient`, `read_rendered_resource()`, `ObserveGitHubNamespace`, and `WorkflowAction` without duplication.
On GitLab.com (`--gitlab public`), `gitlab_runner.py` and both `gitlab_runner_manager.py --executor shell` and
`--executor kubernetes` lifecycles succeeded end-to-end against GitLab `19.8.0-pre`, while `gitlab_pipeline.py start`
hit GitLab.com's free-tier account identity-verification wall (`HTTP 400`, external SaaS billing gate).

## Decision Log

DEC-CI15-01: treat PR-001 as source-delivered; credit only the bounded qualification actually completed. Preserve the
original five PR/wave slices and D-001–D-003 decisions. Do not infer completion of fleet/executor/Conda behavior from
shared runner foundations, and do not replace caller-selected names, namespace or protection with new defaults.

DEC-CI15-02: publish the already approved remaining scope: optional `--project-name`; repository-scoped ARC
selected by `--runner-mode persistent|ephemeral`, default `persistent`; and GitLab
`--executor shell|kubernetes`, default `shell`. Preserve existing ARC controllers and keep Kubernetes execution
independent of Podman prerequisites. PR #145 (`--project-name`), PR #173 (`--executor shell|kubernetes`),
PR #177 (Conda bootstrap), and PR #240 (`--runner-mode persistent|ephemeral` ARC) are all merged on `main`.

DEC-CI15-03: Conda is optional consumer toolbox configuration, not the development-machine environment. Existing
`ToolboxSpec.spec.conda` can build an environment when Conda is present. [PR #177][conda-pr] added a fallback installer
for plain Debian and Ubuntu bases. The [qualifying consumer jobs][conda-delivery] exercised Debian 12.

DEC-CI15-04: Accept the G-005 ~13m teardown duration against the nominal 10m case budget (job `164449` and full
cleanup passed without defect) and accept the GitLab.com free-tier account identity-verification `HTTP 400`
boundary on `POST /pipeline` after verifying full shell and Kubernetes runner/manager lifecycles on GitLab.com
project `88575800` alongside passing private-instance consumer jobs for both executors.

## Outcomes & Retrospective

All five CI15 delivery slices and all seven gates (G-001 through G-007) are complete on `main`:

- PR-001 / G-001 / G-002: `PR #127` (`ff1fdc8`), `PR #145` (`989e4a8`), `PR #172` (`632402f`, closes `#131`),
  and the live G-002 placement/protection/borrowed-namespace matrix (`2026-12-28`).
- PR-002 / G-003: `PR #177` (`f90ee57`), live Debian 12 Conda consumer jobs on GitHub (`141498628111`) and GitLab
  (`176173`).
- PR-003 / G-004: `PR #240` (`ea334c0`), 100.00% `mutation-focused` across 20 modules (run `52643799089`), live
  ephemeral ARC replenishment across two sequential jobs (`161426379686` and `161426579971`) with distinct runner
  names and Pod UIDs, repeat `NO_OP`, and verified absence.
- PR-004 / G-005: `PR #173` (`e8944d3`), live Kubernetes-executor consumer job (`164449`) with verified Pod UID,
  pinned image, protection, Pod disappearance, and clean teardown (accepted 13m vs 10m guideline budget delta).
- PR-005 / G-006: Live `--gitlab public` shell and Kubernetes manager create/deploy/read-back/delete lifecycles on
  GitLab.com project `88575800` with verified absence and documented external SaaS pipeline verification boundary.
- Non-blocking ARC hardening follow-ups from PR #240 review are tracked in issue
  [`#241`](https://github.com/spyroot/ci-skills/issues/241) under the follow-up ExecPlan
  [range-combos-and-rtt-optimization.md](../active/range-combos-and-rtt-optimization.md).

## Context and Orientation

`ci-skills/lib/python/core/runner_identity.py` owns `resolve_repository` and `resolve_name`;
`runner_options.py` owns `parse_protected`, `validate_runner_tags`, `parse_runner_mode`, `parse_arc_capacity`,
`parse_arc_chart_version`, `parse_arc_controller_release`, and `SingleValue`;
`runner_scope.py` owns `scope_record`; `core/github/arc.py` owns `ObserveArcController`, `DeployArcController`,
`DeployArcScaleSet`, `DeleteArcScaleSet`, and `DeleteArcController`; `core/gitlab/runner_manager/helm_deploy.py`
owns the Kubernetes-executor Helm manager lifecycle. Kubernetes scope handling and manager/workload callbacks retain
UID-based ownership. `core/gitlab/gitlab_runners.py` prepares `access_level` and reads selected protection back.

## Plan of Work

### CI15-M1: qualify the delivered PR-001 behavior (complete)

Completed across [PR #127](https://github.com/spyroot/ci-skills/pull/127), issue `#132`, and the live G-002
placement, protection, and borrowed-namespace matrix ([G-002 evidence][g002-evidence]).

### CI15-M1b: consumer project override (complete, PR #145)

Delivered in [PR #145](https://github.com/spyroot/ci-skills/pull/145) (`989e4a8`), with regression coverage in
`tests/python/test_ci15_project_name.py`.

### CI15-M2: Conda toolbox provisioning and qualification (complete, PR #177)

Delivered in [PR #177][conda-pr] (`f90ee57`) and qualified with the same Debian 12 toolbox on a Kubernetes-hosted
GitHub runner and a GitLab shell runner using nested Podman. See [qualifying jobs][conda-delivery].

### CI15-M3: fleet and Kubernetes executor slices (complete, PR #173 & PR #240)

PR-004 (`--executor shell|kubernetes`) shipped in [PR #173][executor-pr] (`e8944d3`) and ran [job 164449][executor-job].
PR-003 (repository-scoped ARC `--runner-mode persistent|ephemeral`) shipped in [PR #240][arc-pr] (`ea334c0`) and
passed G-004 replenishment across two sequential jobs ([G-004 evidence][g004-evidence]).

### CI15-M4: GitLab.com qualification (complete)

Verified `--gitlab public` (`[gitlab_public]`) for both shell and Kubernetes runner/manager lifecycles on GitLab.com
project `88575800` ([G-006 evidence][g006-evidence]).

## Concrete Steps

Working directory: repository root in the existing GitHub validation environment. Focused regression suite:

    python -W error -m pytest -q tests/python/test_ci15_contracts.py tests/python/test_runner_scope_lifecycle.py tests/python/test_github_arc.py
    python tools/render_manifest.py --check

| Variable Name | Type | Default / Required | Source / Scope | Description & Invariants |
| --- | --- | --- | --- | --- |
| `CI_SOURCE_SHA` | string | Required | [Workflow][workflow] | Exact candidate under validation |

| Pipeline / Job Name | Type / Trigger | Stage / Order | File Path | Required Inputs & Artifacts |
| --- | --- | --- | --- | --- |
| `validate` | PR/push/manual/scheduled | Parallel checks | [Workflow][workflow] | Candidate; validate evidence |
| `gate-ci-skills-endpoints` | Same workflow | Parallel checks | [Workflow][workflow] | Candidate; endpoint evidence |
| `test-install` | Same workflow | Parallel checks | [Workflow][workflow] | Candidate; package evidence |
| `mutation-focused` | Same workflow | Parallel checks | [Workflow][workflow] | Changed-module 100% mutation check |
| `required-result` | Same workflow | After required jobs | [Workflow][workflow] | Exact-candidate job evidence |

| Gate ID | Gate Type / Class | Pass Condition | Fail-Closed Condition | Producer / Owner |
| --- | --- | --- | --- | --- |
| `ci-skills/required` | Required CI | All required evidence | Missing/failed evidence | [Aggregator][aggregate] |
| CI15 acceptance | Phase proof | G-001 through G-007 proven | Original gaps remain | [Phase gates][phase-gates] |

## Validation and Acceptance

All seven CI15 gates (G-001 through G-007) are satisfied with recorded evidence on `main`:

- **G-001:** Catalog, parser, schema, and stdlib `--help` compatibility verified by `validate` and `test-install`.
- **G-002:** Placement, missing explicit namespace refusal, `--protected true|false|omitted` read-back and mismatch
  refusal, borrowed namespace preservation, and exact-owned cleanup verified live ([G-002 evidence][g002-evidence]).
- **G-003:** Debian 12 Conda toolbox verified on both GitHub (`141498628111`) and GitLab (`176173`) consumer jobs.
- **G-004:** Repository-scoped ARC (`--runner-mode ephemeral`, `chart 0.15.1`, `minRunners=0`, `maxRunners=1`) verified
  live across two sequential jobs with distinct runner names and Pod UIDs, repeat `NO_OP`, and full absence proof.
- **G-005:** Kubernetes executor (`--executor kubernetes`) verified live on [job 164449][executor-job] with accepted
  13m vs 10m teardown budget delta.
- **G-006:** GitLab.com (`--gitlab public`, project `88575800`) verified live for both shell and Kubernetes runner and
  manager lifecycles with documented external SaaS account identity-verification boundary on pipeline creation.
- **G-007:** Exact-head `ci-skills/required` passed on `PR #127`, `PR #145`, `PR #172`, `PR #173`, `PR #177`, and
  `PR #240` (run `52643799089`).

## Idempotence and Recovery

Use the shared scope resolver and UID-based ownership; retain the same selected identity across plan, apply and
cleanup. Preserve borrowed namespaces, borrowed ARC controllers, and successful persistent runners until explicit
confirmed deletion. After uncertainty, read existing state before creating or deleting again. Do not infer ownership
from a name.

## Artifacts and Notes

[PR #127](https://github.com/spyroot/ci-skills/pull/127) merged as `ff1fdc8` from head `370e23f` after
[workflow 41290533853](https://github.com/spyroot/ci-skills/actions/runs/41290533853), required status and
live-acceptance deployment `7470932025` passed. Independently installed source
`bcf7d598647d1f96f481f6e65265b039d09f1c21` had functional checksum
`17aa9701e833ed382f756d5267c26c76ee8fd2ffe5b17ce0b589accb9e33e2a9`.

[GitHub job 124801993929](https://github.com/spyroot/test-self-runner/actions/runs/41290977805/job/124801993929),
run `41290977805`, passed on persistent runner `2`. GitLab pipeline `5879`, job `73681`, passed on shell runner
`117` with actual Podman execution. Both used the selected consumer identity; setup repeats kept the same
native runner and workload IDs, and disposable resources were removed with independent absence checks.

### Historical Debian Conda proof

Installed revision `96602b5` built a digest-pinned plain Debian 12 image. The toolbox dependency list supplied
checksum-pinned Miniforge, and `spec.conda` created the Python 3.11 environment at `/opt/ci-skills/env`.
[GitHub job 137189577082][conda-github] passed on its Kubernetes-hosted runner and printed Conda 26.9.4 and the
environment's interpreter path. [GitLab job 131789][conda-gitlab] passed on its shell runner by running the Debian
image in nested Podman and asserting the environment prefix and Python version. Both temporary runner
registrations, namespaces and refs were verified absent; GitLab project CI returned to `disabled`.

### PR-002 qualification evidence

On installed revision `e2e70f9`, the Debian 12 toolbox ran Conda 26.9.4 and Python 3.11.18 at
`/opt/ci-skills/env/bin/python`. [GitHub job 141498628111][conda-delivery-github] and
[GitLab job 176173][conda-delivery-gitlab] (pipeline `22468`) passed. Independent reads found the temporary refs,
runners, namespaces, Pod and ConfigMap absent. Repeat Pod removal returned `NO_OP`, and GitLab CI returned to
`disabled`. [PR #177 evidence][conda-pr]

### G-002 matrix qualification evidence

Live matrix verification (`2026-12-28`) confirmed: missing explicit `--namespace` is rejected before mutation
(`BLOCKED` `selected_namespace_missing`) on both GitHub and GitLab; GitLab `--protected true` (`runner 155` ->
`ref_protected`), `--protected false` (`runner 156` -> `not_protected`), and omitted (`runner 157` ->
`not_protected`) match independent read-back; manager protection mismatches are rejected fail-closed
(`BLOCKED` `runner_protection_readback_mismatch`); borrowed namespace `ci15-g002-borrowed-ns`
(UID `ff2b2507-5aa0-41b3-884d-952a99e2c8b2`) is observed as `borrowed` / `preserved`, reused across ARC create
and delete, and preserved with identical UID (`DeleteGitHubNamespace` `NO_OP`). All temporary runners and the test
namespace were cleaned up and verified absent. See [asset inventory][assets].

### G-004 ARC qualification evidence

[PR #240][arc-pr] merged as `ea334c0` after [workflow 52643799089][arc-ci] passed 8/8 checks including 100.00%
`mutation-focused` across all 20 modules and 8/8 candidate live receipts (`b55f84f`, functional digest
`467c4bdc4aa82bdf400b07f0846e74797aa641a392837e42f635746554a3deff`). Live ARC qualification deployed run-owned
controller and scale set (`chart 0.15.1`, `minRunners=0`, `maxRunners=1`, namespace
`test-self-runner-ba441958eb55d9c71ff0`, `scale_set_uid: f5ce74d3-701e-4656-a338-4b8eff4edf6d`), confirmed repeat
create `NO_OP`, ran two sequential jobs on `spyroot/test-self-runner` —
[run 52202207343 / job 161426379686][arc-job-1] (`ci15-arc-smoke-runner-ndwr5`, Pod UID
`e48062c0-2835-41a9-a2de-9efc53e0f382`, `17s`) and
[run 52202269905 / job 161426579971][arc-job-2] (`ci15-arc-smoke-runner-dbrtc`, Pod UID
`5148318d-8418-4d19-a4ff-4c85b439c61f`, `18s`) with `0` post-job runner Pods — and confirmed `delete` (`APPLIED`),
repeat `delete` (`NO_OP`), and independent namespace/Helm/RBAC absence.

### G-006 GitLab.com qualification evidence

Installed candidates verified full `--gitlab public` lifecycles on GitLab.com `spyroot/test-self-runner`
(project `88575800`, instance `19.8.0-pre`) for both shell (`runner 62371432`, manager namespace
`test-self-runner-d3030dea2007f1064867`, `PASS`) and Kubernetes (`runner 62371804`, manager namespace
`test-self-runner-d31a7df5ce19c0db1086`, UID `1804c9cd-8f67-4c9b-81a7-c042cc3d71d4`, `PASS`) executors, followed by
clean deletion and independent `[]` runner absence read-back. `gitlab_pipeline.py start` returned GitLab.com
`HTTP 400` (`provider_400`) due to GitLab.com's external free-tier account identity-verification requirement
(accepted external provider boundary under DEC-CI15-04).

## Interfaces and Dependencies

Reuse `runner_identity.py`, `runner_options.py`, shared `runner_scope.py`, Kubernetes `RunScope`/`ResourceSet`,
`core/helm/native.py`, `core/github/arc.py`, manager/workload callbacks, and existing toolbox interfaces.

[conda-pr]: https://github.com/spyroot/ci-skills/pull/177
[conda-delivery]: #pr-002-qualification-evidence
[conda-delivery-github]: https://github.com/spyroot/test-self-runner/actions/runs/46311474430/job/141498628111
[conda-delivery-gitlab]: https://gitlab.dcloud.run/hott/test-self-runner/-/jobs/176173
[conda-ci]: https://github.com/spyroot/ci-skills/actions/runs/46317706376
[executor-pr]: https://github.com/spyroot/ci-skills/pull/173
[executor-job]: https://gitlab.dcloud.run/hott/test-self-runner/-/jobs/164449
[executor-ci]: https://github.com/spyroot/ci-skills/actions/runs/46275636647
[arc-pr]: https://github.com/spyroot/ci-skills/pull/240
[arc-ci]: https://github.com/spyroot/ci-skills/actions/runs/52643799089
[arc-job-1]: https://github.com/spyroot/test-self-runner/actions/runs/52202207343/job/161426379686
[arc-job-2]: https://github.com/spyroot/test-self-runner/actions/runs/52202269905/job/161426579971
[g002-evidence]: #g-002-matrix-qualification-evidence
[g004-evidence]: #g-004-arc-qualification-evidence
[g006-evidence]: #g-006-gitlabcom-qualification-evidence
[conda-proof]: #historical-debian-conda-proof
[conda-github]: https://github.com/spyroot/test-self-runner/actions/runs/45016413118/job/137189577082
[conda-gitlab]: https://gitlab.dcloud.run/hott/test-self-runner/-/jobs/131789
[phase]: ../../phases/CI15-RUNNER-WORKFLOWS.md
[phase-gates]: ../../phases/CI15-RUNNER-WORKFLOWS.md#gates
[workflow]: ../../../.github/workflows/validate.yml
[aggregate]: ../../../tools/ci_required_result.py
[baseline]: #artifacts-and-notes
[assets]: ../../2026-10-31/live-smoke-inventory.md
