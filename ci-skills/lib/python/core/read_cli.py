"""Adapt native read commands to the shared catalogue and callback executor.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, NoReturn, Optional

from lib.python.core.abstract.callbacks import Callbacks
from lib.python.core.api_read import (
    ApiCheckAction,
    ApiOutput,
    ApiReadAction,
    ApiReadState,
    BindAPI,
    CheckAPI,
    GitProvider,
    PlanAPI,
    PlanAPICheck,
    ReadAPI,
    SelectAPI,
)
from lib.python.core.catalog import SCHEMA_VERSION, describe
from lib.python.core.cli import MachineArgumentParser, add_gitlab_selection_arguments
from lib.python.core.cli_api import APIError
from lib.python.core.endpoints import GITLAB_SELECTORS, GITLAB_TARGET_OPTION
from lib.python.core.executor import WorkflowExecutor
from lib.python.core.json_types import (
    JSONObject,
    JSONValue,
    json_object,
    json_string,
    json_strings,
)
from lib.python.core.logging import add_log_arguments, log_event
from lib.python.core.read_tools import (
    ERROR_INVALID_ARGUMENTS,
    REASON_AUTHENTICATION,
    REASON_AUTHORIZATION,
    REASON_CREDENTIAL_FILE_INVALID,
    REASON_CREDENTIAL_FILE_UNAVAILABLE,
    REASON_INVALID_ARGUMENTS,
    REASON_INVALID_JSON,
    REASON_PROVIDER_404,
    REASON_RESPONSE_TOO_LARGE,
    ReadExit,
    ReadToolError,
    read_failure_message,
)
from lib.python.core.report import render_value
from lib.python.core.runtime import sanitize
from lib.python.core.target import GitLabSelection, TargetError
from lib.python.sys.status import BLOCKED, DRY_RUN, PASS, PLANNED

MISSING_FIELD: Final = "missing"
"""Blocked-record key that lists the required inputs a usage failure lacks."""
RAW_ENDPOINT_SUFFIX: Final = "/raw"


def _is_raw_endpoint(endpoint: object) -> bool:
    """Return True when ``endpoint`` targets a ``/raw`` text path.

    :param endpoint: Provider-relative GET endpoint, or ``None``.
    :returns: Whether the path segment before any query string ends with ``/raw``.
    """
    return isinstance(endpoint, str) and endpoint.partition("?")[0].endswith(
        RAW_ENDPOINT_SUFFIX
    )


def _requested_read_output(requested: Sequence[str]) -> ApiOutput:
    """Determine the machine output mode requested on raw CLI arguments.

    :param requested: Raw CLI argument tokens captured before parsing fails.
    :returns: Selected ``ApiOutput`` representation, defaulting to JSON.
    """
    if "--yaml" in requested:
        return ApiOutput.YAML
    text_flag = f"--output={ApiOutput.TEXT}"
    for index, token in enumerate(requested):
        if token == text_flag:
            return ApiOutput.TEXT
        if (
            token == "--output"
            and index + 1 < len(requested)
            and requested[index + 1] == ApiOutput.TEXT
        ):
            return ApiOutput.TEXT
    return ApiOutput.JSON


def _usage_next_step(program: str) -> str:
    """Return a secret-free usage hint for invalid native read CLI arguments.

    :param program: Executable name shown in the recovery hint.
    :returns: Secret-free usage hint referencing ``--help`` and ``--describe``.
    """
    return f"Run {program} --help or --describe --json to verify required flags."


def _failure_next_step(
    reason: str,
    code: int,
    program: str,
    *,
    endpoint: object = None,
) -> str:
    """Return a secret-free recovery hint for a native read failure.

    :param reason: Stable internal failure classification token.
    :param code: Native exit code selected for the failure.
    :param program: Executable name shown in fallback guidance.
    :param endpoint: Optional provider-relative GET endpoint for raw-text hints.
    :returns: Secret-free next-step hint for the caller.
    """
    if code == ReadExit.USAGE:
        return _usage_next_step(program)
    if (
        code == ReadExit.DATA
        and reason == REASON_INVALID_JSON
        and _is_raw_endpoint(endpoint)
    ):
        return (
            "This /raw endpoint returns plain text, not JSON. "
            "Pass --output text (with optional --lines START:END), "
            "or omit /raw for the JSON envelope "
            "(for example, repository/files/<path>?ref=<ref>)."
        )
    if reason == REASON_PROVIDER_404:
        selectors = "|".join(GITLAB_SELECTORS)
        return (
            "Verify the endpoint path, project ID, and target selection "
            f"({GITLAB_TARGET_OPTION} {selectors} or --host)."
        )
    if reason in {REASON_AUTHENTICATION, REASON_AUTHORIZATION}:
        return (
            "Verify credentials with ci-api check --provider <provider> "
            "or select the right target."
        )
    if reason in {REASON_CREDENTIAL_FILE_UNAVAILABLE, REASON_CREDENTIAL_FILE_INVALID}:
        return "Provide a readable --token-file or fix the configured target.toml."
    if reason == REASON_RESPONSE_TOO_LARGE:
        return "Narrow the endpoint query or select a smaller --field / --lines range."
    return f"Inspect stderr details or run {program} --help."


def _write_structured_failure(
    mode: ApiOutput,
    *,
    kind: str,
    error: str,
    reason: str,
    code: int,
    safe_next_step: str,
    missing: Sequence[str] = (),
) -> None:
    """Emit a structured BLOCKED payload to stdout for JSON/YAML output modes.

    :param mode: Output format selected for the invocation.
    :param kind: Report kind declared by the command catalogue.
    :param error: Public diagnostic message (sanitized before output).
    :param reason: Internal classification token (sanitized before output).
    :param code: Process exit code returned by the command.
    :param safe_next_step: Secret-free recovery hint for the caller.
    :param missing: Catalogue names of absent required inputs; the record
        carries them under ``MISSING_FIELD`` only when at least one is known.
    :returns: None after writing stdout for JSON/YAML modes or returning for text.
    """
    if mode not in (ApiOutput.JSON, ApiOutput.YAML):
        return
    payload: dict[str, JSONValue] = {
        "schema_version": SCHEMA_VERSION,
        "kind": kind,
        "status": BLOCKED,
        "error": sanitize(error, 240),
        "reason": sanitize(reason, 160),
        "exit_code": int(code),
        "safe_next_step": safe_next_step,
    }
    if missing:
        payload[MISSING_FIELD] = list(missing)
    try:
        sys.stdout.write(render_value(payload, mode, compact=True))
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        pass


class ReadArgumentParser(MachineArgumentParser):
    """Preserve native read exit codes without echoing rejected input values."""

    def fail_usage(self, missing: Sequence[str] = ()) -> NoReturn:
        """Report invalid arguments without exposing a supplied credential.

        :param missing: Catalogue names of absent required inputs, if known.
        :raises SystemExit: With the native invalid-argument exit code.
        """  # noqa: DOC502 - argparse.exit raises SystemExit.
        _write_structured_failure(
            _requested_read_output(self.requested),
            kind=self.report_kind or "arguments",
            error=ERROR_INVALID_ARGUMENTS,
            reason=REASON_INVALID_ARGUMENTS,
            code=ReadExit.USAGE,
            safe_next_step=_usage_next_step(self.prog),
            missing=missing,
        )
        self.print_usage(sys.stderr)
        self.exit(ReadExit.USAGE, f"{self.prog}: invalid arguments; see --help\n")

    def error(self, message: str) -> NoReturn:
        """Report invalid arguments without exposing a supplied credential.

        :param message: Argparse diagnostic, intentionally not reproduced.
        :raises SystemExit: With the native invalid-argument exit code.
        """  # noqa: DOC502 - fail_usage exits via argparse.exit.
        self.fail_usage()


def _parser(script: str) -> ReadArgumentParser:
    """Create a read-command parser with catalogue help and shared controls.

    :param script: Command path registered in the command catalogue.
    :returns: Parser accepting discovery, dry-run, and logging options.
    :raises KeyError: If the command path is not registered.
    """  # noqa: DOC502 - Required catalogue metadata is accessed by key.
    contract = describe(script)
    result = ReadArgumentParser(
        prog=Path(script).name,
        report_kind=json_string(contract["report_kind"]),
        help_contract=contract,
    )
    result.add_argument("--describe", action="store_true")
    result.add_argument("--dry-run", action="store_true")
    add_log_arguments(result)
    return result


def build_api_parser() -> ReadArgumentParser:
    """Create the argument parser for authenticated API reads.

    :returns: Unparsed ``ci-api`` parser accepting ``check`` or ``get``,
        provider selection, response transformations, and JSON, YAML, or text
        output. JSON is the default output format.
    :raises KeyError: If the installed API command is missing from the catalogue.
    """  # noqa: DOC502 - Required catalogue metadata is accessed by key.
    result = _parser("bin/ci-api")
    result.add_argument("action", nargs="?", choices=("check", "get"))
    result.add_argument("--provider", choices=tuple(GitProvider))
    result.add_argument("--host")
    add_gitlab_selection_arguments(result)
    result.add_argument("--token-file", type=Path)
    result.add_argument("--endpoint")
    result.add_argument("--field")
    result.add_argument("--decode-base64", action="store_true")
    result.add_argument("--lines")
    result.add_argument("--paginate", action="store_true")
    output = result.add_mutually_exclusive_group()
    output.add_argument(
        "--output",
        type=ApiOutput,
        choices=(ApiOutput.JSON, ApiOutput.TEXT),
        default=ApiOutput.JSON,
    )
    output.add_argument("--json", action="store_true")
    output.add_argument("--yaml", action="store_true")
    return result


def build_binary_parser() -> ReadArgumentParser:
    """Create the argument parser for an exact-commit binary build plan.

    :returns: Unparsed ``ci-binary-build`` parser accepting the BuildConfig
        path, source repository, commit, commit-label key, optional context,
        and JSON or YAML output. Defaults to the ``plan`` action and JSON.
    :raises KeyError: If the installed build command is missing from the catalogue.
    """  # noqa: DOC502 - Required catalogue metadata is accessed by key.
    result = _parser("bin/ci-binary-build")
    result.add_argument("--spec", type=Path)
    result.add_argument("--source-repo", type=Path)
    result.add_argument("--source-commit", default="")
    result.add_argument("--commit-label", default="")
    result.add_argument("--context")
    output = result.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--yaml", action="store_true")
    result.set_defaults(action="plan", live_plan=True)
    return result


def _output(
    args: argparse.Namespace,
    script: str,
    operation: Callable[[], JSONValue],
    mode: ApiOutput,
    details: Optional[Callable[[], Optional[JSONObject]]] = None,
) -> int:
    """Write a command result and translate known failures to native exit codes.

    :param args: Parsed discovery, dry-run, and logging options.
    :param script: Registered command path used for metadata and diagnostics.
    :param operation: Zero-argument callback, skipped for ``--describe``.
    :param mode: Named JSON, YAML, or text output representation.
    :param details: Zero-argument callback returning the details of the stderr
        ``result`` event after success or failure, or ``None`` for no details.
    :returns: Zero on success; 64 for invalid arguments, 65 for invalid data,
        66 for missing input, or 69 for a blocked operation.
    :raises KeyError: If the command path is not registered.
    :raises OSError: If failure diagnostics cannot be written to standard error.
    """  # noqa: DOC502 - Catalogue indexing and final stderr writes can fail.
    contract = describe(script)
    persist = not (args.describe or args.dry_run)
    try:
        value = contract if args.describe else operation()
        rendered = render_value(value, mode, compact=not args.describe)
        if not args.describe:
            status = (
                DRY_RUN
                if args.dry_run
                else (
                    PLANNED if hasattr(args, "live_plan") and args.live_plan else PASS
                )
            )
            log_event(
                args,
                json_string(contract["report_kind"]),
                "result",
                status,
                persist=persist,
                details=details() if details else None,
            )
        sys.stdout.write(rendered)
        return ReadExit.SUCCESS
    except ReadToolError as exc:
        code, reason = exc.code, str(exc)
        diagnostic = reason
    except APIError as exc:
        reason = exc.reason
        code = (
            ReadExit.DATA if reason == REASON_RESPONSE_TOO_LARGE else ReadExit.BLOCKED
        )
        diagnostic = read_failure_message(reason)
    except TargetError as exc:
        reason = str(exc)
        diagnostic = reason
        code = {
            REASON_CREDENTIAL_FILE_UNAVAILABLE: ReadExit.MISSING,
            REASON_CREDENTIAL_FILE_INVALID: ReadExit.DATA,
        }.get(reason, ReadExit.BLOCKED)
    except (ImportError, OSError, RuntimeError) as exc:
        code, reason = ReadExit.BLOCKED, type(exc).__name__
        diagnostic = reason
    except (TypeError, ValueError) as exc:
        code, reason = ReadExit.DATA, type(exc).__name__
        diagnostic = reason
    try:
        log_event(
            args,
            json_string(contract["report_kind"]),
            "result",
            BLOCKED,
            error_class=sanitize(reason, 160),
            persist=persist,
            details=details() if details else None,
        )
    except OSError:
        pass
    program = Path(script).name
    _write_structured_failure(
        mode,
        kind=json_string(contract["report_kind"]),
        error=diagnostic,
        reason=reason,
        code=code,
        safe_next_step=_failure_next_step(
            reason,
            code,
            program,
            endpoint=getattr(args, "endpoint", None),
        ),
    )
    print(f"{program}: {sanitize(diagnostic, 240)}", file=sys.stderr)
    return code


def _api_callbacks(
    args: argparse.Namespace, output: ApiOutput
) -> Callbacks[ApiReadState]:
    """Construct the declared linear workflow for one concrete API operation.

    :param args: Parsed action, provider, target overrides, and response options.
    :param output: Named representation retained by the concrete action.
    :returns: Ordered selection and planning callbacks, or selection, binding,
        and the concrete identity-check or endpoint-read callback.
    :raises ReadToolError: If an identity check includes an endpoint or response
        transforms, a GET omits its endpoint, or no supported operation is selected.
    :raises ValueError: If called with a provider outside the parser's choices.
    """  # noqa: DOC503 - GitProvider rejects unsupported caller-supplied values.
    provider = GitProvider(args.provider)
    if args.action == "check":
        if (
            args.endpoint is not None
            or args.field is not None
            or args.lines is not None
            or args.decode_base64
            or args.paginate
        ):
            raise ReadToolError(
                "check does not accept response transforms", ReadExit.USAGE
            )
        check = ApiCheckAction(
            provider,
            args.host,
            args.token_file,
            output,
            gitlab_selection=GitLabSelection.from_args(args),
        )
        return Callbacks(
            (SelectAPI(check), PlanAPICheck(check))
            if args.dry_run
            else (SelectAPI(check), BindAPI(check), CheckAPI(check))
        )
    if args.action != "get" or args.endpoint is None:
        raise ReadToolError("a relative GET endpoint is required", ReadExit.USAGE)
    read = ApiReadAction(
        provider=provider,
        gitlab_selection=GitLabSelection.from_args(args),
        endpoint=args.endpoint,
        host=args.host,
        token_file=args.token_file,
        field=args.field,
        decode_base64=args.decode_base64,
        lines=args.lines,
        paginate=args.paginate,
        output=output,
    )
    return Callbacks(
        (SelectAPI(read), PlanAPI(read))
        if args.dry_run
        else (SelectAPI(read), BindAPI(read), ReadAPI(read))
    )


def _missing_api_inputs(args: argparse.Namespace) -> list[str]:
    """Name the verb and the catalogue-required options an API call lacks.

    :param args: Parsed ``ci-api`` arguments.
    :returns: The verb choice in usage form when no verb was given, then the
        required options of the selected verb, or of the command without one,
        that the arguments leave empty.
    """
    contract = describe("bin/ci-api")
    verbs = json_object(contract["subcommands"])
    verb = json_object(verbs.get(args.action, {}))
    required = json_strings(
        verb.get("required_options", contract.get("required_options", []))
    )
    missing = [] if args.action else ["{" + ",".join(verbs) + "}"]
    for option in required:
        if not getattr(args, option.removeprefix("--").replace("-", "_"), None):
            missing.append(option)
    return missing


def api_main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the bounded read callback or emit its discovery/request plan.

    :param argv: Argument sequence; ``None`` reads process arguments.
    :returns: Zero after writing the selected response, discovery metadata,
        or request plan; otherwise the read-command failure exit code.
    :raises SystemExit: With zero for help or 64 for invalid CLI arguments.
    :raises KeyError: If required API catalogue metadata is absent.
    :raises OSError: If a final failure diagnostic cannot be written to stderr.
    """  # noqa: DOC502 - Argument parsing and final output can exit or fail.
    parser = build_api_parser()
    args = parser.parse_args(None if argv is None else list(argv))
    mode = ApiOutput.YAML if args.yaml else args.output
    action_mode = mode
    if not args.describe and (not args.action or not args.provider):
        parser.fail_usage(_missing_api_inputs(args))
    context = ApiReadState.from_args(args)

    def operation() -> JSONValue:
        """Execute the parsed read action or describe its request.

        :returns: Selected provider value or a nonexecuted request plan.
        :raises ReadToolError: If the action or returned data is invalid.
        :raises TargetError: If configuration or credential resolution fails.
        :raises APIError: If the provider request fails.
        :raises OSError: If a native provider command cannot be started.
        """  # noqa: DOC502 - Ordered callbacks propagate input, provider, and I/O errors.
        WorkflowExecutor(context, _api_callbacks(args, action_mode)).run()
        return context.payload

    if args.describe or args.dry_run:
        mode = ApiOutput.YAML if args.yaml else ApiOutput.JSON
    return _output(args, "bin/ci-api", operation, mode, context.log_details)


