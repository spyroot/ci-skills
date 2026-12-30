# Operator-allocated live smoke assets

This is the shared inventory for live smoke and behavioral tests across phases. The operator approved these
allocations on 2026-10-31. All four authorities—Harbor, GitLab, GitHub and Kubernetes—are resolved at runtime
from the selected `target.toml`; the default location is `~/.ci-skills/target.toml`.

Allocation is permission to use the listed assets within the rules below. It is not evidence that a planned
repository exists or that a capability has passed. Update this inventory after verified allocation, recording
native IDs and the verification date before another phase reuses the asset.

## Reusable pairs

The name in the first column must match on GitHub and GitLab. `dcloud` is the GitLab whose `url` the selected
target holds in `[gitlab_private]`, read with `--gitlab private` or no option. The GitLab.com row is read through
`[gitlab_public]` with `--gitlab public`; its `url` in the selected target names GitLab.com. The table keys carry no
other meaning. Provider URLs and credentials remain runtime inputs.

| Pair / purpose | GitHub allocation | GitLab allocation | State |
| --- | --- | --- | --- |
| `test-self-runner` / self-hosted runners | `spyroot/test-self-runner` | dcloud `hott/test-self-runner` | Allocated |
| `test-k8s-agent` / project Agent access | `spyroot/test-k8s-agent` | dcloud `hott/test-k8s-agent` | Planned |
| `test-mirror-push` / GitLab → GitHub | `spyroot/test-mirror-push` | dcloud `hott/test-mirror-push` | Qualified |
| `test-self-runner` / GitLab.com | Runner repository above | GitLab.com `spyroot/test-self-runner` | Allocated |

Prepare each pair only when its scenario is ready:

- Rename `spyroot/test_project_creation_macos_clean` to `spyroot/test-self-runner`.
  Preserve GitHub repository ID `1344617680` and its history.
- Rename `spyroot/builder_phase1_live_linux_20260824` to `spyroot/test-k8s-agent`.
  Preserve GitHub node ID `R_kgDOUCnwrQ` and record its numeric repository ID during preflight.
- Create the three private dcloud projects and the empty private GitLab.com project listed above.
- Create the private GitHub `test-mirror-push` repository through CI-14's create-if-absent scenario,
  verify ref synchronization and subsequent reuse/no-op behavior, then remove only that run-created repository ID.
  The operator approved this disposable destination on 2026-11-01; retain its GitLab source. Remove the run-created
  GitLab mirror configuration first, verify both objects absent, and repeat cleanup once without another deletion.
  Stop if either object was already present or its identity differs. This permits one bounded qualification when
  candidate evidence requires renewal; it does not authorize automatic reruns or another repository name.

The rename candidates were inspected during planning on 2026-10-31: README-only content, no registered
runners, workflows or webhooks. Recheck those facts immediately before renaming. If their usage or identity
has changed, stop that allocation and reconcile it; do not choose another repository automatically.

After allocation, names and purposes are locked across phases. Record both the old and new name for a rename.
Missing retained repositories, changed IDs or unexpected names must stop preparation, not trigger silent recreation.
The disposable mirror destination is expected absent only after its recorded cleanup.
Reserve `test-mirror-pull` for later work; do not allocate it for CI-14/CI-15 closure.

## Protected existing assets

These assets remain reusable in their existing roles. Different GitHub and GitLab names do not establish a mirror pair.
IDs recorded during planning or earlier receipts must be read back before use; they are not fresh live evidence.

| Asset | Recorded identity / role | Rule |
| --- | --- | --- |
| GitHub `spyroot/ci-skills-selfhosted-smoke-20261011` | Repository `1414527179`; runner smoke | Preserve; no rename |
| dcloud `hott/test` | Project `123`; existing general GitLab test bench | Preserve; no rename |
| dcloud `hott/ci-skills-runner-proof` | Historical project `124`; runner assignment | Preserve; verify before reuse |
| GitHub `spyroot/test_project_creation_linux` | Historical repository `1344490288`; access fixture | Preserve |
| GitHub `spyroot/test_project_creation_macos` | Existing project-preflight workflow | Preserve |
| GitHub `spyroot/pr-coordinator-dispatch-smoke` | Existing cross-project dispatch fixture | Preserve |
| GitHub `spyroot/ci-skills` | Delivery repository | Normal PR CI only; no consumer smoke mutations |
| dcloud `hott/isovalent` | Historical diagnostic target | Preserve; not disposable |

Preserve all unallocated pre-existing repositories. General repository cleanup is a separate task.

## Supporting authorities

| Authority | Runtime input | Reuse and ownership |
| --- | --- | --- |
| Harbor | `[harbor]` | Resolve immutable digests; preserve borrowed images and repositories |
| GitLab | `[gitlab_private]`/`[gitlab_public]`, `--gitlab` | Verify host, identity, project ID and permissions |
| GitHub | `[github]` and existing authentication | Verify repository ID, runner routing and possible charges |
| Kubernetes | `[kubernetes]` | Verify context/server; preserve borrowed namespaces, controllers and credentials |

