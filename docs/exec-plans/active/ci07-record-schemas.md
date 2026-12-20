# Complete the original record-schema coverage using the current validation owners

This living ExecPlan follows [docs/PLANS.md](../../PLANS.md). Its scope comes from [CI07][phase].
Reconciliation baseline: `ff1fdc8b2fee89486f63f6534be20c784bf119b4`. Phase requirements and status wording remain unchanged.

## Purpose / Big Picture

A reader or command can validate each declared record against its owned schema and receive a useful failure
location. CI07 also specifies schema identity and version rules; the remaining work is coverage and the missing
generic validation capability, not creating a second schema policy.

## Progress

- [x] CI07-R1: source and existing test locations reconciled at the baseline above.
- [x] Root and installed schemas, offline installed-schema validation, pairing and metaschema checks exist.
- [x] CI07-M1: producers mapped to schemas at `9c3a9da` and the uncovered record families identified; see the
  [producer map](#producer-map-ci07-m1).
- [ ] CI07-M1: for each uncovered kind, record the fields inside `records` items and nested objects, the enums other
  than `status` and the types in the refused records, before its contract is written.
- [ ] Deliver the remaining generic record inventory and validation behavior through existing shared owners.
- [ ] Prove the phase version/identity rules and full selected-record read-back.

## Surprises & Discoveries

CI07 names a historical `scripts/check.sh schemas` route, while current checks live in the shared static
library and GitHub workflow. The absence of that old script is not evidence that schema checking is absent.
Conversely, the presence of many schemas does not prove all record producers and version transitions are covered.

The observations below were made while mapping producers for CI07-M1 at `9c3a9da`. They are recorded and not
resolved here, and the phase document is unchanged.

- Observation: the phase lists 17 report kinds and the manifest declares 34.
  Evidence: `jq -r '[.commands[].report_kind] | unique | length' ci-skills/tools.json` prints `34`. Each of the 17
  added kinds names a result schema for every verb, except `reference_next`, whose answers use the two proposition
  schemas.
- Observation: the phase places one `<kind>.schema.json` per report kind under `schemas/`. The result schemas on
  main are 18 files under `ci-skills/schemas/results/`, and two of them serve several kinds.
  Evidence: the `kind` enum of `gitlab-action.schema.json` holds seven kinds and that of
  `toolbox-workflow.schema.json` five.
- Observation: the pipeline watch record has another producer than the one the phase names.
  Evidence: `core/gitlab_pipelines.py` is absent, and `core/gitlab/gitlab_pipeline_watch.py` builds the record.
- Observation: `access_check` and `gitlab_access` do not use the shared envelope.
  Evidence: `check_access` in `access/access.py` and `check_gitlab_operation_access` in `access/gitlab.py` build
  their records without `report()`, and neither record has `records`, `filters` or `summary`.
- Observation: `ci_api` and `ci_binary_build` print no record of their own kind on success.
  Evidence: `_output` in `core/read_cli.py` writes the callback's value as returned. The kind appears on stdout only
  in the blocked record that `_write_structured_failure` writes for JSON and YAML output.
- Observation: the kind `skill_install` names two records with different fields.
  Evidence: `schemas/skill-installation-identity.schema.json` describes the identity file `INSTALLATION.json` that
  `_write_installation_identity` writes. The installer's printed result carries the same kind with `source`,
  `destination` and `action`, which that schema's closed field list does not hold.
- Observation: no code, test or workflow file names `skill-manifest.schema.json` or `skill-index.schema.json`.
  Evidence: a search of the tree finds each name only under `docs/` and inside its own schema file. Whether
  `ci-skills/tools.json` satisfies the manifest schema was not run for this map.

## Decision Log

DEC-CI07-01: derive remaining work from the unchanged phase and current implementation. Existing code is reused;
open phase decisions remain open. This reconciliation introduces no command, schema, gate or runtime behavior.

## Outcomes & Retrospective

Current tests cover selected schemas; generic inventory, missing families and version-diff enforcement remain open.
The plan remains active. No remaining feature work or live validation was executed during this documentation change.

CI07-M1 outcome, read at `9c3a9da`: of the phase's fifteen schema rows, six have both a producer and a schema on
main, one has a schema and no producer, two have a record and no schema, five have neither, and one is superseded.
Of the 17 original report kinds, four name a result schema for every verb, two leave their `get` verb without one,
and eleven name none. The map changed no schema, producer or check. The nested depth named in Progress and the two
later items stay open.

## Context and Orientation

Schemas already exist under `schemas/` and `ci-skills/schemas/results/`.
`ci-skills/lib/python/core/schema.py` exposes `load_schema` and `validate_specification` for offline validation.
`lib/bash/automation/bless.bash` owns JSON/schema pairing and metaschema checks; the validation workflow also checks
selected result contracts. The proposed `tools/skillkit/schema.py` and `tools/check_schemas.py` are absent.
Missing original families include frontmatter, vendor records, tool operations, reference indexes, OpenAI metadata
and the common command-result envelope. An existing skill-index schema has no generic CI01 producer yet.

## Plan of Work

### CI07-M1: map producer coverage before adding contracts

Start with CI07 Schemas, Identity, Rules every schema follows, Pointers and Versions. Compare each original record
kind with its actual producer and schema, including `tools/render_manifest.py` and installed command results.
Reuse existing schemas for covered kinds. For each uncovered kind, record its exact producer, repository-relative
schema path, fields/types/enums and original invariants before implementing the contract. Preserve CI07 ownership;
this reconciliation does not approve a replacement record shape or a new schema constraint.

### CI07-M2: deliver the missing generic validator

The phase assigns the reusable record walk/validation to `tools/skillkit/schema.py` and a thin
`tools/check_schemas.py --root . --json` entrypoint. Reuse current offline schema loading and registered pairing
facilities rather than copying validation. Resolve the historical CI03 gate-route reference against the existing
workflow before wiring the capability; do not restore an obsolete gate framework. The observable result is the
phase's `schema_check` record naming each validated file/schema/version or each failing file, JSON path and rule.

### CI07-M3: finish versioned coverage with the producing phases

CI01 owns metadata/index producers; CI02 binds result contracts; CI08/CI09 introduce routing and reference records.
Deliver each missing schema with its actual producer. Exercise valid and invalid records, offline references and
version transitions through existing schema tests and checks. Full coverage needs an explicit producer inventory;
passing the currently selected metaschema files alone is insufficient.

## Concrete Steps

Work from the repository root in the existing GitHub validation environment. The following focused commands inspect
current coverage; run them again after each corresponding implementation delta and expect exit 0 with no failures.
They do not themselves establish that unimplemented phase behavior works.

    python -W error -m pytest -q tests/python/test_propositions.py tests/python/test_installed_package.py tests/python/test_ci15_contracts.py

Use the existing pipeline and receipt route; no new CI job or gate is proposed here. The workflow supplies its
candidate revision, and the [smoke inventory][smoke] owns required steps and evidence paths.

| Variable Name | Type | Default / Required | Source / Scope | Description & Invariants |
| --- | --- | --- | --- | --- |
| `CI_SOURCE_SHA` | string | Required | [Workflow][workflow] | Exact candidate under validation |

| Pipeline / Job Name | Type / Trigger | Stage / Order | File Path | Required Inputs & Artifacts |
| --- | --- | --- | --- | --- |
| `validate` | PR/push/manual/scheduled | Parallel checks | [Workflow][workflow] | Candidate; validate evidence |
| `gate-ci-skills-endpoints` | Same workflow | Parallel checks | [Workflow][workflow] | Candidate; endpoint evidence |
| `test-install` | Same workflow | Parallel checks | [Workflow][workflow] | Candidate; package evidence |
| `required-result` | Same workflow | After required jobs | [Workflow][workflow] | Exact-candidate job evidence |

| Gate ID | Gate Type / Class | Pass Condition | Fail-Closed Condition | Producer / Owner |
| --- | --- | --- | --- | --- |
| `ci-skills/required` | Required CI | All required evidence | Missing/failed evidence | [Aggregator][aggregate] |
| CI07 acceptance | Phase proof | Original scope proven | Original gaps remain | [Phase gates][phase-gates] |

The second row refers to the phase's existing acceptance, not a newly registered automated gate. Its named checks,
including historical or proposed routes, retain the status recorded by their owner.

## Validation and Acceptance

The eventual `schema_check` lists every committed record within CI07's declared scope and its schema/version;
invalid records identify the exact file, JSON path and rule. References resolve offline. Existing contracts stay
compatible, and version changes follow the original Versions section. Run the current schema and pairing checks
through the existing workflow; the proposed generic command is not executable at this snapshot.

## Idempotence and Recovery

The reconciliation is read-only with respect to runtime state. Future implementation uses the existing confirmation,
read-back and recovery behavior of the affected command; a retry first reconciles observed state. Preserve caller-owned
resources and keep evidence tied to the selected candidate. Do not repeat an uncertain mutation solely to obtain proof.

## Artifacts and Notes

The baseline source paths above and the focused test files are the evidence for this reconciliation. Test execution
and new live receipts are not claimed. Link each later delivery and its exact-candidate evidence here when available.
The [plan map](../../plans/index.md) connects this plan to sibling phases and the existing gates.

### Producer map (CI07-M1)

Read at `9c3a9dad9000e79b51f2ef13cbded21e02fb356c` from the code, the manifest and the committed records. No
command was run against a live system. The [phase][phase] owns the inventory and its status words; this map adds
what main holds for each row and changes none of them. Paths that start with `core/` or `access/` are under
`ci-skills/lib/python/`. In the schema columns, `root` is `schemas/<name>.schema.json` and `installed` is the file
of that name under `ci-skills/schemas/`.

Schema rows of the phase table. The last column lists where the schema file is named, which does not show that
every record is checked there.

| Phase row | Producer on main | Schema file | Named in |
| --- | --- | --- | --- |
| `skill-frontmatter` | hand-written block of `ci-skills/SKILL.md` | none | n/a |
| `skill-manifest` | `manifest()` in `core/catalog.py`, written by `tools/render_manifest.py` | root | docs only |
| `skill-index` | none | root | docs only |
| `reference-next` | `proposition()` in `core/catalog.py` | root, installed | tests |
| `reference-section` | `section_document()` in `core/navigate_references.py` | root | tests |
| `gitlab-pipeline-watch` | `core/gitlab/gitlab_pipeline_watch.py` | root, installed | manifest, workflow, tests |
| `vendor-lock` | none | none | n/a |
| `vendor-declarations` | none | none | n/a |
| `tool-operations` | none | none | n/a |
| `reference-index` | none | none | n/a |
| `openai-agent-metadata` | none | none | n/a |
| `smoke-case` | superseded in the phase | n/a | n/a |
| `command-contract` | `describe()` in `core/catalog.py` | root | tests |
| `command-result` | `report()` in `core/report.py` | none | n/a |
| `ci_skills_endpoints` | `tools/skillkit/endpoint_gate.py` | root | workflow, tests |

The two installed copies are byte-identical to their root files; the installed watch schema sits under `results/`.

Report kinds. The manifest owns the pairing of verb and result schema, so the covered pairs are not copied here.
It declares 34 kinds. Twenty-four commands have verbs, 63 in all, and 58 of them name one of 16 files under
`ci-skills/schemas/results/` in `result_schema`. This prints the verbs that name none:

    jq -r '.commands | to_entries[] | .key as $c | (.value.subcommands // {}) | to_entries[]
      | select(.value.result_schema == null) | "\($c) \(.key)"' ci-skills/tools.json

It prints `bin/ci-api check`, `bin/ci-api get`, `gitlab_access.py check`, `gitlab_job.py get` and
`gitlab_pipeline.py get`. Ten commands have no verbs and name no result schema: `access_check.py`,
`bin/ci-binary-build`, `ceph_cluster.py`, `ceph_kernel.py`, `cilium_node.py`, `cilium_status.py`, `event_trace.py`,
`k8s_verify_mtu_consistency.py`, `storage_report.py` and `reference.py`, whose answers use the proposition schemas
in the table above.

Uncovered report kinds: eleven kinds and two verbs. The eleven kinds are in the phase's original list, which gives
each the path `schemas/<kind>.schema.json`. Their original invariants are the phase's Rules every schema follows;
the phase states none that is specific to one of these kinds. The shared envelope is `report()` in `core/report.py`:
`schema_version` (string, `1.0`), `kind` (string), `captured_at` (string), `target` (string), `filters` (object),
`records` (array), `errors` (array), `status` (string, `PASS` or `PARTIAL`) and `summary` (object with integer
`record_count` and `error_count`). A refused call sets `status` to `BLOCKED`. For a command that runs through
`_execute_report` in `core/cli.py`, the refused record is the one `_failure` builds: `schema_version`, `kind`,
`status`, `captured_at`, `execution_host`, `tested_revision`, `errors` and `summary`, with `cleanup` and
`safe_next_step` when set.

- `access_check`: `check_access` in `access/access.py`, without the envelope, printed by `execute_access` in
  `core/cli.py`. The candidate receipt holds `schema_version`, `kind`, `status`, `captured_at`, `execution_host`,
  `profile`, `target_file`, `target_selection`, `target_source` and `tested_revision` (strings), `publication`
  (boolean), `blocking_live_checks` (array), and `consuming_project`, `credential_sources`, `live_checks`,
  `routing`, `skill`, `surfaces` and `targets` (objects).
- `gitlab_access`: `check_gitlab_operation_access` in `access/gitlab.py`, without the envelope. The committed
  receipts hold `schema_version`, `kind`, `status`, `captured_at`, `execution_host`, `origin`, `target_source`,
  `target_file`, `credential_source` and `credential_digest` (strings), `skill`, `identity` and `target` (objects),
  and `observed_capability` and `errors` (arrays).
- `ceph_kernel` and `cilium_node`: `run` in `core/kubernetes/node_local_cli.py` prints the record. On success it
  is the envelope from `_node_report` in `core/kubernetes/node_local.py` plus `execution_host` (string) and
  `selected_pod` (object), then `access` and `kubernetes` (objects) and `target_file` and `target_source`
  (strings). The committed `ceph_kernel` record adds `actions` and `command` (arrays), `limits` (object) and
  `truncated` (boolean); the `cilium_node` one adds `commands` (array) and `safe_next_step` (null in that record).
  A refused call prints the runner's own record: `schema_version`, `kind`, `captured_at`, `execution_host`,
  `target`, `records`, `errors` and `summary`, with `status`, `safe_next_step`, and `access_failures` when access
  is refused.
- `ceph_cluster`: `read` in `core/kubernetes/ceph_cluster.py`; the envelope plus `queries` (object).
- `cilium_status`: `report` in `core/kubernetes/cilium_status.py`; the envelope plus `daemonsets`, `operators` and
  `ciliumnodes` (arrays of objects).
- `event_trace`: `report` in `core/kubernetes/events.py`; the envelope plus `compatibility_fallback` (object), set
  only on a fallback.
- `storage_report`: `report` in `core/kubernetes/storage.py`; the envelope plus `inventory` and
  `controller_inventory` (objects of integer counts), `nodes` and `storage_classes` (arrays of objects) and
  `csi_drivers` (array of strings).
- `k8s_verify_mtu_consistency`: `run` and `report` in `core/kubernetes/mtu_consistency.py`. The committed record
  holds the envelope plus `condition`, `debug_marker`, `execution_host`, `namespace`, `plan_digest`, `run_id`,
  `target_file`, `target_source` and `tested_revision` (strings), `access_proven` (boolean), `access` and `cleanup`
  (objects), and `findings`, `mtu_values`, `planned_nodes` and `side_effects` (arrays). The code also writes
  `safe_next_step`, and `_base_result` writes `plan`.
- `ci_api` and `ci_binary_build`: `_output` in `core/read_cli.py`. Success output is the callback's value and
  carries no report kind: for `ci_api` the provider's value, the identity or a request plan, and for
  `ci_binary_build` a mapping with `mode`, `fingerprint` and `plan`. For JSON and YAML output a refused call writes
  the blocked record: `schema_version`, `kind`, `status`, `error`, `reason` and `safe_next_step` (strings) and
  `exit_code` (integer).
- `gitlab_job get`: `collect_gitlab_job` in `core/gitlab/job_read.py`, completed by `execute_gitlab_job` in
  `core/gitlab/cli.py`; the envelope plus `execution_host`, `tested_revision` and `target_source` (strings) and
  `access` and `skill` (objects), typed as the two committed `get` records hold them.
- `gitlab_pipeline get`: `_get` in `ci-skills/bin/gitlab_pipeline.py`. The committed record holds the envelope
  plus `execution_host`, `tested_revision` and `target_source` (strings) and `access` and `skill` (objects). A dry
  run sets `status` to `DRY_RUN` and adds `collection_probes` (array).

`ceph_cluster`, `cilium_status`, `event_trace` and `storage_report` run through `_collector_report` in
`core/cli.py`, which adds `access` (object). No record of these four is committed under `tests/`, so their types
come from the emitting code.

Depth of this map: top-level fields with their JSON types, and the `status` values `PASS`, `PARTIAL`, `BLOCKED`
and `DRY_RUN`. A type comes from a committed record where one exists and from the emitting code otherwise. Apart
from the two counts in the envelope's `summary`, fields inside `records` items and inside nested objects are not
listed. The types in the two refused records, the one `_failure` builds and the node runner's own, were not read.
Progress keeps this remainder as an open item.

Maintenance and planned results the phase lists beside the report kinds:

| Kind | Producer on main | Schema on main |
| --- | --- | --- |
| `gitlab_runner_smoke_cleanup` | no writer, as the phase states | open object |
| `live_acceptance` | `main` in `tools/check_live_acceptance.py` | none |
| `project_neutrality` | `scan` in `tools/check_project_neutrality.py` | none |
| `manifest_check`, `manifest_render` | `main` in `tools/render_manifest.py` | none |
| `schema_check` | none | none |
| `skill_install` | `tools/install_ci_skills.py` | identity file only; none for the printed result |
| `skill_vendor_check`, `skill_vendor_update` | none | none |
| `reference_verify` | none | none |

The runner cleanup record is the `smoke_cleanup` property of `results/gitlab-action.schema.json`, which accepts any
object, and `tools/check_live_acceptance.py` reads it. The two manifest results carry `kind`, `manifest` and
`status`, and `manifest_render` adds `bytes`; neither stamps `schema_version`. `project_neutrality` carries
`schema_version`, `kind`, `status`, `files_scanned` and `violations`. `live_acceptance` carries `schema_version`,
`kind`, `status`, `mode`, the tested revision, `accepted` and `problems`;
`schemas/live-acceptance-policy.schema.json` describes its input policy, not this result.

Records on main that the phase's inventory does not list:

| Record | Producer or reader on main | Schema on main |
| --- | --- | --- |
| command help | `core/help.py` | root, `command-help` |
| `ci_skills_portability` | `record` in `tools/skillkit/portability_gate.py` | root, `ci_skills_portability` |
| required CI job and smoke results | read by `tools/ci_required_result.py` | root, `ci-result`, `smoke-result` |
| `gitlab_agent_ci_access` | `core/gitlab/cluster_agent/ci_access.py` | installed, `gitlab-agent-ci-access` |
| `gitlab_agent_ownership` | `fresh.py`, `recovery.py` in `core/gitlab/cluster_agent/` | installed, same name |
| `gitlab_mirror_smoke_cleanup` | `tools/skillkit/mirror_qualification.py` | nested in `results/gitlab-mirror` |
| `changed_paths` | `classify` in `tools/classify_changed_paths.py` | none |
| `skill_install_recovery` | `tools/install_ci_skills.py` | none |

The schemas for what a command reads (the agent, mirror, tool pod, toolbox and artifact destination inputs, the
toolchain dependencies and the live-acceptance policy) and the nested `gitlab-routing` and `runner-scope`
definitions are outside the phase's inventory of produced records and are not mapped here.

## Interfaces and Dependencies

Reuse `core/schema.py`, the existing schema directories and shared JSON/schema pairing checks. Exact object
contracts remain the original phase plus their current schema owners. Missing vendor/reference families depend
on their producing phases; do not add schema-only deliverables without the associated capability.

Revision DEC-CI07-01: extracted remaining delivery from the original phase after comparing current code;
kept phase requirements and status wording unchanged so reconciliation can be reviewed separately.

Revision CI07-M1: added the producer map and its observations after reading main at `9c3a9da`, ticked the mapping
item and kept the nested depth as an open item. Requirements, gates and the two later milestones are unchanged.

[phase]: ../../phases/CI07-SCHEMA.md
[phase-gates]: ../../phases/CI07-SCHEMA.md#validation
[workflow]: ../../../.github/workflows/validate.yml
[smoke]: ../../../inventory/ci/smoke-tests.yaml
[aggregate]: ../../../tools/ci_required_result.py
