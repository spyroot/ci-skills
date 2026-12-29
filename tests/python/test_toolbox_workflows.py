"""Focused workflow contracts for toolbox publication and runner composition.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import json
from argparse import Namespace
from collections.abc import Callable, Mapping, MutableMapping, MutableSequence, Sequence
from email.message import Message
from pathlib import Path
from types import ModuleType, TracebackType
from typing import TYPE_CHECKING, Optional, Self, Union
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest
from conftest import (
    REPO_ROOT,
    SCRIPT_ROOT,
    import_script_module,
    load_module,
)
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

HTTP = import_script_module("lib.python.protocol.http")
API = import_script_module("lib.python.core.cli_api")
SCHEMA = import_script_module("lib.python.core.schema")
STATUS = import_script_module("lib.python.sys.status")
TARGET = import_script_module("lib.python.core.target")
WORKFLOWS = import_script_module("lib.python.core.toolbox_actions")
CALLBACKS = import_script_module("lib.python.core.abstract.callback")
CALLBACK_COLLECTIONS = import_script_module("lib.python.core.abstract.callbacks")
SKILL_ACTION = import_script_module("lib.python.core.abstract.skill_action")
DELIVERY_STATE = import_script_module("lib.python.core.delivery_state")
EXECUTOR = import_script_module("lib.python.core.executor")
REGISTRY = import_script_module("lib.python.core.harbor.registry_mirror")
RUNTIME = import_script_module("lib.python.core.runtime")
TOOLBOX = import_script_module("lib.python.core.toolbox")


if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject, JSONValue


class _Response:
    """Minimal successful urllib response for retry-contract tests.

    .. attribute :: status
        :type: int

        HTTP status code exposed by urllib responses.
    """

    status: int = 200

    def __init__(self, payload: JSONValue):
        """Store one JSON-serializable response payload.

        :param payload: JSON value encoded into the fake provider response body.
        """
        self.payload = json.dumps(payload).encode()

    def __enter__(self) -> Self:
        """Enter the context manager used by ``urllib`` responses.

        :returns: The fake response instance.
        """
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """Exit the response context without suppressing failures.

        :param exc_type: Exception class supplied by the context manager, if any.
        :param exc: Exception instance supplied by the context manager, if any.
        :param traceback: Traceback supplied by the context manager, if any.
        :returns: None.
        """
        return

    def read(self, _limit: int) -> bytes:
        """Return the bounded JSON bytes supplied by the test.

        :param _limit: Maximum byte count requested by the client.
        :returns: The encoded fake response body.
        """
        return self.payload


class _Opener:
    """Return the selected finite sequence of urllib outcomes."""

    def __init__(self, outcomes: Sequence[Union[_Response, BaseException]]):
        """Create a finite fake opener.

        :param outcomes: Ordered provider responses or exceptions.
        """
        self.outcomes = iter(outcomes)
        self.requests: MutableSequence[Request] = []

    def open(self, request: Request, *, timeout: int) -> _Response:
        """Record one request and return or raise its configured outcome.

        :param request: Prepared urllib request from the client.
        :param timeout: Per-request timeout selected by the client.
        :returns: The configured fake response.
        :raises BaseException: Configured transport failure supplied by the test.
        """  # noqa: DOC503 - The dynamic fixture exception is raised verbatim.
        assert timeout == 7
        self.requests.append(request)
        outcome = next(self.outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, _Response)
        return outcome


def _http_error(status: int, *, retry_after: Optional[str] = None) -> HTTPError:
    """Build one provider response error without a body.

    :param status: Provider HTTP status code.
    :param retry_after: Optional Retry-After header value.
    :returns: HTTPError shaped like a urllib provider failure.
    """
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(
        "https://harbor.example.test/api", status, "failure", headers, None
    )


def _http_client(
    outcomes: Sequence[Union[_Response, BaseException]], sleeps: MutableSequence[float]
) -> tuple[HTTP.HTTPClient, _Opener]:
    """Return a direct HTTP client with a finite fake opener.

    :param outcomes: Ordered provider responses or exceptions.
    :param sleeps: Mutable capture for requested retry delays.
    :returns: Bound HTTP client and the fake opener it will use.
    """
    opener = _Opener(outcomes)
    client = HTTP.HTTPClient(
        "https://harbor.example.test",
        authorization="Basic hidden",
        timeout=7,
        sleep=sleeps.append,
    )
    client._opener = opener
    return client, opener


def test_http_get_retries_shared_transient_policy_and_retry_after() -> None:
    """Harbor reads use the same bounded safe-read retry policy as CLI reads.
    :returns: None; assertions in the body validate the regression.
    """
    sleeps: MutableSequence[float] = []
    client, opener = _http_client(
        [
            _http_error(503),
            _http_error(429, retry_after="1"),
            _Response({"digest": "sha256:unit"}),
        ],
        sleeps,
    )

    assert client.request("GET", "artifacts/unit") == {"digest": "sha256:unit"}
    assert len(opener.requests) == 3
    assert [request.get_method() for request in opener.requests] == ["GET"] * 3
    assert [request.full_url for request in opener.requests] == [
        "https://harbor.example.test/artifacts/unit"
    ] * 3
    assert 0.2 <= sleeps[0] <= 0.24
    assert sleeps[1] == 1


@pytest.mark.parametrize("outcome", (_http_error(408), URLError("offline")))
def test_http_get_retries_provider_timeout_and_transport(outcome: JSONValue) -> None:
    """Retry one safe GET after a provider timeout or transport error.

    :param outcome: Initial HTTP 408 response error or urllib transport error.

    :returns: None; assertions in the body validate the regression.
    """
    sleeps: MutableSequence[float] = []
    client, opener = _http_client(
        [outcome, _Response({"digest": "sha256:unit"})], sleeps
    )

    assert client.request("GET", "artifacts/unit") == {"digest": "sha256:unit"}
    assert len(opener.requests) == 2
    assert len(sleeps) == 1


@pytest.mark.parametrize(
    ("status", "reason"),
    ((401, "authentication"), (403, "authorization")),
)
def test_http_get_authentication_errors_are_terminal(status: int, reason: str) -> None:
    """Stop an authenticated GET after its first credential failure.

    :param status: HTTP 401 or 403 returned by the provider.
    :param reason: Expected authentication or authorization error category.

    :returns: None; assertions in the body validate the regression.
    """
    sleeps: MutableSequence[float] = []
    client, opener = _http_client([_http_error(status)], sleeps)

    with pytest.raises(HTTP.APIError, match=reason) as failure:
        client.request("GET", "artifacts/unit")

    assert failure.value.attempts == 1
    assert len(opener.requests) == 1
    assert sleeps == []


def test_http_get_retry_exhaustion_stops_at_the_shared_attempt_bound() -> None:
    """A persistently unavailable Harbor never retries beyond READ_ATTEMPTS.
    :returns: None; assertions in the body validate the regression.
    """
    sleeps: MutableSequence[float] = []
    client, opener = _http_client([_http_error(503)] * API.READ_ATTEMPTS, sleeps)

    with pytest.raises(HTTP.APIError, match="provider_5xx") as failure:
        client.request("GET", "artifacts/unit")

    assert failure.value.attempts == API.READ_ATTEMPTS
    assert len(opener.requests) == API.READ_ATTEMPTS
    assert len(sleeps) == API.READ_ATTEMPTS - 1


@pytest.mark.parametrize("method", ("POST", "PUT", "DELETE"))
def test_http_writes_are_never_replayed(method: str) -> None:
    """Attempt a failed provider mutation once without sleeping or retrying.

    :param method: POST, PUT, or DELETE method used for the failed request.

    :returns: None; assertions in the body validate the regression.
    """
    sleeps: MutableSequence[float] = []
    client, opener = _http_client([_http_error(503)], sleeps)

    with pytest.raises(HTTP.APIError, match="provider_5xx") as failure:
        client.request(method, "artifacts/unit", {"tag": "unit"})

    assert failure.value.attempts == 1
    assert len(opener.requests) == 1
    assert sleeps == []


def _toolbox_document(linux: JSONObject) -> JSONObject:
    """Embed one Linux installation route in a minimal ToolboxSpec document.

    :param linux: Selected dependency's Linux method and its supplied fields.
    :returns: ToolboxSpec mapping passed to specification validation.
    """
    return {
        "apiVersion": "ci-skills/v1",
        "kind": "ToolboxSpec",
        "metadata": {"name": "unit"},
        "spec": {
            "baseImage": "registry.example.test/base:unit",
            "image": {"repository": "toolbox", "tag": "unit"},
            "build": {"namespace": "unit", "app": "unit"},
            "dependencies": [{"name": "tool", "commands": ["tool"], "linux": linux}],
            "requiredCommands": ["tool"],
        },
    }


@pytest.mark.parametrize(
    ("linux", "missing"),
    (
        ({"method": "archive", "sha256": "a" * 64, "destination": "/opt/tool"}, "url"),
        (
            {
                "method": "archive",
                "url": "https://example.test/tool.tar",
                "destination": "/opt/tool",
            },
            "sha256",
        ),
        (
            {
                "method": "archive",
                "url": "https://example.test/tool.tar",
                "sha256": "a" * 64,
            },
            "destination",
        ),
        ({"method": "deb", "url": "https://example.test/tool.deb"}, "sha256"),
        (
            {
                "method": "installer",
                "url": "https://example.test/tool.sh",
                "sha256": "a" * 64,
                "args": [],
            },
            "interpreter",
        ),
        (
            {
                "method": "download",
                "url": "https://example.test/tool",
                "sha256": "a" * 64,
            },
            "destination",
        ),
        ({"method": "go"}, "module"),
        ({"method": "npm"}, "package"),
        ({"method": "uv"}, "package"),
    ),
)
def test_toolbox_schema_requires_each_selected_installation_method_input(
    linux: JSONObject, missing: str
) -> None:
    """Reject each installation route that omits a method-required field.

    :param linux: Incomplete archive, deb, installer, download, go, npm, or uv route.
    :param missing: Name of the field deliberately omitted from that route.

    :returns: None; assertions in the body validate the regression.
    """
    with pytest.raises(SCHEMA.SpecificationError, match="invalid_specification"):
        SCHEMA.validate_specification(_toolbox_document(linux), "toolbox.schema.json")


@pytest.mark.parametrize(
    "linux",
    (
        {
            "method": "archive",
            "url": "https://example.test/tool.tar",
            "sha256": "a" * 64,
            "destination": "/opt/tool",
        },
        {"method": "deb", "url": "https://example.test/tool.deb", "sha256": "a" * 64},
        {
            "method": "installer",
            "url": "https://example.test/tool.sh",
            "sha256": "a" * 64,
            "interpreter": "bash",
            "args": ["--batch"],
        },
        {
            "method": "download",
            "url": "https://example.test/tool",
            "sha256": "a" * 64,
            "destination": "/usr/local/bin/tool",
        },
        {"method": "go", "module": "example.test/tool@v1.0.0"},
        {"method": "npm", "package": "tool@1.0.0"},
        {"method": "uv", "package": "tool==1.0.0"},
    ),
)
def test_toolbox_schema_accepts_complete_selected_installation_routes(
    linux: JSONObject,
) -> None:
    """Accept each supported installation method with all required fields.

    :param linux: Complete archive, deb, installer, download, go, npm, or uv route.

    :returns: None; assertions in the body validate the regression.
    """
    SCHEMA.validate_specification(
        _toolbox_document(linux),
        "toolbox.schema.json",
    )


@pytest.mark.parametrize(
    "raw",
    (
        '{"$id":"https://example.test/unit","type":"object","type":"object"}',
        '{"$id":"https://example.test/unit","maximum":NaN}',
    ),
)
def test_load_schema_rejects_ambiguous_or_nonfinite_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str
) -> None:
    """Reject a malformed installed schema before it can enter the registry.

    :param monkeypatch: Fixture selecting the isolated installed schema directory.
    :param tmp_path: Scratch directory receiving the schema fixture.
    :param raw: Duplicate-key or nonfinite JSON schema bytes.

    :returns: None; assertions in the body validate the regression.
    """
    schema_directory = tmp_path / "schemas"
    schema_directory.mkdir()
    (schema_directory / "unit.schema.json").write_text(raw, encoding="utf-8")
    monkeypatch.setattr(SCHEMA, "SCHEMA_DIRECTORY", schema_directory)

    with pytest.raises(ValueError, match="duplicate_json_field|nonfinite_json_number"):
        SCHEMA.load_schema("unit.schema.json")


@pytest.mark.parametrize(
    "raw",
    (
        (
            '{"apiVersion":"ci-skills/v1","apiVersion":"ci-skills/v1",'
            '"kind":"ToolboxSpec","metadata":{"name":"unit"},"spec":'
            '{"baseImage":"registry.example.test/base:unit","image":'
            '{"repository":"toolbox","tag":"unit"},"build":'
            '{"namespace":"unit","app":"unit"},"dependencies":'
            '[{"name":"tool","commands":["tool"],"linux":'
            '{"method":"go","module":"example.test/tool@v1.0.0"}}],'
            '"requiredCommands":["tool"]}}'
        ),
        (
            '{"apiVersion":"ci-skills/v1","kind":"ToolboxSpec",'
            '"metadata":{"name":"unit","unused":NaN},"spec":{}}'
        ),
    ),
)
def test_toolbox_spec_rejects_ambiguous_or_nonfinite_json(
    tmp_path: Path, raw: str
) -> None:
    """Reject invalid JSON before toolbox schema or local input processing.

    :param tmp_path: Scratch directory receiving the selected toolbox specification.
    :param raw: Duplicate-key or nonfinite JSON specification bytes.

    :returns: None; assertions in the body validate the regression.
    """
    source = tmp_path / "toolbox.json"
    source.write_text(raw, encoding="utf-8")

    with pytest.raises(SCHEMA.SpecificationError, match="invalid_specification:/:json"):
        TOOLBOX.ToolboxSpec.from_path(source)


def test_workflow_records_accept_only_shared_action_outcomes() -> None:
    """Callback records use the one shared applied/no-op/verified vocabulary.
    :returns: None; assertions in the body validate the regression.
    """
    schema = json.loads(
        (
            REPO_ROOT
            / "ci-skills"
            / "schemas"
            / "results"
            / "toolbox-workflow.schema.json"
        ).read_text(encoding="utf-8")
    )["properties"]["records"]["items"]
    validator = Draft202012Validator(schema)

    assert {STATUS.APPLIED, STATUS.NO_OP, STATUS.VERIFIED} == {
        "APPLIED",
        "NO_OP",
        "VERIFIED",
    }
    for action in (STATUS.APPLIED, STATUS.NO_OP, STATUS.VERIFIED):
        validator.validate({"callback": "Unit", "verified": True, "action": action})
    with pytest.raises(ValidationError):
        validator.validate({"callback": "Unit", "verified": True, "action": "INVENTED"})


def _workflow_target(
    *, revision: Optional[str], skill: Optional[JSONObject]
) -> TARGET.Target:
    """Create the selected Harbor target used by workflow plan fingerprints.

    :param revision: Optional installed code revision bound into the plan.
    :param skill: Optional installed skill identity bound into the plan.
    :returns: Target with Harbor configuration and supplied provenance fields.
    """
    return TARGET.Target(
        github=None,
        gitlab=None,
        kubernetes=None,
        harbor=TARGET.HarborTarget(
            url="https://harbor.example.test",
            host="harbor.example.test",
            project="unit",
        ),
        source_file=Path("/unit/target.toml"),
        source_kind="project",
        tested_revision=revision,
        skill=skill,
    )


def _workflow_action(
    *, target: TARGET.Target, source: str, apply: bool = False
) -> WORKFLOWS.WorkflowAction:
    """Prepare a Harbor push action with a selected target and source image.

    :param target: Target supplying Harbor and installed identity fields.
    :param source: Source image reference assigned to the action.
    :param apply: Whether the action requests publication instead of planning.
    :returns: Workflow action ready for fingerprint or callback execution.
    """
    action = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            action="create",
            source_image=source,
            repository="toolbox",
            tag="unit",
            image=None,
            apply=apply,
            confirm_plan=None,
        )
    )
    action.target = target
    return action


class _RecordingWorkflowExecutor:
    """Retain entrypoint callback composition without binding providers."""

    def __init__(
        self,
        context: DELIVERY_STATE.DeliveryState,
        callbacks: CALLBACK_COLLECTIONS.Callbacks,
    ) -> None:
        """Store the context and declared callbacks supplied by an entrypoint.

        :param context: State selected by the workflow action.
        :param callbacks: Declared callbacks before lifecycle binding.
        """
        self.context = context
        self.callbacks = callbacks


def _record_workflow_executors(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
) -> MutableSequence[_RecordingWorkflowExecutor]:
    """Replace one entrypoint executor with a composition-recording factory.

    :param monkeypatch: Pytest fixture replacing the entrypoint executor class.
    :param module: Entrypoint module whose composition factory is under test.
    :returns: Executors built by the entrypoint factory in call order.
    """
    recorded: MutableSequence[_RecordingWorkflowExecutor] = []

    def build(
        *,
        context: DELIVERY_STATE.DeliveryState,
        callbacks: CALLBACK_COLLECTIONS.Callbacks,
    ) -> _RecordingWorkflowExecutor:
        """Record one entrypoint composition without provider configuration.

        :param context: State selected by the workflow action.
        :param callbacks: Declared callbacks before lifecycle binding.
        :returns: Executor double retaining the supplied composition.
        """
        executor = _RecordingWorkflowExecutor(context, callbacks)
        recorded.append(executor)
        return executor

    monkeypatch.setattr(module, "WorkflowExecutor", build)
    return recorded


def test_workflow_fingerprint_binds_installed_identity_revision_and_resolved_source() -> (
    None
):
    """A plan cannot be reused after installed code or its source image changes.
    :returns: None; assertions in the body validate the regression.
    """
    skill = {"algorithm": "sha256-tree-v1", "digest": "a" * 64}
    source = "harbor.example.test/unit/source@sha256:" + "b" * 64
    action = _workflow_action(
        target=_workflow_target(revision="a" * 40, skill=skill), source=source
    )
    action.resolved_source = source
    baseline = action.fingerprint()

    changed_revision = _workflow_action(
        target=_workflow_target(revision="c" * 40, skill=skill), source=source
    )
    changed_revision.resolved_source = source
    changed_tree = _workflow_action(
        target=_workflow_target(
            revision="a" * 40,
            skill={"algorithm": "sha256-tree-v1", "digest": "d" * 64},
        ),
        source=source,
    )
    changed_tree.resolved_source = source
    changed_source = _workflow_action(
        target=_workflow_target(revision="a" * 40, skill=skill), source=source
    )
    changed_source.resolved_source = (
        "harbor.example.test/unit/source@sha256:" + "e" * 64
    )

    assert baseline != changed_revision.fingerprint()
    assert baseline != changed_tree.fingerprint()
    assert baseline != changed_source.fingerprint()


@pytest.mark.parametrize("confirmation", (None, "0" * 64))
def test_confirm_workflow_resolves_source_digest_and_requires_its_exact_plan(
    confirmation: Optional[str],
) -> None:
    """Resolve a mutable image tag before requiring exact plan confirmation.

    :param confirmation: Missing or incorrect plan digest rejected on apply.

    :returns: None; assertions in the body validate the regression.
    """
    source = "harbor.example.test/unit/source:latest"
    digest = "sha256:" + "f" * 64
    action = _workflow_action(
        target=_workflow_target(
            revision=None,
            skill=None,
        ),
        source=source,
    )

    class Harbor:
        """Resolve the selected mutable source image to one fixed digest."""

        def inspect(self, image: str) -> str:
            """Resolve the selected source tag to the test digest.

            :param image: Source image reference passed to Harbor inspection.
            :returns: Immutable digest used to bind the workflow plan.
            """
            assert image == source
            return digest

    callback = WORKFLOWS.ConfirmWorkflow(action=action)
    state = DELIVERY_STATE.DeliveryState()
    state.harbor = Harbor()
    callback.bind(state)
    result = callback.run()

    assert result["image"] == "harbor.example.test/unit/source@" + digest
    assert result["plan_digest"] == action.fingerprint()
    action.args.apply = True
    action.args.confirm_plan = confirmation
    with pytest.raises(ValueError, match="confirm_plan_mismatch_rerun_plan"):
        callback.run()


def test_registry_copy_uses_digest_only_native_references_with_registry_ports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Render portable Skopeo references for tagged digest-pinned images.

    :param monkeypatch: Pytest fixture replacing the bounded native transport.
    :param tmp_path: Scratch directory supplying an authfile path to the service.
    :returns: None; assertions prove inspect and copy remove tags but retain ports.
    """
    source = "registry.example.test:5443/unit/source:latest@sha256:" + "a" * 64
    destination = "registry.example.test:5443/unit/destination:unit@sha256:" + "a" * 64
    native_source = "docker://registry.example.test:5443/unit/source@sha256:" + "a" * 64
    native_destination = (
        "docker://registry.example.test:5443/unit/destination@sha256:" + "a" * 64
    )
    service = REGISTRY.HarborService(
        target=TARGET.HarborTarget(
            url="https://registry.example.test:5443",
            host="registry.example.test:5443",
            project="unit",
        ),
        credential=REGISTRY.RegistryCredential("unit", "secret", "fixture"),
        authfile=tmp_path / "auth.json",
        timeout=30,
    )
    raw_manifest = '{"schemaVersion":2}'
    expected_digest = "sha256:" + hashlib.sha256(raw_manifest.encode()).hexdigest()
    calls: MutableSequence[tuple[str, ...]] = []

    def fake_transport(argv: Sequence[str], **_kwargs: object) -> RUNTIME.CommandResult:
        """Record native registry argv and return the matching success fixture.

        :param argv: Complete native command vector built by the registry service.
        :param **_kwargs: Bounded transport options accepted by the fake.
        :returns: Successful inspect output or successful copy completion.
        """
        command = tuple(argv)
        calls.append(command)
        stdout = raw_manifest if command[1] == "inspect" else ""
        return RUNTIME.CommandResult(command, 0, stdout, "")

    monkeypatch.setattr(REGISTRY, "run_command_bounded", fake_transport)

    assert service.copy(source, destination) == expected_digest
    assert calls == [
        (
            "skopeo",
            "inspect",
            "--raw",
            "--authfile",
            str(service.authfile),
            native_source,
        ),
        (
            "skopeo",
            "copy",
            "--all",
            "--preserve-digests",
            "--authfile",
            str(service.authfile),
            native_source,
            native_destination,
        ),
        (
            "skopeo",
            "inspect",
            "--raw",
            "--authfile",
            str(service.authfile),
            native_destination,
        ),
    ]


