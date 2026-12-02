# GitLab branch protection

Source: [GitLab Protected Branches API](https://docs.gitlab.com/api/protected_branches/),
checked 2026-12-01.

Use `gitlab_branch_protection.py` to inspect, protect, or unprotect branches on a
GitLab project through the configured `glab` host and indexed target token, with
live before-state confirmation and independent `GET` read-back.

## Access level roles

Role options map directly to GitLab's numeric access levels:

| Role name | GitLab `access_level` |
| --- | --- |
| `no-one` | `0` |
| `developer` | `30` |
| `maintainer` | `40` |
| `admin` | `60` |

Defaults for `protect` match GitLab's standard baseline:
`--push-access-level maintainer`, `--merge-access-level maintainer`, and
`--allow-force-push false`.

## Read current protection

```bash
# Inspect one branch rule (reports protected: true/false)
gitlab_branch_protection.py get --project "$PROJECT" --branch "$BRANCH" --json

# List all protected branch rules on the project
gitlab_branch_protection.py list --project "$PROJECT" --json
```

## Protect a branch (live plan -> confirm -> read-back)

```bash
# 1. Capture live before-state and plan_digest
gitlab_branch_protection.py protect --project "$PROJECT" --branch "$BRANCH" \
  --push-access-level maintainer --merge-access-level maintainer \
  --allow-force-push false --live-plan --json

# 2. Apply with the printed plan_digest and verify via independent GET
gitlab_branch_protection.py protect --project "$PROJECT" --branch "$BRANCH" \
  --push-access-level maintainer --merge-access-level maintainer \
  --allow-force-push false --apply --confirm-plan "$PLAN_DIGEST" --json
```

Repeating `protect` when live settings already match returns `NO_OP` (`mutated: false`).
If an existing protected branch has custom per-user, per-group, or deploy-key
entries, `protect` fails closed (`branch_protection_complex_rules_present`) rather
than silently dropping them. Replacing a simple rule deletes and recreates it
with automatic rollback restoration of the prior rule if the recreate `POST` fails.

## Remove branch protection

```bash
gitlab_branch_protection.py unprotect --project "$PROJECT" --branch "$BRANCH" --live-plan --json
gitlab_branch_protection.py unprotect --project "$PROJECT" --branch "$BRANCH" \
  --apply --confirm-plan "$PLAN_DIGEST" --json
```

Repeating `unprotect` on an already unprotected branch returns `NO_OP`.

## Related commands

Select `reference.py gitlab_pipeline.py` to run pipelines with
`--require-protected-ref`, or `reference.py gitlab_repository.py` for file commits.
