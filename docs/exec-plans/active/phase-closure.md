# Close the open phases one pull request at a time

This ExecPlan is a living document. The sections `Progress`, `Surprises & Discoveries`, `Decision Log`, and
`Outcomes & Retrospective` must be kept up to date as work proceeds. It is maintained in accordance with
[docs/PLANS.md](../../PLANS.md).

## Purpose / Big Picture

ci-skills gives an agent installed commands for GitLab, Kubernetes, OpenShift and Harbor work. Its delivery is tracked
phase by phase, and eleven plans are still open with forty-four unticked items between them. A maintainer who asks
which phase can close, and what the next pull request is, has to read all eleven plans to find out.

After this plan that answer is one table. Every unticked item is one numbered slice that names the plan it belongs
to, what it waits for and the proof that closes it. A contributor picks a slice whose prerequisites are met and
delivers it as one pull request, or as the few its owning plan names, and the owning plan ticks its item. A plan
with no unticked item left moves to
`docs/exec-plans/completed/` in a pull request of its own, and the [plan index][index] shows it as completed. The
effect is visible by counting the plans left in `docs/exec-plans/active/`.

## Progress

Each item below is ticked by the pull request that moves the named plan to `docs/exec-plans/completed/`. The unticked
items inside a plan stay in that plan; this list does not repeat them.

- [x] (PC-BASE) Read the eleven open plans at `7b2f606`, sorted their forty-four unticked items and recorded the
  order below.
- [ ] (PC-CLOSE-LC) [Low-context commands][lc] moved to completed (slices PC-01 to PC-08).
- [ ] (PC-CLOSE-CI09) [CI09 reference navigation][p09] moved to completed (slices PC-09 to PC-11).
- [ ] (PC-CLOSE-CI07) [CI07 record schemas][p07] moved to completed (slices PC-12 to PC-14).
- [ ] (PC-CLOSE-CI02) [CI02 command-line contract][p02] moved to completed (slices PC-15 to PC-17).
- [ ] (PC-CLOSE-CI08) [CI08 routing][p08] moved to completed (slices PC-18 to PC-20).
- [ ] (PC-CLOSE-CI01) [CI01 skill catalog][p01] moved to completed (slices PC-21 to PC-23).
- [ ] (PC-CLOSE-HOOK) [Session hooks][hook] moved to completed (slices PC-24 to PC-26).
- [ ] (PC-CLOSE-CI11) [CI11 tool delivery][p11] moved to completed (slices PC-27 to PC-30).
- [x] (PC-CLOSE-CI15) [CI15 runner workflows][p15] moved to completed (slices PC-31 to PC-35).
- [ ] (PC-CLOSE-CI16) [CI16 OLM operator][p16] moved to completed (slices PC-36 to PC-39).
- [ ] (PC-CLOSE-CI17) [CI17 NVIDIA GPU operator][p17] moved to completed (slices PC-40 to PC-44).

## Surprises & Discoveries

- Observation: more than half of the installed commands cannot print their help where the Kubernetes Python package
  is absent.
  Evidence: at `7b2f606`, with that package made unimportable, 16 of 34 commands answered `--help` and `--describe`
  and 18 stopped with an import error. Slice PC-01 removes this failure for the merge-request and pipeline commands.
- Observation: one shipped reference is not registered with the navigator.
  Evidence: at `7b2f606`, `reference.py get ocp-node-image --json` returned `reference_unknown` while the other 31
  files under `ci-skills/references/` were reachable. CI09-M1 names this gap.
- Observation: the short guide asked for by low-context H8 already exists, while the H8 item is unticked.
  Evidence: at `7b2f606` `ci-skills/SKILL.md` is 101 lines. H8 also asks for a consumer replay on the installed
  candidate, which that plan's Outcomes section still lists as owed, so only part of the item is delivered.
- Observation: CI08-M2 tells the contributor to move guide sections 4 to 6 unchanged into a reference, and the guide
  no longer has those sections.
  Evidence: `6c7c0cd` shortened the guide to four sections and no reference received the three removed ones. Their
  last text is in the guide at the parent of `6c7c0cd`, which is where slice PC-19 takes it from.
