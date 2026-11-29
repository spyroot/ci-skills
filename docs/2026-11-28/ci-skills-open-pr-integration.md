# CI-Skills Open PR Integration

Date: 2026-11-28
Status: CP1 in progress. Main at `3d868ac` includes #164, #173, #185, #186 and #187.

## Progress log

- 2026-11-29: CP4 merged. PR #173 (kubernetes executor, chart 2.33.0/v19.5.0,
  `MAX_ACTION_TIMEOUT` 600s, full 8-receipt live evidence) landed as `e8944d3`;
  post-merge main CI success. P0 (agent receipt capture blocked by the 300s
  ceiling) cleared.
- 2026-11-29: CP5 merged. PR #164 (CI17 plan reconciliation) landed as
  `feaf5555`.
- 2026-11-29: PR #185 (`57accb0`) updated this integration plan; Phase 0
  zero-digest docs reconciliation PR reconciles `docs/plans/index.md`,
  CI15/16/17 (including CP5 bullets), completed `gitlab-private-public-targets.md`,
  `gitlab-toolbelt-plan.md`, `tech-debt-tracker.md`, `combos.md`, and `README.md`.
- PR #187 (`8cdc6c3`) added guidance when a cleanup attachment already exists. PR #186 (`3d868ac`)
  added compensation for a failed native Agent installation. Both merged into `main` on November 29.
  Issues #180 through #184 remained open at that revision.
- CP1 at `3d868ac`: #179 targets #176. GitHub accepted all eight receipts on #179 individually but
  rejected the Agent series because verification preceded repeat-connect. #176 still awaited integration.
  Draft #163 closed as superseded.
- CP3: #178 merged into #174’s topic branch at `917e1d3`. #174 then closed. Main at `3d868ac` lacks
  the compact-help schema and the deferred imports for MR and pipeline help.
- Also open at this revision were #177 (CI15 Conda bootstrap), #188 (phase documentation) and
  #189 (capability-based receipt reuse and live-smoke cleanup).

## Goal

Integrate the unique work in pull requests #163, #164, #173 and #174 without losing behavior or reopening completed
scope. Each capability is proven on the exact candidate that implements it, then merged before the next dependent pull
request advances.

This plan covers the four open pull-request scopes and the minimum shared quality infrastructure they need. Future CI17
runtime phases and broader language-coverage expansion remain separate deliveries.

## Quality decisions

- Keep the current 80% aggregate branch-coverage gate for shipped Python and reject regression.
- Measure and add coverage for other first-party Python areas incrementally without silently changing the existing
  denominator.
- Run focused mutation testing for every changed reusable Python module. The broad sweep records untouched legacy gaps;
  an unrelated legacy survivor does not block the current capability.
- Treat mutation results as design evidence: surviving mutants require stronger assertions; excessive equivalent
  mutants trigger simplification of dead, duplicated or needlessly complex logic.
- Keep Bats and ShellCheck required. Introduce Bash line coverage and deterministic mutation in a separate pilot PR,
  then expand one shell component per PR.
- A final contract audit runs only after the exact candidate is green. Any correction creates a new candidate and
  invalidates earlier gate evidence.

## Checkpoints and merge order

Only one checkpoint may be active. Work outside its exit condition becomes a later issue or pull request. Every
90 minutes of active engineering work, update the state and stop if the checkpoint is not moving toward its exit;
CI/provider wait time is recorded separately.

