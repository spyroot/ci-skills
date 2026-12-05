"""Exercise Agent authority read-back without provider mutation."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Final
from unittest.mock import Mock

import pytest
from conftest import import_script_module

AUTHORITY = import_script_module("lib.python.core.gitlab.cluster_agent.authority")
PROVIDER = import_script_module("lib.python.core.gitlab.cluster_agent.provider")
BINDING = import_script_module("lib.python.core.project_binding")
ENDPOINTS = import_script_module("lib.python.core.endpoints")
TARGET = import_script_module("lib.python.core.target")
CLI_API = import_script_module("lib.python.core.cli_api")

PROJECT = "consumer/project"
PROJECT_ID = 41
CLUSTER_UID = "fixture-cluster-uid"
SKILL = MappingProxyType(
    {"revision": MappingProxyType({"verified": True, "value": "a" * 40})}
)
ACCESS = MappingProxyType(
    {
        "status": "PASS",
        "target": MappingProxyType({"id": PROJECT_ID, "full_path": PROJECT}),
    }
)
KAS = PROVIDER.KASMetadata(
    "18.5.2",
    "18.5.2",
    "wss://kas.example.test",
    "https://kas.example.test/k8s-proxy",
)
UNRESOLVED: Final = "agent_target_unresolved"
REVISION: Final = SKILL["revision"]["value"]
READ_BUDGET: Final = 30
READ_ORDER: Final = (
    "bind_gitlab",
    "gitlab_client",
    "check_access",
    "agent_provider",
    "project",
    "kas",
    "bind_kubernetes",
    "kubernetes_service",
    "verify_kubernetes",
    "read_cluster_uid",
)
# Source kinds project_binding.resolve_target_file reports for each route.
ARGV_TARGET_SOURCE: Final = "argv:--target"
ENV_TARGET_SOURCE: Final = f"env:{BINDING.TARGET_ENV}"
# The caller selection appended to the source when it passed --gitlab private.
PRIVATE_SELECTION: Final = (
    f"{ENDPOINTS.ROUTING_ARGV_PREFIX}{ENDPOINTS.GITLAB_TARGET_OPTION}"
    f"={ENDPOINTS.GITLAB_PRIVATE_SELECTOR}"
)


@pytest.mark.parametrize(
    ("changed", "reason", "reads"),
    (
        (None, None, len(READ_ORDER)),
        ("source_file", UNRESOLVED, 0),
        ("target_reference", UNRESOLVED, 0),
        ("installed_revision", "agent_candidate_unverified", 1),
        ("numeric_revision_flag", "agent_candidate_unverified", 1),
        ("project_access", "agent_project_access_unverified", 3),
        ("boolean_project_id", "JSON integer required", 3),
        ("canonical_path", "agent_project_identity_mismatch", 5),
        ("bound_skill", "agent_candidate_changed", 7),
        ("expired", CLI_API.REQUEST_DEADLINE_EXCEEDED, 9),
    ),
)
def test_observe_agent_authorities(
    target_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: str | None,
    reason: str | None,
    reads: int,
) -> None:
    """Vary one invariant on an isolated copy of the read-only fixture."""
    selected = AUTHORITY.resolve_agent_target(
        str(target_file), None, PROJECT, None, dry_run=True
    )
    skill = {"revision": dict(SKILL["revision"])}
    access = {"status": ACCESS["status"], "target": dict(ACCESS["target"])}
    project = PROVIDER.AgentProject(PROJECT_ID, PROJECT)
    bound_skill = {"revision": dict(SKILL["revision"])}
    if changed in {"source_file", "target_reference"}:
        selected = replace(selected, target=replace(selected.target, **{changed: None}))
    elif changed == "installed_revision":
        skill["revision"]["verified"] = False
    elif changed == "numeric_revision_flag":
        skill["revision"]["verified"] = 1
    elif changed == "project_access":
        access["status"] = "BLOCKED"
    elif changed == "boolean_project_id":
        access["target"]["id"] = True
    elif changed == "canonical_path":
        project = replace(project, path="consumer/replaced")
    elif changed == "bound_skill":
        bound_skill["revision"]["value"] = "b" * 40

    gitlab_session = SimpleNamespace(skill=skill)
    gitlab_bind = Mock(return_value=gitlab_session)
    gitlab_access = Mock(return_value=access)
    gitlab_client = Mock()
    glab_factory = Mock(return_value=gitlab_client)
    provider = Mock()
    provider_factory = Mock(return_value=provider)
    provider.project.return_value = project
    provider.kas.return_value = KAS
    bound = replace(selected.target, skill=bound_skill)
    kube_bind = Mock(return_value=bound)
    kubernetes = Mock()
    kube_service = Mock(return_value=kubernetes)
    cluster_read = Mock(return_value=CLUSTER_UID)
    clock = [0.0]

    def bind_kubernetes(*_args: object, **_kwargs: object) -> TARGET.Target:
        clock[0] = 5.25
        return bound

    def verify_kubernetes() -> None:
        clock[0] = READ_BUDGET if changed == "expired" else 8.25

    kube_bind.side_effect = bind_kubernetes
    kubernetes.verify.side_effect = verify_kubernetes
    order = Mock()
    callbacks = (
        gitlab_bind,
        glab_factory,
        gitlab_access,
        provider_factory,
        provider.project,
        provider.kas,
        kube_bind,
        kube_service,
        kubernetes.verify,
        cluster_read,
    )
    for name, callback in zip(READ_ORDER, callbacks, strict=True):
        order.attach_mock(callback, name)
    monkeypatch.setattr(AUTHORITY, "bind_gitlab_session", gitlab_bind)
    monkeypatch.setattr(AUTHORITY, "check_gitlab_operation_access", gitlab_access)
    monkeypatch.setattr(AUTHORITY, "GlabAPIClient", glab_factory)
    monkeypatch.setattr(AUTHORITY, "AgentProvider", provider_factory)
    monkeypatch.setattr(AUTHORITY, "bind_sources", kube_bind)
    monkeypatch.setattr(AUTHORITY, "KubernetesService", kube_service)
    monkeypatch.setattr(AUTHORITY, "read_agent_cluster_uid", cluster_read)
    deadline = AUTHORITY.RequestDeadline(READ_BUDGET, monotonic=lambda: clock[0])
    prior = target_file.read_bytes()

    if reason is not None:
        with pytest.raises(
            (AUTHORITY.TargetError, AUTHORITY.APIError, TypeError), match=f"^{reason}$"
        ):
            AUTHORITY.observe_authorities(
                selected, revision=REVISION, deadline=deadline
            )
        cluster_read.assert_not_called()
        assert [call[0] for call in order.mock_calls] == list(READ_ORDER[:reads])
        assert target_file.read_bytes() == prior
        return

    observed = AUTHORITY.observe_authorities(
        selected, revision=REVISION, deadline=deadline
    )
    assert [call[0] for call in order.mock_calls] == list(READ_ORDER[:reads])
    assert observed.project == project
    assert observed.kas == KAS
    assert observed.cluster_uid == CLUSTER_UID
    assert observed.gitlab.session is gitlab_session
    assert observed.gitlab.target_id == PROJECT_ID
    assert observed.gitlab.api is gitlab_client
    assert observed.gitlab.access == ACCESS
    assert observed.provider is provider
    assert observed.kubernetes is kubernetes
    gitlab_bind.assert_called_once_with(
        TARGET.GitLabOperationTarget(selected.target.require_gitlab(), target_file),
        target_kind="project",
        target_reference=PROJECT,
        target_source=ARGV_TARGET_SOURCE,
        revision=REVISION,
    )
    glab_factory.assert_called_once_with(timeout=READ_BUDGET, deadline=deadline)
    gitlab_access.assert_called_once_with(gitlab_session, api_client=gitlab_client)
    provider_factory.assert_called_once_with(observed.gitlab)
    kube_bind.assert_called_once_with(
        replace(selected.target, active_surfaces=(ENDPOINTS.KUBERNETES_AUTHORITY,)),
        revision=REVISION,
    )
    kube_service.assert_called_once_with(bound, 25)
    kubernetes.verify.assert_called_once_with()
    assert kubernetes.timeout == 22
    cluster_read.assert_called_once_with(kubernetes)
    assert target_file.read_bytes() == prior


@pytest.mark.parametrize(
    ("fault", "reason"),
    (
        (None, None),
        ("source_file", UNRESOLVED),
        ("target_reference", UNRESOLVED),
        ("group", "agent_project_required"),
    ),
)
def test_resolve_agent_target_requires_project_and_provenance(
    target_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
    reason: str | None,
) -> None:
    """A project-scoped target must retain both provenance fields."""
    selected = AUTHORITY.resolve_agent_target(
        str(target_file), None, PROJECT, None, dry_run=True
    )
    target = selected.target
    if fault in {"source_file", "target_reference"}:
        target = replace(target, **{fault: None})
    resolve = Mock(return_value=target)
    reference = Mock(return_value=("group" if fault == "group" else "project", PROJECT))
    monkeypatch.setattr(AUTHORITY, "resolve_target", resolve)
    monkeypatch.setattr(AUTHORITY, "select_gitlab_reference", reference)
    selector = TARGET.GitLabSelection(ENDPOINTS.GITLAB_PRIVATE_SELECTOR)
    target_path = str(target_file)
    binding = str(target_file.with_name("binding.toml"))
    prior = target_file.read_bytes()

    if reason is None:
        actual = AUTHORITY.resolve_agent_target(
            target_path, binding, PROJECT, selector, dry_run=True
        )
        assert actual.target is target
        assert actual.project == PROJECT
    else:
        with pytest.raises(AUTHORITY.TargetError) as rejected:
            AUTHORITY.resolve_agent_target(
                target_path, binding, PROJECT, selector, dry_run=True
            )
        assert str(rejected.value) == reason

    resolve.assert_called_once_with(
        target_path,
        binding,
        dry_run=True,
        required_surfaces=(ENDPOINTS.GITLAB_AUTHORITY, ENDPOINTS.KUBERNETES_AUTHORITY),
        gitlab_selection=selector,
    )
    if fault in {"source_file", "target_reference"}:
        reference.assert_not_called()
    else:
        reference.assert_called_once_with(
            TARGET.GitLabOperationTarget(target.require_gitlab(), target_file),
            project=PROJECT,
        )
    assert target_file.read_bytes() == prior


@pytest.mark.parametrize(
    "selector",
    (None, ENDPOINTS.GITLAB_PRIVATE_SELECTOR),
    ids=("routing-default", "gitlab-private"),
)
@pytest.mark.parametrize(
    "from_environment", (False, True), ids=("target-argument", "target-environment")
)
def test_reported_target_source_names_the_route_and_selector_without_the_path(
    target_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    selector: str | None,
    from_environment: bool,
) -> None:
    """The reported source is the source kind plus the caller's GitLab selector.

    The command result carries this value as ``target_source``. It names how the
    target was found and the ``--gitlab`` value the caller passed, never the
    target file path that ``target_reference`` keeps.
    """
    monkeypatch.chdir(target_file.parent)
    monkeypatch.delenv(BINDING.BINDING_ENV, raising=False)
    monkeypatch.delenv(BINDING.TARGET_ENV, raising=False)
    if from_environment:
        monkeypatch.setenv(BINDING.TARGET_ENV, str(target_file))
    selected = AUTHORITY.resolve_agent_target(
        None if from_environment else str(target_file),
        None,
        PROJECT,
        TARGET.GitLabSelection(selector),
        dry_run=True,
    )

    reported = AUTHORITY.reported_target_source(selected.target)

    source = ENV_TARGET_SOURCE if from_environment else ARGV_TARGET_SOURCE
    assert reported == (source if selector is None else f"{source};{PRIVATE_SELECTION}")
    assert target_file.name not in reported
    assert str(target_file.resolve()) in selected.target.target_reference


def test_reported_target_source_refuses_a_target_without_a_source_kind(
    target_file: Path,
) -> None:
    """A target that skipped source resolution is not reported with a guessed source.

    ``load_target`` alone returns a Target with no ``source_kind``; only
    ``resolve_target`` classifies it.
    """
    selected = AUTHORITY.resolve_agent_target(
        str(target_file), None, PROJECT, None, dry_run=True
    )

    with pytest.raises(AUTHORITY.TargetError) as refused:
        AUTHORITY.reported_target_source(replace(selected.target, source_kind=None))

    assert str(refused.value) == UNRESOLVED
