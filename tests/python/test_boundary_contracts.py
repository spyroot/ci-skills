"""Focused boundary regressions for shared provider contracts.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import UserList
from collections.abc import Callable, MutableMapping, Sequence
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import TYPE_CHECKING, NoReturn, Optional, Union

import pytest
import yaml
from conftest import import_script_module

ACCESS_SOURCES: ModuleType = import_script_module("lib.python.access.sources")
ACTION: ModuleType = import_script_module("lib.python.core.gitlab.gitlab_actions")
API_READ: ModuleType = import_script_module("lib.python.core.api_read")
BINARY_BUILD: ModuleType = import_script_module("lib.python.core.binary_build")
CATALOG: ModuleType = import_script_module("lib.python.core.catalog")
CLI: ModuleType = import_script_module("lib.python.core.cli")
LOGGING: ModuleType = import_script_module("lib.python.core.logging")
CLI_API: ModuleType = import_script_module("lib.python.core.cli_api")
JSON_TYPES: ModuleType = import_script_module("lib.python.core.json_types")
KUBERNETES: ModuleType = import_script_module("lib.python.core.kubernetes.kubernetes")
KUBERNETES_OBJECTS: ModuleType = import_script_module(
    "lib.python.core.kubernetes.objects"
)
READ_CLI: ModuleType = import_script_module("lib.python.core.read_cli")
READ_TOOLS: ModuleType = import_script_module("lib.python.core.read_tools")
REPORT: ModuleType = import_script_module("lib.python.core.report")
RUNTIME: ModuleType = import_script_module("lib.python.core.runtime")
STATUS: ModuleType = import_script_module("lib.python.sys.status")
TARGET: ModuleType = import_script_module("lib.python.core.target")
ENDPOINTS = import_script_module("lib.python.core.endpoints")

SECRET = "boundary-secret-value"


if TYPE_CHECKING:
    from lib.python.core.cli_api import APIError
    from lib.python.core.json_types import JSONObject
    from lib.python.core.read_tools import ReadToolError
    from lib.python.core.runtime import CommandResult
    from lib.python.core.target import Target


type ReadFailureFactory = Callable[[], Union["APIError", "ReadToolError"]]


def _kubernetes_target() -> Target:
    """Build a nonsecret Kubernetes target for service-boundary tests.

    :returns: Target selecting only the synthetic Kubernetes authority.
    """
    return TARGET.Target(
        github=None,
        gitlab=None,
        kubernetes=TARGET.KubernetesTarget(
            context="unit-context",
            server="https://api.cluster.example.test:6443",
            kubeconfig=None,
        ),
        active_surfaces=(ENDPOINTS.KUBERNETES_AUTHORITY,),
    )


def _command_result(
    stdout: str, *, returncode: int = 0, stderr: str = ""
) -> CommandResult:
    """Create one synthetic native-command result.

    :param stdout: Provider response body returned by the fake command.
    :param returncode: Native exit status assigned to the fake command.
    :param stderr: Native error text used only for classification.
    :returns: Runtime command result with a stable synthetic argv.
    """
    return RUNTIME.CommandResult(("kubectl",), returncode, stdout, stderr)


def _log_args(*, log_format: str = "json") -> argparse.Namespace:
    """Create the shared logging namespace used by CLI diagnostics.

    :param log_format: Diagnostic format requested by the test.
    :returns: Namespace carrying the logging and mode fields read by ``log_event``.
    """
    return argparse.Namespace(
        action="check",
        apply=True,
        dry_run=False,
        live_plan=False,
        log_file=None,
        log_format=log_format,
        log_level="debug",
        run_id="boundary-test",
    )


def _api_output_args() -> argparse.Namespace:
    """Create read-command output arguments for direct adapter tests.

    :returns: Namespace containing the fields read by the shared output adapter.
    """
    args = _log_args()
    args.describe = False
    args.dry_run = False
    args.live_plan = False
    return args


def test_json_model_accepts_readonly_sequences_and_rejects_non_json_values() -> None:
    """Accept immutable JSON containers while rejecting non-JSON boundaries.

    :returns: None; assertions validate the shared JSON value contract.
    """
    accepted = MappingProxyType(
        {
            "items": (
                MappingProxyType({"name": "unit"}),
                ("nested", MappingProxyType({"enabled": True})),
            )
        }
    )
    rejected: Sequence[object] = (
        b"raw-bytes",
        bytearray(b"raw-bytes"),
        {"metric": float("inf")},
        object(),
    )

    assert JSON_TYPES.is_json_value(accepted)
    for value in rejected:
        assert not JSON_TYPES.is_json_value(value)


def test_userlist_secret_fields_are_redacted_before_json_rendering() -> None:
    """Traverse custom sequences before rendering redacted report JSON.

    :returns: None; assertions validate that nested secret-named fields do not
        survive into the final rendered value.
    """
    redacted = RUNTIME.redact_tree(
        {"records": UserList([MappingProxyType({"GITLAB_TOKEN": SECRET})])}
    )
    rendered = REPORT.render_value(redacted, "json")

    assert SECRET not in rendered
    assert "[REDACTED]" in rendered


def test_kubernetes_object_reads_tuple_of_readonly_objects() -> None:
    """Accept provider arrays supplied as immutable object sequences.

    :returns: None; assertions validate object views produced from tuple items.
    """
    root = KUBERNETES_OBJECTS.KubernetesObject(
        {
            "items": (
                MappingProxyType({"metadata": MappingProxyType({"name": "alpha"})}),
                MappingProxyType({"metadata": MappingProxyType({"name": "bravo"})}),
            )
        }
    )

    assert tuple(item.name for item in root.objects("items")) == ("alpha", "bravo")


@pytest.mark.parametrize(
    "items",
    (
        "not-an-array",
        b"not-an-array",
        (1,),
        (MappingProxyType({"metadata": MappingProxyType({"name": "alpha"})}), "bad"),
    ),
)
def test_kubernetes_object_rejects_non_object_array_items(items: object) -> None:
    """Reject malformed Kubernetes object arrays with the stable item reason.

    :param items: Deliberately malformed provider value for the ``items`` field.
    :returns: None; assertions validate the stable boundary classification.
    """
    root = KUBERNETES_OBJECTS.KubernetesObject({"items": items})

    with pytest.raises(TypeError, match="invalid_item_response"):
        root.objects("items")


def test_kubernetes_apply_serializes_nested_immutable_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copy immutable manifest containers before writing the private apply file.

    :param monkeypatch: Pytest fixture replacing the native Kubernetes command.
    :returns: None; assertions validate serialization and temporary-file cleanup.
    """
    service = KUBERNETES.KubernetesService(_kubernetes_target())
    captured: MutableMapping[str, Union[str, bool]] = {}

    def command(*args: str, openshift: bool = False) -> CommandResult:
        """Capture the manifest path and return a provider object.

        :param *args: Native apply arguments supplied by ``KubernetesService``.
        :param openshift: Whether the OpenShift client was requested.
        :returns: Successful apply result containing a minimal object.
        """
        assert openshift is False
        manifest = Path(args[args.index("-f") + 1])
        captured["exists_during_command"] = manifest.exists()
        captured["manifest_path"] = str(manifest)
        captured["payload"] = manifest.read_text(encoding="utf-8")
        return _command_result('{"metadata":{"name":"unit"}}')

    document: JSONObject = MappingProxyType(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": MappingProxyType(
                {
                    "name": "unit",
                    "labels": MappingProxyType({"app": "boundary"}),
                }
            ),
            "data": MappingProxyType({"items": ("one", "two")}),
        }
    )
    monkeypatch.setattr(service, "command", command)

    result = service.apply(document)
    payload_text = captured["payload"]
    manifest_path = captured["manifest_path"]
    assert isinstance(payload_text, str)
    assert isinstance(manifest_path, str)

    decoded = JSON_TYPES.json_object(CLI_API.response_decoder().decode(payload_text))
    assert decoded["metadata"] == {"labels": {"app": "boundary"}, "name": "unit"}
    assert decoded["data"] == {"items": ["one", "two"]}
    assert result == {"metadata": {"name": "unit"}}
    assert captured["exists_during_command"] is True
    assert not Path(manifest_path).exists()


