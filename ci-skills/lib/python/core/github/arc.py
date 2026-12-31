"""GitHub Actions Runner Controller (ARC) ephemeral scale-set lifecycle callbacks.

Why this module exists:
    CI15 PR-003 extends ``create_selfhosted_runner.py`` with
    ``--runner-mode ephemeral`` backed by the official GitHub Actions Runner
    Controller Helm charts (``gha-runner-scale-set-controller`` and
    ``gha-runner-scale-set``) while preserving existing persistent Deployment
    runners and any pre-existing borrowed ARC controller.

What this module solves:
    * Observes an existing ARC controller release before plan confirmation,
      distinguishing borrowed controllers from run-owned installs and refusing
      mismatched chart versions.
    * Reconciles a run-owned ``github_token`` Secret from
      ``[github.arc].token_file`` without placing token values in Helm values or
      output streams.
    * Deploys, verifies, repeats as ``NO_OP``, and cleanly removes repository-
      scoped ARC scale sets and run-owned controllers while preserving borrowed
      controllers and namespaces.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import base64
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Final, Optional
from uuid import uuid4

from lib.python.access.sources import read_token_file
from lib.python.core.abstract.skill_action import SkillAction
from lib.python.core.cli_api import response_decoder
from lib.python.core.helm.native import (
    HelmClient,
    HelmRelease,
    pull_oci_chart,
)
from lib.python.core.helm.storage import read_helm_storage
from lib.python.core.json_types import JSONObject, json_object, json_objects
from lib.python.core.kubernetes.kinds import (
    APPS_API_VERSION,
    DEPLOYMENT_KIND,
    SECRET_KIND,
)
from lib.python.core.kubernetes.kubernetes import (
    K8SCallback,
    KubernetesError,
    KubernetesService,
)
from lib.python.core.kubernetes.resources import (
    MANAGER_LABEL,
    MANAGER_VALUE,
    OPERATION_LABEL,
    ResourceSet,
)
from lib.python.core.kubernetes.run_scope import RUN_ID_LABEL
from lib.python.core.kubernetes.runner import (
    POD_API,
    PULL_SECRET_TYPE,
    REGISTRY_SECRET_SUFFIX,
    RUNNER_CONTAINER,
    published_image,
    registry_secret,
)
from lib.python.core.runner_options import (
    DEFAULT_ARC_CHART_VERSION,
    DEFAULT_ARC_CONTROLLER_RELEASE,
    DEFAULT_ARC_MAX_RUNNERS,
    DEFAULT_ARC_MIN_RUNNERS,
    RUNNER_MODE_EPHEMERAL,
)
from lib.python.core.runtime import error_class, execution_trace
from lib.python.core.target import TargetError
from lib.python.sys.status import APPLIED, NO_OP, VERIFIED

ARC_CHART_REGISTRY: Final = "oci://ghcr.io/actions/actions-runner-controller-charts"
ARC_CONTROLLER_CHART: Final = DEFAULT_ARC_CONTROLLER_RELEASE
ARC_SCALE_SET_CHART: Final = "gha-runner-scale-set"
ARC_TOKEN_SECRET_SUFFIX: Final = "-arc-token"
ARC_TOKEN_SECRET_KEY: Final = "github_token"
ARC_SCALE_SET_RESOURCE: Final = "autoscalingrunnersets.actions.github.com"
ARC_LISTENER_LABEL: Final = "actions.github.com/scale-set-name"
ARC_HELM_INSTANCE_LABEL: Final = "app.kubernetes.io/instance"
ARC_MANAGED_BY_LABEL: Final = "ci-skills.spyroot.dev/managed-by"
ARC_POLL_SECONDS: Final = 3
ARC_SCALE_SET_NAME_LIMIT: Final = 45
ARC_INSTALL_LABEL: Final = "ci-skills.spyroot.dev/arc-install-id"
ARC_WATCH_NAMESPACE: Final = "actions.github.com/controller-watch-single-namespace"
_MISSING_RESOURCE_TYPE_MARKERS: Final = (
    "the server doesn't have a resource type",
    "no matches for kind",
)

ARC_TOKEN_FILE_REQUIRED: Final = "github_arc_token_file_required"
ARC_TOKEN_FILE_INVALID: Final = "github_arc_token_file_invalid"
ARC_CONTROLLER_VERSION_MISMATCH: Final = "arc_controller_chart_version_mismatch"
ARC_CONTROLLER_NAMESPACE_MISSING: Final = "arc_controller_namespace_missing"
ARC_CONTROLLER_CHART_UNRECOGNIZED: Final = "arc_controller_chart_unrecognized"
ARC_CONTROLLER_DEPLOYMENT_MISSING: Final = "arc_controller_deployment_missing"
ARC_CONTROLLER_UNVERIFIED: Final = "arc_controller_install_unverified"
ARC_SCALE_SET_UNOWNED: Final = "arc_scale_set_unowned"
ARC_SCALE_SET_READBACK_MISSING: Final = "arc_scale_set_readback_missing"
ARC_SCALE_SET_READBACK_MISMATCH: Final = "arc_scale_set_readback_mismatch"
ARC_PODS_STILL_PRESENT: Final = "arc_runner_pods_still_present"
ARC_SCALE_SET_STILL_PRESENT: Final = "arc_scale_set_still_present"


class ArcControllerOwnership(StrEnum):
    """Canonical ownership classification for an ARC controller release.

    .. attribute :: BORROWED

        Pre-existing controller installed outside this run; preserved on delete.

    .. attribute :: OWNED

        Controller installed and labelled by this run; eligible for cleanup.

    .. attribute :: PLANNED_OWNED

        Controller not yet present; planned to be installed as run-owned.

    .. attribute :: ABSENT

        Controller absent during teardown.
    """

    BORROWED = "borrowed"
    OWNED = "owned"
    PLANNED_OWNED = "planned_owned"
    ABSENT = "absent"


_ARC_CONTROLLER_TYPES: Final[Mapping[tuple[str, str], bool]] = MappingProxyType(
    {
        (POD_API, "ServiceAccount"): True,
        ("rbac.authorization.k8s.io/v1", "ClusterRole"): False,
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding"): False,
        ("rbac.authorization.k8s.io/v1", "Role"): True,
        ("rbac.authorization.k8s.io/v1", "RoleBinding"): True,
        (APPS_API_VERSION, DEPLOYMENT_KIND): True,
        ("apiextensions.k8s.io/v1", "CustomResourceDefinition"): False,
    }
)
_ARC_SCALE_SET_TYPES: Final[Mapping[tuple[str, str], bool]] = MappingProxyType(
    {
        (POD_API, "ServiceAccount"): True,
        ("rbac.authorization.k8s.io/v1", "Role"): True,
        ("rbac.authorization.k8s.io/v1", "RoleBinding"): True,
        ("actions.github.com/v1alpha1", "AutoscalingRunnerSet"): True,
    }
)
_CLUSTER_CRD_KIND: Final = "CustomResourceDefinition"


@dataclass(frozen=True)
class ArcAction(SkillAction):
    """Retain validated ARC ephemeral scale-set and controller inputs.

    :param namespace: Selected namespace hosting the ARC scale set and runner Pods.
    :param scale_set_name: Repository-scoped ARC scale set name (``runs-on`` label).
    :param source_root: Runner runtime directory inside the toolbox image.
    :param timeout: Positive maximum seconds for chart pulls, deploys, and read-back.
    :param ownership_id: Run ownership token bound to operation-created objects.
    :param controller_namespace: Namespace hosting the ARC controller release.
    :param controller_namespace_explicit: Whether the caller explicitly selected
        ``--arc-controller-namespace``.
    :param controller_release: Helm release name for the ARC controller.
    :param requested_chart_version: Explicit ``--chart-version``, or ``None`` when omitted.
    :param min_runners: Minimum idle ephemeral runner Pods (default ``0``).
    :param max_runners: Maximum concurrent ephemeral runner Pods (default ``1``).
    :param token_file: Configured ``[github.arc].token_file`` path, or ``None``.

    .. attribute :: namespace
        :type: str

        Selected namespace hosting the ARC scale set and runner Pods.

    .. attribute :: scale_set_name
        :type: str

        Repository-scoped ARC scale set name (``runs-on`` label).

    .. attribute :: source_root
        :type: str

        Runner runtime directory inside the toolbox image.

    .. attribute :: timeout
        :type: int

        Positive maximum seconds for chart pulls, deploys, and read-back.

    .. attribute :: ownership_id
        :type: str

        Run ownership token bound to operation-created objects.

    .. attribute :: controller_namespace
        :type: str

        Namespace hosting the ARC controller release.

    .. attribute :: controller_namespace_explicit
        :type: bool

        Whether the caller explicitly selected ``--arc-controller-namespace``.

    .. attribute :: controller_release
        :type: str

        Helm release name for the ARC controller.

    .. attribute :: requested_chart_version
        :type: Optional[str]

        Explicit ``--chart-version``, or ``None`` when omitted.

    .. attribute :: min_runners
        :type: int

        Minimum idle ephemeral runner Pods (default ``0``).

    .. attribute :: max_runners
        :type: int

        Maximum concurrent ephemeral runner Pods (default ``1``).

    .. attribute :: token_file
        :type: Optional[Path]

        Configured ``[github.arc].token_file`` path, or ``None``.
    """

    namespace: str
    scale_set_name: str
    source_root: str
    timeout: int
    ownership_id: str
    controller_namespace: str
    controller_namespace_explicit: bool = False
    controller_release: str = DEFAULT_ARC_CONTROLLER_RELEASE
    requested_chart_version: Optional[str] = None
    min_runners: int = DEFAULT_ARC_MIN_RUNNERS
    max_runners: int = DEFAULT_ARC_MAX_RUNNERS
    token_file: Optional[Path] = None

    def __post_init__(self) -> None:
        """Validate the Helm chart limit on initial and rediscovered names.

        :raises ValueError: The scale-set name exceeds the chart limit.
        """
        if len(self.scale_set_name) > ARC_SCALE_SET_NAME_LIMIT:
            raise ValueError("arc_scale_set_name_too_long")


@dataclass(frozen=True)
class ArcControllerObservation:
    """Record live ARC controller presence, ownership, and chart version.

    :param namespace: Namespace of the ARC controller release.
    :param release: Helm release name of the ARC controller.
    :param present: Whether the Helm release currently exists.
    :param owned: Whether the existing controller is owned by this operation.
    :param borrowed: Whether a pre-existing controller belongs to another owner.
    :param chart_version: Resolved chart version shared by controller and scale set.
    :param revision: Installed Helm revision when present, otherwise ``None``.
    :param service_account: Controller ServiceAccount name used by the scale set.
    :param storage_uid: Verified Helm storage Secret UID when present, else ``None``.

    .. attribute :: namespace
        :type: str

        Namespace of the ARC controller release.

    .. attribute :: release
        :type: str

        Helm release name of the ARC controller.

    .. attribute :: present
        :type: bool

        Whether the Helm release currently exists.

    .. attribute :: owned
        :type: bool

        Whether the existing controller is owned by this operation.

    .. attribute :: borrowed
        :type: bool

        Whether a pre-existing controller belongs to another owner.

    .. attribute :: chart_version
        :type: str

        Resolved chart version shared by controller and scale set.

    .. attribute :: revision
        :type: Optional[int]

        Installed Helm revision when present, otherwise ``None``.

    .. attribute :: service_account
        :type: str

        Controller ServiceAccount name used by the scale set.

    .. attribute :: storage_uid
        :type: Optional[str]

        Verified Helm storage Secret UID when present, else ``None``.
    """

    namespace: str
    release: str
    present: bool
    owned: bool
    borrowed: bool
    chart_version: str
    revision: Optional[int]
    service_account: str
    storage_uid: Optional[str]


def parse_installed_chart_version(chart_label: str, expected_chart: str) -> str:
    """Extract the exact chart version from a Helm history chart label.

    :param chart_label: Helm history ``chart`` field, e.g.
        ``gha-runner-scale-set-controller-0.15.1``.
    :param expected_chart: Expected ARC chart name prefix.
    :returns: Extracted version suffix such as ``0.15.1``.
    :raises ValueError: The chart label does not start with ``expected_chart-``.
    """
    prefix = f"{expected_chart}-"
    if not chart_label.startswith(prefix) or len(chart_label) <= len(prefix):
        raise ValueError(ARC_CONTROLLER_CHART_UNRECOGNIZED)
    return chart_label[len(prefix) :]


def read_arc_token_file(path: Optional[Path]) -> str:
    """Read the dedicated ARC GitHub token through the shared token file reader.

    :param path: Configured ``[github.arc].token_file`` path.
    :returns: Nonempty single-token text with surrounding whitespace removed.
    :raises ValueError: The path is unset, unreadable, oversized, undecodable,
        empty, or contains internal whitespace.
    """
    if path is None:
        raise ValueError(ARC_TOKEN_FILE_REQUIRED)
    try:
        return read_token_file(path)
    except TargetError as exc:
        raise ValueError(ARC_TOKEN_FILE_INVALID) from exc


def _ownership_labels(ownership_id: str) -> dict[str, str]:
    """Return canonical ownership labels attached to run-owned ARC resources."""
    return {
        MANAGER_LABEL: MANAGER_VALUE,
        OPERATION_LABEL: ownership_id,
        RUN_ID_LABEL: ownership_id,
    }


def _controller_ownership_labels(ownership_id: str) -> dict[str, str]:
    """Return Helm-safe ownership labels for a run-owned ARC controller.

    Helm charts already emit ``app.kubernetes.io/managed-by: Helm``; using a
    namespaced ``ci-skills.spyroot.dev/managed-by`` key avoids duplicate YAML
    mapping keys in rendered manifests while preserving exact run ownership.
    """
    return {
        ARC_MANAGED_BY_LABEL: MANAGER_VALUE,
        OPERATION_LABEL: ownership_id,
        RUN_ID_LABEL: ownership_id,
    }


def _controller_owned(deployment: JSONObject, ownership_id: str) -> bool:
    """Return True when ``deployment`` carries this operation's controller labels."""
    metadata = json_object(deployment.get("metadata") or {})
    labels = json_object(metadata.get("labels") or {})
    return (
        labels.get(ARC_MANAGED_BY_LABEL) == MANAGER_VALUE
        and labels.get(OPERATION_LABEL) == ownership_id
        and labels.get(RUN_ID_LABEL) == ownership_id
    )


