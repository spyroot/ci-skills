# Aggregate Range Combos, GitHub Combos, and Call-Stack RTT Optimization

This ExecPlan is a living document. The sections `Progress`, `Surprises & Discoveries`, `Decision Log`, and
`Outcomes & Retrospective` must be kept up to date as work proceeds. It is maintained in accordance with
[docs/PLANS.md](../../PLANS.md).

## Purpose / Big Picture

An agent inspecting CI pipelines, merge requests, or job logs across multiple runs currently pays one shell
round-trip (`RTT`) per API read, pipes raw JSON through `jq`, and pulls megabytes of noisy responses into its
context window before locating the one failing trace or artifact. Meanwhile, maintainers running the installed
live-acceptance bench wait `36–47` minutes because `HelmClient` re-verifies `kubectl` before every Helm call,
`gitlab_agent connect` runs `helm template --dry-run=server` twice, and `cluster_agent` callbacks re-fetch the
same project, agent, and token records up to four times per invocation.

After this plan is delivered, callers can:

1. Collect filtered jobs, traces, and artifacts across an entire pipeline ID range in a single bounded command
   (`gitlab_job.py list --project PROJECT --pipeline-range 35226:35352 --name-glob 'stack:certification*' --download
   traces,artifacts --json`).
2. Inspect repository files and directory trees cleanly (fixing `ci-api get` on `/raw` non-JSON endpoints,
   tracked in issue `#238`) and run single-call GitHub combos (`github_pr.py audit`, `github_run.py triage`)
   using the same atomic callback and `WorkflowExecutor` contract as `PR #236`.
3. Close the consolidated `FIX-FIRST` hardening backlogs from `PR #236` (`#239`) and `PR #240` (`#241`).
4. Run the live candidate bench in `~10–14` minutes (`~3.3×` faster) with `~35–44%` fewer GitLab API calls
   and zero `N×` duplicate Helm/kubectl round-trips, verified against [inventory/ci/call-stack-rtt.md][rtt-inv].

## Progress