@pytest.mark.parametrize(
    ("script", "argv", "expected_callbacks"),
    (
        (
            "toolbox.py",
            ["create", "--spec", "unit.json"],
            (
                "K8SAuth",
                "HarborAuth",
                "ConfirmWorkflow",
            ),
        ),
        (
            "harbor_push.py",
            [
                "push",
                "--source-image",
                "source.example.test/unit:latest",
                "--repository",
                "toolbox",
                "--tag",
                "unit",
            ],
            ("HarborAuth", "ConfirmWorkflow"),
        ),
        (
            "harbor_pull.py",
            [
                "pull",
                "--image",
                "harbor.example.test/unit/toolbox@sha256:" + "a" * 64,
                "--namespace",
                "unit",
                "--name",
                "pull",
            ],
            ("K8SAuth", "HarborAuth", "ConfirmWorkflow"),
        ),
        (
            "create_selfhosted_runner.py",
            [
                "create",
                "--spec",
                "unit.json",
                "--name",
                "runner",
                "--runner-root",
                "/ci-skills/runner",
                "--label",
                "self-hosted",
            ],
            (
                "K8SAuth",
                "GitHubAuth",
                "ObserveGitHubNamespace",
                "HarborAuth",
                "ConfirmWorkflow",
            ),
        ),
    ),
)
def test_entrypoint_main_composes_declared_callbacks_without_provider_access(
    monkeypatch: pytest.MonkeyPatch,
    script: Path,
    argv: Sequence[str],
    expected_callbacks: Sequence[str],
) -> None:
    """Build each public entrypoint's declared callback sequence before execution.

    :param monkeypatch: Pytest fixture replacing the workflow action adapter.
    :param script: Public entrypoint module loaded for this workflow case.
    :param argv: Command arguments selecting the entrypoint operation.
    :param expected_callbacks: Ordered callback class names required by the route.

    :returns: None; assertions in the body validate the regression.
    """
    module = load_module(f"workflow_entrypoint_{script[:-3]}", SCRIPT_ROOT / script)
    captured: MutableSequence[SKILL_ACTION.SkillAction] = []
    executors = _record_workflow_executors(monkeypatch, module)

    class FakeWorkflowAction(SKILL_ACTION.SkillAction):
        """Capture callbacks composed by each public workflow entrypoint."""

        def __init__(self, args: Namespace):
            """Provide the fields each entrypoint needs to compose its callbacks.

            :param args: Parsed command arguments supplied by the public entrypoint.
            """
            self.args = args
            self.target = object()
            self.spec = Namespace(image_repository="toolbox", image_tag="unit")
            self.runner = object()
            self.repository = "toolbox"
            self.context = DELIVERY_STATE.DeliveryState()

        def execute(self, factory: Callable[[], EXECUTOR.WorkflowExecutor]) -> int:
            """Capture callbacks built by the entrypoint's executor factory.

            :param factory: Entrypoint callback-executor factory under test.
            :returns: Successful command exit code after capturing the callback list.
            """
            captured.append(self)
            executor = factory()
            self.callbacks = executor.callbacks
            return 0

    monkeypatch.setattr(module, "WorkflowAction", FakeWorkflowAction)

    assert module.main(argv) == 0
    action = captured[0]
    assert executors[0].context is action.context
    assert [type(callback).__name__ for callback in action.callbacks] == list(
        expected_callbacks
    )


