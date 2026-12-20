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
  than `status` and the types in the refused records, before its contract is written (completed: the
  [nested depth](#nested-depth-ci07-m1) at `5a49630`; remaining: the provider values its "Open at this depth" names).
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

CI07-M1 nested depth, read at `5a49630`: for the eleven kinds and two verbs, the fields of `records` items and of
nested objects, the closed string sets the code defines and the types of the two refused records are now recorded,
from committed records where they exist and from the emitting code otherwise. The same pass corrected four top-level
statements: the `ceph_cluster` field list, which records an access refusal or dry run of the four collectors
prints, the node runner's refused fields and the count of committed pipeline `get` records. The provider values
listed under "Open at this depth", which the code copies unchecked and no committed record holds, stay open until a
live run shows them, so the nested item stays unticked. No schema, producer or check changed.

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
`_execute_report` in `core/cli.py`, an access gate that does not pass, and a dry run, print the gate record itself:
`_diagnostic_gate` returns the `check_access` or `dry_run_access` record, whose kind is `access_check`, with
`profile` set and, on a dry run of another kind, `collection_probes` and `filters`. Argument, target, read and
output failures print the record `_failure` builds: `schema_version`, `kind`, `status`, `captured_at`,
`execution_host`, `tested_revision`, `errors` and `summary`, with `cleanup` and `safe_next_step` when set.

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
  A refused call prints the runner's own record, kept by `NodeDiagnosticRun`: `schema_version`, `kind`,
  `captured_at`, `execution_host`, `target`, `records`, `errors`, `summary`, `status` and `safe_next_step`. Once
  `selection` has run it also holds `target_file`, `target_source`, `kubernetes` and `pod_selection`; once
  `collect` has checked access it holds `access`, and `access_failures` when access is refused. `_apply_filters`
  adds `filters` on `--search` or `--classification`, and then `actions` for `ceph_kernel`.
- `ceph_cluster`: `read` in `core/kubernetes/ceph_cluster.py`; the envelope plus `queries` (object). `integrate`
  then adds `health` (string), `health_checks`, `osd_tree`, `osds` and `inactive_pgs` (arrays of objects) and
  `pod_count` (integer), each only when its query's response decodes and validates. `summarize` always adds
  `actions` (array of strings) and `condition` (string), and `safe_next_step` (string) when there are errors.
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
  `exit_code` (integer). A `ci_api` call whose arguments parse but lack the verb or `--provider` also carries
  `missing` (array of strings); an argument the parser rejects writes the record without it.
- `gitlab_job get`: `collect_gitlab_job` in `core/gitlab/job_read.py`, completed by `execute_gitlab_job` in
  `core/gitlab/cli.py`; the envelope plus `execution_host`, `tested_revision` and `target_source` (strings) and
  `access` and `skill` (objects), typed as the two committed `get` records hold them.
- `gitlab_pipeline get`: `_get` in `ci-skills/bin/gitlab_pipeline.py`. The three committed `get` records hold the
  envelope plus `execution_host`, `tested_revision` and `target_source` (strings) and `access` and `skill`
  (objects). A dry run sets `status` to `DRY_RUN` and adds `collection_probes` (array).

`ceph_cluster`, `cilium_status`, `event_trace` and `storage_report` run through `_collector_report` in
`core/cli.py`, which adds `access` (object). No record of these four is committed under `tests/`, so their types
come from the emitting code.

#### Nested depth (CI07-M1)

Read at `5a49630`; `ci-skills/` and `tests/` are unchanged since `9c3a9da`. Each fact names its source: "record"
is a committed record under `tests/` (key names and types only), "code" is the named function. "Provider value"
means the code copies a value from the provider's response without checking its type. A key "keyed by" a name
holds one entry per name observed at run time. A record printed through `emit` in `core/report.py`, and a receipt
written by `write_portable_receipt` in `core/portable.py`, passes through `redact_tree` in `core/runtime.py`, which
keeps each type except that the value of a key `is_secret_name` matches becomes the string `[REDACTED]`; `portable`
there rewrites path values and keeps keys and types. With `--output-dir`, `emit` also adds `report_files` (object:
`json` and `text`, strings). `ci_api`, `ci_binary_build` and the node runner's PyYAML refusal print without `emit`.
`filters` holds the command's own options: strings, or null when an optional one is unset.

Closed sets shared by several kinds:

- Status tokens: the constants of `ci-skills/lib/python/sys/status.py`, which also defines `UNKNOWN`, used by
  record items below, and the access profiles `PROFILE_BASE`, `PROFILE_FULL` and `PROFILE_DRY_RUN`.
- `errors` items: `source` and `reason` (strings). The native-read reasons are the literals `error_class` in
  `core/runtime.py` returns; `_read_json` in `core/collection.py` adds `invalid_json`. Other reasons are named
  per kind below or are a sanitized exception text.
- `target_source`: `argv:--target`, `env:` plus `TARGET_ENV`, `project` or `user` (`resolve_target_file` and
  `target_candidates` in `core/project_binding.py`) or `binding`; `gitlab_job get` and `gitlab_pipeline get`
  append `;argv:--job-url` or `;argv:--project`.
- `skill` (record; code `skill_identity` in `core/provenance.py`): `algorithm`, `digest` and `functional_digest`
  (strings), `file_count` (integer), `revision` (object: `value` and `source`, string or null, and `verified`,
  boolean) and `consuming_project` (object: `commit` and `source`, string or null). `algorithm` is
  `DIGEST_ALGORITHM`; `revision.source` is `git_head`, `installer_record` or `argv:--revision`;
  `consuming_project.source` is `env:` plus one of `CONSUMER_VARIABLES`.
- `access` of the four collectors and the two node kinds (records `06.json` and `07.json` under
  `tests/acceptance/evidence/results/`; code `access_evidence` in `access/shared.py`): `profile`, `status`,
  `captured_at`, `execution_host`, `target_file`, `target_source`, `target_selection` and `receipt_sha256`
  (strings; `profile` is null in the node records), `skill`, `consuming_project` and `targets` (objects),
  `credential_sources` (object keyed by authority, strings) and `identities` (object keyed by authority, string
  or null).
- `routing` (record; code `as_dict` of the routing row in `core/target.py`): `gitlab` (string), `kubernetes` and
  `harbor` (string or null) and `selected_by` (string: `ROUTING_SELECTED_BY_DEFAULT`, `ROUTING_SELECTED_BY_LEGACY`
  or a value with `ROUTING_ARGV_PREFIX`, all in `core/endpoints.py`).

Per kind and verb:

- `access_check` (the 33 committed receipts, among them `tests/acceptance/receipts/access-check.json`; code
  `check_access` and `_bound_metadata` in `access/access.py`): no `records`. `surfaces` is keyed by authority; each
  entry (`Surface.as_dict` in `access/shared.py`) holds `name`, `status` (`PASS` or `BLOCKED`) and `target`
  (strings), `identity`, `next_step`, `reason` and `credential_source` (string or null), `observed_capability`
  (array of strings: literals appended in `access/github.py`, `access/gitlab.py` and `access/kubernetes.py`, one
  with a `cilium_namespace:` prefix) and `details` (object or null). The receipts' `details` hold `required_checks`
  (array) for GitHub, and for Kubernetes `context`, `user_entry`, `api_server` and `cilium_health_pod` (strings),
  `kubeconfig_files` (array) and `auth_mechanism` (object: `type` and `source`, strings; the `type` literals are in
  `_auth_mechanism`). `targets` holds `github` and `gitlab` (strings) and `kubernetes` (object: `context` and
  `server`, strings). `live_checks` (code `collect_live_checks` and `_evidence` in `core/live.py`) is keyed by
  collector name; each entry holds `status` (string), `record_count` and `error_count` (integers), `errors` (array),
  `readback_sha256` (string or null) and `access_proven` (boolean), plus per collector: `resource_counts` (object of
  integers keyed by `STORAGE_RESOURCES`), `agent_health` (object: `passed`, `total`, integers) and
  `ciliumnode_count`, `job_url` and `job_readback` (object: `job_id`, `pipeline_id`, `runner_id` and
  `trace_line_count`, integers in the records), or `namespace` (string), `health` (string or null), `osd_count` and
  `inactive_pg_count` (integers) and `pod_count` (integer or null). `blocking_live_checks` holds collector names.
  `core/live.py` defines `COMPONENT_STATE_REASONS`, `DENIAL_REASONS` and `CILIUM_REPORT_SOURCES`; a failed collector
  gets the reason `collector_runtime_failure`. A dry run (`dry_run_access`) holds `status`, `publication`,
  `target_selection` and `surfaces` keyed by authority, each with `target` (string) and `probes` (array of strings),
  and `routing` when the target routes.
- `gitlab_access` (the 8 committed receipts, among them `tests/acceptance/receipts/gitlab-access.json`; code
  `check_gitlab_operation_access` in `access/gitlab.py`): `identity` (object or null: `id`, integer, and `username` and
  `web_url`, strings), `target` (object or null: `kind`, `project` or `group`, `id`, integer, and `full_path` and
  `web_url`, strings), `observed_capability` (`identity_read`, `target_read`) and `errors` (`source` `user` or `target`;
  `reason` a lowercase token or `provider_request_failed`, from `_gitlab_safe_reason`). A dry run (`_dry_run` in
  `ci-skills/bin/gitlab_access.py`) sets `target` to `kind` and `reference` (strings) and `identity` and the credential
  fields to null. Its `_failure` record may carry `safe_next_step` from `NEXT_STEPS` there.
- `ceph_kernel` (record `06.json`, with empty `records` and `actions`; code `JournalObservation.record` and
  `collect_ceph_kernel` in `core/kubernetes/node_local.py`): `records` items hold `timestamp`, `message` and
  `classification` (strings), `priority` (integer, 0 to 7) and `action` (string or null). `classification` is one
  of `CEPH_CLASSIFICATIONS`; `action` is an action of `CEPH_ACTIONS`, `review_ceph_kernel_event` or null
  (`classify_ceph_message`). `selected_pod` (record; code `evidence` in `core/kubernetes/node_pod.py`) holds
  `node`, `namespace`, `selector`, `pod`, `pod_uid` and `container` (strings); `filters` holds `since` and
  `message_regex`, `limits` holds `lines` and `bytes` (integers) and `kubernetes` holds `context` and `server`
  (strings). Error sources are `journal_access` and `journalctl`; a bad line has the reason
  `invalid_journal_event:` plus the exception name.
- `cilium_node` (record `07.json`; code `collect_cilium_node` and `core/kubernetes/cilium.py`): one `records` item with
  `name`, `pod_uid` and `status` (strings; `PASS` or `UNKNOWN`), `daemon` (object: `components`, keyed by component
  name, strings), `health` (object: `local_node`, string or null, and `peer_count`, integer or null, from
  `health_detail`), `findings` (array of objects) and `findings_truncated` (boolean, when set); `daemon` and `health`
  are present only when that command's response validates. A daemon finding (`daemon_findings`) holds `component`,
  `state` and `action` (strings) and `message` (string or null); a health finding (`health_findings`) holds `component`,
  `path`, `message` and `action` (strings) and, for a peer, `peer` (string or null) and `peer_index` (integer). The
  actions are `inspect_cilium_daemon_component`, `inspect_cilium_local_health` and `inspect_cilium_peer_connectivity`.
  `commands` is an array of arrays of strings; `safe_next_step` is a string or null.
- `ceph_cluster` (code `CephClusterRead` in `core/kubernetes/ceph_cluster.py`): `records` items (`_pods`) hold
  `name` and `role` (strings; `role` in `POD_ROLES`), `ready` (boolean), `conditions` (object keyed by condition
  type, `True`, `False` or `Unknown`) and the provider values `namespace`, `osd_id`, `node` and `phase`. `health`
  is `HEALTH_OK`, `HEALTH_WARN` or `HEALTH_ERR`; `health_checks` items hold `code` and `summary` (strings),
  `severity` (string or null) and `detail` (array of strings); `osd_tree` items hold `id` (integer), `name` and
  `type` (strings), `status` (string, when present) and `children` (array of the same items); `osds` items hold
  `id` (integer), `name` (string) and `status` (string or null); `inactive_pgs` items hold `pgid` (string) and the
  provider value `state`. `queries` holds `status`, `osd_tree`, `inactive_pgs` and `pods` (arrays of strings), the
  error sources. `filters` holds `namespace`, `node`, `ready` and `condition`. `actions` holds literals of
  `summarize`, and `condition` is `UNKNOWN`, `ATTENTION` or `CLEAR`.
- `cilium_status` (code `CiliumInventory` in `core/kubernetes/cilium_status.py`): `records` items (`read_health`)
  hold `name` (string), `namespace`, `pod_uid`, `node` and `phase` (string or null), `ready` (boolean),
  `command` (array of strings, `HEALTH_COMMAND`), `status` (`PASS` or `UNKNOWN`), `exit_status` (integer or null)
  and `health` (the provider's health object as returned, or null), and when set `reason` (string),
  `health_detail` (object, as in `cilium_node`) and `findings` (health findings). With no matching agent the one
  item is named `cilium-agent` with the reason `no_matching_agent_pods` and holds only `namespace`, `name`, `node`,
  `pod_uid`, `status`, `reason`, `command` and `exit_status`. `daemonsets` items hold `namespace` and
  `name` (strings) and the provider values `desired` and `ready` (`replica_counts` in
  `core/kubernetes/objects.py`); `operators` items hold `namespace` and `name` (strings) and the provider value
  `ready`; `ciliumnodes` items hold the provider value `name` and `status` (the provider's object as returned).
  `filters` holds `namespace`, `node` and `search`. The reasons are the literals of `CiliumInventory`, such as
  `cilium_namespace_not_unique` and `component_unhealthy`.
- `event_trace` (code `EventInventory.record` and `_event_data` in `core/kubernetes/events.py`): `records` items
  hold `timestamp`, `first_timestamp`, `last_timestamp`, `name` and `message` (strings), `namespace`, `kind`,
  `object_uid`, `reason` and `type` (string or null), `count` (integer) and `source` (`core_events` or
  `events_v1`). `compatibility_fallback` holds `preferred_api` (`events.k8s.io/v1`) and `reason` (strings).
  `filters` holds `from`, `to`, `namespace`, `kind`, `object`, `reason` and `search`.
- `storage_report` (code `StorageInventory` in `core/kubernetes/storage.py`): `records` items (`claim_row`,
  `volume_row`) hold `resource_kind` (`PersistentVolumeClaim` or `PersistentVolume`), `name` and `phase` (strings),
  `namespace`, `pv_phase`, `storage_class`, `volume` and `csi_driver` (string or null), `nodes` (array of
  strings), `pods` (items: `pod`, string, `node` and `phase`, string or null, `owners`, array of strings, and the
  provider value `pod_uid`), `attachments` (items: `name`, string, `node`, string or null, and the provider value
  `attached`), `controllers` (items: `kind`, one of the `STORAGE_CONTROLLER_KINDS` values, `name`, string, and the
  provider values `desired` and `ready`) and the provider values `capacity` and `access_modes`. `inventory` and
  `controller_inventory` are keyed by `STORAGE_RESOURCES` and `STORAGE_CONTROLLER_KINDS`; `nodes` items hold
  `name` (string) and `conditions` (object keyed by condition type, string or null); `storage_classes` items hold
  `name` (string) and the provider value `provisioner`. `filters` holds `namespace`, `node`, `storage_class`,
  `phase` and `search`.
- `k8s_verify_mtu_consistency` (record `32.json` under `tests/acceptance/evidence/results/`; code `run`,
  `MtuRead.report`, `physical_uplinks` and `_cleanup` in `core/kubernetes/mtu_consistency.py`): `records` items hold
  `node`, `interface`, `oper_state`, `parent_bus` (`pci`) and `pci_device` (strings), `mtu` (integer) and
  `ipv4_addresses` (array of strings). `summary` adds `nodes_selected` and `nodes_read` (integers), `mtu_values` (array
  of integers), `mtu_by_interface` (object keyed by interface name, arrays of integers) and `consistent` (boolean).
  `cleanup` holds `status` (`PASS` or `BLOCKED`), `observed_pods` and `remaining_pods` (arrays of strings),
  `delete_failures` (array; code: items with `pod` and `reason`, strings) and `verified` (boolean); when cleanup itself
  fails the code writes `status`, `verified`, `reason` and `remaining_pods` as the string `UNKNOWN`. `access` is the
  whole `access_check` record. `findings` items (code) hold `code` (`physical_mtu_mismatch`), `action`
  (`inspect_node_physical_nic_mtu`), `interface` (string) and `mtu_values` (array of integers). `condition` is
  `UNKNOWN`, `INCONSISTENT` or `CONSISTENT`; `side_effects` holds `temporary_oc_debug_pods`. `filters` holds `node`
  (string or null) and `selection` (string). A plan (`_base_result`) holds `plan` (object: `target`, `namespace` and
  `cleanup`, strings, `node_count`, integer, and `nodes`, `host_command` and `side_effects_on_apply`, arrays of
  strings). Error sources are `node/` plus the node name, `run`, `access` and `plan`. When access does not pass, `run`
  prints the envelope with `status` `BLOCKED`, the error `access` / `kubernetes_access_not_pass` and `access`, without
  the run fields.
- `ci_api` (records `02-github.json` and `02-gitlab.json` under `tests/acceptance/evidence/results/`; code
  `CheckAPI`, `PlanAPI` and `PlanAPICheck` in `core/api_read.py`): success carries no kind. `check` prints
  `ApiIdentitySelector.select`: `provider`, `host` and `user` (strings), `authenticated` (true) and `id` (integer in
  the records), plus, from code only (the records predate them), `target_file`, `target_source` and
  `target_selection` (string or null) and `credential_sources` (object keyed by provider). `get` prints the
  provider's response as selected, whose shape is the provider's. A dry run prints `mode` (`dry-run`), `operation`
  (`get` or `check`), `provider` (a `GitProvider` value), `host`, `endpoint`, `field` and `lines` (strings; `lines`
  is a `start:end` range or empty) and `raw`, `decodeBase64` and `paginate` (booleans), plus the same selection
  keys. In the blocked record `exit_code` is a `ReadExit` value; `reason` is a classification (the `REASON_`
  constants and `READ_FAILURE_MESSAGES` keys of `core/read_tools.py`, or an `APIError` reason raised in
  `core/cli_api.py`), an exception name or the failure's text; `error` is `read_failure_message` of it,
  `ERROR_INVALID_ARGUMENTS` for a usage failure, or the text. When the arguments parse, `--describe` is absent and
  the verb or `--provider` is missing, `missing` (code `_missing_api_inputs`, read at `1e17bef`) holds the verb
  choice in usage form when no verb was given, then each absent required option of the given verb, or of the command
  when no verb was given. A usage failure the parser raises itself carries no `missing`.
- `ci_binary_build` (record `04.json` under `tests/acceptance/evidence/results/`; code `BinaryBuildPlan.document` and
  `BinaryBuildPlanner.plan` in `core/binary_build.py`): success prints `mode` (`dry-run`), `fingerprint` (string) and
  `plan` (object: `manifest`, the supplied BuildConfig as parsed, and `sourceRepo`, `sourceCommit`, `sourceTree`,
  `context` and `sourceDockerfilePath`, strings). Its blocked record is the one `ci_api` writes, without `missing`.
- `gitlab_job get` (records `16.json` under `tests/acceptance/evidence/results/` and
  `tests/acceptance/evidence/runner-manager/job-get.json`; code `collect_gitlab_job`): one `records` item with `job_id`
  (integer), `name`, `status`, `created_at`, `finished_at` and `trace_tail` (strings in the records), `started_at` and
  `failure_reason` (string or null in the records), `pipeline` (object or null: `id`, integer, and `status`, `sha`,
  `ref`, `created_at` and `updated_at`, strings) and `runner` (object or null: `id`, integer, `description`,
  `runner_type`, `status` and `contacted_at`, strings, `active`, `paused` and `online`, booleans, and `tag_list`,
  array). `JOB_FIELDS` and `JOB_METADATA_FIELDS` name these keys; their `status` values are GitLab's. `filters` holds
  `job_url` (string) and `search` (string or null); `access` is the whole `gitlab_access` record. Error sources are
  `job`, `pipeline`, `runner` and `trace`. A dry run (`_job_plan` in `core/gitlab/cli.py`) sets `access` to `status`
  (string), `target` (object: `kind` and `reference`, strings) and an empty `observed_capability`. When access does not
  pass, `execute_gitlab_job` prints the envelope with `status` `BLOCKED`, the gate's `errors`, `access` and the
  provenance fields; `_failure` takes the stages `arguments`, `target`, `credential`, `access` and `collect_gitlab_job`.
- `gitlab_pipeline get` (the three `get` records; code `read_pipeline` in `core/gitlab/gitlab_pipelines.py`): one
  `records` item with `id` and `project_id` (integers), `status`, `ref` and `sha` (strings), `created_at`,
  `updated_at`, `started_at` and `finished_at` (strings in the records), `progress` (object: `total` and `terminal`,
  integers, `terminal_percent`, number or null, and `by_status`, keyed by job status, integers), `stages` (items:
  `name`, string, and the `progress` fields) and `jobs` (items: `id`, integer, `name`, `stage` and `status`,
  strings, and `failure_reason`, string or null; `GitLabJobFields.public`). `terminal` counts
  `TERMINAL_JOB_STATUSES` in `core/gitlab/gitlab_job_fields.py`; status values are GitLab's. `filters` holds
  `project` (string) and `pipeline_id` (integer); `access` is the whole `gitlab_access` record; a page overflow is
  the error `jobs` / `job_limit_exceeded`. Its dry run and its refused access match `gitlab_job get`'s;
  `_failure` takes the stages `arguments`, `target`, `credential`, `access` and `pipeline`.

Refused records (code):

- `_failure` in `core/cli.py`: `schema_version`, `kind`, `status` (`BLOCKED`), `captured_at` and `execution_host`
  (strings), `tested_revision` (string or null; null when no `--revision` reached it, as in the parser's error path),
  `errors` (items: `source` and `reason`, strings, plus any cleanup error items), `summary` (object: `record_count`, 0,
  and `error_count`, integers), `cleanup` (object: `status`, `BLOCKED`) when cleanup errors are passed, `safe_next_step`
  (string) when set, and the keys of `extra`. No caller for these kinds passes `extra` or cleanup errors. In human mode
  it writes to stderr only. `_execute_report` gives `source` as `arguments`, `target`, `access_check`, the kind or
  `output`; `run` in `core/kubernetes/mtu_consistency.py` adds `logging`, `credential_source`, `plan` and
  `collect_mtu_consistency` to `arguments`, `target` and `access_check`.
- The node runner in `core/kubernetes/node_local_cli.py`: `schema_version`, `kind`, `captured_at` and `execution_host`
  (strings), `target` (null before `selection`, then the node name, string), `records` (empty array), `errors` (one
  item: `source`, the stage `target`, `access_check`, `pod_selection`, the kind or `output`, and `reason`, strings),
  `summary` (`record_count` 0 and `error_count` 1), `status` (`BLOCKED`) and `safe_next_step` (string); after
  `selection`, `target_file` and `target_source` (strings), `kubernetes` (object: `context`, `server`) and
  `pod_selection` (object: `node`, `namespace`, `selector` and `container`, strings); after the access check, `access`
  and, when refused, `access_failures` (items: `surface`, string, and `reason` and `safe_next_step`, string or null);
  and, with `--search` or `--classification`, `filters` and, for `ceph_kernel`, `actions` from `_apply_filters`. An
  argument error (`NodeParser.error`) sets `target` to the host name and `errors` to `arguments` / `invalid_arguments`.
  A dry run sets `status` to `DRY_RUN` and adds `probes` (array of strings).

Open at this depth: the code copies these provider values without checking their type, and no committed record
holds them, so only a run against a live provider shows their type: `ceph_cluster` `records[].namespace`,
`osd_id`, `node`, `phase` and `inactive_pgs[].state`; `cilium_status` `daemonsets[].desired` and `ready`,
`operators[].ready` and `ciliumnodes[].name`; `storage_report` `capacity`, `access_modes`, `pods[].pod_uid`,
`attachments[].attached`, `controllers[].desired` and `ready` and `storage_classes[].provisioner`. The provider
objects passed through whole (`cilium_status` `health` and `ciliumnodes[].status`, the `ci_api get` response and
the `ci_binary_build` `manifest`) are recorded as such; their contents are the provider's.

Depth of this map: top-level fields with their JSON types and the `status` values, then, in the list above, the
fields of `records` items and of nested objects one level down, the closed string sets the code defines, and the
types in the two refused records. A type comes from a committed record where one exists and from the emitting code
otherwise. The provider values named under "Open at this depth" are not fixed by either source, so Progress keeps
the nested item open for them.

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

Revision CI07-M1 nested depth: added the nested depth after reading main at `5a49630`, corrected four top-level
statements of the producer map against the code, rewrote the depth paragraph and left the nested item open for the
provider values it names, because neither the code nor a committed record fixes their types. Requirements, gates and
the two later milestones are unchanged.

Revision CI07-M1 missing key: added the `missing` key of the `ci_api` blocked record after reading main at `1e17bef`,
in the producer map and the nested depth. Requirements, gates, milestones and progress are unchanged.

[phase]: ../../phases/CI07-SCHEMA.md
[phase-gates]: ../../phases/CI07-SCHEMA.md#validation
[workflow]: ../../../.github/workflows/validate.yml
[smoke]: ../../../inventory/ci/smoke-tests.yaml
[aggregate]: ../../../tools/ci_required_result.py
