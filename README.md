# CI Skills: GitLab and Kubernetes operations

CI Skills provides project-neutral commands for GitLab, GitHub, and Kubernetes/OpenShift. Each command selects its
target from caller input or the configured binding and returns evidence that a user or agent can inspect.

## Motivation

Observation: both Claude and Codex, for a simple API call, spend N round trips to find an answer or read something
from a state. A state, in the context of ci-skills, is anything connected to CI: the infrastructure, GitLab and
GitHub, Harbor where images are stored, and the build chain such as Docker.

Hence this set of tools, which lets an agent execute the same task more efficiently, using less of its context
window, and get the same result in one go. One go is a set of atomic operations that reach a goal. Example goal: the
agent needs to deploy a runner in CI, build a toolbox, upload the toolbox to Harbor, run a pipeline, and close a
milestone. That is one example of many possible combinations.

The workflow: a user installs ci-skills in Codex, Claude, or another agentic setup, and it becomes available to the
agent. The agent then has a choice: ten `glab` commands, or one ci-skills combo. Can ci-skills do everything `glab`
does? No. Does it need to? No. It chooses the most important operations and packs each as a combo that keeps the
agent's context tight. A user who wants to enforce that choice can create a sub-agent or write an explicit
instruction.

## Install and first run

Five steps. The fourth sets a default target, so later commands need no target argument.

Start from a clean checkout, or enter an existing clean checkout:

```bash
git clone https://github.com/spyroot/ci-skills.git
cd ci-skills
```

**1. Install the tools.** This setup uses `git`, `conda`, and `jq`. Installed commands require Python 3.12 or newer.
[requirements.txt](requirements.txt) declares their Python dependencies, including PyYAML and JSON Schema support.
Create the `ci-skills` environment if absent. For an existing 3.11 environment, use
`conda install -n ci-skills python=3.12` instead of the create command. Use the path shown by `conda env list` for
`CI_SKILLS_PYTHON`, the optional interpreter override for the installer and skill commands.

```bash
conda create -n ci-skills python=3.12
conda env list
export CI_SKILLS_PYTHON="/path/to/envs/ci-skills/bin/python"
"$CI_SKILLS_PYTHON" -m pip install -r requirements.txt
```

Install the native clients for the capabilities you intend to use. The command's `--describe` output declares its
`required_tools`; [catalog.py](ci-skills/lib/python/core/catalog.py) owns that declaration.

| Capability                              | Native clients on the calling machine                      |
|-----------------------------------------|------------------------------------------------------------|
| GitLab operations                       | `glab`                                                     |
| GitLab mirror synchronization           | `glab`, `gh`, `git`                                        |
| GitLab Agent connect/verify/delete      | `glab`, `kubectl`, `helm`, `skopeo`                        |
| GitLab runner manager                   | `glab`, `kubectl`, `oc` (OCP), `helm` (K8s executor)       |
| GitHub API reads                        | `gh`                                                       |
| Kubernetes diagnostics                  | `kubectl`                                                  |
| Tool Pod prepare/remove                 | `kubectl`                                                  |
| Image build probe and chain             | `kubectl` (probe); `oc`, `glab`, `skopeo` (chain)          |
| OpenShift node onboarding               | `kubectl`, `oc`, `curl` (default tool discovery)           |
| OpenShift OLM & NVIDIA GPU Operator     | `kubectl`, `oc` (on OpenShift)                             |
| OpenShift MTU checks                    | `kubectl`, `oc`; `ip` must be present on the selected node |
| Toolbox create/update/delete            | `kubectl`, `oc`, `skopeo`                                  |
| Harbor publication                      | `skopeo`                                                   |
| Harbor pull verification                | `kubectl`                                                  |
| GitHub self-hosted runner create/update | `gh`, `kubectl`, `oc`, `skopeo`                            |
| Local binary build planning             | `git`                                                      |

The installer's [agent profile](toolchain-dependencies.json) provisions `glab` and the bundled `glab-stack` skill;
it does not install the other native clients. For example, before using the runner or Agent workflows, check the
selected clients with `command -v gh kubectl oc skopeo helm`. Commands such as `cilium-health` and `journalctl` run in
their declared Pod, not on the calling machine.

**2. Install the `ci-skills` skill.** Keep your project's environment active. Point to a clean committed ci-skills
checkout and run the installer from the repository where Codex should find `glab-stack`.

```bash
CI_SKILLS_CHECKOUT="$PWD"
CI_SKILLS_INSTALLER="$CI_SKILLS_CHECKOUT/install.sh"
cd /path/to/consumer-repository
"$CI_SKILLS_INSTALLER" --dry-run
FINGERPRINT="$("$CI_SKILLS_INSTALLER" --dry-run | jq -r '.fingerprint')"
"$CI_SKILLS_INSTALLER" --apply --confirm-install "$FINGERPRINT" --timeout 600s
CI_SKILLS_ROOT="${CODEX_HOME:-$HOME/.codex}/skills/ci-skills"
"$CI_SKILLS_ROOT/bin/reference.py" --version
```

Keep the consumer repository as the working directory. `CI_SKILLS_ROOT` names the default installed copy; if you chose
a different skills directory, set it to that copy. Each command's `--version` reports its Python executable,
prefix, version, process IDs, working directory and skill identity as JSON. Without an explicit override, commands
look for the named `ci-skills` environment at runtime and otherwise use the current Python. The command alone
changes interpreters. The calling shell keeps its environment and working directory.

If `glab` was missing, the first apply installs it and requests a new dry-run fingerprint before installing its skill.

**3. Authenticate, as yourself.** The skill ships no credentials and grants no access. Provide the identity needed by
the commands you run: a Kubernetes administrator for cluster diagnostics, a GitLab instance administrator for GitLab
diagnostics, and a GitHub identity for GitHub reads or publication checks. `gh auth login`, `glab auth login`, and your
cluster's existing login mechanism are supported. A declared token file takes precedence over ambient token variables;
the report names the effective source.

**4. Create your target file.** This is the step that makes everything else argument-free:

```bash
mkdir -p ~/.ci-skills
cp "$CI_SKILLS_CHECKOUT/target.toml.template" ~/.ci-skills/target.toml
$EDITOR ~/.ci-skills/target.toml
```

