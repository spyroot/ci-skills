# GitLab merge requests

Source: [GitLab Merge requests API](https://docs.gitlab.com/api/merge_requests/),
checked 2026-12-02. The installed command creates MRs and updates existing MRs'
milestones and/or descriptions; GitLab's other MR capabilities remain available
through its native API.

## Select the correct identities

| Command input | Native field | Meaning |
| --- | --- | --- |
| `--source-branch` | `source_branch` | Existing branch containing the requested changes. |
| `--target-branch` | `target_branch` | Existing destination branch. |
| `--title` | `title` | Requested MR title. |
| `--description-file` | `description` | UTF-8 file (<=1 MiB) for the MR description on create or update. |
| `--mr-iid` | `merge_request_iid` | Project-local MR number shown as `!N`. |
| `--milestone-id` | `milestone_id` | Global milestone `id`, not its project-local `iid`. |

Use the `id` returned by `gitlab_milestone.py create` for the milestone. Use
`iid` returned by `gitlab_mr.py create` for subsequent MR updates.

## Open an MR

The caller supplies `PROJECT`, existing `SOURCE` and `TARGET` branches:

```bash
gitlab_mr.py create --project "$PROJECT" \
  --source-branch "$SOURCE" --target-branch "$TARGET" \
  --title "Consumer example" --description-file description.md --json
```

Add `--milestone-id "$MILESTONE_ID"` to attach it during creation. Apply by
repeating the planned invocation with `--apply --confirm-plan DIGEST`, using
the returned digest. The plan reports `description` in `fields` and binds the
file text into `body_sha256` and `plan_digest`, so editing the file after the
plan refuses the apply. The response includes verified MR `id`, `iid` and
`milestone_id`; `verified: true` also means the read-back description equals
the file text, ignoring trailing line breaks. An existing open MR for the same
branches is reused only when its title, and any requested description or
milestone, match; otherwise the command returns `existing_mr_differs_use_update`.

## Update an existing MR's milestone or description

```bash
gitlab_mr.py update --project "$PROJECT" \
  --mr-iid "$MR_IID" --milestone-id "$MILESTONE_ID" --json
gitlab_mr.py update --project "$PROJECT" \
  --mr-iid "$MR_IID" --description-file description.md --json
```

Pass `--milestone-id`, `--description-file`, or both, then confirm the returned
plan with `--apply --confirm-plan DIGEST`. This update changes only the
requested fields, reads the exact MR back, and returns `PASS` only when the
stored milestone and/or description match (ignoring trailing line breaks).

## Related commands

Select `reference.py gitlab_milestone.py` for milestone operations,
`reference.py gitlab_repository.py` for file commits, or
`reference.py gitlab_pipeline.py` for the separately selected pipeline.
