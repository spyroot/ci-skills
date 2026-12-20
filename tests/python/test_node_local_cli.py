"""Tests for the shared node-local diagnostics CLI adapter.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import builtins
import json
import socket
import sys
from collections.abc import (
    Callable,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
)
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Optional, Union

import pytest
import yaml
from conftest import import_script_module

ENDPOINTS = import_script_module("lib.python.core.endpoints")

if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject, JSONValue
    from lib.python.core.target import Target


@pytest.fixture(autouse=True)
def _selected_existing_pods(monkeypatch: pytest.MonkeyPatch, target_file: Path) -> None:
    """Keep CLI tests on declared routes without provider calls.

    :param monkeypatch: Pytest fixture replacing resolution, access, and Pod selection.
    :param target_file: Fixture target extended with existing-Pod routes.

    :returns: None; the helper records behavior through its side effects.
    """
    target_file.write_text(
        target_file.read_text(encoding="utf-8")
        + f"\n[{ENDPOINTS.KUBERNETES_AUTHORITY}.node_diagnostics]\n"
        + 'node = "node-a"\n'
        + f"\n[{ENDPOINTS.KUBERNETES_AUTHORITY}.node_diagnostics.cilium]\n"
        + 'namespace = "cilium"\nselector = "app=cilium"\n'
        + 'container = "cilium-agent"\n'
        + f"\n[{ENDPOINTS.KUBERNETES_AUTHORITY}.node_diagnostics.journal]\n"
        + 'namespace = "diagnostics"\nselector = "app=journal"\n'
        + 'container = "journal-reader"\n'
        + 'directory = "/host-journal"\nhost_path = "/var/log/journal"\n',
        encoding="utf-8",
    )
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    load_target = import_script_module("lib.python.core.target").load_target
    monkeypatch.setattr(
        cli,
        "resolve_project_target",
        lambda _target, _binding, **_kwargs: replace(
            load_target(target_file), source_file=target_file, source_kind="test"
        ),
    )
    monkeypatch.setattr(cli, "bind_sources", lambda target, **_kwargs: target)
    monkeypatch.setattr(
        cli, "check_access", lambda _target, *, cilium=False: {"status": "PASS"}
    )
    monkeypatch.setattr(cli, "access_evidence", lambda _gate: {"status": "PASS"})
    monkeypatch.setattr(cli, "select_node_pod", lambda *_args, **_kwargs: object())


def _args(**overrides: JSONValue) -> SimpleNamespace:
    """Build node-local command options with selected overrides.

    :param **overrides: Field overrides applied to the default test namespace.
    :returns: Namespace passed to the shared node CLI adapter.

    """
    values = {
        "json": True,
        "yaml": False,
        "dry_run": False,
        "search": None,
        "classification": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _patch_collectors(
    monkeypatch: pytest.MonkeyPatch, report: Union[JSONObject, BaseException]
) -> None:
    """Make both node collectors return one report or raise one failure.

    :param monkeypatch: Pytest fixture replacing collector entrypoints.
    :param report: Structured collector result or exception to raise.

    :returns: None; the helper records behavior through its side effects.
    """
    node_local = import_script_module("lib.python.core.kubernetes.node_local")
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")

    def collect(
        *_args: str,
        **_kwargs: Union[str, int, bool, Path, Sequence[str], Mapping[str, str], None],
    ) -> JSONObject:
        """Return or raise the fixture selected by the adapter test.

        :param *_args: Ignored positional arguments accepted by the fake boundary.
        :param **_kwargs: Ignored keyword arguments accepted by the fake boundary.
        :returns: Structured fixture report when no exception was selected.
        :raises BaseException: Configured collector failure supplied by the test.
        """  # noqa: DOC503 - The dynamic fixture exception is raised verbatim.
        if isinstance(report, BaseException):
            raise report
        return report

    monkeypatch.setattr(node_local, "collect_ceph_kernel", collect, raising=False)
    monkeypatch.setattr(cli, "collect_ceph_kernel", collect, raising=False)
    monkeypatch.setattr(node_local, "collect_cilium_node", collect, raising=False)
    monkeypatch.setattr(cli, "collect_cilium_node", collect, raising=False)


def test_node_adapter_uses_the_selected_project_binding(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pass the binding path to shared target resolution in dry-run.

    :param monkeypatch: Pytest fixture recording the resolver call.
    :param capsys: Pytest fixture capturing the planned report.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    selected = cli.resolve_project_target
    calls: MutableSequence[
        tuple[Optional[str], Optional[str], bool, Sequence[str]]
    ] = []

    def resolve(
        target: Optional[str],
        binding: Optional[str],
        *,
        dry_run: bool,
        required_surfaces: Sequence[str],
    ) -> Target:
        """Record target/binding selection then delegate to fixture resolver.

        :param target: Explicit target path passed by the adapter.
        :param binding: Selected project binding path.
        :param dry_run: Whether the resolver is planning without live access.
        :param required_surfaces: Authority set requested by the node adapter.
        :returns: Resolved target from the prepatched fixture function.
        """
        calls.append((target, binding, dry_run, required_surfaces))
        return selected(
            target,
            binding,
            dry_run=dry_run,
            required_surfaces=required_surfaces,
        )

    monkeypatch.setattr(cli, "resolve_project_target", resolve)
    status = cli.run(
        "cilium_node",
        _args(binding="/project/.ci-skills/binding.toml", dry_run=True),
    )

    assert status == 0
    assert calls == [
        (
            None,
            "/project/.ci-skills/binding.toml",
            True,
            (ENDPOINTS.KUBERNETES_AUTHORITY,),
        )
    ]
    assert json.loads(capsys.readouterr().out)["status"] == "DRY_RUN"


@pytest.mark.parametrize(
    ("json_mode", "yaml_mode", "loader"),
    ((True, False, json.loads), (False, True, yaml.safe_load)),
)
def test_node_local_cli_emits_machine_readable_ceph_reports(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    json_mode: bool,
    yaml_mode: bool,
    loader: Callable[[str], JSONObject],
) -> None:
    """Render the same Ceph collector report in JSON or YAML.

    :param monkeypatch: Pytest fixture replacing platform and collector.
    :param capsys: Pytest fixture capturing the machine report.
    :param json_mode: Whether JSON rendering is selected.
    :param yaml_mode: Whether YAML rendering is selected.
    :param loader: Parser paired with the selected output mode.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    report = {
        "schema_version": "1.0",
        "kind": "ceph_kernel",
        "status": "PASS",
        "records": [{"message": "libceph: mon0 connect error"}],
        "errors": [],
        "summary": {"record_count": 1, "error_count": 0},
    }
    _patch_collectors(monkeypatch, report)

    exit_status = cli.run(
        "ceph_kernel",
        _args(json=json_mode, yaml=yaml_mode),
    )
    captured = capsys.readouterr()
    data = loader(captured.out)

    assert exit_status == 0
    assert captured.err == ""
    assert data == report


