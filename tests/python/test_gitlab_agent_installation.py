"""Offline tests of the exact Agent Helm inventory and its native ownership."""

from __future__ import annotations

import json
from enum import StrEnum
from typing import Final
from unittest.mock import call, create_autospec

import pytest
import yaml
from conftest import import_script_module

INSTALL = import_script_module("lib.python.core.gitlab.cluster_agent.installation")
NATIVE_HELM = import_script_module("lib.python.core.helm.native")
SELECTION = import_script_module("lib.python.core.gitlab.cluster_agent.selection")

PROJECT: Final = "consumer/project"
AGENT_NAME: Final = "consumer-agent"
NAMESPACE: Final = "consumer-agent-system"
ELSEWHERE: Final = "other-agent-system"
WORKLOAD: Final = "agent-workload"
API_VERSION: Final = "apiVersion"
KIND: Final = "kind"
METADATA: Final = "metadata"
ANNOTATIONS: Final = "annotations"
RELEASE_NAME: Final = "meta.helm.sh/release-name"
RELEASE_NAMESPACE: Final = "meta.helm.sh/release-namespace"
MANAGER: Final = "app.kubernetes.io/managed-by"
FIRST_OBJECT: Final = 0
OWNER_MISMATCH: Final = "agent_chart_resource_owner_mismatch"
RUNTIME_INVALID: Final = "agent_chart_resource_invalid"
SELECTION_CASE = SELECTION.ConnectSelection(
    project=SELECTION.AgentProject(42, PROJECT),
    agent_name=AGENT_NAME,
    scope=SELECTION.RunScope("owned-run", NAMESPACE, False),
    release="consumer-agent-release",
)


class Stage(StrEnum):
    """The exact manifest, absence read, and ownership read boundaries."""

    RENDER = "render"
    BEFORE = "before"
    AFTER = "after"


# Name and namespace remain exact while the API tuple names the native type.
IDENTITIES: Final = (
    ("apps/v1", "Deployment", NAMESPACE, "deployment.v1.apps"),
    ("v1", "ServiceAccount", NAMESPACE, "ServiceAccount"),
    ("v1", "Service", NAMESPACE, "Service"),
    (
        "rbac.authorization.k8s.io/v1",
        "ClusterRoleBinding",
        "",
        "clusterrolebinding.v1.rbac.authorization.k8s.io",
    ),
)
READS: Final = tuple(
    call.read(native_kind, WORKLOAD, namespace)
    for _, _, namespace, native_kind in IDENTITIES
)


def _render_document(version: str, kind: str, namespace: str) -> dict[str, object]:
    """Represent an exact object creation and omit a templated Service namespace."""
    metadata = {"name": WORKLOAD}
    if namespace and kind != "Service":
        metadata["namespace"] = namespace
    return {API_VERSION: version, KIND: kind, METADATA: metadata}


def _native_document(version: str, kind: str, namespace: str) -> dict[str, object]:
    """Provide independent UID and Helm owner data on the observed object."""
    return {
        **_render_document(version, kind, namespace),
        METADATA: {
            "name": WORKLOAD,
            **({"namespace": namespace} if namespace else {}),
            "uid": f"native-{kind.lower()}-uid",
            "labels": {MANAGER: "Helm"},
            ANNOTATIONS: {
                RELEASE_NAME: SELECTION_CASE.release,
                RELEASE_NAMESPACE: NAMESPACE,
            },
        },
    }


# All cases start from the same immutable set of render and native responses.
BASELINE: Final = json.dumps(
    {
        Stage.RENDER: [
            _render_document(version, kind, namespace)
            for version, kind, namespace, _ in IDENTITIES
        ],
        Stage.BEFORE: [None] * len(IDENTITIES),
        Stage.AFTER: [
            _native_document(version, kind, namespace)
            for version, kind, namespace, _ in IDENTITIES
        ],
    }
)


def _inventory(wire: dict[str, object]) -> tuple[INSTALL.RenderedResource, ...]:
    """Parse the simulated chart output through the shipped inventory reader."""
    return INSTALL.agent_chart_inventory(
        yaml.safe_dump_all(wire[Stage.RENDER]), SELECTION_CASE
    )