def test_kubernetes_read_returns_none_for_empty_successful_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep absent resources distinct from empty successful apply responses.

    :param monkeypatch: Pytest fixture replacing the native Kubernetes command.
    :returns: None; assertions validate ignored empty read-back output.
    """
    service = KUBERNETES.KubernetesService(_kubernetes_target())
    monkeypatch.setattr(service, "command", lambda *_args: _command_result(""))

    assert service.read("configmap", "unit", "default") is None


@pytest.mark.parametrize("outcome", ("success", "conflict", "replacement"))
def test_kubernetes_conditional_delete_transmits_uid_and_never_deletes_replacement(
    outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delete the observed UID atomically and retain concurrent replacements.

    :param outcome: Successful absence, API precondition conflict, or replacement read-back.
    :param monkeypatch: Replace only native command and read-back provider boundaries.
    """
    service = KUBERNETES.KubernetesService(_kubernetes_target())
    deletes: list[tuple[tuple[str, ...], Optional[bytes]]] = []
    reads: list[tuple[str, str, str]] = []

    def command(
        *args: str,
        openshift: bool = False,
        input_data: Optional[bytes] = None,
        timeout: Optional[float] = None,
    ) -> CommandResult:
        """Expose native discovery and enforce the API UID precondition.

        :param *args: Discovery or raw delete arguments sent to the native client.
        :param openshift: Whether the OpenShift client was selected.
        :param input_data: Native DeleteOptions sent privately through stdin.
        :param timeout: Optional remaining operation bound.
        :returns: Discovery, successful deletion, or terminal precondition conflict.
        """
        assert openshift is False
        assert timeout is None or timeout > 0
        if args[0] == "get":
            assert "--raw" in args
            assert "/api/v1" in args
            assert input_data is None
            return _command_result(
                json.dumps(
                    {
                        "resources": [
                            {
                                "name": "pods",
                                "kind": "Pod",
                                "namespaced": True,
                                "verbs": ["get", "delete"],
                            }
                        ]
                    }
                )
            )
        assert args[0] == "delete"
        deletes.append((args, input_data))
        assert len(deletes) == 1
        assert args == (
            "delete",
            "--raw",
            "/api/v1/namespaces/storage/pods/reader",
            "-f",
            "-",
        )
        assert json.loads(input_data) == {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {"uid": "observed-uid"},
            "propagationPolicy": "Foreground",
        }
        if outcome == "conflict":
            return _command_result(
                "", returncode=1, stderr="409 Conflict: UID precondition failed"
            )
        return _command_result('{"status":"Success"}')

    def read(
        kind: str, name: str, namespace: str, *, timeout: Optional[float] = None
    ) -> Optional[JSONObject]:
        """Return the original Pod before deletion and selected independent read-back.

        :param kind: Kind selected for the conditional operation.
        :param name: Exact selected resource name.
        :param namespace: Original selected namespace.
        :param timeout: Optional remaining provider command bound.
        :returns: Original UID, replacement UID, or independently observed absence.
        """
        assert (kind.casefold(), name, namespace) == ("pod", "reader", "storage")
        assert timeout is None or timeout > 0
        reads.append((kind, name, namespace))
        assert len(reads) <= 2
        if not deletes:
            return {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": name,
                    "namespace": namespace,
                    "uid": "observed-uid",
                },
            }
        return (
            {"metadata": {"uid": "replacement-uid"}}
            if outcome == "replacement"
            else None
        )

    monkeypatch.setattr(service, "command", command)
    monkeypatch.setattr(service, "read", read)
    if outcome == "success":
        service.delete("Pod", "reader", "storage", expected_uid="observed-uid")
        assert reads
    else:
        with pytest.raises(KUBERNETES.KubernetesError):
            service.delete("Pod", "reader", "storage", expected_uid="observed-uid")
    assert len(deletes) == 1


@pytest.mark.parametrize(
    ("operation", "stdout", "returncode", "stderr", "reason"),
    (
        ("apply", "", 0, "", "invalid_json"),
        ("read", "", 1, "", "command_failed"),
        ("apply", "", 1, "", "command_failed"),
        ("read", "{", 0, "", "invalid_json"),
        ("apply", '{"value": NaN}', 0, "", "invalid_json"),
        ("read", '{"value": 1, "value": 2}', 0, "", "invalid_json"),
        ("read", "[]", 0, "", "invalid_object_response"),
        ("apply", "null", 0, "", "invalid_object_response"),
        ("apply", '"text"', 0, "", "invalid_object_response"),
    ),
)
def test_kubernetes_read_and_apply_classify_invalid_provider_responses(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    stdout: str,
    returncode: int,
    stderr: str,
    reason: str,
) -> None:
    """Classify malformed native response shapes without leaking provider text.

    :param monkeypatch: Pytest fixture replacing the native Kubernetes command.
    :param operation: Service method exercised by this case.
    :param stdout: Native standard output returned by the fake command.
    :param returncode: Native exit status returned by the fake command.
    :param stderr: Native standard error returned by the fake command.
    :param reason: Stable ``KubernetesError`` reason expected by the test.
    :returns: None; assertions validate the shared object-response boundary.
    """
    service = KUBERNETES.KubernetesService(_kubernetes_target())
    monkeypatch.setattr(
        service,
        "command",
        lambda *_args: _command_result(stdout, returncode=returncode, stderr=stderr),
    )

    with pytest.raises(KUBERNETES.KubernetesError, match=reason):
        if operation == "read":
            service.read("configmap", "unit", "default")
        else:
            service.apply(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": "unit"},
                }
            )


def test_token_source_exports_selected_file_with_empty_clear_set(
    tmp_path: Path,
) -> None:
    """Export a selected file credential even when no ambient names are cleared.

    :param tmp_path: Scratch directory receiving the synthetic token file.
    :returns: None; assertions validate selected-token environment binding.
    """
    token_file = tmp_path / "selected.token"
    token_file.write_text("selected-token\n", encoding="utf-8")

    source = ACCESS_SOURCES._token_source(
        token_file, ("SELECTED_TOKEN",), "native-store", clear_names=()
    )

    assert source.reference == f"file:{token_file.resolve()}"
    assert source.environment == {"SELECTED_TOKEN": "selected-token"}


def test_token_source_keeps_selected_environment_when_clearing_disjoint_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Export the chosen environment credential while clearing another name.

    :param monkeypatch: Pytest fixture setting the selected environment token.
    :returns: None; assertions validate selected and cleared variable handling.
    """
    monkeypatch.setenv("SELECTED_TOKEN", "selected-token")

    source = ACCESS_SOURCES._token_source(
        None, ("SELECTED_TOKEN",), "native-store", clear_names=("OTHER_TOKEN",)
    )

    assert source.reference == "env:SELECTED_TOKEN"
    assert source.environment == {
        "OTHER_TOKEN": None,
        "SELECTED_TOKEN": "selected-token",
    }


def test_token_source_native_store_exports_no_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Leave native credential-store selection credential-free.

    :param monkeypatch: Pytest fixture removing the accepted environment name.
    :returns: None; assertions validate the no-selection child environment.
    """
    monkeypatch.delenv("SELECTED_TOKEN", raising=False)

    source = ACCESS_SOURCES._token_source(
        None, ("SELECTED_TOKEN",), "native-store", clear_names=("OTHER_TOKEN",)
    )

    assert source.reference == "native-store"
    assert source.environment == {"OTHER_TOKEN": None}


def test_token_selection_names_the_source_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Choose file, then variable, then store without reading a token value.

    A dry run reports this choice, so an absent file and an empty variable are
    still named; ``_token_source`` rejects them when it reads the token.

    :param tmp_path: Scratch directory holding no token file.
    :param monkeypatch: Pytest fixture setting and removing the variable.
    :returns: None; assertions compare each choice with its reference.
    """
    absent = tmp_path / "absent.token"
    names = ("SELECTED_TOKEN", "OTHER_TOKEN")
    monkeypatch.setenv("OTHER_TOKEN", "")
    monkeypatch.delenv("SELECTED_TOKEN", raising=False)
    choose = ACCESS_SOURCES.TokenSelection.choose

    assert choose(absent, names, "native-store") == ACCESS_SOURCES.TokenSelection(
        f"file:{absent.resolve()}", "SELECTED_TOKEN"
    )
    assert choose(None, names, "native-store") == ACCESS_SOURCES.TokenSelection(
        "env:OTHER_TOKEN", "OTHER_TOKEN"
    )
    monkeypatch.delenv("OTHER_TOKEN")
    assert choose(None, names, "native-store") == ACCESS_SOURCES.TokenSelection(
        "native-store", None
    )


def test_token_source_rejects_the_empty_selected_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse an empty selected variable instead of falling back to the next one.

    :param monkeypatch: Pytest fixture setting an empty and a nonempty variable.
    :returns: None; assertions verify the refusal reason.
    """
    monkeypatch.setenv("SELECTED_TOKEN", "")
    monkeypatch.setenv("OTHER_TOKEN", "other-token")
    target = import_script_module("lib.python.core.target")

    with pytest.raises(target.TargetError, match="SELECTED_TOKEN is empty"):
        ACCESS_SOURCES._token_source(
            None, ("SELECTED_TOKEN", "OTHER_TOKEN"), "native-store"
        )


def test_log_settings_binding_is_scoped_and_restorable() -> None:
    """Bind parsed log options for code below the parser and restore the previous ones.

    The autouse ``isolated_log_settings`` fixture starts every test with an empty
    binding; this test checks binding, rebinding by a parser, and restoring.

    :returns: None; assertions verify each binding state.
    """
    assert vars(LOGGING.bound_log_settings()) == {}
    first = _log_args(log_format="text")
    token = LOGGING.bind_log_settings(first)
    assert LOGGING.bound_log_settings() is first
    parsed = READ_CLI.build_api_parser().parse_args(
        [
            "check",
            "--provider",
            ENDPOINTS.GITLAB_AUTHORITY,
            "--log-format",
            "json",
            "--run-id",
            "unit",
        ]
    )
    assert LOGGING.bound_log_settings() is parsed
    assert LOGGING.bound_log_settings().run_id == "unit"
    LOGGING.unbind_log_settings(token)
    assert vars(LOGGING.bound_log_settings()) == {}