def arc_controller_values(
    ownership_id: str, *, install_id: str | None = None
) -> JSONObject:
    """Build minimal nonsecret Helm values for a run-owned ARC controller.

    :param ownership_id: Run ownership token attached to controller resources.
    :param install_id: Unique to one fresh Helm invocation, absent from plans.
    :returns: Values mapping compatible with ``gha-runner-scale-set-controller``.
    """
    labels = _controller_ownership_labels(ownership_id)
    if install_id is not None:
        labels[ARC_INSTALL_LABEL] = install_id
    return {"labels": labels}


def arc_scale_set_values(
    *,
    github_host: str,
    repository: str,
    scale_set_name: str,
    token_secret_name: str,
    registry_secret_name: str,
    image: str,
    source_root: str,
    min_runners: int,
    max_runners: int,
    controller_namespace: str,
    controller_service_account: str,
    ownership_id: str,
    install_id: str | None = None,
) -> JSONObject:
    """Build nonsecret Helm values for one repository-scoped ARC scale set.

    :param github_host: Selected GitHub hostname such as ``github.com``.
    :param repository: Selected ``owner/repository`` path.
    :param scale_set_name: Repository-scoped ARC ``runnerScaleSetName``.
    :param token_secret_name: Existing run-owned Secret carrying ``github_token``.
    :param registry_secret_name: Existing run-owned pull Secret for the toolbox image.
    :param image: Immutable digest-pinned Harbor runner toolbox image reference.
    :param source_root: Runner runtime directory containing ``run.sh``.
    :param min_runners: Minimum idle runner Pods.
    :param max_runners: Maximum concurrent runner Pods.
    :param controller_namespace: Namespace of the ARC controller.
    :param controller_service_account: ServiceAccount name of the ARC controller.
    :param ownership_id: Run ownership token attached to runner Pod templates.
    :param install_id: Fresh installation identity or the existing template label.
    :returns: Nonsecret values mapping for ``gha-runner-scale-set`` with
        ``containerMode`` unset.
    """
    labels = _ownership_labels(ownership_id)
    if install_id is not None:
        labels[ARC_INSTALL_LABEL] = install_id
    run_script = f"{source_root.rstrip('/')}/run.sh"
    return {
        "githubConfigUrl": f"https://{github_host}/{repository}",
        "githubConfigSecret": token_secret_name,
        "runnerScaleSetName": scale_set_name,
        "minRunners": min_runners,
        "maxRunners": max_runners,
        "controllerServiceAccount": {
            "namespace": controller_namespace,
            "name": controller_service_account,
        },
        "template": {
            "metadata": {"labels": labels},
            "spec": {
                "automountServiceAccountToken": False,
                "imagePullSecrets": [{"name": registry_secret_name}],
                "containers": [
                    {
                        "name": RUNNER_CONTAINER,
                        "image": image,
                        "imagePullPolicy": "IfNotPresent",
                        "command": [run_script],
                    }
                ],
            },
        },
    }