def test_node_local_cli_returns_blocked_envelope_for_collector_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Turn collector ValueError into structured blocked JSON.

    :param monkeypatch: Pytest fixture replacing platform and collector.
    :param capsys: Pytest fixture capturing the blocked report.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    _patch_collectors(monkeypatch, ValueError("invalid_crictl_response"))

    exit_status = cli.run("cilium_node", _args(json=True))
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert exit_status == 2
    assert captured.err == ""
    assert data["kind"] == "cilium_node"
    assert data["status"] == "BLOCKED"
    assert data["errors"] == [
        {"source": "cilium_node", "reason": "invalid_crictl_response"}
    ]


def test_node_local_cli_filters_ceph_records_by_search_and_classification(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Narrow Ceph output to matching text/classification and actions.

    :param monkeypatch: Pytest fixture replacing platform and collector.
    :param capsys: Pytest fixture capturing filtered report.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    report = {
        "schema_version": "1.0",
        "kind": "ceph_kernel",
        "status": "PASS",
        "filters": {"since": "3 minutes ago", "message_regex": "libceph|rbd|ceph"},
        "records": [
            {
                "message": "libceph: mon0 connection refused",
                "classification": "connectivity",
                "action": "inspect_ceph_monitor_network",
            },
            {
                "message": "rbd0: blk_update_request: I/O error",
                "classification": "io_error",
                "action": "inspect_rbd_and_ceph_health",
            },
            {
                "message": "ceph: auth ticket denied",
                "classification": "authentication",
                "action": "inspect_ceph_client_auth",
            },
        ],
        "actions": [
            "inspect_ceph_client_auth",
            "inspect_ceph_monitor_network",
            "inspect_rbd_and_ceph_health",
        ],
        "errors": [],
        "summary": {"record_count": 3, "error_count": 0},
    }
    _patch_collectors(monkeypatch, report)

    exit_status = cli.run(
        "ceph_kernel",
        _args(search="mon0", classification="connectivity"),
    )
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert exit_status == 0
    assert captured.err == ""
    assert data["filters"]["search"] == "mon0"
    assert data["filters"]["classification"] == "connectivity"
    assert data["summary"] == {"record_count": 1, "error_count": 0}
    assert [row["message"] for row in data["records"]] == [
        "libceph: mon0 connection refused"
    ]
    assert data["actions"] == ["inspect_ceph_monitor_network"]


def test_node_local_cli_search_no_match_preserves_collection_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep PARTIAL and errors when a search removes all Cilium rows.

    :param monkeypatch: Pytest fixture replacing platform and collector.
    :param capsys: Pytest fixture capturing the filtered report.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    report = {
        "schema_version": "1.0",
        "kind": "cilium_node",
        "status": "PARTIAL",
        "records": [
            {
                "name": "cilium-agent",
                "status": "PASS",
                "findings": [{"component": "endpoint", "state": "timeout"}],
            }
        ],
        "errors": [{"source": "health", "reason": "component_unhealthy"}],
        "summary": {"record_count": 1, "error_count": 1},
    }
    _patch_collectors(monkeypatch, report)

    exit_status = cli.run("cilium_node", _args(search="no-such-peer"))
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert exit_status == 2
    assert captured.err == ""
    assert data["status"] == "PARTIAL"
    assert data["filters"] == {"search": "no-such-peer"}
    assert data["records"] == []
    assert data["errors"] == [{"source": "health", "reason": "component_unhealthy"}]
    assert data["summary"] == {"record_count": 0, "error_count": 1}


@pytest.mark.parametrize(
    ("kind", "probe_fragment"),
    (
        ("cilium_node", "Cilium status and health"),
        ("ceph_kernel", "kernel journal"),
    ),
)
def test_node_local_cli_dry_run_json_does_not_call_collectors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    probe_fragment: str,
) -> None:
    """Publish node command probe intent without invoking collectors.

    :param monkeypatch: Pytest fixture rejecting collector calls.
    :param capsys: Pytest fixture capturing dry-run JSON.
    :param kind: Cilium or Ceph node command selected.
    :param probe_fragment: Required human-readable planned probe text.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")

    def fail_if_called(
        *_args: str,
        **_kwargs: Union[str, int, bool, Path, Sequence[str], Mapping[str, str], None],
    ) -> None:
        """Abort if dry-run invokes a node-local collector.


        :param *_args: Ignored positional arguments accepted by the fake boundary.
        :param **_kwargs: Ignored keyword arguments accepted by the fake boundary.
        :returns: None; the helper records behavior through its side effects.
        """
        pytest.fail("dry-run called collector")

    monkeypatch.setattr(cli, "collect_ceph_kernel", fail_if_called, raising=False)
    monkeypatch.setattr(cli, "collect_cilium_node", fail_if_called, raising=False)

    exit_status = cli.run(kind, _args(json=True, dry_run=True))
    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert exit_status == 0
    assert data["kind"] == kind
    assert data["status"] == "DRY_RUN"
    assert any(probe_fragment in probe for probe in data["probes"])


def test_node_local_cli_dry_run_records_requested_filters(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Retain search and classification intent in dry-run output.

    :param capsys: Pytest fixture capturing the planned report.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")

    exit_status = cli.run(
        "ceph_kernel",
        _args(dry_run=True, search="rbd0", classification="io_error"),
    )
    data = json.loads(capsys.readouterr().out)

    assert exit_status == 0
    assert data["status"] == "DRY_RUN"
    assert data["filters"] == {"search": "rbd0", "classification": "io_error"}
    assert data["records"] == []


@pytest.mark.parametrize(
    ("mode", "loader"),
    (("--json", json.loads), ("--yaml", yaml.safe_load)),
)
def test_node_local_parser_invalid_args_emit_structured_stdout(
    capsys: pytest.CaptureFixture[str],
    mode: str,
    loader: Callable[[str], JSONObject],
) -> None:
    """Render invalid node options as JSON/YAML usage results.

    :param capsys: Pytest fixture capturing parser output.
    :param mode: Machine output flag selected with invalid option.
    :param loader: Parser paired with the selected output mode.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    parser = cli.parser("cilium_node")

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--unknown", mode])

    captured = capsys.readouterr()
    data = loader(captured.out)

    assert exc.value.code == 2
    assert captured.err == ""
    assert data["kind"] == "cilium_node"
    assert data["status"] == "BLOCKED"
    assert data["errors"] == [{"source": "arguments", "reason": "invalid_arguments"}]


