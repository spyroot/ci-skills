"""Shared status token and CLI exit-code tests.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from conftest import import_script_module

if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject, JSONValue
    from lib.python.core.target import Target


def test_status_tokens_have_single_exit_mapping() -> None:
    """Only PASS and DRY_RUN are successful CLI outcomes.
    :returns: None; assertions in the body validate the regression.
    """
    status = import_script_module("lib.python.sys.status")

    assert status.exit_code(status.PASS) == 0
    assert status.exit_code(status.DRY_RUN) == 0
    assert status.exit_code(status.PARTIAL) == 2
    assert status.exit_code(status.BLOCKED) == 2
    assert status.exit_code(status.UNKNOWN) == 2


@pytest.mark.parametrize(
    ("collector_status", "expected_exit"),
    (("PASS", 0), ("PARTIAL", 2), ("BLOCKED", 2)),
)
def test_cli_execute_uses_shared_exit_mapping(
    monkeypatch: pytest.MonkeyPatch,
    target_file: Path,
    collector_status: str,
    expected_exit: int,
) -> None:
    """Require collector PASS, PARTIAL, and BLOCKED to map to shared exits.

    :param monkeypatch: Fixture replacing provider access, binding, and rendering.
    :param target_file: Nonsecret target selected for the adapter.
    :param collector_status: Parametrized collector status returned by the fake.
    :param expected_exit: Required process status for that collector status.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.cli")
    status = import_script_module("lib.python.sys.status")
    args = argparse.Namespace(
        target=str(target_file),
        json=True,
        yaml=False,
        dry_run=False,
        output_dir=None,
        publication=False,
    )

    monkeypatch.setattr(
        cli,
        "check_access",
        lambda _target, publication=False, cilium=False: {"status": status.PASS},
    )
    monkeypatch.setattr(cli, "bind_sources", lambda target, revision=None: target)
    monkeypatch.setattr(cli, "emit", lambda data, _mode, _output_dir: json.dumps(data))

    def collect(_target: Target, _args: JSONValue) -> JSONObject:
        """Return the selected status through a fake collector report.

        :param _target: Bound target unused by this fake.
        :param _args: Parsed options unused by this fake.
        :returns: Minimal report with the parametrized collector status.
        """
        return {"kind": "unit", "status": collector_status, "records": [], "errors": []}

    assert cli.execute(args, collect) == expected_exit


def test_cli_execute_maps_dry_run_to_success(
    monkeypatch: pytest.MonkeyPatch, target_file: Path
) -> None:
    """Require a DRY_RUN access report to exit zero without live probes.

    :param monkeypatch: Fixture replacing dry-run access and output rendering.
    :param target_file: Nonsecret target selected for the adapter.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.cli")
    status = import_script_module("lib.python.sys.status")
    args = argparse.Namespace(
        target=str(target_file),
        json=True,
        yaml=False,
        dry_run=True,
        output_dir=None,
        publication=True,
    )

    monkeypatch.setattr(
        cli,
        "dry_run_access",
        lambda _target, publication=False, cilium=False: {
            "kind": "access_check",
            "status": status.DRY_RUN,
            "publication": publication,
        },
    )
    monkeypatch.setattr(cli, "emit", lambda data, _mode, _output_dir: json.dumps(data))

    assert cli.execute_access(args) == 0


def test_resolve_target_delegates_to_project_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Delegate target resolution directly to the shared project-binding helper.

    :param monkeypatch: Fixture replacing the underlying target-file resolver.
    :param tmp_path: Scratch directory supplying a synthetic target path.
    :returns: None; assertions verify exact argument forwarding and result.
    """
    cli = import_script_module("lib.python.core.cli")
    seen: list[str | None] = []
    expected_path = tmp_path / "target.toml"

    def fake_resolve(explicit: str | None) -> tuple[Path, str]:
        seen.append(explicit)
        return expected_path, f"src:{explicit}"

    monkeypatch.setattr(cli, "resolve_target_file", fake_resolve)

    assert cli.resolve_target(str(expected_path)) == (
        expected_path,
        f"src:{expected_path}",
    )
    assert cli.resolve_target(None) == (expected_path, "src:None")
    assert seen == [str(expected_path), None]