def binary_main(argv: Optional[Sequence[str]] = None) -> int:
    """Validate the supplied manifest and Git identity through one callback.

    :param argv: Argument sequence; ``None`` reads process arguments.
    :returns: Zero after writing a fingerprinted build plan or discovery
        metadata; otherwise the read-command failure exit code.
    :raises SystemExit: With zero for help or 64 for invalid CLI arguments.
    :raises KeyError: If required binary-build catalogue metadata is absent.
    :raises OSError: If a final failure diagnostic cannot be written to stderr.
    """  # noqa: DOC502 - Argument parsing and final output can exit or fail.
    parser = build_binary_parser()
    args = parser.parse_args(None if argv is None else list(argv))
    if not args.describe and not all(
        (args.spec, args.source_repo, args.source_commit, args.commit_label)
    ):
        parser.fail_usage()

    def operation() -> JSONValue:
        """Validate the parsed build inputs and serialize the plan result.

        :returns: Mapping containing mode, fingerprint, and validated plan.
        :raises ImportError: If the YAML dependency is unavailable.
        :raises ReadToolError: If the manifest or source identity is invalid.
        :raises OSError: If a native Git command cannot be started.
        """  # noqa: DOC502 - Ordered callbacks propagate input, provider, and I/O errors.
        from lib.python.core.binary_build import (
            BinaryBuildAction,
            BinaryBuildState,
            PlanBinaryBuild,
        )

        callback = PlanBinaryBuild(
            action=BinaryBuildAction(
                spec=args.spec,
                source_repo=args.source_repo,
                source_commit=args.source_commit,
                commit_label=args.commit_label,
                context=args.context,
            )
        )
        context = BinaryBuildState.from_args(args)
        WorkflowExecutor(context, Callbacks((callback,))).run()
        return context.build_plan.document()

    return _output(
        args,
        "bin/ci-binary-build",
        operation,
        ApiOutput.YAML if args.yaml else ApiOutput.JSON,
    )