def test_node_local_parser_invalid_classification_is_structured_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject an unknown Ceph classification in a JSON usage envelope.

    :param capsys: Pytest fixture capturing parser output.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    parser = cli.parser("ceph_kernel")

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--classification", "not-a-class", "--json"])

    captured = capsys.readouterr()
    data = json.loads(captured.out)

    assert exc.value.code == 2
    assert captured.err == ""
    assert data["kind"] == "ceph_kernel"
    assert data["status"] == "BLOCKED"
    assert data["errors"] == [{"source": "arguments", "reason": "invalid_arguments"}]


@pytest.mark.parametrize("kind", ("cilium_node", "ceph_kernel"))
def test_node_local_describe_needs_no_linux_runtime_or_credentials(
    capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """Describe node CLI contract before checking runtime or credentials.

    :param capsys: Pytest fixture capturing the described contract.
    :param kind: Cilium or Ceph node command selected.

    :returns: None; assertions in the body validate the regression.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")

    exit_status = cli.run(kind, SimpleNamespace(describe=True))
    contract = json.loads(capsys.readouterr().out)

    assert exit_status == 0
    assert contract["command"] == f"{kind}.py"
    assert contract["requires_authorities"] == [ENDPOINTS.KUBERNETES_AUTHORITY]
    assert contract["target_protocol"]


@pytest.mark.parametrize("kind", ("cilium_node", "ceph_kernel"))
def test_node_local_parser_supports_command_help_and_json_help(
    capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """Expose uniform CommandHelp human help and compact -h --json for node CLIs.

    :param capsys: Pytest fixture capturing stdout help output.
    :param kind: Cilium or Ceph node command selected.
    :returns: None; assertions verify compact JSON help and human sections.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    catalog = import_script_module("lib.python.core.catalog")
    parser = cli.parser(kind)

    assert parser.report_kind == kind
    assert parser.help_contract == catalog.describe_node(f"{kind}.py")

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["-h", "--json"])
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["schema_version"] == "1.0"
    assert payload["command"] == f"{kind}.py"
    assert payload["subcommands"] == {}
    assert "--search" in payload["options"]
    if kind == "ceph_kernel":
        assert "--classification" in payload["options"]
    else:
        assert "--classification" not in payload["options"]

    parser.requested = ()
    human_help = parser.format_help()
    assert "Summary:" in human_help
    assert "Options:" in human_help
    assert "Output modes:" in human_help


def test_node_local_parser_error_envelope_and_output_modes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Validate parser error envelope fields and output mode precedence.

    :param monkeypatch: Pytest fixture controlling TTY detection and emit spy.
    :param capsys: Pytest fixture capturing rendered parser error output.
    :returns: None; assertions verify exact fields, trailing newline, and modes.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    real_emit = cli.emit
    seen_modes: MutableSequence[str] = []

    def spy_emit(data: JSONObject, mode: str) -> str:
        """Record selected mode before delegating to the real formatter.

        :param data: Structured report payload passed to emit.
        :param mode: Selected output format mode.
        :returns: Rendered output text.
        """
        seen_modes.append(mode)
        return real_emit(data, mode)

    monkeypatch.setattr(cli, "emit", spy_emit)

    cases = (
        (True, ["--unknown", "--json"], "json"),
        (True, ["--unknown", "--json", "--yaml"], "json"),
        (True, ["--unknown", "--yaml"], "yaml"),
        (True, ["--unknown"], "human"),
        (False, ["--unknown", "--human"], "human"),
        (False, ["--unknown"], "json"),
    )
    for is_tty, argv, expected_mode in cases:
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda tty=is_tty: tty)
        p = cli.parser("cilium_node")
        with pytest.raises(SystemExit) as exc:
            p.parse_args(argv)
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out.endswith("\n")
        assert not captured.out.endswith("\n\n")
        assert seen_modes[-1] == expected_mode
        if argv == ["--unknown", "--json"]:
            payload = json.loads(captured.out)
            assert set(payload.keys()) == {
                "schema_version",
                "kind",
                "status",
                "captured_at",
                "execution_host",
                "target",
                "records",
                "errors",
                "summary",
                "safe_next_step",
            }
            assert payload["schema_version"] == "1.0"
            assert payload["kind"] == "cilium_node"
            assert payload["status"] == "BLOCKED"
            assert datetime.fromisoformat(payload["captured_at"]).tzinfo is UTC
            assert payload["execution_host"] == socket.getfqdn()
            assert payload["target"] == socket.getfqdn()
            assert payload["records"] == []
            assert payload["errors"] == [
                {"source": "arguments", "reason": "invalid_arguments"}
            ]
            assert payload["summary"] == {"record_count": 0, "error_count": 1}
            assert payload["safe_next_step"] == (
                "Check --help and correct the arguments."
            )