def _controller_deployments(
    kubernetes: KubernetesService, namespace: str, release: str
) -> Sequence[JSONObject]:
    """Read controller Deployments labelled with the Helm release instance."""
    listing = kubernetes.json(
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        f"{ARC_HELM_INSTANCE_LABEL}={release},app.kubernetes.io/part-of=gha-rs-controller",
        "-o",
        "json",
    )
    return json_objects(json_object(listing)["items"])


def _deployment_service_account(deployment: JSONObject, fallback: str) -> str:
    """Read the ServiceAccount name from a controller Deployment PodSpec."""
    spec = json_object(deployment.get("spec") or {})
    template = json_object(spec.get("template") or {})
    pod_spec = json_object(template.get("spec") or {})
    sa = pod_spec.get("serviceAccountName")
    if isinstance(sa, str) and sa.strip():
        return sa.strip()
    return fallback


def _default_controller_sa(release: str) -> str:
    """Derive the ARC controller chart's default ServiceAccount name."""
    if release.endswith("-gha-rs-controller"):
        return release
    return f"{release}-gha-rs-controller"


def _verify_rendered_absent(
    kubernetes: KubernetesService,
    namespace: str,
    manifest: str,
    accepted: Mapping[tuple[str, str], bool],
) -> None:
    """Reject collisions with existing non-CRD objects before fresh Helm install."""
    # Lazy import keeps `create_selfhosted_runner.py --help/--describe` stdlib-only.
    from lib.python.core.helm.resources import (
        read_rendered_resource,
        rendered_resources,
    )

    for resource in rendered_resources(
        manifest, namespace=namespace, accepted=accepted
    ):
        if resource.kind == _CLUSTER_CRD_KIND:
            continue
        existing = read_rendered_resource(kubernetes, resource)
        if existing is not None:
            raise KubernetesError(
                f"helm_resource_already_exists:{resource.kind}/{resource.name}"
            )