Known retained Harbor assets include `hott/ci13-runner-toolbox` and `hott/go-golangci-toolbox`.
`hott/ci13-chain-proof` appears in historical evidence. Verify current state before reuse; never infer
that an image or namespace is disposable from its name. Build each required toolbox variant once and reuse
its immutable digest across applicable scenarios.

## Run budget and cleanup

All listed allocations are authorized for live smoke and behavioral testing with these constraints:

- One active run per fixture. Record candidate identity, scenario, created native IDs/UIDs and dispatch IDs.
- No scheduled smoke, automatic full reruns, repeated repository allocation or unrequested matrix expansion.
- Inspect potentially billable GitHub Actions routing before dispatch. Do not introduce paid capacity,
  upgrades, caches or artifact storage without separate approval.
- ARC qualification uses `minRunners=0`, `maxRunners=1` and exactly two sequential jobs. Each job has a
  two-minute limit; observation stops after 20 minutes.
- Poll sequentially, normally at least 30 seconds apart. Back off unchanged state, honor rate-limit headers
  and bound each scenario's reads and deadline.
- Reconcile uncertain writes before retrying. A rerun must identify the failed scenario and the changed cause.
- Collect evidence first. Remove only disposable resources created and owned by that run, in dependency order.
  Match native IDs and Kubernetes UIDs with ownership records; never delete by name prefix alone.
- Preserve reusable repositories and all borrowed resources. Verify disposable-resource absence independently,
  then repeat cleanup once to prove idempotency.
- Failed or interrupted cleanup blocks another allocation until recorded leftovers are reconciled.

## Delivery coverage

| Requirement | Implementation / asset owner | Gate | Observed status |
| --- | --- | --- | --- |
| Stable paired names | Reusable pairs above | ID/name preflight and inventory read-back | Allocations planned |
| Preserve working fixtures | Protected assets above | Before/after identity read-back | Required |
| Runtime selection | Instance tables, `--gitlab` | Host/instance isolation | PR #141; legacy read until TD-11 |
| Bounded execution | Dispatcher and job limits | Dispatch IDs, limits and pacing | Approved; execution unclaimed |
| Owned cleanup | Resource lifecycle handling | ID/UID match, absence and repeated cleanup | Required for every run |

## Mirror qualification read-back — 2026-11-01

Candidate `bcf7d59` created private GitHub repository `1441633602` and GitLab mirror `15` for retained GitLab project
`261`, `hott/test-mirror-push`. Both branch and tag refs matched; a confirmed repeat returned NO_OP without mutation.
Cleanup removed only those two run-created IDs, proved both absent by independent native reads, and repeated once
without another deletion. The source and its `main`/`smoke-seed` refs remain present; source CI stays disabled.
No consumer Actions job or GitLab pipeline was dispatched. Original receipts are selected in
`tests/acceptance/candidate/`; the NO_OP copy includes separately captured cleanup observations.

### Unrecorded destination leftover — 2026-11-06

GitHub `spyroot/test-mirror-push` existed as repository `1442655376`, private, created `2026-11-02T07:40:01Z`, holding
branch `main` and tag `smoke-seed` at `aafe5d50bbe4a1884b7b4f86668651e9ddbd5222`; GitLab project `261` had no remote
mirror. No tracked record names who created it; it was created 16 minutes after the last PR #138 commit
(`12ddee8`), which suggests an unrecorded #138 run (inference, not a record). Identity was checked at
`2026-11-06T01:33:33Z`; it was present. A delete attempt during receipt renewal sent no request. By
`2026-11-06T01:35:52Z` both `repos/spyroot/test-mirror-push` and `repositories/1442655376` returned 404, and a second
read at `01:36:27Z` returned `RESOURCE_NOT_FOUND` for both. Who deleted it is not recorded.

### Mirror qualification read-back — 2026-11-06

Candidate `931b188` (installed copy digest `78c36437`) ran the one bounded qualification for issue #133 with
`tools/qualify_mirror.py --apply`. It created private GitHub repository `1447750315` and GitLab mirror `17` for
retained source `261`, `hott/test-mirror-push`; both seed refs (`main`, `smoke-seed` at `aafe5d50`) matched, a wrong
confirmation was BLOCKED without mutation, and the confirmed repeat was NO_OP. Cleanup deleted mirror `17` and
repository `1447750315` (HTTP 204 each), read both absent by name and by ID, and repeated once with no further
DELETE (`2026-11-06T02:40:25Z`). An independent read at `02:40:34Z` returned `RESOURCE_NOT_FOUND` by name and by ID
and no remote mirror on `261`. Selected receipts are in `tests/acceptance/candidate/`; the `bcf7d59` receipts moved
to `tests/acceptance/historical/pre-gitlab-private-public/`.