- Observation: the Conda bootstrap code for CI15-M2 is on main as `f90ee57`, while its item stays unticked.
  Evidence: the item also asks to qualify both runner paths on the current candidate, which the
  [debt tracker][debt] row TD-16 lists as open.
- Observation: a change to the shared catalog module fails the mutation job at this baseline.
  Evidence: the change under review for PC-09 was mutated across 922 mutants of that module; 920 were killed and 2
  survived. An assertion written to kill the two reached main after this baseline; a slice that edits the module
  starts from a main that has it, and `mutation-focused` has yet to run on the module with it.
- Observation: CI02-M3 asks CI07 for the per-kind result schemas, and CI07-M3 delivers each schema with the slice
  that produces the record.
  Evidence: both milestones name the other. They close together: PC-17 carries the schemas for the records it
  binds, and PC-14 is ticked after it.

## Decision Log

- Decision DEC-PC-01: The owning plans keep their requirements, gates and Progress. This plan orders their unticked
  items and records which plans have closed.
  Status: ACCEPTED
  Rationale: A requirement has one owner. A second copy of an item would drift from the first.
  Governing Ref: [docs/PLANS.md](../../PLANS.md), layout rules for active and completed plans.
- Decision DEC-PC-02: Order follows what a slice needs from an earlier one. Where the owning plan states that need,
  its statement is used. Where it is silent, the reading is listed for confirmation under Slice order.
  Status: ACCEPTED
  Rationale: The [roadmap][roadmap] and the phase documents own scope and order; this plan adds none of its own.
  Governing Ref: [roadmap][roadmap] and each owning plan's Plan of Work.
- Decision DEC-PC-03: Moving a plan to completed, and correcting a line in an owning plan, are each a pull request of
  their own.
  Status: ACCEPTED
  Rationale: A change to an existing plan is reviewed apart from the code it describes.
  Governing Ref: the shared plan standard pinned by `standards-binding.yaml`, approval chain.
- Decision DEC-PC-04: An item that waits on a maintainer decision has a slice ID, and no work on it starts until the
  decision is recorded in its owning plan.
  Status: ACCEPTED
  Rationale: The decisions listed under Concrete Steps belong to the phases, and choosing them here would change a
  phase contract.
  Governing Ref: the CI01, CI02, CI08 and CI15 plans and phases, their open decisions.
- Decision DEC-PC-05: A slice that adds or changes an operation delivers it as one atomic callback behind a thin
  command main, with state as the only hand-off, so a later combo chains it without a rewrite.
  Status: ACCEPTED
  Rationale: A combo is one main that composes atomic callbacks. An operation whose logic sits in a command main, or
  that hands data on outside state, cannot join a chain, and its slice would be reopened when a combo needs it.
  Governing Ref: sections 2 and 3 of the [contribution guide][contrib]; the Combos section of the
  [CI11 phase][ci11-phase]; How to add one in [Combos][combos].

## Outcomes & Retrospective

No plan has closed under this plan yet. At `7b2f606` eleven plans are open, eleven slices need nothing first, and
five rows wait on a maintainer. This section gains one entry each time a plan moves.

## Context and Orientation

A phase is one numbered scope of ci-skills, such as CI09 for references. Its phase document under `docs/phases/`
states the requirements and gates. Its ExecPlan, a living plan under `docs/exec-plans/`, tracks delivery in a
Progress list. An item is one line of that list, and it is unticked until its work and proof are recorded. The
[plan index][index] maps every phase to its plan, and the [debt tracker][debt] lists deferred work by TD number.

The shared plan standard keeps a plan in `docs/exec-plans/active/` while implementation or required verification
remains, and moves it to `docs/exec-plans/completed/` when acceptance evidence and the outcome are recorded. The
plans already completed have no unticked item, and that is the test this plan uses.

The [roadmap][roadmap] and [priorities][priorities] own delivery scope and order. The first priority asks for a done
or not done classification of every phase and for the missing implementations. The roadmap asks that CI01, CI02, CI07
and CI08 be audited against installed behavior before a status is assigned. This plan is that classification turned
into an order of work, and it changes neither file.