| ID | Deliverable | Entry | Exit | Initial state |
| --- | --- | --- | --- | --- |
| CP0 | Integration baseline | Protected `main` | Scope and order fixed | READY |
| CP1 | Replace #163 | CP0 | Mutation clean; merged | IN_FLIGHT (#176 b30d6ab conflict + #179 4d0a2bf) |
| CP2 | Shared live smoke | CP1 | Shared runner and current cases merged | BLOCKED_BY_CP1 |
| CP3 | PR #174 | CP2 | Offline and receipts green; merged | PENDING MAIN (topic `917e1d3`) |
| CP4 | PR #173 | CP3 | Executor, G-005 and cleanup green; merged | MERGED 2026-11-29 (`e8944d3`, P0 precedence) |
| CP5 | PR #164 | CP4 | CI17 docs reconciled and green; merged | MERGED 2026-11-29 (`feaf5555`; Phase 0 docs PR #188) |
| CP6 | Release read-back | CP5 | Approved aggregate within budget | BLOCKED_BY_CP5 |
| CP7 | Bash pilot | CP6 | First bounded shell slice merged | DEFERRED |

Before updating a pull request, record its unique commits, changed files, tests and intended behavior. After conflict
resolution, compare the resulting tree and behavior ledger. Do not close, replace or merge a branch until every useful
change is accounted for.

## CP1: mutation foundation

Build the #163 replacement from current `main`. Retain Mutmut 3.x, Conda and the 80% coverage gate; do not restore the
old Mutmut 2.5 workflow, runner image or separate test-list owner.

Add `tools/skillkit/mutation_scope.py` as one reusable mutation-scope resolver:

- Changed source selects its owning module.
- A changed module-specific test selects the module it tests; test-only assertion changes are never unrelated.
- Mutation configuration or shared-test changes select all declared targets.
- Unrelated changes emit an explicit not-applicable result.
- A declared target that resolves to no mutants fails preflight.

Use the following automatic wiring:

| Job | Trigger | Order | File |
| --- | --- | --- | --- |
| `mutation-focused` | PR + protected push | Before `required-result` | `.github/workflows/validate.yml` |
| `mutation-broad` | Schedule + manual | Independent | `.github/workflows/mutation.yml` |

| Gate | Class | Pass | Fail closed | Owner |
| --- | --- | --- | --- | --- |
| `mutation-focused` | Required | Clean or valid N/A | Missing, stale or incomplete | Scope resolver |

Register the focused job exactly once in `inventory/ci/smoke-tests.yaml`, the closed-world required-job authority:

| Record | Declared smoke path | Required steps |
| --- | --- | --- |
| `mutation-focused` | `reports/smoke/mutation-focused.json` | tools, scope, baseline, mutation, evidence |

The existing emitter also writes `reports/ci/mutation-focused.json`. A valid not-applicable selection completes every
required step and records its reason; it does not omit or skip evidence. Extend
`tests/python/test_ci_required_result.py` with one table-driven rejection matrix over valid evidence for missing, stale,
failed and incomplete mutation receipts. Extend `tests/python/test_validate_workflow_policy.py` to require the
inventory/workflow job-set match, unconditional focused job, exact-SHA emission and `required-result.needs` dependency.

The focused job publishes selected modules, tool version, baseline result and mutation statistics. Add it to
`required-result.needs` and aggregate its exact-SHA evidence. Survivors, timeouts, missing tests, suspicious results,
unchecked mutants and missing or stale evidence fail. A proven equivalent mutant may use only the narrowest supported
line-level exclusion with its equivalence stated next to the code. The broad job records untouched legacy gaps but does
not replace the required focused result.

Kill the original Agent survivors with behavioral tests. Rejection matrices use one parameterized test over an
immutable valid baseline, change one invariant per row, and assert rejection plus preservation or cleanup. Merge only
after the focused scope has zero unexplained mutants, then close #163 with the replacement link.

### CP1 recovery checkpoint

A failed exact-candidate Agent connect left a fully journaled `PENDING` installation. The public delete path must plan
and confirm cleanup of that exact-owned journal through the existing installation-compensation implementation; it must
continue rejecting changed IDs, UIDs, scope or journal state. A `DELETING` continuation without connected-runtime rows
must remain resumable. Add the failing routing and confirmation tests first, prove the expected failure in authoritative
CI, then make the smallest production change in `cluster_agent/delete.py`; its test-owner entry in `pyproject.toml`
keeps that module in focused mutation. After green CI, use the fixed candidate to clean the recorded run, verify
absence, and renew the policy-required live receipts before final QA.