After that cleanup, we restored `spyroot/test-mirror-push`, the repository the selected target's `[github]` table
names, at the team's request for shared use: repository `1447753892`, private, created `2026-11-06T02:43:05Z`, with
`main` and tag `smoke-seed` at `aafe5d50bbe4a1884b7b4f86668651e9ddbd5222` pushed from GitLab `261`. Both refs were
read back at `02:43:56Z`. The access receipt in `tests/acceptance/candidate/access.json` was captured with it present.

The restored `spyroot/test-mirror-push` (`1447898875`) blocked the next qualification with `destination_present`.
The operator resolved this conflict on 2026-11-11: retire that exact ID and keep the same-name GitHub destination
disposable. The retained GitHub access fixture is `spyroot/test-self-runner` (`1344617680`). Preserve GitLab source
`261`; the mirror destination stays absent after recorded cleanup, with no restoration or automatic rerun.

### Mirror qualification read-back — 2026-11-06, PR #142 head `fa7063c`

At the team's request we deleted the restored repository `1447753892` so the bounded qualification could run on the
head of the follow-up pull request #142. A read at `2026-11-06T06:05:43Z` showed it private, created
`2026-11-06T02:43:05Z`, with `main` and `smoke-seed` at `aafe5d50`; `DELETE repos/spyroot/test-mirror-push` returned
204; at `06:05:59Z` both `repos/spyroot/test-mirror-push` and `repositories/1447753892` returned 404, and a second
read at `06:06:18Z` returned `RESOURCE_NOT_FOUND` by name and by ID with no remote mirror on `261`.

Candidate `fa7063c` (installed copy digest `63bdb745`) then ran `tools/qualify_mirror.py --apply`, run
`bug133-mirror-20261106-fa7063c`. It created private GitHub repository `1447896555` and GitLab mirror `18` for
retained source `261`; both seed refs matched; a wrong confirmation returned BLOCKED `mirror_plan_mismatch` without
mutation; the confirmed repeat was NO_OP. Cleanup deleted mirror `18` and repository `1447896555` (HTTP 204 each),
read both absent by name and by ID, and repeated once with no further DELETE (`2026-11-06T06:10:00Z`). An independent
read at `06:10:07Z` returned `RESOURCE_NOT_FOUND` by name and by ID and no remote mirror on `261`. The `931b188`
receipts moved to `tests/acceptance/historical/pre-gitlab-private-public-followup/`.

After that cleanup, we restored `spyroot/test-mirror-push` again at the team's request for shared use: repository
`1447898875`, private, created `2026-11-06T06:10:37Z`, with `main` and tag `smoke-seed` at `aafe5d50` pushed from
GitLab `261`. Both refs read back at `06:11:10Z` and again at `06:11:31Z`. The `fa7063c` install then captured the
access receipt with the repository present (PASS on GitHub, GitLab and Kubernetes and on five live checks), and
`tools/check_live_acceptance.py --root . --no-aggregate --receipts tests/acceptance/candidate` returned PASS with
functional digest `5e988fb7` and `problems: []`.

The earlier `6f9f1da` qualification remains unchanged under `tests/acceptance/historical/pre-mirror-owned-id/`.
The `1f2b6f5` qualification remains in the merged CI-14 history. The prior `ae47632` originals remain unchanged under
`tests/acceptance/historical/pre-ci15-build-retention/`. The renewed `bcf7d59` run verifies the corrected runner
candidate with the same retained source and creation-ID checks; it does not allocate another retained repository.

## GitLab.com runner project allocation — 2026-11-06

GitLab.com `spyroot/test-self-runner` is project `88575800`, owner namespace `spyroot` (user `38452341`), private and
empty. It was absent at `2026-11-06T01:19:57Z` (`ci-api get --gitlab public`, `RESOURCE_NOT_FOUND`), created at
`01:20:18Z` with `POST /projects` (`visibility=private`, no README), and read back at `01:20:26Z` through the same
installed `ci-api --gitlab public`. It is retained across phases; only run-owned resources in it are disposable.

## Issue #133 smoke objects — 2026-11-06

The issue #133 live smoke created one issue per GitLab instance with `gitlab_issue.py open-bug`, read each back
independently, and repeated the confirmed apply as NO_OP. Both issues are retained as smoke records:

- dcloud `hott/test` (project `123`): issue iid `38`, id `523`, opened `2026-11-06T02:00:09Z`.
- GitLab.com `spyroot/test-self-runner` (project `88575800`): issue iid `1`, id `209352261`, opened
  `2026-11-06T02:00:15Z`.

## Runner baseline support allocation

The runner smoke's runtime ToolboxSpec defines build namespace and app `test-self-runner-toolbox`, and Harbor
repository `test-self-runner-toolbox` under the runtime-selected project. Build this one image with checksum-pinned
GitHub runner/CLI archives and runtime root `/opt/actions-runner`; retain its namespace, BuildConfig and immutable
image for later phases. Reuse the existing GitLab shell-runner toolbox. Each provider's single consumer job has a
two-minute limit and manual-only routing; configuration pushes must not execute a job.