A slice is the piece of work that ticks one item. It is at least one pull request; the owning plan may name more,
as low-context H1 and H6 and the CI11 groups do. A candidate is the exact commit a pull request proposes. The bench
is the live GitLab, Kubernetes, OpenShift and Harbor environment selected by the caller's target file, where an
installed candidate is run for proof. A receipt is the recorded result of such a run.

Three pieces of work for these slices were written and not on main at `7b2f606`. Offline help for PC-01 sits on a
topic branch that conflicts with main. The registration of the unregistered reference for PC-09 and a bounded-read
fix for the GPU operator health command, which PC-40 runs, are under review.

Two groups of rows are not verified against main: CI07, and the CI11 groups C2 to C9, are taken from their plans' own
Progress and Outcomes text.

## Out of Scope

This plan adds no capability, requirement, gate, schema, variable, configuration or CI job. It does not resolve a
phase decision, rewrite a phase document or edit `.coordination/`. Items in the [debt tracker][debt] stay there unless
an owning item names them. New work from the [priorities][priorities] list starts in its own phase and plan. The
GitLab toolbelt plan closes through its own change and is not covered here.

## Plan of Work

Each milestone below is one owning plan. It is reached when every slice of that plan is delivered, the plan's items
are ticked with their evidence, and the plan has moved to completed.

### Low-context commands (PC-01 to PC-08)

The goal is that an agent can discover and use the common GitLab commands with little context. PC-01 makes the
merge-request and pipeline commands answer help without the Kubernetes package and adds the compact help record; the
plan names it the first installed delivery. PC-02 to PC-04 deliver quiet reads with classified errors, the directly
installed short commands and the callback-backed reads. PC-05 to PC-07 add the merge-request listing and diff, the
pending-job and failed-job reads and the head-checked merge, under the short command names PC-03 installs. PC-08
replays the consumer tasks on the installed candidate. The result is seen by running the plan's consumer tasks and
comparing the context they use.

### CI09 reference navigation (PC-09 to PC-11)

The goal is that every shipped reference is reachable from the navigator and each tool shows its immediate
references. PC-09 completes those connections, including the one unregistered file. PC-10 closes the remaining
knowledge gaps and delivers the pinned update lifecycle; the phase lists one open item for it, checking the license
notice of the first vendored source against the selected upstream revision. PC-11 binds the named tool operations
to installed commands. The phase states that PC-11 is independent of source collection; its pinned-update read-back
check runs once PC-10 is delivered.
The result is seen by asking the navigator for each reference and by the pinned-update read-back the plan describes.

### CI07 record schemas (PC-12 to PC-14)

The goal is that every record an installed command or generator writes has a schema and is checked. PC-12 records
which producer writes which record and which records have no schema. PC-13 delivers the generic validator and its
check record. PC-14 has no pull request of its own: each missing schema lands with the slice that produces the record,
and the item is ticked when the last of them is on main.

### CI02 command-line contract (PC-15 to PC-17)

The goal is one command-line contract across the installed commands. PC-15 closes demonstrated differences between a
command's description and its parser. PC-16 is the maintainer's resolution of the exit-code and confirmation
decisions. PC-17 binds output and operation contracts to the commands and exercises help, describe and representative
output from the installed candidate.

### CI08 routing (PC-18 to PC-20)

The goal is that the generated manifest routes an agent to the right command and reference. PC-18 adds the phase's
routing fields through the schema and reference owners. PC-19 moves the guide's former report sections into a
reference and adds the conditional GitLab handoff. PC-20 proves that every declared route resolves in an installed copy.

### CI01 skill catalog (PC-21 to PC-23)

The goal is a validated skill index with bounded reads and a reusable installer. PC-21 delivers discovery and the
list and get reads. PC-22 moves the installer transaction into its reusable owner and extends the generated metadata.
PC-23 resolves the retained dependencies and exercises list, get and install on the selected scope.

### Session hooks (PC-24 to PC-26)