def test_node_local_parser_error_falls_back_to_json_on_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fall back to JSON rendering when parser error output raises RuntimeError.

    :param monkeypatch: Pytest fixture forcing YAML emit failure.
    :param capsys: Pytest fixture capturing fallback JSON output.
    :returns: None; assertions verify exact fallback call and JSON envelope.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    real_emit = cli.emit
    calls: MutableSequence[tuple[JSONObject, str]] = []

    def fail_yaml(data: JSONObject, mode: str) -> str:
        """Fail on YAML mode and delegate JSON mode to the real formatter.

        :param data: Structured parser failure report.
        :param mode: Requested output format mode.
        :returns: Rendered JSON string when mode is ``json``.
        :raises RuntimeError: When ``mode`` is ``yaml``.
        """
        calls.append((data, mode))
        if mode == "yaml":
            raise RuntimeError("yaml_unavailable")
        return real_emit(data, mode)

    monkeypatch.setattr(cli, "emit", fail_yaml)
    p = cli.parser("cilium_node")

    with pytest.raises(SystemExit) as exc:
        p.parse_args(["--unknown", "--yaml"])

    captured = capsys.readouterr()
    assert exc.value.code == 2
    assert captured.err == ""
    assert captured.out.endswith("\n")
    assert not captured.out.endswith("\n\n")
    assert len(calls) == 2
    assert calls[0][1] == "yaml"
    assert calls[1][1] == "json"
    assert calls[1][0] == calls[0][0]
    payload = json.loads(captured.out)
    assert payload["kind"] == "cilium_node"
    assert payload["status"] == "BLOCKED"
    assert payload["errors"] == [{"source": "arguments", "reason": "invalid_arguments"}]


@pytest.mark.parametrize("kind", ("cilium_node", "ceph_kernel"))
def test_node_local_parser_defines_expected_metadata_and_options(kind: str) -> None:
    """Verify parser description, epilog, option metadata, and store_true flags.

    :param kind: Diagnostic kind used to build the parser.
    :returns: None; assertions check exact parser text and flag parsing.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    p = cli.parser(kind)

    assert p.description == (
        f"Collect {kind} evidence through a selected Kubernetes target. "
        "Audience: human and agent."
    )
    assert p.epilog == (
        "Target order: --binding, CI_SKILLS_TARGET or "
        "K8S_ADMIN_DIAGNOSTICS_BINDING, ./.ci-skills/target.toml, "
        "~/.ci-skills/target.toml. Example: %(prog)s --json"
    )

    actions = {opt: act for act in p._actions for opt in act.option_strings}
    assert actions["--binding"].metavar == "PATH"
    assert (
        actions["--binding"].help
        == "project binding for target and ordered kubeconfig sources"
    )
    assert actions["--revision"].metavar == "SHA"
    assert actions["--revision"].help == "exact installed skill revision"
    assert actions["--json"].help == "print versioned JSON"
    assert actions["--yaml"].help == "print versioned YAML"
    assert actions["--human"].help == "print a human summary"
    assert actions["--dry-run"].help == "show commands without executing them"
    assert actions["--search"].metavar == "TEXT"
    assert (
        actions["--search"].help == "case-insensitive text filter over returned records"
    )
    assert actions["--describe"].help == "print the command contract as JSON"
    if kind == "ceph_kernel":
        assert (
            actions["--classification"].help
            == "return only Ceph kernel records with this classification"
        )

    assert p.parse_args(["--json"]).json is True
    assert p.parse_args(["--yaml"]).yaml is True
    assert p.parse_args(["--human"]).human is True
    assert p.parse_args(["--dry-run"]).dry_run is True
    assert p.parse_args(["--describe"]).describe is True


def test_matches_search_uses_non_ascii_json_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure record search passes ensure_ascii=False for Unicode matching.

    :param monkeypatch: Pytest fixture wrapping json.dumps.
    :returns: None; assertions check exact ensure_ascii flag and Unicode matches.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    real_dumps = cli.json.dumps
    ensure_ascii_values: MutableSequence[object] = []

    def spy_dumps(obj: object, *, ensure_ascii: bool = True) -> str:
        """Record ensure_ascii before serializing the record.

        :param obj: JSON record being serialized.
        :param ensure_ascii: Flag forwarded to json.dumps.
        :returns: Serialized JSON string.
        """
        ensure_ascii_values.append(ensure_ascii)
        return real_dumps(obj, ensure_ascii=ensure_ascii)

    monkeypatch.setattr(cli.json, "dumps", spy_dumps)

    assert cli._matches_search({"message": "café"}, "CAFÉ") is True
    assert cli._matches_search({"message": "café"}, "missing") is False
    assert ensure_ascii_values == [False, False]
    assert all(flag is False for flag in ensure_ascii_values)


def test_apply_filters_handles_classification_only_defaults_and_validation() -> None:
    """Cover classification-only filtering, missing fields, action pruning, and errors.

    :returns: None; assertions check exact filter results and TypeError messages.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")

    ceph_report = {
        "kind": "ceph_kernel",
        "filters": {"since": "3 minutes ago"},
        "records": [
            {
                "message": "libceph: mon0 timeout",
                "classification": "connectivity",
                "action": "inspect_monitor",
            },
            {
                "message": "rbd0: io error",
                "classification": "io_error",
                "action": "",
            },
            {
                "message": "rbd1: io error",
                "classification": "io_error",
                "action": 123,
            },
            {
                "message": "rbd2: io error",
                "classification": "io_error",
                "action": "inspect_rbd",
            },
        ],
        "summary": {"record_count": 4, "error_count": 0},
    }
    filtered = cli._apply_filters(ceph_report, search=None, classification="io_error")
    assert filtered["filters"] == {
        "since": "3 minutes ago",
        "classification": "io_error",
    }
    assert [row["message"] for row in filtered["records"]] == [
        "rbd0: io error",
        "rbd1: io error",
        "rbd2: io error",
    ]
    assert filtered["summary"] == {"record_count": 3, "error_count": 0}
    assert filtered["actions"] == ["inspect_rbd"]

    search_only = {
        "kind": "cilium_node",
        "records": [{"message": "mon0 healthy"}, {"message": "other"}],
        "summary": {"record_count": 2, "error_count": 0},
    }
    matched = cli._apply_filters(search_only, search="mon0", classification=None)
    assert matched["records"] == [{"message": "mon0 healthy"}]
    assert matched["summary"] == {"record_count": 1, "error_count": 0}

    minimal = {"kind": "cilium_node"}
    defaulted = cli._apply_filters(minimal, search="x", classification=None)
    assert defaulted["records"] == []
    assert defaulted["summary"] == {"record_count": 0}

    with pytest.raises(TypeError, match=r"^invalid_report_filters$"):
        cli._apply_filters({"filters": "bad"}, search="x", classification=None)
    with pytest.raises(TypeError, match=r"^invalid_report_records$"):
        cli._apply_filters({"records": "a-string"}, search="x", classification=None)
    with pytest.raises(TypeError, match=r"^invalid_report_records$"):
        cli._apply_filters({"records": 123}, search="x", classification=None)
    with pytest.raises(TypeError, match=r"^invalid_report_summary$"):
        cli._apply_filters(
            {"records": [], "summary": "bad"}, search="x", classification=None
        )