def test_agent_chart_inventory_reconciles_exact_native_helm_owners() -> None:
    """Read exact identities before install and collect the live UID of each owner."""
    wire = json.loads(BASELINE)
    service = create_autospec(INSTALL.KubernetesService, instance=True)
    resources = _inventory(wire)
    service.read.side_effect = [*wire[Stage.BEFORE], *wire[Stage.AFTER]]

    assert resources == tuple(
        INSTALL.RenderedResource(version, kind, WORKLOAD, namespace)
        for version, kind, namespace, _ in IDENTITIES
    )
    INSTALL.verify_chart_absent(service, resources)
    observed = INSTALL.observe_chart_resources(service, SELECTION_CASE, resources)

    assert observed == tuple(
        INSTALL.ObservedChartResource(resource, f"native-{resource.kind.lower()}-uid")
        for resource in resources
    )
    assert tuple(service.mock_calls) == READS + READS


@pytest.mark.parametrize(
    ("stage", "path", "value", "reason"),
    (
        (
            Stage.RENDER,
            (FIRST_OBJECT, METADATA, "namespace"),
            ELSEWHERE,
            "helm_render_resource_namespace_invalid",
        ),
        (
            Stage.RENDER,
            (FIRST_OBJECT, KIND),
            "Job",
            "helm_render_resource_type_unsupported",
        ),
        (
            Stage.RENDER,
            (len(IDENTITIES),),
            None,
            "helm_render_duplicate_resource",
        ),
        (
            Stage.RENDER,
            (FIRST_OBJECT, METADATA, "generateName"),
            f"{WORKLOAD}-",
            "helm_render_generate_name_unsupported",
        ),
        (
            Stage.RENDER,
            (FIRST_OBJECT, METADATA, ANNOTATIONS),
            {"helm.sh/hook": "post-install"},
            "helm_render_hook_unsupported",
        ),
        (Stage.BEFORE, (FIRST_OBJECT,), None, "agent_chart_resource_collision"),
        (Stage.AFTER, (FIRST_OBJECT, METADATA, "uid"), "", RUNTIME_INVALID),
        (Stage.AFTER, (FIRST_OBJECT, METADATA, "uid"), 42, RUNTIME_INVALID),
        (
            Stage.AFTER,
            (FIRST_OBJECT, METADATA, "labels", MANAGER),
            "Other",
            OWNER_MISMATCH,
        ),
        (
            Stage.AFTER,
            (FIRST_OBJECT, METADATA, ANNOTATIONS, RELEASE_NAME),
            "other-release",
            OWNER_MISMATCH,
        ),
        (
            Stage.AFTER,
            (FIRST_OBJECT, METADATA, ANNOTATIONS, RELEASE_NAMESPACE),
            ELSEWHERE,
            OWNER_MISMATCH,
        ),
    ),
    ids=(
        "cross-namespace-render",
        "unknown-render-type",
        "duplicated-render-identity",
        "generated-render-name",
        "unsupported-helm-hook",
        "pre-existing-object-even-with-matching-owner",
        "empty-native-uid",
        "non-string-native-uid",
        "wrong-helm-manager",
        "wrong-helm-release",
        "wrong-helm-release-namespace",
    ),
)
def test_agent_installation_rejects_one_changed_render_or_native_invariant(
    stage: Stage, path: tuple[str | int, ...], value: object, reason: str
) -> None:
    """Refuse one changed invariant without writing any Kubernetes object."""
    wire = json.loads(BASELINE)
    target = wire[stage]
    for key in path[:-1]:
        target = target[key]
    if path[-1] == len(IDENTITIES):
        target.append(wire[Stage.RENDER][FIRST_OBJECT])
    else:
        target[path[-1]] = (
            wire[Stage.AFTER][FIRST_OBJECT] if stage is Stage.BEFORE else value
        )

    service = create_autospec(INSTALL.KubernetesService, instance=True)
    if stage is Stage.RENDER:
        with pytest.raises(NATIVE_HELM.HelmError) as rejected:
            _inventory(wire)
        assert service.mock_calls == []
    else:
        resources = _inventory(wire)
        service.read.side_effect = wire[stage]
        with pytest.raises(INSTALL.KubernetesError) as rejected:
            if stage is Stage.BEFORE:
                INSTALL.verify_chart_absent(service, resources)
            else:
                INSTALL.observe_chart_resources(service, SELECTION_CASE, resources)
        assert tuple(service.mock_calls) == READS[:1]
    assert str(rejected.value) == reason


