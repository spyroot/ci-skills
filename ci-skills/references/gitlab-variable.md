# GitLab Project CI/CD Variables

## When To Use

Use `gitlab_variable.py` to inspect project CI/CD variables or update an
existing variable's value on a GitLab project through the bound host and
indexed token, with live before/desired confirmation and independent `GET`
read-back.

## Core Rules

- `get` and `list` are read-only and never mutate GitLab.
- `update` only updates an **existing** project variable. If the variable does
  not exist, `--live-plan` and `--apply` fail closed (`variable_not_found`)
  rather than silently creating a variable with default flags.
- Masked (or hidden) variable values are **never** printed in JSON, human
  output, plans, logs, or errors (`value` is always `null`, while
  `value_sha256` proves identity and change).
- `update` preserves the existing `variable_type`, `protected`, `masked`,
  `raw`, `environment_scope`, and `description` attributes unchanged.
- When multiple variables share the same `--key` across different environment
  scopes and `--environment-scope` is omitted, `get` and `update` fail closed
  (`variable_environment_scope_ambiguous`) until the caller selects an explicit
  `--environment-scope`.
- `--value` and `--value-file` are mutually exclusive; prefer `--value-file`
  for secrets, multiline payloads, or `file`-type variables so values never
  appear in process arguments or shell history.

## Standard Sequence

### 1. Inspect Variables (Read-Only)

```bash
# Inspect one variable (masked values appear as value: null with value_sha256)
gitlab_variable.py get --project "$PROJECT" --key "$KEY" --json

# Inspect one variable in an explicit environment scope
gitlab_variable.py get --project "$PROJECT" --key "$KEY" \
  --environment-scope production --json

# List all project variables
gitlab_variable.py list --project "$PROJECT" --json
```

### 2. Update An Existing Variable (Live Plan -> Confirmed Apply)

```bash
# Capture live before-state and confirmation plan_digest
PLAN_DIGEST=$(gitlab_variable.py update --project "$PROJECT" --key "$KEY" \
  --value-file /path/to/value.txt --live-plan --json | jq -r '.plan_digest')

# Apply using the exact live-plan digest and verify via independent GET
gitlab_variable.py update --project "$PROJECT" --key "$KEY" \
  --value-file /path/to/value.txt --apply --confirm-plan "$PLAN_DIGEST" --json
```

- If the live variable already has the exact desired `value_sha256`, `--apply`
  performs no `PUT` and returns `PASS` with `result_action="NO_OP"` and
  `mutated=false`.
- If the live variable changed between `--live-plan` and `--apply`,
  `plan_digest` changes and `--apply` fails closed before writing.
- GitLab enforces masking rules (minimum 8 characters, allowed characters, no
  whitespace) when updating a `masked=true` variable; invalid values fail
  closed with `provider_400` without echoing the secret value.