def test_log_event_derives_error_level_and_rejects_empty_explicit_level(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Derive severity from status while rejecting an empty explicit level.

    :param capsys: Pytest fixture capturing diagnostic output.
    :returns: None; assertions validate logging severity behavior.
    """
    args = _log_args()

    LOGGING.log_event(
        args, "boundary", "result", STATUS.BLOCKED, level=None, persist=False
    )
    record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(capsys.readouterr().err)
    )

    assert record["level"] == "error"
    with pytest.raises(KeyError):
        LOGGING.log_event(
            args, "boundary", "result", STATUS.PASS, level="", persist=False
        )


def test_load_target_reports_malformed_https_authority(tmp_path: Path) -> None:
    """Translate malformed URL authority parsing into ``TargetError``.

    :param tmp_path: Scratch directory receiving the invalid target file.
    :returns: None; assertions validate the public target error boundary.
    """
    target_file = tmp_path / "target.toml"
    target_file.write_text(
        f'[{ENDPOINTS.GITLAB_AUTHORITY}]\nurl = "https://["\n', encoding="utf-8"
    )

    with pytest.raises(TARGET.TargetError, match="invalid authority"):
        TARGET.load_target(target_file, required_surfaces=(ENDPOINTS.GITLAB_AUTHORITY,))


@pytest.mark.parametrize(
    ("failure_factory", "expected_diagnostic", "expected_exit"),
    (
        (
            lambda: READ_TOOLS.ReadToolError("transport", READ_TOOLS.ReadExit.BLOCKED),
            "transport",
            READ_TOOLS.ReadExit.BLOCKED,
        ),
        (
            lambda: CLI_API.APIError("transport"),
            "CONNECTIVITY_FAILED",
            READ_TOOLS.ReadExit.BLOCKED,
        ),
    ),
)
def test_read_cli_maps_only_api_error_classifications(
    capsys: pytest.CaptureFixture[str],
    failure_factory: ReadFailureFactory,
    expected_diagnostic: str,
    expected_exit: int,
) -> None:
    """Keep literal tool errors distinct from mapped API classifications.

    :param capsys: Pytest fixture capturing the adapter diagnostic stream.
    :param failure_factory: Factory returning the exception raised by the operation.
    :param expected_diagnostic: Public diagnostic expected after classification.
    :param expected_exit: Exit class returned by the shared output adapter.
    :returns: None; assertions validate error mapping and log classification.
    """
    args = _api_output_args()

    def operation() -> NoReturn:
        """Raise the selected read-command failure.

        :raises APIError: If the factory selects a classified provider failure.
        :raises ReadToolError: If the factory selects a literal read-tool failure.
        """  # noqa: DOC503 - The selected failure is the subject of the test.
        raise failure_factory()

    exit_code = READ_CLI._output(args, "bin/ci-api", operation, READ_CLI.ApiOutput.JSON)
    stderr = capsys.readouterr().err
    log_line, diagnostic_line = stderr.splitlines()
    record = JSON_TYPES.json_object(CLI_API.response_decoder().decode(log_line))

    assert exit_code == expected_exit
    assert record["error_class"] == "transport"
    assert diagnostic_line == f"ci-api: {expected_diagnostic}"


def test_action_plan_public_uses_canonical_body_digest() -> None:
    """Digest immutable action bodies through the shared canonical JSON encoder.

    :returns: None; assertions validate public body and plan fingerprints.
    """
    body: JSONObject = MappingProxyType(
        {
            "tag_list": ("linux", "k8s"),
            "metadata": MappingProxyType({"locked": False}),
        }
    )
    plan = ACTION.ActionPlan(
        kind="gitlab_runner",
        operation="create",
        origin="https://gitlab.example.test",
        target_kind="project",
        target_reference="team/repo",
        target_file="/selected/target.toml",
        target_source="env:CI_SKILLS_TARGET",
        body=body,
        revision="a" * 40,
    )

    public = plan.public()

    assert public["body_sha256"] == REPORT.plan_digest(body)
    assert public["plan_digest"] == plan.digest
    assert public["requested_tags"] == ["linux", "k8s"]


@pytest.mark.parametrize(
    ("failure_factory", "expected_code", "expected_error", "expected_reason", "hint"),
    (
        (
            lambda: CLI_API.APIError("provider_404"),
            READ_TOOLS.ReadExit.BLOCKED,
            "RESOURCE_NOT_FOUND",
            "provider_404",
            f"{ENDPOINTS.GITLAB_TARGET_OPTION} {'|'.join(ENDPOINTS.GITLAB_SELECTORS)}",
        ),
        (
            lambda: CLI_API.APIError("authentication"),
            READ_TOOLS.ReadExit.BLOCKED,
            "AUTHORIZATION_FAILED",
            "authentication",
            "ci-api check",
        ),
        (
            lambda: CLI_API.APIError("authorization"),
            READ_TOOLS.ReadExit.BLOCKED,
            "AUTHORIZATION_FAILED",
            "authorization",
            "ci-api check",
        ),
        (
            lambda: CLI_API.APIError("response_too_large"),
            READ_TOOLS.ReadExit.DATA,
            "response_too_large",
            "response_too_large",
            "--field / --lines",
        ),
        (
            lambda: TARGET.TargetError("credential_file_unavailable"),
            READ_TOOLS.ReadExit.MISSING,
            "credential_file_unavailable",
            "credential_file_unavailable",
            "--token-file",
        ),
        (
            lambda: TARGET.TargetError("credential_file_invalid"),
            READ_TOOLS.ReadExit.DATA,
            "credential_file_invalid",
            "credential_file_invalid",
            "--token-file",
        ),
        (
            lambda: READ_TOOLS.ReadToolError("bad usage", READ_TOOLS.ReadExit.USAGE),
            READ_TOOLS.ReadExit.USAGE,
            "bad usage",
            "bad usage",
            "Run ci-api --help or --describe --json to verify required flags.",
        ),
        (
            lambda: RuntimeError("unexpected"),
            READ_TOOLS.ReadExit.BLOCKED,
            "RuntimeError",
            "RuntimeError",
            "stderr",
        ),
    ),
)
def test_read_cli_emits_structured_json_failure_on_stdout(
    capsys: pytest.CaptureFixture[str],
    failure_factory: ReadFailureFactory,
    expected_code: int,
    expected_error: str,
    expected_reason: str,
    hint: str,
) -> None:
    """Emit valid BLOCKED JSON on stdout on failure so piped JSON parsers never hit EOF."""
    args = _api_output_args()

    def operation() -> NoReturn:
        raise failure_factory()

    exit_code = READ_CLI._output(args, "bin/ci-api", operation, READ_CLI.ApiOutput.JSON)
    captured = capsys.readouterr()

    assert exit_code == expected_code
    payload = JSON_TYPES.json_object(CLI_API.response_decoder().decode(captured.out))
    assert payload["schema_version"] == "1.0"
    assert payload["kind"] == "ci_api"
    assert payload["status"] == "BLOCKED"
    assert payload["error"] == expected_error
    assert payload["reason"] == expected_reason
    assert payload["exit_code"] == int(expected_code)
    assert hint in str(payload["safe_next_step"])
    assert captured.err.splitlines()[-1] == f"ci-api: {expected_error}"


def test_read_cli_text_mode_failure_keeps_stdout_empty(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Do not write JSON into stdout when caller explicitly selected text mode."""
    args = _api_output_args()

    def operation() -> NoReturn:
        raise CLI_API.APIError("provider_404")

    exit_code = READ_CLI._output(args, "bin/ci-api", operation, READ_CLI.ApiOutput.TEXT)
    captured = capsys.readouterr()

    assert exit_code == READ_TOOLS.ReadExit.BLOCKED
    assert captured.out == ""
    assert captured.err.splitlines()[-1] == "ci-api: RESOURCE_NOT_FOUND"


def _api_verb_choice() -> str:
    """Render the API parser's own verb choices in usage form.

    :returns: The positional ``action`` choices of ``build_api_parser``, braced.
    """
    action = next(
        item for item in READ_CLI.build_api_parser()._actions if item.dest == "action"
    )
    return "{" + ",".join(action.choices) + "}"


def _api_value_option() -> str:
    """Pick a hyphenated catalogue option that the API parser stores as a typed value.

    :returns: The first such option string in parser order.
    """
    options = JSON_TYPES.json_object(CATALOG.describe("bin/ci-api")["options"])
    return next(
        name
        for item in READ_CLI.build_api_parser()._actions
        if isinstance(item, argparse._StoreAction) and item.type is not None
        for name in item.option_strings
        if name in options and "-" in name.removeprefix("--")
    )


def _api_usage_record(
    capsys: pytest.CaptureFixture[str], argv: Sequence[str]
) -> JSONObject:
    """Run ``api_main`` to its usage failure and decode the stdout record.

    :param capsys: Pytest stream capture.
    :param argv: Arguments that leave a required input absent.
    :returns: Decoded blocked record.
    """
    with pytest.raises(SystemExit) as exc:
        READ_CLI.api_main(list(argv))
    assert exc.value.code == READ_TOOLS.ReadExit.USAGE
    out = capsys.readouterr().out
    if "--yaml" in argv:
        return JSON_TYPES.json_object(yaml.safe_load(out))
    return JSON_TYPES.json_object(CLI_API.response_decoder().decode(out))


def test_read_cli_api_usage_failure_names_missing_inputs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Name the absent verb and catalogue-required options in the blocked record."""
    contract = CATALOG.describe("bin/ci-api")
    verbs = JSON_TYPES.json_object(contract["subcommands"])
    verb_choice = _api_verb_choice()
    assert verb_choice == "{" + ",".join(verbs) + "}"
    provider = next(iter(READ_CLI.GitProvider)).value
    required = list(JSON_TYPES.json_strings(contract["required_options"]))
    cases: list[tuple[list[str], list[str]]] = [
        ([], [verb_choice, *required]),
        (["--provider", provider], [verb_choice]),
    ]
    for verb, entry in verbs.items():
        verb_required = JSON_TYPES.json_object(entry)["required_options"]
        cases.append(([verb], list(JSON_TYPES.json_strings(verb_required))))
    for argv, expected in cases:
        for output in ("--json", "--yaml"):
            record = _api_usage_record(capsys, [*argv, output])
            assert record[READ_CLI.MISSING_FIELD] == expected
            assert record["status"] == STATUS.BLOCKED
            assert record["error"] == READ_TOOLS.ERROR_INVALID_ARGUMENTS
            assert record["reason"] == READ_TOOLS.REASON_INVALID_ARGUMENTS
            assert record["exit_code"] == int(READ_TOOLS.ReadExit.USAGE)


def test_read_cli_api_usage_failure_maps_hyphenated_options_to_arguments(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read a hyphenated required option from its argparse destination."""
    real_describe = READ_CLI.describe
    verb_choice = _api_verb_choice()
    option = _api_value_option()

    def describe(script: str) -> JSONObject:
        """Return the API contract with one hyphenated required option.

        :param script: Catalogue command path.
        :returns: The real contract with ``required_options`` replaced.
        """
        return {**real_describe(script), "required_options": [option]}

    monkeypatch.setattr(READ_CLI, "describe", describe)
    absent = _api_usage_record(capsys, ["--json"])
    assert absent[READ_CLI.MISSING_FIELD] == [verb_choice, option]
    present = _api_usage_record(capsys, [option, "token.txt", "--json"])
    assert present[READ_CLI.MISSING_FIELD] == [verb_choice]


def test_read_cli_api_usage_failure_names_options_without_a_destination(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report a required option that the parser never declared instead of failing."""
    real_describe = READ_CLI.describe
    unbound = _api_value_option() + "-unbound"
    parser = READ_CLI.build_api_parser()
    assert unbound not in parser._option_string_actions

    def describe(script: str) -> JSONObject:
        """Return the API contract with one required option the parser lacks.

        :param script: Catalogue command path.
        :returns: The real contract with ``required_options`` replaced.
        """
        return {**real_describe(script), "required_options": [unbound]}

    monkeypatch.setattr(READ_CLI, "describe", describe)
    record = _api_usage_record(capsys, ["--json"])
    assert record[READ_CLI.MISSING_FIELD] == [_api_verb_choice(), unbound]


def test_read_cli_api_usage_failure_without_required_options_names_only_the_verb(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Treat a contract with no ``required_options`` as requiring no option."""
    real_describe = READ_CLI.describe

    def describe(script: str) -> JSONObject:
        """Return the API contract without its top-level ``required_options``.

        :param script: Catalogue command path.
        :returns: The real contract with ``required_options`` removed.
        """
        contract = dict(real_describe(script))
        del contract["required_options"]
        return contract

    monkeypatch.setattr(READ_CLI, "describe", describe)
    assert None not in JSON_TYPES.json_object(describe("bin/ci-api")["subcommands"])
    record = _api_usage_record(capsys, ["--json"])
    assert record[READ_CLI.MISSING_FIELD] == [_api_verb_choice()]


def test_read_cli_argument_errors_omit_missing_inputs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Keep the blocked record unchanged when argparse rejects an argument."""
    parser = READ_CLI.build_api_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--unknown-flag", "--json"])
    record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(capsys.readouterr().out)
    )
    assert READ_CLI.MISSING_FIELD not in record


def test_read_cli_argument_error_respects_requested_output_mode(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Emit structured JSON on argument errors unless text output was selected."""
    parser = READ_CLI.build_api_parser()
    with pytest.raises(SystemExit) as exc_json:
        parser.parse_args(["get", "--unknown-flag"])
    assert exc_json.value.code == READ_TOOLS.ReadExit.USAGE
    captured_json = capsys.readouterr()
    payload = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(captured_json.out)
    )
    assert payload["status"] == "BLOCKED"
    assert payload["error"] == "INVALID_ARGUMENTS"
    assert payload["reason"] == "invalid_arguments"
    assert payload["exit_code"] == int(READ_TOOLS.ReadExit.USAGE)
    assert "ci-api: invalid arguments" in captured_json.err

    for text_argv in (
        ["get", "--output", "text", "--unknown-flag"],
        ["get", "--output=text", "--unknown-flag"],
    ):
        parser_text = READ_CLI.build_api_parser()
        with pytest.raises(SystemExit) as exc_text:
            parser_text.parse_args(text_argv)
        assert exc_text.value.code == READ_TOOLS.ReadExit.USAGE
        assert capsys.readouterr().out == ""


def test_read_cli_yaml_failure_degrades_gracefully_without_pyyaml(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A YAML render error during failure emission never masks exit code or stderr."""
    args = _api_output_args()

    def fail_render(*_args: object, **_kwargs: object) -> NoReturn:
        raise ImportError("PyYAML unavailable")

    def operation() -> NoReturn:
        raise CLI_API.APIError("provider_404")

    monkeypatch.setattr(READ_CLI, "render_value", fail_render)
    exit_code = READ_CLI._output(args, "bin/ci-api", operation, READ_CLI.ApiOutput.YAML)
    captured = capsys.readouterr()

    assert exit_code == READ_TOOLS.ReadExit.BLOCKED
    assert captured.out == ""
    assert captured.err.splitlines()[-1] == "ci-api: RESOURCE_NOT_FOUND"


@pytest.mark.parametrize(
    ("requested", "expected"),
    (
        ([], API_READ.ApiOutput.JSON),
        (["--yaml"], API_READ.ApiOutput.YAML),
        (["--yaml", "--output=text"], API_READ.ApiOutput.YAML),
        (["--output=text"], API_READ.ApiOutput.TEXT),
        (["--output", "text"], API_READ.ApiOutput.TEXT),
        (["get", "--output", "text"], API_READ.ApiOutput.TEXT),
        (["--output"], API_READ.ApiOutput.JSON),
        (["text", "--output"], API_READ.ApiOutput.JSON),
        (["--output", "json"], API_READ.ApiOutput.JSON),
        (["--output", "json", "text"], API_READ.ApiOutput.JSON),
        (["--output=json"], API_READ.ApiOutput.JSON),
    ),
)
def test_read_cli_requested_read_output_detects_mode_and_boundaries(
    requested: Sequence[str], expected: object
) -> None:
    """Resolve raw CLI flags into JSON, YAML, or text output without index errors."""
    assert READ_CLI._requested_read_output(requested) is expected


@pytest.mark.parametrize(
    ("reason", "code", "program", "expected"),
    (
        (
            "invalid_arguments",
            READ_TOOLS.ReadExit.USAGE,
            "ci-binary-build",
            "Run ci-binary-build --help or --describe --json to verify required flags.",
        ),
        (
            "provider_404",
            READ_TOOLS.ReadExit.USAGE,
            "ci-api",
            "Run ci-api --help or --describe --json to verify required flags.",
        ),
        (
            "provider_404",
            READ_TOOLS.ReadExit.BLOCKED,
            "ci-api",
            (
                "Verify the endpoint path, project ID, and target selection "
                f"({ENDPOINTS.GITLAB_TARGET_OPTION} "
                f"{'|'.join(ENDPOINTS.GITLAB_SELECTORS)} or --host)."
            ),
        ),
        (
            "authentication",
            READ_TOOLS.ReadExit.BLOCKED,
            "ci-api",
            (
                "Verify credentials with ci-api check --provider <provider> "
                "or select the right target."
            ),
        ),
        (
            "authorization",
            READ_TOOLS.ReadExit.BLOCKED,
            "ci-api",
            (
                "Verify credentials with ci-api check --provider <provider> "
                "or select the right target."
            ),
        ),
        (
            "credential_file_unavailable",
            READ_TOOLS.ReadExit.MISSING,
            "ci-api",
            "Provide a readable --token-file or fix the configured target.toml.",
        ),
        (
            "credential_file_invalid",
            READ_TOOLS.ReadExit.DATA,
            "ci-api",
            "Provide a readable --token-file or fix the configured target.toml.",
        ),
        (
            "response_too_large",
            READ_TOOLS.ReadExit.DATA,
            "ci-api",
            "Narrow the endpoint query or select a smaller --field / --lines range.",
        ),
        (
            "transport",
            READ_TOOLS.ReadExit.BLOCKED,
            "ci-binary-build",
            "Inspect stderr details or run ci-binary-build --help.",
        ),
    ),
)
def test_read_cli_failure_next_step_returns_exact_hints(
    reason: str, code: int, program: str, expected: str
) -> None:
    """Return exact, secret-free recovery hints for every read failure branch."""
    assert READ_CLI._failure_next_step(reason, code, program) == expected


def test_read_cli_write_structured_failure_formats_json_yaml_and_truncates(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Emit compact sanitized JSON or YAML failure envelopes and ignore text mode."""
    long_error = "e" * 260 + "\nignored"
    long_reason = "r" * 180 + "\nignored"
    expected_payload = {
        "schema_version": "1.0",
        "kind": "ci_api",
        "status": STATUS.BLOCKED,
        "error": "e" * 240,
        "reason": "r" * 160,
        "exit_code": 65,
        "safe_next_step": "next step",
    }

    READ_CLI._write_structured_failure(
        API_READ.ApiOutput.JSON,
        kind="ci_api",
        error=long_error,
        reason=long_reason,
        code=READ_TOOLS.ReadExit.DATA,
        safe_next_step="next step",
    )
    out_json = capsys.readouterr().out
    assert out_json == REPORT.render_value(
        expected_payload, API_READ.ApiOutput.JSON, compact=True
    )
    assert len(out_json.splitlines()) == 1
    decoded = JSON_TYPES.json_object(CLI_API.response_decoder().decode(out_json))
    assert decoded == expected_payload
    assert type(decoded["exit_code"]) is int

    READ_CLI._write_structured_failure(
        API_READ.ApiOutput.YAML,
        kind="ci_api",
        error="RESOURCE_NOT_FOUND",
        reason="provider_404",
        code=READ_TOOLS.ReadExit.BLOCKED,
        safe_next_step="check host",
    )
    out_yaml = capsys.readouterr().out
    expected_yaml = {
        "schema_version": "1.0",
        "kind": "ci_api",
        "status": STATUS.BLOCKED,
        "error": "RESOURCE_NOT_FOUND",
        "reason": "provider_404",
        "exit_code": 69,
        "safe_next_step": "check host",
    }
    assert out_yaml == REPORT.render_value(
        expected_yaml, API_READ.ApiOutput.YAML, compact=True
    )
    assert yaml.safe_load(out_yaml) == expected_yaml

    READ_CLI._write_structured_failure(
        API_READ.ApiOutput.TEXT,
        kind="ci_api",
        error="RESOURCE_NOT_FOUND",
        reason="provider_404",
        code=READ_TOOLS.ReadExit.BLOCKED,
        safe_next_step="check host",
    )
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "exc_factory",
    (
        lambda: ImportError("no yaml"),
        lambda: OSError("broken pipe"),
        lambda: RuntimeError("render failed"),
        lambda: TypeError("bad type"),
        lambda: ValueError("bad value"),
    ),
)
def test_read_cli_write_structured_failure_suppresses_render_errors(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Callable[[], Exception],
) -> None:
    """Suppress documented serialization and stream errors during failure emission."""

    def fail_render(*_args: object, **_kwargs: object) -> NoReturn:
        raise exc_factory()

    monkeypatch.setattr(READ_CLI, "render_value", fail_render)
    READ_CLI._write_structured_failure(
        API_READ.ApiOutput.JSON,
        kind="ci_api",
        error="ERR",
        reason="reason",
        code=READ_TOOLS.ReadExit.BLOCKED,
        safe_next_step="step",
    )
    assert capsys.readouterr().out == ""


def test_read_cli_argument_parser_error_yaml_and_fallback_kind(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Use fallback kind when unset and emit YAML argument failures with usage text."""
    custom = READ_CLI.ReadArgumentParser(prog="custom-read")
    with pytest.raises(SystemExit) as exc_custom:
        custom.parse_args(["--unknown"])
    assert exc_custom.value.code == READ_TOOLS.ReadExit.USAGE
    captured_custom = capsys.readouterr()
    payload = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(captured_custom.out)
    )
    assert payload == {
        "schema_version": "1.0",
        "kind": "arguments",
        "status": STATUS.BLOCKED,
        "error": "INVALID_ARGUMENTS",
        "reason": "invalid_arguments",
        "exit_code": int(READ_TOOLS.ReadExit.USAGE),
        "safe_next_step": "Run custom-read --help or --describe --json to verify required flags.",
    }
    assert captured_custom.err.startswith("usage: custom-read")
    assert captured_custom.err.endswith("custom-read: invalid arguments; see --help\n")

    api_parser = READ_CLI.build_api_parser()
    with pytest.raises(SystemExit) as exc_yaml:
        api_parser.parse_args(["--yaml", "--unknown"])
    assert exc_yaml.value.code == READ_TOOLS.ReadExit.USAGE
    captured_yaml = capsys.readouterr()
    assert yaml.safe_load(captured_yaml.out) == {
        "schema_version": "1.0",
        "kind": "ci_api",
        "status": STATUS.BLOCKED,
        "error": "INVALID_ARGUMENTS",
        "reason": "invalid_arguments",
        "exit_code": int(READ_TOOLS.ReadExit.USAGE),
        "safe_next_step": "Run ci-api --help or --describe --json to verify required flags.",
    }
    assert captured_yaml.err.startswith("usage: ci-api")
    assert captured_yaml.err.endswith("ci-api: invalid arguments; see --help\n")


def test_read_cli_parsers_configure_options_defaults_and_exclusivity() -> None:
    """Configure API and binary-build parsers with exact defaults, types, and groups."""
    api_contract = CATALOG.describe("bin/ci-api")
    api_parser = READ_CLI.build_api_parser()
    assert api_parser.prog == "ci-api"
    assert api_parser.report_kind == api_contract["report_kind"]
    assert api_parser.help_contract == api_contract

    api_defaults = api_parser.parse_args([])
    assert api_defaults.action is None
    assert api_defaults.provider is None
    assert api_defaults.host is None
    assert api_defaults.gitlab is None
    assert api_defaults.gitlab_profile is None
    assert api_defaults.token_file is None
    assert api_defaults.endpoint is None
    assert api_defaults.field is None
    assert api_defaults.decode_base64 is False
    assert api_defaults.lines is None
    assert api_defaults.paginate is False
    assert api_defaults.output is API_READ.ApiOutput.JSON
    assert api_defaults.json is False
    assert api_defaults.yaml is False
    assert api_defaults.describe is False
    assert api_defaults.dry_run is False
    assert api_defaults.log_format == "text"
    assert api_defaults.log_level == "info"
    assert api_defaults.log_file is None
    assert api_defaults.run_id is None

    api_full = api_parser.parse_args(
        [
            "get",
            "--provider",
            "gitlab",
            "--host",
            "gitlab.example.test",
            ENDPOINTS.GITLAB_TARGET_OPTION,
            "private",
            CATALOG.GITLAB_PROFILE_OPTION,
            "ops",
            "--token-file",
            "/tmp/tok",
            "--endpoint",
            "user",
            "--field",
            "content",
            "--decode-base64",
            "--lines",
            "1:5",
            "--paginate",
            "--output",
            "text",
            "--describe",
            "--dry-run",
            "--log-format",
            "json",
            "--log-level",
            "debug",
            "--log-file",
            "/tmp/run.log",
            "--run-id",
            "r-1",
        ]
    )
    assert api_full.action == "get"
    assert api_full.provider == "gitlab"
    assert api_full.host == "gitlab.example.test"
    assert api_full.gitlab == "private"
    assert api_full.gitlab_profile == "ops"
    assert api_full.token_file == Path("/tmp/tok")
    assert isinstance(api_full.token_file, Path)
    assert api_full.endpoint == "user"
    assert api_full.field == "content"
    assert api_full.decode_base64 is True
    assert api_full.lines == "1:5"
    assert api_full.paginate is True
    assert api_full.output is API_READ.ApiOutput.TEXT
    assert api_full.describe is True
    assert api_full.dry_run is True
    assert api_full.log_format == "json"
    assert api_full.log_level == "debug"
    assert api_full.log_file == "/tmp/run.log"
    assert api_full.run_id == "r-1"

    api_github = api_parser.parse_args(["check", "--provider", "github", "--json"])
    assert api_github.action == "check"
    assert api_github.provider == "github"
    assert api_github.json is True
    assert api_github.yaml is False
    assert api_parser.parse_args(["--yaml"]).yaml is True
    assert api_parser.parse_args(["--output", "json"]).output is API_READ.ApiOutput.JSON

    for bad_argv in (
        ["delete"],
        ["--provider", "bitbucket"],
        ["--output", "yaml"],
        ["--output", "xml"],
        ["--json", "--yaml"],
        ["--output", "text", "--json"],
        ["--output", "text", "--yaml"],
    ):
        with pytest.raises(SystemExit) as exc_bad:
            api_parser.parse_args(bad_argv)
        assert exc_bad.value.code == READ_TOOLS.ReadExit.USAGE

    binary_contract = CATALOG.describe("bin/ci-binary-build")
    binary_parser = READ_CLI.build_binary_parser()
    assert binary_parser.prog == "ci-binary-build"
    assert binary_parser.report_kind == binary_contract["report_kind"]
    assert binary_parser.help_contract == binary_contract

    binary_defaults = binary_parser.parse_args([])
    assert binary_defaults.spec is None
    assert binary_defaults.source_repo is None
    assert binary_defaults.source_commit == ""
    assert binary_defaults.commit_label == ""
    assert binary_defaults.context is None
    assert binary_defaults.json is False
    assert binary_defaults.yaml is False
    assert binary_defaults.describe is False
    assert binary_defaults.dry_run is False
    assert binary_defaults.action == "plan"
    assert binary_defaults.live_plan is True
    assert binary_defaults.log_format == "text"

    binary_full = binary_parser.parse_args(
        [
            "--spec",
            "/tmp/build.yaml",
            "--source-repo",
            "/tmp/repo",
            "--source-commit",
            "a" * 40,
            "--commit-label",
            "git.commit",
            "--context",
            "cluster-ctx",
            "--yaml",
            "--describe",
            "--dry-run",
            "--log-format",
            "json",
        ]
    )
    assert binary_full.spec == Path("/tmp/build.yaml")
    assert isinstance(binary_full.spec, Path)
    assert binary_full.source_repo == Path("/tmp/repo")
    assert isinstance(binary_full.source_repo, Path)
    assert binary_full.source_commit == "a" * 40
    assert binary_full.commit_label == "git.commit"
    assert binary_full.context == "cluster-ctx"
    assert binary_full.yaml is True
    assert binary_full.json is False
    assert binary_full.describe is True
    assert binary_full.dry_run is True
    assert binary_parser.parse_args(["--json"]).json is True

    with pytest.raises(SystemExit) as exc_mutex:
        binary_parser.parse_args(["--json", "--yaml"])
    assert exc_mutex.value.code == READ_TOOLS.ReadExit.USAGE


def test_read_cli_output_success_describe_dry_run_live_plan_and_persistence(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Handle describe, compact rendering, status derivation, details, and log persistence."""
    called = False

    def fail_if_called() -> JSONObject:
        nonlocal called
        called = True
        return {"unexpected": True}

    describe_log = tmp_path / "describe.jsonl"
    describe_args = _api_output_args()
    describe_args.describe = True
    describe_args.log_file = str(describe_log)
    exit_describe = READ_CLI._output(
        describe_args, "bin/ci-api", fail_if_called, API_READ.ApiOutput.JSON
    )
    captured_describe = capsys.readouterr()
    assert exit_describe == READ_TOOLS.ReadExit.SUCCESS
    assert called is False
    assert captured_describe.out == REPORT.render_value(
        CATALOG.describe("bin/ci-api"), API_READ.ApiOutput.JSON, compact=False
    )
    assert len(captured_describe.out.splitlines()) > 1
    assert captured_describe.err == ""
    assert not describe_log.exists()

    # Failure during --describe must still keep persist=False.
    describe_fail_log = tmp_path / "describe-fail.jsonl"
    describe_fail_args = _api_output_args()
    describe_fail_args.describe = True
    describe_fail_args.log_file = str(describe_fail_log)
    monkeypatch.setattr(
        READ_CLI,
        "render_value",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    exit_desc_fail = READ_CLI._output(
        describe_fail_args, "bin/ci-api", fail_if_called, API_READ.ApiOutput.JSON
    )
    capsys.readouterr()
    assert exit_desc_fail == READ_TOOLS.ReadExit.BLOCKED
    assert not describe_fail_log.exists()
    monkeypatch.undo()

    live_log = tmp_path / "live.jsonl"
    live_args = _api_output_args()
    live_args.log_file = str(live_log)
    exit_live = READ_CLI._output(
        live_args,
        "bin/ci-api",
        lambda: {"ok": True},
        API_READ.ApiOutput.JSON,
        details=lambda: {"route": "private"},
    )
    captured_live = capsys.readouterr()
    assert exit_live == READ_TOOLS.ReadExit.SUCCESS
    assert captured_live.out == REPORT.render_value(
        {"ok": True}, API_READ.ApiOutput.JSON, compact=True
    )
    assert len(captured_live.out.splitlines()) == 1
    live_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(captured_live.err)
    )
    assert live_record["component"] == "ci_api"
    assert live_record["event"] == "result"
    assert live_record["result"] == STATUS.PASS
    assert live_record["details"] == {"route": "private"}
    assert live_log.is_file()
    assert json.loads(live_log.read_text(encoding="utf-8"))["result"] == STATUS.PASS

    # Missing live_plan attribute defaults to PASS without details.
    no_live_plan = _api_output_args()
    delattr(no_live_plan, "live_plan")
    assert (
        READ_CLI._output(
            no_live_plan, "bin/ci-api", lambda: {"ok": 1}, API_READ.ApiOutput.JSON
        )
        == READ_TOOLS.ReadExit.SUCCESS
    )
    no_live_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(capsys.readouterr().err)
    )
    assert no_live_record["result"] == STATUS.PASS
    assert "details" not in no_live_record

    # live_plan=True reports PLANNED.
    planned_args = _api_output_args()
    planned_args.live_plan = True
    assert (
        READ_CLI._output(
            planned_args,
            "bin/ci-binary-build",
            lambda: {"ok": 2},
            API_READ.ApiOutput.JSON,
        )
        == READ_TOOLS.ReadExit.SUCCESS
    )
    planned_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(capsys.readouterr().err)
    )
    assert planned_record["component"] == "ci_binary_build"
    assert planned_record["result"] == STATUS.PLANNED

    # dry_run=True takes precedence over live_plan and suppresses file persistence.
    dry_log = tmp_path / "dry.jsonl"
    dry_args = _api_output_args()
    dry_args.dry_run = True
    dry_args.live_plan = True
    dry_args.log_file = str(dry_log)
    assert (
        READ_CLI._output(
            dry_args, "bin/ci-api", lambda: {"ok": 3}, API_READ.ApiOutput.JSON
        )
        == READ_TOOLS.ReadExit.SUCCESS
    )
    dry_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(capsys.readouterr().err)
    )
    assert dry_record["result"] == STATUS.DRY_RUN
    assert not dry_log.exists()