def arc_scale_sets(
    kubernetes: KubernetesService,
    namespace: str | None,
    name: str | None = None,
    *,
    invalid_reason: str = "arc_scale_set_inventory_invalid",
) -> Sequence[JSONObject]:
    """List scale sets, treating only confirmed missing ARC resource types as empty.

    :param kubernetes: Authenticated Kubernetes service.
    :param namespace: Selected namespace or None for a cluster-wide controller.
    :param name: Exact scale set to check during teardown, or all consumers.
    :param invalid_reason: Caller-specific error for a malformed list.
    :returns: Native scale sets without repository or ownership filtering.
    :raises KubernetesError: Access failed or the listing was malformed.
    """
    scope = (
        ("--namespace", namespace) if namespace is not None else ("--all-namespaces",)
    )
    selector = ("--field-selector", f"metadata.name={name}") if name is not None else ()
    result = kubernetes.command(
        "get", ARC_SCALE_SET_RESOURCE, *scope, *selector, "-o", "json"
    )
    if result.returncode:
        error = result.stderr.lower().strip()
        if (
            len(error.splitlines()) == 1
            and "autoscalingrunnerset" in error
            and any(
                error.removeprefix("error: ").startswith(marker)
                for marker in _MISSING_RESOURCE_TYPE_MARKERS
            )
        ):
            return ()
        raise KubernetesError(error_class(result))
    try:
        document = json_object(response_decoder().decode(result.stdout))
        return json_objects(document["items"])
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise KubernetesError(invalid_reason) from exc


def _owned_scale_set_labels(
    kubernetes: KubernetesService,
    resources: ResourceSet,
    scale_set_name: str,
    namespace: str,
) -> JSONObject | None:
    """Read owned template labels, using an owned token alone only for teardown."""
    matches = arc_scale_sets(kubernetes, namespace, scale_set_name)
    if matches:
        (scale_set,) = matches
        spec = json_object(scale_set.get("spec") or {})
        template = json_object(spec.get("template") or {})
        template_meta = json_object(template.get("metadata") or {})
        if not resources.owns({"metadata": template_meta}):
            return None
        return json_object(template_meta["labels"])
    token_secret = kubernetes.read(
        SECRET_KIND, scale_set_name + ARC_TOKEN_SECRET_SUFFIX, namespace
    )
    return {} if token_secret is not None and resources.owns(token_secret) else None


def _wait_scale_set_absent(
    kubernetes: KubernetesService,
    namespace: str,
    scale_set_name: str,
    timeout: int,
) -> None:
    """Wait until the AutoscalingRunnerSet custom resource has been deleted."""
    deadline = time.monotonic() + timeout
    while True:
        if not arc_scale_sets(kubernetes, namespace, scale_set_name):
            return
        if time.monotonic() >= deadline:
            raise KubernetesError(ARC_SCALE_SET_STILL_PRESENT)
        time.sleep(min(ARC_POLL_SECONDS, max(0.1, deadline - time.monotonic())))


def _scale_set_pods(
    kubernetes: KubernetesService, namespace: str, scale_set_name: str | None
) -> Sequence[JSONObject]:
    """Read Pods labelled with ``actions.github.com/scale-set-name``."""
    listing = kubernetes.json(
        "get",
        "pods",
        "-n",
        namespace,
        "-l",
        f"{ARC_LISTENER_LABEL}={scale_set_name}"
        if scale_set_name is not None
        else ARC_LISTENER_LABEL,
        "-o",
        "json",
    )
    return json_objects(json_object(listing)["items"])


def arc_namespace_in_use(kubernetes: KubernetesService, namespace: str) -> bool:
    """Check for any scale set or remaining ARC Pod before namespace removal.

    :param kubernetes: Bound service for a fresh, unfiltered tenant inventory.
    :param namespace: Runner namespace, independent of the controller location.
    :returns: Whether the namespace still contains ARC consumers.
    """
    return bool(
        arc_scale_sets(kubernetes, namespace)
        or _scale_set_pods(kubernetes, namespace, None)
    )


def _wait_pods_absent(
    kubernetes: KubernetesService,
    namespace: str,
    scale_set_name: str,
    timeout: int,
) -> None:
    """Wait until no runner or listener Pods remain for ``scale_set_name``."""
    deadline = time.monotonic() + timeout
    while True:
        pods = _scale_set_pods(kubernetes, namespace, scale_set_name)
        if not pods:
            return
        if time.monotonic() >= deadline:
            raise KubernetesError(ARC_PODS_STILL_PRESENT)
        time.sleep(min(ARC_POLL_SECONDS, max(0.1, deadline - time.monotonic())))


def observe_arc_controller(
    kubernetes: KubernetesService,
    action: ArcAction,
    *,
    helm: Optional[HelmClient] = None,
) -> ArcControllerObservation:
    """Inspect an existing ARC controller release and enforce chart-version parity.

    :param kubernetes: Authenticated Kubernetes service.
    :param action: Validated ARC action parameters.
    :param helm: Optional preconstructed :class:`HelmClient` for testing.
    :returns: Observed controller presence, ownership, chart version, and ServiceAccount.
    :raises ValueError: Explicit ``--chart-version`` disagrees with a borrowed
        controller, or the installed release is not an ARC controller chart.
    :raises HelmError: Native Helm history or storage read fails.
    :raises KubernetesError: Native Deployment lookup fails.
    """  # noqa: DOC502,DOC503 - HelmClient and KubernetesService propagate operational errors.
    client = helm or HelmClient(kubernetes)
    release: Optional[HelmRelease] = client.status(
        action.controller_release, action.controller_namespace, timeout=action.timeout
    )
    if release is None:
        version = action.requested_chart_version or DEFAULT_ARC_CHART_VERSION
        return ArcControllerObservation(
            namespace=action.controller_namespace,
            release=action.controller_release,
            present=False,
            owned=False,
            borrowed=False,
            chart_version=version,
            revision=None,
            service_account=_default_controller_sa(action.controller_release),
            storage_uid=None,
        )
    storage = read_helm_storage(kubernetes, release)
    installed_version = parse_installed_chart_version(
        release.chart, ARC_CONTROLLER_CHART
    )
    deployments = _controller_deployments(
        kubernetes, action.controller_namespace, action.controller_release
    )
    owned = bool(deployments) and all(
        _controller_owned(item, action.ownership_id) for item in deployments
    )
    borrowed = not owned
    if (
        action.requested_chart_version is not None
        and action.requested_chart_version != installed_version
    ):
        raise ValueError(ARC_CONTROLLER_VERSION_MISMATCH)
    sa_fallback = _default_controller_sa(action.controller_release)
    service_account = (
        _deployment_service_account(deployments[0], sa_fallback)
        if deployments
        else sa_fallback
    )
    return ArcControllerObservation(
        namespace=action.controller_namespace,
        release=action.controller_release,
        present=True,
        owned=owned,
        borrowed=borrowed,
        chart_version=installed_version,
        revision=release.revision,
        service_account=service_account,
        storage_uid=storage.uid if storage is not None else None,
    )