The goal is that an installed ci-skills registers its lifecycle hooks in both supported clients. PC-24 delivers the
shared processing and the first client. PC-25 delivers the second client. PC-26 collects the activation and advice
evidence from both.

### CI11 tool delivery (PC-27 to PC-30)

The goal is that the remaining tool groups are installed commands with proof. PC-27 ticks when the hook plan closes.
PC-28 delivers the descriptive entrypoints once the CI09 connections exist. PC-29 delivers the missing operations in
groups C2 to C9 and is split further by its owning plan, with C4 after C2. PC-30 ticks when each delivery has its
installed proof.

### CI15 runner workflows (PC-31 to PC-35)

The goal is that every runner variant the phase names is qualified on the bench. PC-31 qualifies the remaining
selection, namespace and protection cases. PC-32 qualifies Conda provisioning on both runner paths. PC-33 delivers the
repository-scoped fleet with its runner mode once the phase decision D-001, which the phase records as pending
approval, is approved. PC-34 runs one Kubernetes-executor job and reads it back. PC-35 qualifies the GitLab.com
variants on the project the [live-smoke inventory][inventory] allocates for it.

### CI16 OLM operator (PC-36 to PC-39)

The goal is that an agent can install an operator package, apply its shipped resource and remove both. PC-36 delivers
the install chain, PC-37 the apply chain, PC-38 the removal of what PC-37 created, and PC-39 the references, the
installed-copy proof and renewed receipts.

### CI17 NVIDIA GPU operator (PC-40 to PC-44)

The goal is that an agent can check, configure, upgrade and clean up the GPU operator. PC-40 records the three live
proofs of the delivered health, plan and pause commands, after the bounded-read fix for the health command is on
main. PC-41 to PC-43 deliver the prerequisite and policy operations, the feature operations and the upgrade and
cleanup operations under the unit gate. PC-44 delivers the staged combinations, the reference and the live
evidence.

## Concrete Steps

### Deliver one slice

Work from the repository root. Read the owning plan's milestone for the slice first; it states the files, the
behavior and the acceptance. Cut a branch from `main`, make the change, and stage it. Where the slice adds or changes
an operation, write it as one atomic callback behind a thin main, as DEC-PC-05 requires and sections 2 and 3 of the
[contribution guide][contrib] show. Run the static check on the staged files before every commit:

    ./bless.sh --staged

It ends with `bless: runtime_sync ok` and exit status 0 when the staged files pass. Open a pull request. It merges
only when the `ci-skills/required` status passes on its exact head. A change to the installed commands, their
libraries or their schemas changes the candidate's functional checksum, and the required status then needs the
candidate receipts renewed on the bench, as [Live acceptance reruns][reruns] describes. A slice of kind `bench` or
`build+bench` also records the receipt its owning plan names, taken from the installed candidate. Tick the item in
the owning plan and record the evidence there.

### Close one plan

Count the unticked items of a plan:

    grep -c -e '- \[ \]' docs/exec-plans/active/ci09-reference-navigation.md

It prints `3` at `7b2f606` and `0` when the plan can close. Then, in a pull request that contains nothing else, move
the plan and repoint every line that names it:

    git mv docs/exec-plans/active/ci09-reference-navigation.md docs/exec-plans/completed/
    git grep -n "exec-plans/active/ci09-reference-navigation.md"

The second command prints nothing when every pointer is updated. Set the plan's row in the [plan index][index] to
completed and tick the matching item in this plan's Progress.

### Slice order

Kinds: `build` is a code or reference change that passes the required status, with renewed candidate receipts when
it changes the functional checksum. `build+bench` adds a bench receipt for the new behavior.
`bench` is a bench run with no code expected. `record` writes an audit result into the owning plan. `decide` waits
on a maintainer. `follows` has no pull request of its own and ticks when the slices it needs are done. The Proof
column names the phase gate where the owning plan gives one, and otherwise points to that plan's acceptance section.