@pytest.mark.parametrize(
    ("exc_factory", "expected_code", "expected_reason"),
    (
        (
            lambda: TARGET.TargetError("target_missing"),
            READ_TOOLS.ReadExit.BLOCKED,
            "target_missing",
        ),
        (lambda: ImportError("no yaml"), READ_TOOLS.ReadExit.BLOCKED, "ImportError"),
        (lambda: OSError("disk"), READ_TOOLS.ReadExit.BLOCKED, "OSError"),
        (lambda: RuntimeError("boom"), READ_TOOLS.ReadExit.BLOCKED, "RuntimeError"),
        (lambda: TypeError("bad type"), READ_TOOLS.ReadExit.DATA, "TypeError"),
        (lambda: ValueError("bad value"), READ_TOOLS.ReadExit.DATA, "ValueError"),
    ),
)
def test_read_cli_output_maps_all_exception_families(
    capsys: pytest.CaptureFixture[str],
    exc_factory: Callable[[], Exception],
    expected_code: int,
    expected_reason: str,
) -> None:
    """Translate TargetError fallbacks, runtime/IO errors, and data errors cleanly."""
    args = _api_output_args()

    def operation() -> NoReturn:
        raise exc_factory()

    exit_code = READ_CLI._output(
        args, "bin/ci-binary-build", operation, API_READ.ApiOutput.JSON
    )
    captured = capsys.readouterr()
    log_line, diag_line = captured.err.splitlines()
    record = JSON_TYPES.json_object(CLI_API.response_decoder().decode(log_line))
    payload = JSON_TYPES.json_object(CLI_API.response_decoder().decode(captured.out))

    assert exit_code == expected_code
    assert record["component"] == "ci_binary_build"
    assert record["event"] == "result"
    assert record["result"] == STATUS.BLOCKED
    assert record["error_class"] == expected_reason
    assert payload == {
        "schema_version": "1.0",
        "kind": "ci_binary_build",
        "status": STATUS.BLOCKED,
        "error": expected_reason,
        "reason": expected_reason,
        "exit_code": int(expected_code),
        "safe_next_step": "Inspect stderr details or run ci-binary-build --help.",
    }
    assert diag_line == f"ci-binary-build: {expected_reason}"