class ObserveArcController(K8SCallback[ArcAction]):
    """Read live ARC controller state before plan confirmation and apply."""

    def run(self) -> JSONObject:
        """Observe controller release ownership and resolve the ARC chart version.

        :returns: Non-mutating controller observation evidence.
        :raises ValueError: Installed controller chart version mismatches
            ``--chart-version`` or explicit controller namespace is absent.
        :raises HelmError: Helm release history read fails.
        :raises KubernetesError: Kubernetes namespace or Deployment read fails.
        """  # noqa: DOC502,DOC503 - Shared observers propagate validation and provider errors.
        if self.action.controller_namespace_explicit:
            ns = self.kubernetes.read("namespace", self.action.controller_namespace, "")
            if ns is None:
                raise ValueError(ARC_CONTROLLER_NAMESPACE_MISSING)
        observation = observe_arc_controller(self.kubernetes, self.action)
        self.state.arc_controller = observation
        ownership = (
            ArcControllerOwnership.BORROWED
            if observation.borrowed
            else ArcControllerOwnership.OWNED
            if observation.owned
            else ArcControllerOwnership.PLANNED_OWNED
        )
        return {
            "verified": True,
            "action": VERIFIED,
            "namespace": observation.namespace,
            "release": observation.release,
            "present": observation.present,
            "ownership": ownership.value,
            "chart_version": observation.chart_version,
            "service_account": observation.service_account,
        }


def _controller_in_use(
    kubernetes: KubernetesService, action: ArcAction, deployments: Sequence[JSONObject]
) -> bool:
    """Require target drain and check every controller watch scope before removal."""
    if arc_scale_sets(kubernetes, action.namespace, action.scale_set_name):
        raise KubernetesError(ARC_SCALE_SET_STILL_PRESENT)
    if _scale_set_pods(kubernetes, action.namespace, action.scale_set_name):
        raise KubernetesError(ARC_PODS_STILL_PRESENT)
    watches: set[str | None] = set()
    for deployment in deployments:
        if not _controller_owned(deployment, action.ownership_id):
            raise KubernetesError(ARC_CONTROLLER_UNVERIFIED)
        labels = json_object(json_object(deployment["metadata"])["labels"])
        watch = labels.get(ARC_WATCH_NAMESPACE)
        if watch is not None and (not isinstance(watch, str) or not watch):
            raise KubernetesError(ARC_CONTROLLER_UNVERIFIED)
        watches.add(watch)
    # A partially installed controller may not yet have a Deployment.
    if not watches or None in watches:
        return bool(arc_scale_sets(kubernetes, None))
    return any(arc_scale_sets(kubernetes, namespace) for namespace in watches)


@dataclass
class _FreshArcInstall:
    """Track native installs dispatched after all collision checks.

    :param name: Selected Helm release.
    :param namespace: Release storage namespace.
    :param chart: Expected versioned chart.
    :param values: Nonsecret values for verification.
    :param dispatched: Whether Helm reached native dispatch.
    :param storage_uid: Previously observed storage identity, if available.

    .. attribute :: name
        :type: str

        Helm release selected by the callback.

    .. attribute :: namespace
        :type: str

        Storage namespace for the release.

    .. attribute :: chart
        :type: str

        Expected chart name and version from native history.

    .. attribute :: values
        :type: JSONObject

        Nonsecret chart values including this operation's ownership labels.

    .. attribute :: dispatched
        :type: bool

        Whether native installation reached the mutation boundary.

    .. attribute :: storage_uid
        :type: str | None

        Release storage UID if observed before failure.
    """

    name: str
    namespace: str
    chart: str
    values: JSONObject
    dispatched: bool = False
    storage_uid: str | None = None

    def mark_dispatched(self) -> None:
        """Record the mutation even if Helm never returns a successful response."""
        self.dispatched = True

    def verify_rollback(
        self, kubernetes: KubernetesService, client: HelmClient, timeout: int
    ) -> bool:
        """Check revision, chart, immutable storage and operation-specific values.

        :param kubernetes: Bound cluster for the storage read.
        :param client: Native Helm client for this cluster.
        :param timeout: Native request budget in seconds.
        :returns: Whether the dispatched release still exists and matches.
        :raises KubernetesError: Ownership cannot be proved.
        """
        release = client.status(self.name, self.namespace, timeout=timeout)
        if release is None:
            return False
        storage = read_helm_storage(kubernetes, release)
        if (
            release.revision != 1
            or release.chart != self.chart
            or storage is None
            or (self.storage_uid is not None and storage.uid != self.storage_uid)
            or not client.values_match(release, self.values, timeout=timeout)
        ):
            raise KubernetesError("arc_rollback_identity_mismatch")
        return True


