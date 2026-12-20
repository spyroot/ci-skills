# GitLab operations tool belt: delivery plan

This living ExecPlan follows [docs/PLANS.md](../../PLANS.md). Keep Progress, Surprises & Discoveries,
Decision Log, and Outcomes & Retrospective current as the remaining combined proof proceeds.

## Purpose / Big Picture

This delivery extends `ci-skills` with project-neutral GitLab commands. Its diagnostic commands remain read-only, while
each operation is marked mutating in the generated manifest.  The GitLab target resolution, effective credential
selection, response-size validation, and redaction logic serve both routes through one implementation. No operation
selects a private host, project, group, runner, or token by a built-in name.

The source inventory for these blocks is `gitlab_auth.sh` (credentialed execution), `gitlab_util.sh`
(bug and milestone creation), and `gitlab_runner_assign.sh` (runner assignment). The Python core owns the adapted
API behavior. It carries forward exact-title lookup, open-issue reuse, project enumeration, and independent read-back;
project-specific default hosts, groups, token aliases, and unrelated deployment commands are excluded.

This is the delivery plan, not a live acceptance receipt. Each stage below is an independently runnable block and
review checkpoint. Code, tests, manifest, result shape, and user instructions land with the capability.

## Progress

- [x] Blocks 1–6: installed access, milestone, issue, wiki, assignment and runner-record receipts are linked below.
- [x] Block 7: installed manager deployment, identical-deploy NO_OP, linked real Podman consumer and cleanup
  are recorded in the [runner-manager evidence](../../../tests/acceptance/evidence/runner-manager/README.md).