| ID | Plan | Item | Kind | Needs first | Proof |
| --- | --- | --- | --- | --- | --- |
| PC-01 | [Low-context][lc] | H1 | build | none | plan acceptance |
| PC-02 | [Low-context][lc] | H2 | build | PC-01 | plan acceptance |
| PC-03 | [Low-context][lc] | H3 | build | PC-01 | plan acceptance |
| PC-04 | [Low-context][lc] | H4 | build | PC-01 | plan acceptance |
| PC-05 | [Low-context][lc] | H5 | build+bench | PC-03 | candidate receipt |
| PC-06 | [Low-context][lc] | H6 | build+bench | PC-03 | candidate receipt |
| PC-07 | [Low-context][lc] | H7 | build+bench | PC-03 | candidate receipt |
| PC-08 | [Low-context][lc] | H8 | bench | PC-05, PC-06, PC-07 | consumer replay |
| PC-09 | [CI09][p09] | CI09-M1 | build | none | plan acceptance |
| PC-10 | [CI09][p09] | CI09-M2 | build | PC-09 | pinned-update read-back |
| PC-11 | [CI09][p09] | CI09-M3 | build | none | plan acceptance |
| PC-12 | [CI07][p07] | CI07-M1 | record | none | producer map in the plan |
| PC-13 | [CI07][p07] | CI07-M2 | build | PC-12 | `schema_check` record |
| PC-14 | [CI07][p07] | CI07-M3 | follows | PC-11, PC-17, PC-18, PC-21, PC-22 | schema tests per producer |
| PC-15 | [CI02][p02] | CI02-M1 | build | none | plan acceptance |
| PC-16 | [CI02][p02] | CI02-M2 | decide | exit and confirmation decisions | decision recorded |
| PC-17 | [CI02][p02] | CI02-M3 | build | PC-11, PC-13, PC-16 | plan acceptance |
| PC-18 | [CI08][p08] | CI08-M1 | build | PC-11, PC-13 | manifest equals catalog |
| PC-19 | [CI08][p08] | CI08-M2 | build | PC-21, vendor authority | plan acceptance |
| PC-20 | [CI08][p08] | CI08-M3 | build | PC-18, PC-19 | plan acceptance |
| PC-21 | [CI01][p01] | CI01-M1 | build | CI05 authority | plan acceptance |
| PC-22 | [CI01][p01] | CI01-M2 | build | none | installer and package tests |
| PC-23 | [CI01][p01] | CI01-M3 | build | PC-16, PC-21, PC-22, scope decision | plan acceptance |
| PC-24 | [Hooks][hook] | H-01 / H-W1 | build+bench | installer polish | H1–H5 evidence |
| PC-25 | [Hooks][hook] | H-02 / H-W2 | build+bench | PC-24 | H1–H6 evidence |
| PC-26 | [Hooks][hook] | Both-client evidence | bench | PC-25 | G1–G4 and R1 |
| PC-27 | [CI11][p11] | Lifecycle hooks | follows | PC-26 | hook plan closed |
| PC-28 | [CI11][p11] | CI11-M1 | build | PC-09 | plan acceptance |
| PC-29 | [CI11][p11] | CI11-M2, CI11-M3 | build+bench | PC-28 | proof per delivery |
| PC-30 | [CI11][p11] | CI11-M4 | follows | PC-29 | receipts per delivery |
| PC-31 | [CI15][p15] | CI15-M1 | bench | none | plan acceptance |
| PC-32 | [CI15][p15] | CI15-M2 | bench | none | G-003 |
| PC-33 | [CI15][p15] | CI15-M3, fleet | build+bench | D-001 approval | G-004 |
| PC-34 | [CI15][p15] | CI15-M3, executor | bench | none | G-005 |
| PC-35 | [CI15][p15] | CI15-M4 | bench | none | G-006 |
| PC-36 | [CI16][p16] | CI16-M2 | build+bench | none | G-CI16-02 |
| PC-37 | [CI16][p16] | CI16-M3 | build+bench | PC-36 | G-CI16-03 |
| PC-38 | [CI16][p16] | CI16-M4 | build+bench | PC-37 | G-CI16-04 |
| PC-39 | [CI16][p16] | CI16-M5 | build+bench | PC-38 | renewed receipts |
| PC-40 | [CI17][p17] | CI17-M1 live proofs | bench | health-read fix on main | G-CI17-02 to G-CI17-04 |
| PC-41 | [CI17][p17] | CI17-M2 | build | PC-37, or pre-provisioned | G-CI17-01 |
| PC-42 | [CI17][p17] | CI17-M3 | build | PC-41 | G-CI17-01 |
| PC-43 | [CI17][p17] | CI17-M4 | build | PC-38, PC-42 | G-CI17-01 |
| PC-44 | [CI17][p17] | CI17-M5 | build+bench | PC-43 | G-CI17-05 |