def test_output_mode_precedence_and_tty_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce JSON, YAML, human, TTY, and non-TTY fallback precedence.

    :param monkeypatch: Fixture controlling ``sys.stdout`` terminal behavior.
    :returns: None; assertions verify every output-mode branch.
    """
    cli = import_script_module("lib.python.core.cli")

    assert cli.output_mode(argparse.Namespace(json=True, yaml=True, human=True)) == (
        "json"
    )
    assert cli.output_mode(argparse.Namespace(json=False, yaml=True, human=True)) == (
        "yaml"
    )
    assert cli.output_mode(argparse.Namespace(json=False, yaml=False, human=True)) == (
        "human"
    )

    class _TtyStdout:
        def __init__(self, interactive: bool) -> None:
            self._interactive = interactive

        def isatty(self) -> bool:
            return self._interactive

    class _ValueErrorStdout:
        def isatty(self) -> bool:
            raise ValueError("closed stream")

    monkeypatch.setattr(sys, "stdout", _TtyStdout(True))
    assert cli.output_mode(argparse.Namespace(json=False, yaml=False)) == "human"

    monkeypatch.setattr(sys, "stdout", _TtyStdout(False))
    assert cli.output_mode(argparse.Namespace(json=False, yaml=False)) == "json"

    monkeypatch.setattr(sys, "stdout", object())
    assert cli.output_mode(argparse.Namespace(json=False, yaml=False, human=False)) == (
        "json"
    )

    monkeypatch.setattr(sys, "stdout", _ValueErrorStdout())
    assert cli.output_mode(argparse.Namespace(json=False, yaml=False, human=False)) == (
        "json"
    )


def test_machine_argument_parser_init_defaults_and_explicit_fields() -> None:
    """Verify default and explicit configuration on MachineArgumentParser.

    :returns: None; assertions verify parser defaults, attributes, and no-abbrev.
    """
    cli = import_script_module("lib.python.core.cli")
    help_mod = import_script_module("lib.python.core.help")

    default_parser = cli.MachineArgumentParser()
    assert default_parser.description is None
    assert default_parser.epilog is None
    assert default_parser.report_kind is None
    assert default_parser.help_contract is None
    assert default_parser.requested == ()
    assert default_parser.allow_abbrev is False
    assert default_parser.formatter_class is help_mod.CommandHelpFormatter

    default_parser.add_argument("--foobar", action="store_true")
    with pytest.raises(SystemExit) as exc_info:
        default_parser.parse_args(["--foo"])
    assert exc_info.value.code == 2

    contract: JSONObject = {"command": "unit.py", "purpose": "Unit purpose"}
    explicit_parser = cli.MachineArgumentParser(
        prog="unit.py",
        description="Unit description",
        epilog="Unit epilog",
        report_kind="unit_report",
        help_contract=contract,
    )
    assert explicit_parser.prog == "unit.py"
    assert explicit_parser.description == "Unit description"
    assert explicit_parser.epilog == "Unit epilog"
    assert explicit_parser.report_kind == "unit_report"
    assert explicit_parser.help_contract == contract
    assert explicit_parser.requested == ()
    assert explicit_parser.allow_abbrev is False
    assert explicit_parser.formatter_class is help_mod.CommandHelpFormatter


def test_machine_argument_parser_standalone_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep runtime discovery separate from command arguments.

    :param capsys: Capture the diagnostic for a mixed version request.
    """
    cli = import_script_module("lib.python.core.cli")
    catalog = import_script_module("lib.python.core.catalog")
    parser = cli.MachineArgumentParser(prog="unit.py")

    assert "version" not in vars(parser.parse_args([]))
    assert "[--version]" in parser.format_usage()
    help_text = " ".join(parser.format_help().split())
    assert catalog.UNIVERSAL_OPTIONS["--version"] in help_text

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--version", "--help"])
    assert exc_info.value.code == 2
    assert "use --version alone or followed by --json" in capsys.readouterr().err


def test_machine_argument_parser_format_help_fallback_and_contracts() -> None:
    """Cover argparse fallback, catalog lookup, explicit contracts, and verb help.

    :returns: None; assertions verify human and compact JSON help rendering.
    """
    cli = import_script_module("lib.python.core.cli")
    catalog = import_script_module("lib.python.core.catalog")
    help_mod = import_script_module("lib.python.core.help")
    report = import_script_module("lib.python.core.report")
    gitlab_mr = import_script_module("gitlab_mr")

    plain = cli.MachineArgumentParser(
        prog="unknown_cmd.py",
        description="Plain description",
        epilog="Plain epilog",
    )
    plain_help = plain.format_help()
    assert "usage: unknown_cmd.py" in plain_help
    assert "Plain description" in plain_help
    assert "Plain epilog" in plain_help

    discovered = cli.MachineArgumentParser(prog="/opt/tools/access_check.py")
    assert discovered.format_help() == help_mod.CommandHelp(
        catalog.describe("access_check.py")
    ).render(discovered)

    custom_contract: JSONObject = {
        **catalog.describe("storage_report.py"),
        "purpose": "Custom purpose text",
    }
    explicit = cli.MachineArgumentParser(
        prog="access_check.py", help_contract=custom_contract
    )
    explicit_help = explicit.format_help()
    assert explicit_help == help_mod.CommandHelp(custom_contract).render(explicit)
    assert "Custom purpose text" in explicit_help
    assert str(catalog.describe("access_check.py")["purpose"]) not in explicit_help

    mr_parser = gitlab_mr.build_parser()
    mr_parser.prog = "/opt/bin/gitlab_mr.py"
    mr_contract = catalog.describe("gitlab_mr.py")
    mr_view = help_mod.CommandHelp(mr_contract)
    create_record = mr_view.discovery(mr_parser, "create")
    update_record = mr_view.discovery(mr_parser, "update")
    root_record = mr_view.discovery(mr_parser, None)

    mr_parser.requested = ("create", "--help")
    assert mr_parser.format_help() == help_mod.CommandHelp(
        {**mr_contract, **create_record}
    ).render(mr_parser, "create")

    expected_create_json = report.render_value(
        create_record, "json", compact=True, ordered=True
    )
    mr_parser.requested = ("--json", "-h", "create")
    short_json_help = mr_parser.format_help()
    assert short_json_help == expected_create_json
    assert list(json.loads(short_json_help).keys()) == list(create_record.keys())
    assert short_json_help.count("\n") == 1

    mr_parser.requested = ("create", "--json", "--help")
    assert mr_parser.format_help() == expected_create_json

    mr_parser.requested = ("create", "--json")
    assert mr_parser.format_help() == help_mod.CommandHelp(
        {**mr_contract, **create_record}
    ).render(mr_parser, "create")

    mr_parser.requested = ("--help", "--", "--json", "create")
    assert mr_parser.format_help() == help_mod.CommandHelp(
        {**mr_contract, **root_record}
    ).render(mr_parser, None)

    mr_parser.requested = ("update", "--help", "--", "--json", "create")
    assert mr_parser.format_help() == help_mod.CommandHelp(
        {**mr_contract, **update_record}
    ).render(mr_parser, "update")

    # Commands outside HELP_VERB_OPTIONS also support -h --json and verb-scoped help.
    discovered.requested = ("-h", "--json")
    access_json = discovered.format_help()
    access_payload = json.loads(access_json)
    assert access_payload["command"] == "access_check.py"
    assert access_payload["subcommands"] == {}
    assert access_json.count("\n") == 1

    wiki = import_script_module("gitlab_wiki")
    wiki_parser = wiki.build_parser()
    wiki_parser.prog = "/opt/bin/gitlab_wiki.py"
    wiki_parser.requested = ("update", "--help")
    wiki_human = wiki_parser.format_help()
    assert "update requires: --slug, --content-file." in wiki_human
    assert "--title" in wiki_human
    wiki_parser.requested = ("update", "-h", "--json")
    wiki_payload = json.loads(wiki_parser.format_help())
    assert list(wiki_payload["subcommands"]) == ["update"]
    assert wiki_payload["subcommands"]["update"]["mutates"] is True
    assert "--title" in wiki_payload["options"]
    assert "--slug" in wiki_payload["subcommands"]["update"]["required_options"]