def test_node_diagnostic_run_init_and_selection_validation(
    monkeypatch: pytest.MonkeyPatch,
    target_file: Path,
) -> None:
    """Verify NodeDiagnosticRun initial state, route selection, and TargetError paths.

    :param monkeypatch: Pytest fixture overriding target resolution.
    :param target_file: Fixture target file used for resolved target provenance.
    :returns: None; assertions check initial envelope, selection output, and errors.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    target_mod = import_script_module("lib.python.core.target")

    with pytest.raises(ValueError, match=r"^unsupported_node_diagnostic$"):
        cli.NodeDiagnosticRun("unsupported", _args())

    op = cli.NodeDiagnosticRun("cilium_node", _args())
    assert op.stage == "target"
    assert set(op.data.keys()) == {
        "schema_version",
        "kind",
        "captured_at",
        "execution_host",
        "target",
        "records",
        "errors",
        "summary",
    }
    assert op.data["schema_version"] == "1.0"
    assert op.data["kind"] == "cilium_node"
    assert datetime.fromisoformat(str(op.data["captured_at"])).tzinfo is UTC
    assert op.data["execution_host"] == socket.getfqdn()
    assert op.data["target"] is None
    assert op.data["records"] == []
    assert op.data["errors"] == []
    assert op.data["summary"] == {"record_count": 0, "error_count": 0}

    loaded = replace(
        target_mod.load_target(target_file),
        source_file=target_file,
        source_kind="test",
    )
    resolve_calls: MutableSequence[
        tuple[Optional[str], Optional[str], object, Sequence[str]]
    ] = []

    def spy_resolve(
        target: Optional[str],
        binding: Optional[str],
        *,
        dry_run: object,
        required_surfaces: Sequence[str],
    ) -> Target:
        """Record target resolution parameters and return the loaded target.

        :param target: Explicit target path argument.
        :param binding: Explicit binding path argument.
        :param dry_run: Dry-run flag forwarded to target resolution.
        :param required_surfaces: Required authority tuple.
        :returns: Loaded test Target instance.
        """
        resolve_calls.append((target, binding, dry_run, required_surfaces))
        return loaded

    monkeypatch.setattr(cli, "resolve_project_target", spy_resolve)
    op_explicit = cli.NodeDiagnosticRun(
        "cilium_node", SimpleNamespace(target="/explicit/target.toml")
    )
    selection = op_explicit.selection()

    assert len(resolve_calls) == 1
    assert resolve_calls[0][0] == "/explicit/target.toml"
    assert resolve_calls[0][1] is None
    assert resolve_calls[0][2] is False
    assert resolve_calls[0][3] == (ENDPOINTS.KUBERNETES_AUTHORITY,)
    assert selection.target == loaded
    assert selection.pod == loaded.kubernetes.node_diagnostics.cilium
    assert selection.journal is None
    assert op_explicit.data["target"] == "node-a"
    assert op_explicit.data["target_file"] == str(target_file.resolve())
    assert op_explicit.data["target_source"] == "test"
    assert op_explicit.data[ENDPOINTS.KUBERNETES_AUTHORITY] == {
        "context": loaded.kubernetes.context,
        "server": loaded.kubernetes.server,
    }
    assert op_explicit.data["pod_selection"] == {
        "node": "node-a",
        "namespace": "cilium",
        "selector": "app=cilium",
        "container": "cilium-agent",
    }

    error_cases = (
        (
            "cilium_node",
            replace(loaded, source_file=None),
            r"^target_source_unresolved$",
        ),
        (
            "cilium_node",
            replace(loaded, source_kind=None),
            r"^target_source_unresolved$",
        ),
        (
            "cilium_node",
            replace(loaded, kubernetes=None),
            r"^kubernetes_target_missing$",
        ),
        (
            "cilium_node",
            replace(
                loaded, kubernetes=replace(loaded.kubernetes, node_diagnostics=None)
            ),
            r"^kubernetes\.node_diagnostics is required for node tools$",
        ),
        (
            "cilium_node",
            replace(
                loaded,
                kubernetes=replace(
                    loaded.kubernetes,
                    node_diagnostics=replace(
                        loaded.kubernetes.node_diagnostics, cilium=None
                    ),
                ),
            ),
            r"^kubernetes\.node_diagnostics\.cilium_node route is missing$",
        ),
        (
            "ceph_kernel",
            replace(
                loaded,
                kubernetes=replace(
                    loaded.kubernetes,
                    node_diagnostics=replace(
                        loaded.kubernetes.node_diagnostics, journal=None
                    ),
                ),
            ),
            r"^kubernetes\.node_diagnostics\.ceph_kernel route is missing$",
        ),
    )
    for kind, broken_target, pattern in error_cases:
        monkeypatch.setattr(
            cli,
            "resolve_project_target",
            lambda *_a, target_val=broken_target, **_kw: target_val,
        )
        with pytest.raises(target_mod.TargetError, match=pattern):
            cli.NodeDiagnosticRun(kind, _args()).selection()


@pytest.mark.parametrize(
    ("kind", "expected_probes"),
    (
        (
            "cilium_node",
            [
                "verify selected Kubernetes credential and identity",
                "kubectl get one existing Running Pod on the declared node",
                "kubectl exec without TTY to read Cilium status and health",
            ],
        ),
        (
            "ceph_kernel",
            [
                "verify selected Kubernetes credential and identity",
                "kubectl get one existing Running Pod on the declared node",
                "verify the declared host journal mount",
                "kubectl exec without TTY to read kernel journal since 3 minutes ago",
            ],
        ),
    ),
)
def test_node_diagnostic_run_plan_lists_exact_probes(
    capsys: pytest.CaptureFixture[str],
    kind: str,
    expected_probes: Sequence[str],
) -> None:
    """Verify exact planned probe text for both node diagnostic kinds.

    :param capsys: Pytest fixture capturing dry-run JSON output.
    :param kind: Diagnostic kind under test.
    :param expected_probes: Exact probe list expected in dry-run output.
    :returns: None; assertions check exact probe strings.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    status = cli.run(kind, _args(dry_run=True))
    data = json.loads(capsys.readouterr().out)

    assert status == 0
    assert data["probes"] == list(expected_probes)