Eleven slices need nothing first and can start from `7b2f606`: PC-01, PC-09, PC-11, PC-12, PC-15, PC-22, PC-31,
PC-32, PC-34, PC-35 and PC-36. Four of them are bench runs with no code expected.

The owning plans state most of the Needs first cells. These are this plan's reading, where the owning plan is silent
about what the earlier slice supplies: PC-05 to PC-07 on PC-03, PC-20, PC-26, PC-37 on PC-36, PC-39, PC-42, PC-43
on PC-42, and PC-44. The contributor confirms a reading against the owning plan before starting.

### Waiting on a maintainer

| What is undecided | Where it is stated | Slices that wait |
| --- | --- | --- |
| Exit codes, the partial exit and the confirmation spelling | CI02-M2 | PC-16, PC-17, PC-23 |
| Default install scope | CI01-M3 | PC-23 |
| The absent CI05 vendor authority, debt tracker TD-04 | CI01-M1, CI01-M3, CI08-M2 | PC-19, PC-21, PC-23 |
| The fleet mechanism, scope, capacity and credential delivery, D-001 | CI15 phase | PC-33 |
| What the hook plan's installer and callback polish is, and whether it is on main | Hook plan, PR order | PC-24 |

### Variables

This plan introduces no variable. A slice relies on the two below.

| Variable Name | Type | Default / Required | Source / Scope | Description & Invariants |
| --- | --- | --- | --- | --- |
| `CI_SOURCE_SHA` | SHA | Required | Validation workflow | Exact candidate revision the evidence is bound to. |
| `CI_SKILLS_TARGET` | Path | Optional | Caller environment | Selects the target file for a bench run. |

### CI pipelines and jobs

All rows use the [validation workflow][workflow]. This plan changes none of them.

| Pipeline / Job Name | Type / Trigger | Stage / Order | File Path | Required Inputs & Artifacts |
| --- | --- | --- | --- | --- |
| `validate` | PR, push to main, schedule, manual | Parallel | [Workflow][workflow] | Candidate, schema, test results. |
| `gate-ci-skills-endpoints` | Same | Parallel | [Workflow][workflow] | Endpoint inventory and evidence. |
| `test-install` | Same | Parallel | [Workflow][workflow] | Installed package and installer results. |
| `mutation-focused` | Same | Parallel, 60-minute limit | [Workflow][workflow] | Mutation result for changed modules. |
| `required-result` | Same | After the four above | [Workflow][workflow] | Exact-head `ci-skills/required` status. |

### Verification gates

Every slice passes the repository gates in the first five rows; the [repository gate table][gates] maps each job to
its checks. The phase gates keep their definitions in the plans linked from the slice table; the last three rows
record them and add no requirement.

| Gate ID | Gate Type / Class | Pass Condition | Fail-Closed Condition | Producer / Owner |
| --- | --- | --- | --- | --- |
| `validate` | Static, behavior | Catalog, schemas and tests pass | Drift, failure, missing evidence | [CI][workflow] |
| `test-install` | Installation | Installed invocation succeeds | Wrong revision or missing proof | [CI][workflow] |
| `gate-ci-skills-endpoints` | Endpoint | Valid authority and evidence | Invalid or missing evidence | [CI][workflow] |
| `mutation-focused` | Mutation | Clean, or valid not-applicable | Missing, stale or incomplete | [CI][workflow] |
| `ci-skills/required` | GitHub status | Exact head passes | Failed, skipped or mismatched | [CI][workflow] |
| G-003 to G-006 | Live read-back | As the CI15 phase states | Evidence missing | [CI15][p15] |
| G-CI16-02 to G-CI16-04 | Live read-back | As the CI16 plan states | Evidence missing | [CI16][p16] |
| G-CI17-01 to G-CI17-05 | Unit and live | As the CI17 plan states | Evidence missing | [CI17][p17] |

