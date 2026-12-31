---
name: ci-skills
description: Use repeatable GitLab CI and Kubernetes/OpenShift tools for jobs, milestones, issues, runners, storage, events, Cilium, Ceph, node MTUs, API reads, and exact-commit build plans.
metadata:
  manifest: tools.json
  default_output: json when stdout is not a terminal
  read_only: false
---

# CI Skills

The directory containing this file is `CI_SKILLS_ROOT`. Keep the working
directory at the calling project root so its `.ci-skills/target.toml` is
selected; invoke commands under `$CI_SKILLS_ROOT/bin/`.

## Rules For Agents

- Keep the caller’s environment active. Run `<cmd> --version` to check the skill’s own Python.
- **Do not scan `bin/` or `lib/` source code** to learn flags, verbs, or
  output shapes. Discover commands offline with:
  - `"${CI_SKILLS_PYTHON:-python3}" "$CI_SKILLS_ROOT/bin/<cmd>" -h --json`
    (compact JSON help; append `<verb> -h --json` for verb-scoped options)
  - `"${CI_SKILLS_PYTHON:-python3}" "$CI_SKILLS_ROOT/bin/<cmd>" --describe --json`
    (full machine contract) or `--help` (human help)
  - `"${CI_SKILLS_PYTHON:-python3}" "$CI_SKILLS_ROOT/bin/reference.py" <cmd-or-topic>`
- **Interpreter:** Use `CI_SKILLS_PYTHON` if set, then the named `ci-skills`
  environment, then the current Python (3.12+). Run the interpreter directly.
  Commands that parse YAML or validate JSON schemas require
  `requirements.txt` packages (`PyYAML`, `jsonschema`); native CLI tools
  (`glab`, `gh`, `kubectl`, `oc`, `skopeo`) are declared in each command's
  `--describe` under `required_tools`.
- **Streams:** Parse `--json` / `--yaml` from **stdout only**. Diagnostics go
  to **stderr** — never redirect `2>&1` into a JSON parser.
- **No ad-hoc credential hunting or custom API scripts:** Commands resolve
  targets and credentials automatically and report `credential_sources`,
  `safe_next_step`, and surface `next_step`. Never write ad-hoc scripts that
  open `~/.ci-skills/*.token.env` directly; if a GitLab or GitHub GET endpoint
  lacks a dedicated domain verb, call
  `"$CI_SKILLS_ROOT/bin/ci-api" get --provider gitlab|github --endpoint PATH --json`.

## Target Selection

Precedence: `--binding PATH` > `CI_SKILLS_TARGET` (or
`K8S_ADMIN_DIAGNOSTICS_BINDING`, never both) > `./.ci-skills/target.toml` >
`~/.ci-skills/target.toml`. GitLab commands select `[gitlab_private]` or
`[gitlab_public]` via `--gitlab private|public` (default:
`[gitlab_routing].default`, else `[gitlab_private]`). Full contract:
[references/access.md](references/access.md) and
[references/project-binding.md](references/project-binding.md).

## Command Routing