class DeployArcController(K8SCallback[ArcAction]):
    """Install a run-owned ARC controller when absent, preserving borrowed ones."""

    def __init__(self, action: ArcAction) -> None:
        """Track whether this callback installed the controller for rollback cleanup.

        :param action: Validated ARC action parameters.
        """
        super().__init__(action)
        self._install: _FreshArcInstall | None = None

    def run(self) -> JSONObject:
        """Ensure an ARC controller is deployed at the confirmed chart version.

        :returns: Verified controller deployment or preserved-borrowed evidence.
        :raises ValueError: Controller observation was not captured before deploy.
        :raises HelmError: OCI chart pull or Helm install fails.
        :raises KubernetesError: Controller rollout or Deployment read-back fails.
        """  # noqa: DOC502,DOC503 - Helm and Kubernetes helpers propagate errors.
        obs = self.state.arc_controller
        if obs is None:
            obs = observe_arc_controller(self.kubernetes, self.action)
            self.state.arc_controller = obs
        if obs.present:
            deployments = _controller_deployments(
                self.kubernetes, obs.namespace, obs.release
            )
            if not deployments:
                raise KubernetesError(ARC_CONTROLLER_DEPLOYMENT_MISSING)
            for item in deployments:
                name = str(json_object(item["metadata"])["name"])
                self.kubernetes.wait_rollout("deployment", name, obs.namespace)
            return {
                "verified": True,
                "action": NO_OP,
                "ownership": (
                    ArcControllerOwnership.BORROWED
                    if obs.borrowed
                    else ArcControllerOwnership.OWNED
                ).value,
                "namespace": obs.namespace,
                "release": obs.release,
                "chart_version": obs.chart_version,
                "revision": obs.revision,
                "service_account": obs.service_account,
                "storage_uid": obs.storage_uid,
            }
        client = HelmClient(self.kubernetes)
        values = arc_controller_values(self.action.ownership_id, install_id=uuid4().hex)
        with pull_oci_chart(
            ARC_CHART_REGISTRY,
            ARC_CONTROLLER_CHART,
            obs.chart_version,
            timeout=self.action.timeout,
        ) as chart:
            self._install = _FreshArcInstall(
                obs.release,
                obs.namespace,
                f"{ARC_CONTROLLER_CHART}-{obs.chart_version}",
                values,
            )
            installed = client.install_fresh(
                obs.release,
                obs.namespace,
                chart,
                values,
                verify_absent=lambda manifest: _verify_rendered_absent(
                    self.kubernetes, obs.namespace, manifest, _ARC_CONTROLLER_TYPES
                ),
                on_dispatch=self._install.mark_dispatched,
                timeout=self.action.timeout,
                server_dry_run=False,
            )
        deployments = _controller_deployments(
            self.kubernetes, obs.namespace, obs.release
        )
        if not deployments:
            raise KubernetesError(ARC_CONTROLLER_DEPLOYMENT_MISSING)
        for item in deployments:
            name = str(json_object(item["metadata"])["name"])
            self.kubernetes.wait_rollout("deployment", name, obs.namespace)
        refreshed = observe_arc_controller(self.kubernetes, self.action, helm=client)
        if not refreshed.present or not refreshed.owned or not refreshed.storage_uid:
            raise KubernetesError(ARC_CONTROLLER_UNVERIFIED)
        self._install.storage_uid = refreshed.storage_uid
        self.state.arc_controller = refreshed
        return {
            "verified": True,
            "action": APPLIED,
            "ownership": ArcControllerOwnership.OWNED.value,
            "namespace": refreshed.namespace,
            "release": refreshed.release,
            "chart_version": refreshed.chart_version,
            "revision": installed.revision,
            "service_account": refreshed.service_account,
            "storage_uid": refreshed.storage_uid,
            "deployment_uid": str(json_object(deployments[0]["metadata"])["uid"]),
        }

    def cleanup(self) -> JSONObject:
        """Uninstall a controller installed by this run only when the workflow failed.

        :returns: Empty mapping when preserved, or rollback evidence on failure.
        """
        install = self._install
        if not self.state.failed or install is None or not install.dispatched:
            return {}
        retained = self.state.arc_retained_namespaces
        if self.action.namespace in retained:
            retained.add(install.namespace)
            return {"action": NO_OP, "preserved": True}
        retained.add(install.namespace)
        client = HelmClient(self.kubernetes)
        action = NO_OP
        if install.verify_rollback(self.kubernetes, client, self.action.timeout):
            deployments = _controller_deployments(
                self.kubernetes, install.namespace, install.name
            )
            if _controller_in_use(self.kubernetes, self.action, deployments):
                return {"action": NO_OP, "preserved": True}
            if client.uninstall(
                install.name, install.namespace, timeout=self.action.timeout
            ):
                action = APPLIED
        retained.discard(install.namespace)
        self._install = None
        return {
            "action": action,
            "namespace": install.namespace,
            "release": install.name,
        }