The GitHub rename retained repository ID `1344617680` and its existing history. The private dcloud project is `262`.
These repositories are retained across phases; only run-owned runner registrations and workloads are disposable.

The retained support namespace UID is `7ae80f69-fa57-4cc4-8be7-c80ac05ccbec`; its BuildConfig UID is
`7e695883-88eb-4ffd-af61-b81856556a84`. The verified image is
`sha256:567b6f13bb9d658bf8a917b395f728515c428c1d799a39a84900dc2c4a6c34b1`.
The namespace was allocated by this smoke run for retention across phases. Reuse this image digest; the initial
image lacked libicu and is not qualified. The one corrected build passed after exact-image dependency reproduction.

### Mirror qualification read-back — 2026-11-11, cleanup-repeat candidate `8230363`

After fresh identity/ref read-back, the operator-authorized retirement removed repository `1447898875`; independent
name/ID absence and a delayed repeat passed. One installed-candidate qualification then created repository
`1453643750` and GitLab mirror `20`, verified both seed refs, rejected a wrong confirmation and returned NO_OP on
repeat. Exact-owned cleanup removed both new IDs, independently proved absence and repeated without another delete.
GitLab source `261`, its refs and disabled CI were preserved. No consumer Actions job or GitLab pipeline ran.
The selected access receipt uses retained `spyroot/test-self-runner`; prior candidate receipts are preserved under
`tests/acceptance/historical/pre-ci15-cleanup-repeat/`.

### Issue #151 merge request description smoke — 2026-11-21, candidate `a46f295` (superseded)

Superseded by the `ff5aa48` run below: `a46f295` was rebased onto `main` `989e4a8` and is not on the branch. The
installed candidate `a46f295` (digest `a4b58db7`) ran `gitlab_mr.py create --description-file` on dcloud `hott/test`
(project `123`), run `issue151-20261121225221`. `gitlab_repository.py commit` created run-owned branches
`ci-skills/issue151-20261121225221` (commit `0a2f900d`) and `ci-skills/issue151-20261121225221-empty` (commit
`09a24981`) from the default branch, with `[skip ci]` commit messages. Push pipelines `15313` and `15316` read
`skipped`; merge-request pipeline `15318` for `!5` read `skipped` before cleanup and returned 404 after `!5` was
deleted. No merge-request pipeline was read for `!4` before its deletion. MR `!4` (id `1451`) was created from a
270-byte Markdown file. An independent read returned the same text minus its terminal newline (269 bytes). The repeated
apply returned NO_OP, and an apply confirmed with the earlier digest after a file edit returned BLOCKED
`confirm_plan_mismatch_rerun_dry_run` without a write. MR `!5` (id `1452`) was created from an empty file, and GitLab
read back `""`. Cleanup re-read each identity, then deleted MRs `!4` and `!5` and both branches (HTTP 204 each). At
`2026-11-21T23:13:46Z` an independent read returned `RESOURCE_NOT_FOUND` for both MRs and showed neither branch. A
repeated cleanup sent no DELETE. Open MRs `!1`–`!3` and the other branches were unchanged.

### Mirror qualification read-back — 2026-11-21, issue #151 candidate `a46f295` (superseded)

Superseded by the `ff5aa48` qualification below; the `a46f295` receipts were not kept because that commit is not on the
branch. GitHub `spyroot/test-mirror-push` was absent and source `261` had no remote mirror, with `main` and `smoke-seed`
at `aafe5d50`, at `2026-11-21T23:14:54Z`. One installed-candidate qualification, run `issue151-mirror-20261121-a46f295`,
created repository `1467035373` and GitLab mirror `27`. It verified both seed refs, rejected a wrong confirmation and
returned NO_OP on repeat. Cleanup reported `PASS_INDEPENDENT_ABSENCE_AND_REPEAT`; at `2026-11-21T23:19:05Z` GitHub
returned 404 by name and by ID and source `261` had no remote mirror. The access receipt was captured from the same
install.

### Issue #151 merge request description smoke — 2026-11-22, candidate `ff5aa48`

The installed candidate `ff5aa48` (digest `d50e7afb`), rebased onto `main` `989e4a8`, ran
`gitlab_mr.py create --description-file` on dcloud `hott/test` (project `123`), run `issue151-20261122004650`.
`gitlab_repository.py commit` created run-owned branches `ci-skills/issue151-20261122004650` (commit `f98ebed8`) and
`ci-skills/issue151-20261122004650-empty` (commit `693bd236`) from the default branch, with `[skip ci]` commit
messages. For `f98ebed8`, push pipeline `15633` and merge-request pipeline `15645` read `skipped` before cleanup. For
`693bd236`, two reads before cleanup returned no pipeline. The plan listed `description` in `fields` and its output
held no description text. MR `!6` (id `1471`) was created from a 270-byte Markdown file. An independent read returned
the same text minus its terminal newline (269 bytes). The repeated apply returned NO_OP, and an apply confirmed with
the earlier digest after a file edit returned BLOCKED `confirm_plan_mismatch_rerun_dry_run` without a write. MR `!7`
(id `1476`) was created from an empty file, and GitLab read back `""`. Cleanup re-read each identity, then deleted MRs
`!6` and `!7` and both branches (HTTP 204 each). At `2026-11-22T00:49:01Z` an independent read returned
`RESOURCE_NOT_FOUND` for both MRs and showed neither run branch. A repeated cleanup sent no DELETE. Open MRs `!1`–`!3`
were unchanged.