Fill in the sections needed by the selected operation. When you remove `[kubernetes]` or `[harbor]`, remove the
`[gitlab_routing]` values that name them. When you remove `[gitlab_public]`, remove its `[gitlab_routing]` row. You
can also remove `[gitlab_routing]` entirely; GitLab-only commands do not need it. The template sets `token_file` in
`[gitlab_private]` and `[gitlab_public]`: create each file beside the target file, for example
`~/.ci-skills/gitlab-private.token`, or comment out `token_file` to use `GITLAB_TOKEN` or the `glab` credential store.
GitLab-only commands need one instance table, `[gitlab_private]` or `[gitlab_public]`. The command reads the
instance that `--gitlab private|public` names. Without `--gitlab`, the command reads the instance that
`[gitlab_routing].default` names, and reads `[gitlab_private]` when the target sets no default. A command that uses
GitLab together with Kubernetes or Harbor, such as `gitlab_runner_manager.py deploy`, reads the tables that the
selected instance's `[gitlab_routing]` row names, for example
`gitlab_private = { kubernetes = "kubernetes", harbor = "harbor" }`. When the row omits a table the command needs,
or the target has no `[gitlab_routing]`, the command returns BLOCKED
`target is missing required authority tables: <names>`. The one exception is the legacy shape: when the command
reads the legacy `[gitlab]` table or a `[gitlab.NAME]` profile other than `[gitlab.com]`, the target has no
`[gitlab_routing]`, and the caller passes no `--gitlab`, the command reads `[kubernetes]` and `[harbor]` directly; see
[Legacy shape, read for one release](ci-skills/references/access.md#legacy-shape-read-for-one-release). See
[GitLab private and public targets](ci-skills/references/access.md#gitlab-private-and-public-targets).
`access_check.py` checks configured providers; unrelated provider tables and tools are not required.
`--publication` additionally requires GitHub configuration. Kubernetes commands need the selected context and exact
API server.
Declare `kubernetes.kubeconfigs` when context and credential span files; otherwise the resolver uses a declared
`kubeconfig`, `KUBECONFIG`, or `~/.kube/config` in that order, then verifies the context and server. For the
`--publication` check in step 5, declare the repository's actual `github.required_checks` from branch protection.
The installed commands are Python entrypoints over the bundled reusable library. No source code from another
repository or skill is loaded at runtime.

Never commit credential values or credential-bearing kubeconfigs. A project may keep its target at
`./.ci-skills/target.toml`; a pipeline must use paths valid on its own runner. The paths inside are true on one machine
only; a pipeline aimed at a path under someone's home directory fails the moment it runs on a runner, and the failure
reads like a credential problem rather than the wiring mistake it is. A consuming project can provide its own target
file or the documented `--binding PATH` protocol for an existing kubeconfig resolver; see
[project-binding.md](ci-skills/references/project-binding.md). For node diagnostics, declare the selected node and
existing Pod routes under `[kubernetes.node_diagnostics]`. Provisioning access is the project's job; this skill resolves
the selected source and reports it.
The initial commands are `bin/ci-api` for GitHub and GitLab reads, and
`bin/ci-binary-build` for an exact-commit OpenShift Binary BuildConfig plan.
`ci-api` resolves its host and token reference from the selected target; `--host` and `--token-file` remain explicit
overrides. `ci-binary-build` accepts a BuildConfig, source repository, exact commit, and commit-label key. It validates
the Dockerfile at that commit and returns a fingerprinted plan without contacting a cluster or publishing an image.
Both default to JSON and support `--yaml`, `--help`, and `--describe`.
No credentials belong in tracked files or published artifacts. Token references may point to a local ignored file,
a CI file variable, or a read-only Secret mount. Without a selected token file, `ci-api` uses the native CLI's existing
authentication. The skill does not manage that credential store.

**5. Prove access to the authorities you selected.** For a GitLab-only target, read back its configured project and
administrator identity:

```bash
"$CI_SKILLS_ROOT/bin/gitlab_access.py" check --json
```

When testing publication access against the selected runtime target, run the full publication check:

```bash
"$CI_SKILLS_ROOT/bin/access_check.py" --publication
```

Its `PASS` means every selected authority was reached and each required live read succeeded, and the receipt names the
effective source and identity. That is the answer to "which credential am I using" — read it rather than searching the
host.

### Installer reference

`install.sh` forwards to [the copy installer](tools/install_ci_skills.py), which copies the nested `ci-skills/`
package, not the repository root. It installs at
`$CODEX_HOME/skills/ci-skills`, or `~/.codex/skills/ci-skills` when `CODEX_HOME` is unset. The installed copy is
independent of the checkout: later checkout changes take effect only after an explicit upgrade. The staged copy
includes `INSTALLATION.json`, an installer-owned record of the clean
source revision and measured skill digest; installed commands accept it only while the current bytes still match.
It also installs the bundled `glab-stack` skill under `$REPO_ROOT/.agents/skills` in the
repository where you run the installer.
When `glab` is missing, it installs the declared package with Homebrew on macOS or `apt-get`, `dnf`, or `yum` on Linux.
If Homebrew is missing, the installer points to its installation instructions. The package's
[SKILL.md](ci-skills/SKILL.md) routes agent requests to its tools.
Agent lifecycle hooks are not installed yet; their short
[delivery design](docs/exec-plans/active/skill-session-hook.md) explains how
Codex and Claude can show CI Skills activity when an agent calls an installed command.

The repository's [`toolchain-dependencies.json`](toolchain-dependencies.json) declares the `agent` profile and package
names. Its version 1.0 contract is checked against the [toolchain schema](schemas/configuration/toolchain-dependencies.schema.json)
before installation; unknown fields and malformed JSON block the plan.

`--scope` selects a named location instead of the default:

| `--scope` | Installed at |
| --- | --- |
| `codex-home` | `$CODEX_HOME/skills/ci-skills`, or `~/.codex/skills/ci-skills`; same as no flag |
| `claude-user` | `~/.claude/skills/ci-skills` |
| `claude-project` | `<git root>/.claude/skills/ci-skills` of the repository containing the current directory |
| `antigravity-user` | `~/.gemini/config/skills/ci-skills` |
| `antigravity-project` | `<git root>/.agents/skills/ci-skills` of the repository containing the current directory |

`--scope`, `--skills-dir` and `--destination` are mutually exclusive. Outside a Git repository,
`--scope claude-project` and `--scope antigravity-project` return `BLOCKED` with reason
`agent_repository_unavailable`. `--scope` changes only the `ci-skills` copy;
`glab-stack` still goes to `$REPO_ROOT/.agents/skills`. For a Claude or Antigravity user install:

```bash
"$CI_SKILLS_PYTHON" "$CI_SKILLS_CHECKOUT/tools/install_ci_skills.py" \
  --scope claude-user --dry-run --json
"$CI_SKILLS_PYTHON" "$CI_SKILLS_CHECKOUT/tools/install_ci_skills.py" \
  --scope antigravity-user --dry-run --json
```

For any other skills directory, pass `--skills-dir DIR`.

To upgrade an existing copy or checkout link, make a new plan and use its fingerprint:

```bash
FINGERPRINT="$("$CI_SKILLS_INSTALLER" --upgrade --dry-run | jq -r '.fingerprint')"
"$CI_SKILLS_INSTALLER" --upgrade --apply --confirm-upgrade "$FINGERPRINT" --timeout 600s
```

Interrupted installations have a separate recovery path:

```bash
"$CI_SKILLS_PYTHON" "$CI_SKILLS_CHECKOUT/tools/install_ci_skills.py" \
  --recover --json
"$CI_SKILLS_PYTHON" "$CI_SKILLS_CHECKOUT/tools/install_ci_skills.py" \
  --recover --apply --confirm-recover --timeout 10s --json
```

An upgrade preserves the previous copy or link under `.ci-skills.backups/` inside the skills directory (so one-level
skill scanners discover only the active `ci-skills/SKILL.md`) and reads back the installed digest. Installation,
upgrade, and recovery default to dry-run. The installer requires a clean committed skill subtree; compare its reported
digest with `skill.digest` in later reports. It accepts `--json`, `--yaml`, and `--help`.

A Codex session can install the merged skill straight from GitHub instead:

```text
Install the skill from https://github.com/spyroot/ci-skills/tree/main/ci-skills
```

The direct GitHub skill install skips the Python/native dependency and `glab-stack` setup. Prepare the runtime in
step 1 separately, and use the checkout installer in step 2 when you also need `glab-stack`.

Either way, each execution host still needs its own credentials and its own target file — installation grants nothing.

## Design and composition

An agent can perform these operations through existing clients such as `glab` and `oc`. The value of CI Skills is
deterministic, tested execution: construct requests, parse JSON, normalize and reduce the result, and perform the
required read-back. This avoids repeated `jq` construction, missed response keys, and corrective reads. It consumes
existing APIs rather than reimplementing their behavior; hypothetical simultaneous milestone updates alone do not
justify another coordination layer or test family.

The discovery design reduces context too: offer the actions available here and small pointers to relevant references.
A broad cluster returns little information; a selected smaller cluster can return more detail within that scope.
The [documentation root](docs/README.md) routes from this consumer view to the capability model, combo candidates,
interface contracts and delivery plans.

## Proposition interface

With the installed root selected above, run:

```bash
"$CI_SKILLS_ROOT/bin/reference.py" --json
"$CI_SKILLS_ROOT/bin/reference.py" glab --json
"$CI_SKILLS_ROOT/bin/reference.py" gitlab_job.py --json
```

These select the root, GitLab tools, and one command's connections. `--yaml` is also supported; no credentials are needed.

A proposition is a compact offering of the tools and references at one node. The entrypoint proposes the main clusters;
each selected node proposes its own relevant tools and references. Nodes form a graph: related job, pipeline, runner,
and milestone tools can appear together, and multiple nodes can point to the same command or document.

The following root/jobs payload excerpts use the installed filenames and reference pointers defined by the
[CI11 proposition interface](docs/phases/CI11-TOOLS.md#proposition-interface). The
[current capabilities](#current-capabilities) below describe the shipped commands.

Root, showing the `glab` cluster:

```json
{
  "glab": {
    "tools": {
      "gitlab_runner.py": {},
      "gitlab_pipeline.py": {},
      "gitlab_milestone.py": {},
      "gitlab_job.py": {}
    },
    "reference": [
      {
        "name": "mcp",
        "summary": "GitLab MCP configuration and toolsets.",
        "pointer": "get mcp"
      }
    ]
  }
}
```

Selecting `reference.py gitlab_job.py` returns that node's proposition directly:

```json
{
  "tools": {
    "gitlab_job.py": {},
    "gitlab_pipeline.py": {},
    "gitlab_runner.py": {}
  },
  "reference": [
    {
      "name": "mcp",
      "summary": "GitLab MCP configuration and toolsets.",
      "pointer": "get mcp"
    }
  ]
}
```

A descriptive filename identifies the action; the agent can request its native `--help` for arguments. Reference
pointers must be offered; following them is optional. A proposition returns the useful connections for that node
without expanding all commands or embedding the referenced documents.

The [proposition schema](docs/phases/CI11-TOOLS.md#proposition-schema) defines a root mapping of cluster names to nodes;
each node has a `tools` mapping (filename → `{}`) and an ordered `reference` array of `name`, `summary` and
`pointer` entries. Each pointer is the next `reference.py` invocation, such as `get mcp`; entries have no separate
`next` field. Responses carry `schema_version: "3.0"`, omitted from the excerpts above. The
[reference-next schema](schemas/reference-next.schema.json) retires the 1.x discovery envelope and 2.0 reference map;
its command-pointer definitions remain only for pipeline watch results.

## Callback workflow boilerplate

The [callback specification in CI11](docs/phases/CI11-TOOLS.md#callback-workflow-boilerplate) owns the following pattern.
Each workflow parses its own arguments, constructs typed actions and reusable callbacks, connects their results, runs
one executor, and emits through the existing report machinery. Concrete actions implement
[SkillAction](ci-skills/lib/python/core/abstract/skill_action.py); callbacks require an action at construction and
share the state bound by the executor. For example, the binary planner accepts caller-supplied `Path` values `spec`
and `source_repo`, plus strings `source_commit` and `commit_label`:

```python
from lib.python.core.abstract.callbacks import Callbacks
from lib.python.core.executor import WorkflowExecutor
from lib.python.core.binary_build import (
    BinaryBuildAction,
    BinaryBuildState,
    PlanBinaryBuild,
)

action = BinaryBuildAction(
    spec=spec,
    source_repo=source_repo,
    source_commit=source_commit,
    commit_label=commit_label,
)
plan = PlanBinaryBuild(action)
state = BinaryBuildState()
WorkflowExecutor(state, Callbacks([plan])).run()
result = plan.result
```

This callback validates the BuildConfig and exact Git commit, then returns the fingerprinted plan without building
or publishing an image. Each callback retains its own result mapping, including a valid empty `{}`. Longer workflows
construct their full callback sequence before execution; later callbacks read the same shared state.
`AbstractCallback` supplies the lifecycle contract, while provider callbacks reuse target resolution, `GlabAPIClient`,
milestone/runner operations, and report code. The
[code-to-abstraction map](docs/phases/CI11-TOOLS.md#ground-the-refactor-in-existing-code) specifies what moves or stays
shared. New combinations change the callback list rather than duplicate those implementations.

The runner workflow is `create_selfhosted_runner.py create|update|delete`. Start with
`reference.py harbor` to find the installed toolbox schema and the independent `toolbox.py`, `harbor_push.py`, and
`harbor_pull.py` operations. The installed
[toolbox schema](ci-skills/schemas/toolbox.schema.json) and
[command routing table](ci-skills/SKILL.md#command-routing) define the input shape and entrypoints. Use the command's
`--help` for its complete interface. The default invocation returns
a plan; repeat it with `--apply --confirm-plan DIGEST`.
The combo builds on OpenShift, publishes to Harbor, verifies the pulled toolbox, and registers the deployed GitHub
runner. Runtime access comes from the selected `target.toml`; repository GitHub validation tests the code separately.
For a compact execution trace, use `--log-level debug --log-format json --log-file PATH`. These shared diagnostic
options record callback outcomes, API methods/status codes, and command exit codes without provider payloads or secrets.
The result's `trace_artifact` points to that file; smoke reports link the artifact alongside verified read-back results.

## Current capabilities

- [Verify configured access](ci-skills/bin/access_check.py) (`access_check.py`): check configured GitLab, Kubernetes,
  Harbor, and optional GitHub (`--publication`) authorities and read back identities.
- [Check GitLab access](ci-skills/bin/gitlab_access.py) (`gitlab_access.py`: `check`): identify the effective
  credential source and read back the selected project or group.
- [Inspect pipelines](ci-skills/bin/gitlab_pipeline.py) (`gitlab_pipeline.py`: `get`, `start`, `watch`) and
  [jobs](ci-skills/bin/gitlab_job.py) (`gitlab_job.py`: `get`, `list`): read status, stage progress, runner details,
  and bounded traces; search within a job trace.
- [Manage milestones](ci-skills/bin/gitlab_milestone.py) (`gitlab_milestone.py`: `create`, `update`, `adjust-time`):
  create or update a milestone's title, description, dates, and state.
- [Commit repository files](ci-skills/bin/gitlab_repository.py) (`gitlab_repository.py`: `commit`): take caller-supplied
  file actions, branch and message, then return the verified commit SHA and file digests.
- [Protect GitLab branches](ci-skills/bin/gitlab_branch_protection.py) (`gitlab_branch_protection.py`: `get`, `list`,
  `protect`, `unprotect`): inspect, enforce, or remove branch push, merge, and force-push rules with live before-state
  confirmation and independent GET read-back.
- [Manage project CI/CD variables](ci-skills/bin/gitlab_variable.py) (`gitlab_variable.py`: `get`, `list`, `update`):
  inspect project variables (redacting masked values) or update an existing variable's value while preserving its
  attributes with live-plan confirmation and independent GET read-back.
- [Sync GitHub to GitLab mirrors](ci-skills/bin/gitlab_mirror.py) (`gitlab_mirror.py`: `sync`): configure pull
  mirroring with confirmed plan, credential handling, and read-back.
- [Manage merge requests](ci-skills/bin/gitlab_mr.py) (`gitlab_mr.py`: `create`, `update`): create an MR from selected
  branches with an optional description file, or assign an existing MR's milestone, then read back its IDs.
- [Open bug issues](ci-skills/bin/gitlab_issue.py) (`gitlab_issue.py`: `open-bug`, `create-bug`): create or reuse an
  issue with caller-supplied labels and an optional milestone.
- [Write wiki pages](ci-skills/bin/gitlab_wiki.py) (`gitlab_wiki.py`: `create`, `update`): create or update a page from
  supplied content, including documentation links.
- [Manage runners](ci-skills/bin/gitlab_runner.py) (`gitlab_runner.py`: `assign`, `bind-project`, `create`, `delete`,
  `get`, `list`, `rename-tag`, `set-name`, `set-protected`, `tag`): inspect, create, configure, or delete runners.
- [Deploy GitLab runner managers](ci-skills/bin/gitlab_runner_manager.py) (`gitlab_runner_manager.py`: `deploy`,
  `delete`): manage shell/Podman or Kubernetes-executor runner managers in OpenShift.
- [Connect GitLab Agents](ci-skills/bin/gitlab_agent.py) (`gitlab_agent.py`: `connect`, `verify`, `delete`): manage
  owned GitLab Agent installations, GraphQL/CI proof, and cleanup.
- [Manage GitHub self-hosted runners](ci-skills/bin/create_selfhosted_runner.py) (`create_selfhosted_runner.py`:
  `create`, `update`, `delete`): build/publish a toolbox and deploy/remove a Kubernetes runner.
- [Build toolboxes and mirror images](ci-skills/bin/toolbox.py) (`toolbox.py`: `create`, `update`, `delete`,
  [`harbor_push.py`](ci-skills/bin/harbor_push.py) `push`, [`harbor_pull.py`](ci-skills/bin/harbor_pull.py) `pull`):
  build/publish toolbox images and verify Harbor digest pulls.
- [Prepare a tool Pod](ci-skills/bin/prepare_tool_pod.py) (`prepare_tool_pod.py`: `prepare`, `remove`): prepare from a
  caller-supplied tool specification or remove by run ID, returning Pod identity, tool observations and cleanup.
- [Onboard an OpenShift node](ci-skills/bin/ocp_node_onboard.py) (`ocp_node_onboard.py`: `build`, `verify`, `join`,
  `remove`): build and verify a cluster-held ISO from native input, then join or remove the run (CSR/join mocked).
- [Diagnose Kubernetes and OpenShift](ci-skills/bin/): inspect storage
  ([`storage_report.py`](ci-skills/bin/storage_report.py)), events
  ([`event_trace.py`](ci-skills/bin/event_trace.py)), Cilium
  ([`cilium_status.py`](ci-skills/bin/cilium_status.py), [`cilium_node.py`](ci-skills/bin/cilium_node.py)), Ceph
  ([`ceph_cluster.py`](ci-skills/bin/ceph_cluster.py), [`ceph_kernel.py`](ci-skills/bin/ceph_kernel.py)), and node MTU
  consistency ([`k8s_verify_mtu_consistency.py`](ci-skills/bin/k8s_verify_mtu_consistency.py)).
- [Probe nested Podman readiness and build chain](ci-skills/bin/image_build_readiness.py) (`image_build_readiness.py`:
  `probe`, `chain`): run an inner container probe on one worker, or compose toolbox/Harbor/runner-manager deployment.
- [Enable an OLM operator](ci-skills/bin/ocp_operator.py) (`ocp_operator.py`: `install`, `apply`, `remove`): resolve the
  channel, catalog source and Subscription for a package, plan or apply shipped resources, and read back status.
- [Inspect and pause NVIDIA GPU Operator](ci-skills/bin/nvidia_gpu_operator.py) (`nvidia_gpu_operator.py`:
  `health-check`, `pause`, `resume`): inspect `ClusterPolicy`/`GPUCluster`, `NVIDIADriver` pools, DaemonSets,
  validators, non-standard drivers and MCPs, or confirm `pause`/`resume` across node, policy or `MachineConfigPool`.
- [Navigate skill references](ci-skills/bin/reference.py) (`reference.py`), call
  [`bin/ci-api`](ci-skills/bin/ci-api) (`check`, `get`) for bounded Git API reads, and plan builds with
  [`bin/ci-binary-build`](ci-skills/bin/ci-binary-build).

The Python commands use small entry points over reusable code in [lib/python/core](ci-skills/lib/python/core/).
Their `--help` output serves people, while `--json`, `--yaml`, and `--describe` expose versioned reports and command
contracts. The generated
[tools.json](ci-skills/tools.json) records options, access protocols, and target protocols. GitLab writes start with a
dry-run plan and require a confirmed plan digest to apply. Their subcommand contracts point to the applicable
[result schema](ci-skills/schemas/results/). Parser-to-catalog checks reject undeclared arguments and abbreviated flag names;
authentication continues through the shared target and credential resolvers.
Live validation uses the runtime setup and read-back described in the
[smoke cases](docs/phases/CI11-TOOLS.md#smoke-cases-runtime-setup-and-read-back).

Cilium and Ceph node diagnostics use non-TTY `kubectl exec` in existing Pods. The OpenShift MTU command creates
temporary debug Pods only with `--apply` and its matching plan digest.

## Tool grouping

Four patterns describe what a tool does. They can overlap: a combined report may also provide visibility.

- **Visibility:** Collects evidence and answers a status question in one report. A sanity check could compare MTU values
  across Kubernetes nodes; a project overview could summarize milestones, issues, merge requests, failed jobs, and
  failed pipelines.
- **CI Combo:** Focuses on agentic CI behavior. One defined action combines the `glab`, `glab api`, `gh`, or GitHub
  Actions steps an agent would otherwise invoke separately. For example, it could locate a pipeline, inspect its jobs,
  search relevant output, and return one structured result.
- **Generic Combo:** Assembles a view of a complex object from related components. A Ceph report in OpenShift could
  combine cluster health, storage components, workloads, and events.
- **Toolchain Combination:** Follows a prescribed sequence to create or configure a complex object for a selected
  scenario. Examples include building an OpenShift image with native build mechanics and publishing it to a linked
  Harbor registry, or creating and attaching a CI runner for a project and target cluster.

### Current mapping

- **Visibility:** [Access checks](ci-skills/bin/access_check.py), [Kubernetes events](ci-skills/bin/event_trace.py), and
  [node MTU consistency](ci-skills/bin/k8s_verify_mtu_consistency.py).
- **CI Combo:** [Pipeline inspection](ci-skills/bin/gitlab_pipeline.py) and
  [job and trace inspection](ci-skills/bin/gitlab_job.py) combine related CI records. [ci-api](ci-skills/bin/ci-api)
  supplies bounded API reads for such workflows.
- **Generic Combo:** [Ceph cluster diagnostics](ci-skills/bin/ceph_cluster.py) combines cluster health, OSD hierarchy,
  placement groups, and Pods; [Ceph kernel diagnostics](ci-skills/bin/ceph_kernel.py) adds selected node events.
- **Toolchain Combination:** [ci-binary-build](ci-skills/bin/ci-binary-build) plans an exact-commit OpenShift build, and
  [gitlab_runner.py](ci-skills/bin/gitlab_runner.py) plans and applies runner creation, assignment, tagging, or deletion.
  [toolbox.py](ci-skills/bin/toolbox.py), [harbor_push.py](ci-skills/bin/harbor_push.py),
  [harbor_pull.py](ci-skills/bin/harbor_pull.py), and
  [create_selfhosted_runner.py](ci-skills/bin/create_selfhosted_runner.py) provide the installed toolbox/runner workflows.

## Required next delivery

This `CI_SKILL` specification adds GitLab issue, milestone, board, label, pipeline, job, schedule, and wiki workflows,
plus issue-to-merge-request-to-QA evidence. The commands below are proposed; they are not yet present in the
[command catalog](ci-skills/lib/python/core/catalog.py).

Every new action needs a concrete script name, arguments, behavior, result, and independent read-back. Its Python entry
point must follow the [callback workflow pattern](#callback-workflow-boilerplate) over reusable code in
[lib/python/core](ci-skills/lib/python/core/). It must offer `--help` for people,
`--json` and `--yaml` for machines, and `--describe` for its command contract. [tools.json](ci-skills/tools.json) must
declare its options and access and target protocols. Each versioned report kind must have a paired formal JSON Schema
under `schemas/`, declared in the manifest and checked by validation. Project, group, board, runner, and label values
come from caller input, the selected binding, or GitLab; reusable code must not hardcode them.

### Proposed GitLab actions

- `ci-skills`: `start --project PATH --ref REF`, `retry --project PATH --pipeline-id ID`, and
  `cancel --project PATH --pipeline-id ID`; read back pipeline ID, status, ref, SHA, and jobs.
- `ci-skills`: `play|retry|cancel --project PATH --job-id ID`; read back the job status and linked pipeline.
- `ci-skills`: `list|play|create|update --project PATH [--schedule-id ID] [--ref REF]`; read back the schedule state and
  any resulting pipeline.
- `ci-skills`: `--project PATH|--group PATH --scope SCOPE --query TEXT`; search the selected GitLab scope and report
  each matching object's type, ID, title, and URL.
- `ci-skills`: `--project PATH|--group PATH [--search TEXT] [--state active|closed|all]`; report dates, state, linked
  issue counts, and completion progress.
- `ci-skills`: `--project PATH [--search TEXT] [--label LABEL] [--milestone-id ID]`; report matching issues, labels,
  milestones, state, and linked merge requests.
- `ci-skills`: `--project PATH --issue-iid IID [--milestone-id ID] [--label LABEL]`
  `[--unlabel LABEL] [--due-date YYYY-MM-DD] [--state opened|closed]`; read back the issue's labels, milestone, due
  date, and state.
- `ci-skills`: `list|cards|move --project PATH --board-id ID [--list-id ID]` `[--issue-iid IID]`; read boards, lists,
  and cards, and read back an issue's state and labels after a move.
- `ci-skills`: `list|create|update --project PATH|--group PATH [--name NAME]` `[--color HEX] [--description TEXT]`;
  manage native GitLab labels using structured, extensible naming conventions. Values such as `p0`, `p1`, `fix-first`,
  and `baseline-ready` are examples of data, not constants.
- `ci-skills`: `read|record-qa --project PATH --issue-iid IID` `[--merge-request-iid IID] [--evidence-url URL]`; show
  the issue, merge-request, and QA evidence relationship using GitLab-native links.
- `ci-skills`: `sync --project PATH --slug SLUG --doc-path PATH|--doc-url URL`; update a wiki page's repository
  documentation link and read back its slug and content digest.
- `ci-skills`: `validate --report PATH --schema KIND`; validate a result against its paired formal JSON Schema and
  report any contract errors.

Pipeline and job actions must support status and output read-back; schedules need equivalent state read-back after
changes.

## Target selection

Use only the provider sections your command needs. Without an explicit binding, target selection uses
`CI_SKILLS_TARGET`, the consumer project's `.ci-skills/target.toml`, then the user's `~/.ci-skills/target.toml`.
The selected file does not inherit missing sections or credentials from another tier. Reports identify the selected
source. See the installed [access reference](ci-skills/references/access.md#where-the-target-file-comes-from) for
command exceptions, smoke filename selection and credential resolution, and the
[project binding](ci-skills/references/project-binding.md) for an existing kubeconfig resolver.

### Live smoke setup

A live smoke, or live test, reproduces the installed user experience when a user installs the skill in their agentic
setup: the user clones this repository, installs ci-skills into Codex or Claude, puts their configuration in
`~/.ci-skills/target.toml` with references to their own credentials (a token file, a kubeconfig, or a CLI login), and
uses the commands against their real GitLab, Kubernetes, GitHub, Harbor, or any subset of them. The actor is the
agent: a Codex or Claude session that, through ci-skills, decides to create a runner or read a job and runs the
ci-skills command instead of hand-rolled `glab`, `kubectl`, or `jq` calls. Every provider section is optional. A
target that declares only `[kubernetes]` runs every command whose only declared authority is Kubernetes
(`requires_authorities` in `--describe`); a command that needs a provider the target does not declare reports
`BLOCKED` and names the authority tables it requires instead of running. `access_check.py` checks the configured
authorities; `--publication` additionally requires `[github]`. The setup runs without the `ci-skills-smoke` switch,
which would select `ci-skills-smoke.toml` instead. The target file is that user's configuration: it never carries this
repository's CI, gate, or delivery settings.

## GitLab operations

For GitLab-only work, the selected target file may contain only the selected GitLab instance table,
`[gitlab_private]` or `[gitlab_public]`, with its exact `url`. `[gitlab_routing]` is optional; when the file declares
it, each row value must name a table the same file declares. `gitlab_job.py` selects its project from `--job-url`.
The same target selection above applies. Storage, event, and Cilium diagnostics need only `[kubernetes]`; the full
`access_check.py` checks whichever authorities the target configures; `--publication` additionally needs GitHub.
Pass `--project PATH` to each command below. A target that serves one project may set `project` in its GitLab
instance table; `--project` overrides it for one invocation.

The operation access check reads back the effective GitLab identity and exact numeric target before a write:

```bash
"$CI_SKILLS_ROOT/bin/gitlab_access.py" check \
  --project group/project --json
"$CI_SKILLS_ROOT/bin/gitlab_milestone.py" create \
  --project group/project --title "Release checkpoint" --json
```

The second command prints a `DRY_RUN` plan with `plan_digest` and makes no API call. When the requested change is
authorized, pass that digest with `--apply --confirm-plan DIGEST`; the command rechecks the selected credential,
identity, and target, reads the resource before changing it, and independently reads it back. The same pattern applies
to `gitlab_issue.py open-bug`, `gitlab_wiki.py create|update`, and `gitlab_runner.py assign|create|tag`. Runner creation
requires the same `--token-out PATH` on the dry-run plan and apply to bind the one-time token destination into the plan
digest. The token is saved at that caller-selected path; creating a record does not register or start a runner.

If a create response is lost, the next apply reads the complete exact-title or description list. When no record exists,
that call clears the pending marker and blocks without posting; repeat the same confirmed plan to create it. If a runner
with the description exists, inspect its numeric ID and scope in GitLab before deciding whether to remove that record
through the GitLab UI. A lost one-time token cannot be recovered from the record. After an authorized removal, repeat
the confirmed plan once to clear the marker and again to create. Do not remove a runner merely because its description
matches.

Group runner assignment has one extra read-only step: set `group` in the selected GitLab instance table, then call
`gitlab_runner.py assign --runner-id ID --live-plan --json` to read the exact project IDs. Its `PLANNED` result supplies
the digest for `--apply --confirm-plan DIGEST`. Apply rechecks group membership and blocks before a write if it changed.
The default offline `DRY_RUN` plan makes no API call and is not apply-ready for a group.

`gitlab_runner.py get|list` reads selected live runners. Deletion requires `delete --runner-id ID --live-plan` to bind
the exact identity and project assignments before `--apply --confirm-plan DIGEST`; apply rechecks that snapshot.

Run `<command> --describe` for the machine contract and `--help` for examples. The generated `tools.json` marks each
command read-only or mutating, lists its subcommands and options, and routes an agent to the correct first access call.

### GitLab Agent connection

Use `gitlab_agent.py connect|verify|delete` for an owned installation and actual selected-project CI access.
The [Agent reference](ci-skills/references/gitlab-agent.md) explains prerequisites and
[the completed plan](docs/exec-plans/completed/ci14-gitlab-connections.md) tracks qualification.
Pass `connect --project group/app --live-plan` to inspect fresh prerequisites and get a plan digest, then repeat
with its `--run-id RUN_ID --apply --confirm-plan DIGEST`. Optional `--project-name` supplies the consumer naming base;
explicit Agent/namespace names win without changing real provider identity. Live-plan reports fresh-workload egress
UNPROVEN; connect must verify a real GraphQL/owned-Pod connection before PASS. Connection alone is not CI proof:
`verify --project group/app --run-id RUN_ID --job-url JOB_URL` checks an actual selected-project consumer job.
Successful connect retains its installation. Initial and repeated cleanup both use
`delete --project group/app --run-id RUN_ID --agent-name AGENT_NAME` with existing live-plan/confirmation controls.
Cleanup removes only verified run-owned native IDs/UIDs and preserves every pre-existing object.

## For agents

Read the package [SKILL.md](ci-skills/SKILL.md) to choose a command and understand target resolution, status
interpretation, and evidence handling. Its [tools.json](ci-skills/tools.json) is the machine-readable command contract.

## Commands

Run `<command> --help` or `--describe` for shared options; only what is specific to each command is listed here. Pass a
full source commit SHA with `--revision` when the installed copy has no Git metadata, and `--output-dir PATH` to write
paired JSON and text files; without that option no report file is written.

- `access_check.py` checks the configured authorities and runs the declared live collector reads. `--publication`
  also requires repository admin permission and read-back of required branch checks. `--job-url URL` also checks that
  job, pipeline, runner, and trace. `--ceph-namespace NAME` adds Ceph health, OSD, PG, and Pod reads to that receipt;
  use those options when testing the corresponding live capabilities.
- `gitlab_job.py get|list`: `get --job-url URL` reads a selected job, pipeline, runner, and bounded trace (supports
  `--search TEXT`); `list` enumerates jobs for a project/pipeline.
- `gitlab_pipeline.py get|start|watch` (bare `--pipeline-id ID` defaults to `get`): reads pipeline progress and jobs,
  starts a confirmed pipeline, or watches until settled.
- `storage_report.py` correlates PVCs, standalone PVs, Pods, attachments, and controllers. Filters:
  `--namespace NAME|all`, `--node NAME`, `--storage-class NAME`, `--phase Pending|Bound|Lost|Released|Failed|all`, and
  `--search TEXT`.
- `event_trace.py` prefers the `events.k8s.io/v1` API and falls back to core Events only when that API is unavailable.
  It accepts `--last` (`5m`, `90s`, `2h`, `7d`), `--from`, `--to`, `--namespace`, `--kind`, `--object`, `--reason`, and
  `--search`. `--last 15m` is shorter than computing an RFC3339 pair; the default window is the previous hour, which is
  the trap when correlating a job that failed earlier.
- `cilium_status.py` reads Cilium resources and executes non-TTY health on ready agents. It accepts
  `--namespace NAME|auto`, `--node`, and `--search`. Peer and endpoint findings stay in the report even when the read
  succeeds.
- `gitlab_access.py check` reads the GitLab identity and selected project or group without requiring GitHub or
  Kubernetes access.
- `gitlab_mirror.py sync` configures GitHub-to-GitLab pull mirroring with confirmed plan, credentials, and read-back.
- `gitlab_milestone.py create|update|adjust-time` manages exact milestone IDs and dates;
  `gitlab_issue.py open-bug|create-bug` creates or reuses a bug.
- `gitlab_repository.py commit` accepts a selected GitLab project, branch, commit message and caller-supplied native
  file actions. Its confirmed apply returns the commit SHA, branch and independently verified file digests.
- `gitlab_branch_protection.py get|list|protect|unprotect` reads, protects, or unprotects GitLab project branches
  with live-plan confirmation, rollback restoration on replace failure, and independent GET read-back.
- `gitlab_variable.py get|list|update` reads project CI/CD variables (never printing masked values) or updates an
  existing variable's value while preserving its attributes, verified by independent GET read-back.
- `gitlab_mr.py create|update` accepts selected branches, a title and an optional `--description-file` for creation, or
  an MR IID and milestone ID for assignment. Its confirmed apply returns the verified MR ID, IID and milestone ID.
- `gitlab_wiki.py create|update` manages one selected page;
  `gitlab_runner.py assign|bind-project|create|delete|get|list|rename-tag|set-name|set-protected|tag` manages runner
  records, tags, protection, and assignments (mutating verbs require `--confirm-plan`; `get|list` are live reads).
- `gitlab_runner_manager.py deploy|delete` deploys or removes a shell/Podman or Kubernetes-executor runner manager.
- `gitlab_agent.py connect|verify|delete` manages owned GitLab Agent installations, GraphQL/CI verification, and cleanup.
- `create_selfhosted_runner.py create|update|delete` builds/publishes a toolbox and deploys/removes a GitHub runner.
- `toolbox.py create|update|delete`, `harbor_push.py push`, and `harbor_pull.py pull` build toolboxes, push to Harbor,
  and verify pulled image digests.
- `prepare_tool_pod.py prepare|remove` accepts a tool specification or an existing run ID. Confirmed preparation
  returns the Pod and observed tools; removal reads back absence of its run-owned resources.
- `image_build_readiness.py probe|chain` runs the nested Podman worker probe (`probe`) or composes toolbox build,
  Harbor push, runner creation, and manager deployment (`chain`).
- `ocp_node_onboard.py build|verify|join|remove` builds/verifies a cluster-held OpenShift node ISO and joins/removes
  nodes (CSR and join remain mocked).
- `ocp_operator.py install|apply|remove` resolves OLM package metadata and plans/applies shipped custom resources
  (`--apply` and `remove` await CI16-M2..M4).
- `nvidia_gpu_operator.py health-check|pause|resume` inspects GPU Operator/DRA/MOK/MCP health and confirms
  pause/resume across node, policy, or `MachineConfigPool` scopes.
- `reference.py` navigates the offline proposition graph and reads `ci-skills/references/*.md` without credentials.
- `bin/ci-api check|get` runs bounded GitHub/GitLab API reads; `bin/ci-binary-build` plans exact-commit OCP builds.
- `ceph_cluster.py --namespace NAME` reads Ceph health, root/rack/host/OSD hierarchy, inactive PGs, and OSD/monitor Pods
  on the pinned cluster. It accepts `--operator`, `--node`, `--ready`, and `--condition` filters.
- `k8s_verify_mtu_consistency.py --json` reads the selected node inventory and prints a plan digest. To collect PCI
  Ethernet interface MTUs, run `k8s_verify_mtu_consistency.py --apply --confirm-plan SHA256 --json` with that digest.
  This OpenShift command requires `oc` and `kubectl` and blocks on a non-OpenShift API. `--node NAME` scopes both calls.
  The apply uses `oc debug`, creates temporary Pods, and verifies cleanup; its JSON and human table show each node,
  interface, PCI device, optional IPv4 address, and MTU. A mismatch is `PARTIAL` with a finding, and no host interface
  is changed.

The Cilium and Ceph node commands run from the skill's execution host. They use the same target and Kubernetes access
gate as the cluster collectors, then select exactly one Running Pod on the declared node. They never create a Pod:

- `cilium_node.py --json` executes `cilium-dbg status --verbose --output json` and
  `cilium-health status --verbose --output json` concurrently inside the selected existing agent Pod. It reports bounded
  summaries and explicit daemon or peer failures in `findings`; a degraded agent remains a successful read with `PASS`
  collection status when both commands return valid evidence. Use `--search TEXT` to narrow its returned records.
- `ceph_kernel.py --json` runs `journalctl -k` inside the selected existing Pod only after reading back its configured
  host journal mount. It reads the previous three minutes of entries matching `libceph|rbd|ceph`. Each record has a UTC
  timestamp, priority, classification, and machine-readable recommended action. It performs no recovery action. The
  window is the previous three minutes, with bounded output; a limit hit is reported as `PARTIAL`. Use `--search TEXT`
  and `--classification NAME` to narrow returned records without changing the underlying read status.

The kernel classifier emits action codes for observed blocklisting, auth failure, connectivity timeout, and I/O errors.
Other priority 0–3 entries receive `review_ceph_kernel_event`; informational entries have no action. The action code is
a prompt for investigation, not a claimed root cause.

Both accept `--binding`, `--yaml`, `--dry-run`, and `--help`. Exit code 0 means the node read succeeded or
a dry run was requested; code 2 means incomplete evidence. An absent, ambiguous, or wrong-node Pod blocks;
`ceph_kernel.py` also blocks when the declared host journal directory is not mounted in its container.

Each collector checks its declared authority before collecting. The full three-authority receipt runs in
`access_check.py`. A collector report names its gate in `access.profile`; the receipt names it in top-level `profile`.
Exit code 0 means `PASS` or a marked `DRY_RUN`; code 2 means `BLOCKED` or `PARTIAL`. JSON and YAML failures emit a
structured report on stdout.

A collector that could not read blocks the gate. One that read successfully while reporting an unhealthy component does
not, as long as the capability it proves was demonstrated at least once. Each live check reports `access_proven` next to
its own `status`.

## Validation

Repository development uses separate Bash tooling: the `install.sh` adapter starts the Python copy installer, and
`bless.sh` and `scripts/ci/static.sh` share the checks in `lib/bash/automation/bless.bash`. The validation workflow
also runs the declared Python and Bats tests. These development gates are separate from installed skill commands.

Local `bless.sh` runs static checks before commit. GitHub runs the same shared lint checks, including ShellCheck,
workflow/YAML and Markdown checks, schemas, diff hygiene, secrets, and Ruff lint/format. Existing GitHub jobs also
exercise Python mocks, edge cases, and package behavior on the current runner. These test suites run on GitHub;
GitHub does not need private GitLab or Kubernetes access.

The registered `gates/gate-ci-skills-portability.py` checks selected executable tests and smoke sources for fixed
deployment selectors, including locally consumed target files. Runtime inputs and the operation's own synthetic
fixtures are allowed; arbitrary helper calls are outside its bounded analysis. Its JSON/YAML report is defined by
`schemas/ci_skills_portability.schema.json` and identifies source locations without exposing selected values.

Live functional checks install the candidate skill and execute its affected commands against real configured targets.
Verify results through read-back and clean up created test resources. Dry-run and mocked results do not replace this
proof. Fix observed code defects in the shared implementation, reinstall, and repeat the affected live check; added
mocked regressions run on GitHub.

`target.toml` selects runtime targets and credentials for the installed skill, including GitHub capabilities and
cross-provider workflows. It is not this repository's CI or delivery configuration. Changing a runtime target does
not change repository merge requirements by itself. Live targets gate code validation in exactly one way: the
committed live-acceptance receipts described below must be bound to the candidate and fresh. The skill's target
file belongs to whoever installs the skill and never carries this repository's merge policy; GitHub enforces
`ci-skills/required` through its own branch rules. Preserve candidate identity, relevant live evidence, and the
required GitHub result as distinct proof. `standards-binding.yaml` pins the shared Standards contracts. The
local agent and handoff files are ignored.

### Live acceptance receipts and freshness

`tools/check_live_acceptance.py` checks captured installed-skill results against the candidate functional checksum,
result contract, read-back, cleanup and freshness window in
[inventory/ci/live-acceptance.json](inventory/ci/live-acceptance.json). Its report names the selected `mode` and
`tested_revision`. All selected receipts must come from the same installed revision; a mixed set fails.

Pull requests, pushes and scheduled checks use targeted mode with `tests/acceptance/candidate`. This checks the
committed proof for the affected capability. It does not run live actions or require another Podman probe.
The scheduled check re-evaluates that evidence's identity and freshness; it does not trigger new live work.
The policy's `requiredOperations` lists operation keys that both modes must cover with accepted receipts.
An empty, malformed or unsupported requirement blocks the check; selecting a smaller receipt directory cannot
omit a required operation. The current baseline requires access proof. Add each capability's required operations
when its validator and live evidence are integrated; access proof does not certify those later capabilities.

The complete operation set remains available explicitly:

```bash
python tools/check_live_acceptance.py --root . --aggregate --json
```

CLI aggregate mode is the default for compatibility. In GitHub's **Run workflow** form, set `aggregate` to `true`
to select it; the form defaults to targeted mode. Aggregate checks the policy's receipt directories, including
`tests/acceptance/candidate`. It requires every declared operation, its required APPLIED/NO_OP pairs, matching setup
context, one tested revision and the candidate functional checksum. Toolbox/runner proof includes an independent
read of the exact runner created by the chain.
Historical receipt tests verify their original source checksum without claiming execution on a changed candidate.
Neither mode changes a receipt's captured revision or checksum. Superseded receipts remain under
`tests/acceptance/historical/`.

#### Live test through an agent

1. Use the installer above to install or upgrade the independent `ci-skills` copy in Codex or Claude.
2. Start a fresh agent without the development conversation or repository source instructions.
3. Ask that agent to **use ci-skills** for the actual task, naming the target and requested result. For example:
   “Use ci-skills to build a toolbox with Go and golangci-lint, publish it, and add its runner to my GitLab project.”
4. Confirm that the agent discovers the installed commands, reads their help and relevant reference pointers,
   and executes those commands. Developer worktree inspection, parent-provided command recipes or replacement
   ad hoc code do not prove the installed skill works.
5. Capture the actual installed revision, command results and independent read-back. Put the sanitized result
   receipts for that capability in `tests/acceptance/candidate`, retaining their original identities.
6. Check the selected proof:

```bash
python tools/check_live_acceptance.py --root . --no-aggregate \
  --receipts tests/acceptance/candidate --json
```

The toolbox/runner combo builds the toolbox, publishes it and configures the durable runner. Consumer verification
is separate from that combo; it does not add a pipeline or test job to the delivered command.

#### Live acceptance reruns

For a targeted failure or stale receipt, repeat only the selected task through the agent procedure above.
When a full aggregate run is explicitly requested, keep the installed revision fixed, ask the same agent to execute
the complete declared operation set, and capture these receipts. This aggregate scenario needs GitLab and
Kubernetes; GitHub is additionally required only when publication checking is selected:

1. `access_check.py --json --job-url <declared job> --ceph-namespace <declared namespace>
   --receipt-out tests/acceptance/receipts/access-check.json`.
2. `gitlab_access.py check --project <declared project> --receipt-out tests/acceptance/receipts/gitlab-access.json`.
3. Each required GitLab operation with `--apply --confirm-plan DIGEST --receipt-out
   tests/acceptance/receipts/<tool>-<case>.json`, repeated once for its `NO_OP` receipt: milestone create, update and
   adjust-time; issue open-bug; wiki create and update; runner assign and tag. Runner create and assign stay under
   `tests/acceptance/receipts/`; runner delete, get and list keep their receipts under
   `tests/acceptance/runner-lifecycle/` and the tag pair under `tests/acceptance/runner-tag/`.
4. Run the checker locally and commit only a `PASS` set. Move a superseded receipt to
   `tests/acceptance/historical/` instead of deleting it.

The GitLab Agent series is five receipts from one run of one installed copy, plus one cleanup record:

1. `gitlab_agent.py connect --live-plan`, then `--run-id RUN_ID --apply --confirm-plan DIGEST --receipt-out
   agent-connect-applied.json`; repeat the confirmed connect for `agent-connect-no-op.json`.
2. Stage the proof job and run it as in the [Agent reference](ci-skills/references/gitlab-agent.md#ci-access-proof-job),
   then `gitlab_agent.py verify --run-id RUN_ID --job-url JOB_URL --receipt-out agent-verify.json`.
3. `gitlab_agent.py delete --run-id RUN_ID --agent-name AGENT_NAME` with live plan and confirmation, receipt
   `agent-delete-applied.json`, then
   `python tools/qualify_agent_cleanup.py observe --skill SKILL --connect-receipt agent-connect-applied.json
   --out after.json`, with the `--binding`, `--gitlab` or `--gitlab-profile` the series used.
4. Repeat the confirmed delete for `agent-delete-no-op.json`, observe again into `repeat.json`, then
   `python tools/qualify_agent_cleanup.py attach --skill SKILL --connect-receipt agent-connect-applied.json
   --after after.json --repeat repeat.json --receipt agent-delete-no-op.json
   --out agent-delete-no-op-with-cleanup.json`.
5. Commit the four receipts and the attached NO_OP receipt. `observe` refuses another installed copy and refuses
   while the Agent, its token or any run-created object in the ownership record still exists; `attach` requires the
   `after` read before the repeat receipt and the `repeat` read after it; `check_agent_series` rejects the series
   without the record.
