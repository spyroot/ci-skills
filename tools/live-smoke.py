#!/usr/bin/env python3
"""Run one deterministic live smoke fixture lifecycle across GitHub and GitLab.

The behavior lives in ``tools/skillkit/live_smoke.py``; this wrapper only binds
arguments, resolves the GitLab base URL from the selected target file, enforces
plan-before-mutate confirmation, guards against ``SIGINT``/``SIGTERM``, and maps
failures to exit codes. Nothing mutates unless ``apply`` or ``cleanup`` runs
with an exact ``--confirm-plan`` SHA-256 digest.

Why these CLI safeguards exist and what problems they solve:

- **Plan-before-mutate confirmation (``--plan`` + ``--confirm-plan``):**
  Separating read-only preview from confirmed mutation prevents accidental
  repository/project creation or deletion under mismatched flags or targets.
- **Offline cleanup planning fallback:** ``cleanup --plan`` can verify local
  ledger invariants and compute the exact ``plan_digest`` offline even when
  ambient tokens are absent, while still failing closed if explicit token
  files are invalid.
- **Structured signal recovery (``interrupt_guard``):** Translating ``SIGINT``
  and ``SIGTERM`` into structured ``BLOCKED`` JSON containing the latest
  persisted ledger gives operators immediate ``--reconcile`` state instead of
  a silent termination or raw traceback.

    tools/live-smoke.py plan --phase ci14 --case mirror
    tools/live-smoke.py apply --phase ci14 --case mirror --run-id r20261122a --plan
    tools/live-smoke.py apply --phase ci14 --case mirror --run-id r20261122a \\
        --apply --confirm-plan <plan_digest> \\
        --github-token-file ~/.ci-skills/github.com.token.env
    tools/live-smoke.py cleanup --run-id r20261122a --plan
    tools/live-smoke.py cleanup --run-id r20261122a --apply --confirm-plan <plan_digest>
    tools/live-smoke.py cleanup --run-id r20261122a --apply --repeat --confirm-plan <plan_digest>

``plan`` needs no credentials and creates nothing; it prints the deterministic
names both providers would use. ``apply`` creates the GitHub repository and the
GitLab project, refuses when either name is already present, and writes a ledger
under ``--state-dir``. ``cleanup`` re-reads each object, requires the recorded
native ID, deletes, verifies absence by path and by ID, and repeats the absence
read-back; ``--reconcile`` finishes a cleanup a previous run left partial.
Both fixture systems share the name ``smoke-<phase>-<case>-<run_id>`` and the
GitLab project additionally lives under the ``--group`` namespace, which is
created when absent and never deleted.

Credentials: an explicit ``--github-token-file``/``--gitlab-token-file`` wins,
then the environment (``GH_TOKEN``/``GITHUB_TOKEN``, ``GITLAB_TOKEN``), then the
filed defaults ``~/.ci-skills/github.com.token.env`` and
``~/.ci-skills/gitlab.dcloud.run.token.env``. Token values are never printed.
The GitHub token needs Administration and Contents access for the smoke owner;
the GitLab token needs project creation under the smoke group. The GitLab base
URL comes from ``[gitlab] url`` in ``--target-file`` (default
``~/.ci-skills/target.toml``) unless ``--gitlab-url`` overrides it.

``main`` prints the plan, the ledger or the cleanup evidence and returns 0, or
prints the stable failure reason and returns 2.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import os
import runpy
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final, Optional

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
runpy.run_path(str(TOOLS.parent / "ci-skills" / "bin" / "_bootstrap.py"))

from lib.python.core.target import TargetError, load_gitlab_target
from skillkit.cli_help import HelpSpec, OrderedHelpArgumentParser
from skillkit.live_smoke import (
    DEFAULT_GITHUB_OWNER,
    DEFAULT_GITHUB_TOKEN_FILE,
    DEFAULT_GITLAB_GROUP,
    GITHUB_API_HOST,
    GITHUB_SYSTEM,
    GITHUB_TOKEN_VARIABLES,
    GITLAB_SYSTEM,
    GITLAB_TOKEN_VARIABLES,
    REASON_APPLY_REQUIRED,
    REASON_CONFIRM_PLAN_REQUIRED,
    REASON_CONFLICTING_MODE_FLAGS,
    REASON_INTERRUPTED,
    REASON_RUN_ID_REQUIRED,
    STATUS_BLOCKED,
    GitHubSmoke,
    GitLabSmoke,
    LiveSmoke,
    RestClient,
    SmokeError,
    SmokeInterrupted,
    SmokeLedger,
    classify_github_token,
    interrupt_guard,
    resolve_token,
)

DEFAULT_TARGET_FILE: Final = Path("~/.ci-skills/target.toml").expanduser()
DEFAULT_STATE_DIR: Final = Path(".internal/scratch/live-smoke")
USER_AGENT: Final = "ci-skills-live-smoke"
GITHUB_API_VERSION: Final = "2022-11-28"
GLOBAL_OPTIONS_NOTE: Final = (
    "Global options (--owner, --group, --state-dir, --github-token-file, "
    "--gitlab-token-file, --target-file, --gitlab-url) precede the subcommand."
)
TOP_HELP_SPEC: Final = HelpSpec(
    summary="Run one deterministic live smoke fixture lifecycle across GitHub and GitLab.",
    description=(
        "Enforces read-only planning (--plan) before explicit mutation "
        "(--apply --confirm-plan DIGEST) across GitHub and GitLab smoke "
        "fixtures, persists same-run ownership ledgers, and handles "
        "SIGINT/SIGTERM with structured BLOCKED JSON."
    ),
    examples=(
        (
            "Preview deterministic fixture names and plan_digest offline",
            "live-smoke.py plan --phase ci14 --case mirror --run-id r1",
        ),
        (
            "Preview apply plan without mutating either provider",
            "live-smoke.py apply --phase ci14 --case mirror --run-id r1 --plan",
        ),
        (
            "Create fixtures after confirming the previewed digest",
            "live-smoke.py apply --phase ci14 --case mirror --run-id r1 "
            "--apply --confirm-plan <digest>",
        ),
        (
            "Re-verify closed fixture absence with zero DELETE calls",
            "live-smoke.py cleanup --run-id r1 --apply --repeat --confirm-plan <digest>",
        ),
    ),
    output_modes=(
        (
            "json",
            "Pretty-printed JSON plan, ledger, cleanup evidence, or BLOCKED record on stdout",
        ),
    ),
    exit_codes=(
        (0, "Plan, apply, or cleanup completed successfully"),
        (2, "Missing --apply, confirmation mismatch, provider failure, or signal interrupt"),
    ),
)
PLAN_HELP_SPEC: Final = HelpSpec(
    summary="Print the deterministic fixture plan without contacting providers.",
    description=f"Computes deterministic GitHub and GitLab fixture names and plan_digest offline. {GLOBAL_OPTIONS_NOTE}",
    examples=(
        (
            "Compute deterministic plan_digest without a run ID",
            "live-smoke.py plan --phase ci14 --case mirror",
        ),
        (
            "Compute plan_digest bound to an explicit run ID",
            "live-smoke.py plan --phase ci14 --case mirror --run-id r1",
        ),
    ),
    output_modes=(
        ("json", "Pretty-printed JSON plan containing plan_digest on stdout"),
    ),
    exit_codes=(
        (0, "Plan generated successfully"),
        (2, "Invalid fixture segment or name length"),
    ),
)
APPLY_HELP_SPEC: Final = HelpSpec(
    summary="Preview or create the smoke fixture set on GitHub and GitLab.",
    description=(
        "Requires --plan for read-only preview or both --apply and "
        f"--confirm-plan DIGEST to create fixtures. {GLOBAL_OPTIONS_NOTE}"
    ),
    examples=(
        (
            "Preview the apply plan without mutating providers",
            "live-smoke.py apply --phase ci14 --case mirror --run-id r1 --plan",
        ),
        (
            "Create both fixtures using the previewed plan_digest",
            "live-smoke.py apply --phase ci14 --case mirror --run-id r1 "
            "--apply --confirm-plan <digest>",
        ),
    ),
    output_modes=(
        ("json", "Pretty-printed JSON plan, open ledger, or BLOCKED record on stdout"),
    ),
    exit_codes=(
        (0, "Plan printed or fixtures created and recorded in ledger"),
        (2, "Missing --apply/--confirm-plan, confirmation mismatch, or provider failure"),
    ),
)
CLEANUP_HELP_SPEC: Final = HelpSpec(
    summary="Preview or execute same-run smoke fixture deletion and absence proof.",
    description=(
        "Requires --plan for read-only cleanup planning or both --apply and "
        "--confirm-plan DIGEST to delete recorded native IDs and prove absence. "
        f"{GLOBAL_OPTIONS_NOTE}"
    ),
    examples=(
        (
            "Preview cleanup plan bound to the saved ledger",
            "live-smoke.py cleanup --run-id r1 --plan",
        ),
        (
            "Delete confirmed fixtures and prove absence",
            "live-smoke.py cleanup --run-id r1 --apply --confirm-plan <digest>",
        ),
        (
            "Re-verify closed ledger absence as NO_OP without DELETE calls",
            "live-smoke.py cleanup --run-id r1 --apply --repeat --confirm-plan <digest>",
        ),
    ),
    output_modes=(
        ("json", "Pretty-printed JSON cleanup plan, closed ledger, or BLOCKED record on stdout"),
    ),
    exit_codes=(
        (0, "Cleanup plan printed or fixture absence verified"),
        (2, "Missing --apply/--confirm-plan, identity mismatch, or absence failure"),
    ),
)


def build_parser() -> OrderedHelpArgumentParser:
    """Build the argument parser shared by every entry point.

    Exposes explicit ``--plan``, ``--apply``, ``--confirm-plan``, and
    ``--repeat`` controls so mutating workflows enforce preview-before-apply
    confirmation and idempotent repeat absence checks.

    :returns: Parser with the plan, apply and cleanup subcommands.
    """
    parser = OrderedHelpArgumentParser(
        description=TOP_HELP_SPEC.summary,
        help_spec=TOP_HELP_SPEC,
    )
    parser.add_argument(
        "--owner",
        default=DEFAULT_GITHUB_OWNER,
        help=f"GitHub owner for fixtures (default {DEFAULT_GITHUB_OWNER}).",
    )
    parser.add_argument(
        "--group",
        default=DEFAULT_GITLAB_GROUP,
        help=f"GitLab group path for fixtures (default {DEFAULT_GITLAB_GROUP}).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help=f"Ledger directory (default {DEFAULT_STATE_DIR}).",
    )
    parser.add_argument(
        "--github-token-file",
        type=Path,
        default=None,
        help="Fine-grained PAT file; overrides environment and filed defaults.",
    )
    parser.add_argument(
        "--gitlab-token-file",
        type=Path,
        default=None,
        help="GitLab token file; overrides the selected target credential and environment.",
    )
    parser.add_argument(
        "--target-file",
        type=Path,
        default=DEFAULT_TARGET_FILE,
        help=f"Target file selecting the GitLab route and credential (default {DEFAULT_TARGET_FILE}).",
    )
    parser.add_argument(
        "--gitlab-url",
        default=None,
        help="GitLab base URL overriding the target; requires an explicit or environment token.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_fixture_arguments(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--phase", required=True, help="Phase bucket, e.g. ci14."
        )
        subparser.add_argument("--case", required=True, help="Smoke case, e.g. mirror.")
        subparser.add_argument(
            "--run-id",
            default="",
            help="Run identifier; required for apply, optional for plan.",
        )

    plan_parser = subparsers.add_parser(
        "plan",
        help="Print the fixture plan.",
        help_spec=PLAN_HELP_SPEC,
    )
    add_fixture_arguments(plan_parser)

    apply_parser = subparsers.add_parser(
        "apply",
        help="Create the fixture set.",
        help_spec=APPLY_HELP_SPEC,
    )
    add_fixture_arguments(apply_parser)
    apply_parser.add_argument(
        "--plan",
        action="store_true",
        help="Print the apply plan without mutating either provider.",
    )
    apply_parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute the confirmed apply plan.",
    )
    apply_parser.add_argument(
        "--confirm-plan",
        metavar="DIGEST",
        default=None,
        help="Exact plan_digest from --plan required before mutating.",
    )

    cleanup_parser = subparsers.add_parser(
        "cleanup",
        help="Delete the fixture set.",
        help_spec=CLEANUP_HELP_SPEC,
    )
    cleanup_parser.add_argument("--run-id", required=True, help="Run to close.")
    cleanup_parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Tolerate fixtures already absent instead of aborting.",
    )
    cleanup_parser.add_argument(
        "--plan",
        action="store_true",
        help="Print the cleanup plan bound to the ledger without mutating.",
    )
    cleanup_parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute the confirmed cleanup plan.",
    )
    cleanup_parser.add_argument(
        "--confirm-plan",
        metavar="DIGEST",
        default=None,
        help="Exact plan_digest from cleanup --plan required before deleting.",
    )
    cleanup_parser.add_argument(
        "--repeat",
        action="store_true",
        help="Re-verify absence as NO_OP on an already-closed ledger.",
    )
    return parser


def resolve_gitlab_url_for_plan(arguments: argparse.Namespace) -> str:
    """Resolve the GitLab URL for read-only planning without reading tokens.

    Decoupling URL resolution from credential loading lets ``plan`` and offline
    ``cleanup --plan`` validate local naming and ledger invariants without
    requiring live API secrets.

    :param arguments: Parsed command-line options.
    :returns: Configured GitLab base URL or an explicit unbound placeholder.
    :raises SmokeError: If an existing target file is invalid.
    """
    if arguments.gitlab_url:
        return arguments.gitlab_url.rstrip("/")
    target_path = arguments.target_file.expanduser()
    if target_path.is_file():
        try:
            return load_gitlab_target(target_path).gitlab.url
        except TargetError as exc:
            raise SmokeError(
                "gitlab_target_invalid", str(arguments.target_file)
            ) from exc
    return "https://unbound.invalid"


def resolve_gitlab_binding(arguments: argparse.Namespace) -> tuple[str, Optional[Path]]:
    """Select the GitLab server and its credential source together.

    :param arguments: Parsed GitLab target and credential options.
    :returns: GitLab base URL and selected token file, if any.
    :raises SmokeError: The configured GitLab route cannot be loaded.
    """
    if arguments.gitlab_url:
        return arguments.gitlab_url.rstrip("/"), arguments.gitlab_token_file
    try:
        target = load_gitlab_target(arguments.target_file)
    except TargetError as exc:
        raise SmokeError("gitlab_target_invalid", str(arguments.target_file)) from exc
    return target.gitlab.url, arguments.gitlab_token_file or target.gitlab.token_file


def build_smoke(arguments: argparse.Namespace) -> LiveSmoke:
    """Bind both provider lifecycles from the resolved arguments.

    :param arguments: Parsed command line.
    :returns: Configured smoke session; credentials stay inside it.
    :raises SmokeError: If a credential or the GitLab URL cannot be resolved.
    """  # noqa: DOC502 - resolve_token and resolve_gitlab_binding raise SmokeError.
    github_token, github_source = resolve_token(
        arguments.github_token_file,
        GITHUB_TOKEN_VARIABLES,
        DEFAULT_GITHUB_TOKEN_FILE,
        os.environ,
        GITHUB_SYSTEM,
    )
    gitlab_url, gitlab_token_file = resolve_gitlab_binding(arguments)
    gitlab_token, _ = resolve_token(
        gitlab_token_file,
        GITLAB_TOKEN_VARIABLES,
        None,
        os.environ,
        GITLAB_SYSTEM,
    )
    github_client = RestClient(
        f"https://{GITHUB_API_HOST}",
        {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {github_token}",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        },
    )
    gitlab_client = RestClient(
        gitlab_url,
        {"PRIVATE-TOKEN": gitlab_token, "User-Agent": USER_AGENT},
    )
    github = GitHubSmoke(
        github_client,
        arguments.owner,
        credential_source=github_source,
        token_kind=classify_github_token(github_token),
    )
    gitlab = GitLabSmoke(gitlab_client)
    return LiveSmoke(github, gitlab, arguments.owner, arguments.group)


def emit(document: object) -> None:
    """Print one JSON document followed by a newline.

    :param document: JSON-serializable value to print.
    """
    print(json.dumps(document, indent=2, sort_keys=True))


def _offline_smoke(arguments: argparse.Namespace) -> LiveSmoke:
    """Construct a token-free smoke session for offline planning.

    Uses an explicit ``https://invalid`` GitHub base URL and token-free GitLab
    URL resolution so pure ``plan`` and offline ``cleanup --plan`` never read
    or depend on live credentials.

    :param arguments: Parsed command-line arguments.
    :returns: Credential-free :class:`LiveSmoke` session for offline planning.
    """
    return LiveSmoke(
        GitHubSmoke(RestClient("https://invalid", {}), arguments.owner),
        GitLabSmoke(RestClient(resolve_gitlab_url_for_plan(arguments), {})),
        arguments.owner,
        arguments.group,
    )


def _read_persisted_ledger(arguments: argparse.Namespace) -> Optional[object]:
    """Read the persisted ledger if present, returning None on absence or error.

    Used during ``SIGINT``/``SIGTERM`` recovery so the emitted ``BLOCKED`` JSON
    includes the latest flushed ``pending_create`` and ``objects`` state for
    immediate operator reconciliation.

    :param arguments: Parsed command-line arguments carrying ``state_dir`` and ``run_id``.
    :returns: Serialized ledger JSON mapping if readable, else ``None``.
    """
    run_id = getattr(arguments, "run_id", "")
    if not isinstance(run_id, str) or not run_id:
        return None
    try:
        state_dir = arguments.state_dir.expanduser().resolve()
        return SmokeLedger.read(state_dir, run_id).to_json()
    except (SmokeError, OSError):
        return None


def _reject_plan_flag_conflicts(arguments: argparse.Namespace) -> None:
    """Reject combining read-only ``--plan`` with mutation flags.

    Prevents ambiguous invocations where an operator passes ``--plan`` alongside
    ``--apply`` or ``--confirm-plan`` expecting dry-run semantics.

    :param arguments: Parsed subcommand arguments.
    :raises SmokeError: If ``--plan`` is combined with ``--apply`` or ``--confirm-plan``.
    """
    if arguments.apply or arguments.confirm_plan:
        raise SmokeError(
            REASON_CONFLICTING_MODE_FLAGS,
            "--plan cannot be combined with --apply or --confirm-plan",
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the requested lifecycle step with plan confirmation and signal guards.

    Enforces preview/confirm separation for ``apply`` and ``cleanup``, supports
    offline fallback on ``cleanup --plan`` when ambient tokens are absent (while
    failing closed if explicit token files are unreadable), and handles
    ``SIGINT``/``SIGTERM`` by emitting structured ``BLOCKED`` JSON containing
    the latest persisted ledger.

    :param argv: Argument vector; ``None`` uses ``sys.argv``.
    :returns: 0 on success, 2 on ``SmokeError`` or ``SIGINT``/``SIGTERM`` interruption.
    """  # noqa: DOC501, DOC503 - SmokeError is raised and caught inside main to return exit code 2.
    arguments = build_parser().parse_args(argv)
    with interrupt_guard():
        try:
            if arguments.command == "plan":
                emit(
                    _offline_smoke(arguments).plan(
                        arguments.phase, arguments.case, arguments.run_id
                    )
                )
                return 0
            if arguments.command == "apply":
                if arguments.plan:
                    _reject_plan_flag_conflicts(arguments)
                    emit(
                        _offline_smoke(arguments).plan(
                            arguments.phase, arguments.case, arguments.run_id
                        )
                    )
                    return 0
                if not arguments.apply:
                    raise SmokeError(
                        REASON_APPLY_REQUIRED,
                        "apply requires --apply with --confirm-plan",
                    )
                if not arguments.run_id:
                    raise SmokeError(REASON_RUN_ID_REQUIRED, "apply needs --run-id")
                if not arguments.confirm_plan:
                    raise SmokeError(
                        REASON_CONFIRM_PLAN_REQUIRED, "apply requires --confirm-plan"
                    )
                smoke = build_smoke(arguments)
                ledger = smoke.apply(
                    arguments.phase,
                    arguments.case,
                    arguments.run_id,
                    arguments.state_dir,
                    confirm_plan=arguments.confirm_plan,
                )
                emit(ledger.to_json())
                return 0
            if arguments.plan:
                _reject_plan_flag_conflicts(arguments)
                observe = True
                try:
                    smoke = build_smoke(arguments)
                except SmokeError as exc:
                    if exc.reason not in (
                        f"{GITHUB_SYSTEM}_token_unresolved",
                        f"{GITLAB_SYSTEM}_token_unresolved",
                    ) or (
                        arguments.github_token_file is not None
                        or arguments.gitlab_token_file is not None
                    ):
                        raise
                    smoke = _offline_smoke(arguments)
                    observe = False
                emit(
                    smoke.cleanup_plan(
                        arguments.state_dir,
                        arguments.run_id,
                        reconcile=arguments.reconcile,
                        repeat_noop=arguments.repeat,
                        observe=observe,
                    )
                )
                return 0
            if not arguments.apply:
                raise SmokeError(
                    REASON_APPLY_REQUIRED,
                    "cleanup requires --apply with --confirm-plan",
                )
            if not arguments.confirm_plan:
                raise SmokeError(
                    REASON_CONFIRM_PLAN_REQUIRED, "cleanup requires --confirm-plan"
                )
            smoke = build_smoke(arguments)
            ledger = smoke.cleanup(
                arguments.state_dir,
                arguments.run_id,
                reconcile=arguments.reconcile,
                confirm_plan=arguments.confirm_plan,
                repeat_noop=arguments.repeat,
            )
            emit(ledger.to_json())
            return 0
        except KeyboardInterrupt as exc:
            signal_name = (
                exc.signal_name if isinstance(exc, SmokeInterrupted) else "SIGINT"
            )
            run_id = getattr(arguments, "run_id", "") or None
            emit(
                {
                    "status": STATUS_BLOCKED,
                    "reason": REASON_INTERRUPTED,
                    "signal": signal_name,
                    "run_id": run_id,
                    "ledger": _read_persisted_ledger(arguments),
                }
            )
            print(f"{REASON_INTERRUPTED}: {signal_name}", file=sys.stderr)
            return 2
        except SmokeError as exc:
            emit(
                {
                    "status": STATUS_BLOCKED,
                    "reason": exc.reason,
                    "detail": exc.detail,
                    "command": arguments.command,
                    "run_id": getattr(arguments, "run_id", "") or None,
                }
            )
            print(
                f"{exc.reason}: {exc.detail}" if exc.detail else exc.reason,
                file=sys.stderr,
            )
            return 2


if __name__ == "__main__":
    sys.exit(main())