class DeployArcScaleSet(K8SCallback[ArcAction]):
    """Deploy or reconcile one repository-scoped ARC ephemeral scale set."""

    def __init__(self, action: ArcAction) -> None:
        """Retain failure-rollback handles for freshly created Secrets and release.

        :param action: Validated ARC action parameters.
        """
        super().__init__(action)
        self._resources: Optional[ResourceSet] = None
        self._install: _FreshArcInstall | None = None

    def _apply_secrets(self, resources: ResourceSet, token: str) -> tuple[str, str]:
        """Reconcile run-owned registry pull and ARC GitHub token Secrets."""
        labels = _ownership_labels(self.action.ownership_id)
        registry_name = self.action.scale_set_name + REGISTRY_SECRET_SUFFIX
        token_name = self.action.scale_set_name + ARC_TOKEN_SECRET_SUFFIX
        resources.apply(
            registry_secret(
                registry_name,
                self.state.harbor.dockerconfig,
                labels,
            )
        )
        encoded = base64.b64encode(token.encode()).decode()
        with execution_trace(None):
            resources.apply(
                {
                    "apiVersion": POD_API,
                    "kind": SECRET_KIND,
                    "metadata": {"name": token_name, "labels": labels},
                    "type": "Opaque",
                    "data": {ARC_TOKEN_SECRET_KEY: encoded},
                }
            )
        return registry_name, token_name

    def _verify_scale_set_readback(
        self,
        scale_set: Optional[JSONObject],
        *,
        expected_url: str,
        expected_image: str,
    ) -> tuple[str, str]:
        """Verify live AutoscalingRunnerSet identity, URL, bounds, and runner image."""
        if scale_set is None:
            raise KubernetesError(ARC_SCALE_SET_READBACK_MISSING)
        metadata = json_object(scale_set.get("metadata") or {})
        spec = json_object(scale_set.get("spec") or {})
        uid = str(metadata.get("uid", "")).strip()
        observed_url = str(spec.get("githubConfigUrl", "")).strip()
        if not uid or observed_url != expected_url:
            raise KubernetesError(ARC_SCALE_SET_READBACK_MISMATCH)
        if (
            spec.get("minRunners") != self.action.min_runners
            or spec.get("maxRunners") != self.action.max_runners
        ):
            raise KubernetesError(ARC_SCALE_SET_READBACK_MISMATCH)
        template = json_object(spec.get("template") or {})
        pod_spec = json_object(template.get("spec") or {})
        containers = json_objects(pod_spec.get("containers") or [])
        runner_images = [
            str(item.get("image", ""))
            for item in containers
            if item.get("name") == RUNNER_CONTAINER
        ]
        if expected_image not in runner_images:
            raise KubernetesError(ARC_SCALE_SET_READBACK_MISMATCH)
        return uid, observed_url

    def run(self) -> JSONObject:
        """Install or update the ARC scale set and independently verify read-back.

        :returns: Verified scale-set evidence with chart version, image, and bounds.
        :raises ValueError: Token file is missing/invalid or controller state is absent.
        :raises HelmError: OCI chart pull, install, upgrade, or values check fails.
        :raises KubernetesError: Secret apply, ownership check, or read-back fails.
        """  # noqa: DOC502,DOC503 - Shared token, Helm, and Kubernetes helpers propagate errors.
        controller = self.state.require_arc_controller()
        token = read_arc_token_file(self.action.token_file)
        image = published_image(self.state.published_image)
        resources = ResourceSet(
            self.kubernetes, self.action.namespace, self.action.ownership_id
        )
        self._resources = resources
        client = HelmClient(self.kubernetes)
        existing = client.status(
            self.action.scale_set_name,
            self.action.namespace,
            timeout=self.action.timeout,
        )
        if existing is None:
            install_id = uuid4().hex
        else:
            labels = _owned_scale_set_labels(
                self.kubernetes,
                resources,
                self.action.scale_set_name,
                self.action.namespace,
            )
            if labels is None:
                raise KubernetesError(ARC_SCALE_SET_UNOWNED)
            if not labels:
                raise KubernetesError(ARC_SCALE_SET_READBACK_MISSING)
            # Preserve the original marker on repeat and upgrade, including legacy
            # releases which predate install markers.
            install_id = labels.get(ARC_INSTALL_LABEL)
            if install_id is not None and not isinstance(install_id, str):
                raise KubernetesError(ARC_SCALE_SET_READBACK_MISMATCH)
        registry_name, token_name = self._apply_secrets(resources, token)
        secrets_changed = any(item["action"] == APPLIED for item in resources.evidence)
        expected_url = (
            f"https://{self.state.github.host}/{self.state.github.repository}"
        )
        values = arc_scale_set_values(
            github_host=self.state.github.host,
            repository=self.state.github.repository,
            scale_set_name=self.action.scale_set_name,
            token_secret_name=token_name,
            registry_secret_name=registry_name,
            image=image,
            source_root=self.action.source_root,
            min_runners=self.action.min_runners,
            max_runners=self.action.max_runners,
            controller_namespace=controller.namespace,
            controller_service_account=controller.service_account,
            ownership_id=self.action.ownership_id,
            install_id=install_id,
        )
        action_status = APPLIED
        if existing is not None:
            existing_version = parse_installed_chart_version(
                existing.chart, ARC_SCALE_SET_CHART
            )
            if (
                existing.status == "deployed"
                and existing_version == controller.chart_version
                and client.values_match(existing, values, timeout=self.action.timeout)
            ):
                release = existing
                action_status = APPLIED if secrets_changed else NO_OP
            else:
                with pull_oci_chart(
                    ARC_CHART_REGISTRY,
                    ARC_SCALE_SET_CHART,
                    controller.chart_version,
                    timeout=self.action.timeout,
                ) as chart:
                    release = client.upgrade_existing(
                        self.action.scale_set_name,
                        self.action.namespace,
                        chart,
                        values,
                        expected_revision=existing.revision,
                        timeout=self.action.timeout,
                    )
        else:
            with pull_oci_chart(
                ARC_CHART_REGISTRY,
                ARC_SCALE_SET_CHART,
                controller.chart_version,
                timeout=self.action.timeout,
            ) as chart:
                self._install = _FreshArcInstall(
                    self.action.scale_set_name,
                    self.action.namespace,
                    f"{ARC_SCALE_SET_CHART}-{controller.chart_version}",
                    values,
                )
                release = client.install_fresh(
                    self.action.scale_set_name,
                    self.action.namespace,
                    chart,
                    values,
                    verify_absent=lambda manifest: _verify_rendered_absent(
                        self.kubernetes,
                        self.action.namespace,
                        manifest,
                        _ARC_SCALE_SET_TYPES,
                    ),
                    on_dispatch=self._install.mark_dispatched,
                    timeout=self.action.timeout,
                    server_dry_run=False,
                )
        storage = read_helm_storage(self.kubernetes, release)
        if storage is None or not storage.uid:
            raise KubernetesError(ARC_SCALE_SET_READBACK_MISMATCH)
        if self._install is not None:
            self._install.storage_uid = storage.uid
        scale_set = self.kubernetes.read(
            ARC_SCALE_SET_RESOURCE,
            self.action.scale_set_name,
            self.action.namespace,
        )
        scale_set_uid, observed_url = self._verify_scale_set_readback(
            scale_set, expected_url=expected_url, expected_image=image
        )
        result: JSONObject = {
            "verified": True,
            "action": action_status,
            "runner_mode": RUNNER_MODE_EPHEMERAL,
            "namespace": self.action.namespace,
            "scale_set_name": self.action.scale_set_name,
            "scale_set_uid": scale_set_uid,
            "github_config_url": observed_url,
            "chart_version": controller.chart_version,
            "revision": release.revision,
            "storage_uid": storage.uid,
            "min_runners": self.action.min_runners,
            "max_runners": self.action.max_runners,
            "image": image,
            "controller_namespace": controller.namespace,
            "controller_release": controller.release,
            "controller_ownership": (
                ArcControllerOwnership.BORROWED
                if controller.borrowed
                else ArcControllerOwnership.OWNED
            ).value,
            "secret_types": [PULL_SECRET_TYPE, "Opaque"],
        }
        self.state.deployment_result = result
        return result

    def _recover_resources(self) -> bool:
        """Recover mutated Secrets on failure and report whether recovery ran."""
        if self._resources is None:
            return False
        if not self._resources.created and not any(
            item["action"] == APPLIED for item in self._resources.evidence
        ):
            return False
        self._resources.recover()
        return True

    def cleanup(self) -> JSONObject:
        """Roll back freshly installed scale set and Secrets when the workflow fails.

        :returns: Empty mapping when preserved, or rollback evidence on failure.
        :raises KubernetesError: The live scale set cannot be attributed to this run.
        """
        if not self.state.failed:
            return {}
        removed_release = False
        install = self._install
        if install is not None and install.dispatched:
            self.state.arc_retained_namespaces.add(install.namespace)
            client = HelmClient(self.kubernetes)
            if install.verify_rollback(self.kubernetes, client, self.action.timeout):
                if (
                    self._resources is None
                    or _owned_scale_set_labels(
                        self.kubernetes,
                        self._resources,
                        install.name,
                        install.namespace,
                    )
                    is None
                ):
                    raise KubernetesError(ARC_SCALE_SET_UNOWNED)
                removed_release = client.uninstall(
                    install.name, install.namespace, timeout=self.action.timeout
                )
        try:
            if install is not None and install.dispatched:
                _wait_scale_set_absent(
                    self.kubernetes,
                    install.namespace,
                    install.name,
                    self.action.timeout,
                )
                _wait_pods_absent(
                    self.kubernetes,
                    install.namespace,
                    install.name,
                    self.action.timeout,
                )
                self._install = None
                self.state.arc_retained_namespaces.discard(install.namespace)
        finally:
            recovered = self._recover_resources()
        if not removed_release and not recovered:
            return {}
        return {
            "action": APPLIED,
            "namespace": self.action.namespace,
            "scale_set_name": self.action.scale_set_name,
            "release_removed": removed_release,
        }