## CP2: exact-candidate live smoke

Live smoke is the short feedback loop for the capability just implemented, not the full release suite. For capability
`X`, run only `X`: reuse its declared fixture, install the exact candidate, exercise the new behavior, read it back,
repeat only when idempotency belongs to `X`, clean up `X`'s owned resources, and stop.

Reuse the existing owners:

- `tools/skillkit/live_smoke.py` owns deterministic GitHub/GitLab fixtures, native-ID guards and provider cleanup.
- `RunScope` and `ResourceSet` own Kubernetes ownership, UID-bound deletion and absence checks.
- Existing mirror qualification owns the proven plan/apply/read-back/no-op/cleanup pattern.

Add `tools/skillkit/smoke_workflow.py` as the shared state machine and keep `tools/live-smoke.py` thin. Component cases
use:

```text
tools/live-smoke-cases/<component>/case.json
tools/live-smoke-cases/<component>/run.py
```

Each runner delegates lifecycle work to the shared state machine. Each schema-validated case declares its operation
class, availability, inventory target, reason, evidence, concurrency key and hard time budget.

CP2 makes `access-readback`, `agent-lifecycle` and `mirror-lifecycle` runnable. It records `offline-discovery` as
pending until CP3 and `kubernetes-executor` as pending until CP4. A pending case cannot apply or emit a passing receipt.
Its owning checkpoint changes it to runnable only when the capability and its tests exist on that candidate.

Operation classes have different required steps:

- **Offline/read-only:** install and exercise the exact candidate, prove expected output and zero external mutation.
- **Borrowed live read:** record protected identities before and after and prove no write.
- **Owned mutation:** live plan, confirmed apply, independent read-back, required no-op, planned cleanup, absence and
  repeat-delete no-op.

The existing [live-smoke inventory](../2026-10-31/live-smoke-inventory.md) remains the allocation and run-budget
authority. Case files reference its locked assets; they do not create another asset authority. Any future migration to
machine-readable allocation data must be atomic and preserve its protected identities, billing limits and run rules.

The [live-smoke guideline](live-smoke-guideline.md) owns the required behavior, target and hard total for every current
case. Exceeding a row fails the smoke design; split, reuse or optimize the case instead of increasing its timeout.
One active run is allowed per fixture. Independent targets may run in parallel; the same target serializes. A
development loop runs only the changed capability's row, and the aggregate runs once at CP6.

## CP3: PR #174

Update #174 from the merged foundations. Preserve lazy imports so installed merge-request and pipeline commands produce
`--help` and `--describe` from an unrelated directory without Kubernetes, sockets, subprocesses, targets or credentials.

The `offline-discovery` case proves zero external mutation within two minutes. Renew policy-required access, Agent and
mirror receipts through their own table rows; do not pretend the offline case itself creates or deletes live fixtures.
Merge only the exact reviewed and green head.

## CP4: PR #173

Preserve `--executor shell|kubernetes` with `shell` as default and optional Kubernetes-only `--chart-version`. Resolve
the chart version, application version, source and archive digest during the live plan and bind them to confirmation.

Reuse shared Helm code. Close current findings for official archive/digest formats, no-op verification, immediate
pre-install absence, Secret read-back, partial-state reconciliation and retry-safe uninstall.

Extend the existing chart-selection, Helm-values and Helm-deployment tests. Include every changed Helm and
runner-manager module in coverage and focused mutation. Test version selection, overrides, values, Secret references,
concurrent installation, partial state, repeated cleanup and borrowed-namespace preservation.