## Validation and Acceptance

A slice is accepted when its pull request merges with a passing `ci-skills/required` status on its exact head, the
proof named in its row is recorded, and its item in the owning plan is ticked. A slice that adds or changes an
operation is accepted only when that operation is an atomic callback a combo can compose, as DEC-PC-05 states. A plan
is accepted as closed when it has no unticked item, its Outcomes section records the evidence, and it sits in
`docs/exec-plans/completed/` with its index row set to completed. This plan is complete when its eleven closing items
are ticked; it then moves too.

The work is bounded as follows. The mutation job mutates each changed module whole and stops at 60 minutes, so a pull
request keeps its change in the smallest owning module that delivers its behavior. A bench run stays inside the total
the [live-smoke guideline][guideline] gives its case, between two and ten minutes for the cases it lists, with one
active run per fixture. The reader of this plan is a maintainer or an agent choosing the next slice, and the slice
table is meant to answer that in one read.

## Idempotence and Recovery

A slice is independent of every slice not named in its Needs first cell, so a slice that fails its gates stays open
without holding the others. Rebase a stale slice onto `main` and run it again; ticking an item twice changes nothing.
A bench run cleans up the resources it created through its own command, as its owning plan describes, and a failed
run is cleaned before it is repeated. Moving a plan is reversed by moving the file back and restoring its pointers.

## Artifacts and Notes

Unticked items per plan at `7b2f606`, counted with the command under Concrete Steps:

| Plan | Unticked items |
| --- | ---: |
| [Low-context commands][lc] | 8 |
| [CI09 reference navigation][p09] | 3 |
| [CI07 record schemas][p07] | 3 |
| [CI02 command-line contract][p02] | 3 |
| [CI08 routing][p08] | 3 |
| [CI01 skill catalog][p01] | 3 |
| [Session hooks][hook] | 3 |
| [CI11 tool delivery][p11] | 4 |
| [CI15 runner workflows][p15] | 5 |
| [CI16 OLM operator][p16] | 4 |
| [CI17 NVIDIA GPU operator][p17] | 5 |

Three lines in owning plans no longer match main and are corrected in pull requests of their own: the low-context H1
item describes its pull request as closed while it is open, the H8 item does not record that the short guide is
delivered, and debt tracker row TD-14 still lists the guide.

## Interfaces and Dependencies

This plan depends on the eleven owning plans and their phase documents, the [plan index][index], the
[debt tracker][debt], the [roadmap][roadmap], the [priorities][priorities], the [validation workflow][workflow] and
the [live-smoke guideline][guideline]. It introduces no module, schema, command, variable or gate.

[index]: ../../plans/index.md
[gates]: ../../plans/index.md#repository-gates
[debt]: ../tech-debt-tracker.md
[roadmap]: ../../../.coordination/roadmap.md
[priorities]: ../../../.coordination/priorties.md
[workflow]: ../../../.github/workflows/validate.yml
[guideline]: ../../2026-11-28/live-smoke-guideline.md
[inventory]: ../../2026-10-31/live-smoke-inventory.md
[reruns]: ../../../README.md#live-acceptance-reruns
[contrib]: ../../contribution_guide.md
[ci11-phase]: ../../phases/CI11-TOOLS.md#combos
[combos]: ../../combos.md#how-to-add-one
[lc]: low-context-ci-commands.md
[p01]: ci01-skill-catalog.md
[p02]: ci02-command-line-contract.md
[p07]: ci07-record-schemas.md
[p08]: ci08-routing.md
[p09]: ci09-reference-navigation.md
[p11]: ci11-tool-delivery.md
[p15]: ../completed/ci15-runner-workflows.md
[p16]: ci16-olm-operator.md
[p17]: ci17-nvidia-gpu-operator.md
[hook]: skill-session-hook.md
