"""Read exact native Kubernetes identities from rendered Helm manifests."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Self

import yaml

from lib.python.core.binary_build import BuildConfigLoader
from lib.python.core.cli_api import MAX_RESPONSE_BYTES
from lib.python.core.helm.native import HelmError
from lib.python.core.kubernetes.kubernetes import KubernetesError
from lib.python.core.kubernetes.objects import KubernetesObject
from lib.python.core.kubernetes.resources import MANAGER_LABEL
from lib.python.core.kubernetes.run_scope import validate_namespace

if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject
    from lib.python.core.kubernetes.kubernetes import KubernetesService

_MAX_DOCUMENTS: Final = 256
_RESOURCE_NAME: Final = re.compile(r"[A-Za-z0-9_.:-]{1,253}")
_HOOK_ANNOTATION: Final = "helm.sh/hook"
HELM_MANAGER: Final = "Helm"
_HELM_RELEASE_NAME: Final = "meta.helm.sh/release-name"
_HELM_RELEASE_NAMESPACE: Final = "meta.helm.sh/release-namespace"


@dataclass(frozen=True)
class RenderedResource:
    """Identify one object to reconcile before Helm creates it.

    .. attribute :: api_version
        :type: str

        Exact native API version, including the group if present.

    .. attribute :: kind
        :type: str

        Exact native kind with its original casing.

    .. attribute :: name
        :type: str

        Exact native object name.

    .. attribute :: namespace
        :type: str

        Exact selected namespace, or empty for cluster-scoped resources.
    """

    api_version: str
    kind: str
    name: str
    namespace: str


class _ManifestLoader(BuildConfigLoader):
    """Reject ambiguous mappings, YAML aliases and explicit null documents."""

    def compose_node(
        self, parent: yaml.nodes.Node | None, index: int | yaml.nodes.Node | None
    ) -> yaml.nodes.Node:
        """Reject aliases while composing native Helm YAML.

        :param parent: Optional surrounding YAML node.
        :param index: Mapping key node or sequence position.
        :returns: A composed node with no alias.
        :raises HelmError: The render contains an unsupported alias.
        """
        if self.check_event(yaml.events.AliasEvent):
            raise HelmError("helm_render_yaml_alias_unsupported")
        return super().compose_node(parent, index)

    def construct_document(self, node: yaml.nodes.Node) -> object:
        """Permit structural empty documents and require object content otherwise.

        :param node: Root of one composed document.
        :returns: Constructed mapping or None for an empty document.
        :raises HelmError: The document contains a scalar or list.
        """
        if (
            isinstance(node, yaml.nodes.ScalarNode)
            and node.tag == "tag:yaml.org,2002:null"
            and node.value == ""
        ):
            return None
        if not isinstance(node, yaml.nodes.MappingNode):
            raise HelmError("helm_render_document_invalid")
        return super().construct_document(node)

    def construct_mapping(
        self, node: yaml.nodes.MappingNode, deep: bool = False
    ) -> dict[str, object]:
        """Read a mapping with unique string keys.

        :param node: Composed YAML mapping.
        :param deep: Whether to construct child objects immediately.
        :returns: Constructed mapping with no duplicate keys.
        :raises HelmError: A key is unsupported or repeated.
        """
        seen: set[str] = set()
        for key_node, _ in node.value:
            if key_node.tag != "tag:yaml.org,2002:str":
                raise HelmError("helm_render_mapping_key_invalid")
            key = self.construct_object(key_node)
            if not isinstance(key, str) or key in seen:
                raise HelmError("helm_render_mapping_key_invalid")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _resource(
    document: Mapping[str, object],
    namespace: str,
    accepted: Mapping[tuple[str, str], bool],
) -> RenderedResource:
    api_version = document.get("apiVersion")
    kind = document.get("kind")
    if (
        not isinstance(api_version, str)
        or not api_version
        or not isinstance(kind, str)
        or not kind
        or (api_version, kind) not in accepted
    ):
        raise HelmError("helm_render_resource_type_unsupported")
    namespaced = accepted[(api_version, kind)]
    if type(namespaced) is not bool:
        raise HelmError("helm_render_resource_scope_invalid")
    metadata = document.get("metadata")
    if not isinstance(metadata, Mapping):
        raise HelmError("helm_render_metadata_invalid")
    if "generateName" in metadata:
        raise HelmError("helm_render_generate_name_unsupported")
    name = metadata.get("name")
    if (
        not isinstance(name, str)
        or not _RESOURCE_NAME.fullmatch(name)
        or name in {".", ".."}
    ):
        raise HelmError("helm_render_resource_name_invalid")
    raw_annotations = metadata.get("annotations")
    annotations = {} if raw_annotations is None else raw_annotations
    if not isinstance(annotations, Mapping) or any(
        not isinstance(value, str) for value in annotations.values()
    ):
        raise HelmError("helm_render_annotations_invalid")
    if any(
        key == _HOOK_ANNOTATION or key.startswith(_HOOK_ANNOTATION + "-")
        for key in annotations
    ):
        raise HelmError("helm_render_hook_unsupported")
    rendered_namespace = metadata.get("namespace", "")
    expected_namespace = namespace if namespaced else ""
    if not isinstance(rendered_namespace, str) or rendered_namespace not in {
        "",
        expected_namespace,
    }:
        raise HelmError("helm_render_resource_namespace_invalid")
    return RenderedResource(api_version, kind, name, expected_namespace)


def rendered_resources(
    manifest: str,
    *,
    namespace: str,
    accepted: Mapping[tuple[str, str], bool],
) -> tuple[RenderedResource, ...]:
    """Read unique create identities in the order Helm rendered them.

    :param manifest: Exact native Helm multi-document YAML within its output cap.
    :param namespace: Selected namespace for namespaced objects with no namespace.
    :param accepted: Exact API version and kind pairs mapped to namespaced scope.
    :returns: Ordered, nonempty tuple of validated create identities.
    :raises HelmError: Invalid namespace, YAML, scope, resource identity or limits.
    """
    try:
        validate_namespace(namespace)
    except ValueError:
        raise HelmError("helm_render_namespace_invalid") from None
    try:
        if len(manifest.encode("utf-8")) > MAX_RESPONSE_BYTES:
            raise HelmError("helm_render_too_large")
    except UnicodeEncodeError:
        raise HelmError("helm_render_yaml_invalid") from None

    identities: list[RenderedResource] = []
    seen: set[tuple[str, str, str, str]] = set()
    try:
        for number, document in enumerate(
            yaml.load_all(manifest, Loader=_ManifestLoader), start=1
        ):
            if number > _MAX_DOCUMENTS:
                raise HelmError("helm_render_too_many_documents")
            if document is None:
                continue
            if not isinstance(document, Mapping):
                raise HelmError("helm_render_document_invalid")
            identity = _resource(document, namespace, accepted)
            # Multiple versions of one group's kind address the same object.
            group = identity.api_version.rpartition("/")[0]
            key = (group, identity.kind, identity.name, identity.namespace)
            if key in seen:
                raise HelmError("helm_render_duplicate_resource")
            seen.add(key)
            identities.append(identity)
    except (yaml.YAMLError, RecursionError, TypeError, ValueError, OverflowError):
        raise HelmError("helm_render_yaml_invalid") from None
    if not identities:
        raise HelmError("helm_render_empty")
    return tuple(identities)


def read_rendered_resource(
    service: KubernetesService, resource: RenderedResource
) -> JSONObject | None:
    """Read one rendered Helm object by its exact group, version, kind, and name.

    :param service: Credential-bound Kubernetes service used for the read.
    :param resource: Rendered Helm resource identity.
    :returns: Live Kubernetes object mapping when present, otherwise ``None``.
    :raises KubernetesError: Kubernetes cannot read the rendered identity.
    """
    group, separator, version = resource.api_version.partition("/")
    if separator:
        kind = f"{resource.kind.lower()}.{version}.{group}"
    else:
        kind = resource.kind
    return service.read(kind, resource.name, resource.namespace)


def read_rendered_inventory(
    service: KubernetesService, resources: Sequence[RenderedResource], error_prefix: str
) -> Iterator[tuple[RenderedResource, JSONObject | None]]:
    """Read in render order so callers can stop at the first failed check.

    :param service: Credential-bound Kubernetes transport.
    :param resources: Identities from the chart render.
    :param error_prefix: Chart-specific prefix for missing inventory.
    :yields: Each identity and its native read result.
    :raises KubernetesError: The inventory is empty or a Kubernetes read fails.
    """
    if not resources:
        raise KubernetesError(f"{error_prefix}_inventory_missing")
    for identity in resources:
        yield identity, read_rendered_resource(service, identity)


def verify_rendered_absent(
    service: KubernetesService,
    resources: Sequence[RenderedResource],
    *,
    error_prefix: str,
) -> None:
    """Stop at the first existing object in the rendered inventory.

    :param service: Credential-bound Kubernetes transport.
    :param resources: Ordered identities from the chart render.
    :param error_prefix: Chart-specific prefix for existing caller errors.
    :raises KubernetesError: The inventory is empty, a read fails or an object exists.
    """
    for _, document in read_rendered_inventory(service, resources, error_prefix):
        if document is not None:
            raise KubernetesError(f"{error_prefix}_resource_collision")


def matches_release_annotations(
    annotations: KubernetesObject, release: str, namespace: str
) -> bool:
    """Match both Helm annotations against the selected release.

    :param annotations: Native metadata annotations.
    :param release: Expected release name.
    :param namespace: Expected release namespace, even on cluster-scoped objects.
    :returns: Whether both release markers match.
    :raises TypeError: A release annotation has a non-null, non-string value.
    """
    return (
        annotations.text(_HELM_RELEASE_NAME) == release
        and annotations.text(_HELM_RELEASE_NAMESPACE) == namespace
    )


@dataclass(frozen=True)
class ObservedResource:
    """Pair a Helm-rendered identity with an independent native UID.

    .. attribute :: identity
        :type: RenderedResource

        Exact resource selected by the chart render.

    .. attribute :: uid
        :type: str

        UID from the actual Helm-managed object.
    """

    identity: RenderedResource
    uid: str

    @classmethod
    def observe(
        cls,
        service: KubernetesService,
        resources: Sequence[RenderedResource],
        *,
        release: str,
        namespace: str,
        error_prefix: str,
    ) -> tuple[Self, ...]:
        """Bind the exact render to Helm-owned live objects in render order.

        :param service: Credential-bound Kubernetes transport.
        :param resources: Identities from the chart render.
        :param release: Selected Helm release name.
        :param namespace: Release namespace for ownership annotations.
        :param error_prefix: Chart-specific prefix for observation errors.
        :returns: Verified identities and native UIDs in the caller's result type.
        :raises KubernetesError: A read fails or the inventory, ownership or UID
            cannot be verified.
        """
        result: list[Self] = []
        for identity, document in read_rendered_inventory(
            service, resources, error_prefix
        ):
            if document is None:
                raise KubernetesError(f"{error_prefix}_resource_absent")
            item = KubernetesObject(document)
            try:
                metadata = item.metadata
                annotations = metadata.object("annotations")
                if (
                    item.text("kind") != identity.kind
                    or item.text("apiVersion") != identity.api_version
                    or metadata.text("name") != identity.name
                    or (metadata.text("namespace") or "") != identity.namespace
                    or metadata.text("deletionTimestamp") is not None
                    or metadata.object("labels").text(MANAGER_LABEL) != HELM_MANAGER
                    or not matches_release_annotations(annotations, release, namespace)
                ):
                    raise KubernetesError(f"{error_prefix}_resource_owner_mismatch")
                result.append(cls(identity, metadata.required_text("uid")))
            except TypeError:
                raise KubernetesError(f"{error_prefix}_resource_invalid") from None
        return tuple(result)