def test_read_cli_output_failure_truncates_persists_and_survives_log_oserror(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Truncate failure logs/diagnostics, honor persist on failure, and ignore log OSError."""
    fail_log = tmp_path / "fail.jsonl"
    args = _api_output_args()
    args.log_file = str(fail_log)
    long_msg = "x" * 260

    def raise_long() -> NoReturn:
        raise READ_TOOLS.ReadToolError(long_msg, READ_TOOLS.ReadExit.DATA)

    exit_code = READ_CLI._output(
        args,
        "bin/ci-api",
        raise_long,
        API_READ.ApiOutput.JSON,
        details=lambda: {"stage": "read"},
    )
    captured = capsys.readouterr()
    log_line, diag_line = captured.err.splitlines()
    record = JSON_TYPES.json_object(CLI_API.response_decoder().decode(log_line))
    assert exit_code == READ_TOOLS.ReadExit.DATA
    assert record["error_class"] == "x" * 160
    assert record["details"] == {"stage": "read"}
    assert fail_log.is_file()
    assert diag_line == f"ci-api: {'x' * 240}"

    dry_fail_log = tmp_path / "dry-fail.jsonl"
    dry_args = _api_output_args()
    dry_args.dry_run = True
    dry_args.log_file = str(dry_fail_log)
    assert (
        READ_CLI._output(dry_args, "bin/ci-api", raise_long, API_READ.ApiOutput.JSON)
        == READ_TOOLS.ReadExit.DATA
    )
    capsys.readouterr()
    assert not dry_fail_log.exists()

    monkeypatch.setattr(
        READ_CLI,
        "log_event",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("readonly log")),
    )
    exit_oserr = READ_CLI._output(
        _api_output_args(),
        "bin/ci-api",
        lambda: (_ for _ in ()).throw(CLI_API.APIError("transport")),
        API_READ.ApiOutput.JSON,
    )
    captured_oserr = capsys.readouterr()
    assert exit_oserr == READ_TOOLS.ReadExit.BLOCKED
    assert (
        JSON_TYPES.json_object(CLI_API.response_decoder().decode(captured_oserr.out))[
            "error"
        ]
        == "CONNECTIVITY_FAILED"
    )
    assert captured_oserr.err == "ci-api: CONNECTIVITY_FAILED\n"


def test_read_cli_api_callbacks_constructs_check_and_get_workflows() -> None:
    """Validate check/get callback chains, disallowed transforms, and action fields."""
    parser = READ_CLI.build_api_parser()

    bad_provider = parser.parse_args([])
    bad_provider.provider = "unsupported"
    with pytest.raises(ValueError):
        READ_CLI._api_callbacks(bad_provider, API_READ.ApiOutput.JSON)

    for override in (
        {"endpoint": ""},
        {"field": ""},
        {"lines": ""},
        {"decode_base64": True},
        {"paginate": True},
    ):
        args = parser.parse_args(["check", "--provider", "gitlab"])
        for key, value in override.items():
            setattr(args, key, value)
        with pytest.raises(
            READ_TOOLS.ReadToolError,
            match="^check does not accept response transforms$",
        ) as exc_check:
            READ_CLI._api_callbacks(args, API_READ.ApiOutput.JSON)
        assert exc_check.value.code == READ_TOOLS.ReadExit.USAGE

    check_args = parser.parse_args(
        [
            "check",
            "--provider",
            "gitlab",
            "--host",
            "gitlab.example.test",
            ENDPOINTS.GITLAB_TARGET_OPTION,
            "private",
            CATALOG.GITLAB_PROFILE_OPTION,
            "ops",
            "--token-file",
            "/tmp/tok",
        ]
    )
    expected_check = API_READ.ApiCheckAction(
        API_READ.GitProvider.GITLAB,
        "gitlab.example.test",
        Path("/tmp/tok"),
        API_READ.ApiOutput.TEXT,
        gitlab_selection=TARGET.GitLabSelection(selector="private", profile="ops"),
    )
    live_check = list(READ_CLI._api_callbacks(check_args, API_READ.ApiOutput.TEXT))
    assert [type(cb) for cb in live_check] == [
        API_READ.SelectAPI,
        API_READ.BindAPI,
        API_READ.CheckAPI,
    ]
    assert all(cb.action == expected_check for cb in live_check)

    check_args.dry_run = True
    dry_check = list(READ_CLI._api_callbacks(check_args, API_READ.ApiOutput.TEXT))
    assert [type(cb) for cb in dry_check] == [
        API_READ.SelectAPI,
        API_READ.PlanAPICheck,
    ]
    assert all(cb.action == expected_check for cb in dry_check)

    missing_endpoint = parser.parse_args(["get", "--provider", "gitlab"])
    with pytest.raises(
        READ_TOOLS.ReadToolError, match="^a relative GET endpoint is required$"
    ) as exc_missing_ep:
        READ_CLI._api_callbacks(missing_endpoint, API_READ.ApiOutput.JSON)
    assert exc_missing_ep.value.code == READ_TOOLS.ReadExit.USAGE

    wrong_action = parser.parse_args(
        ["get", "--provider", "gitlab", "--endpoint", "user"]
    )
    wrong_action.action = "other"
    with pytest.raises(
        READ_TOOLS.ReadToolError, match="^a relative GET endpoint is required$"
    ) as exc_wrong_action:
        READ_CLI._api_callbacks(wrong_action, API_READ.ApiOutput.JSON)
    assert exc_wrong_action.value.code == READ_TOOLS.ReadExit.USAGE

    empty_ep = parser.parse_args(["get", "--provider", "gitlab", "--endpoint", ""])
    empty_ep_cbs = list(READ_CLI._api_callbacks(empty_ep, API_READ.ApiOutput.JSON))
    assert empty_ep_cbs[0].action.endpoint == ""

    get_args = parser.parse_args(
        [
            "get",
            "--provider",
            "github",
            "--host",
            "api.github.com",
            ENDPOINTS.GITLAB_TARGET_OPTION,
            "public",
            CATALOG.GITLAB_PROFILE_OPTION,
            "pub",
            "--token-file",
            "/tmp/gh",
            "--endpoint",
            "repos/org/repo",
            "--field",
            "content",
            "--decode-base64",
            "--lines",
            "1:10",
            "--paginate",
        ]
    )
    expected_read = API_READ.ApiReadAction(
        provider=API_READ.GitProvider.GITHUB,
        gitlab_selection=TARGET.GitLabSelection(selector="public", profile="pub"),
        endpoint="repos/org/repo",
        host="api.github.com",
        token_file=Path("/tmp/gh"),
        field="content",
        decode_base64=True,
        lines="1:10",
        paginate=True,
        output=API_READ.ApiOutput.YAML,
    )
    live_read = list(READ_CLI._api_callbacks(get_args, API_READ.ApiOutput.YAML))
    assert [type(cb) for cb in live_read] == [
        API_READ.SelectAPI,
        API_READ.BindAPI,
        API_READ.ReadAPI,
    ]
    assert all(cb.action == expected_read for cb in live_read)

    get_args.dry_run = True
    dry_read = list(READ_CLI._api_callbacks(get_args, API_READ.ApiOutput.YAML))
    assert [type(cb) for cb in dry_read] == [API_READ.SelectAPI, API_READ.PlanAPI]
    assert all(cb.action == expected_read for cb in dry_read)


def test_read_cli_api_main_dispatches_modes_argv_and_workflow(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise api_main argv fallback, describe/dry-run output overrides, and execution."""
    monkeypatch.setattr(sys, "argv", ["ci-api", "--describe"])
    assert READ_CLI.api_main() == READ_TOOLS.ReadExit.SUCCESS
    assert capsys.readouterr().out == REPORT.render_value(
        CATALOG.describe("bin/ci-api"), API_READ.ApiOutput.JSON, compact=False
    )

    assert READ_CLI.api_main(("--describe", "--yaml")) == READ_TOOLS.ReadExit.SUCCESS
    describe_yaml = capsys.readouterr().out
    assert describe_yaml == REPORT.render_value(
        CATALOG.describe("bin/ci-api"), API_READ.ApiOutput.YAML, compact=False
    )
    assert not describe_yaml.lstrip().startswith("{")

    assert (
        READ_CLI.api_main(("--describe", "--output", "text"))
        == READ_TOOLS.ReadExit.SUCCESS
    )
    assert JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(capsys.readouterr().out)
    ) == CATALOG.describe("bin/ci-api")

    for missing in ([], ["check"], ["--provider", "gitlab"]):
        with pytest.raises(SystemExit) as exc_missing:
            READ_CLI.api_main(missing)
        assert exc_missing.value.code == READ_TOOLS.ReadExit.USAGE
        capsys.readouterr()

    observed: list[tuple[object, list[object]]] = []

    class FakeExecutor:
        def __init__(self, context: object, callbacks: Sequence[object]) -> None:
            self.context = context
            self.callbacks = list(callbacks)
            observed.append((context, self.callbacks))

        def run(self) -> JSONObject:
            assert isinstance(self.context, API_READ.ApiReadState)
            action = self.callbacks[0].action
            self.context.selection = API_READ.ApiProviderSelection(
                provider=action.provider,
                host="gitlab.example.test",
            )
            self.context.payload = (
                "alice"
                if action.output is API_READ.ApiOutput.TEXT
                and not self.context.args.dry_run
                else {"mode": str(action.output)}
            )
            return {}

    monkeypatch.setattr(READ_CLI, "WorkflowExecutor", FakeExecutor)

    # Live text run keeps text mode for both action and stdout and logs selection details.
    exit_text = READ_CLI.api_main(
        [
            "check",
            "--provider",
            "gitlab",
            "--output",
            "text",
            "--log-format",
            "json",
        ]
    )
    cap_text = capsys.readouterr()
    assert exit_text == READ_TOOLS.ReadExit.SUCCESS
    assert cap_text.out == "alice\n"
    text_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(cap_text.err)
    )
    assert text_record["details"] == observed[-1][0].log_details()
    assert observed[-1][1][0].action.output is API_READ.ApiOutput.TEXT

    # Live YAML run passes YAML to both action and stdout.
    exit_yaml = READ_CLI.api_main(["check", "--provider", "gitlab", "--yaml"])
    cap_yaml = capsys.readouterr()
    assert exit_yaml == READ_TOOLS.ReadExit.SUCCESS
    assert yaml.safe_load(cap_yaml.out) == {"mode": "yaml"}
    assert observed[-1][1][0].action.output is API_READ.ApiOutput.YAML

    # Dry-run with --output text preserves action_mode=TEXT while emitting JSON stdout.
    exit_dry_text = READ_CLI.api_main(
        ["check", "--provider", "gitlab", "--output", "text", "--dry-run"]
    )
    cap_dry_text = capsys.readouterr()
    assert exit_dry_text == READ_TOOLS.ReadExit.SUCCESS
    assert JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(cap_dry_text.out)
    ) == {"mode": "text"}
    assert observed[-1][1][0].action.output is API_READ.ApiOutput.TEXT

    # Dry-run with --yaml emits YAML stdout.
    exit_dry_yaml = READ_CLI.api_main(
        ["check", "--provider", "gitlab", "--yaml", "--dry-run"]
    )
    cap_dry_yaml = capsys.readouterr()
    assert exit_dry_yaml == READ_TOOLS.ReadExit.SUCCESS
    assert cap_dry_yaml.out == REPORT.render_value(
        {"mode": "yaml"}, API_READ.ApiOutput.YAML, compact=True
    )
    assert not cap_dry_yaml.out.lstrip().startswith("{")