- [x] (PLAN-BASE) Recorded empirical baseline wall-clock timings, GitLab API call counts, and `RTT-01..05`
  hotspots in [inventory/ci/call-stack-rtt.md][rtt-inv] and shipped the initial 5-verb GitLab combo foundation
  in [PR #236](https://github.com/spyroot/ci-skills/pull/236) (`b47c971`) plus ARC ephemeral runners in
  [PR #240](https://github.com/spyroot/ci-skills/pull/240) (`ea334c0`).
- [ ] (M1-FIXFIRST) Resolve `FIX-FIRST` backlogs `#238` (`ci-api` `/raw` non-JSON hint + repository file read),
  `#239` (PR `#236` combo hardening), and `#241` (PR `#240` ARC multi-tenant and rollback hardening).
- [ ] (M2-RTT-OPT) Deliver call-stack RTT optimizations `RTT-01` through `RTT-05` and verify measurable
  reductions in call count and bench wall time against [inventory/ci/call-stack-rtt.md][rtt-inv].
- [ ] (M3-RANGE-AGG) Deliver callback-backed GitLab range and aggregate operations (`gitlab_job.py list`
  `--pipeline-range`, `--name-glob`, `--status`, `--download traces,artifacts`, `--out-dir`, plus
  `gitlab_pipeline.py range-summary` and `gitlab_mr.py batch-audit`) with bounded download and context budgets.
- [ ] (M4-GH-COMBOS) Deliver callback-backed GitHub combos (`github_pr.py audit`, `github_run.py triage`)
  sharing the exact bounded-output and callback contract as GitLab combos.
- [ ] (M5-ACCEPTANCE) Capture live installed before/after RTT, call-count, and context-byte measurements on
  allocated fixtures, update [inventory/ci/call-stack-rtt.md][rtt-inv], and close this ExecPlan.

## Surprises & Discoveries

- Observation: `ci-api get` on GitLab `/repository/files/<path>/raw` without `--output text` exits 65 with
  `provider returned invalid JSON` and a generic `safe_next_step` (`Inspect stderr details or run ci-api --help.`)
  that does not mention `--output text` or `--lines`.
  Evidence: Issue [`#238`](https://github.com/spyroot/ci-skills/issues/238).
- Observation: In the installed live bench (`601dfe2`, `pr-arc-agent6`), `41%` of GitLab API calls in
  `agent-connect-applied.json` (7 of 17) and `55%` in `agent-delete-applied.json` (11 of 20) are duplicate reads
  of the same `projects/123`, `cluster_agents/<id>`, and `tokens/<id>` endpoints within one invocation.
  Evidence: [inventory/ci/call-stack-rtt.md][rtt-inv], Section 3.
- Observation: Editing `pyproject.toml` or `.github/workflows/validate.yml` triggers `shared_input_changed` in
  `tools/skillkit/mutation_scope.py`, invalidating the mutation cache across all 20 registered modules
  (`10,062` mutants, `~57–65m` CI runtime). Keeping module changes scoped outside shared config files keeps
  `mutation-focused` cached and fast (`~12–33m`).
  Evidence: GitHub Actions runs `52528002562` and `52643799089` on `PR #240`.

## Decision Log

- Decision DEC-AGG-01: Every range, download, and GitHub combo MUST compose atomic callbacks behind
  `WorkflowExecutor` with shared typed state hand-off (preserving `DEC-PC-05` and the `PR #236` architecture).
  Status: ACCEPTED
  Rationale: Atomic callbacks let range operations reuse authentication, pagination, redaction, and cleanup
  without duplicating provider plumbing or breaking composability.
  Governing Ref: `b47c971` (`PR #236`), `docs/combos.md`.
- Decision DEC-AGG-02: Any new or modified JSON result schema or `ci-skills/tools.json` CLI declaration
  requires exact-content maintainer review and approval before implementation, commit, and merge.
  Status: ACCEPTED
  Rationale: Preserves strict byte-for-byte contract integrity across CLI help, manifest, and schemas.
  Governing Ref: `docs/phases/CI07-SCHEMA.md`, `standards-binding.yaml`.
- Decision DEC-AGG-03: Range downloads (`--download traces,artifacts`) must enforce strict hard bounds on
  pipeline span, matched job count, per-artifact size, total download bytes, and safe target directory
  containment (no path traversal, no symlink escape, atomic write or clean partial report).
  Status: ACCEPTED
  Rationale: Prevents unbounded disk consumption, runaway API pagination, and context blowup.
  Governing Ref: `ci-skills/lib/python/core/gitlab/job_read.py`, `ci-skills/lib/python/core/gitlab/gitlab_combos.py`.

## Outcomes & Retrospective

Active planning baseline. Outcomes will be recorded here as Milestones M1 through M5 merge with live evidence.

## Context and Orientation

`ci-skills/lib/python/core/gitlab/gitlab_combos.py` owns the five merged GitLab read/plan combos (`list`,
`triage`, `trace`, `audit`, `close-out`) behind `ci-skills/bin/gitlab_pipeline.py`, `gitlab_job.py`,
`gitlab_mr.py`, and `gitlab_milestone.py`, validated by `ci-skills/schemas/results/gitlab-combo.schema.json`.
`ci-skills/lib/python/core/helm/native.py` owns `HelmClient` (`_verify_target`, `template`, `install_fresh`).
`ci-skills/lib/python/core/gitlab/cluster_agent/` owns `gitlab_agent.py` connect, verify, and delete callbacks.
`ci-skills/lib/python/core/github/` owns GitHub authentication (`github_auth.py`), repository API access, and
ARC runner callbacks (`arc.py`). `ci-skills/lib/python/core/cli_api.py` owns `ci-api get` and `check`.

A **range operation** scans an inclusive integer window (`START:END`, e.g., `35226:35352`) or time/count window
of provider objects, applies deterministic client-side filters (`--name-glob`, `--status`, `--stage`, `--ref`),
optionally materializes selected traces or artifacts into a caller-specified directory (`--out-dir`), and
returns one compact, redacted JSON summary (counts, matched job metadata, saved file paths + SHA-256 digests,
and explicit `PARTIAL` / truncation markers if any bound is hit).

## Out of Scope

- Replacing the required GitHub CI jobs in `.github/workflows/validate.yml` or weakening live-acceptance checks.
- Adding write/mutation verbs to `ci-api` (remains strictly read-only).
- Unbounded bulk downloads without explicit span, job, and byte ceilings.
- Unrelated phase work (CI16 OLM, CI17 GPU Operator, or session hooks).

## Plan of Work

### M1: Resolve `FIX-FIRST` Backlogs (`#238`, `#239`, `#241`)

First lock down existing reliability issues before building new combos on top of them.

1. **Issue `#238` (`ci-api` non-JSON `/raw` hint + `gitlab_repository.py` read):** Update `core/cli_api.py`
   so exit-65 `provider returned invalid JSON` responses check whether the endpoint ends with `/raw` or
   `/trace` and return an actionable `safe_next_step` naming `--output text` (and `--lines START:END`).
   Optionally add read-only `gitlab_repository.py tree` and `gitlab_repository.py read-file` verbs (after
   exact `tools.json` approval) so callers never need manual URL encoding of nested file paths.
2. **Issue `#239` (PR `#236` combo hardening):** Apply the queued follow-ups in `core/gitlab/gitlab_combos.py`
   and `tests/python/test_gitlab_combos.py` (pagination edge cases, per-item error isolation, strict flag
   validation).
3. **Issue `#241` (PR `#240` ARC hardening):** Apply the 6 deduplicated follow-ups in
   `core/github/arc.py` and `core/toolbox_actions.py` (shared-controller consumer inventory before uninstall,
   partial Helm install rollback tracking, CRD-absent handling in `DeleteArcScaleSet`, controller cleanup
   scale-set/Pod barrier, 45-char ARC scale-set name limit, and controller Deployment label selector scoping).

### M2: Call-Stack RTT Optimizations (`RTT-01` through `RTT-05`)

Eliminate the empirically confirmed `N×` round-trips documented in [inventory/ci/call-stack-rtt.md][rtt-inv]:

1. **`RTT-01` (Single Helm render in `cluster_agent/connect.py` + `core/helm/native.py`):** Reuse the verified
   manifest from pre-check instead of running `helm template --dry-run=server` twice during `connect --apply`,
   eliminating one full OpenShift OpenAPI discovery download (`~2–3m` saved per `connect`).
2. **`RTT-02` (Session-scoped `HelmClient._verify_target()`):** Cache verified `(context, server, identity)`
   per `HelmClient` / `KubernetesService` session within one CLI invocation instead of spawning `kubectl config
   view` and `kubectl auth whoami` before every Helm subcommand (`~3–5m` saved per bench, `-80%` spawns).
3. **`RTT-03` (Invocation-scoped immutable read cache in `cluster_agent`):** Pass the already-verified project
   record and fresh agent/token snapshots through callback state instead of re-reading `projects/<id>` 3–4×
   and `cluster_agents/<id>` / `tokens/<id>` 4× per invocation (`-35%` to `-44%` GitLab API calls).
4. **`RTT-04` (Persistent HTTPS transport option for `gitlab_api.py`):** Reuse a keep-alive Python HTTPS
   session (or persistent connection pool) using the resolved credential source while preserving exact redaction,
   timeout, retry, and `glab` fallback parity (`~2m` saved per bench).
5. **`RTT-05` (Per-run isolated agent name in bench scripts):** Parameterize the bench agent name per run
   (e.g., `test-<short-run-id>`) instead of hardcoded `"test"` on `hott/test`, eliminating multi-PR collision
   retries (`20–40m` saved on contended runs).

### M3: Callback-Backed GitLab Range and Aggregate Operations

Extend the atomic callback architecture (`GitLabAuth -> ResolveRange -> FilterItems -> CollectEvidence`)
to support bounded multi-object inspection in one command:

1. **`gitlab_job.py list` range & download extension:**
   - `--pipeline-range START:END` (inclusive integer pipeline ID bounds; default max span `200`, configurable
     up to hard cap `500` via `--max-pipelines`).
   - `--name-glob PATTERN` (repeatable `fnmatch` glob, e.g., `'stack:certification*'`), `--status STATUS`
     (repeatable), `--stage STAGE`.
   - `--download traces,artifacts` (comma-separated or repeatable enum `{traces,artifacts}`) paired with
     `--out-dir DIR` (required when `--download` is set; writes deterministic layout
     `<out-dir>/p<pipeline_id>/j<job_id>-<sanitized_name>/{trace.log,artifacts.zip}` with SHA-256 manifest,
     redacted trace tails inline if requested, hard per-job cap `50 MiB` and total cap `250 MiB`, bounded
     concurrency `<= 4`).
2. **Additional high-value range/aggregate combos:**
   - `gitlab_pipeline.py range-summary --project PROJECT --pipeline-range START:END [--ref REF] [--name-glob GLOB]`:
     Aggregates pass/fail/flake rate by job name across a pipeline range (identifies flaky vs consistently
     failing jobs in 1 CLI call instead of `N` pipeline + `N` job-list calls).
   - `gitlab_mr.py batch-audit --project PROJECT --state opened [--limit N]`: Runs compact audit across up to
     `20` open MRs in one bounded call (mergeability, head pipeline status, unresolved discussions, failing job
     names).

### M4: Callback-Backed GitHub Combos

Apply the identical atomic-callback combo pattern to GitHub workflows observed in real agent sessions:

1. **`github_pr.py audit --repo OWNER/REPO --pr NUMBER --json`:** Single call returning PR metadata, mergeable
   state, head SHA, required check-run statuses/conclusions, unresolved review thread count, and failing check
   annotations (replaces `4–6` sequential `gh pr view` / `gh pr checks` / `gh api graphql` round-trips).
2. **`github_run.py triage --repo OWNER/REPO --run-id ID [--tail-lines N] --json`:** Single call returning
   workflow run status, failed job list, failed step names, and bounded redacted log tails for failed jobs
   (replaces `gh run view` + `gh run view --log-failed` + manual slicing).

### M5: Quantitative RTT & Context-Size Acceptance

Measure cold and warm replays comparing raw `glab`/`gh` multi-command loops versus the new combos on real
fixtures:

| Workflow Case | Raw CLI (`glab`/`gh`) | Combo / Range Command | RTT Reduction | Context Reduction |
| --- | --- | --- | --- | --- |
| Scan `100` pipelines + `5` traces | `106` calls | `gitlab_job.py list --pipeline-range` | `106×` fewer | `~85–95%` |
| Audit `1` GitHub PR | `4–5` `gh` calls | `github_pr.py audit` | **`4–5×` fewer turns** | **`~70–85%`** |
| Triage `1` failed GH run | `2–3` `gh run` calls | `github_run.py triage` | **`2–3×` fewer turns** | **`~90%+`** |
| Live candidate bench | `36–47m`, `~98` calls | Optimized `RTT-01..05` | **`~3.3×` faster** | `-35–44%` calls |

## Concrete Steps

All contract and JSON changes (`ci-skills/tools.json`, new result schemas under `ci-skills/schemas/results/`)
require explicit exact-diff approval before implementation under `DEC-AGG-02`.

### Object, Schema, and Refactoring Map

- **MODIFIED (M1):** `ci-skills/lib/python/core/cli_api.py` (`_failure` non-JSON `/raw` hint);
  `ci-skills/lib/python/core/gitlab/gitlab_combos.py` (`#239`); `ci-skills/lib/python/core/github/arc.py` and
  `ci-skills/lib/python/core/toolbox_actions.py` (`#241`).
- **REFACTOR (M2):** `ci-skills/lib/python/core/helm/native.py` (session-scoped `_verify_target` cache);
  `ci-skills/lib/python/core/gitlab/cluster_agent/connect.py` (single Helm render reuse + invocation read
  cache); `ci-skills/lib/python/core/gitlab/gitlab_api.py` (keep-alive HTTPS transport).
- **INTRODUCED (M3):** `ci-skills/lib/python/core/gitlab/gitlab_range.py` (atomic range callbacks:
  `ResolvePipelineRange`, `FilterRangeJobs`, `DownloadJobEvidence`, `AggregateRangeSummary`), proposed
  `ci-skills/schemas/results/gitlab-range.schema.json` (fields: `schema_version`, `kind`, `status`, `range`,
  `filters`, `totals`, `matched_jobs`, `downloads`, `truncated`, `errors`).
- **INTRODUCED (M4):** `ci-skills/lib/python/core/github/github_combos.py`, `ci-skills/bin/github_pr.py`,
  `ci-skills/bin/github_run.py`, proposed `ci-skills/schemas/results/github-combo.schema.json` (fields:
  `schema_version`, `kind`, `operation`, `status`, `repository`, `target_id`, `summary`, `records`,
  `truncated`, `errors`).

### Variables

| Variable Name | Type | Default / Required | Source / Scope | Description & Invariants |
| --- | --- | --- | --- | --- |
| `CI_SOURCE_SHA` | `SHA` | Required | [Workflow][workflow] | Exact candidate commit under CI validation |
| `CI_SKILLS_TARGET` | `Path` | Optional | Caller environment | Selects runtime `target.toml` for live checks |

### CI Pipelines & Jobs

| Pipeline / Job Name | Type / Trigger | Stage / Order | File Path | Required Inputs & Artifacts |
| --- | --- | --- | --- | --- |
| `validate` | PR / push / manual | Parallel | [Workflow][workflow] | Static, schema, unit, bats, live acceptance |
| `gate-ci-skills-endpoints` | PR / push / manual | Parallel | [Workflow][workflow] | Endpoint contract and authority checks |
| `test-install` | PR / push / manual | Parallel | [Workflow][workflow] | Installed-package discovery & stdlib help |
| `mutation-focused` | PR / push / manual | Parallel (`60m` cap) | [Workflow][workflow] | Changed-module mutation verification |
| `required-result` | PR / push / manual | After 4 parallel jobs | [Workflow][workflow] | Publishes exact-head `ci-skills/required` |

### Verification Gates

| Gate ID | Class | Pass Condition | Fail-Closed Condition | Owner |
| --- | --- | --- | --- | --- |
| `G-AGG-01` | Contract | Catalog, `tools.json`, schemas, stdlib `--help` | Any drift or 3rd-party import | `validate` |
| `G-AGG-02` | Unit/Mut | Focused unit + `0` timeout/suspicious | Test fail or timeout | `mutation-focused` |
| `G-AGG-03` | RTT bench | Live bench `<= 15m`, Agent calls `<= 65` | Regression vs [baseline][rtt-inv] | Installed bench |
| `G-AGG-04` | Live | Range download + GH combos pass live | Unbounded dl, escape, or leak | Live smoke |
| `ci-skills/required` | Required | All 4 CI jobs pass on exact PR head | Any failed/mismatched job | `ci_required` |

See the repository gate authority table in [docs/plans/index.md][plan-index].

## Validation and Acceptance

Run targeted local checks from the repository root before opening each PR (never run full-graph `bless.sh` or
`shellcheck -x` on macOS; let GitHub Actions run full-graph static validation):

    python -W error -m pytest -q tests/python/test_gitlab_combos.py tests/python/test_github_arc.py
    python tools/render_manifest.py --check
    gitleaks detect --source . --log-opts="origin/main..HEAD" --no-banner

Each milestone PR must pass `ci-skills/required` on its exact head, preserve byte-for-byte approved JSON/schema
files, and record before/after installed-candidate live measurements (wall time, provider call count, and
stdout/stderr bytes) in [inventory/ci/call-stack-rtt.md][rtt-inv].

## Idempotence and Recovery

All new range, aggregate, and GitHub audit/triage operations are strictly read-only on provider state. Local
`--out-dir` writes use atomic temporary files (`*.tmp` -> rename) and refuse symlinks or paths escaping
`--out-dir`; re-running the same `--pipeline-range` command overwrites identical artifact files safely and
produces deterministic manifest SHA-256 digests. Call-stack optimizations in M2 preserve existing rollback,
read-back, and absence verification semantics identically.

## Artifacts and Notes

- Baseline measurements: [inventory/ci/call-stack-rtt.md][rtt-inv]
- Foundation PRs: [PR #236](https://github.com/spyroot/ci-skills/pull/236) (`b47c971`),
  [PR #240](https://github.com/spyroot/ci-skills/pull/240) (`ea334c0`, CI run `52643799089`)
- Queued follow-up issues: [`#238`](https://github.com/spyroot/ci-skills/issues/238),
  [`#239`](https://github.com/spyroot/ci-skills/issues/239),
  [`#241`](https://github.com/spyroot/ci-skills/issues/241)

## Interfaces and Dependencies

Reuse `lib.python.core.workflow.WorkflowExecutor`, `lib.python.core.gitlab.gitlab_auth.GitLabAuth`,
`lib.python.core.gitlab.job_read` (bounded redacted tail streaming), `lib.python.core.github.github_auth`,
`lib.python.core.helm.native.HelmClient`, and `lib.python.core.catalog` / `tools/render_manifest.py`.
Keep every CLI entrypoint in `ci-skills/bin/` stdlib-only at import time so `--help` and `--describe --json`
succeed without `kubernetes`, `yaml`, or `jsonschema`.

[rtt-inv]: ../../../inventory/ci/call-stack-rtt.md
[workflow]: ../../../.github/workflows/validate.yml
[plan-index]: ../../plans/index.md#repository-gates