@pytest.mark.parametrize("kind", ("cilium_node", "ceph_kernel"))
def test_node_diagnostic_run_collect_wires_binding_access_pod_and_collectors(
    monkeypatch: pytest.MonkeyPatch,
    target_file: Path,
    kind: str,
) -> None:
    """Verify collect passes bound targets, access gates, readers, and provenance.

    :param monkeypatch: Pytest fixture installing boundary spies.
    :param target_file: Fixture target file for expected resolved provenance.
    :param kind: Diagnostic kind under test.
    :returns: None; assertions check every call argument and merged report fields.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    target_mod = import_script_module("lib.python.core.target")
    loaded = replace(
        target_mod.load_target(target_file),
        source_file=target_file,
        source_kind="test",
    )
    bound_target = object()
    reader_sentinel = object()
    gate_payload: JSONObject = {"status": "PASS", "marker": "live"}
    evidence_payload: JSONObject = {"status": "PASS", "source": "bound"}

    bind_calls: MutableSequence[tuple[object, object]] = []
    access_calls: MutableSequence[tuple[object, object]] = []
    evidence_calls: MutableSequence[object] = []
    pod_calls: MutableSequence[tuple[object, object, object]] = []
    collector_calls: MutableSequence[tuple[object, ...]] = []

    monkeypatch.setattr(cli, "resolve_project_target", lambda *_a, **_kw: loaded)

    def spy_bind(target: object, *, revision: object = None) -> object:
        """Record target binding arguments and return a distinct sentinel.

        :param target: Unbound target passed to bind_sources.
        :param revision: Optional revision pin passed to bind_sources.
        :returns: Distinct bound target sentinel.
        """
        bind_calls.append((target, revision))
        return bound_target

    def spy_access(target: object, *, cilium: object = None) -> JSONObject:
        """Record check_access arguments and return a PASS gate.

        :param target: Bound target passed to check_access.
        :param cilium: Whether Cilium access is required.
        :returns: Passing access gate mapping.
        """
        access_calls.append((target, cilium))
        return gate_payload

    def spy_evidence(gate: object) -> JSONObject:
        """Record access_evidence input and return structured evidence.

        :param gate: Access gate returned by check_access.
        :returns: Access evidence dictionary.
        """
        evidence_calls.append(gate)
        return evidence_payload

    def spy_pod(target: object, pod: object, *, journal: object = None) -> object:
        """Record select_node_pod arguments and return a reader sentinel.

        :param target: Bound target passed to select_node_pod.
        :param pod: Selected existing-Pod route.
        :param journal: Optional journal mount route.
        :returns: Distinct Pod reader sentinel.
        """
        pod_calls.append((target, pod, journal))
        return reader_sentinel

    def spy_cilium(reader: object) -> MutableMapping[str, JSONValue]:
        """Record collect_cilium_node reader and return a fresh report.

        :param reader: Pod reader passed by collect().
        :returns: Fresh Cilium report mapping.
        """
        collector_calls.append((reader,))
        return {"kind": "cilium_node", "status": "PASS", "records": [], "errors": []}

    def spy_ceph(reader: object, directory: object) -> MutableMapping[str, JSONValue]:
        """Record collect_ceph_kernel arguments and return a fresh report.

        :param reader: Pod reader passed by collect().
        :param directory: Journal mount directory passed by collect().
        :returns: Fresh Ceph kernel report mapping.
        """
        collector_calls.append((reader, directory))
        return {"kind": "ceph_kernel", "status": "PASS", "records": [], "errors": []}

    monkeypatch.setattr(cli, "bind_sources", spy_bind)
    monkeypatch.setattr(cli, "check_access", spy_access)
    monkeypatch.setattr(cli, "access_evidence", spy_evidence)
    monkeypatch.setattr(cli, "select_node_pod", spy_pod)
    monkeypatch.setattr(cli, "collect_cilium_node", spy_cilium)
    monkeypatch.setattr(cli, "collect_ceph_kernel", spy_ceph)

    # Omit dry_run on args to verify execute() defaults to collect() without dry_run.
    op = cli.NodeDiagnosticRun(kind, SimpleNamespace(revision="abc123"))
    result = op.execute()

    assert bind_calls == [(loaded, "abc123")]
    assert access_calls == [(bound_target, kind == "cilium_node")]
    assert access_calls[0][1] is (kind == "cilium_node")
    assert evidence_calls == [gate_payload, gate_payload]
    if kind == "cilium_node":
        expected_pod = loaded.kubernetes.node_diagnostics.cilium
        expected_journal = None
        assert collector_calls == [(reader_sentinel,)]
    else:
        expected_journal = loaded.kubernetes.node_diagnostics.journal
        expected_pod = expected_journal.pod
        assert collector_calls == [(reader_sentinel, "/host-journal")]
    assert pod_calls == [(bound_target, expected_pod, expected_journal)]
    assert result["access"] == evidence_payload
    assert result["target_file"] == str(target_file.resolve())
    assert result["target_source"] == "test"
    assert result[ENDPOINTS.KUBERNETES_AUTHORITY] == {
        "context": loaded.kubernetes.context,
        "server": loaded.kubernetes.server,
    }


def test_node_diagnostic_run_collect_rejects_ceph_without_journal(
    target_file: Path,
) -> None:
    """Reject direct collect() for ceph_kernel when journal route is absent.

    :param target_file: Fixture target file providing a valid Target and Pod route.
    :returns: None; assertions verify the TargetError message.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    target_mod = import_script_module("lib.python.core.target")
    loaded = replace(
        target_mod.load_target(target_file),
        source_file=target_file,
        source_kind="test",
    )
    op = cli.NodeDiagnosticRun("ceph_kernel", _args())
    selection = cli.NodeDiagnosticSelection(
        loaded, loaded.kubernetes.node_diagnostics.journal.pod, journal=None
    )

    with pytest.raises(
        target_mod.TargetError,
        match=r"^kubernetes\.node_diagnostics\.ceph_kernel route is missing$",
    ):
        op.collect(selection)