def test_agent_chart_stops_reading_at_first_collision() -> None:
    """Read the absent Deployment and occupied ServiceAccount only."""
    wire = json.loads(BASELINE)
    service = create_autospec(INSTALL.KubernetesService, instance=True)
    service.read.side_effect = [None, wire[Stage.AFTER][1]]

    with pytest.raises(INSTALL.KubernetesError) as collision:
        INSTALL.verify_chart_absent(service, _inventory(wire))

    assert str(collision.value) == "agent_chart_resource_collision"
    assert tuple(service.mock_calls) == READS[:2]


def test_agent_chart_values_inventory_absence_and_observe_boundaries() -> None:
    """Kill remaining boundary mutants in ``cluster_agent.installation``."""
    provider_mod = import_script_module("lib.python.core.gitlab.cluster_agent.provider")
    kas = provider_mod.KASMetadata(
        gitlab_version="19.5.0-ee",
        version="19.5.0",
        address="grpcs://kas.example.test",
        proxy_url="https://kas.example.test/k8s-proxy",
    )
    digest = "sha256:" + "a" * 64
    values = INSTALL.agent_chart_values(SELECTION_CASE, kas, "agent-token-sec", digest)
    expected_workload = SELECTION_CASE.scope.bounded_name(
        INSTALL._WORKLOAD_ROLE,
        limit=INSTALL._WORKLOAD_NAME_LIMIT,
        prefix=SELECTION_CASE.agent_name,
    )
    assert values == {
        "fullnameOverride": expected_workload,
        "image": {"tag": f"{SELECTION.APP_VERSION}@{digest}"},
        "config": {
            "kasAddress": "grpcs://kas.example.test",
            "secretName": "agent-token-sec",
            "operational_container_scanning": {"enabled": False},
        },
    }
    for bad_cred, bad_dig in (
        ("", digest),
        ("agent-token-sec", "sha256:short"),
        ("agent-token-sec", "md5:" + "a" * 64),
        ("agent-token-sec", "sha256:" + "A" * 64),
    ):
        with pytest.raises(ValueError) as bad_val:
            INSTALL.agent_chart_values(SELECTION_CASE, kas, bad_cred, bad_dig)
        assert str(bad_val.value) == "agent_chart_inputs_invalid"

    # Incomplete inventory (fewer than 4 kinds) and duplicate kind (4 docs, 3 kinds).
    wire = json.loads(BASELINE)
    short_docs = wire[Stage.RENDER][:3]
    with pytest.raises(INSTALL.KubernetesError) as short_err:
        INSTALL.agent_chart_inventory(yaml.safe_dump_all(short_docs), SELECTION_CASE)
    assert str(short_err.value) == "agent_chart_inventory_mismatch"

    dup_kind_doc = _render_document("v1", "Service", NAMESPACE)
    dup_kind_doc[METADATA]["name"] = "second-service"
    dup_kind_docs = [*wire[Stage.RENDER][:3], dup_kind_doc]
    with pytest.raises(INSTALL.KubernetesError) as dup_err:
        INSTALL.agent_chart_inventory(yaml.safe_dump_all(dup_kind_docs), SELECTION_CASE)
    assert str(dup_err.value) == "agent_chart_inventory_mismatch"

    # Empty resources rejected by both verify_chart_absent and observe_chart_resources.
    service = create_autospec(INSTALL.KubernetesService, instance=True)
    with pytest.raises(INSTALL.KubernetesError) as empty_abs:
        INSTALL.verify_chart_absent(service, ())
    assert str(empty_abs.value) == "agent_chart_inventory_missing"
    service.read.assert_not_called()
    with pytest.raises(INSTALL.KubernetesError) as empty_obs:
        INSTALL.observe_chart_resources(service, SELECTION_CASE, ())
    assert str(empty_obs.value) == "agent_chart_inventory_missing"
    service.read.assert_not_called()

    # Absent native object, mismatched kind/apiVersion/name/namespace, and deletionTimestamp.
    resources = _inventory(wire)
    service.read.side_effect = [None]
    with pytest.raises(INSTALL.KubernetesError) as absent_err:
        INSTALL.observe_chart_resources(service, SELECTION_CASE, resources)
    assert str(absent_err.value) == "agent_chart_resource_absent"

    bad_mutations = [
        lambda d: d.__setitem__(KIND, "Service"),
        lambda d: d.__setitem__(API_VERSION, "v1"),
        lambda d: d[METADATA].__setitem__("name", "wrong-name"),
        lambda d: d[METADATA].__setitem__("namespace", ELSEWHERE),
        lambda d: d[METADATA].__setitem__("deletionTimestamp", "2026-01-01T00:00:00Z"),
    ]
    for mutate in bad_mutations:
        doc = _native_document("apps/v1", "Deployment", NAMESPACE)
        mutate(doc)
        service.read.side_effect = [doc]
        with pytest.raises(INSTALL.KubernetesError) as obs_err:
            INSTALL.observe_chart_resources(service, SELECTION_CASE, resources[:1])
        assert str(obs_err.value) == OWNER_MISMATCH

    # Cluster-scoped object with omitted metadata.namespace succeeds; non-empty namespace fails.
    crb = _native_document("rbac.authorization.k8s.io/v1", "ClusterRoleBinding", "")
    crb[METADATA]["namespace"] = NAMESPACE
    service.read.side_effect = [crb]
    with pytest.raises(INSTALL.KubernetesError) as crb_err:
        INSTALL.observe_chart_resources(service, SELECTION_CASE, resources[3:4])
    assert str(crb_err.value) == OWNER_MISMATCH


