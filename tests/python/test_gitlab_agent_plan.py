"""Verify that native fresh-connect observations are bound to confirmation."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import yaml
from conftest import import_script_module
from test_gitlab_agent_connection import NATIVE, OBSERVATION, THIRD_CONNECTION_ID
from test_gitlab_agent_installation import (
    BASELINE,
    IDENTITIES,
    SELECTION_CASE,
    WORKLOAD,
    Stage,
)

PLAN = import_script_module("lib.python.core.gitlab.cluster_agent.plan")
PROVIDER = import_script_module("lib.python.core.gitlab.cluster_agent.provider")
OCI = import_script_module("lib.python.core.oci")
CONNECTION = import_script_module("lib.python.core.gitlab.cluster_agent.connection")

CLUSTER_UID = "fixture-cluster"
NAMESPACE_UID = "fixture-namespace"
REVISION = "a" * 40
IMAGE_DIGEST = "sha256:" + "a" * 64
PLATFORM_DIGEST = "sha256:" + "b" * 64
KAS = PROVIDER.KASMetadata(
    "18.5.2", "18.5.2", "wss://kas.example.test", "https://kas.example.test/k8s-proxy"
)
STALE = "confirm_plan_mismatch_rerun_live_plan"


def _expected_binding(
    authorities: PLAN.AgentAuthorities, selection: PLAN.ConnectSelection
) -> dict[str, object]:
    """Bind every declared authority and run field independently of the planner."""
    session = authorities.gitlab.session
    scope = selection.scope
    kas = authorities.kas
    return {
        "origin": session.origin,
        "project_id": selection.project.id,
        "project_path": selection.project.path,
        "agent_name": selection.agent_name,
        "run_id": scope.run_id,
        "namespace": scope.namespace,
        "owns_namespace": scope.owns_namespace,
        "release": selection.release,
        "cluster_uid": authorities.cluster_uid,
        "context": authorities.kubernetes.configuration.context,
        "server": authorities.kubernetes.configuration.server,
        "gitlab_version": kas.gitlab_version,
        "kas_version": kas.version,
        "kas_address": kas.address,
        "kas_proxy_url": kas.proxy_url,
        "candidate_revision": session.skill["revision"]["value"],
        "functional_digest": session.skill["functional_digest"],
    }


@pytest.mark.parametrize(
    ("changed", "reason"),
    (
        (None, None),
        ("owned_namespace_absent", None),
        ("candidate", STALE),
        ("project", "agent_plan_project_mismatch"),
        ("namespace_cluster", "agent_plan_cluster_changed"),
        ("namespace", STALE),
        ("kas", STALE),
        ("image", STALE),
        ("cluster", "agent_plan_cluster_changed"),
        ("chart", "agent_plan_chart_pin_mismatch"),
        ("chart_occupied", "agent_chart_resource_collision"),
        ("namespace_replaced", "agent_plan_namespace_changed"),
        ("owned_namespace_occupied", "agent_plan_namespace_collision"),
    ),
)
def test_fresh_connect_confirmation(
    monkeypatch: pytest.MonkeyPatch, changed: str | None, reason: str | None
) -> None:
    """Change one observation on an isolated copy and require fresh confirmation."""
    wire = json.loads(BASELINE)
    chart = PLAN.VerifiedChart(Path("fixture-agent.tgz"), PLAN.CHART_SHA256)
    image = OCI.ImageManifestIdentity(
        IMAGE_DIGEST, frozenset((IMAGE_DIGEST, PLATFORM_DIGEST))
    )
    selection = SELECTION_CASE
    if changed == "owned_namespace_absent":
        selection = replace(
            selection, scope=replace(selection.scope, owns_namespace=True)
        )
    selected_namespace_uid = None if selection.scope.owns_namespace else NAMESPACE_UID
    kubernetes = Mock()
    kubernetes.read.return_value = None
    kubernetes.configuration = SimpleNamespace(
        context="fixture", server="https://kube.example.test"
    )
    session = SimpleNamespace(
        origin="https://gitlab.example.test",
        skill={"revision": {"value": REVISION}, "functional_digest": "c" * 64},
    )
    authorities = PLAN.AgentAuthorities(
        SimpleNamespace(session=session),
        Mock(),
        kubernetes,
        selection.project,
        KAS,
        CLUSTER_UID,
    )
    read_scope = Mock(return_value=(CLUSTER_UID, NAMESPACE_UID))
    absence = Mock(return_value=SimpleNamespace(cluster_uid=CLUSTER_UID))
    helm = Mock()
    helm.render.return_value = yaml.safe_dump_all(wire[Stage.RENDER])
    monkeypatch.setattr(PLAN, "read_agent_cluster_scope", read_scope)
    monkeypatch.setattr(PLAN, "verify_agent_logical_absence", absence)
    helm_factory = Mock(return_value=helm)
    monkeypatch.setattr(PLAN, "HelmClient", helm_factory)
    deadline = PLAN.RequestDeadline(30, monotonic=lambda: 0)

    expected = PLAN.prepare_fresh_connect(
        authorities, selection, chart, image, deadline=deadline
    )
    expected_values = PLAN.agent_chart_values(
        selection, KAS, PLAN.agent_secret_name(selection), IMAGE_DIGEST
    )
    assert expected == PLAN.FreshConnectPlan(
        selected_namespace_uid,
        PLAN.plan_digest(
            {
                **_expected_binding(authorities, selection),
                "operation": "connect",
                "namespace_uid": selected_namespace_uid,
                "chart_version": PLAN.CHART_VERSION,
                "chart_sha256": PLAN.CHART_SHA256,
                "image": PLAN.IMAGE_TAG,
                "image_digest": IMAGE_DIGEST,
                "runtime_digests": sorted((IMAGE_DIGEST, PLATFORM_DIGEST)),
                "values": expected_values,
                "resources": [
                    {
                        "api_version": version,
                        "kind": kind,
                        "namespace": namespace,
                        "name": WORKLOAD,
                    }
                    for version, kind, namespace, _ in IDENTITIES
                ],
            }
        ),
    )
    namespace_read = call("Namespace", selection.scope.namespace, "", timeout=30)
    chart_reads = [
        call(native_kind, WORKLOAD, namespace)
        for _, _, namespace, native_kind in IDENTITIES
    ]
    if selection.scope.owns_namespace:
        read_scope.assert_not_called()
        assert kubernetes.read.call_args_list == [
            namespace_read,
            *chart_reads,
            namespace_read,
        ]
    else:
        assert read_scope.call_args_list == [
            call(kubernetes, selection.scope.namespace),
            call(kubernetes, selection.scope.namespace),
        ]
        assert kubernetes.read.call_args_list == chart_reads
    absence.assert_called_once_with(
        authorities.gitlab, kubernetes, selection, timeout=30, parallel=True
    )
    helm_factory.assert_called_once_with(kubernetes)
    helm.render.assert_called_once_with(
        selection.release,
        selection.scope.namespace,
        chart,
        expected_values,
        timeout=30,
    )
    if changed == "candidate":
        session.skill["revision"]["value"] = "b" * 40
    elif changed == "project":
        authorities = replace(
            authorities, project=replace(selection.project, id=selection.project.id + 1)
        )
    elif changed == "namespace_cluster":
        read_scope.return_value = ("different-cluster", NAMESPACE_UID)
    elif changed == "namespace":
        read_scope.return_value = (CLUSTER_UID, "new-namespace")
    elif changed == "kas":
        authorities = replace(authorities, kas=replace(KAS, version="19.0.0"))
    elif changed == "image":
        next_digest = "sha256:" + "d" * 64
        image = OCI.ImageManifestIdentity(next_digest, frozenset((next_digest,)))
    elif changed == "cluster":
        absence.return_value = SimpleNamespace(cluster_uid="different-cluster")
    elif changed == "chart":
        chart = replace(chart, sha256="d" * 64)
    elif changed == "chart_occupied":
        kubernetes.read.return_value = wire[Stage.AFTER][0]
    elif changed == "namespace_replaced":
        read_scope.side_effect = (
            (CLUSTER_UID, NAMESPACE_UID),
            (CLUSTER_UID, "replacement-namespace"),
        )
    elif changed == "owned_namespace_occupied":
        selection = replace(
            selection, scope=replace(selection.scope, owns_namespace=True)
        )
        kubernetes.read.return_value = {"metadata": {"uid": NAMESPACE_UID}}

    if reason is None:
        current = PLAN.prepare_fresh_connect(
            authorities, selection, chart, image, deadline=deadline
        )
        current.require_confirmation(expected.digest)
        assert current == expected
    else:
        with pytest.raises((PLAN.KubernetesError, ValueError), match=f"^{reason}$"):
            current = PLAN.prepare_fresh_connect(
                authorities, selection, chart, image, deadline=deadline
            )
            current.require_confirmation(expected.digest)
    kubernetes.apply.assert_not_called()
    helm.install_fresh.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "change"),
    (
        ("connect", "order"),
        ("connect", "heartbeat"),
        ("connect", "connection_id"),
        ("connect", "pod_uid"),
        ("connect", "revision"),
        ("delete", "unchanged"),
        ("delete", "revision"),
    ),
)
def test_repeat_confirmation_uses_native_proof_without_writes(
    monkeypatch: pytest.MonkeyPatch, kind: str, change: str
) -> None:
    """Recheck authoritative facts for each repeat operation before accepting its digest."""
    selection = SELECTION_CASE
    kubernetes = Mock()
    kubernetes.configuration = SimpleNamespace(
        context="fixture", server="https://kube.example.test"
    )
    session = SimpleNamespace(
        origin="https://gitlab.example.test",
        skill={"revision": {"value": REVISION}, "functional_digest": "c" * 64},
    )
    authorities = PLAN.AgentAuthorities(
        SimpleNamespace(session=session),
        Mock(),
        kubernetes,
        selection.project,
        KAS,
        CLUSTER_UID,
    )
    journal = PLAN.RecoveryRecord(
        "journal", "5", {"state": "CONNECTED", "run_id": selection.scope.run_id}
    )
    image = OCI.ImageManifestIdentity(IMAGE_DIGEST, frozenset((IMAGE_DIGEST,)))
    chart = PLAN.VerifiedChart(Path("fixture.tgz"), PLAN.CHART_SHA256)
    first = CONNECTION.ConnectedAgentPod(NATIVE, OBSERVATION)
    second = CONNECTION.ConnectedAgentPod(
        replace(NATIVE, connection_id="43", pod_name="second-pod"),
        replace(OBSERVATION, uid="second-pod-uid"),
    )
    current = PLAN.AgentConnectivity(journal, (second, first))
    existing = Mock(return_value=current)
    absent = Mock(
        return_value=PLAN.LogicalAgentAbsence(
            selection.project, selection.release, CLUSTER_UID
        )
    )
    monkeypatch.setattr(PLAN, "verify_existing_agent", existing)
    monkeypatch.setattr(PLAN, "verify_agent_logical_absence", absent)
    deadline = PLAN.RequestDeadline(30, monotonic=lambda: 0)
    if kind == "connect":
        operation = PLAN.observe_repeat_connect
        parameters = (authorities, selection, journal, chart, image)
        expected = existing
    else:
        operation = PLAN.observe_repeat_delete
        parameters = (authorities, selection)
        expected = absent

    digest, observation = operation(*parameters, deadline=deadline)
    assert observation == expected.return_value
    if kind == "connect":
        expected_document = {
            **_expected_binding(authorities, selection),
            "operation": "connect",
            "ownership": journal.document,
            "journal_uid": journal.uid,
            "journal_version": journal.resource_version,
            "connections": [
                {
                    "connection": {
                        key: value
                        for key, value in asdict(item.connection).items()
                        if key != "connected_at"
                    },
                    "pod": asdict(item.pod),
                }
                for item in (first, second)
            ],
        }
        existing.assert_called_once_with(
            authorities.gitlab,
            kubernetes,
            selection,
            journal,
            KAS,
            chart,
            image,
            timeout=30,
        )
        absent.assert_not_called()
        if change == "heartbeat":
            first = replace(
                first, connection=replace(NATIVE, connected_at="2026-01-01T12:00:00Z")
            )
        elif change == "connection_id":
            first = replace(
                first, connection=replace(NATIVE, connection_id=THIRD_CONNECTION_ID)
            )
        elif change == "pod_uid":
            first = replace(first, pod=replace(OBSERVATION, uid="replacement-pod"))
        existing.return_value = PLAN.AgentConnectivity(journal, (first, second))
    else:
        expected_document = {
            **_expected_binding(authorities, selection),
            "operation": "delete",
            "logical_absence": True,
        }
        absent.assert_called_once_with(
            authorities.gitlab, kubernetes, selection, timeout=30
        )
        existing.assert_not_called()
    assert digest == PLAN.plan_digest(expected_document)
    if change == "revision":
        session.skill["revision"]["value"] = "b" * 40
    if change in {"revision", "connection_id", "pod_uid"}:
        with pytest.raises(ValueError, match=f"^{STALE}$"):
            operation(*parameters, confirmation=digest, deadline=deadline)
    else:
        assert operation(*parameters, confirmation=digest, deadline=deadline) == (
            digest,
            expected.return_value,
        )
    assert expected.call_count == 2
    kubernetes.apply.assert_not_called()
    kubernetes.delete.assert_not_called()


@pytest.mark.parametrize("supplied", ("", "different-confirmation"))
def test_fresh_plan_refuses_invalid_confirmation(supplied: str) -> None:
    """An empty or stale apply confirmation cannot authorize an installation."""
    plan = PLAN.FreshConnectPlan(None, "expected-confirmation")

    with pytest.raises(ValueError, match=f"^{STALE}$"):
        plan.require_confirmation(supplied)


def test_repeat_delete_rejects_absence_from_another_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid empty scope on another cluster cannot authorize repeat deletion."""
    selection = SELECTION_CASE
    kubernetes = Mock()
    authorities = PLAN.AgentAuthorities(
        Mock(), Mock(), kubernetes, selection.project, KAS, CLUSTER_UID
    )
    absent = Mock(
        return_value=PLAN.LogicalAgentAbsence(
            selection.project, selection.release, "different-cluster"
        )
    )
    monkeypatch.setattr(PLAN, "verify_agent_logical_absence", absent)

    with pytest.raises(PLAN.KubernetesError, match="^agent_plan_cluster_changed$"):
        PLAN.observe_repeat_delete(
            authorities,
            selection,
            deadline=PLAN.RequestDeadline(30, monotonic=lambda: 0),
        )

    absent.assert_called_once_with(
        authorities.gitlab, kubernetes, selection, timeout=30
    )
    kubernetes.apply.assert_not_called()
    kubernetes.delete.assert_not_called()