### Mirror qualification read-back — 2026-11-22, issue #151 candidate `ff5aa48`

One installed-candidate qualification, run `issue151-mirror-20261122-ff5aa48`, created repository `1467093241` and
GitLab mirror `29` from source `261` with `main` and `smoke-seed` at `aafe5d50`. The applied sync read back verified, a
wrong confirmation returned BLOCKED `mirror_plan_mismatch`, and the repeat returned NO_OP. Cleanup reported
`PASS_INDEPENDENT_ABSENCE_AND_REPEAT`; at `2026-11-22T01:10:21Z` GitHub returned 404 by ID and by name, source `261`
listed no remote mirror, and mirror `29` returned 404. The access receipt was captured from the same install at
`2026-11-22T01:08:32Z`. Two earlier `access_check` runs from this install, at `00:58Z`, returned BLOCKED only because
`event_trace` timed out reading `events_v1`; the `a46f295` install passed at `01:01Z`, and both installs passed back to
back at `01:04Z` and `01:06Z`, with `events.py`, `live.py` and `cli.py` unchanged between them. The receipts superseded
here are `main`'s `e9c6608` set, preserved under `tests/acceptance/historical/pre-issue151-mr-description/`.

### Mirror qualification read-back — 2026-11-22, issue #149 candidate `5db056f`

Candidate `5db056f` is the issue #149 branch merged with the #158 head `2d39da3`. One installed-candidate
qualification, run `pr157-mirror-20261122-5db056f`, created repository `1467484939` and GitLab mirror `33` from source
`261` with `main` and `smoke-seed` at `aafe5d50`. The applied sync read back verified, a wrong confirmation returned
BLOCKED `mirror_plan_mismatch`, and the repeat returned NO_OP. Cleanup reported `PASS_INDEPENDENT_ABSENCE_AND_REPEAT`;
at `2026-11-22T11:26:17Z` GitHub returned 404 by ID and by name, mirror `33` returned 404, and source `261` listed no
remote mirror. The access receipt was captured from the same install at `2026-11-22T11:23:08Z`. The receipts
superseded here are the #158 `ff5aa48` set, preserved under `tests/acceptance/historical/pre-issue149-ci-api-selection/`,
and this branch's earlier `857070e` set (repository `1467450060`, mirror `32`), preserved under
`tests/acceptance/historical/pre-issue149-158-integration/`.

### Mirror qualification read-back — 2026-11-22, guarded image adoption candidate `e0c93c6`

Candidate `e0c93c6` is the guarded image adoption branch merged with `main` `00a32b4` and the issue #149 head
`9ce2d7b`. One installed-candidate qualification, run `pr147-mirror-20261122-e0c93c6`, created repository
`1467491120` and GitLab mirror `34` from source `261` with `main` and `smoke-seed` at `aafe5d50`. The applied sync read
back verified, a wrong confirmation returned BLOCKED `mirror_plan_mismatch`, and the repeat returned NO_OP. Cleanup
reported `PASS_INDEPENDENT_ABSENCE_AND_REPEAT`; at `2026-11-22T11:33:46Z` GitHub returned 404 by ID and by name, mirror
`34` returned 404, and source `261` listed no remote mirror. The access receipt was captured from the same install at
`2026-11-22T11:29:18Z`. The issue #149 `5db056f` set it supersedes is preserved under
`tests/acceptance/historical/pre-guarded-image-adoption-at-5db056f/`.

### Mirror qualification read-back — 2026-11-22, runner cleanup confirmation candidate `77f2565`

Candidate `77f2565` is the runner cleanup confirmation branch merged with `main` `df6994f` and the guarded image
adoption head `30f11bc`. One installed-candidate qualification, run `pr148-mirror-20261122-77f2565`, created
repository `1467496859` and GitLab mirror `35` from source `261` with `main` and `smoke-seed` at `aafe5d50`. The
applied sync read back verified, a wrong confirmation returned BLOCKED `mirror_plan_mismatch`, and the repeat returned
NO_OP. Cleanup reported `PASS_INDEPENDENT_ABSENCE_AND_REPEAT`; at `2026-11-22T11:40:54Z` GitHub returned 404 by ID and
by name, mirror `35` returned 404, and source `261` listed no remote mirror. The access receipt was captured from the
same install at `2026-11-22T11:36:36Z`. The `e0c93c6` set it supersedes is preserved under
`tests/acceptance/historical/pre-runner-cleanup-confirmation/`.