def test_read_cli_binary_main_validates_inputs_and_runs_workflow(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise binary_main argv fallback, input validation, workflow wiring, and YAML/JSON."""
    monkeypatch.setattr(sys, "argv", ["ci-binary-build", "--describe"])
    assert READ_CLI.binary_main() == READ_TOOLS.ReadExit.SUCCESS
    assert capsys.readouterr().out == REPORT.render_value(
        CATALOG.describe("bin/ci-binary-build"), API_READ.ApiOutput.JSON, compact=False
    )

    assert READ_CLI.binary_main(("--describe", "--yaml")) == READ_TOOLS.ReadExit.SUCCESS
    binary_describe_yaml = capsys.readouterr().out
    assert binary_describe_yaml == REPORT.render_value(
        CATALOG.describe("bin/ci-binary-build"), API_READ.ApiOutput.YAML, compact=False
    )
    assert not binary_describe_yaml.lstrip().startswith("{")

    full_required = {
        "--spec": "/tmp/spec.yaml",
        "--source-repo": "/tmp/repo",
        "--source-commit": "a" * 40,
        "--commit-label": "git.commit",
    }
    for omitted in full_required:
        argv: list[str] = []
        for flag, value in full_required.items():
            if flag != omitted:
                argv.extend((flag, value))
        with pytest.raises(SystemExit) as exc_missing:
            READ_CLI.binary_main(argv)
        assert exc_missing.value.code == READ_TOOLS.ReadExit.USAGE
        capsys.readouterr()

    observed: list[tuple[object, list[object]]] = []

    class FakeExecutor:
        def __init__(self, context: object, callbacks: Sequence[object]) -> None:
            self.context = context
            self.callbacks = list(callbacks)
            observed.append((context, self.callbacks))

        def run(self) -> JSONObject:
            assert isinstance(self.context, BINARY_BUILD.BinaryBuildState)
            self.context.build_plan = BINARY_BUILD.BinaryBuildPlan(
                {"context": self.callbacks[0].action.context}, "fp-123"
            )
            return {}

    monkeypatch.setattr(READ_CLI, "WorkflowExecutor", FakeExecutor)

    base_argv = [
        "--spec",
        "/tmp/spec.yaml",
        "--source-repo",
        "/tmp/repo",
        "--source-commit",
        "a" * 40,
        "--commit-label",
        "git.commit",
        "--context",
        "cluster-a",
        "--log-format",
        "json",
    ]
    exit_json = READ_CLI.binary_main(base_argv)
    cap_json = capsys.readouterr()
    assert exit_json == READ_TOOLS.ReadExit.SUCCESS
    assert JSON_TYPES.json_object(CLI_API.response_decoder().decode(cap_json.out)) == {
        "mode": "dry-run",
        "fingerprint": "fp-123",
        "plan": {"context": "cluster-a"},
    }
    json_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(cap_json.err)
    )
    assert json_record["component"] == "ci_binary_build"
    assert json_record["result"] == STATUS.PLANNED

    context_obj, callbacks = observed[-1]
    assert isinstance(context_obj, BINARY_BUILD.BinaryBuildState)
    assert context_obj.args.context == "cluster-a"
    assert len(callbacks) == 1
    assert isinstance(callbacks[0], BINARY_BUILD.PlanBinaryBuild)
    assert callbacks[0].action == BINARY_BUILD.BinaryBuildAction(
        spec=Path("/tmp/spec.yaml"),
        source_repo=Path("/tmp/repo"),
        source_commit="a" * 40,
        commit_label="git.commit",
        context="cluster-a",
    )

    exit_yaml = READ_CLI.binary_main([*base_argv, "--yaml", "--dry-run"])
    cap_yaml = capsys.readouterr()
    assert exit_yaml == READ_TOOLS.ReadExit.SUCCESS
    assert cap_yaml.out == REPORT.render_value(
        {
            "mode": "dry-run",
            "fingerprint": "fp-123",
            "plan": {"context": "cluster-a"},
        },
        API_READ.ApiOutput.YAML,
        compact=True,
    )
    assert not cap_yaml.out.lstrip().startswith("{")
    yaml_record = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(cap_yaml.err)
    )
    assert yaml_record["result"] == STATUS.DRY_RUN


def test_read_cli_redacts_secrets_from_stdout_and_stderr_failures(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Never leak token-shaped values in structured stdout errors or stderr."""
    secret = "glpat-exampletoken12345"
    parser = READ_CLI.build_api_parser()
    with pytest.raises(SystemExit) as exc_usage:
        parser.parse_args(["get", "--unknown", secret])
    assert exc_usage.value.code == READ_TOOLS.ReadExit.USAGE
    usage_cap = capsys.readouterr()
    assert secret not in usage_cap.out
    assert secret not in usage_cap.err
    usage_payload = JSON_TYPES.json_object(
        CLI_API.response_decoder().decode(usage_cap.out)
    )
    assert usage_payload["status"] == STATUS.BLOCKED
    assert usage_payload["error"] == READ_TOOLS.ERROR_INVALID_ARGUMENTS

    args = _api_output_args()

    def _raise_with_secret() -> NoReturn:
        raise READ_TOOLS.ReadToolError(
            f"Authorization: Bearer {secret}", READ_TOOLS.ReadExit.BLOCKED
        )

    for mode in (API_READ.ApiOutput.JSON, API_READ.ApiOutput.YAML):
        code = READ_CLI._output(args, "bin/ci-api", _raise_with_secret, mode)
        cap = capsys.readouterr()
        assert code == READ_TOOLS.ReadExit.BLOCKED
        assert secret not in cap.out
        assert secret not in cap.err
        assert "[REDACTED]" in cap.out
        assert "[REDACTED]" in cap.err


def test_read_cli_raw_endpoint_invalid_json_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Guide callers to --output text or omitting /raw on exit-65 invalid JSON."""
    expected_raw_hint = (
        "This /raw endpoint returns plain text, not JSON. "
        "Pass --output text (with optional --lines START:END), "
        "or omit /raw for the JSON envelope "
        "(for example, repository/files/<path>?ref=<ref>)."
    )
    assert READ_CLI._is_raw_endpoint(None) is False
    assert READ_CLI._is_raw_endpoint("") is False
    assert READ_CLI._is_raw_endpoint(123) is False
    assert (
        READ_CLI._is_raw_endpoint("projects/21/repository/files/README.md/raw") is True
    )
    assert (
        READ_CLI._is_raw_endpoint("projects/21/repository/files/README.md/raw?ref=main")
        is True
    )
    assert (
        READ_CLI._is_raw_endpoint("projects/21/repository/files/README.md?ref=main")
        is False
    )
    assert (
        READ_CLI._is_raw_endpoint("projects/21/repository/files/raw_file.txt?ref=main")
        is False
    )
    assert (
        READ_CLI._is_raw_endpoint("projects/21/repository/files/README.md?path=/raw")
        is False
    )

    assert (
        READ_CLI._failure_next_step(
            READ_TOOLS.REASON_INVALID_JSON,
            READ_TOOLS.ReadExit.DATA,
            "ci-api",
            endpoint="projects/21/repository/files/README.md/raw?ref=main",
        )
        == expected_raw_hint
    )
    assert (
        READ_CLI._failure_next_step(
            READ_TOOLS.REASON_INVALID_JSON,
            READ_TOOLS.ReadExit.DATA,
            "ci-api",
            endpoint="projects/21/repository/files/README.md/raw",
        )
        == expected_raw_hint
    )
    assert (
        READ_CLI._failure_next_step(
            READ_TOOLS.REASON_INVALID_JSON,
            READ_TOOLS.ReadExit.DATA,
            "ci-api",
            endpoint="projects/21/repository/files/README.md?ref=main",
        )
        == "Inspect stderr details or run ci-api --help."
    )
    assert (
        READ_CLI._failure_next_step(
            READ_TOOLS.REASON_INVALID_JSON,
            READ_TOOLS.ReadExit.BLOCKED,
            "ci-api",
            endpoint="projects/21/repository/files/README.md/raw",
        )
        == "Inspect stderr details or run ci-api --help."
    )
    assert (
        READ_CLI._failure_next_step(
            "other_data_error",
            READ_TOOLS.ReadExit.DATA,
            "ci-api",
            endpoint="projects/21/repository/files/README.md/raw",
        )
        == "Inspect stderr details or run ci-api --help."
    )

    args = _api_output_args()
    args.endpoint = "projects/21/repository/files/README.md/raw?ref=main"

    def _decode_raw_markdown() -> JSON_TYPES.JSONValue:
        return API_READ.ApiJSONDecoder(API_READ.GitProvider.GITLAB).decode("# README\n")

    code = READ_CLI._output(
        args, "bin/ci-api", _decode_raw_markdown, API_READ.ApiOutput.JSON
    )
    cap = capsys.readouterr()
    assert code == READ_TOOLS.ReadExit.DATA
    payload = JSON_TYPES.json_object(CLI_API.response_decoder().decode(cap.out))
    assert payload["reason"] == READ_TOOLS.REASON_INVALID_JSON
    assert payload["safe_next_step"] == expected_raw_hint

    args_non_str = _api_output_args()
    args_non_str.endpoint = 42
    code2 = READ_CLI._output(
        args_non_str, "bin/ci-api", _decode_raw_markdown, API_READ.ApiOutput.JSON
    )
    cap2 = capsys.readouterr()
    assert code2 == READ_TOOLS.ReadExit.DATA
    payload2 = JSON_TYPES.json_object(CLI_API.response_decoder().decode(cap2.out))
    assert payload2["safe_next_step"] == "Inspect stderr details or run ci-api --help."

    args_no_endpoint = _api_output_args()
    assert not hasattr(args_no_endpoint, "endpoint")
    code3 = READ_CLI._output(
        args_no_endpoint, "bin/ci-api", _decode_raw_markdown, API_READ.ApiOutput.JSON
    )
    cap3 = capsys.readouterr()
    assert code3 == READ_TOOLS.ReadExit.DATA
    payload3 = JSON_TYPES.json_object(CLI_API.response_decoder().decode(cap3.out))
    assert payload3["safe_next_step"] == "Inspect stderr details or run ci-api --help."
