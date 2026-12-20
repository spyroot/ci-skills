# Technical debt tracker

These open items come from the linked documents. Their owners retain the requirements and evidence;
this tracker records gaps without changing a phase's acceptance or certifying current runtime behavior.
Resolved documentation discrepancies remain identified separately from unfinished product behavior.

| ID | Open item | Evidence and next reconciliation |
| --- | --- | --- |
| TD-01 | CI13 structured delivery labels lag source | [Reconciled plan][ci13-plan] vs [phase][ci13-phase] |
| TD-02 | RESOLVED: standalone block 7 delivery is separated from remaining combined proof | [Toolbelt][toolbelt-7] |
| TD-03 | RESOLVED: both legacy plans follow the common ExecPlan format | [Toolbelt][toolbelt] and [hooks][hooks] |
| TD-04 | Historical phase documents are absent | CI03, CI05, CI06 and CI10 in [CI02][ci02] and [CI08][ci08] |
| TD-05 | RESOLVED: CI11 broken inventory link removed | [Source inventory section][ci11-inventory] |
| TD-06 | RESOLVED: CI14 mirror/Agent status reconciled | [Completed plan][ci14-plan] vs [phase][ci14-phase] |
| TD-07 | CI15 live proofs active; docs reconciled to source | [Current progress][ci15-plan] |
| TD-08 | RESOLVED: mirror partial-ID, timeout and URL matching follow-ups (P2) | [#130](https://github.com/spyroot/ci-skills/issues/130) |
| TD-09 | RESOLVED: build-namespace loss fixed in PR #172 | [#131](https://github.com/spyroot/ci-skills/issues/131) |
| TD-10 | RESOLVED: legacy ownership, numeric chain and absent-scope delete repetition (P2) | [#132](https://github.com/spyroot/ci-skills/issues/132) |
| TD-11 | Legacy `[gitlab]`, `[gitlab.NAME]` and `--gitlab-profile` read for one release | [GitLab targets][t-dec] |
| TD-12 | `routing` not yet in `gitlab_job` and `gitlab_pipeline` read and watch results | [GitLab targets][t-dec] |
| TD-13 | Schema vs `catalog.py` `subcommands.*.requires_authorities` conflict | [Command schema][cmd-schema] |
| TD-14 | `ocp-node-image.md` unregistered, `SKILL.md` above 4 KB; four references unchecked | [CI09][ci09-plan] |
| TD-15 | Runtime reliability (5 defects), `#167` smoke fixes, `#180–#182, #184` backlog | [Open PR plan][pr-plan] |
| TD-16 | Unproven live proofs (`G-005`, `G-CI17-02..04`, `G-003`) & runner create flags | [Toolbelt][toolbelt-7] |
| TD-17 | `reference.py` answers an unknown flag with `--json` by a traceback | [CI02 contract][ci02-contract] |
| TD-18 | `--receipt-out` text says shareable; committed receipts carry URL fields | [CI02 contract][ci02-contract] |
| TD-19 | A missing and an unreadable credential file give the same reason | `access/sources.py` |
| TD-20 | Two TOML blocks in `podman-in-pod.md` are fenced as `conf` | `ci-skills/references/` |

TD-01: prose now credits delivered chain code; the historical structured inventory still labels `R-CI13-007`
`NOT_IMPLEMENTED`. Outstanding interruption and current-chain proof remain separate work. TD-02: standalone
runner-manager and
linked consumer proof are recorded as delivered; the broader combined proof is recorded in the completed plan.
TD-03: both legacy delivery plans now have all required living sections and existing-variable/job/gate tables.
This formatting completion does not deliver native hooks. TD-04: the older phase files were published and later
removed, not lost unpublished documents; see [publication reconciliation](../plans/index.md#publication-reconciliation).
Keep historical references separate from current implementation;
[repository gates](../plans/index.md#repository-gates) maps the checks currently declared in the tree.
TD-05: the broken link to `docs/plans/2026-10-06/ci11-inventories/index.md` was replaced with a plain historical
note (those 2026-10-06 archive files are not in this repository).
TD-06: reconciled in [PR #171](https://github.com/spyroot/ci-skills/pull/171) (`eb31018`);
`completed/ci14-gitlab-connections.md` and `CI14-GITLAB-CONNECTIONS.md` both show `IMPLEMENTED / VERIFIED`.
TD-07: PR #171 and Phase 0 docs reconciliation align CI15 status labels with PR #145 (`--project-name`), PR #172
(`#131`), and PR #173 (PR-004 K8s executor code), while CI15 live proofs (`G-003`/`G-004`/`G-005`/`G-006`) remain
active.
TD-08/TD-09/TD-10: `#130` and `#132` were closed on 2026-11-22 (`9d93978` / `a476185`, `c4e98bc` #144); `#131` shared
build-namespace loss was fixed in [PR #172](https://github.com/spyroot/ci-skills/pull/172) (`632402f` in
`core/toolbox_actions.py` and `tests/python/test_callbacks.py`). Unit tests cover the mirror failure paths; the
committed mirror receipts cover create and NO_OP only.
TD-13: `schemas/command-contract.schema.json:184-234` and `schemas/skill-manifest.schema.json:200-251` set
`subcommands.*.additionalProperties: false` without `requires_authorities`, while `catalog.py` emits
`subcommands.*.requires_authorities` on 4 commands (`image_build_readiness.py`, `ocp_operator.py`,
`nvidia_gpu_operator.py`, `gitlab_runner_manager.py`). Needs an explicit operator schema decision.
TD-14: on main `reference.py get ocp-node-image --json` still answers `reference_unknown`; the registration is under
review on a branch not yet on main, and the [CI09 plan][ci09-plan] owns it. `ci-skills/SKILL.md` is 101 lines and
6,225 bytes, above the 4 KB router that the [context-load study][study] recommends; low-context H8 owns the guide.
The stale descriptions in `gitlab-runner-helm.md`, `gitlab-runner-manager.md`, `gitlab-agent.md` and `tool-pod.md`
were not re-verified, because the row names no passage. Two earlier gaps are closed: all 34 commands exit 0 for
`--help` and `--describe --json` without the Kubernetes package, and the top-level `--job-url` of `gitlab_job.py` is
the requirement of its default verb `get`, while `list` declares no required option (`missing_required_options`,
tested in `tests/python/test_catalog.py`).
TD-15: runtime reliability backlog (`cli_api.py` `RequestDeadline.sub_deadline` + K8s `timeout=`,
`cluster_agent/cli.py:193` uncaught `HelmError`, `gitlab_agent.py delete` `PENDING` journal reconciliation,
`tools/qualify_agent_cleanup.py` atomic write/`--overwrite`, `access_check.py`/`event_trace` lookback bound), `#167`
9 `live-smoke.py` safety findings, `tools/check_live_acceptance.py` `--dry-run --receipts` listing bug, orphan
`ci-skills/lib/python/core/nvidia/README.md`, and CP4 issues #180–#184. PR #187 (`8cdc6c3`) improved the error
reported in #183. The issue remained open at `3d868ac`.
TD-16: open live proofs (`CI15 G-005` K8s executor `PR #173`, `CI17-M1` `G-CI17-02..04` `PR #165`, `CI15 G-003` Conda
bootstrap `PR #177`) plus unexposed `gitlab_runner.py create` flags (`paused`, `run_untagged`,
`maximum_timeout`).
TD-17: `reference.py --no-such-flag --json` exits 1, writes nothing to stdout and a `TypeError` traceback to stderr;
the usage failure reaches `navigate_render.human`, which rejects the failure record. Without `--json` it exits 2
with argparse usage. The other 33 commands under `ci-skills/bin` answer the same probe with a JSON failure on stdout.
TD-18: the `--receipt-out` text of `gitlab_access.py`, `gitlab_milestone.py`, `gitlab_issue.py`, `gitlab_wiki.py`
and `gitlab_runner.py` reads "sanitized, shareable". Their committed receipts under `tests/acceptance/receipts/`
carry the URL fields `origin` and `identity.web_url`. The text does not say which identifiers a receipt keeps;
changing the text or the content is a maintainer decision.
TD-19: `read_token_file` in `ci-skills/lib/python/access/sources.py` raises `credential_file_unavailable` for an
absent file, a file above 4096 bytes, and an `OSError` or `UnicodeError` while reading, such as a permission error.
`core/read_cli.py` maps that reason to one exit code, so the caller cannot tell these cases apart.
TD-20: the `[storage]` example and the `[containers]` and `[engine]` example in `podman-in-pod.md` are TOML and are
fenced as `conf`; the other references fence TOML as `toml`. The fence tag is the only difference recorded.

[ci13-plan]: completed/ci13-image-build-readiness.md#progress
[ci13-phase]: ../phases/CI13-IMAGE-BUILD-READINESS.md#implementation-plan
[toolbelt-7]: completed/gitlab-toolbelt-plan.md#7-runner-registration-and-test-job-delivered-proof-and-open-options
[toolbelt]: completed/gitlab-toolbelt-plan.md
[hooks]: active/skill-session-hook.md
[ci02]: ../phases/CI02-CLI.md#interface-gate
[ci08]: ../phases/CI08-ROUTING.md#gates
[ci11-inventory]: ../phases/CI11-TOOLS.md#source-rows-openshift-and-kubernetes-inventory-of-2026-10-06
[ci14-plan]: completed/ci14-gitlab-connections.md#surprises--discoveries
[ci14-phase]: ../phases/CI14-GITLAB-CONNECTIONS.md#gates
[ci15-plan]: active/ci15-runner-workflows.md#surprises--discoveries
[t-dec]: completed/gitlab-private-public-targets.md#decision-log
[cmd-schema]: ../../schemas/command-contract.schema.json
[pr-plan]: ../2026-11-28/ci-skills-open-pr-integration.md
[ci09-plan]: active/ci09-reference-navigation.md
[study]: ../2026-11-21/consumer-context-load.md
[ci02-contract]: ../phases/CI02-CLI.md#the-contract