def test_machine_argument_parser_error_human_and_machine_modes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify argparse errors emit human stderr or structured JSON/YAML envelopes.

    :param monkeypatch: Fixture making stdout appear interactive so JSON mode must be explicit.
    :param capsys: Fixture capturing stdout and stderr emitted by error().
    :returns: None; assertions verify mode selection, kind resolution, and exit 2.
    """
    cli = import_script_module("lib.python.core.cli")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    human_parser = cli.MachineArgumentParser(prog="unit_prog.py")
    human_parser.requested = ("--unknown",)
    with pytest.raises(SystemExit) as exc_info:
        human_parser.error("unrecognized arguments: --unknown")
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage: unit_prog.py" in captured.err
    assert "unrecognized arguments: --unknown" in captured.err

    json_parser = cli.MachineArgumentParser(prog="/usr/local/bin/access_check.py")
    json_parser.requested = ("--json=a=b", "--yaml")
    with pytest.raises(SystemExit) as exc_info:
        json_parser.error("bad flag")
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "BLOCKED:" not in captured.err
    assert "usage:" not in captured.err
    data = json.loads(captured.out)
    assert data["status"] == "BLOCKED"
    assert data["kind"] == "access_check"
    assert data["errors"] == [{"source": "arguments", "reason": "invalid_arguments"}]

    yaml_parser = cli.MachineArgumentParser(
        prog="access_check.py", report_kind="override_kind"
    )
    yaml_parser.requested = ("--yaml=ignored", "--json")
    with pytest.raises(SystemExit) as exc_info:
        yaml_parser.error("bad yaml flag")
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    with pytest.raises(json.JSONDecodeError):
        json.loads(captured.out)
    yaml_data = yaml.safe_load(captured.out)
    assert yaml_data["status"] == "BLOCKED"
    assert yaml_data["kind"] == "override_kind"
    assert yaml_data["errors"] == [
        {"source": "arguments", "reason": "invalid_arguments"}
    ]

    fallback_kind_parser = cli.MachineArgumentParser(prog="unregistered_tool.py")
    fallback_kind_parser.requested = ("--json",)
    with pytest.raises(SystemExit) as exc_info:
        fallback_kind_parser.error("missing option")
    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert "BLOCKED:" not in captured.err
    fallback_data = json.loads(captured.out)
    assert fallback_data["kind"] == "arguments"


def test_add_gitlab_selection_arguments_and_shared_parser() -> None:
    """Check GitLab selector flags and every option/help string on shared parser.

    :returns: None; assertions verify exact flags, defaults, help, and exclusions.
    """
    cli = import_script_module("lib.python.core.cli")
    catalog = import_script_module("lib.python.core.catalog")
    endpoints = import_script_module("lib.python.core.endpoints")

    manual = argparse.ArgumentParser(prog="unit.py")
    cli.add_gitlab_selection_arguments(manual)
    manual_actions = {
        flag: action for action in manual._actions for flag in action.option_strings
    }
    assert manual_actions[catalog.GITLAB_TARGET_OPTION].choices == tuple(
        endpoints.GITLAB_SELECTORS
    )
    assert (
        manual_actions[catalog.GITLAB_TARGET_OPTION].help == catalog.GITLAB_TARGET_HELP
    )
    assert manual_actions[catalog.GITLAB_PROFILE_OPTION].metavar == "NAME"
    assert (
        manual_actions[catalog.GITLAB_PROFILE_OPTION].help
        == catalog.GITLAB_PROFILE_HELP
    )

    shared = cli.parser("Unit parser description")
    assert shared.report_kind is None
    assert shared.description == "Unit parser description"
    assert shared.epilog == (
        "Output: a terminal gets the human summary; a pipe or file gets "
        "versioned JSON, so no flag is needed when a program reads this. "
        "Force it with --json, --yaml or --human. "
        "Exit 0 = PASS, DRY_RUN or PLANNED; 2 = BLOCKED or PARTIAL. "
        "Run --describe for this command's machine-readable contract, or "
        "see tools.json for the whole skill. "
        "Target resolves in order: --binding, "
        "CI_SKILLS_TARGET or K8S_ADMIN_DIAGNOSTICS_BINDING, "
        f"./{catalog.PROJECT_DIR}/{catalog.TARGET_FILENAME}, {cli.DEFAULT_TARGET}. "
        "Example: %(prog)s --json"
    )
    assert shared.get_default("target") is None

    actions = {
        flag: action for action in shared._actions for flag in action.option_strings
    }
    assert actions["--binding"].metavar == "PATH"
    assert (
        actions["--binding"].help
        == "explicit project binding for target and ordered kubeconfig sources"
    )
    assert actions["--json"].help == "print versioned JSON"
    assert actions["--yaml"].help == "print versioned YAML"
    assert (
        actions["--human"].help
        == "print the human summary even when stdout is not a terminal"
    )
    assert (
        actions["--describe"].help
        == "print this command's machine-readable contract and exit"
    )
    assert actions["--dry-run"].help == "show planned probes without contacting APIs"
    assert actions["--revision"].metavar == "SHA"
    assert (
        actions["--revision"].help
        == "exact source commit SHA (required for live installed copies without Git metadata)"
    )
    assert actions["--output-dir"].metavar == "PATH"
    assert actions["--output-dir"].help == "write paired JSON and human reports"
    assert {"--log-format", "--log-level", "--log-file"}.issubset(actions)
    assert catalog.GITLAB_TARGET_OPTION not in actions

    parsed = shared.parse_args(
        ["--json", "--describe", "--dry-run", "--revision", "abc", "--output-dir", "d"]
    )
    assert parsed.target is None
    assert parsed.json is True
    assert parsed.yaml is False
    assert parsed.human is False
    assert parsed.describe is True
    assert parsed.dry_run is True
    assert parsed.revision == "abc"
    assert parsed.output_dir == "d"

    for conflict in (["--json", "--human"], ["--yaml", "--human"]):
        with pytest.raises(SystemExit) as exc_info:
            shared.parse_args(conflict)
        assert exc_info.value.code == 2

    no_outdir = cli.parser("No output dir", output_dir=False)
    no_outdir_flags = {
        flag for action in no_outdir._actions for flag in action.option_strings
    }
    assert "--output-dir" not in no_outdir_flags

    storage_parser = cli.parser("Storage", kind="storage_report")
    assert storage_parser.report_kind == "storage_report"
    storage_flags = {
        flag for action in storage_parser._actions for flag in action.option_strings
    }
    assert catalog.GITLAB_TARGET_OPTION not in storage_flags

    unknown_parser = cli.parser("Unknown", kind="unknown_kind")
    assert unknown_parser.report_kind == "unknown_kind"
    unknown_flags = {
        flag for action in unknown_parser._actions for flag in action.option_strings
    }
    assert catalog.GITLAB_TARGET_OPTION not in unknown_flags

    access_parser = cli.parser("Access", kind="access_check")
    assert access_parser.report_kind == "access_check"
    access_flags = {
        flag for action in access_parser._actions for flag in action.option_strings
    }
    assert catalog.GITLAB_TARGET_OPTION in access_flags
    assert catalog.GITLAB_PROFILE_OPTION in access_flags


def test_failure_envelope_logging_human_and_fallback_modes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exercise every field, log persistence rule, human print, and emit fallback.

    :param monkeypatch: Fixture controlling fqdn, log_event, and emit failures.
    :param capsys: Fixture capturing stdout and stderr written by _failure().
    :returns: None; assertions verify exact blocked payload and side effects.
    """
    cli = import_script_module("lib.python.core.cli")
    logged: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_log(*args: object, **kwargs: object) -> None:
        logged.append((args, kwargs))

    monkeypatch.setattr(cli.socket, "getfqdn", lambda: "unit-host.example.test")
    monkeypatch.setattr(cli, "log_event", fake_log)

    rich_args = argparse.Namespace(json=True, yaml=False, revision="rev-123")
    raw_reason = "token=supersecret " + ("x" * 250)
    code = cli._failure(
        rich_args,
        "unit_kind",
        "unit_stage",
        raw_reason,
        cleanup_errors=[{"source": "cleanup", "reason": "pod leaked"}],
        safe_next_step="run --dry-run",
        extra={"extra_field": 42},
    )
    assert code == 2
    captured = capsys.readouterr()
    assert "BLOCKED:" not in captured.err
    assert "usage:" not in captured.err
    data = json.loads(captured.out)
    assert data["schema_version"] == "1.0"
    assert data["kind"] == "unit_kind"
    assert data["status"] == "BLOCKED"
    parsed_time = datetime.fromisoformat(data["captured_at"])
    assert parsed_time.tzinfo == UTC
    assert data["execution_host"] == "unit-host.example.test"
    assert data["tested_revision"] == "rev-123"
    assert len(data["errors"][0]["reason"]) == 240
    assert "[REDACTED]" in data["errors"][0]["reason"]
    assert "supersecret" not in data["errors"][0]["reason"]
    assert data["errors"][0]["source"] == "unit_stage"
    assert data["errors"][1] == {"source": "cleanup", "reason": "pod leaked"}
    assert data["summary"] == {"record_count": 0, "error_count": 2}
    assert data["cleanup"] == {"status": "BLOCKED"}
    assert data["safe_next_step"] == "run --dry-run"
    assert data["extra_field"] == 42
    assert logged[-1] == (
        (rich_args, "unit_kind", "failure", "BLOCKED"),
        {"error_class": "unit_stage", "persist": True},
    )

    minimal_args = argparse.Namespace(json=True, yaml=False)
    assert cli._failure(minimal_args, "unit_kind", "stage", "plain error") == 2
    minimal_data = json.loads(capsys.readouterr().out)
    assert minimal_data["tested_revision"] is None
    assert "cleanup" not in minimal_data
    assert "safe_next_step" not in minimal_data
    assert minimal_data["summary"] == {"record_count": 0, "error_count": 1}
    assert logged[-1][1]["persist"] is True

    for dry_run, apply_flag, expected_persist in (
        (True, True, False),
        (False, False, False),
        (False, True, True),
    ):
        ns = argparse.Namespace(
            json=True, yaml=False, dry_run=dry_run, apply=apply_flag
        )
        assert cli._failure(ns, "unit_kind", "stage", "msg") == 2
        capsys.readouterr()
        assert logged[-1][1]["persist"] is expected_persist

    def fail_log(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cli, "log_event", fail_log)
    assert cli._failure(minimal_args, "unit_kind", "stage", "survives log error") == 2
    assert json.loads(capsys.readouterr().out)["errors"][0]["reason"] == (
        "survives log error"
    )

    human_args = argparse.Namespace(json=False, yaml=False, human=True)
    assert cli._failure(human_args, "unit_kind", "stage", "human failure") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "BLOCKED: human failure\n"

    assert (
        cli._failure(
            human_args,
            "unit_kind",
            "stage",
            "human failure",
            safe_next_step="check --binding",
        )
        == 2
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "BLOCKED: human failure\nnext: check --binding\n"

    def make_failing_emit(
        error_type: type[Exception],
    ) -> object:
        def _fail_emit(_data: JSONObject, _mode: str) -> str:
            raise error_type("emit failed")

        return _fail_emit

    for exc_type in (RuntimeError, OSError):
        monkeypatch.setattr(cli, "emit", make_failing_emit(exc_type))
        assert cli._failure(minimal_args, "unit_kind", "stage", "fallback msg") == 2
        out = capsys.readouterr().out
        assert out.endswith("\n")
        parsed_fallback = json.loads(out)
        assert out == json.dumps(parsed_fallback, sort_keys=True) + "\n"
        assert parsed_fallback["errors"][0]["reason"] == "fallback msg"


def test_report_reader_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _access_report, _live_access_report, and _collector_report semantics.

    :param monkeypatch: Fixture replacing live collector execution.
    :returns: None; assertions verify copying, identity, and access attachment.
    """
    cli = import_script_module("lib.python.core.cli")
    live = import_script_module("lib.python.core.live")
    shared = import_script_module("lib.python.access.shared")

    sentinel_target = object()
    sentinel_args = argparse.Namespace()
    gate: JSONObject = {
        "status": "PASS",
        "surfaces": {"kubernetes": {"status": "PASS"}},
    }

    assert cli._access_report(sentinel_target, sentinel_args, gate) is gate

    received: list[tuple[object, object, JSONObject]] = []

    def fake_live(
        target: object, args: argparse.Namespace, copied_gate: JSONObject
    ) -> JSONObject:
        received.append((target, args, copied_gate))
        copied_gate["mutated_in_live"] = True
        return {"status": "PASS", "live_checks": {"storage_report": {"status": "PASS"}}}

    monkeypatch.setattr(live, "collect_live_checks", fake_live)
    live_result = cli._live_access_report(sentinel_target, sentinel_args, gate)
    assert live_result == {
        "status": "PASS",
        "live_checks": {"storage_report": {"status": "PASS"}},
    }
    assert len(received) == 1
    assert received[0][0] is sentinel_target
    assert received[0][1] is sentinel_args
    assert received[0][2] is not gate
    assert "mutated_in_live" not in gate

    raw_report: JSONObject = {"kind": "storage_report", "status": "PASS", "records": []}

    def fake_collect(target: object, args: argparse.Namespace) -> JSONObject:
        assert target is sentinel_target
        assert args is sentinel_args
        return raw_report

    collector_result = cli._collector_report(
        fake_collect, sentinel_target, sentinel_args, gate
    )
    assert collector_result is not raw_report
    assert "access" not in raw_report
    assert collector_result["kind"] == "storage_report"
    assert collector_result["access"] == shared.access_evidence(gate)


def test_diagnostic_target_surface_resolution_and_source_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify required/optional surface resolution, extensions, and bind_sources.

    :param monkeypatch: Fixture replacing project target resolution and binding.
    :returns: None; assertions verify exact arguments across all script modes.
    """
    cli = import_script_module("lib.python.core.cli")
    catalog = import_script_module("lib.python.core.catalog")
    endpoints = import_script_module("lib.python.core.endpoints")
    target_mod = import_script_module("lib.python.core.target")

    resolved_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    bound_calls: list[tuple[object, str | None]] = []
    resolved_sentinel = object()
    bound_sentinel = object()

    def fake_resolve(*args: object, **kwargs: object) -> object:
        resolved_calls.append((args, kwargs))
        return resolved_sentinel

    def fake_bind(target: object, revision: str | None = None) -> object:
        bound_calls.append((target, revision))
        return bound_sentinel

    monkeypatch.setattr(cli, "resolve_project_target", fake_resolve)
    monkeypatch.setattr(cli, "bind_sources", fake_bind)

    dry_args = argparse.Namespace(target="/tmp/t.toml", dry_run=True, gitlab="private")
    assert cli._diagnostic_target(dry_args, None) is resolved_sentinel
    assert resolved_calls[-1] == (
        ("/tmp/t.toml", None),
        {
            "dry_run": True,
            "required_surfaces": catalog.DEFAULT_AUTHORITIES,
            "optional_surfaces": (),
            "gitlab_selection": target_mod.GitLabSelection.from_args(dry_args),
        },
    )
    assert bound_calls == []

    live_args = argparse.Namespace(
        target=None, binding="/tmp/b.toml", dry_run=False, revision="deadbeef"
    )
    assert cli._diagnostic_target(live_args, "storage_report.py") is bound_sentinel
    assert resolved_calls[-1] == (
        (None, "/tmp/b.toml"),
        {
            "dry_run": False,
            "required_surfaces": tuple(
                catalog.COMMANDS["storage_report.py"]["requires"]
            ),
            "optional_surfaces": tuple(
                catalog.COMMANDS["storage_report.py"].get("optional_requires", ())
            ),
            "gitlab_selection": target_mod.GitLabSelection.from_args(live_args),
        },
    )
    assert bound_calls[-1] == (resolved_sentinel, "deadbeef")

    no_rev_args = argparse.Namespace(target=None, dry_run=False)
    assert cli._diagnostic_target(no_rev_args, "storage_report.py") is bound_sentinel
    assert bound_calls[-1] == (resolved_sentinel, None)

    access_base = argparse.Namespace(target=None, dry_run=True)
    cli._diagnostic_target(access_base, "access_check.py")
    assert resolved_calls[-1][1]["required_surfaces"] == ()
    assert resolved_calls[-1][1]["optional_surfaces"] == tuple(
        catalog.COMMANDS["access_check.py"]["optional_requires"]
    )

    access_ext = argparse.Namespace(
        target=None,
        dry_run=True,
        publication=True,
        job_url="https://gitlab.example.test/u/r/-/jobs/1",
        ceph_namespace="rook-ceph",
    )
    cli._diagnostic_target(access_ext, "access_check.py")
    assert resolved_calls[-1][1]["required_surfaces"] == (
        endpoints.GITHUB_AUTHORITY,
        endpoints.GITLAB_AUTHORITY,
        endpoints.KUBERNETES_AUTHORITY,
    )

    custom_commands = dict(catalog.COMMANDS)
    custom_commands["access_check.py"] = {
        **catalog.COMMANDS["access_check.py"],
        "requires": (endpoints.GITHUB_AUTHORITY,),
    }
    monkeypatch.setattr(cli, "COMMANDS", custom_commands)
    cli._diagnostic_target(
        argparse.Namespace(target=None, dry_run=True, publication=True),
        "access_check.py",
    )
    assert resolved_calls[-1][1]["required_surfaces"] == (endpoints.GITHUB_AUTHORITY,)


def test_diagnostic_gate_probes_filters_and_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify dry-run vs live access selection, Cilium flag, filters, and profile.

    :param monkeypatch: Fixture replacing dry_run_access and check_access.
    :returns: None; assertions verify exact gate construction without mutating source.
    """
    cli = import_script_module("lib.python.core.cli")
    status = import_script_module("lib.python.sys.status")

    dry_calls: list[tuple[object, bool, bool]] = []
    live_calls: list[tuple[object, bool, bool]] = []
    raw_dry: JSONObject = {"status": status.DRY_RUN}
    raw_live: JSONObject = {"status": status.PASS}

    def fake_dry(target: object, *, publication: bool, cilium: bool) -> JSONObject:
        dry_calls.append((target, publication, cilium))
        return raw_dry

    def fake_live(target: object, *, publication: bool, cilium: bool) -> JSONObject:
        live_calls.append((target, publication, cilium))
        return raw_live

    monkeypatch.setattr(cli, "dry_run_access", fake_dry)
    monkeypatch.setattr(cli, "check_access", fake_live)
    sentinel_target = object()

    dry_storage_args = argparse.Namespace(
        target="t.toml",
        binding="b.toml",
        json=True,
        yaml=False,
        dry_run=True,
        output_dir="/tmp/out",
        namespace="kube-system",
        search="err",
        publication=1,
    )
    gate = cli._diagnostic_gate(
        dry_storage_args,
        sentinel_target,
        "storage_report",
        ("probe-a",),
        "custom_profile",
    )
    assert gate is not raw_dry
    assert "profile" not in raw_dry
    assert dry_calls[-1] == (sentinel_target, True, False)
    assert dry_calls[-1][1] is True
    assert gate["collection_probes"] == ("probe-a",)
    assert gate["filters"] == {
        "namespace": "kube-system",
        "search": "err",
        "publication": 1,
    }
    assert gate["profile"] == status.PROFILE_DRY_RUN

    dry_access_args = argparse.Namespace(dry_run=True, namespace="kept")
    access_gate = cli._diagnostic_gate(
        dry_access_args, sentinel_target, "access_check", ("ignored",), "custom_profile"
    )
    assert dry_calls[-1] == (sentinel_target, False, True)
    assert "collection_probes" not in access_gate
    assert "filters" not in access_gate
    assert access_gate["profile"] == status.PROFILE_DRY_RUN

    live_cilium_args = argparse.Namespace(dry_run=False, publication=False)
    cilium_gate = cli._diagnostic_gate(
        live_cilium_args,
        sentinel_target,
        "cilium_status",
        ("probe-c",),
        "custom_profile",
    )
    assert cilium_gate is not raw_live
    assert "profile" not in raw_live
    assert live_calls[-1] == (sentinel_target, False, True)
    assert "collection_probes" not in cilium_gate
    assert "filters" not in cilium_gate
    assert cilium_gate["profile"] == "custom_profile"


def test_write_diagnostic_receipt_validation_logging_and_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify receipt write, status type check, emit args, elapsed log, and exit code.

    :param monkeypatch: Fixture replacing receipt writing, emit, log_event, and clock.
    :param capsys: Fixture capturing rendered stdout.
    :returns: None; assertions verify exact calls and validation error.
    """
    cli = import_script_module("lib.python.core.cli")
    receipts: list[tuple[JSONObject, str]] = []
    emitted: list[tuple[JSONObject, str, str | None]] = []
    logged: list[tuple[tuple[object, ...], dict[str, object]]] = []

    monkeypatch.setattr(
        cli, "write_portable_receipt", lambda data, path: receipts.append((data, path))
    )

    def fake_emit(data: JSONObject, mode: str, output_dir: str | None) -> str:
        emitted.append((data, mode, output_dir))
        return "RENDERED\n"

    monkeypatch.setattr(cli, "emit", fake_emit)
    monkeypatch.setattr(
        cli, "log_event", lambda *args, **kwargs: logged.append((args, kwargs))
    )
    monkeypatch.setattr(cli.time, "monotonic", lambda: 25.5)

    args = argparse.Namespace(
        json=True, yaml=False, receipt_out="/tmp/r.json", output_dir="/tmp/out"
    )
    report_data: JSONObject = {"status": "PASS"}
    assert cli._write_diagnostic(args, report_data, "storage_report", 20.0) == 0
    assert receipts == [(report_data, "/tmp/r.json")]
    assert emitted == [(report_data, "json", "/tmp/out")]
    assert logged == [
        ((args, "storage_report", "result", "PASS"), {"elapsed": pytest.approx(5.5)})
    ]
    assert capsys.readouterr().out == "RENDERED\n"

    minimal_args = argparse.Namespace(json=True, yaml=False)
    assert cli._write_diagnostic(minimal_args, {"status": "BLOCKED"}, "unit", 25.0) == 2
    assert len(receipts) == 1
    assert emitted[-1] == ({"status": "BLOCKED"}, "json", None)
    assert capsys.readouterr().out == "RENDERED\n"

    with pytest.raises(TypeError, match="^report status must be a string$"):
        cli._write_diagnostic(minimal_args, {"status": 123}, "unit", 25.0)


def test_execute_report_branches_stages_and_exception_handling(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify --describe, dry-run write refusal, missing options, stages, and errors.

    :param monkeypatch: Fixture injecting stage behavior and synthetic failures.
    :param capsys: Fixture capturing stdout envelopes.
    :returns: None; assertions verify every branch in _execute_report.
    """
    cli = import_script_module("lib.python.core.cli")
    catalog = import_script_module("lib.python.core.catalog")
    target_mod = import_script_module("lib.python.core.target")

    def unused_read(
        _target: Target, _args: argparse.Namespace, _gate: JSONObject
    ) -> JSONObject:
        raise AssertionError("reader must not be invoked")

    describe_args = argparse.Namespace(
        json=True, yaml=False, dry_run=False, describe=True
    )
    assert (
        cli._execute_report(describe_args, "storage_report", unused_read, (), "base")
        == 0
    )
    assert capsys.readouterr().out == (
        json.dumps(catalog.describe("storage_report.py"), indent=2, sort_keys=True)
        + "\n"
    )

    assert (
        cli._execute_report(describe_args, "no_such_kind", unused_read, (), "base") == 2
    )
    unknown_desc = json.loads(capsys.readouterr().out)
    assert unknown_desc["kind"] == "no_such_kind"
    assert unknown_desc["errors"] == [
        {"source": "arguments", "reason": "no declared contract for no_such_kind"}
    ]

    for field in ("output_dir", "receipt_out", "log_file"):
        dry_write_args = argparse.Namespace(
            json=True, yaml=False, dry_run=True, **{field: "/tmp/forbidden"}
        )
        assert (
            cli._execute_report(
                dry_write_args, "storage_report", unused_read, (), "base"
            )
            == 2
        )
        refusal = json.loads(capsys.readouterr().out)
        assert refusal["kind"] == "storage_report"
        assert refusal["errors"] == [
            {"source": "arguments", "reason": "dry_run_cannot_write_output"}
        ]

    missing_called: list[tuple[str, argparse.Namespace]] = []

    def fake_missing(script: str, args: argparse.Namespace) -> list[str]:
        missing_called.append((script, args))
        return ["--alpha", "--beta"]

    monkeypatch.setattr(cli, "missing_required_options", fake_missing)
    base_args = argparse.Namespace(json=True, yaml=False, dry_run=False)
    assert (
        cli._execute_report(base_args, "storage_report", unused_read, (), "base") == 2
    )
    missing_data = json.loads(capsys.readouterr().out)
    assert missing_called == [("storage_report.py", base_args)]
    assert missing_data["kind"] == "storage_report"
    assert missing_data["errors"] == [
        {"source": "arguments", "reason": "--alpha, --beta is required; see --describe"}
    ]

    monkeypatch.setattr(cli, "_diagnostic_target", lambda _args, _script: object())
    monkeypatch.setattr(
        cli,
        "_diagnostic_gate",
        lambda _args, _target, _kind, _probes, _profile: {"status": "BLOCKED"},
    )
    assert (
        cli._execute_report(base_args, "unregistered_kind", unused_read, (), "base")
        == 2
    )
    blocked_gate = json.loads(capsys.readouterr().out)
    assert blocked_gate["status"] == "BLOCKED"
    assert missing_called == [("storage_report.py", base_args)]

    monkeypatch.setattr(cli, "missing_required_options", lambda _s, _a: [])
    monkeypatch.setattr(
        cli,
        "_diagnostic_gate",
        lambda _args, _target, _kind, _probes, _profile: {"status": "PASS"},
    )
    dry_pass_args = argparse.Namespace(json=True, yaml=False, dry_run=True)
    assert (
        cli._execute_report(dry_pass_args, "storage_report", unused_read, (), "base")
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "PASS"

    sentinel_target = object()
    gate_result: JSONObject = {"status": "PASS", "gate_id": 1}
    target_calls: list[tuple[argparse.Namespace, str | None]] = []
    gate_calls: list[tuple[object, ...]] = []
    reader_calls: list[tuple[object, object, JSONObject]] = []

    def spy_target(args: argparse.Namespace, script: str | None) -> object:
        target_calls.append((args, script))
        return sentinel_target

    def spy_gate(
        args: argparse.Namespace,
        target: object,
        kind: str,
        probes: tuple[str, ...],
        profile: str,
    ) -> JSONObject:
        gate_calls.append((args, target, kind, probes, profile))
        return gate_result

    def spy_read(
        target: object, args: argparse.Namespace, gate: JSONObject
    ) -> JSONObject:
        reader_calls.append((target, args, gate))
        return {"status": "PASS", "source": "reader"}

    monkeypatch.setattr(cli, "_diagnostic_target", spy_target)
    monkeypatch.setattr(cli, "_diagnostic_gate", spy_gate)
    clock_values = iter((100.0, 103.25))
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock_values))
    observed_writes: list[tuple[str, float]] = []
    real_write = cli._write_diagnostic

    def spy_write(
        args: argparse.Namespace, data: JSONObject, kind: str, started: float
    ) -> int:
        observed_writes.append((kind, started))
        return real_write(args, data, kind, started)

    monkeypatch.setattr(cli, "_write_diagnostic", spy_write)
    assert (
        cli._execute_report(
            base_args,
            "storage_report",
            spy_read,
            ("probe-x",),
            "custom_profile",
        )
        == 0
    )
    assert target_calls == [(base_args, "storage_report.py")]
    assert gate_calls == [
        (base_args, sentinel_target, "storage_report", ("probe-x",), "custom_profile")
    ]
    assert reader_calls == [(sentinel_target, base_args, gate_result)]
    assert observed_writes == [("storage_report", 100.0)]
    assert json.loads(capsys.readouterr().out)["source"] == "reader"

    class _UnexpectedError(Exception):
        pass

    def make_raiser(error: Exception) -> object:
        def _raise(*_args: object, **_kwargs: object) -> object:
            raise error

        return _raise

    monkeypatch.setattr(cli.time, "monotonic", lambda: 200.0)
    stage_cases: tuple[tuple[str, Exception, str], ...] = (
        ("target", target_mod.TargetError("bad target"), "bad target"),
        ("access_check", RuntimeError("bad access"), "bad access"),
        ("storage_report", ValueError("bad value"), "bad value"),
        ("storage_report", OSError("bad io"), "bad io"),
        ("storage_report", TypeError("bad type"), "bad type"),
        ("storage_report", KeyError("bad_key"), "'bad_key'"),
        ("storage_report", IndexError("bad index"), "bad index"),
        (
            "storage_report",
            _UnexpectedError("secret crash"),
            "unexpected_runtime_failure",
        ),
        ("output", RuntimeError("bad write"), "bad write"),
    )
    for stage, exc, expected_reason in stage_cases:
        monkeypatch.setattr(
            cli,
            "_diagnostic_target",
            make_raiser(exc) if stage == "target" else (lambda _a, _s: object()),
        )
        monkeypatch.setattr(
            cli,
            "_diagnostic_gate",
            make_raiser(exc)
            if stage == "access_check"
            else (lambda _a, _t, _k, _p, _pr: {"status": "PASS"}),
        )
        monkeypatch.setattr(
            cli,
            "_write_diagnostic",
            make_raiser(exc) if stage == "output" else real_write,
        )
        reader = (
            make_raiser(exc)
            if stage == "storage_report"
            else (lambda _t, _a, _g: {"status": "PASS"})
        )
        assert cli._execute_report(base_args, "storage_report", reader, (), "base") == 2
        err_data = json.loads(capsys.readouterr().out)
        assert err_data["kind"] == "storage_report"
        assert err_data["errors"] == [{"source": stage, "reason": expected_reason}]


def test_execute_and_execute_access_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify execute() and execute_access() pass exact kinds, readers, and profiles.

    :param monkeypatch: Fixture capturing calls into _execute_report.
    :returns: None; assertions verify exact wiring for known/custom collectors and access.
    """
    cli = import_script_module("lib.python.core.cli")
    status = import_script_module("lib.python.sys.status")
    calls: list[tuple[object, ...]] = []

    def fake_execute_report(*args: object) -> int:
        calls.append(args)
        return 7

    monkeypatch.setattr(cli, "_execute_report", fake_execute_report)
    args = argparse.Namespace(json=True, yaml=False, dry_run=False)

    def collect_storage(_target: Target, _args: argparse.Namespace) -> JSONObject:
        return {"status": "PASS"}

    def collect_custom(_target: Target, _args: argparse.Namespace) -> JSONObject:
        return {"status": "PASS"}

    assert cli.execute(args, collect_storage) == 7
    assert calls[-1][0] is args
    assert calls[-1][1] == "storage_report"
    assert isinstance(calls[-1][2], functools.partial)
    assert calls[-1][2].func is cli._collector_report
    assert calls[-1][2].args == (collect_storage,)
    assert calls[-1][3] == cli.COLLECTION_PROBES["collect_storage"]
    assert calls[-1][4] == status.PROFILE_BASE

    assert cli.execute(args, collect_custom) == 7
    assert calls[-1][1] == "collect_custom"
    assert isinstance(calls[-1][2], functools.partial)
    assert calls[-1][2].func is cli._collector_report
    assert calls[-1][2].args == (collect_custom,)
    assert calls[-1][3] == ()
    assert calls[-1][4] == status.PROFILE_BASE

    assert cli.execute_access(args) == 7
    assert calls[-1] == (
        args,
        "access_check",
        cli._access_report,
        (),
        status.PROFILE_BASE,
    )

    assert cli.execute_access(args, live_checks=True) == 7
    assert calls[-1] == (
        args,
        "access_check",
        cli._live_access_report,
        (),
        status.PROFILE_FULL,
    )