def _captured_report(
    monkeypatch: pytest.MonkeyPatch,
) -> MutableMapping[str, JSONValue]:
    """Capture a workflow report at the command result emission boundary.

    :param monkeypatch: Pytest fixture replacing the workflow result emitter.
    :returns: Mutable mapping filled with the emitted report fields.
    """
    captured: MutableMapping[str, JSONValue] = {}

    def emit(result: Mapping[str, JSONValue], _args: Namespace) -> int:
        """Copy the emitted action report into the test capture.

        :param result: Workflow report mapping emitted by the action adapter.
        :param _args: Command arguments accepted but unused by this fake emitter.
        :returns: Successful command exit code.
        """
        if not isinstance(result, Mapping):
            pytest.fail("workflow emitter received a non-mapping result")
        captured.update(result)
        return 0

    monkeypatch.setattr(WORKFLOWS, "emit_result", emit)
    return captured


def test_workflow_dry_run_emits_schema_valid_plan_without_constructing_mutations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Emit a schema-valid dry-run plan without constructing callbacks.

    :param monkeypatch: Pytest fixture replacing preparation and report emission.

    :returns: None; assertions in the body validate the regression.
    """
    action = _workflow_action(
        target=_workflow_target(
            revision=None,
            skill=None,
        ),
        source="harbor.example.test/unit/source:latest",
    )
    action.args.describe = False
    action.args.dry_run = True
    action.args.log_level = "info"
    action.args.log_file = None
    captured = _captured_report(monkeypatch)
    monkeypatch.setattr(action, "prepare", lambda: None)

    assert (
        action.execute(lambda: pytest.fail("dry-run must not construct callbacks")) == 0
    )
    Draft202012Validator(
        json.loads(
            (
                REPO_ROOT
                / "ci-skills"
                / "schemas"
                / "results"
                / "toolbox-workflow.schema.json"
            ).read_text(encoding="utf-8")
        )
    ).validate(captured)
    assert captured["status"] == STATUS.DRY_RUN
    assert captured["errors"] == []
    assert captured["records"] == []
    assert "cleanup" not in captured


def test_plan_callback_stops_before_a_dependent_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Construct only auth and confirmation callbacks for an unconfirmed plan.

    :param monkeypatch: Isolate the workflow executor at its callback boundary.
    :returns: None; assertions in the body validate the regression.
    """
    module = load_module("workflow_plan_toolbox", SCRIPT_ROOT / "toolbox.py")
    executors = _record_workflow_executors(monkeypatch, module)
    action = _workflow_action(
        target=_workflow_target(
            revision="a" * 40,
            skill={"algorithm": "sha256-tree-v1", "digest": "b" * 64},
        ),
        source="",
    )
    action.args.kind = "toolbox"
    action.args.timeout = 1800
    action.spec = Namespace(
        image_repository="toolbox",
        image_tag="unit",
        namespace="unit",
        app="runner",
    )

    executor = module.workflow(action)
    callbacks = [type(callback).__name__ for callback in executor.callbacks]

    assert executors == [executor]
    assert executor.context is action.context
    assert callbacks == ["K8SAuth", "HarborAuth", "ConfirmWorkflow"]
    assert "EnsureNamespace" not in callbacks
    assert "HarborBuild" not in callbacks


def test_workflow_failure_emits_schema_valid_blocked_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Emit a schema-valid blocked report when input preparation fails.

    :param monkeypatch: Pytest fixture replacing preparation and report emission.

    :returns: None; assertions in the body validate the regression.
    """
    action = _workflow_action(
        target=_workflow_target(
            revision=None,
            skill=None,
        ),
        source="harbor.example.test/unit/source:latest",
    )
    action.args.describe = False
    action.args.dry_run = False
    action.args.log_level = "info"
    action.args.log_file = None
    captured = _captured_report(monkeypatch)

    def fail_prepare() -> None:
        """Simulate an invalid workflow input before callback construction.

        :returns: None; the helper records behavior through its side effects.
        :raises ValueError: Always, to trigger the blocked result path.

        """
        raise ValueError("unit_input_failure")

    monkeypatch.setattr(action, "prepare", fail_prepare)
    assert (
        action.execute(
            lambda: pytest.fail("invalid input must not construct callbacks")
        )
        == 0
    )
    Draft202012Validator(
        json.loads(
            (
                REPO_ROOT
                / "ci-skills"
                / "schemas"
                / "results"
                / "toolbox-workflow.schema.json"
            ).read_text(encoding="utf-8")
        )
    ).validate(captured)
    assert captured["status"] == STATUS.BLOCKED
    assert captured["errors"] == [
        {"source": "harbor_push", "reason": "unit_input_failure"}
    ]


def test_generated_workflow_report_resolves_nested_result_schema_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Validate a generated report through its installed nested result schema.

    :param monkeypatch: Pytest fixture replacing preparation and report emission.

    :returns: None; assertions require offline sibling ``$ref`` resolution.
    """
    revision = "a" * 40
    action = _workflow_action(
        target=_workflow_target(
            revision=revision,
            skill={
                "algorithm": "sha256-tree-v1",
                "digest": "b" * 64,
                "file_count": 1,
                "revision": {
                    "value": revision,
                    "source": "unit",
                    "verified": True,
                },
                "consuming_project": {"commit": None, "source": None},
            },
        ),
        source="harbor.example.test/unit/source:latest",
    )
    action.args.describe = False
    action.args.dry_run = True
    action.args.log_level = "info"
    action.args.log_file = None
    captured = _captured_report(monkeypatch)
    monkeypatch.setattr(action, "prepare", lambda: None)

    assert (
        action.execute(lambda: pytest.fail("dry-run must not construct callbacks")) == 0
    )
    assert captured["tested_revision"] == revision
    SCHEMA.validate_specification(captured, "results/toolbox-workflow.schema.json")