| Need | Command (`$CI_SKILLS_ROOT/bin/...`) |
| --- | --- |
| Expand references, workflows, or topic anchors | `reference.py [COMMAND\|get REF [ANCHOR\|--search TERM]]` |
| Verify GitHub, GitLab, and Kubernetes access | `access_check.py [--publication] [--ceph-namespace NS]` |
| Read bounded GitHub or GitLab API endpoint | `ci-api check\|get --provider github\|gitlab [--endpoint PATH]` |
| Validate an exact-commit OpenShift build plan | `ci-binary-build` |
| Read back GitLab target and identity | `gitlab_access.py check` |
| Inspect a CI job, filter jobs, or read a job trace | `gitlab_job.py get\|list\|trace` |
| Read, list, triage, start, or watch a GitLab pipeline | `gitlab_pipeline.py get\|list\|triage\|start\|watch` |
| Inspect, audit, create, or update a GitLab merge request | `gitlab_mr.py get\|list\|audit\|create\|update` |
| Commit files to a GitLab repository | `gitlab_repository.py commit` |
| Inspect, protect, or unprotect a GitLab branch | `gitlab_branch_protection.py get\|list\|protect\|unprotect` |
| Inspect or update a GitLab CI/CD variable | `gitlab_variable.py get\|list\|update` |
| Manage or close out GitLab milestones | `gitlab_milestone.py get\|list\|create\|update\|adjust-time\|close-out` |
| Inspect project issues or open a GitLab bug issue | `gitlab_issue.py get\|list\|open-bug` |
| Inspect, create, or update a GitLab wiki page | `gitlab_wiki.py get\|list\|create\|update` |
| Manage GitLab runner records, tags, and assignments | `gitlab_runner.py get\|list\|create\|tag\|assign\|delete\|...` |
| Sync a GitLab-to-GitHub repository mirror | `gitlab_mirror.py sync` |
| Connect, verify, or delete a GitLab cluster agent | `gitlab_agent.py connect\|verify\|delete` |
| Deploy or delete a toolbox-backed GitLab runner manager | `gitlab_runner_manager.py deploy\|delete` |
| Manage a toolbox-backed GitHub self-hosted runner | `create_selfhosted_runner.py create\|update\|delete` |
| Build or manage a schema-declared Harbor toolbox | `toolbox.py create\|update\|delete` |
| Probe nested Podman or run the toolbox/runner chain | `image_build_readiness.py probe\|chain` |
| Publish or verify a Harbor toolbox image | `harbor_push.py push`, `harbor_pull.py pull` |
| Prepare or remove a reusable cluster tool pod | `prepare_tool_pod.py prepare\|remove` |
| Enable or remove an OpenShift OLM operator | `ocp_operator.py install\|apply\|remove` |
| Inspect NVIDIA GPU Operator health or pause/resume | `nvidia_gpu_operator.py health-check\|pause\|resume` |
| Build an OpenShift ISO or onboard/remove a node | `ocp_node_onboard.py build\|verify\|join\|remove` |
| Diagnose stuck PVCs, PVs, and storage attachments | `storage_report.py` |
| Read cluster events for an interval | `event_trace.py --last 15m` |
| Check Cilium CNI health or node-local daemon | `cilium_status.py`, `cilium_node.py` |
| Check Ceph health/OSDs/PGs or node kernel messages | `ceph_cluster.py --namespace NS`, `ceph_kernel.py` |
| Verify physical PCI NIC MTU consistency across nodes | `k8s_verify_mtu_consistency.py` |

## Mutation Safety, Status, and Exits

- **Plan then confirm:** Mutating commands never write without
  `--apply --confirm-plan SHA256` using the exact `plan_digest` printed by
  the preceding dry-run or `--live-plan`, followed by independent read-back.
- **Status tokens:**
  - `PASS` — all selected checks passed or confirmed write/no-op read back
    (`APPLIED` / `NO_OP` appear as per-action evidence under top-level `PASS`).
  - `PARTIAL` (`access_proven: true`) — read succeeded and a component is
    unhealthy; report the named findings.
  - `BLOCKED` — check `blocking_live_checks`, `errors`, `needs`,
    `safe_next_step`, and surface `next_step`.
  - `DRY_RUN` / `PLANNED` — plan only, never proof of live mutation.
  - `UNKNOWN` — reading unavailable; never coerce to pass or fail.
- **Exit codes:** Diagnostic/operation commands exit `0` (`PASS`, `DRY_RUN`,
  `PLANNED`) or `2` (`BLOCKED`, `PARTIAL`, or invalid input). `ci-api` and
  `ci-binary-build` exit `0` success, `64` usage, `65` invalid data, `66`
  missing input, `69` blocked.
- **Portable receipts:** Use `--receipt-out PATH` (digests host paths) when
  persisting acceptance artifacts; never commit raw `--output-dir` files with
  home paths.