### GitLab Agent series and mirror read-back — 2026-11-22, CI14 Agent candidate `ea09ff7`

Candidate `ea09ff7` is the CI14 Agent branch merged with `main` `96602b5` and the runner cleanup confirmation head
`857ae1f`. One installed-candidate qualification, run `pr154-mirror-20261122-ea09ff7`, created repository `1467518714`
and GitLab mirror `36` from source `261` with `main` and `smoke-seed` at `aafe5d50`. The applied sync read back
verified, a wrong confirmation returned BLOCKED `mirror_plan_mismatch`, and the repeat returned NO_OP. Cleanup reported
`PASS_INDEPENDENT_ABSENCE_AND_REPEAT`; at `2026-11-22T12:13:20Z` GitHub returned 404 by ID and by name, mirror `36`
returned 404, and source `261` listed no remote mirror. The access receipt was captured at `2026-11-22T12:02:48Z`.

The same install ran the Agent series on dcloud `hott/test` (project `123`), run `afa99f3a4db54fe1a4602057c5c65ca5`.
`connect` registered Agent `11` (`test`) and installed release `test-agent-fd1a7cb3d85eddb5` in namespace
`test-fd1a7cb3d85eddb510a4` (APPLIED, `12:08:47Z`). Repeating the apply with the first digest returned BLOCKED
`confirm_plan_mismatch_rerun_live_plan` without a write; a new live plan for the same run applied as NO_OP. The three
proof files in the install were byte-identical to branch `ci-agent-access-proof` (commit `5d9b88f8`), so pipeline
`16261` ran there with the run's eight variables; job `132233` (runner tag `pr-coordinator-mirror-fixtures`) succeeded
and `verify` returned VERIFIED. `delete` returned APPLIED and its repeat NO_OP; the attached cleanup record reports
`PASS_INDEPENDENT_ABSENCE_AND_REPEAT`. At `2026-11-22T12:23:05Z` project `123` listed no cluster Agents, Agent `11`
returned 404, the namespace returned NotFound, and Helm listed no release by that name. The receipts superseded here are
this branch's `36f9e94` set, preserved under `tests/acceptance/historical/pre-ci14-agent-main-integration/`, and the
`77f2565` set, preserved under `tests/acceptance/historical/pre-ci14-agent-series-at-77f2565/`.

### Mirror qualification read-back — 2026-11-22, runner cleanup confirmation candidate `22ce1d8`