def test_node_diagnostic_run_collect_access_and_pod_selection_failures(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify structured BLOCKED envelopes across access, pod, and collector failures.

    :param monkeypatch: Pytest fixture injecting staged failures.
    :param capsys: Pytest fixture capturing rendered BLOCKED JSON reports.
    :returns: None; assertions verify stages, access_failures, truncation, and guidance.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    node_pod = import_script_module("lib.python.core.kubernetes.node_pod")

    gate: JSONObject = {
        "status": "BLOCKED",
        "surfaces": {
            "kubernetes": {
                "status": "BLOCKED",
                "reason": "auth_failed",
                "next_step": "refresh kubeconfig",
            },
            "healthy": {
                "status": "PASS",
                "reason": "ok",
                "next_step": "none",
            },
            "malformed": "not-a-mapping",
        },
    }
    seen_gates: MutableSequence[object] = []

    def spy_evidence(value: object) -> JSONObject:
        """Record the gate passed to access_evidence.

        :param value: Access gate mapping.
        :returns: Structured evidence marker.
        """
        seen_gates.append(value)
        return {"checked": "BLOCKED"}

    monkeypatch.setattr(cli, "check_access", lambda *_a, **_kw: gate)
    monkeypatch.setattr(cli, "access_evidence", spy_evidence)

    status = cli.run("cilium_node", _args())
    data = json.loads(capsys.readouterr().out)
    assert status == 2
    assert seen_gates == [gate]
    assert data["status"] == "BLOCKED"
    assert data["access"] == {"checked": "BLOCKED"}
    assert data["access_failures"] == [
        {
            "surface": "kubernetes",
            "reason": "auth_failed",
            "safe_next_step": "refresh kubeconfig",
        }
    ]
    assert data["errors"] == [
        {"source": "access_check", "reason": "required_live_access_failed"}
    ]
    assert data["summary"] == {"record_count": 0, "error_count": 1}
    assert data["safe_next_step"] == (
        "Resolve the failed credential or authority shown in access_failures."
    )

    # Non-mapping surfaces produces an empty access_failures list without crashing.
    monkeypatch.setattr(
        cli,
        "check_access",
        lambda *_a, **_kw: {"status": "BLOCKED", "surfaces": ["bad"]},
    )
    status = cli.run("cilium_node", _args())
    data = json.loads(capsys.readouterr().out)
    assert status == 2
    assert data["access_failures"] == []

    # Pod selection failure records stage "pod_selection" and generic safe_next_step.
    monkeypatch.setattr(cli, "check_access", lambda *_a, **_kw: {"status": "PASS"})

    def fail_pod(*_args: object, **_kwargs: object) -> object:
        """Simulate a Pod selection failure.

        :param *_args: Ignored positional arguments.
        :param **_kwargs: Ignored keyword arguments.
        :returns: Never returns because it always raises.
        :raises node_pod.NodePodError: Always raised to test pod_selection reporting.
        """
        raise node_pod.NodePodError("pod_missing")

    monkeypatch.setattr(cli, "select_node_pod", fail_pod)
    status = cli.run("cilium_node", _args())
    data = json.loads(capsys.readouterr().out)
    assert status == 2
    assert data["errors"] == [{"source": "pod_selection", "reason": "pod_missing"}]
    assert data["summary"] == {"record_count": 0, "error_count": 1}
    assert data["safe_next_step"] == (
        "Correct the selected target or existing Pod route and retry."
    )

    # Collector exception reason is truncated to exactly 240 characters.
    monkeypatch.setattr(cli, "select_node_pod", lambda *_a, **_kw: object())
    _patch_collectors(monkeypatch, ValueError("x" * 260))
    status = cli.run("cilium_node", _args())
    data = json.loads(capsys.readouterr().out)
    assert status == 2
    assert data["errors"] == [{"source": "cilium_node", "reason": "x" * 240}]
    assert data["summary"] == {"record_count": 0, "error_count": 1}
    assert data["safe_next_step"] == (
        "Correct the selected target or existing Pod route and retry."
    )


def test_node_local_run_describe_yaml_preflight_and_output_modes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify sorted --describe JSON, PyYAML preflight failure, and run() modes.

    :param monkeypatch: Pytest fixture controlling imports, TTY, and emit spy.
    :param capsys: Pytest fixture capturing stdout output.
    :returns: None; assertions check exact JSON sorting, preflight, and mode selection.
    """
    cli = import_script_module("lib.python.core.kubernetes.node_local_cli")
    catalog = import_script_module("lib.python.core.catalog")

    exit_status = cli.run("cilium_node", SimpleNamespace(describe=True))
    captured = capsys.readouterr()
    assert exit_status == 0
    assert (
        captured.out
        == json.dumps(catalog.describe_node("cilium_node.py"), sort_keys=True) + "\n"
    )

    # Block PyYAML import to exercise the preflight ImportError branch.
    real_import = builtins.__import__

    def block_yaml(
        name: str,
        globals_map: Optional[Mapping[str, object]] = None,
        locals_map: Optional[Mapping[str, object]] = None,
        fromlist: Sequence[str] = (),
        level: int = 0,
    ) -> ModuleType:
        """Raise ImportError for yaml while delegating all other imports.

        :param name: Module name requested by import statement.
        :param globals_map: Caller globals mapping.
        :param locals_map: Caller locals mapping.
        :param fromlist: Symbols requested by from-import.
        :param level: Relative import level.
        :returns: Imported module object for non-yaml modules.
        :raises ImportError: Always raised when ``name`` is ``yaml``.
        """
        if name == "yaml":
            raise ImportError("no pyyaml")
        return real_import(name, globals_map, locals_map, fromlist, level)

    with monkeypatch.context() as mp:
        mp.delitem(sys.modules, "yaml", raising=False)
        mp.setattr(builtins, "__import__", block_yaml)

        exit_status = cli.run("cilium_node", _args(json=False, yaml=True))
        captured = capsys.readouterr()
        assert exit_status == 2
        payload = json.loads(captured.out)
        assert captured.out == json.dumps(payload, sort_keys=True) + "\n"
        assert payload["status"] == "BLOCKED"
        assert payload["errors"] == [
            {"source": "output", "reason": "pyyaml_unavailable"}
        ]
        assert payload["summary"] == {"record_count": 0, "error_count": 1}
        assert payload["safe_next_step"] == (
            "Install PyYAML in the project environment or use --json."
        )

        # Namespace missing yaml, search, classification, human, describe succeeds.
        exit_status = cli.run("cilium_node", SimpleNamespace(json=True, dry_run=True))
        assert exit_status == 0
        capsys.readouterr()

    # Exercise all output mode branches in run() with TTY both True and False.
    real_emit = cli.emit
    seen_modes: MutableSequence[str] = []

    def spy_emit(data: JSONObject, mode: str) -> str:
        """Record selected mode before rendering report text.

        :param data: Structured diagnostic report.
        :param mode: Selected output mode.
        :returns: Rendered output string.
        """
        seen_modes.append(mode)
        return real_emit(data, mode)

    monkeypatch.setattr(cli, "emit", spy_emit)

    mode_cases = (
        (True, SimpleNamespace(json=True, yaml=False, dry_run=True), "json"),
        (True, SimpleNamespace(json=False, yaml=True, dry_run=True), "yaml"),
        (True, SimpleNamespace(json=False, yaml=False, dry_run=True), "human"),
        (
            False,
            SimpleNamespace(json=False, yaml=False, human=True, dry_run=True),
            "human",
        ),
        (False, SimpleNamespace(json=False, yaml=False, dry_run=True), "json"),
    )
    for is_tty, ns, expected_mode in mode_cases:
        monkeypatch.setattr(cli.sys.stdout, "isatty", lambda tty=is_tty: tty)
        exit_status = cli.run("cilium_node", ns)
        captured = capsys.readouterr()
        assert exit_status == 0
        assert captured.out.endswith("\n")
        assert not captured.out.endswith("\n\n")
        assert seen_modes[-1] == expected_mode