@pytest.mark.parametrize(
    ("kind", "argv", "destination", "expected"),
    (
        pytest.param(
            "harbor_push",
            ["push", "--tag", "unit"],
            "tag",
            "unit",
            id="harbor-push-image-tag-stays-single",
        ),
        pytest.param(
            "gitlab_runner_manager",
            ["deploy", "--tag", "ci13", "--tag", "unit"],
            "tag",
            ["ci13", "unit"],
            id="runner-manager-tag-repeats",
        ),
        pytest.param(
            "create_selfhosted_runner",
            ["create", "--label", "self-hosted", "--label", "linux"],
            "label",
            ["self-hosted", "linux"],
            id="github-runner-label-repeats",
        ),
    ),
)
def test_workflow_parser_repeats_only_declared_options(
    kind: str,
    argv: list[str],
    destination: str,
    expected: Union[str, list[str]],
) -> None:
    """Repeat an option only where the catalogue declares it repeatable.

    harbor_push uses --tag for one image tag; the runner manager uses it for a
    list of GitLab runner tags; create_selfhosted_runner repeats GitHub --label.

    :param kind: Workflow report kind whose parser is built.
    :param argv: Command arguments.
    :param destination: Parsed attribute holding the option value.
    :param expected: Parsed value.
    """
    parsed = WORKFLOWS.workflow_parser(kind).parse_args(argv)

    assert getattr(parsed, destination) == expected


@pytest.mark.parametrize(
    "digest",
    (
        "sha256:" + "a" * 64,
        "sha256:" + "A" + "a" * 63,
        "sha256:" + "a" * 63,
        "sha256:" + "g" + "a" * 63,
        "sha512:" + "a" * 64,
    ),
)
def test_registry_digest_has_one_exact_sha256_shape(digest: str) -> None:
    """Accept an exact lowercase digest and reject one encoding drift at a time.

    :param digest: Candidate differing from the immutable valid baseline in one field.
    """
    baseline = "sha256:" + "a" * 64
    assert REGISTRY.is_registry_digest(digest) is (digest == baseline)