Candidate `22ce1d8` is the runner cleanup confirmation branch merged with `main` `215b8ef` (#147). One
installed-candidate qualification, run `pr148-mirror-20261122-22ce1d8`, created repository `1467651923` and GitLab
mirror `40`, returned NO_OP on repeat and deleted both (`PASS_INDEPENDENT_ABSENCE_AND_REPEAT`); at
`2026-11-22T16:27:06Z` GitHub returned 404 by ID and source `261` listed no remote mirror. The first `access_check`
from this install was BLOCKED only by `event_trace`; the rerun passed and is the receipt (`2026-11-22T16:25:56Z`). The
`main` `3ebe9ba` set is preserved under `tests/acceptance/historical/pre-runner-cleanup-confirmation-at-3ebe9ba/` and
this branch's `77f2565` set under `tests/acceptance/historical/pre-runner-cleanup-main-integration/`.

### GitLab Agent series and mirror read-back — 2026-11-22, CI14 Agent candidate `238ab84`

Candidate `238ab84` is the CI14 Agent branch with `RUN_SCOPE_KIND_INVALID` (`fae0cc9`) merged with the runner cleanup
confirmation head `14961dd`, which carries `main` through #147. One mirror qualification, run
`pr154-mirror-20261122-238ab84`, created repository `1467758933` and GitLab mirror `44`, returned NO_OP on repeat and
deleted both; at `2026-11-22T16:37:12Z` GitHub returned 404 by ID and source `261` listed no remote mirror. The access
receipt was captured at `2026-11-22T16:30:54Z`. The Agent series on `hott/test`, run `4b30ebdb503d4c90a43819b3fd983385`,
connected Agent `12` in namespace `test-dd83de40632438857213` (APPLIED, then NO_OP after a new live plan), verified CI
access from job `134109` in pipeline `16490` on branch `ci-agent-access-proof` (the three proof files are byte-identical
to the install), and deleted it (APPLIED, then NO_OP with the attached cleanup record). At `2026-11-22T16:46:04Z`
project `123` listed no cluster Agents and the namespace returned NotFound. The `ea09ff7` set is preserved under
`tests/acceptance/historical/pre-ci14-agent-at-ea09ff7/` and the `22ce1d8` set under
`tests/acceptance/historical/pre-ci14-agent-series-at-22ce1d8/`.

### GitLab Agent series and mirror read-back — 2026-11-22, CI16 OLM candidate `fd2d49a`

Candidate `fd2d49a` is the CI16 OLM branch (#162) merged with `main` `1ad150e` (`80e0a46`), with the ruff SIM102 fix
(`29f02be`) and the pydoclint docstring fix. The access receipt was captured at `2026-11-22T21:01:59Z`. The first mirror
qualification, run `pr162-mirror-20261122-fd2d49a`, created repository `1467987884` and GitLab mirror `47`, removed the
mirror, and stopped BLOCKED with `destination_identity_changed` before deleting the repository: the path
`spyroot/test-mirror-push` returned a different repository ID, which matches a concurrent run on the same fixture path;
it is not a receipt. The rerun, `pr162-mirror-20261122-fd2d49a-r2`, created repository `1467998784` and mirror `49`,
returned NO_OP on repeat and deleted both (`PASS_INDEPENDENT_ABSENCE_AND_REPEAT`). The Agent series on `hott/test`, run
`12e9b4765edb4c09a496a4ecd0894a64`, connected Agent `15` in namespace `test-be4c3749c86d29296361` (APPLIED, then NO_OP
after a new live plan), verified CI access from job `136198` in pipeline `16804` on branch `ci-agent-access-proof` (the
three proof files are byte-identical to the install), and deleted it (APPLIED, then NO_OP with the attached cleanup
record). At `2026-11-22T21:22:34Z` Agent `15` returned 404, its namespace returned NotFound, source `261` listed no
remote mirror, and repositories `1467998784` and `1467987884` returned 404 by ID. An earlier full series from `80e0a46`
(Agent `14`, namespace `test-7cd7f6cefe261219ce86`, job `135871`; mirror run with repository `1467953872` and mirror
`46`) passed and was cleaned up the same way; its receipts are not kept because the pydoclint fix changed
`ci-skills/lib`. The `238ab84` set from `main` is preserved under `tests/acceptance/historical/pre-ci16-olm-at-238ab84/`
and this branch's `62ef623` set under `tests/acceptance/historical/pre-ci16-olm-main-integration/`.

## CI15 Debian Conda toolbox read-back — 2026-11-22

Installed revision `96602b5` built `ci15-conda-debian` from the immutable
`debian:bookworm-slim` base (digest
`sha256:734a72b3d6142a71993b4bc580ca01d8ca687f77a2c422d96a961d3376b179bc`).
The [ToolboxSpec](../../ci-skills/schemas/toolbox.schema.json) declared Miniforge `26.9.4-2`
as a checksum-verified `dependencies[].linux` installer that runs when `conda` is absent.
Its `spec.conda` selected a Python 3.11 environment at `/opt/ci-skills/env`.

The installed `toolbox.py create` command built and read back Harbor digest
`sha256:d74ec415ece4d314e91e7fec4ff8b0117207b895efa53ba5b9ad57aceebcb01d`.
The installed `prepare_tool_pod.py prepare` command ran that exact digest and read back
Debian 12, UID 1001, Conda 26.9.4, and Python 3.11.18 at `/opt/ci-skills/env/bin/python`.
An independent native read matched the Pod image digest and verified the temporary Build
and build Secret were absent. The build namespace, BuildConfig and immutable image are retained
for the CI15 consumer tests. The retained namespace UID is
`5d56573b-148e-44e1-99fe-8369683a0819`, and the BuildConfig UID is
`20063746-ff5b-4a44-becd-8b3e559020d9`.

The installed `prepare_tool_pod.py remove` command removed the run's Pod, ConfigMap and
namespace. Independent reads confirmed all three absent and the same build configuration
retained. Repeating removal returned `NO_OP`.

[CI15 G-003](../phases/CI15-RUNNER-WORKFLOWS.md#gates) consumer jobs passed on the two allocated
fixtures. GitLab project `262`, pipeline `16199`, ran job `131789` on dedicated runner `134`.
The job ran the verified Debian image in nested Podman and passed the environment assertions.
Project CI returned to `disabled`; the runner, manager namespace and temporary ref were absent.

[GitHub job 137189577082](https://github.com/spyroot/test-self-runner/actions/runs/45016413118/job/137189577082)
ran on self-hosted runner `22`. Its toolbox extended the same Conda image with the Actions runner
and GitHub CLI, yielding digest
`sha256:2c1db33d6e8ad6814a547cf82c3aefcc09d498dc36d2dd66c37f5c4b09a6a0cd`.
The job printed Conda 26.9.4 and `/opt/ci-skills/env/bin/python`.
The runner, workload namespace and temporary workflow ref were removed and read back absent.

## PR #236 GitLab combos live read-back — 2026-12-27

Installed candidate `b47c971` ([PR #236](https://github.com/spyroot/ci-skills/pull/236), CI run `52231499541`)
verified all five composable GitLab read/plan verbs (`gitlab_pipeline.py list`, `gitlab_pipeline.py triage`,
`gitlab_job.py trace`, `gitlab_mr.py audit`, and `gitlab_milestone.py close-out --live-plan`) live against
dcloud `hott/test` (project `123`) and `spyroot/test-mirror-push` / `hott/test-mirror-push` (project `261`) alongside
a full 8/8 candidate live-acceptance receipt refresh.

## CI15 G-004 GitHub ARC ephemeral runner read-back — 2026-12-28

Installed candidate for [PR #240](https://github.com/spyroot/ci-skills/pull/240) (merged as `ea334c0`, CI run
`52643799089`) verified repository-scoped ARC (`--runner-mode ephemeral`, chart `0.15.1`, `minRunners=0`,
`maxRunners=1`) on `spyroot/test-self-runner`:

- Created owned controller (`gha-runner-scale-set-controller`) and scale set in namespace
  `test-self-runner-ba441958eb55d9c71ff0` (`scale_set_uid: f5ce74d3-701e-4656-a338-4b8eff4edf6d`).
- Confirmed repeat `create` returned `NO_OP` at revision `1` for both controller and scale set.
- Dispatched two sequential consumer jobs proving automatic replenishment with distinct runner names and Pod UIDs
  and zero leftover runner Pods:
  - [Run 52202207343 / job 161426379686](https://github.com/spyroot/test-self-runner/actions/runs/52202207343/job/161426379686):
    `success` in `17s`, runner `ci15-arc-smoke-runner-ndwr5`, Pod UID `e48062c0-2835-41a9-a2de-9efc53e0f382`,
    post-job Pods `0`.
  - [Run 52202269905 / job 161426579971](https://github.com/spyroot/test-self-runner/actions/runs/52202269905/job/161426579971):
    `success` in `18s`, runner `ci15-arc-smoke-runner-dbrtc`, Pod UID `5148318d-8418-4d19-a4ff-4c85b439c61f`,
    post-job Pods `0`.
- Confirmed `delete --runner-mode ephemeral` (`APPLIED`), repeat `delete` (`NO_OP`), and independent absence reads
  for namespace, Helm releases, and cluster RBAC.

Final PR #240 candidate bench receipts were captured on `b55f84f` (`functional_digest`:
`467c4bdc4aa82bdf400b07f0846e74797aa641a392837e42f635746554a3deff`, mirror `105` / repo `1517311039`, agent `101`,
proof pipeline `37383` / job `357014`, `check_live_acceptance.py` `8/8 PASS`, `problems: []`).

## CI15 G-002 placement, protection, and borrowed-namespace read-back — 2026-12-28

Live matrix run on `hott/test-self-runner` (project `262`) and `spyroot/test-self-runner` verified:

- Missing explicit `--namespace` rejected fail-closed (`BLOCKED` `selected_namespace_missing`) on both GitHub
  and GitLab manager commands before any mutation.
- GitLab `--protected true` (`runner 155`, `ref_protected`), `--protected false` (`runner 156`, `not_protected`),
  and omitted (`runner 157`, `not_protected`) matched independent provider read-back.
- Manager protection mismatch rejected fail-closed (`BLOCKED` `runner_protection_readback_mismatch`) in both
  directions.
- Borrowed namespace `ci15-g002-borrowed-ns` (UID `ff2b2507-5aa0-41b3-884d-952a99e2c8b2`) was observed as
  `borrowed` / `preserved`, reused through ARC create and delete, and retained with unchanged UID
  (`DeleteGitHubNamespace` returned `NO_OP`). All temporary runners (`155`, `156`, `157`) and the borrowed test
  namespace were cleaned up and read back absent.

## CI15 G-006 GitLab.com (`--gitlab public`) read-back — 2026-12-29

Installed candidates exercised `--gitlab public` against GitLab.com `spyroot/test-self-runner` (project `88575800`,
GitLab `19.8.0-pre`) for both executors:

- **Shell executor:** Created runner `62371432` (`not_protected`, tag `ci15-g006-shell`), deployed shell manager
  (`run_id: 0b4f9dc5f22ee6118bc0a0dbdc6bdc6e`, namespace `test-self-runner-d3030dea2007f1064867`, `PASS`), cleanly
  deleted manager and runner, and confirmed absence.
- **Kubernetes executor:** Created runner `62371804` (`not_protected`, tag `ci15-g006-k8s`), deployed Helm manager
  (`run_id: 6fec29003b31e0844b2ab3f081601dc4`, namespace `test-self-runner-d31a7df5ce19c0db1086`, UID
  `1804c9cd-8f67-4c9b-81a7-c042cc3d71d4`, `PASS`), cleanly deleted manager (`PASS`) and runner record (`PASS`), and
  independently verified `[]` runners remaining via `ci-api get --gitlab public`.
- **External SaaS account gate:** `gitlab_pipeline.py start` returned GitLab.com `HTTP 400` (`provider_400`) because
  free-tier GitLab.com accounts require external credit-card identity verification before pipeline creation is enabled.
  Recorded as an accepted external provider boundary alongside the passing GitLab.com manager lifecycles and passing
  private-instance consumer jobs for both executors.
