"""Typed state passed through declared image and runner delivery callbacks.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Optional

from lib.python.core.abstract.context import ExecutionContext
from lib.python.core.abstract.skill_action import AuthAction
from lib.python.core.json_types import JSONObject
from lib.python.core.runner_scope import ScopeObservation

ARC_CONTROLLER_OBSERVATION_REQUIRED: Final = "arc_controller_observation_required"

if TYPE_CHECKING:
    from lib.python.access.harbor_credentials import RegistryCredential
    from lib.python.core.cli_api import ReadSession, RequestDeadline
    from lib.python.core.github.arc import ArcControllerObservation
    from lib.python.core.github.github import GitHubService
    from lib.python.core.github.session import GitHubIdentitySession
    from lib.python.core.harbor.registry_mirror import HarborService
    from lib.python.core.kubernetes.kubernetes import KubernetesService
    from lib.python.core.runner import RunnerRuntime
    from lib.python.core.target import GitHubTarget, HarborTarget, Target
    from lib.python.core.toolbox import ToolboxBuildResult


@dataclass(frozen=True)
class ProviderAuthAction(AuthAction):
    """Select existing target credentials and bound provider operations.

    :param target: Runtime target already resolved by the calling workflow.
    :param timeout: Positive maximum seconds for each native provider request.
    :param deadline: Optional shared absolute budget for the calling operation.

    AuthAction defines the inherited target field.

    .. attribute :: timeout
        :type: int

        Positive maximum seconds for each native provider request.

    .. attribute :: deadline
        :type: Optional[RequestDeadline]

        Shared absolute operation budget when selected by the caller.
    """

    timeout: int
    deadline: Optional[RequestDeadline] = field(default=None, kw_only=True)


@dataclass
class DeliveryState(ExecutionContext):
    """Retain private services and typed outputs between ordered callbacks.

    Authentication fills service fields before provider operations run. Producers
    assign image, runtime, and deployment fields before their declared consumers.
    ExecutionContext documents inherited argument/report fields; SkillState
    documents shared invocation settings, results, and cleanup evidence.

    :ivar kubernetes_target: Credential-bound target retained during configuration.
    :ivar harbor_target: Concrete Harbor selection retained during configuration.
    :ivar harbor_credential: Private registry credential read once per invocation.
    :ivar github_target: Concrete GitHub selection retained during configuration.
    :ivar github_session: Private native session read once per invocation.
    :ivar kubernetes: Verified Kubernetes service assigned by K8SAuth.
    :ivar harbor: Private registry service assigned by HarborAuth.
    :ivar github: Verified GitHub service assigned by GitHubAuth.
    :ivar github_identity: Private identity session before repository creation.
    :ivar build_result: Image identity assigned by BuildToolbox.
    :ivar source_image: Immutable publication input assigned by plan or build.
    :ivar published_image: Verified image assigned by plan or HarborPush.
    :ivar runner_runtime: Private registration inputs assigned by provider setup.
    :ivar deployment_result: Safe workload read-back assigned by DeployRunner.
    :param runner_scopes: Namespace observations shared by runner callbacks.
    :param access_evidence: Safe provider identity records, populated by authentication.

    .. attribute :: kubernetes_target
        :type: Target

        Credential-bound Kubernetes target retained before execution.

    .. attribute :: harbor_target
        :type: HarborTarget

        Concrete Harbor selection retained before execution.

    .. attribute :: harbor_credential
        :type: RegistryCredential

        Private registry credential retained before execution.

    .. attribute :: github_target
        :type: GitHubTarget

        Concrete GitHub selection retained before execution.

    .. attribute :: github_session
        :type: ReadSession

        Private native credential session retained before execution.

    .. attribute :: kubernetes
        :type: KubernetesService

        Verified Kubernetes service assigned by K8SAuth.

    .. attribute :: harbor
        :type: HarborService

        Private registry service assigned by HarborAuth.

    .. attribute :: github
        :type: GitHubService

        Verified GitHub service assigned by GitHubAuth.

    .. attribute :: github_identity
        :type: GitHubIdentitySession

        Shared github identity retained for this invocation.

    .. attribute :: build_result
        :type: ToolboxBuildResult

        Image identity assigned by BuildToolbox.

    .. attribute :: source_image
        :type: str

        Immutable publication input assigned by plan or build.

    .. attribute :: published_image
        :type: str

        Verified image assigned by plan or HarborPush.

    .. attribute :: runner_runtime
        :type: RunnerRuntime

        Private registration inputs assigned by provider setup.

    .. attribute :: deployment_result
        :type: JSONObject

        Safe workload read-back assigned by DeployRunner.

    .. attribute :: access_evidence
        :type: MutableMapping[str, JSONObject]

        Safe provider identity records, populated by authentication.

    .. attribute :: arc_controller
        :type: Optional[ArcControllerObservation]

        Observed ARC controller release state for ephemeral GitHub runner workflows.

    .. attribute :: arc_retained_namespaces
        :type: set[str]

        Namespaces protected from cascading deletion while ARC cleanup is unresolved.
    """

    kubernetes_target: Target = field(init=False, repr=False)
    harbor_target: HarborTarget = field(init=False, repr=False)
    harbor_credential: RegistryCredential = field(init=False, repr=False)
    github_target: GitHubTarget = field(init=False, repr=False)
    github_session: ReadSession = field(init=False, repr=False)
    kubernetes: KubernetesService = field(init=False, repr=False)
    harbor: HarborService = field(init=False, repr=False)
    github: GitHubService = field(init=False, repr=False)
    github_identity: GitHubIdentitySession = field(init=False, repr=False)
    build_result: ToolboxBuildResult = field(init=False, repr=False)
    source_image: str = field(init=False, repr=False)
    published_image: str = field(init=False, repr=False)
    runner_runtime: RunnerRuntime = field(init=False, repr=False)
    deployment_result: JSONObject = field(init=False, repr=False)
    access_evidence: MutableMapping[str, JSONObject] = field(default_factory=dict)
    runner_scopes: MutableMapping[str, ScopeObservation] = field(default_factory=dict)
    arc_controller: Optional[ArcControllerObservation] = None
    arc_retained_namespaces: set[str] = field(default_factory=set)

    def require_arc_controller(self) -> ArcControllerObservation:
        """Return the observed ARC controller state or fail closed when absent.

        :returns: Live ARC controller observation recorded earlier in the workflow.
        :raises ValueError: Controller observation has not been recorded yet.
        """
        if self.arc_controller is None:
            raise ValueError(ARC_CONTROLLER_OBSERVATION_REQUIRED)
        return self.arc_controller