The `kubernetes-executor` row deploys the exact candidate and runs one minimal consumer job. It reads back the job, Pod,
image/toolbox digest, selected runner protection and actual tags. Workload cleanup must leave the manager and borrowed
namespaces present. Final teardown then removes only run-owned manager and Helm resources, proves absence, and repeats
cleanup as a no-op within ten minutes. It never deletes a borrowed namespace or the reusable repository.

## CP5: PR #164

Reconcile the CI17 phase documents to the resulting `main`:

- Mark delivered M1 health and pause/resume behavior as implemented.
- Create the operator namespace before namespaced prerequisites.
- Keep Device Plugin and DRA monitoring paths mode-correct.
- Give every gate an owner, rejection rule and fail-closed evidence condition.
- Use the required MachineConfigPool scope arguments.
- Cite authority for mutation and teardown scope; otherwise mark it proposed or unverified.

Do not implement future CI17 runtime phases in this pull request.

## CP7: separate Bash pilot

Start from green `main`; this PR is not on the four-PR critical path. Keep the Python 80% gate unchanged and report Bash
coverage separately.

Use the existing `bless_select_shell` function and Bats test as the first bounded slice. Pin a verified Linux
kcov/Bats pair in authoritative GitHub CI. Require a positive denominator, canonical source paths, a known executed
line, a deliberately unexecuted control line, and real Bats success.

Use one immutable valid extensionless Bash fixture and a table that changes one property per row. In disposable copies,
prove two valid mutants are killed: remove Bash-shebang recognition and accept a Python shebang. Syntax errors, harness
errors, timeouts, unrelated failures and missing evidence do not count as kills. Reuse a thin manifest-driven runner
for later shell families; do not introduce a generic parser or an unqualified mutation dependency.

## Merge gates

For each checkpoint:

1. Reuse existing libraries and remove dead code, duplication and hardcoded environment values in touched modules.
2. Run the declared static, typing, schema, documentation, coverage and focused mutation gates on the exact candidate.
3. Run only the applicable live-smoke row during development.
4. Reach an exact green candidate, then run the final contract audit for reuse, typing, complexity, concurrency,
   tests, documentation leanness and evidence.
5. If the candidate changes, rerun affected evidence on the new revision.
6. Merge with an exact-head guard, read back `main`, and advance the checkpoint table.

Performance review rejects repeated scans and superlinear joins when indexed O(1) lookup or O(N) processing is
available. Independent non-mutating work may run concurrently; operations sharing mutable state remain serialized.

## Traceability

| Requirement | Implementation / document | Test or gate | Observed state |
| --- | --- | --- | --- |
| #163 mutation intent | Workflow and `pyproject.toml` | No unexplained mutants | IN_FLIGHT / CP1 (#176 + #179) |
| Practical coverage | Config and reports | 80% branch floor | EXISTING; expand later |
| Exact implementation | Smoke workflow and cases | Locked target/time evidence | PLANNED / CP2 |
| Asset safety | Inventory and lifecycle owners | ID/UID and absence proof | EXISTING; extend in CP2 |
| Offline discovery | #174 entrypoints and tests | Two-minute zero-write case | PENDING MAIN / CP3 |
| Kubernetes executor | #173 runner and Helm modules | Tests, mutation and G-005 | MERGED e8944d3 (CP4); G-005 open |
| CI17 reconciliation | #164 documents | Docs gates and contract audit | MERGED feaf555 (CP5); Phase 0 docs PR #188 |
| CI15 Conda bootstrap | PR #177 (`c42344b`) | G-003 live proof | OPEN (Phase 5) |
| Runtime resilience | PR #186, partial Agent install cleanup | Required CI passed | MERGED `3d868ac` |
| Cleanup attach error | PR #187 (`8cdc6c3`, `#183`) | `test_agent_cleanup_qualification.py` | MERGED 8cdc6c3 |
| Bounded execution | This checkpoint table | One active checkpoint | READY / CP0 |
| Shell quality | `bless.bash`, Bats and workflow | kcov plus killed mutants | DEFERRED / CP7 |