def test_helm_resources_loader_validation_and_read_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kill every boundary mutant in ``core.helm.resources``."""
    res_mod = import_script_module("lib.python.core.helm.resources")
    accepted = {
        ("apps/v1", "Deployment"): True,
        ("apps/v1beta1", "Deployment"): True,
        ("v1", "Service"): True,
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding"): False,
    }

    # Empty YAML document between valid docs is ignored; annotations starting with hook prefix without '-' allowed.
    valid_yaml = (
        "---\n"
        "---\n"
        "apiVersion: v1\n"
        "kind: Service\n"
        "metadata:\n"
        "  name: svc-ok\n"
        "  annotations:\n"
        '    helm.sh/hooked: "ok"\n'
        "    note: plain\n"
        "spec:\n"
        "  ports:\n"
        "    - port: 80\n"
    )
    parsed = res_mod.rendered_resources(
        valid_yaml, namespace=NAMESPACE, accepted=accepted
    )
    assert parsed == (res_mod.RenderedResource("v1", "Service", "svc-ok", NAMESPACE),)

    # Exact error cases for loader, _resource, and rendered_resources.
    error_cases = [
        (
            "a: &anchor\n  x: 1\nb: *anchor\n",
            NAMESPACE,
            accepted,
            "helm_render_yaml_alias_unsupported",
        ),
        ("null\n", NAMESPACE, accepted, "helm_render_document_invalid"),
        ('""\n', NAMESPACE, accepted, "helm_render_document_invalid"),
        ("- item\n", NAMESPACE, accepted, "helm_render_document_invalid"),
        ("1: bad-key\n", NAMESPACE, accepted, "helm_render_mapping_key_invalid"),
        ("a: 1\na: 2\n", NAMESPACE, accepted, "helm_render_mapping_key_invalid"),
        (
            "apiVersion: 1\nkind: Service\nmetadata:\n  name: x\n",
            NAMESPACE,
            accepted,
            "helm_render_resource_type_unsupported",
        ),
        (
            'apiVersion: ""\nkind: Service\nmetadata:\n  name: x\n',
            NAMESPACE,
            accepted,
            "helm_render_resource_type_unsupported",
        ),
        (
            "apiVersion: v1\nkind: 1\nmetadata:\n  name: x\n",
            NAMESPACE,
            accepted,
            "helm_render_resource_type_unsupported",
        ),
        (
            'apiVersion: v1\nkind: ""\nmetadata:\n  name: x\n',
            NAMESPACE,
            accepted,
            "helm_render_resource_type_unsupported",
        ),
        (
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: x\n",
            NAMESPACE,
            {("v1", "Service"): 1},
            "helm_render_resource_scope_invalid",
        ),
        (
            "apiVersion: v1\nkind: Service\nmetadata: bad\n",
            NAMESPACE,
            accepted,
            "helm_render_metadata_invalid",
        ),
        (
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: 123\n",
            NAMESPACE,
            accepted,
            "helm_render_resource_name_invalid",
        ),
        (
            'apiVersion: v1\nkind: Service\nmetadata:\n  name: "."\n',
            NAMESPACE,
            accepted,
            "helm_render_resource_name_invalid",
        ),
        (
            'apiVersion: v1\nkind: Service\nmetadata:\n  name: ".."\n',
            NAMESPACE,
            accepted,
            "helm_render_resource_name_invalid",
        ),
        (
            'apiVersion: v1\nkind: Service\nmetadata:\n  name: "bad name!"\n',
            NAMESPACE,
            accepted,
            "helm_render_resource_name_invalid",
        ),
        (
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: ok\n  annotations: []\n",
            NAMESPACE,
            accepted,
            "helm_render_annotations_invalid",
        ),
        (
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: ok\n  annotations:\n    a: 1\n",
            NAMESPACE,
            accepted,
            "helm_render_annotations_invalid",
        ),
        (
            'apiVersion: v1\nkind: Service\nmetadata:\n  name: ok\n  annotations:\n    helm.sh/hook-weight: "1"\n',
            NAMESPACE,
            accepted,
            "helm_render_hook_unsupported",
        ),
        (
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: ok\n  namespace: 123\n",
            NAMESPACE,
            accepted,
            "helm_render_resource_namespace_invalid",
        ),
        (
            f"apiVersion: rbac.authorization.k8s.io/v1\nkind: ClusterRoleBinding\nmetadata:\n  name: ok\n  namespace: {NAMESPACE}\n",
            NAMESPACE,
            accepted,
            "helm_render_resource_namespace_invalid",
        ),
        (valid_yaml, "INVALID NS", accepted, "helm_render_namespace_invalid"),
        ("\ud800", NAMESPACE, accepted, "helm_render_yaml_invalid"),
        (": [unclosed", NAMESPACE, accepted, "helm_render_yaml_invalid"),
        ("", NAMESPACE, accepted, "helm_render_empty"),
        ("---\n", NAMESPACE, accepted, "helm_render_empty"),
        ("- list-document\n", NAMESPACE, accepted, "helm_render_document_invalid"),
        (
            "apiVersion: 123\nkind: Deployment\nmetadata:\n  name: num-api\n",
            NAMESPACE,
            {(123, "Deployment"): True},  # type: ignore[dict-item]
            "helm_render_resource_type_unsupported",
        ),
        (
            "apiVersion: ''\nkind: Deployment\nmetadata:\n  name: empty-api\n",
            NAMESPACE,
            {("", "Deployment"): True},
            "helm_render_resource_type_unsupported",
        ),
        (
            "apiVersion: apps/v1\nkind: 123\nmetadata:\n  name: num-kind\n",
            NAMESPACE,
            {("apps/v1", 123): True},  # type: ignore[dict-item]
            "helm_render_resource_type_unsupported",
        ),
        (
            (
                "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: dup\n---\n"
                "apiVersion: apps/v1beta1\nkind: Deployment\nmetadata:\n  name: dup\n"
            ),
            NAMESPACE,
            accepted,
            "helm_render_duplicate_resource",
        ),
    ]
    for manifest, ns, acc, expected_reason in error_cases:
        with pytest.raises(NATIVE_HELM.HelmError) as exc_info:
            res_mod.rendered_resources(manifest, namespace=ns, accepted=acc)
        assert str(exc_info.value) == expected_reason

    # Distinct API groups with the same kind/name/namespace are not duplicates,
    # including multi-slash groups resolved via rpartition("/")[0].
    distinct_groups = (
        "apiVersion: a/b/v1\nkind: Deployment\nmetadata:\n  name: same\n---\n"
        "apiVersion: a/c/v1\nkind: Deployment\nmetadata:\n  name: same\n"
    )
    distinct = res_mod.rendered_resources(
        distinct_groups,
        namespace=NAMESPACE,
        accepted={("a/b/v1", "Deployment"): True, ("a/c/v1", "Deployment"): True},
    )
    assert [item.api_version for item in distinct] == ["a/b/v1", "a/c/v1"]

    # _ManifestLoader forwards (parent, index) to compose_node and deep to construct_mapping.
    recorded_compose: list[tuple[object, object]] = []
    recorded_mapping: list[tuple[object, object]] = []

    def _fake_compose(self: object, parent: object, index: object) -> str:
        recorded_compose.append((parent, index))
        return "composed"

    def _fake_mapping(
        self: object, node: object, deep: object = "missing"
    ) -> dict[str, object]:
        recorded_mapping.append((node, deep))
        return {"k": "v"}

    monkeypatch.setattr(res_mod.yaml.SafeLoader, "compose_node", _fake_compose)
    monkeypatch.setattr(res_mod.yaml.SafeLoader, "construct_mapping", _fake_mapping)
    loader = res_mod._ManifestLoader("k: v\n")
    assert loader.compose_node("parent-sentinel", "index-sentinel") == "composed"  # type: ignore[arg-type]
    assert recorded_compose == [("parent-sentinel", "index-sentinel")]
    mapping_node = res_mod.yaml.nodes.MappingNode("tag:yaml.org,2002:map", [])
    assert loader.construct_mapping(mapping_node) == {"k": "v"}
    assert loader.construct_mapping(mapping_node, deep=True) == {"k": "v"}
    assert recorded_mapping == [(mapping_node, False), (mapping_node, True)]
    monkeypatch.undo()

    # Non-mapping yielded directly by yaml.load_all still hits rendered_resources guard.
    monkeypatch.setattr(res_mod.yaml, "load_all", lambda *_a, **_kw: ["not-a-mapping"])
    with pytest.raises(NATIVE_HELM.HelmError) as non_map_err:
        res_mod.rendered_resources(valid_yaml, namespace=NAMESPACE, accepted=accepted)
    assert str(non_map_err.value) == "helm_render_document_invalid"
    monkeypatch.undo()

    # Exact MAX_RESPONSE_BYTES boundary (equal allowed, +1 rejected).
    monkeypatch.setattr(res_mod, "MAX_RESPONSE_BYTES", len(valid_yaml.encode("utf-8")))
    assert (
        len(
            res_mod.rendered_resources(
                valid_yaml, namespace=NAMESPACE, accepted=accepted
            )
        )
        == 1
    )
    with pytest.raises(NATIVE_HELM.HelmError) as size_err:
        res_mod.rendered_resources(
            valid_yaml + " ", namespace=NAMESPACE, accepted=accepted
        )
    assert str(size_err.value) == "helm_render_too_large"

    # Exact _MAX_DOCUMENTS boundary (equal allowed, +1 rejected).
    monkeypatch.setattr(res_mod, "_MAX_DOCUMENTS", 2)
    monkeypatch.setattr(res_mod, "MAX_RESPONSE_BYTES", 1024 * 1024)
    two_docs = "---\n---\n" + valid_yaml.lstrip("-\n")
    assert (
        len(
            res_mod.rendered_resources(two_docs, namespace=NAMESPACE, accepted=accepted)
        )
        == 1
    )
    with pytest.raises(NATIVE_HELM.HelmError) as doc_err:
        res_mod.rendered_resources(
            "---\n---\n---\n" + valid_yaml.lstrip("-\n"),
            namespace=NAMESPACE,
            accepted=accepted,
        )
    assert str(doc_err.value) == "helm_render_too_many_documents"

    # read_rendered_resource uses partition("/") rather than rpartition("/").
    read_svc = create_autospec(INSTALL.KubernetesService, instance=True)
    read_svc.read.return_value = {"metadata": {"name": "x"}}
    res_mod.read_rendered_resource(
        read_svc, res_mod.RenderedResource("grp/v1/extra", "Widget", "w1", NAMESPACE)
    )
    read_svc.read.assert_called_once_with("widget.v1/extra.grp", "w1", NAMESPACE)
