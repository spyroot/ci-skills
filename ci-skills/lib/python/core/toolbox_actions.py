"""Plan and compose toolbox, registry, and runner delivery operations.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, MutableMapping, MutableSequence, Sequence
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Final, Optional

from lib.python.access.credentials import bind_sources
from lib.python.core.abstract.callback import DeferredCallback
from lib.python.core.abstract.skill_action import SkillAction
from lib.python.core.abstract.skill_plugin_type import SkillPluginType
from lib.python.core.catalog import (
    COMMAND_BY_KIND,
    COMMANDS,
    ROUTED_RESULT_SCHEMA_VERSION,
    describe,
    missing_required_options,
)
from lib.python.core.cli import parser
from lib.python.core.cli_api import APIError
from lib.python.core.delivery_state import DeliveryState
from lib.python.core.endpoints import (
    GITHUB_AUTHORITY,
    HARBOR_AUTHORITY,
    KUBERNETES_AUTHORITY,
    ROUTING_RESULT_KEY,
)
from lib.python.core.executor import WorkflowExecutor
from lib.python.core.github.arc import (
    ARC_TOKEN_FILE_REQUIRED,
    ArcAction,
    ArcControllerOwnership,
    arc_namespace_in_use,
)
from lib.python.core.harbor.registry_mirror import (
    HarborCallback,
    TagSnapshot,
    image_at_digest,
)
from lib.python.core.helm.native import HelmError
from lib.python.core.json_types import (
    JSONObject,
    JSONValue,
    copy_json,
    is_json_value,
    json_object,
)
from lib.python.core.kubernetes.kubernetes import K8SCallback, KubernetesError
from lib.python.core.kubernetes.resources import ResourceSet
from lib.python.core.kubernetes.run_scope import (
    RUN_ID_LIMIT,
    RunScope,
    validate_namespace,
)
from lib.python.core.kubernetes.runner import published_image
from lib.python.core.kubernetes.runner_scope import observe_namespace, scope_key
from lib.python.core.project_binding import resolve_target
from lib.python.core.report import emit_result, plan_digest, report
from lib.python.core.runner import RunnerAction
from lib.python.core.runner_identity import (
    RepositoryIdentity,
    RepositorySource,
    ResolvedName,
    resolve_name,
    resolve_repository,
    validate_project_name,
)
from lib.python.core.runner_options import (
    ARC_OPTIONS_REQUIRE_EPHEMERAL,
    ARC_REJECTS_RUNNER_LABELS,
    RUNNER_MODE_EPHEMERAL,
    RUNNER_MODE_PERSISTENT,
    SingleValue,
    kubernetes_runner_name,
    parse_arc_capacity,
    parse_arc_chart_version,
    parse_arc_controller_release,
    parse_runner_mode,
    runner_tags,
)
from lib.python.core.runner_scope import (
    ScopeObservation,
    ScopePurpose,
    ScopeSource,
    scope_record,
)
from lib.python.core.schema import SCHEMA_DIRECTORY, TOOLBOX_SCHEMA
from lib.python.core.target import Target
from lib.python.core.toolbox import (
    BUILD_TAG_PREFIX as BUILD_TAG_PREFIX,  # noqa: PLC0414 - compatibility export
)
from lib.python.core.toolbox import (
    DIGEST_ANNOTATION,
    IMAGE_ANNOTATION,
    MANAGED_VALUE,
    BuildAction,
    BuildToolbox,
    ToolboxError,
    ToolboxSpec,
    build_annotations,
    build_candidate_reference,
    resolve_build_candidate,
)
from lib.python.core.toolbox import (
    FINGERPRINT_TAG_LENGTH as FINGERPRINT_TAG_LENGTH,  # noqa: PLC0414 - compatibility export
)
from lib.python.sys.status import APPLIED, BLOCKED, DRY_RUN, NO_OP, PASS, PLANNED

DEFAULT_OPERATION_TIMEOUT: Final = 1800
MUTATION_OPERATIONS: Final = ("create", "update", "delete")
CLEANUP_IDENTITY_MISSING: Final = "runner_namespace_cleanup_identity_missing"


def workflow_parser(kind: str) -> argparse.ArgumentParser:
    """Build a workflow parser from the existing command catalogue.

    Catalogue ``repeatable_options`` collect every occurrence in a list, and
    ``option_aliases`` add accepted names that set the same value as the option.

    :param kind: Registered workflow report kind.
    :returns: Parser with catalogue-owned options and shared output/target handling.
    :raises KeyError: If the requested workflow is absent from the catalogue.
    """  # noqa: DOC502 - Required catalogue entries are accessed by key.
    entry = COMMANDS[COMMAND_BY_KIND[kind]]
    repeatable = entry.get("repeatable_options", ())
    aliases = entry.get("option_aliases", {})
    result = parser(entry["purpose"], kind=kind)
    result.set_defaults(kind=kind)
    if "--spec" in entry["options"]:
        result.epilog = (
            result.epilog or ""
        ) + f" Toolbox input schema: {SCHEMA_DIRECTORY / TOOLBOX_SCHEMA}"
    result.add_argument("action", nargs="?", choices=tuple(entry["subcommands"]))
    for option, help_text in entry["options"].items():
        names = (option, *aliases.get(option, ()))
        if option == "--apply":
            result.add_argument(*names, help=help_text, action="store_true")
        elif option in repeatable:
            result.add_argument(*names, help=help_text, action="append", default=[])
        elif option == "--timeout":
            result.add_argument(
                *names, help=help_text, type=int, default=DEFAULT_OPERATION_TIMEOUT
            )
        else:
            result.add_argument(*names, help=help_text, action=SingleValue)
    return result


@dataclass
class WorkflowAction(SkillAction):
    """Retain explicit workflow inputs and the planning state they produce.

    :param args: Command arguments parsed by the shared catalogue-owned parser.
    :param naming_base: Optional consumer naming context supplied by a parent workflow.
    :param spec: Selected toolbox specification, absent for direct push/pull operations.
    :param resolved_base: Immutable build base, absent when no build has been planned.
    :param resolved_source: Immutable direct push source, absent for other operations.
    :param digest: Prepared plan fingerprint, absent until planning succeeds.
    :param context: Typed state shared by the declared ordered callbacks.
    :ivar target: Runtime target assigned by successful preparation.
    :ivar runner: Workload inputs assigned for every operation except direct push.
    :ivar repository_identity: Consumer repository source used for name defaults.
    :ivar resolved_runner_name: Caller or repository-derived workload name.
    :ivar resolved_description: Caller or repository-derived provider description.
    :ivar build_candidate: Exact candidate selected before confirmation.

    .. attribute :: args
        :type: argparse.Namespace

        Command arguments parsed by the shared catalogue-owned parser.

    .. attribute :: target
        :type: Target

        Runtime target assigned by successful preparation.

    .. attribute :: naming_base
        :type: ResolvedName | None

        Consumer naming context supplied by a parent workflow.

    .. attribute :: runner
        :type: RunnerAction

        Workload inputs assigned for every operation except direct push.

    .. attribute :: spec
        :type: Optional[ToolboxSpec]

        Selected toolbox specification, absent for direct push/pull operations.

    .. attribute :: resolved_base
        :type: Optional[str]

        Immutable build base, absent when no build has been planned.

    .. attribute :: resolved_source
        :type: Optional[str]

        Immutable direct push source, absent for other operations.

    .. attribute :: digest
        :type: Optional[str]

        Prepared plan fingerprint, absent until planning succeeds.

    .. attribute :: build_candidate
        :type: BuildAction | None

        Exact candidate selected before confirmation, including verified reuse.

    .. attribute :: context
        :type: DeliveryState

        Typed state shared by the declared ordered callbacks.

    .. attribute :: runner_mode
        :type: str

        GitHub runner lifecycle mode (``persistent`` or ``ephemeral``).

    .. attribute :: arc
        :type: Optional[ArcAction]

        Prepared ARC inputs when ``runner_mode`` is ``ephemeral``.
    """

    args: argparse.Namespace
    target: Target = field(init=False)
    repository_identity: RepositoryIdentity = field(
        init=False, default=RepositoryIdentity(None, RepositorySource.UNKNOWN)
    )
    naming_base: ResolvedName | None = None
    resolved_runner_name: ResolvedName | None = field(init=False, default=None)
    resolved_description: ResolvedName | None = field(init=False, default=None)
    runner: RunnerAction = field(init=False)
    runner_mode: str = field(init=False, default=RUNNER_MODE_PERSISTENT)
    arc: Optional[ArcAction] = field(init=False, default=None)
    spec: Optional[ToolboxSpec] = None
    resolved_base: Optional[str] = None
    resolved_source: Optional[str] = None
    digest: Optional[str] = None
    build_candidate: BuildAction | None = field(init=False, default=None, repr=False)
    context: DeliveryState = field(default_factory=DeliveryState)

    @property
    def project_name(self) -> str | None:
        """Read the validated consumer override without replacing provider identity.

        :returns: Trimmed override, or absence when omitted.
        :raises ValueError: A present override is blank or not a string.
        """  # noqa: DOC502 - Shared input validation propagates ValueError.
        return validate_project_name(getattr(self.args, "project_name", None))

    @property
    def consumer_name(self) -> ResolvedName:
        """Resolve the consumer naming base shared by workload and support objects.

        :returns: Bound parent naming context, known base, or pending unknown intent.
        :raises ValueError: A present consumer override is invalid.
        """  # noqa: DOC502 - The shared resolver validates the optional override.
        selected = self.project_name
        return self.naming_base or resolve_name(
            None,
            self.repository_identity,
            argument="--project-name",
            project_name=selected,
            pending=True,
        )

    def _validate(self) -> None:
        """Reject invalid command modes and missing catalogue-owned arguments.

        :raises ValueError: If required inputs, timeout, or plan/apply flags conflict.
        """
        args = self.args
        validate_project_name(getattr(args, "project_name", None))
        if not args.action:
            raise ValueError("action_required")
        if args.apply and args.dry_run:
            raise ValueError("apply_and_dry_run_conflict")
        if args.confirm_plan and not args.apply:
            raise ValueError("confirm_plan_requires_apply")
        if args.timeout <= 0:
            raise ValueError("timeout_must_be_positive")
        missing = missing_required_options(COMMAND_BY_KIND[args.kind], args)
        if missing:
            raise ValueError("missing_options:" + ",".join(missing))

    def _workload(self) -> None:
        """Select workload identity only for operations that create or read workloads.

        :raises ValueError: If the workload or provider registration inputs are missing.
        """
        args = self.args
        ownership_id = None
        if args.kind == "harbor_push":
            return
        namespace = getattr(args, "namespace", None) or (
            self.spec.namespace if self.spec else ""
        )
        name = getattr(args, "name", None) or (self.spec.app if self.spec else "")
        if args.kind == "create_selfhosted_runner":
            self.repository_identity = resolve_repository(
                self.target.github.repository if self.target.github else None
            )
            self.resolved_runner_name = kubernetes_runner_name(
                resolve_name(
                    getattr(args, "name", None),
                    self.repository_identity,
                    argument="--name",
                    project_name=self.project_name,
                )
            )
            if not self.consumer_name.value and not getattr(args, "namespace", None):
                raise ValueError("repository_identity_required: provide --namespace")
            ownership_id = plan_digest(
                {
                    "host": self.target.github.host if self.target.github else None,
                    "repository": self.repository_identity.reference,
                    "name": self.resolved_runner_name.value,
                }
            )[:RUN_ID_LIMIT]
            namespace = RunScope.new(
                namespace=getattr(args, "namespace", None),
                namespace_prefix=self.consumer_name.value or None,
                run_id=ownership_id,
            ).namespace
            name = self.resolved_runner_name.value
        if not namespace or not name:
            raise ValueError("namespace_and_name_required")
        source_root = getattr(args, "runner_root", None) or ""
        labels = (
            runner_tags(
                tuple(getattr(args, "label", [])),
                self.repository_identity,
                project_name=self.project_name,
            )
            if args.kind == "create_selfhosted_runner"
            else tuple(getattr(args, "label", []))
        )
        if (
            args.kind == "create_selfhosted_runner"
            and args.action != "delete"
            and (not source_root or not labels)
        ):
            raise ValueError("runner_root_and_labels_required")
        self.runner = RunnerAction(
            namespace,
            name,
            source_root,
            labels,
            args.timeout,
            ownership_id=ownership_id,
        )
        if args.kind == "create_selfhosted_runner":
            self.runner_mode = parse_runner_mode(getattr(args, "runner_mode", None))
            arc_flag_values = (
                getattr(args, "arc_controller_namespace", None),
                getattr(args, "arc_controller_release", None),
                getattr(args, "chart_version", None),
                getattr(args, "min_runners", None),
                getattr(args, "max_runners", None),
            )
            if self.runner_mode == RUNNER_MODE_PERSISTENT and any(
                val is not None for val in arc_flag_values
            ):
                raise ValueError(ARC_OPTIONS_REQUIRE_EPHEMERAL)
            if self.runner_mode == RUNNER_MODE_EPHEMERAL:
                if getattr(args, "label", None):
                    raise ValueError(ARC_REJECTS_RUNNER_LABELS)
                min_runners, max_runners = parse_arc_capacity(
                    getattr(args, "min_runners", None),
                    getattr(args, "max_runners", None),
                )
                chart_version = parse_arc_chart_version(
                    getattr(args, "chart_version", None)
                )
                raw_ctrl_ns = getattr(args, "arc_controller_namespace", None)
                ctrl_ns_explicit = raw_ctrl_ns is not None
                ctrl_ns = (
                    validate_namespace(raw_ctrl_ns) if ctrl_ns_explicit else namespace
                )
                ctrl_rel = parse_arc_controller_release(
                    getattr(args, "arc_controller_release", None)
                )
                arc_token_file = (
                    self.target.github.arc_token_file if self.target.github else None
                )
                if args.action != "delete" and arc_token_file is None:
                    raise ValueError(ARC_TOKEN_FILE_REQUIRED)
                self.arc = ArcAction(
                    namespace=namespace,
                    scale_set_name=name,
                    source_root=source_root,
                    timeout=args.timeout,
                    ownership_id=ownership_id or name,
                    controller_namespace=ctrl_ns,
                    controller_namespace_explicit=ctrl_ns_explicit,
                    controller_release=ctrl_rel,
                    requested_chart_version=chart_version,
                    min_runners=min_runners,
                    max_runners=max_runners,
                    token_file=arc_token_file,
                )
            source = (
                ScopeSource.EXPLICIT
                if getattr(args, "namespace", None)
                else ScopeSource.OPERATION_CREATED
            )
            initial = ScopeObservation(ScopePurpose.RUNNER, namespace, source)
            self.context.runner_scopes[scope_key(initial.purpose, namespace)] = initial
            if self.spec is not None and self.spec.namespace != namespace:
                build = ScopeObservation(
                    ScopePurpose.BUILD, self.spec.namespace, ScopeSource.TOOLBOX_DEFAULT
                )
                self.context.runner_scopes[
                    scope_key(build.purpose, build.namespace)
                ] = build

    def prepare(self) -> None:
        """Validate inputs and bind the shared runtime target before composition.

        :raises ValueError: If command modes or required operation inputs are invalid.
        :raises TargetError: If target or credential source binding is invalid.
        :raises SpecificationError: If the selected toolbox specification is invalid.
        :raises OSError: If a configured specification or credential cannot be read.
        """  # noqa: DOC503 - Specification and credential binding propagate failures.
        self._validate()
        args = self.args
        self.context.args = args
        selected_spec = getattr(args, "spec", None)
        if selected_spec:
            self.spec = ToolboxSpec.from_path(Path(selected_spec).expanduser())
        if args.action in ("create", "update") and self.spec is None:
            raise ValueError("spec_required")
        surfaces = tuple(COMMANDS[COMMAND_BY_KIND[args.kind]]["requires"])
        if args.kind == "create_selfhosted_runner" and args.action == "delete":
            surfaces = (GITHUB_AUTHORITY, KUBERNETES_AUTHORITY)
        self.target = resolve_target(
            args.target, args.binding, dry_run=args.dry_run, required_surfaces=surfaces
        )
        if not args.dry_run:
            self.target = bind_sources(self.target, revision=args.revision)
        self._workload()
        if self.spec is not None and "@sha256:" in self.spec.base_image:
            self.resolved_base = self.spec.base_image

    def prepare_build_candidate(self, state: DeliveryState) -> BuildAction | None:
        """Bind a new or verified existing candidate before plan confirmation.

        :param state: Authenticated native services shared by the parent workflow.
        :returns: Exact build action, or absence for operations without a build.
        :raises ValueError: A build specification has no resolved immutable base.
        :raises KubernetesError: Native BuildConfig ownership or reads fail.
        :raises ToolboxError: The selected BuildConfig belongs to another owner.
        :raises APIError: Independent candidate digest read-back fails.
        """  # noqa: DOC503 - Shared native and registry readers propagate failures.
        spec = self.spec
        if spec is None or self.args.action not in ("create", "update"):
            return None
        if self.resolved_base is None:
            raise ValueError("build_plan_missing")
        harbor = state.harbor
        prefix = f"{harbor.target.host}/{harbor.target.project}/{spec.image_repository}"
        preferred = BuildAction(
            spec,
            self.resolved_base,
            prefix,
            build_candidate_reference(
                spec.fingerprint, name_prefix=self.consumer_name.value or None
            ),
            harbor.dockerconfig,
            partial(harbor.digest, spec.image_repository),
        )
        self.build_candidate, _ = resolve_build_candidate(
            preferred, state.kubernetes, preserve_existing=True
        )
        return self.build_candidate

    def fingerprint(self) -> str:
        """Bind operation inputs to selected endpoints and resolved image identities.

        :returns: Canonical nonsecret plan fingerprint using the established document shape.
        :raises AttributeError: If preparation did not assign the runtime target.
        :raises TypeError: If an operation input cannot be encoded as JSON.
        """  # noqa: DOC502 - State access and plan serialization can fail.
        github = asdict(self.target.github) if self.target.github else None
        if github:
            for key in ("token_file", "arc_token_file"):
                if github.get(key) is not None:
                    github[key] = str(github[key])
        document: MutableMapping[str, JSONValue] = {
            "project_name": self.project_name,
            "consumer_name": self.consumer_name.value or None,
            "identity": {
                "repository": self.repository_identity.reference,
                "source": self.repository_identity.source,
                "name": self.resolved_runner_name.value
                if self.resolved_runner_name
                else None,
                "name_source": self.resolved_runner_name.source
                if self.resolved_runner_name
                else None,
            },
            "scopes": [
                {
                    "namespace": scope.namespace,
                    "uid": scope.uid,
                    "ownership": scope.ownership,
                    "source": scope.source,
                }
                for scope in self.context.runner_scopes.values()
            ],
            "kind": self.args.kind,
            "operation": self.args.action,
            "skill": copy_json(self.target.skill),
            "tested_revision": self.target.tested_revision,
            "target_file": str(self.target.source_file),
            "target_source": self.target.source_kind,
            GITHUB_AUTHORITY: github,
            KUBERNETES_AUTHORITY: {
                "context": self.target.kubernetes.context,
                "server": self.target.kubernetes.server,
            }
            if self.target.kubernetes
            else None,
            HARBOR_AUTHORITY: {
                "url": self.target.harbor.url,
                "project": self.target.harbor.project,
            }
            if self.target.harbor
            else None,
            "registry_inputs": {
                key: getattr(self.args, key, None)
                for key in ("source_image", "repository", "tag", "image")
            },
            "specification": self.spec.fingerprint if self.spec else None,
            "build_candidate": (
                self.build_candidate.image if self.build_candidate is not None else None
            ),
            "base_image": self.resolved_base,
            "source_image": self.resolved_source,
            "runner": asdict(self.runner) if self.args.kind != "harbor_push" else None,
        }
        if self.arc is not None:
            controller = self.context.arc_controller
            document["runner_mode"] = self.runner_mode
            document["arc"] = {
                "controller_namespace": self.arc.controller_namespace,
                "controller_release": self.arc.controller_release,
                "chart_version": (
                    controller.chart_version
                    if controller is not None
                    else self.arc.requested_chart_version
                ),
                "controller_ownership": (
                    ArcControllerOwnership.BORROWED.value
                    if controller is not None and controller.borrowed
                    else ArcControllerOwnership.OWNED.value
                    if controller is not None and controller.owned
                    else ArcControllerOwnership.PLANNED_OWNED.value
                ),
                "min_runners": self.arc.min_runners,
                "max_runners": self.arc.max_runners,
                "token_file": (
                    str(self.arc.token_file)
                    if self.arc.token_file is not None
                    else None
                ),
            }
        return plan_digest(document)

    @property
    def repository(self) -> str:
        """Select the exact project-relative registry repository for this operation.

        :returns: Specification repository, explicit repository, or pinned pull-image repository.
        :raises ValueError: If the image is outside the configured Harbor target.
        """
        if self.spec is not None:
            return self.spec.image_repository
        selected = getattr(self.args, "repository", None) or ""
        if selected:
            return selected
        image = getattr(self.args, "image", None) or ""
        if self.target.harbor is None:
            raise ValueError("harbor_target_missing")
        prefix = f"{self.target.harbor.host}/{self.target.harbor.project}/"
        if not image.startswith(prefix) or "@sha256:" not in image:
            raise ValueError("harbor_image_target_mismatch")
        return image[len(prefix) :].rsplit("@", 1)[0]

    def _records(self) -> Sequence[JSONObject]:
        """Select JSON evidence from the generic callback result history.

        :returns: Provider records carrying ``verified``, each identified by its
            producing callback; unrelated framework values remain in shared state.
        :raises TypeError: If a report-bound result contains values outside the
            finite JSON data model.
        :raises RecursionError: If report-bound evidence contains a container
            cycle or exceeds the JSON validator's nesting depth.
        """  # noqa: DOC503 - Recursive JSON validation propagates excessive nesting.
        records: MutableSequence[JSONObject] = []
        for callback, value in self.context.results.items():
            if "verified" not in value:
                continue
            if not is_json_value(value):
                raise TypeError("workflow_record_requires_json")
            child = callback.child if isinstance(callback, DeferredCallback) else None
            name = (
                type(child).__name__ if child is not None else type(callback).__name__
            )
            records.append({"callback": name, **json_object(value)})
        if self.context.runner_scopes:
            records.append(
                scope_record(
                    self.repository_identity,
                    self.resolved_runner_name,
                    self.resolved_description,
                    tuple(self.context.runner_scopes.values()),
                )
            )
        return records

    def _execute(
        self,
        factory: Callable[[], WorkflowExecutor[DeliveryState]],
        output: MutableMapping[str, JSONValue],
    ) -> None:
        """Prepare and run the workflow selected by the caller's known mode.

        :param factory: Constructs the already ordered callback collection after preparation.
        :param output: Report whose status and target identity this method updates.
        :raises ValueError: If inputs or operation-specific verification are invalid.
        :raises OSError: If configured files or native commands cannot be accessed.
        :raises APIError: If registry or GitHub operations fail.
        :raises KubernetesError: If Kubernetes operations or cleanup fail.
        :raises ToolboxError: If toolbox validation, build, or read-back fails.
        """  # noqa: DOC502 - Preparation and workflow callbacks propagate failures.
        self.prepare()
        output["target"] = str(self.target.source_file)
        if self.target.skill is not None:
            output["skill"] = copy_json(self.target.skill)
            output["tested_revision"] = self.target.tested_revision
        if self.args.dry_run:
            self.digest = self.fingerprint()
            output["status"] = DRY_RUN
            return
        executor = factory()
        executor.run()
        output["status"] = PASS if self.args.apply else PLANNED

    def execute(self, factory: Callable[[], WorkflowExecutor[DeliveryState]]) -> int:
        """Run the declared workflow and emit its existing versioned report envelope.

        :param factory: Thin adapter constructing ordered callbacks after preparation.
        :returns: Canonical report exit code after output and requested receipt writing.
        :raises OSError: If final report output or receipt writing fails.
        :raises ValueError: If the final report cannot be rendered or serialized.
        :raises TypeError: If report-bound callback evidence is not finite JSON.
        :raises RecursionError: If report-bound evidence contains cyclic or
            excessively nested containers.
        """  # noqa: DOC502 - Final report and receipt writing can fail.
        args = self.args
        if args.describe:
            return emit_result(describe(COMMAND_BY_KIND[args.kind]), args)
        output = report(args.kind, "", {}, [], [])
        errors: MutableSequence[JSONObject] = []
        if args.log_level == "debug" and args.log_file:
            output["trace_artifact"] = str(args.log_file)
        try:
            self._execute(factory, output)
        except (
            ValueError,
            OSError,
            APIError,
            KubernetesError,
            HelmError,
            ToolboxError,
        ) as exc:
            output["status"] = BLOCKED
            errors.append({"source": args.kind, "reason": str(exc)})
        records = self._records()
        filters: dict[str, JSONValue] = {}
        if self.arc is not None:
            ctrl = self.context.arc_controller
            filters = {
                "runner_mode": self.runner_mode,
                "controller_namespace": self.arc.controller_namespace,
                "controller_release": self.arc.controller_release,
                "chart_version": (
                    ctrl.chart_version
                    if ctrl is not None
                    else self.arc.requested_chart_version
                ),
                "min_runners": self.arc.min_runners,
                "max_runners": self.arc.max_runners,
            }
        output.update(
            access=self.context.access_evidence,
            filters=filters,
            records=records,
            errors=errors,
            operation=getattr(args, "action", None),
            plan_digest=self.digest,
        )
        output["summary"] = {"record_count": len(records), "error_count": len(errors)}
        target = getattr(self, "target", None)
        routing = target.routing if target is not None else None
        if routing is not None:
            output[ROUTING_RESULT_KEY] = routing.as_dict()
            output["schema_version"] = ROUTED_RESULT_SCHEMA_VERSION
        if output["status"] in (PASS, PLANNED) or self.context.results:
            output["cleanup"] = {
                "status": BLOCKED if self.context.cleanup_failures else PASS,
                "failures": copy_json(self.context.cleanup_failures),
            }
        return emit_result(output, args)


class ConfirmWorkflow(HarborCallback[WorkflowAction]):
    """Resolve live plan inputs before any composed mutation callback starts."""

    @property
    def plugin_type(self) -> SkillPluginType:
        """Select registry configuration only when the plan reads image identity.

        :returns: Harbor for registry reads, otherwise the local planning identity.
        """
        if self.action.spec is not None or bool(
            getattr(self.action.args, "source_image", "")
        ):
            return SkillPluginType.HARBOR
        return SkillPluginType.LOCAL

    def read_config(self) -> JSONObject:
        """Reuse registry configuration when the plan needs a live image read.

        :returns: Empty evidence after retaining any required registry configuration.
        :raises TargetError: Required registry configuration is unavailable.
        """  # noqa: DOC502 - The Harbor callback owns configuration validation.
        if self.plugin_type == SkillPluginType.HARBOR:
            return super().read_config()
        return {}

    def is_configured(self) -> bool:
        """Check only the provider used by this plan's selected operation.

        :returns: Whether the plan has all configuration needed for its reads.
        """
        return self.plugin_type == SkillPluginType.LOCAL or super().is_configured()

    def run(self) -> JSONObject:
        """Resolve immutable image inputs and validate any requested plan confirmation.

        :returns: Exact plan fingerprint and resolved source image when applicable.
        :raises ValueError: If confirmation differs or a pull image is not immutable.
        :raises APIError: If native registry image identity cannot be read.
        """  # noqa: DOC503 - Image validation and native registry reads can fail.
        workflow = self.action
        if workflow.spec is not None and workflow.resolved_base is None:
            digest = self.state.harbor.inspect(workflow.spec.base_image)
            workflow.resolved_base = image_at_digest(workflow.spec.base_image, digest)
        source = getattr(workflow.args, "source_image", None)
        if source:
            digest = self.state.harbor.inspect(source)
            workflow.resolved_source = image_at_digest(source, digest)
            self.state.source_image = workflow.resolved_source
        image = getattr(workflow.args, "image", None)
        if image:
            self.state.published_image = published_image(image)
        workflow.prepare_build_candidate(self.state)
        workflow.digest = workflow.fingerprint()
        if workflow.args.apply and workflow.args.confirm_plan != workflow.digest:
            raise ValueError("confirm_plan_mismatch_rerun_plan")
        result: MutableMapping[str, JSONValue] = {"plan_digest": workflow.digest}
        if workflow.resolved_source is not None:
            result["image"] = workflow.resolved_source
        return result


class EnsureNamespace(K8SCallback[WorkflowAction]):
    """Create absent selected namespaces while preserving existing namespaces."""

    def __init__(self, action: WorkflowAction):
        """Retain the required workflow and own created namespace tracking.

        :param action: Prepared workload and optional build namespace selection.
        """
        super().__init__(action)
        self._created: MutableSequence[ResourceSet] = []

    def cleanup(self) -> JSONObject:
        """Remove newly created runner-only namespaces after dependent failure cleanup.

        :returns: Empty evidence after owned namespace cleanup verification.
        :raises KubernetesError: If a newly created namespace cannot be removed safely.
        """  # noqa: DOC502 - ResourceSet applies and verifies namespace lifecycle.
        build_namespace = self.action.spec.namespace if self.action.spec else None
        for resources in reversed(self._created):
            names = {name for _, name in resources.created}
            if not names.isdisjoint(self.state.arc_retained_namespaces):
                continue
            if self.state.failed and build_namespace not in names:
                if self.action.runner_mode == RUNNER_MODE_EPHEMERAL and any(
                    arc_namespace_in_use(self.kubernetes, name) for name in names
                ):
                    continue
                expected_uids = {
                    (str(item["kind"]), str(item["name"])): str(item["uid"])
                    for item in resources.evidence
                    if item.get("uid")
                }
                if self.state.runner_scopes and any(
                    identity not in expected_uids for identity in resources.created
                ):
                    raise KubernetesError(CLEANUP_IDENTITY_MISSING)
                resources.cleanup_created(
                    expected_uids=expected_uids if self.state.runner_scopes else None
                )
                for name in names:
                    for purpose in (ScopePurpose.RUNNER, ScopePurpose.BUILD):
                        key = scope_key(purpose, name)
                        previous = self.state.runner_scopes.get(key)
                        if previous is not None:
                            self.state.runner_scopes[key] = previous.removed()
        return {}

    def run(self) -> JSONObject:
        """Read before creation and retain each selected namespace identity.

        :returns: Verified namespace records with created/no-op status and native UID.
        :raises KubernetesError: If creation or independent namespace read-back fails.
        """  # noqa: DOC502 - ResourceSet applies and verifies namespace lifecycle.
        workflow = self.action
        names = {workflow.runner.namespace}
        if workflow.spec is not None:
            names.add(workflow.spec.namespace)
        records = []
        for name in sorted(names):
            observed = self.state.kubernetes.read("namespace", name, "")
            if observed is None:
                resources = ResourceSet(
                    self.state.kubernetes, "", workflow.runner.operation
                )
                self._created.append(resources)
                records.append(
                    resources.apply(
                        {
                            "apiVersion": "v1",
                            "kind": "Namespace",
                            "metadata": {"name": name},
                        }
                    )
                )
            else:
                records.append(
                    {
                        "name": name,
                        "uid": json_object(observed["metadata"])["uid"],
                        "action": NO_OP,
                    }
                )
        for scope in tuple(self.state.runner_scopes.values()):
            if scope.namespace in names:
                observe_namespace(
                    self.state,
                    self.state.kubernetes,
                    namespace=scope.namespace,
                    purpose=scope.purpose,
                    source=scope.source,
                    operation=workflow.runner.operation,
                    required=True,
                )
        return {"verified": True, "namespaces": records}


class RegistryToolboxCallback(
    K8SCallback[WorkflowAction], HarborCallback[WorkflowAction]
):
    """Compose the existing Kubernetes and Harbor configuration owners."""

    def read_config(self) -> JSONObject:
        """Reuse caller-bound services when no authentication callbacks precede this one.

        :returns: Empty setup evidence after both provider owners retain their inputs.
        :raises TargetError: Kubernetes or Harbor configuration is unavailable.
        """  # noqa: DOC502 - Each provider callback validates its own configuration.
        K8SCallback.read_config(self)
        HarborCallback.read_config(self)
        return {}

    def is_configured(self) -> bool:
        """Require both provider configurations before the workflow can execute.

        :returns: Whether the existing Kubernetes and Harbor owners are configured.
        """
        return K8SCallback.is_configured(self) and HarborCallback.is_configured(self)


class HarborBuild(RegistryToolboxCallback):
    """Construct the generic build action from preceding plan and registry state."""

    def __init__(self, workflow: WorkflowAction):
        """Retain required workflow inputs and initialize child resource ownership.

        :param workflow: Prepared inputs whose authentication and plan callbacks precede this one.
        """
        super().__init__(workflow)
        self._builder: Optional[BuildToolbox] = None
        self._candidate_snapshot: Optional[TagSnapshot] = None

    def collect(self) -> JSONObject:
        """Construct one concrete build action after its required producers finish.

        :returns: Empty evidence after generic build input validation.
        :raises ValueError: If the confirmed build specification or base is missing.
        :raises ToolboxError: If generic immutable-image or credential inputs are invalid.
        :raises APIError: If the prior candidate tag cannot be read for recovery.
        """  # noqa: DOC503 - Build and registry helpers propagate lifecycle failures.
        workflow, harbor = self.action, self.state.harbor
        spec = workflow.spec
        if spec is None or workflow.resolved_base is None:
            raise ValueError("build_plan_missing")
        build = workflow.build_candidate or workflow.prepare_build_candidate(self.state)
        if build is None:
            raise ValueError("build_plan_missing")
        reference = build.candidate_reference
        builder = BuildToolbox(build)
        builder.bind(self.state)
        self._builder = builder
        builder.collect()
        self._candidate_snapshot = TagSnapshot.capture(
            harbor, spec.image_repository, reference
        )
        return {}

    def run(self) -> JSONObject:
        """Run the constructed generic build and retain its typed state output.

        :returns: Safe candidate identity and independent build/registry evidence.
        :raises ValueError: If lifecycle collection did not construct the build action.
        :raises ToolboxError: If build execution or exact output verification fails.
        :raises KubernetesError: If native operations or read-back fail.
        :raises APIError: If independent registry read-back fails.
        :raises OSError: If temporary build inputs cannot be prepared.
        """  # noqa: DOC503 - Build and registry helpers propagate lifecycle failures.
        if self._builder is None:
            raise ValueError("build_collection_required")
        return self._builder.run()

    def cleanup(self) -> JSONObject:
        """Clean child resources and restore the captured candidate after failure.

        :returns: Empty report evidence after owned cleanup and recovery verification.
        :raises KubernetesError: If build resource cleanup fails.
        :raises APIError: If prior candidate state cannot be restored and read back.
        """  # noqa: DOC502 - Build cleanup and registry restoration can fail.
        try:
            if self._builder is not None:
                self._builder.cleanup()
        finally:
            if self.state.failed and self._candidate_snapshot is not None:
                self._candidate_snapshot.restore()
        return {}


class DeleteToolbox(RegistryToolboxCallback):
    """Delete explicitly selected owned build configuration and registry tags."""

    def run(self) -> JSONObject:
        """Delete named build and image outputs with independent absence proof.

        :returns: Applied/no-op deletion evidence for the selected toolbox.
        :raises ValueError: If no toolbox specification was selected.
        :raises APIError: If tag deletion or independent absence read-back fails.
        :raises KubernetesError: If owned BuildConfig deletion or read-back fails.
        """  # noqa: DOC503 - Registry and Kubernetes deletion helpers can fail.
        spec = self.action.spec
        if spec is None:
            raise ValueError("toolbox_spec_missing")
        resources = ResourceSet(self.state.kubernetes, spec.namespace, MANAGED_VALUE)
        current = self.state.kubernetes.read("BuildConfig", spec.app, spec.namespace)
        references = {
            spec.image_tag,
            build_candidate_reference(spec.fingerprint),
            build_candidate_reference(
                spec.fingerprint, name_prefix=self.action.consumer_name.value or None
            ),
        }
        if current is not None and resources.owns(current):
            annotations = build_annotations(current)
            image = annotations.get(IMAGE_ANNOTATION)
            prefix = (
                f"{self.state.harbor.target.host}/{self.state.harbor.target.project}/"
                f"{spec.image_repository}:"
            )
            if image and image.startswith(prefix):
                reference = image[len(prefix) :]
                digest = annotations.get(DIGEST_ANNOTATION)
                if (
                    reference
                    and digest is not None
                    and self.state.harbor.digest(spec.image_repository, reference)
                    == digest
                ):
                    references.add(reference)
        changed = resources.delete("BuildConfig", spec.app)
        for reference in sorted(references):
            changed = (
                self.state.harbor.delete_tag(spec.image_repository, reference)
                or changed
            )
        return {
            "action": APPLIED if changed else NO_OP,
            "verified": True,
            "namespace": spec.namespace,
            "name": spec.app,
        }