class DeleteArcScaleSet(K8SCallback[ArcAction]):
    """Uninstall one owned ARC scale set, remove its Secrets, and prove absence."""

    def run(self) -> JSONObject:
        """Remove the scale set and run-owned Secrets and verify no Pods remain.

        :returns: Verified applied or no-op deletion evidence.
        :raises HelmError: Helm uninstall or verification fails.
        :raises KubernetesError: Secret deletion or Pod absence check fails.
        """  # noqa: DOC502,DOC503 - Helm and ResourceSet propagate errors.
        resources = ResourceSet(
            self.kubernetes, self.action.namespace, self.action.ownership_id
        )
        client = HelmClient(self.kubernetes)
        existing = client.status(
            self.action.scale_set_name,
            self.action.namespace,
            timeout=self.action.timeout,
        )
        if (
            existing is not None
            and _owned_scale_set_labels(
                self.kubernetes,
                resources,
                self.action.scale_set_name,
                self.action.namespace,
            )
            is None
        ):
            raise KubernetesError(ARC_SCALE_SET_UNOWNED)
        removed_release = (
            client.uninstall(
                self.action.scale_set_name,
                self.action.namespace,
                timeout=self.action.timeout,
            )
            if existing is not None
            else False
        )
        _wait_scale_set_absent(
            self.kubernetes,
            self.action.namespace,
            self.action.scale_set_name,
            self.action.timeout,
        )
        _wait_pods_absent(
            self.kubernetes,
            self.action.namespace,
            self.action.scale_set_name,
            self.action.timeout,
        )
        removed_token = resources.delete(
            SECRET_KIND, self.action.scale_set_name + ARC_TOKEN_SECRET_SUFFIX
        )
        removed_registry = resources.delete(
            SECRET_KIND, self.action.scale_set_name + REGISTRY_SECRET_SUFFIX
        )
        changed = removed_release or removed_token or removed_registry
        return {
            "verified": True,
            "action": APPLIED if changed else NO_OP,
            "runner_mode": RUNNER_MODE_EPHEMERAL,
            "namespace": self.action.namespace,
            "scale_set_name": self.action.scale_set_name,
            "release_removed": removed_release,
            "secrets_removed": removed_token or removed_registry,
        }


class DeleteArcController(K8SCallback[ArcAction]):
    """Uninstall the ARC controller only when this run installed it."""

    def run(self) -> JSONObject:
        """Remove a run-owned ARC controller while preserving any borrowed controller.

        :returns: Verified deletion, absence, or borrowed-preservation evidence.
        :raises HelmError: Helm uninstall or verification fails.
        :raises KubernetesError: Deployment lookup, identity check, or scale-set
            barrier fails.
        """  # noqa: DOC502,DOC503 - Helm and Kubernetes helpers propagate errors.
        prior = self.state.arc_controller
        client = HelmClient(self.kubernetes)
        obs = observe_arc_controller(self.kubernetes, self.action, helm=client)
        self.state.arc_controller = obs
        if not obs.present:
            return {
                "verified": True,
                "action": NO_OP,
                "ownership": ArcControllerOwnership.ABSENT.value,
                "namespace": obs.namespace,
                "release": obs.release,
                "preserved": False,
            }
        if obs.borrowed:
            self.state.arc_retained_namespaces.add(obs.namespace)
            return {
                "verified": True,
                "action": NO_OP,
                "ownership": ArcControllerOwnership.BORROWED.value,
                "namespace": obs.namespace,
                "release": obs.release,
                "chart_version": obs.chart_version,
                "preserved": True,
            }
        if (
            prior is not None
            and prior.present
            and prior.storage_uid
            and obs.storage_uid != prior.storage_uid
        ):
            raise KubernetesError(ARC_CONTROLLER_UNVERIFIED)
        deployments = _controller_deployments(
            self.kubernetes, obs.namespace, obs.release
        )
        if not obs.storage_uid or not deployments:
            raise KubernetesError(ARC_CONTROLLER_UNVERIFIED)
        if _controller_in_use(self.kubernetes, self.action, deployments):
            self.state.arc_retained_namespaces.add(obs.namespace)
            return {
                "verified": True,
                "action": NO_OP,
                "ownership": ArcControllerOwnership.OWNED.value,
                "namespace": obs.namespace,
                "release": obs.release,
                "preserved": True,
            }
        removed = client.uninstall(
            obs.release, obs.namespace, timeout=self.action.timeout
        )
        return {
            "verified": True,
            "action": APPLIED if removed else NO_OP,
            "ownership": ArcControllerOwnership.OWNED.value,
            "namespace": obs.namespace,
            "release": obs.release,
            "preserved": False,
        }
