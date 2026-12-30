# CI Call-Stack, RTT, and Time-to-Merge Inventory

This inventory records empirical wall-clock timings, GitHub Actions CI durations, GitLab API call counts,
and redundant round-trip (`N×` RTT) hotspots captured from installed candidate live-acceptance runs on
`spyroot/ci-skills`. All figures below come from candidate receipts and GitHub Actions workflow runs.

## 1. End-to-End Time-to-Merge Breakdown

Measured across `PR #236` (`feat/gitlab-combos`, merged `b47c971`, run `52231499541`) and `PR #240`
(`feat/ci15-github-arc`, merged `ea334c0`, runs `52528002562` and `52643799089`):

| Stage | Uncontended | Contended / Uncached | Primary Bottleneck |
| --- | --- | --- | --- |
| Live bench (8 receipts) | `~36–47m` | `~65–85m` | Double Helm dry-run, `kubectl`, `hott/test` |
| `gate-ci-skills-endpoints` | `~45–55s` | `~55s` | Fast (parallel) |
| `test-install` | `~3m–4m` | `~4m` | Fast (parallel) |
| `validate` | `~12–22m` | `~22m 30s` | Static, unit, bats, live-acceptance check |
| `mutation-focused` | `~12–33m` | `~56–65m` | Shared input edit clears 20-module cache |
| `required-result` | `~40–50s` | `~1m` | Waits for 4 parallel jobs |
| **Total wall time** | **`~55–75m`** | **`~95–125m`** | Live bench (`~40m`) + `mutation-focused` |

Editing `pyproject.toml` or `.github/workflows/validate.yml` triggers `shared_input_changed`, invalidating the
mutation cache across all 20 registered modules (`10,000+` mutants).

## 2. Live Candidate Bench Step Timings

Captured from installed candidate `601dfe2` (`pr-arc-mirror` and `pr-arc-agent6`) and confirmed on final
`PR #240` candidate `b55f84f` (`pr-arc-mirror` and `pr-arc-agent5`, `~42m` total):

| Bench Step | Duration | Primary Work Executed |
| --- | --- | --- |
| `0. install_ci_skills.py` | `~50s` | Copy skill tree + SHA-256 tree/functional digests |
| `1. qualify_mirror.py --apply` | `5m 38s` | Mirror create, sync, repeat `NO_OP`, delete, absence |
| `2. gitlab_agent.py connect` (`APPLIED`) | `~8m 00s` | Plan (`~1m 30s`) + apply (`~6m 32s`: double dry-run) |
| `3. gitlab_agent.py connect` (`NO_OP`) | `4m 00s` | Live plan (`2m 00s`) + apply (`2m 00s`) |
| `4. pipeline start/watch + verify` | `5m 41s` | Start (`2m 59s`), watch (`19s`), `verify` (`2m 23s`) |
| `5. gitlab_agent.py delete` (`APPLIED`) | `7m 06s` | Plan (`1m 39s`), delete (`4m 12s`), observe (`1m 15s`) |
| `6. gitlab_agent.py delete` (`NO_OP`) | `2m 56s` | Plan (`46s`), delete (`50s`), observe+attach (`1m 20s`) |
| `7. access_check.py` | `1m 54s` | GitHub, GitLab, Harbor, K8s, Ceph, event trace |
| **Total (uncontended)** | **`~36m 05s`** | `~42–47m` with cluster/KAS latency or retry |

## 3. GitLab API Call-Count Matrix per Candidate Operation

Exact call counts recorded in `records[0].credentials.gitlab.calls` from candidate receipts
(`601dfe2`, `pr-arc-agent6`, project `123`, agent `97`, token `95`):

| Operation / Receipt | Calls | Dup `N×` | Dup % | Top Repeated Endpoints |
| --- | ---: | ---: | ---: | --- |
| `agent-connect-applied.json` | 17 | 7 | 41% | `4× projects/123`, `2× agents`, `2× tokens` |
| `agent-connect-no-op.json` | 9 | 2 | 22% | `2× projects/123` + `1× projects/hott%2Ftest` |
| `agent-verify.json` | 15 | 2 | 13% | `2× projects/123` + `1× projects/hott%2Ftest` |
| `agent-delete-applied.json` | 20 | 11 | 55% | `4× agents/97`, `4× tokens/95`, `3× projects/123` |
| `agent-delete-no-op.json` | 6 | 2 | 33% | `2× projects/123` + `1× projects/hott%2Ftest` |
| Paired `--live-plan` (4 runs) | ~31 | ~10 | ~32% | Repeated `user`, `projects/123`, `metadata` |
| **Agent series total** | **~98** | **~34** | **~35%** | Project, agent, and token re-reads per CLI run |

Note: `agent-connect-applied.json` through `agent-delete-no-op.json` also invoke `glab api` as a fresh
subprocess per GitLab HTTP request, paying process startup, TLS handshake, and token-file overhead on
every call.

## 4. Confirmed `N×` RTT Call-Stack Hotspots

| ID | Call-Stack Owner | Redundancy Summary | Wall-Time Impact |
| --- | --- | --- | --- |
| `RTT-01` | `cluster_agent/connect.py`, `helm/native.py` | Double `helm template --dry-run=server` | `~4–6m` |
| `RTT-02` | `core/helm/native.py` (`_verify_target`) | `kubectl` checks before every Helm call | `~3–5m` / bench |
| `RTT-03` | `core/gitlab/cluster_agent/*.py` | Re-fetches project, agent, and token `2–4×` | `~1–2m` / bench |
| `RTT-04` | `core/gitlab/gitlab_api.py` | Fresh `glab` subprocess per HTTP request | `~2m` / bench |
| `RTT-05` | `qualify_agent_cleanup.py` / fixtures | Shared `"test"` agent name causes retries | `~20–40m` / clash |

Details by hotspot:

- **`RTT-01`:** `connect --apply` runs `helm template --dry-run=server` once in pre-check and again inside
  `HelmClient.install_fresh`, pulling full OpenShift OpenAPI discovery over VPN twice.
- **`RTT-02`:** `HelmClient._verify_target()` spawns `kubectl config view` and `kubectl auth whoami` before
  every individual Helm subcommand (`status`, `template`, `install`, `upgrade`, `uninstall`, `values`), adding
  `~15–25s` per Helm call.
- **`RTT-03`:** Sequential callbacks re-read `projects/<id>`, `cluster_agents/<id>`, and `tokens/<id>` instead
  of sharing the already-verified immutable project record within one command (`41–55%` duplicate reads, `34+`
  redundant calls per bench).
- **`RTT-04`:** Spawning `glab` per request pays `~0.5–1.5s` process + TLS startup tax across `~100` calls.
- **`RTT-05`:** Hardcoded `hott/test` agent name `"test"` serializes concurrent PR benches and causes collision
  retries (`agent_registration_already_present`).

## 5. Projected Impact of Optimizing `RTT-01` through `RTT-05`

| Metric | Current Baseline | Projected (`RTT-01..05`) | Expected Reduction |
| --- | --- | --- | --- |
| Live bench (8 receipts) | `~36–47m` | `~10–14m` | **`~3.3×` faster** (`-26` to `-33m`) |
| Agent GitLab API calls | `~98` calls | `~55–64` calls | **`-35%` to `-44%` calls** |
| `kubectl` check spawns | `~30–40` spawns | `~6–8` (once/CLI) | **`-80%` subprocesses** |
| Helm server dry-runs | `2` / connect | `1` / connect | **`-50%` OpenAPI pulls** |
| Bench agent collisions | Frequent | `0` (per-run name) | Eliminates `20–40m` stalls |