def test_toolbox_actions_mutation_hardening_all_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise every parser, workflow action, namespace, build, and delete branch."""
    from types import SimpleNamespace

    k8s_mod = import_script_module("lib.python.core.kubernetes.resources")
    runner_opts = import_script_module("lib.python.core.runner_options")
    scope_mod = import_script_module("lib.python.core.kubernetes.runner_scope")
    arc_mod = import_script_module("lib.python.core.github.arc")
    endpoints = import_script_module("lib.python.core.endpoints")

    # 1. workflow_parser
    parser_calls: list[tuple[object, object]] = []
    real_parser = WORKFLOWS.parser

    def _spy_parser(purpose: str, *, kind: str | None = None) -> object:
        parser_calls.append((purpose, kind))
        return real_parser(purpose, kind=kind)

    monkeypatch.setattr(WORKFLOWS, "parser", _spy_parser)
    p_runner = WORKFLOWS.workflow_parser("create_selfhosted_runner")
    entry_runner = WORKFLOWS.COMMANDS[
        WORKFLOWS.COMMAND_BY_KIND["create_selfhosted_runner"]
    ]
    assert parser_calls[-1] == (entry_runner["purpose"], "create_selfhosted_runner")
    assert p_runner.epilog is not None
    assert p_runner.epilog.endswith(
        f" Toolbox input schema: {WORKFLOWS.SCHEMA_DIRECTORY / WORKFLOWS.TOOLBOX_SCHEMA}"
    )

    # Verify epilog concatenation when base epilog is None vs non-empty string
    class _StubParser:
        def __init__(self, epilog: str | None) -> None:
            self.epilog = epilog
            self.defaults: dict[str, object] = {}
            self.args_added: list[tuple[tuple[object, ...], dict[str, object]]] = []

        def set_defaults(self, **kw: object) -> None:
            self.defaults.update(kw)

        def add_argument(self, *a: object, **kw: object) -> None:
            self.args_added.append((a, kw))

    stub_none = _StubParser(None)
    monkeypatch.setattr(WORKFLOWS, "parser", lambda *_a, **_k: stub_none)
    WORKFLOWS.workflow_parser("create_selfhosted_runner")
    assert (
        stub_none.epilog
        == f" Toolbox input schema: {WORKFLOWS.SCHEMA_DIRECTORY / WORKFLOWS.TOOLBOX_SCHEMA}"
    )
    stub_base = _StubParser("BASE.")
    monkeypatch.setattr(WORKFLOWS, "parser", lambda *_a, **_k: stub_base)
    WORKFLOWS.workflow_parser("create_selfhosted_runner")
    assert (
        stub_base.epilog
        == f"BASE. Toolbox input schema: {WORKFLOWS.SCHEMA_DIRECTORY / WORKFLOWS.TOOLBOX_SCHEMA}"
    )
    monkeypatch.setattr(WORKFLOWS, "parser", real_parser)

    p_push = WORKFLOWS.workflow_parser("harbor_push")
    assert "Toolbox input schema" not in (p_push.epilog or "")
    assert p_runner.parse_args([]).action is None
    with pytest.raises(SystemExit):
        p_runner.parse_args(["bogus-action"])
    parsed_t = p_runner.parse_args(["create", "--timeout", "42"])
    assert parsed_t.timeout == 42 and type(parsed_t.timeout) is int
    with pytest.raises(SystemExit):
        p_runner.parse_args(["create", "--timeout", "not-int"])

    help_by_opt = {
        opt: act.help for act in p_runner._actions for opt in act.option_strings
    }
    for opt, expected_help in entry_runner["options"].items():
        assert help_by_opt[opt] == expected_help

    # 2. WorkflowAction._validate
    seen_pnames: list[object] = []
    monkeypatch.setattr(
        WORKFLOWS, "validate_project_name", lambda v: seen_pnames.append(v)
    )
    act_v = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            action="push",
            apply=True,
            dry_run=False,
            confirm_plan="sha256:x",
            timeout=1,
            project_name="proj-1",
            source_image="s",
            repository="r",
            tag="t",
        )
    )
    act_v._validate()
    assert seen_pnames == ["proj-1"]

    act_v_no_pn = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            action="push",
            apply=False,
            dry_run=False,
            confirm_plan=None,
            timeout=1,
            source_image="s",
            repository="r",
            tag="t",
        )
    )
    act_v_no_pn._validate()
    assert seen_pnames[-1] is None

    for bad_ns, expected_err in (
        (
            Namespace(
                kind="harbor_push",
                action="",
                apply=False,
                dry_run=False,
                confirm_plan=None,
                timeout=1,
            ),
            "action_required",
        ),
        (
            Namespace(
                kind="harbor_push",
                action="push",
                apply=True,
                dry_run=True,
                confirm_plan=None,
                timeout=1,
            ),
            "apply_and_dry_run_conflict",
        ),
        (
            Namespace(
                kind="harbor_push",
                action="push",
                apply=False,
                dry_run=False,
                confirm_plan="sha256:a",
                timeout=1,
            ),
            "confirm_plan_requires_apply",
        ),
        (
            Namespace(
                kind="harbor_push",
                action="push",
                apply=False,
                dry_run=False,
                confirm_plan=None,
                timeout=0,
            ),
            "timeout_must_be_positive",
        ),
        (
            Namespace(
                kind="harbor_push",
                action="push",
                apply=False,
                dry_run=False,
                confirm_plan=None,
                timeout=-1,
            ),
            "timeout_must_be_positive",
        ),
    ):
        with pytest.raises(ValueError) as v_err:
            WORKFLOWS.WorkflowAction(bad_ns)._validate()
        assert str(v_err.value) == expected_err

    miss_calls: list[tuple[object, object]] = []
    monkeypatch.setattr(
        WORKFLOWS,
        "missing_required_options",
        lambda cmd, a: miss_calls.append((cmd, a)) or ["--a", "--b"],
    )
    with pytest.raises(ValueError) as miss_err:
        act_v_no_pn._validate()
    assert str(miss_err.value) == "missing_options:--a,--b"
    assert miss_calls == [(WORKFLOWS.COMMAND_BY_KIND["harbor_push"], act_v_no_pn.args)]
    monkeypatch.undo()

    # 3. WorkflowAction._workload
    spec_doc = _toolbox_document(
        {"method": "deb", "url": "https://example.test/tool.deb", "sha256": "a" * 64}
    )
    spec_doc["spec"]["baseImage"] = "harbor.example.test/unit/base@sha256:" + "a" * 64
    spec_doc["spec"]["image"] = {"repository": "unit-tb", "tag": "latest"}
    spec_doc["spec"]["build"] = {"namespace": "spec-ns", "app": "unit-tb"}
    spec_path = tmp_path / "toolbox.json"
    spec_path.write_text(json.dumps(spec_doc), encoding="utf-8")
    spec_obj = TOOLBOX.ToolboxSpec.from_path(spec_path)
    base_target = TARGET.Target(
        github=TARGET.GitHubTarget(
            "github.example.test",
            "owner/repo",
            token_file=tmp_path / "gh.tok",
            arc_token_file=tmp_path / "arc.tok",
        ),
        gitlab=None,
        kubernetes=TARGET.KubernetesTarget("ctx", "https://api.example.test", None),
        harbor=TARGET.HarborTarget("https://h.example.test", "h.example.test", "unit"),
        source_file=tmp_path / "target.toml",
        source_kind="user",
    )

    # harbor_push returns without setting runner
    push_act = WORKFLOWS.WorkflowAction(
        Namespace(kind="harbor_push", action="push", timeout=10)
    )
    push_act.target = base_target
    push_act._workload()
    assert not hasattr(push_act, "runner")

    # build_toolbox: minimal Namespace with spec fallback (project_name must not inject runner_tags)
    bt_spec = WORKFLOWS.WorkflowAction(
        Namespace(kind="toolbox", action="create", timeout=30, project_name="proj-x")
    )
    bt_spec.target = base_target
    bt_spec.spec = spec_obj
    bt_spec._workload()
    assert bt_spec.runner == WORKFLOWS.RunnerAction(
        "spec-ns", "unit-tb", "", (), 30, ownership_id=None
    )

    # build_toolbox: explicit args without spec
    bt_args = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="toolbox",
            action="create",
            timeout=45,
            namespace="arg-ns",
            name="arg-name",
            runner_root="/opt/r",
            label=["l1", "l2"],
        )
    )
    bt_args.target = base_target
    bt_args._workload()
    assert bt_args.runner == WORKFLOWS.RunnerAction(
        "arg-ns", "arg-name", "/opt/r", ("l1", "l2"), 45, ownership_id=None
    )

    # build_toolbox: missing namespace or name
    for bad_bt_ns, bad_bt_name in (("", "n"), ("ns", "")):
        bt_bad = WORKFLOWS.WorkflowAction(
            Namespace(
                kind="toolbox",
                action="create",
                timeout=30,
                namespace=bad_bt_ns,
                name=bad_bt_name,
            )
        )
        bt_bad.target = base_target
        with pytest.raises(ValueError) as bt_err:
            bt_bad._workload()
        assert str(bt_err.value) == "namespace_and_name_required"

    # create_selfhosted_runner: missing repo identity and namespace
    monkeypatch.chdir(tmp_path)
    no_gh_target = TARGET.Target(
        github=None,
        gitlab=None,
        kubernetes=base_target.kubernetes,
        harbor=base_target.harbor,
        source_file=base_target.source_file,
    )
    sr_no_id = WORKFLOWS.WorkflowAction(
        Namespace(kind="create_selfhosted_runner", action="delete", timeout=30)
    )
    sr_no_id.target = no_gh_target
    with pytest.raises(ValueError) as sr_name_err:
        sr_no_id._workload()
    assert str(sr_name_err.value) == "repository_identity_required: provide --name"

    sr_no_ns = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner", action="delete", timeout=30, name="r1"
        )
    )
    sr_no_ns.target = no_gh_target
    with pytest.raises(ValueError) as sr_id_err:
        sr_no_ns._workload()
    assert str(sr_id_err.value) == "repository_identity_required: provide --namespace"

    sr_no_gh_ok = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="delete",
            timeout=30,
            name="r1",
            namespace="exp-ns",
        )
    )
    sr_no_gh_ok.target = no_gh_target
    sr_no_gh_ok._workload()
    assert sr_no_gh_ok.runner.namespace == "exp-ns"

    # create_selfhosted_runner: verify resolve_name receives argument="--name" and ownership_id exact
    rn_args_seen: list[dict[str, object]] = []
    real_resolve_name = WORKFLOWS.resolve_name
    monkeypatch.setattr(
        WORKFLOWS,
        "resolve_name",
        lambda raw, ident, **kw: (
            rn_args_seen.append({"argument": kw.get("argument")})
            or real_resolve_name(raw, ident, **kw)
        ),
    )
    sr_ok = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=60,
            runner_root="/opt/runner",
        )
    )
    sr_ok.target = base_target
    sr_ok.spec = spec_obj
    sr_ok._workload()
    assert rn_args_seen[0] == {"argument": "--name"}
    expected_oid = WORKFLOWS.plan_digest(
        {
            "host": "github.example.test",
            "repository": "owner/repo",
            "name": sr_ok.resolved_runner_name.value,
        }
    )[: WORKFLOWS.RUN_ID_LIMIT]
    assert sr_ok.runner.ownership_id == expected_oid
    assert sr_ok.runner.source_root == "/opt/runner"
    assert sr_ok.runner.timeout == 60
    assert (
        sr_ok.context.runner_scopes[
            scope_mod.scope_key(scope_mod.ScopePurpose.RUNNER, sr_ok.runner.namespace)
        ].source
        == scope_mod.ScopeSource.OPERATION_CREATED
    )
    assert (
        sr_ok.context.runner_scopes[
            scope_mod.scope_key(scope_mod.ScopePurpose.BUILD, "spec-ns")
        ].purpose
        == scope_mod.ScopePurpose.BUILD
    )
    monkeypatch.setattr(WORKFLOWS, "resolve_name", real_resolve_name)

    # Same namespace as spec -> no BUILD scope entry; explicit namespace -> EXPLICIT source
    sr_same = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=60,
            namespace="spec-ns",
            runner_root="/opt/runner",
        )
    )
    sr_same.target = base_target
    sr_same.spec = spec_obj
    sr_same._workload()
    assert (
        scope_mod.scope_key(scope_mod.ScopePurpose.BUILD, "spec-ns")
        not in sr_same.context.runner_scopes
    )
    assert (
        sr_same.context.runner_scopes[
            scope_mod.scope_key(scope_mod.ScopePurpose.RUNNER, "spec-ns")
        ].source
        == scope_mod.ScopeSource.EXPLICIT
    )

    # Missing runner_root or empty labels -> runner_root_and_labels_required
    sr_no_root = WORKFLOWS.WorkflowAction(
        Namespace(kind="create_selfhosted_runner", action="create", timeout=60)
    )
    sr_no_root.target = base_target
    with pytest.raises(ValueError) as no_root_err:
        sr_no_root._workload()
    assert str(no_root_err.value) == "runner_root_and_labels_required"

    real_runner_tags = WORKFLOWS.runner_tags
    monkeypatch.setattr(WORKFLOWS, "runner_tags", lambda *_a, **_k: ())
    sr_no_lbl = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=60,
            runner_root="/opt/runner",
        )
    )
    sr_no_lbl.target = base_target
    with pytest.raises(ValueError) as no_lbl_err:
        sr_no_lbl._workload()
    assert str(no_lbl_err.value) == "runner_root_and_labels_required"
    monkeypatch.setattr(WORKFLOWS, "runner_tags", real_runner_tags)

    # Persistent mode rejects every individual ARC flag
    for arc_flag, arc_val in (
        ("arc_controller_namespace", "arc-sys"),
        ("arc_controller_release", "arc-rel"),
        ("chart_version", "0.10.0"),
        ("min_runners", "1"),
        ("max_runners", "3"),
    ):
        sr_p_bad = WORKFLOWS.WorkflowAction(
            Namespace(
                kind="create_selfhosted_runner",
                action="create",
                timeout=60,
                runner_root="/opt/runner",
                **{arc_flag: arc_val},
            )
        )
        sr_p_bad.target = base_target
        with pytest.raises(ValueError) as arc_p_err:
            sr_p_bad._workload()
        assert str(arc_p_err.value) == runner_opts.ARC_OPTIONS_REQUIRE_EPHEMERAL

    # Ephemeral mode: minimal Namespace (missing optional attrs), explicit attrs, delete without token, create without token, label rejection
    sr_eph_min = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=60,
            runner_root="/opt/runner",
            runner_mode="ephemeral",
        )
    )
    sr_eph_min.target = base_target
    sr_eph_min._workload()
    assert sr_eph_min.arc is not None
    assert sr_eph_min.arc.namespace == sr_eph_min.runner.namespace
    assert sr_eph_min.arc.scale_set_name == sr_eph_min.runner.name
    assert sr_eph_min.arc.source_root == "/opt/runner"
    assert sr_eph_min.arc.timeout == 60
    assert sr_eph_min.arc.ownership_id == sr_eph_min.runner.ownership_id
    assert sr_eph_min.arc.controller_namespace == sr_eph_min.runner.namespace
    assert sr_eph_min.arc.controller_namespace_explicit is False
    assert (
        sr_eph_min.arc.controller_release == runner_opts.DEFAULT_ARC_CONTROLLER_RELEASE
    )
    assert sr_eph_min.arc.min_runners == 0
    assert sr_eph_min.arc.max_runners == 1
    assert sr_eph_min.arc.token_file == tmp_path / "arc.tok"

    sr_eph_full = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=75,
            runner_root="/opt/runner",
            runner_mode="ephemeral",
            min_runners="2",
            max_runners="5",
            chart_version="0.10.0",
            arc_controller_namespace="arc-ctrl-ns",
            arc_controller_release="my-arc-ctrl",
        )
    )
    sr_eph_full.target = base_target
    sr_eph_full._workload()
    assert sr_eph_full.arc is not None
    assert sr_eph_full.arc.min_runners == 2
    assert sr_eph_full.arc.max_runners == 5
    assert sr_eph_full.arc.requested_chart_version == "0.10.0"
    assert sr_eph_full.arc.controller_namespace == "arc-ctrl-ns"
    assert sr_eph_full.arc.controller_namespace_explicit is True
    assert sr_eph_full.arc.controller_release == "my-arc-ctrl"

    sr_eph_del = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="delete",
            timeout=60,
            name="r1",
            namespace="del-ns",
            runner_mode="ephemeral",
        )
    )
    sr_eph_del.target = no_gh_target
    sr_eph_del._workload()
    assert sr_eph_del.arc is not None and sr_eph_del.arc.token_file is None

    gh_no_arc_target = TARGET.Target(
        github=TARGET.GitHubTarget(
            "github.example.test",
            "owner/repo",
            token_file=tmp_path / "gh.tok",
            arc_token_file=None,
        ),
        gitlab=None,
        kubernetes=base_target.kubernetes,
        harbor=base_target.harbor,
        source_file=base_target.source_file,
    )
    sr_eph_no_tok = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=60,
            name="r1",
            namespace="del-ns",
            runner_root="/opt/runner",
            runner_mode="ephemeral",
        )
    )
    sr_eph_no_tok.target = gh_no_arc_target
    with pytest.raises(ValueError) as no_tok_err:
        sr_eph_no_tok._workload()
    assert str(no_tok_err.value) == WORKFLOWS.ARC_TOKEN_FILE_REQUIRED

    sr_eph_lbl = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="create",
            timeout=60,
            runner_root="/opt/runner",
            runner_mode="ephemeral",
            label=["extra"],
        )
    )
    sr_eph_lbl.target = base_target
    with pytest.raises(ValueError) as eph_lbl_err:
        sr_eph_lbl._workload()
    assert str(eph_lbl_err.value) == runner_opts.ARC_REJECTS_RUNNER_LABELS

    # 4. WorkflowAction.prepare
    rt_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    bs_calls: list[tuple[object, object]] = []
    monkeypatch.setattr(
        WORKFLOWS,
        "resolve_target",
        lambda *a, **kw: rt_calls.append((a, kw)) or base_target,
    )
    monkeypatch.setattr(
        WORKFLOWS,
        "bind_sources",
        lambda t, *, revision=None: bs_calls.append((t, revision)) or t,
    )
    # Missing spec for create and update -> spec_required
    for req_spec_action in ("create", "update"):
        act_no_spec = WORKFLOWS.WorkflowAction(
            Namespace(
                kind="toolbox",
                action=req_spec_action,
                apply=False,
                dry_run=True,
                confirm_plan=None,
                timeout=30,
                target="/tmp/t.toml",
                binding="b1",
                revision="rev1",
                spec="",
            )
        )
        monkeypatch.setattr(WORKFLOWS, "missing_required_options", lambda *_a: ())
        with pytest.raises(ValueError) as sp_err:
            act_no_spec.prepare()
        assert str(sp_err.value) == "spec_required"

    # harbor_push without spec attr, dry_run=True vs dry_run=False
    hp_dry = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            action="push",
            apply=False,
            dry_run=True,
            confirm_plan=None,
            timeout=30,
            target="/tmp/t.toml",
            binding="b1",
            revision="rev-dry",
            source_image="s",
            repository="r",
            tag="t",
        )
    )
    hp_dry.prepare()
    assert hp_dry.context.args is hp_dry.args
    assert rt_calls[-1] == (
        ("/tmp/t.toml", "b1"),
        {"dry_run": True, "required_surfaces": ("harbor",)},
    )
    assert bs_calls == []

    # create_selfhosted_runner delete -> (github, kubernetes); create -> full requires; build_toolbox delete -> full requires
    for k_p, a_p, sp_p, exp_surf in (
        ("create_selfhosted_runner", "delete", "", ("github", "kubernetes")),
        (
            "create_selfhosted_runner",
            "create",
            str(spec_path),
            tuple(
                WORKFLOWS.COMMANDS[
                    WORKFLOWS.COMMAND_BY_KIND["create_selfhosted_runner"]
                ]["requires"]
            ),
        ),
        (
            "toolbox",
            "delete",
            str(spec_path),
            tuple(WORKFLOWS.COMMANDS[WORKFLOWS.COMMAND_BY_KIND["toolbox"]]["requires"]),
        ),
    ):
        prep_a = WORKFLOWS.WorkflowAction(
            Namespace(
                kind=k_p,
                action=a_p,
                apply=False,
                dry_run=False,
                confirm_plan=None,
                timeout=30,
                target="/tmp/t.toml",
                binding="b2",
                revision="rev-live",
                spec=sp_p,
                runner_root="/opt/r",
            )
        )
        prep_a.prepare()
        assert rt_calls[-1][1]["required_surfaces"] == exp_surf
        assert rt_calls[-1][1]["dry_run"] is False
        assert bs_calls[-1] == (base_target, "rev-live")
        if sp_p:
            assert prep_a.resolved_base == spec_obj.base_image

    # spec without @sha256: -> resolved_base stays None
    tag_spec_doc = _toolbox_document(
        {"method": "deb", "url": "https://example.test/tool.deb", "sha256": "a" * 64}
    )
    tag_spec_doc["spec"]["baseImage"] = "harbor.example.test/unit/base:latest"
    tag_spec_doc["spec"]["image"] = {"repository": "unit-tb", "tag": "latest"}
    tag_spec_doc["spec"]["build"] = {"namespace": "spec-ns", "app": "unit-tb"}
    tag_spec_path = tmp_path / "toolbox-tag.json"
    tag_spec_path.write_text(json.dumps(tag_spec_doc), encoding="utf-8")
    prep_tag = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="toolbox",
            action="create",
            apply=False,
            dry_run=True,
            confirm_plan=None,
            timeout=30,
            target="/tmp/t.toml",
            binding="b2",
            revision=None,
            spec=str(tag_spec_path),
        )
    )
    prep_tag.prepare()
    assert prep_tag.resolved_base is None
    monkeypatch.undo()

    # 5. WorkflowAction.prepare_build_candidate
    pbc_act = WORKFLOWS.WorkflowAction(
        Namespace(kind="toolbox", action="update", timeout=30, project_name="my-proj")
    )
    pbc_act.spec = spec_obj
    pbc_act.resolved_base = None
    digest_calls: list[tuple[str, str]] = []
    fake_harbor_pbc = SimpleNamespace(
        target=base_target.harbor,
        dockerconfig={"auths": {}},
        digest=lambda repo, tag: (
            digest_calls.append((repo, tag)) or "sha256:" + "1" * 64
        ),
    )
    fake_state_pbc = DELIVERY_STATE.DeliveryState()
    fake_state_pbc.harbor = fake_harbor_pbc
    fake_state_pbc.kubernetes = object()
    with pytest.raises(ValueError) as pbc_err:
        pbc_act.prepare_build_candidate(fake_state_pbc)
    assert str(pbc_err.value) == "build_plan_missing"

    pbc_act.resolved_base = spec_obj.base_image
    rbc_calls: list[tuple[object, object, object]] = []

    def _spy_rbc(
        pref: object, k8s: object, *, preserve_existing: bool = False
    ) -> tuple[object, bool]:
        rbc_calls.append((pref, k8s, preserve_existing))
        return pref, False

    monkeypatch.setattr(WORKFLOWS, "resolve_build_candidate", _spy_rbc)
    cand = pbc_act.prepare_build_candidate(fake_state_pbc)
    assert cand is not None
    assert rbc_calls[0][2] is True
    assert cand.candidate_reference == WORKFLOWS.build_candidate_reference(
        spec_obj.fingerprint, name_prefix="my-proj"
    )
    assert cand.digest_lookup("tag1") == "sha256:" + "1" * 64
    assert digest_calls == [("unit-tb", "tag1")]
    monkeypatch.undo()

    # 6. WorkflowAction.fingerprint (capture full exact document dict)
    fp_docs: list[dict[str, object]] = []
    monkeypatch.setattr(
        WORKFLOWS, "plan_digest", lambda doc: fp_docs.append(doc) or "sha256:fp"
    )
    sr_eph_full.spec = spec_obj
    sr_eph_full.resolved_base = spec_obj.base_image
    sr_eph_full.resolved_source = "h/p/src@sha256:" + "b" * 64
    sr_eph_full.build_candidate = SimpleNamespace(image="h/p/cand:1")
    sr_eph_full.args.source_image = "src:1"
    sr_eph_full.args.repository = "repo1"
    sr_eph_full.args.tag = "tag1"
    sr_eph_full.args.image = "img:1"
    sr_eph_full.args.project_name = "p-fp"
    sr_eph_full.context.runner_scopes = {
        scope_mod.scope_key(
            scope_mod.ScopePurpose.RUNNER, "ns1"
        ): scope_mod.ScopeObservation(
            scope_mod.ScopePurpose.RUNNER,
            "ns1",
            scope_mod.ScopeSource.EXPLICIT,
            uid="uid-ns1",
            ownership=scope_mod.ScopeOwnership.BORROWED,
        )
    }
    sr_eph_full.target = TARGET.Target(
        github=base_target.github,
        gitlab=None,
        kubernetes=base_target.kubernetes,
        harbor=base_target.harbor,
        source_file=base_target.source_file,
        source_kind="user",
        skill={"version": 1},
        tested_revision="rev-fp",
    )
    for ctrl_obj, exp_chart, exp_own, tok_f in (
        (
            SimpleNamespace(chart_version="0.10.1", borrowed=True, owned=False),
            "0.10.1",
            arc_mod.ArcControllerOwnership.BORROWED.value,
            tmp_path / "arc.tok",
        ),
        (
            SimpleNamespace(chart_version="0.10.2", borrowed=False, owned=True),
            "0.10.2",
            arc_mod.ArcControllerOwnership.OWNED.value,
            None,
        ),
        (
            None,
            "0.10.0",
            arc_mod.ArcControllerOwnership.PLANNED_OWNED.value,
            tmp_path / "arc.tok",
        ),
    ):
        fp_docs.clear()
        sr_eph_full.context.arc_controller = ctrl_obj
        sr_eph_full.arc = arc_mod.ArcAction(
            namespace=sr_eph_full.arc.namespace,
            scale_set_name=sr_eph_full.arc.scale_set_name,
            source_root=sr_eph_full.arc.source_root,
            timeout=sr_eph_full.arc.timeout,
            ownership_id=sr_eph_full.arc.ownership_id,
            controller_namespace="arc-ctrl-ns",
            controller_namespace_explicit=True,
            controller_release="my-arc-ctrl",
            requested_chart_version="0.10.0",
            min_runners=2,
            max_runners=5,
            token_file=tok_f,
        )
        assert sr_eph_full.fingerprint() == "sha256:fp"
        doc = fp_docs[0]
        assert doc["github"]["token_file"] == str(tmp_path / "gh.tok")
        assert doc["github"]["arc_token_file"] == str(tmp_path / "arc.tok")
        assert doc["project_name"] == "p-fp"
        assert doc["consumer_name"] == sr_eph_full.consumer_name.value
        assert doc["identity"] == {
            "repository": sr_eph_full.repository_identity.reference,
            "source": sr_eph_full.repository_identity.source,
            "name": sr_eph_full.resolved_runner_name.value,
            "name_source": sr_eph_full.resolved_runner_name.source,
        }
        assert doc["scopes"] == [
            {
                "namespace": "ns1",
                "uid": "uid-ns1",
                "ownership": scope_mod.ScopeOwnership.BORROWED,
                "source": scope_mod.ScopeSource.EXPLICIT,
            }
        ]
        assert doc["kind"] == "create_selfhosted_runner"
        assert doc["operation"] == "create"
        assert doc["skill"] == {"version": 1}
        assert doc["tested_revision"] == "rev-fp"
        assert doc["target_file"] == str(base_target.source_file)
        assert doc["target_source"] == "user"
        assert doc["kubernetes"] == {
            "context": "ctx",
            "server": "https://api.example.test",
        }
        assert doc["harbor"] == {"url": "https://h.example.test", "project": "unit"}
        assert doc["registry_inputs"] == {
            "source_image": "src:1",
            "repository": "repo1",
            "tag": "tag1",
            "image": "img:1",
        }
        assert doc["specification"] == spec_obj.fingerprint
        assert doc["build_candidate"] == "h/p/cand:1"
        assert doc["base_image"] == spec_obj.base_image
        assert doc["source_image"] == "h/p/src@sha256:" + "b" * 64
        assert doc["runner"] is not None
        assert doc["runner_mode"] == "ephemeral"
        assert doc["arc"] == {
            "controller_namespace": "arc-ctrl-ns",
            "controller_release": "my-arc-ctrl",
            "chart_version": exp_chart,
            "controller_ownership": exp_own,
            "min_runners": 2,
            "max_runners": 5,
            "token_file": str(tok_f) if tok_f is not None else None,
        }
    monkeypatch.undo()

    # 7. WorkflowAction._records
    class _PlainCB:
        pass

    class _ChildCB:
        pass

    rec_act = WORKFLOWS.WorkflowAction(Namespace(kind="harbor_push", action="push"))
    deferred_cb = WORKFLOWS.DeferredCallback(rec_act, lambda _a: _ChildCB())
    deferred_cb.child = _ChildCB()
    rec_act.context.results = {
        _PlainCB(): {"ignored": True},
        _PlainCB(): {"verified": True, "n": 1},
        deferred_cb: {"verified": True, "n": 2},
    }
    rec_act.resolved_runner_name = sr_eph_full.resolved_runner_name
    rec_act.resolved_description = SimpleNamespace(value="desc", source="default")
    rec_act.context.runner_scopes = sr_eph_full.context.runner_scopes
    scope_rec_calls: list[tuple[object, ...]] = []
    real_scope_rec = WORKFLOWS.scope_record
    monkeypatch.setattr(
        WORKFLOWS,
        "scope_record",
        lambda *a: scope_rec_calls.append(a) or real_scope_rec(*a),
    )
    recs = rec_act._records()
    assert recs[0] == {"callback": "_PlainCB", "verified": True, "n": 1}
    assert recs[1] == {"callback": "_ChildCB", "verified": True, "n": 2}
    assert scope_rec_calls[0][1] is rec_act.resolved_runner_name
    assert scope_rec_calls[0][2] is rec_act.resolved_description

    rec_bad = WORKFLOWS.WorkflowAction(Namespace(kind="harbor_push", action="push"))
    rec_bad.context.results = {_PlainCB(): {"verified": True, "bad": object()}}
    with pytest.raises(TypeError) as non_json_err:
        rec_bad._records()
    assert str(non_json_err.value) == "workflow_record_requires_json"
    monkeypatch.undo()

    # 8. WorkflowAction._execute and execute
    emitted: list[tuple[dict[str, object], object]] = []
    monkeypatch.setattr(
        WORKFLOWS, "emit_result", lambda payload, a: emitted.append((payload, a)) or 0
    )
    # describe=True
    desc_act = WORKFLOWS.WorkflowAction(
        Namespace(kind="harbor_push", describe=True, log_level="info", log_file=None)
    )
    assert desc_act.execute(lambda: pytest.fail("describe")) == 0
    assert emitted[-1] == (
        WORKFLOWS.describe(WORKFLOWS.COMMAND_BY_KIND["harbor_push"]),
        desc_act.args,
    )

    # report() args, trace_artifact conditions, routing, filters, cleanup, apply vs plan vs dry-run
    rep_calls: list[tuple[object, ...]] = []
    real_report = WORKFLOWS.report
    monkeypatch.setattr(
        WORKFLOWS, "report", lambda *a: rep_calls.append(a) or real_report(*a)
    )

    route_obj = TARGET.GitLabRoute(
        endpoints.GITLAB_PRIVATE_TABLE, "kubernetes", "harbor", "default"
    )
    routed_target = TARGET.Target(
        github=base_target.github,
        gitlab=TARGET.GitLabTarget(
            "https://gl.example.test", "gl.example.test", route=route_obj
        ),
        kubernetes=base_target.kubernetes,
        harbor=base_target.harbor,
        source_file=tmp_path / "routed.toml",
        source_kind="user",
    )

    for log_lvl, log_f, expect_trace, is_apply, is_dry, exp_status in (
        ("debug", tmp_path / "t.log", True, False, True, STATUS.DRY_RUN),
        ("info", tmp_path / "t.log", False, False, False, STATUS.PLANNED),
        ("debug", None, False, True, False, STATUS.PASS),
    ):
        emitted.clear()
        rep_calls.clear()
        ex_act = WORKFLOWS.WorkflowAction(
            Namespace(
                kind="create_selfhosted_runner",
                action="create",
                describe=False,
                dry_run=is_dry,
                apply=is_apply,
                log_level=log_lvl,
                log_file=log_f,
            )
        )
        ex_act.target = routed_target
        ex_act.arc = sr_eph_full.arc
        ex_act.runner_mode = "ephemeral"
        ex_act.context.arc_controller = SimpleNamespace(
            chart_version="0.10.9", borrowed=False, owned=True
        )
        ex_act.context.access_evidence = {"github": "ok"}
        ex_act.context.results = {_PlainCB(): {"verified": True, "ok": 1}}
        monkeypatch.setattr(ex_act, "prepare", lambda: None)
        monkeypatch.setattr(ex_act, "fingerprint", lambda: "sha256:d")
        ex_act.execute(lambda: SimpleNamespace(run=lambda: None))
        assert rep_calls == [("create_selfhosted_runner", "", {}, [], [])]
        out = emitted[-1][0]
        assert out["target"] == str(tmp_path / "routed.toml")
        assert out["status"] == exp_status
        assert out["access"] == {"github": "ok"}
        assert out["operation"] == "create"
        assert len(out["records"]) == 1
        assert ("trace_artifact" in out) is expect_trace
        if expect_trace:
            assert out["trace_artifact"] == str(log_f)
        assert out["filters"] == {
            "runner_mode": "ephemeral",
            "controller_namespace": "arc-ctrl-ns",
            "controller_release": "my-arc-ctrl",
            "chart_version": "0.10.9",
            "min_runners": 2,
            "max_runners": 5,
        }
        assert out[endpoints.ROUTING_RESULT_KEY] == route_obj.as_dict()
        assert out["schema_version"] == WORKFLOWS.ROUTED_RESULT_SCHEMA_VERSION
        if not is_dry:
            assert out["cleanup"] == {"status": STATUS.PASS, "failures": []}

    # Failure with no results -> no cleanup key, no target attr -> no crash; failure with results + cleanup_failures -> BLOCKED
    emitted.clear()
    fail_no_t = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            describe=False,
            dry_run=False,
            apply=False,
            log_level="info",
            log_file=None,
        )
    )
    monkeypatch.setattr(
        fail_no_t, "prepare", lambda: (_ for _ in ()).throw(ValueError("boom"))
    )
    fail_no_t.execute(lambda: pytest.fail("never"))
    assert "cleanup" not in emitted[-1][0]
    assert emitted[-1][0]["operation"] is None

    emitted.clear()
    fail_clean = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            action="push",
            describe=False,
            dry_run=False,
            apply=True,
            log_level="info",
            log_file=None,
        )
    )
    fail_clean.target = base_target
    fail_clean.context.results = {_PlainCB(): {"plain": 1}}
    fail_clean.context.cleanup_failures = [{"reason": "stuck"}]
    monkeypatch.setattr(fail_clean, "prepare", lambda: None)
    fail_clean.execute(
        lambda: SimpleNamespace(
            run=lambda: (_ for _ in ()).throw(ValueError("mid-run"))
        )
    )
    assert emitted[-1][0]["cleanup"] == {
        "status": STATUS.BLOCKED,
        "failures": [{"reason": "stuck"}],
    }

    # Both apply=False (PLANNED) and apply=True (PASS) with empty context.results emit cleanup!
    for empty_apply in (False, True):
        emitted.clear()
        ok_empty_res = WORKFLOWS.WorkflowAction(
            Namespace(
                kind="harbor_push",
                action="push",
                describe=False,
                dry_run=False,
                apply=empty_apply,
                log_level="info",
                log_file=None,
            )
        )
        ok_empty_res.target = base_target
        monkeypatch.setattr(ok_empty_res, "prepare", lambda: None)
        ok_empty_res.execute(lambda: SimpleNamespace(run=lambda: None))
        assert ok_empty_res.context.results == {}
        assert emitted[-1][0]["cleanup"] == {"status": STATUS.PASS, "failures": []}
    monkeypatch.undo()

    # 9. ConfirmWorkflow (read_config, is_configured, run)
    cw_local_act = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="create_selfhosted_runner",
            action="delete",
            apply=False,
            confirm_plan=None,
        )
    )
    cw_local = WORKFLOWS.ConfirmWorkflow(cw_local_act)
    cw_state = DELIVERY_STATE.DeliveryState()
    cw_local.bind(cw_state)
    assert cw_local.read_config() == {}
    assert cw_local.is_configured() is True

    cw_harbor_act = WORKFLOWS.WorkflowAction(
        Namespace(
            kind="harbor_push",
            action="push",
            apply=True,
            confirm_plan="wrong",
            source_image="harbor.example.test/unit/src:v1",
            image="harbor.example.test/unit/pub@sha256:" + "d" * 64,
        )
    )
    cw_harbor_act.spec = TOOLBOX.ToolboxSpec.from_path(tag_spec_path)
    cw_harbor_act.target = base_target
    cw_harbor = WORKFLOWS.ConfirmWorkflow(cw_harbor_act)
    cw_harbor.bind(cw_state)
    assert cw_harbor.is_configured() is False
    with pytest.raises(TARGET.TargetError):
        cw_harbor.read_config()

    inspected: list[str] = []
    digest_hex = "sha256:" + "c" * 64
    cw_state.harbor = SimpleNamespace(
        target=base_target.harbor,
        credential=object(),
        inspect=lambda img: inspected.append(img) or digest_hex,
    )
    assert cw_harbor.read_config() == {}
    assert cw_harbor.is_configured() is True
    pbc_seen_states: list[object] = []
    monkeypatch.setattr(
        cw_harbor_act,
        "prepare_build_candidate",
        lambda st: pbc_seen_states.append(st),
    )
    monkeypatch.setattr(cw_harbor_act, "fingerprint", lambda: "sha256:expected")
    with pytest.raises(ValueError) as cw_mm:
        cw_harbor.run()
    assert str(cw_mm.value) == "confirm_plan_mismatch_rerun_plan"
    assert inspected == [
        "harbor.example.test/unit/base:latest",
        "harbor.example.test/unit/src:v1",
    ]
    assert cw_harbor_act.resolved_base == f"harbor.example.test/unit/base@{digest_hex}"
    assert cw_state.source_image == f"harbor.example.test/unit/src@{digest_hex}"
    assert cw_state.published_image == "harbor.example.test/unit/pub@sha256:" + "d" * 64
    assert pbc_seen_states == [cw_state]

    # When resolved_base already set, base_image is NOT re-inspected; minimal Namespace without source_image/image works
    inspected.clear()
    cw_local_act.spec = spec_obj
    cw_local_act.resolved_base = spec_obj.base_image
    cw_local_act.target = base_target
    monkeypatch.setattr(cw_local_act, "prepare_build_candidate", lambda _st: None)
    monkeypatch.setattr(cw_local_act, "fingerprint", lambda: "sha256:loc")
    cw_res = cw_local.run()
    assert cw_res == {"plan_digest": "sha256:loc"}
    assert inspected == []
    monkeypatch.undo()

    # 10. EnsureNamespace (run & cleanup)
    ens_act = WORKFLOWS.WorkflowAction(Namespace(kind="toolbox", action="create"))
    ens_act.runner = WORKFLOWS.RunnerAction("run-ns", "app", "", (), 30)
    ens_act.spec = None
    ens_state = DELIVERY_STATE.DeliveryState()
    read_calls_ns: list[tuple[str, str, str]] = []
    ens_state.kubernetes = SimpleNamespace(
        read=lambda k, n, ns: read_calls_ns.append((k, n, ns)) or None
    )
    applied_docs: list[dict[str, object]] = []
    cleanup_expected: list[object] = []

    class _FakeRS:
        def __init__(self, k8s: object, ns: str, op: str) -> None:
            self.k8s = k8s
            self.ns = ns
            self.op = op
            self.created: list[tuple[str, str]] = []
            self.evidence: list[dict[str, object]] = []

        def apply(self, doc: dict[str, object]) -> dict[str, object]:
            applied_docs.append(doc)
            name = doc["metadata"]["name"]
            self.created.append(("Namespace", name))
            ev = {
                "kind": "Namespace",
                "name": name,
                "uid": f"uid-{name}",
                "action": STATUS.APPLIED,
            }
            self.evidence.append(ev)
            return ev

        def cleanup_created(self, *, expected_uids: object = None) -> None:
            cleanup_expected.append(expected_uids)

    obs_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(WORKFLOWS, "ResourceSet", _FakeRS)
    monkeypatch.setattr(
        WORKFLOWS,
        "observe_namespace",
        lambda *a, **kw: obs_calls.append((a, kw)),
    )

    ens_state.runner_scopes = {
        scope_mod.scope_key(
            scope_mod.ScopePurpose.RUNNER, "run-ns"
        ): scope_mod.ScopeObservation(
            scope_mod.ScopePurpose.RUNNER,
            "run-ns",
            scope_mod.ScopeSource.OPERATION_CREATED,
        ),
        scope_mod.scope_key(
            scope_mod.ScopePurpose.BUILD, "other-ns"
        ): scope_mod.ScopeObservation(
            scope_mod.ScopePurpose.BUILD,
            "other-ns",
            scope_mod.ScopeSource.TOOLBOX_DEFAULT,
        ),
    }
    ens_cb = WORKFLOWS.EnsureNamespace(ens_act)
    ens_cb.bind(ens_state)
    ens_out = ens_cb.run()
    assert ens_out["verified"] is True
    assert read_calls_ns == [("namespace", "run-ns", "")]
    assert applied_docs == [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "run-ns"}}
    ]
    assert ens_cb._created[0].op == ens_act.runner.operation
    assert len(obs_calls) == 1
    assert obs_calls[0] == (
        (ens_state, ens_state.kubernetes),
        {
            "namespace": "run-ns",
            "purpose": scope_mod.ScopePurpose.RUNNER,
            "source": scope_mod.ScopeSource.OPERATION_CREATED,
            "operation": ens_act.runner.operation,
            "required": True,
        },
    )

    # Cleanup with missing uid when runner_scopes present -> CLEANUP_IDENTITY_MISSING
    ens_state.failed = True
    saved_ev = ens_cb._created[0].evidence[0]
    ens_cb._created[0].evidence = [{"kind": "Namespace", "name": "run-ns"}]
    with pytest.raises(k8s_mod.KubernetesError) as cid_err:
        ens_cb.cleanup()
    assert str(cid_err.value) == WORKFLOWS.CLEANUP_IDENTITY_MISSING

    # Cleanup with valid uid -> passes expected_uids and marks scope removed
    ens_cb._created[0].evidence = [saved_ev]
    assert ens_cb.cleanup() == {}
    assert cleanup_expected[-1] == {("Namespace", "run-ns"): "uid-run-ns"}
    assert (
        ens_state.runner_scopes[
            scope_mod.scope_key(scope_mod.ScopePurpose.RUNNER, "run-ns")
        ].cleanup_status
        == STATUS.PASS
    )

    # Cleanup with empty runner_scopes -> expected_uids=None (even without uid in evidence)
    ens_state.runner_scopes = {}
    ens_cb._created[0].evidence = [{"kind": "Namespace", "name": "run-ns"}]
    assert ens_cb.cleanup() == {}
    assert cleanup_expected[-1] is None
    monkeypatch.undo()

    # 11. RegistryToolboxCallback.is_configured & HarborBuild
    rtc_act = WORKFLOWS.WorkflowAction(Namespace(kind="toolbox", action="create"))
    rtc_act.target = TARGET.Target(
        github=None,
        gitlab=None,
        kubernetes=base_target.kubernetes,
        harbor=None,
        source_file=base_target.source_file,
    )
    rtc_cb = WORKFLOWS.RegistryToolboxCallback(rtc_act)
    rtc_st = DELIVERY_STATE.DeliveryState()
    rtc_st.kubernetes = SimpleNamespace(target=base_target.kubernetes)
    rtc_cb.bind(rtc_st)
    WORKFLOWS.K8SCallback.read_config(rtc_cb)
    assert rtc_cb.is_configured() is False

    hb_cb = WORKFLOWS.HarborBuild(rtc_act)
    assert hb_cb._builder is None and hb_cb._candidate_snapshot is None
    hb_st = DELIVERY_STATE.DeliveryState()
    hb_st.harbor = fake_harbor_pbc
    hb_cb.bind(hb_st)
    with pytest.raises(ValueError) as hb_run_err:
        hb_cb.run()
    assert str(hb_run_err.value) == "build_collection_required"

    # collect: spec None + resolved_base set, spec set + resolved_base None, build None
    rtc_act.build_candidate = SimpleNamespace(image="h/p/c:1")
    rtc_act.spec = None
    rtc_act.resolved_base = "base@sha256:" + "a" * 64
    with pytest.raises(ValueError) as hb_c1:
        hb_cb.collect()
    assert str(hb_c1.value) == "build_plan_missing"

    rtc_act.spec = spec_obj
    rtc_act.resolved_base = None
    with pytest.raises(ValueError) as hb_c2:
        hb_cb.collect()
    assert str(hb_c2.value) == "build_plan_missing"

    rtc_act.resolved_base = spec_obj.base_image
    rtc_act.build_candidate = None
    monkeypatch.setattr(rtc_act, "prepare_build_candidate", lambda _s: None)
    with pytest.raises(ValueError) as hb_c3:
        hb_cb.collect()
    assert str(hb_c3.value) == "build_plan_missing"

    # cleanup: _builder None + state.failed False with snapshot -> restore NOT called
    restored: list[bool] = []
    cleaned_b: list[bool] = []
    hb_cb._candidate_snapshot = SimpleNamespace(restore=lambda: restored.append(True))
    hb_st.failed = False
    assert hb_cb.cleanup() == {}
    assert restored == []
    hb_cb._builder = SimpleNamespace(cleanup=lambda: cleaned_b.append(True))
    hb_st.failed = True
    assert hb_cb.cleanup() == {}
    assert cleaned_b == [True] and restored == [True]
    monkeypatch.undo()

    # 12. DeleteToolbox.run
    dt_act = WORKFLOWS.WorkflowAction(
        Namespace(kind="toolbox", action="delete", project_name="cons-p")
    )
    dt_cb = WORKFLOWS.DeleteToolbox(dt_act)
    dt_st = DELIVERY_STATE.DeliveryState()
    dt_cb.bind(dt_st)
    with pytest.raises(ValueError) as dt_miss:
        dt_cb.run()
    assert str(dt_miss.value) == "toolbox_spec_missing"

    dt_act.spec = spec_obj
    dt_read_calls: list[tuple[str, str, str]] = []
    dt_current: list[object] = []
    dt_owns_val: list[bool] = [True]
    dt_del_bc_calls: list[tuple[str, str]] = []
    dt_del_bc_ret: list[bool] = [False]
    dt_rs_init: list[tuple[object, str, str]] = []

    class _FakeDelRS:
        def __init__(self, k8s: object, ns: str, op: str) -> None:
            dt_rs_init.append((k8s, ns, op))

        def owns(self, doc: object) -> bool:
            assert doc is not None
            return dt_owns_val[0]

        def delete(self, kind: str, name: str) -> bool:
            dt_del_bc_calls.append((kind, name))
            return dt_del_bc_ret[0]

    dt_digest_calls: list[tuple[str, str]] = []
    dt_digest_map: dict[tuple[str, str], str | None] = {}
    dt_del_tag_calls: list[tuple[str, str]] = []
    dt_del_tag_true: set[str] = set()
    dt_st.kubernetes = SimpleNamespace(
        read=lambda k, n, ns: dt_read_calls.append((k, n, ns)) or dt_current[0]
    )
    dt_st.harbor = SimpleNamespace(
        target=base_target.harbor,
        digest=lambda r, ref: (
            dt_digest_calls.append((r, ref)) or dt_digest_map.get((r, ref))
        ),
        delete_tag=lambda r, ref: (
            dt_del_tag_calls.append((r, ref)) or (ref in dt_del_tag_true)
        ),
    )
    monkeypatch.setattr(WORKFLOWS, "ResourceSet", _FakeDelRS)

    # Owned BuildConfig with matching image prefix & digest -> adds extra-tag; only tag delete returns True -> APPLIED
    extra_digest = "sha256:" + "d" * 64
    dt_current.append(
        {
            "metadata": {
                "annotations": {
                    WORKFLOWS.IMAGE_ANNOTATION: "h.example.test/unit/unit-tb:extra-tag",
                    WORKFLOWS.DIGEST_ANNOTATION: extra_digest,
                }
            }
        }
    )
    dt_digest_map[("unit-tb", "extra-tag")] = extra_digest
    dt_del_tag_true.add("extra-tag")
    dt_res1 = dt_cb.run()
    assert dt_res1 == {
        "action": STATUS.APPLIED,
        "verified": True,
        "namespace": "spec-ns",
        "name": "unit-tb",
    }
    assert dt_rs_init[-1] == (dt_st.kubernetes, "spec-ns", WORKFLOWS.MANAGED_VALUE)
    assert dt_read_calls[-1] == ("BuildConfig", "unit-tb", "spec-ns")
    assert dt_del_bc_calls[-1] == ("BuildConfig", "unit-tb")
    expected_refs = sorted(
        {
            "latest",
            WORKFLOWS.build_candidate_reference(spec_obj.fingerprint),
            WORKFLOWS.build_candidate_reference(
                spec_obj.fingerprint, name_prefix="cons-p"
            ),
            "extra-tag",
        }
    )
    assert dt_del_tag_calls == [("unit-tb", r) for r in expected_refs]
    assert dt_digest_calls == [("unit-tb", "extra-tag")]

    # Edge cases where extra reference is NOT added (empty ref, missing digest, digest mismatch, unowned, None)
    base_refs = sorted(
        {
            "latest",
            WORKFLOWS.build_candidate_reference(spec_obj.fingerprint),
            WORKFLOWS.build_candidate_reference(
                spec_obj.fingerprint, name_prefix="cons-p"
            ),
        }
    )
    dt_del_tag_true.clear()
    for doc_case, owns_case, bc_del_case, exp_act in (
        (
            {
                "metadata": {
                    "annotations": {
                        WORKFLOWS.IMAGE_ANNOTATION: "h.example.test/unit/unit-tb:"
                    }
                }
            },
            True,
            True,
            STATUS.APPLIED,
        ),
        (
            {
                "metadata": {
                    "annotations": {
                        WORKFLOWS.IMAGE_ANNOTATION: "h.example.test/unit/unit-tb:no-dig",
                    }
                }
            },
            True,
            False,
            STATUS.NO_OP,
        ),
        (
            {
                "metadata": {
                    "annotations": {
                        WORKFLOWS.IMAGE_ANNOTATION: "h.example.test/unit/unit-tb:wrong-dig",
                        WORKFLOWS.DIGEST_ANNOTATION: "sha256:" + "e" * 64,
                    }
                }
            },
            True,
            False,
            STATUS.NO_OP,
        ),
        (
            {"metadata": {"annotations": {}}},
            True,
            False,
            STATUS.NO_OP,
        ),
        (
            dt_current[0],
            False,
            False,
            STATUS.NO_OP,
        ),
        (
            None,
            True,
            False,
            STATUS.NO_OP,
        ),
    ):
        dt_current[0] = doc_case
        dt_owns_val[0] = owns_case
        dt_del_bc_ret[0] = bc_del_case
        dt_del_tag_calls.clear()
        dt_digest_calls.clear()
        out_c = dt_cb.run()
        assert out_c["action"] == exp_act
        assert dt_del_tag_calls == [("unit-tb", r) for r in base_refs]