- [x] Establish the six linked rows for the complete toolbox/Harbor/runner/job chain: delivered in
  [PR #161](https://github.com/spyroot/ci-skills/pull/161) (`1ad150e`) at installed head `96602b5`
  ([CI13 completed plan](../completed/ci13-image-build-readiness.md#progress),
  [chain receipt](../../../tests/acceptance/evidence/image-build-chain/96602b5/chain-receipt.json),
  [runner read-back](../../../tests/acceptance/evidence/image-build-chain/96602b5/runner-readback.json),
  [consumer job](../../../tests/acceptance/evidence/image-build-chain/96602b5/consumer-job.json)).
- [x] The `gitlab_runner.py create` options this plan leaves unexposed (`paused` toggle on create, `run-untagged`
  and `maximum-timeout`) are tracked as TD-16 in the [tech-debt-tracker](../tech-debt-tracker.md);
  `bind-project`/`locked` and `list --filter paused|active` are delivered.

## Surprises & Discoveries

The manager proof includes pipeline 3956 and job 60694 on runner 99, plus same-identity deploy NO_OP and
independent cleanup. Its evidence explicitly leaves the complete CI13 chain unproven. Current
`ci-skills/lib/python/core/gitlab/gitlab_runners.py` compares requested tags and selected protection in
`_finish_created()` through `_runner_readback()`; the catalog exposes `--protected`.

## Decision Log

DEC-TOOLBELT-01: retain the independently runnable blocks and existing result/acceptance owners. Credit the
linked manager/consumer evidence without treating it as proof of the larger six-step chain.
Governing references: the delivery blocks and runner-manager evidence below.

## Outcomes & Retrospective

Blocks 1–6, the standalone block-7 manager/consumer path, and the complete six-step chain/consumer-job proof
([PR #161](https://github.com/spyroot/ci-skills/pull/161), `1ad150e` at `96602b5`) are delivered within their recorded
receipt scope. Remaining unexposed `gitlab_runner.py create` options (`paused` toggle, `run_untagged`,
`maximum_timeout`) are explicitly recorded in [tech-debt-tracker](../tech-debt-tracker.md). Historical receipts are not
new-candidate executions. This plan is filed under completed with those options left to TD-16.

## Context and Orientation

`ci-skills/bin/gitlab_access.py`, `gitlab_milestone.py`, `gitlab_issue.py`, `gitlab_wiki.py`,
`gitlab_runner.py` and `gitlab_runner_manager.py` are installed entrypoints. Reusable GitLab behavior lives in
`ci-skills/lib/python/core/gitlab/`; `ci-skills/lib/python/core/catalog.py` owns command declarations.
`tests/acceptance/receipts` and `tests/acceptance/evidence` hold the linked historical proof.

## Plan of Work

### Delivery blocks

Blocks 1 to 6 are delivered. Each has a sanitized live receipt under
[`tests/acceptance/receipts`](../../../tests/acceptance/receipts), recorded from the
installed skill against the user's selected GitLab target, and the
[evidence index](../../../tests/acceptance/evidence/README.md) lists every case.
Block 7 pairs runner creation with manager deployment and a real test job. The
[runner-manager evidence](../../../tests/acceptance/evidence/runner-manager/README.md)
records the online runner, exact job linkage, and cleanup.

| Block | Agent action | Proof before merge | Receipts |
| --- | --- | --- | --- |
| 1 | `gitlab.access.check` | Exact host, user, target, source | `gitlab-access`, `gitlab-access-assignment` |
| 2 | `milestone.create/update/adjust-time` | GET exact milestone | `milestone-*-applied`, `milestone-*-no_op` |
| 3 | `bug.create` | GET exact issue IID | `issue-open-bug-applied`, `issue-open-bug-no_op` |
| 4 | `wiki.create/update` | GET exact page slug | `wiki-*-applied`, `wiki-*-no_op` |
| 5 | `runner.assign` | GET membership for each project | `runner-assign-applied`, `runner-assign-no_op` |
| 6 | `runner.create` | GET ID, description, scope; `sink_persisted` | `runner-create-applied` |
| 7 | `gitlab_runner_manager.py deploy` + test job | GET runner `online` | `manager-deploy` |
| | | GET job with runner ID and success | `job-get` |

Runner creation has no `no_op` receipt by design: an existing runner with the
requested description blocks instead of repeating.

### 1. Access and packaging

`gitlab_access.py check` is the first call before a GitLab operation. The
installer, catalog, target/source/report modules, and package smoke remain in
one skill. The read-back proves exact host, numeric user and project/group
IDs, and effective source; it does not prove action-specific permission.
Wrong host, expired token, and wrong project block. An installed-package smoke
invokes every entrypoint from an unrelated directory, with no source-tree
`PYTHONPATH`, and renders normal and failed JSON/YAML results.

### 2. Milestones

`gitlab_milestone.py create` is for a requested new project milestone;
`update` changes a selected numeric ID; `adjust-time` calls the same update
core with only start/due dates. The input is a title for create, a milestone
ID for update, and optional description file, dates, or state as applicable.
The create lookup covers the selected project or group: one matching title
with identical desired fields is no-op; a differing or ambiguous match blocks
and routes the agent to update. Calendar-invalid dates block before apply.
Independent GET compares ID and requested title, description, dates, and state.

### 3. Bugs

`gitlab_issue.py create-bug` is called for a requested bug. `open-bug` is an
alias to the same implementation. It accepts a title, optional description
file, repeated caller-supplied `--label`, and optional numeric milestone ID.
Apply searches all issue states by exact title. One matching open issue with
the same requested fields is no-op; closed, multiple, or differing matches
block. After creation, GET compares the issue IID, open state, and requested
fields.

### 4. Wiki

`gitlab_wiki.py create` takes a title and content file; `update` takes an
existing slug and content file. Create lists pages by exact title, then reads
the matching page by its returned slug. Equal requested fields produce no-op;
a differing or ambiguous title match blocks. A new page is read back by the
slug returned from POST. Update reads its selected slug before PUT and returns
no-op for equal fields. Create does not check a would-be slug collision when
the existing page has a different title.

### 5. Runner assignment

`gitlab_runner.py assign` takes an existing numeric runner ID and a selected
project or group. Group mode enumerates all direct and subgroup projects with
pagination in a read-only `--live-plan`, then binds their sorted numeric IDs
into the plan digest. Apply re-enumerates the group and refuses a changed set
before a write. The offline plan has no group project set and cannot authorize
apply. Direct project association is read from runner details after assignment;
the project runner list includes inherited availability and cannot prove a
direct assignment. A repeat call skips already assigned projects. If a later
assignment fails, the command attempts to
remove only the assignments made by this call and reports cleanup read-back.

### 6. Runner creation

`gitlab_runner.py create` uses `POST /user/runners` for a requested new
runner record. The offline plan binds the selected project/group reference,
tags, description, and token destination; apply resolves the numeric target.
Any existing runner with that description blocks. The same `--token-out PATH`
is required on plan and apply to bind the destination in the plan digest. Apply
reserves an exclusive mode-0600 destination, posts once, writes the one-time
token, and reads
back runner ID, description, and scope membership. The token is not reported.
Requested tags and explicit `--protected` access level are compared. If a known newly created runner fails
token persistence or read-back, the command attempts to delete that record and
reports cleanup evidence. An uncertain POST or unresolved runner ID blocks
further creation until independent reconciliation. The result records
`sink_persisted`, not manager readiness. Registration and an online job are
block 7; the committed create receipt read record 72 back as `never_contacted`
before cleanup deleted it.

The suggested API mapping follows GitLab's project
[milestones](https://docs.gitlab.com/api/milestones/),
[issues](https://docs.gitlab.com/api/issues/),
[wikis](https://docs.gitlab.com/api/wikis/), and
[runner assignment and creation](https://docs.gitlab.com/api/runners/)
contracts. The legacy registration-token `POST /runners` route is not the
creation target.

### 7. Runner registration and test job: delivered proof and open options

The installed manager, real Podman consumer, and six-step toolbox/Harbor/runner/job chain are delivered
([PR #161](https://github.com/spyroot/ci-skills/pull/161), `1ad150e` at `96602b5`, see Progress links above).

`gitlab_runner.py create` proves that a record exists. The paired proof is a
runner manager that uses the one-time token and a job that runs on it, and
the complete combo is proven by one live run that produces six linked
evidence rows, each consuming the previous step's actual outputs:

| # | Step | Evidence |
| --- | --- | --- |
| 1 | Build toolbox | Build succeeds; the declared tools are present and executable |
| 2 | Push to Harbor | Harbor read-back confirms the published image and its digest |
| 3 | Create and configure runner | Created runner ID, selected configuration, live read-back `online` |
| 4 | Execute test job | Pipeline and job IDs, selected ref, and the created runner picked the job up |
| 5 | Verify results | The job succeeds, uses the published toolbox, and returns the expected tool checks |
| 6 | Cleanup | Job resources and the runner removed; API read-back verifies the removal |

The report binds all six rows to the same installed functional checksum with
pointers to their traces. Six separate operations returning success do not
prove the combo; the linked chain does. Steps 1 and 2 reuse the toolbox and
Harbor commands. Step 3 uses the toolbox-backed
`gitlab_runner_manager.py deploy` adapter with the token written by
`gitlab_runner.py create --token-out TOKEN_PATH`, for either its
`project_type` or `group_type` runner. Step 4 depends on `gitlab_pipeline.py start`
and `watch` from CI11 (plan, apply, read-back of the new pipeline ID and sha;
a pipeline that runs a marker job on the test project). Step 5 reads the job
back with `gitlab_job.py get`, which must name the created runner's numeric
ID; that read-back is the evidence, not the deployment. Step 6 removes the
deployment through `gitlab_runner_manager.py delete`, which composes the shared
`DeleteRunner` callback, and the runner record through `gitlab_runner.py delete`,
which has the APPLIED and NO_OP
receipts. Configuration options `gitlab_runner.py create` does not accept today — `paused` (create/toggle;
`list --filter paused|active` reads it), `run_untagged`, and `maximum_timeout` (`bind-project` covers `locked`) — are
explicitly recorded here and tracked in [tech-debt-tracker](../tech-debt-tracker.md).

## Concrete Steps

Working directory: repository root in the existing GitHub validation environment. Reuse its installed-package
and GitLab action tests; successful checks exit 0. Live actions use the installed command and selected disposable
target described in the delivery blocks, with the existing plan/apply fingerprint and independent read-back.

```bash
python tools/render_manifest.py --check
python -W error -m pytest -q tests/python/test_gitlab_actions.py tests/python/test_gitlab_runner_manager.py
```

No new variables, jobs or gates are introduced. The following existing workflow objects supply candidate validation.

| Variable Name | Type | Default / Required | Source / Scope | Description & Invariants |
| --- | --- | --- | --- | --- |
| `CI_SOURCE_SHA` | string | Required | `.github/workflows/validate.yml` | Exact PR head or workflow source commit |

| Pipeline / Job Name | Type / Trigger | Stage / Order | File Path | Required Inputs & Artifacts |
| --- | --- | --- | --- | --- |
| `validate` | PR/push/manual/scheduled | Parallel | [CI][workflow] | Static/schema/unit/acceptance evidence |
| `gate-ci-skills-endpoints` | Same | Parallel | [CI][workflow] | Candidate endpoint evidence |
| `test-install` | Same | Parallel | [CI][workflow] | Installed-package evidence |
| `required-result` | Same | After three jobs | [CI][workflow] | Exact-candidate evidence |

| Gate ID | Gate Type / Class | Pass Condition | Fail-Closed Condition | Producer / Owner |
| --- | --- | --- | --- | --- |
| `ci-skills/required` | Required CI | All jobs/evidence pass | Missing/failed/invalid proof | [Result][aggregate] |
| `validate.live_acceptance` | Acceptance | Candidate/selected receipts match | Invalid proof | [Receipt][acceptance] |

## Validation and Acceptance

### Gates and proof per block

The GitHub `validate` workflow is the required gate; its exact-head result
is published as the `ci-skills/required` status. Each changed block needs
exact-head static checks, catalog/manifest/schema validation, focused unit
tests, and installed-package smoke, all of which that workflow runs. The installed
smoke runs all entrypoints from an unrelated directory and checks normal
JSON/YAML, structured failures, and runtime dependencies. If Bash is added,
Bash parse, ShellCheck, shfmt, and Bats must execute in that workflow.
Acceptance requires tests for offline dry-run with zero API calls and
plan/apply input binding; permission denial; terminal 401/403;
408/429/5xx classification; malformed responses; redaction; timeout cleanup;
read-back mismatch; and second-call no-op. Same-host create locking and
post-timeout read-back need exact-head test evidence; cross-host create
serialization remains a limitation.

Stages 2–6 also require protected live smoke against a named disposable
GitLab target, from a named execution host that can reach that instance. A
sanitized receipt binds the exact skill digest, origin and
numeric target IDs, effective source and user ID, plan digest, apply result,
independent GET, repeated no-op, and cleanup. The repository acceptance checker,
`tools/check_live_acceptance.py`, requires the operation receipts alongside
the diagnostic receipt, compares each receipt's functional checksum with its
own calculation for the candidate, and blocks on an empty or incomplete set. Mocked unit tests alone cannot accept
stages
2–6. No production resource is changed merely to satisfy smoke.

## Idempotence and Recovery

For an uncertain create, a later complete empty list read clears the local
pending marker and blocks without another POST; a subsequent invocation may
retry the same plan. An existing runner with the description keeps the marker.
The user must inspect the exact runner ID and scope in GitLab, then decide
whether to remove that record through the GitLab UI. A lost one-time token is
not recoverable from the record. After authorized removal, one apply clears the
marker and a further apply can create. This is a manual recovery step, not a
`gitlab_runner.py recover` subcommand.

## Artifacts and Notes

### Live acceptance inputs

1. **Token sink for runner creation:** closed. The live run supplied
   `--token-out PATH` on plan and apply; `runner-create-applied.json` records
   `sink_persisted: true` and a verified read-back of the created record.
   Block 7 additionally records manager deployment with that token and a
   successful job on the exact runner; see the runner-manager evidence above.
2. **Live smoke route:** closed. The user's `~/.ci-skills/target.toml` selects
   the GitLab instance; every stage 2–6 operation named a test project with
   `--project` (project 123, and 124 for assignment), recorded as
   `target_source` `user;argv:--project`; and every stage 2–6 receipt was
   captured on one execution host from the installed skill with its exact
   digest.

## Interfaces and Dependencies

### SKILL and Agent invocation and target contract

The agent routes and first calls are in [SKILL.md](../../../ci-skills/SKILL.md); its generated `tools.json` is the
command catalog. The catalog and parser must accept the same subcommands and options; `--describe` and `--help`
work without credentials. Agents call installed executables directly; no MCP server or separate provider
deployment is implied.

Target precedence is defined in the [README](../../../README.md#target-selection). The access block supports a
GitLab-only
target profile and permits `gitlab.project`, `gitlab.group`, and `gitlab.runner_id` in the selected file. The
three-authority diagnostic loader still requires all three tables. Explicit `--project`, `--group`, or `--runner-id`
overrides its matching target field. A missing or conflicting identifier blocks. Neither the Git remote nor the `glab`
profile supplies a target fallback. The access check resolves a project/group to a numeric ID; all later API paths use
that ID, never a context-sensitive placeholder. Live results name the resolved origin, numeric IDs, and target source.

The GitLab-only check reuses effective-source precedence: declared token
file, named token environment variable, then the exact-host `glab` store.
The chosen token is loaded once into a controlled child environment; a store
credential that cannot be pinned noninteractively blocks. The live result
records the source reference and credential digest, never the value.
`GET /user` records the numeric identity; `GET /projects/:id` or group
read-back verifies the exact target. Apply binds one effective credential,
reads back the user and numeric target, then uses that session for the action.
The offline plan does not bind a user ID or credential digest. The existing
instance-admin and `runners/all` checks remain in the diagnostics route.
The operation gate does not precheck each action's API permission; an action
can still return an authorization error. Runner assignment reads the selected
runner when applied.

Mutating commands default to offline `--dry-run`: no GitLab API call, no file
write, and no access claim. The plan prints a SHA-256 fingerprint of the
selected target and desired input. `--apply --confirm-plan DIGEST --timeout
DURATION` must match that fingerprint, then re-resolve the credential and
target and read back the authenticated identity immediately before a write.
An unverified revision is reported but is not a security binding. Apply
rejects changed input or target. A verified no-op sends no write request.

The GitLab transport writes POST/PUT JSON to a mode-0600 temporary file passed
as `glab api --input PATH`. It pins `--hostname` and clears conflicting token
variables. The child runs in the caller's working directory. Capture is
bounded to 8 MiB while the child runs; failures expose a classified reason
instead of raw provider output. Safe reads retry a bounded number of times for
transient failures and honor a bounded `Retry-After`. Writes are sent once.
An uncertain write is reconciled by resource read-back before another create
can be attempted; a 401 or 403 is terminal.

### One result contract

Extend the existing versioned result envelope rather than define a parallel
schema or exit-code authority. Its truly common fields are:

```text
schema_version, kind, status
```

The diagnostic branch preserves the current `schema_version: "1.0"` fields,
including plural `targets`, `surfaces`, and `credential_sources` in its access
receipt. The operations branch adds `captured_at`, `errors`, `operation`,
`plan_digest`, numeric verified target, `credential_source`, `identity`,
`skill.digest`, `records`, `readback`, and `cleanup`. Action-specific checks
require their own resource IDs and compared fields. JSON/YAML and human
output come from the existing renderer, with one redaction pass.

| Mode | Status | Exit | Meaning |
| --- | --- | --- | --- |
| Offline dry-run | `DRY_RUN` | 0 | Intent only; no API evidence |
| Group live-plan | `PLANNED` | 0 | Read-only projects and identity |
| Apply verified | `PASS` | 0 | `APPLIED` or `NO_OP` |
| Any unresolved step | `BLOCKED` | 2 | No success claim |
| Partial assignment | `PARTIAL` | 2 | Inspect errors and recover |

HTTP success, a returned ID, and an installed binary alone do not mean
`PASS`. Token values, raw response bodies, description/page content, and
credential-bearing files are excluded from shareable evidence; reports keep
IDs, selected fields, digests, and sanitized error classes. A controlled
failure emits a schema-valid JSON/YAML error envelope on stdout with a
nonzero exit status.

Revision DEC-TOOLBELT-01: moved the delivery plan into the shared ExecPlan skeleton and reconciled standalone
runner proof and selected-protection read-back without claiming the combined chain is complete.

[workflow]: ../../../.github/workflows/validate.yml
[aggregate]: ../../../tools/ci_required_result.py
[acceptance]: ../../../tools/check_live_acceptance.py
