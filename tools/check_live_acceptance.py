#!/usr/bin/env python3
"""Verify that committed live-access receipts actually accept this revision.

Mocked CI proves code behavior. It cannot prove access, because the fake `gh`,
`glab` and `kubectl` answer whatever the fixtures say. So acceptance consumes
the receipt a real host produced and refuses it when it is missing, stale, from
a different authenticated setup, or produced by different code.

The candidate check compares the recorded functional checksum with ``bin/``,
``lib/``, and ``schemas/`` using the installed skill's shared implementation.
The receipt directories and the freshness window are declared once in the
tracked ``inventory/ci/live-acceptance.json`` policy; nothing here hardcodes them.
The whole-package checksum remains evidence of the original installed package;
documentation-only changes may alter that checksum without changing runtime
behavior. The receipt keeps its original source revision and package identity.

The initial access receipts hold the selected targets and API-read identities.
Later operation receipts are compared with that setup; no checked-in environment
or identity values are a second authority.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import runpy
import subprocess
import sys
import tarfile
import weakref
from collections.abc import Callable, Mapping, MutableMapping, MutableSequence, Sequence
from datetime import UTC, datetime
from functools import lru_cache
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Final, Optional, TypedDict
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

SKILL_ROOT: Final = Path(__file__).resolve().parents[1] / "ci-skills"
runpy.run_path(str(SKILL_ROOT / "bin" / "_bootstrap.py"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.python.core import schema as schema_module
from lib.python.core.catalog import ROUTED_RESULT_SCHEMA_VERSION
from lib.python.core.catalog import SCHEMA_VERSION as RESULT_SCHEMA_VERSION
from lib.python.core.cli_api import response_decoder
from lib.python.core.endpoints import GITLAB_AUTHORITY, KUBERNETES_AUTHORITY
from lib.python.core.git.mirroring import MirrorField
from lib.python.core.git.remote import GIT_EXECUTABLE
from lib.python.core.gitlab.branch_protection_options import (
    BRANCH_PROTECTION_MUTATING_OPERATIONS,
    BRANCH_PROTECTION_READ_OPERATIONS,
)
from lib.python.core.gitlab.cluster_agent.evidence import (
    AGENT_KIND,
    AGENT_OPERATION_KEYS,
    agent_operation_key,
    check_agent_receipt,
    check_agent_series,
)
from lib.python.core.gitlab.combo_options import (
    GITLAB_COMBO_MUTATING_OPERATIONS,
    GITLAB_COMBO_READ_OPERATIONS,
    GITLAB_COMBO_RESULT_SCHEMA,
    KIND_GITLAB_JOB,
    KIND_GITLAB_MERGE_REQUEST,
    KIND_GITLAB_PIPELINE,
    OP_AUDIT,
    OP_TRACE,
    OP_TRIAGE,
    is_gitlab_combo_operation,
)
from lib.python.core.gitlab.gitlab_actions import (
    RUNNER_CONTROLS,
    runner_control_plan_digest,
)
from lib.python.core.gitlab.mirror.constants import KIND as MIRROR_KIND
from lib.python.core.gitlab.mirror.constants import OPERATION as MIRROR_OPERATION
from lib.python.core.gitlab.mirror.constants import Field as MirrorReceiptField
from lib.python.core.gitlab.mirror.constants import Outcome as MirrorOutcome
from lib.python.core.gitlab.mirror.evidence import (
    check_mirror_pair,
    check_mirror_receipt,
)
from lib.python.core.gitlab.resource_read_options import (
    GITLAB_RESOURCE_READ_KINDS,
    GITLAB_RESOURCE_READ_OPERATIONS,
    GITLAB_RESOURCE_READ_RESULT_SCHEMA,
    is_resource_read_operation,
)
from lib.python.core.gitlab.variable_options import (
    VARIABLE_KIND,
    VARIABLE_MUTATING_OPERATIONS,
    VARIABLE_READ_OPERATIONS,
    VARIABLE_RESULT_SCHEMA,
    VariableOperation,
)
from lib.python.core.harbor.registry_mirror import is_registry_digest
from lib.python.core.json_types import (
    JSONObject,
    JSONValue,
    json_integer,
    json_string,
    json_strings,
)
from lib.python.core.kubernetes.artifact_storage_runtime import normalized_digest
from lib.python.core.kubernetes.kubernetes import KubernetesError
from lib.python.core.kubernetes.podman_evidence import (
    MARKER_PREFIX,
    parse_probe_markers,
)
from lib.python.core.logging import add_log_arguments, log_event
from lib.python.core.provenance import (
    DIGEST_VALUE_KEY,
    EXCLUDED_DIRECTORIES,
    EXCLUDED_NAMES,
    EXCLUDED_SUFFIXES,
    FUNCTIONAL_DIGEST_KEY,
    FUNCTIONAL_EXCLUDED_SUFFIXES,
    _digest_entries,
    _file_entries,
)
from lib.python.core.report import plan_digest
from lib.python.core.runner_scope import (
    SCOPE_CALLBACK,
    ScopeOwnership,
    ScopePurpose,
    ScopeState,
)
from lib.python.core.schema import SpecificationError, specification_validator
from lib.python.sys.status import (
    APPLIED,
    BLOCKED,
    DRY_RUN,
    NO_OP,
    PARTIAL,
    PASS,
    exit_code,
)
from skillkit.mirror_qualification import (
    DESTINATION_FIELD,
    DESTINATION_HTTP_STATUS_FIELD,
    DESTINATION_ID_HTTP_STATUS_FIELD,
    MIRROR_ABSENT_FIELD,
    MIRROR_HTTP_STATUS_FIELD,
    MIRROR_ID_FIELD,
    MUTATED_FIELD,
    REPEAT_FIELD,
    SOURCE_FIELD,
)
from skillkit.smoke_cleanup import (
    AFTER_FIELD,
    BEFORE_FIELD,
    CAPTURED_AT_FIELD,
    DELETE_FIELD,
    EXECUTION_HOST_FIELD,
    KIND_FIELD,
    MIRROR_CLEANUP_KIND,
    REVISION_FIELD,
    RUNNER_CLEANUP_KIND,
    SKILL_DIGEST_FIELD,
    SKILL_FIELD,
    SMOKE_CLEANUP_FIELD,
    STATUS_FIELD,
    TESTED_REVISION_FIELD,
)

type OperationKey = tuple[str, Optional[str], Optional[str]]
type ReceiptPairKey = tuple[str, str, str, str, str, int, str]


class AcceptanceResult(TypedDict, total=False):
    """Acceptance envelope retaining only accepted names and classified failures.

    :param schema_version: Stable live-acceptance evidence version.
    :param kind: Existing live_acceptance report identifier.
    :param status: PASS when every required receipt passes, otherwise BLOCKED.
    :param skill_digest: Measured whole-package digest of the candidate.
    :param functional_digest: Candidate runtime and schema digest used for acceptance.
    :param mode: Aggregate or targeted coverage selected for this result.
    :param tested_revision: Single installed skill revision shared by the receipts.
    :param accepted: Sorted names of accepted setup and operation receipts.
    :param problems: Sorted classified acceptance failures, or a loading diagnostic.
    :param policy: Declared policy values, present only in a dry run.
    :param receipts: Sorted receipt names that would be evaluated, dry run only.

    .. attribute :: schema_version
        :type: str

        Stable live-acceptance evidence version.

    .. attribute :: kind
        :type: str

        Existing live_acceptance report identifier.

    .. attribute :: status
        :type: str

        PASS when every required receipt passes, otherwise BLOCKED.

    .. attribute :: skill_digest
        :type: str

        Measured whole-package digest of the candidate.

    .. attribute :: functional_digest
        :type: str

        Candidate runtime and schema digest used for acceptance.

    .. attribute :: mode
        :type: str

        Aggregate or targeted coverage selected for this result.

    .. attribute :: tested_revision
        :type: Optional[str]

        Single installed skill revision shared by the receipts, or None if unavailable.

    .. attribute :: accepted
        :type: Sequence[str]

        Sorted names of accepted setup and operation receipts.

    .. attribute :: problems
        :type: Sequence[str]

        Sorted classified acceptance failures, or a loading diagnostic.

    .. attribute :: policy
        :type: AcceptancePolicy

        Declared policy values, present only in a dry run.

    .. attribute :: receipts
        :type: Sequence[str]

        Sorted receipt names that would be evaluated, dry run only.
    """

    schema_version: str
    kind: str
    status: str
    skill_digest: str
    functional_digest: str
    mode: str
    tested_revision: Optional[str]
    accepted: Sequence[str]
    problems: Sequence[str]
    policy: AcceptancePolicy
    receipts: Sequence[str]


SCHEMA_VERSION: Final = "1.0"
# Receipt versions accepted: the producers' base version and the MINOR version
# that adds the optional GitLab `routing` object.
RECEIPT_SCHEMA_VERSIONS: Final = frozenset(
    {RESULT_SCHEMA_VERSION, ROUTED_RESULT_SCHEMA_VERSION}
)
RECEIPT_KIND: Final = "access_check"
GITLAB_ACCESS_KIND: Final = "gitlab_access"
REVISION_VALUE_FIELD: Final = "value"
GIT_SUBPROCESS_TIMEOUT_SECONDS: Final[int] = 30
GITLAB_RECEIPT_KINDS: Final = frozenset(
    {
        GITLAB_ACCESS_KIND,
        "gitlab_branch_protection",
        "gitlab_milestone",
        "gitlab_issue",
        "gitlab_wiki",
        "gitlab_runner",
        "gitlab_repository",
        "gitlab_merge_request",
        VARIABLE_KIND,
    }
)
# The acceptance window and receipt locations come from the tracked policy file.
POLICY_FILE: Final = Path("inventory") / "ci" / "live-acceptance.json"
POLICY_SCHEMA_FILE: Final = Path("schemas") / "live-acceptance-policy.schema.json"
REQUIRED_LIVE_CHECKS: Final = (
    "storage_report",
    "event_trace",
    "cilium_status",
    "ceph_cluster",
    "gitlab_job",
)
SETUP_RECEIPT_KINDS: Final = frozenset({RECEIPT_KIND, "gitlab_access"})
GATE_SURFACES: Final = (GITLAB_AUTHORITY, KUBERNETES_AUTHORITY)
REPEATABLE_GITLAB_OPERATIONS: Final = (
    ("gitlab_milestone", "create"),
    ("gitlab_milestone", "update"),
    ("gitlab_milestone", "adjust-time"),
    ("gitlab_issue", "open-bug"),
    ("gitlab_wiki", "create"),
    ("gitlab_wiki", "update"),
    ("gitlab_runner", "assign"),
    ("gitlab_runner", "tag"),
)
READ_ONLY_GITLAB_OPERATIONS: Final = (
    ("gitlab_runner", "get"),
    ("gitlab_runner", "list"),
)
RUNNER_DELETE_OPERATIONS: Final = (
    ("gitlab_runner", "delete", "APPLIED"),
    ("gitlab_runner", "delete", "NO_OP"),
)
REQUIRED_GITLAB_OPERATIONS: Final = frozenset(
    {
        ("gitlab_access", None, None),
        ("gitlab_runner", "create", "APPLIED"),
        *RUNNER_DELETE_OPERATIONS,
    }
    | {
        (kind, operation, action)
        for kind, operation in REPEATABLE_GITLAB_OPERATIONS
        for action in ("APPLIED", "NO_OP")
    }
    | {(kind, operation, None) for kind, operation in READ_ONLY_GITLAB_OPERATIONS}
)
IMAGE_BUILD_READINESS_KEY: Final[OperationKey] = (
    "image_build_readiness",
    "probe",
    None,
)
MIRROR_OPERATIONS: Final[frozenset[OperationKey]] = frozenset(
    (MIRROR_KIND, MIRROR_OPERATION, action)
    for action in (MirrorOutcome.APPLIED, MirrorOutcome.NO_OP)
)
REQUIRED_CAPABILITY_OPERATIONS: Final = frozenset(
    {
        IMAGE_BUILD_READINESS_KEY,
        *MIRROR_OPERATIONS,
        ("image_build_readiness", "chain", None),
        ("gitlab_repository", "commit", "APPLIED"),
        ("gitlab_merge_request", "create", "APPLIED"),
        ("gitlab_merge_request", "update", "APPLIED"),
    }
)
# Optional for historical aggregate policy, selectable as explicit coverage.
RUNNER_CONTROL_OPERATIONS: Final[frozenset[OperationKey]] = frozenset(
    ("gitlab_runner", operation, action)
    for operation in RUNNER_CONTROLS
    for action in (APPLIED, NO_OP)
)
BRANCH_PROTECTION_RECEIPT_OPERATIONS: Final[frozenset[OperationKey]] = frozenset(
    {
        ("gitlab_branch_protection", operation, None)
        for operation in BRANCH_PROTECTION_READ_OPERATIONS
    }
    | {
        ("gitlab_branch_protection", operation, action)
        for operation in BRANCH_PROTECTION_MUTATING_OPERATIONS
        for action in (APPLIED, NO_OP)
    }
)
VARIABLE_RECEIPT_OPERATIONS: Final[frozenset[OperationKey]] = frozenset(
    {(VARIABLE_KIND, operation, None) for operation in VARIABLE_READ_OPERATIONS}
    | {
        (VARIABLE_KIND, operation, action)
        for operation in VARIABLE_MUTATING_OPERATIONS
        for action in (APPLIED, NO_OP)
    }
)
RESOURCE_READ_RECEIPT_OPERATIONS: Final[frozenset[OperationKey]] = frozenset(
    (kind, operation, None)
    for kind in GITLAB_RESOURCE_READ_KINDS
    for operation in GITLAB_RESOURCE_READ_OPERATIONS
)
RESOURCE_READ_ID_FIELDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "gitlab_merge_request": "iid",
        "gitlab_issue": "iid",
        "gitlab_milestone": "id",
        "gitlab_wiki": "slug",
    }
)
COMBO_RECEIPT_OPERATIONS: Final[frozenset[OperationKey]] = frozenset(
    {(kind, operation, None) for kind, operation in GITLAB_COMBO_READ_OPERATIONS}
    | {
        (kind, operation, action)
        for kind, operation in GITLAB_COMBO_MUTATING_OPERATIONS
        for action in (APPLIED, NO_OP)
    }
)
SUPPORTED_GITLAB_OPERATIONS: Final = (
    REQUIRED_GITLAB_OPERATIONS
    | RUNNER_CONTROL_OPERATIONS
    | BRANCH_PROTECTION_RECEIPT_OPERATIONS
    | VARIABLE_RECEIPT_OPERATIONS
    | RESOURCE_READ_RECEIPT_OPERATIONS
    | COMBO_RECEIPT_OPERATIONS
)
SUPPORTED_REQUIRED_OPERATIONS: Final[frozenset[OperationKey]] = (
    SUPPORTED_GITLAB_OPERATIONS
    | REQUIRED_CAPABILITY_OPERATIONS
    | frozenset(AGENT_OPERATION_KEYS)
    | {(RECEIPT_KIND, None, None)}
)
IMAGE_BUILD_READINESS_SCHEMA: Final = "results/image-build-readiness.schema.json"
CAPABILITY_ENTRYPOINTS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "access_check": ("bin/access_check.py",),
        "ceph_cluster": ("bin/ceph_cluster.py",),
        "ceph_kernel": ("bin/ceph_kernel.py",),
        "ci_api": ("bin/ci-api",),
        "ci_binary_build": ("bin/ci-binary-build",),
        "cilium_node": ("bin/cilium_node.py",),
        "cilium_status": ("bin/cilium_status.py",),
        "create_selfhosted_runner": ("bin/create_selfhosted_runner.py",),
        "event_trace": ("bin/event_trace.py",),
        "gitlab_access": ("bin/gitlab_access.py",),
        "gitlab_agent": ("bin/gitlab_agent.py",),
        "gitlab_branch_protection": ("bin/gitlab_branch_protection.py",),
        "gitlab_issue": ("bin/gitlab_issue.py",),
        "gitlab_job": ("bin/gitlab_job.py",),
        "gitlab_merge_request": ("bin/gitlab_mr.py",),
        "gitlab_milestone": ("bin/gitlab_milestone.py",),
        "gitlab_mirror": ("bin/gitlab_mirror.py",),
        "gitlab_pipeline": ("bin/gitlab_pipeline.py",),
        "gitlab_repository": ("bin/gitlab_repository.py",),
        "gitlab_runner": ("bin/gitlab_runner.py",),
        "gitlab_runner_manager": ("bin/gitlab_runner_manager.py",),
        VARIABLE_KIND: ("bin/gitlab_variable.py",),
        "gitlab_wiki": ("bin/gitlab_wiki.py",),
        "harbor_pull": ("bin/harbor_pull.py",),
        "harbor_push": ("bin/harbor_push.py",),
        "image_build_readiness": ("bin/image_build_readiness.py",),
        "k8s_verify_mtu_consistency": ("bin/k8s_verify_mtu_consistency.py",),
        "nvidia_gpu_operator": ("bin/nvidia_gpu_operator.py",),
        "ocp_node_onboard": ("bin/ocp_node_onboard.py",),
        "olm_operator": ("bin/ocp_operator.py",),
        "reference_next": ("bin/reference.py",),
        "storage_report": ("bin/storage_report.py",),
        "tool_pod": ("bin/prepare_tool_pod.py",),
        "toolbox": ("bin/toolbox.py",),
    }
)
_SCRIPT_TO_CAPABILITY: Final[Mapping[str, str]] = MappingProxyType(
    {
        alias: capability
        for capability, scripts in CAPABILITY_ENTRYPOINTS.items()
        for script in scripts
        for alias in (script, script.removeprefix("bin/"))
    }
)
_SCHEMA_REF_RE: Final = re.compile(r"(?:schemas/)?[A-Za-z0-9_./-]+\.schema\.json")


def _receipt_capability(receipt: JSONObject) -> Optional[str]:
    """Return the canonical capability key for a receipt, or None if unknown.

    :param receipt: Parsed receipt document carrying a ``kind`` field.
    :returns: Canonical capability identifier in ``CAPABILITY_ENTRYPOINTS``, or None.
    """
    kind = receipt.get(KIND_FIELD)
    if isinstance(kind, str) and kind in CAPABILITY_ENTRYPOINTS:
        return kind
    return None


def _resolve_capability(capability: str) -> tuple[str, tuple[str, ...]]:
    """Normalize a capability or script name to ``(capability, entrypoints)``.

    :param capability: Canonical capability key or ``bin/`` script identifier.
    :returns: Canonical capability name and relative entrypoint paths.
    :raises AcceptanceError: If ``capability`` does not map to a known capability.
    """
    canonical = (
        capability
        if capability in CAPABILITY_ENTRYPOINTS
        else _SCRIPT_TO_CAPABILITY.get(capability)
    )
    if canonical is None:
        raise AcceptanceError(f"capability_unknown:{capability}")
    return canonical, CAPABILITY_ENTRYPOINTS[canonical]


def _is_type_checking_guard(test: ast.AST) -> bool:
    """Return whether an ``if`` guard checks ``TYPE_CHECKING``."""
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


class _RuntimeImportVisitor(ast.NodeVisitor):
    """Collect runtime imports, string constants, and schema calls skipping TYPE_CHECKING."""

    def __init__(self, *, collect_strings: bool) -> None:
        """Initialize runtime AST collection state.

        :param collect_strings: Whether string literals are collected from this module.
        """
        self.collect_strings = collect_strings
        self.imports: list[ast.Import] = []
        self.import_froms: list[ast.ImportFrom] = []
        self.strings: list[str] = []
        self.validate_calls: list[ast.AST] = []

    def visit_If(self, node: ast.If) -> None:
        """Skip ``if TYPE_CHECKING:`` body while still visiting ``orelse``.

        :param node: Conditional AST node under inspection.
        """
        self.visit(node.test)
        if not _is_type_checking_guard(node.test):
            for stmt in node.body:
                self.visit(stmt)
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_Import(self, node: ast.Import) -> None:
        """Record an ``import ...`` statement.

        :param node: Import statement AST node.
        """
        self.imports.append(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Record a ``from ... import ...`` statement.

        :param node: ImportFrom statement AST node.
        """
        self.import_froms.append(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        """Record non-empty string constants when scanning non-catalog modules.

        :param node: Constant AST node.
        """
        if self.collect_strings and isinstance(node.value, str) and node.value:
            self.strings.append(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        """Record ``validate_specification(_, schema)`` schema arguments.

        :param node: Call expression AST node.
        """
        func = node.func
        is_validate = (
            isinstance(func, ast.Name) and func.id == "validate_specification"
        ) or (isinstance(func, ast.Attribute) and func.attr == "validate_specification")
        if is_validate:
            if len(node.args) >= 2:
                self.validate_calls.append(node.args[1])
            else:
                for kw in node.keywords:
                    if kw.arg == "name":
                        self.validate_calls.append(kw.value)
        self.generic_visit(node)


def _is_regular_non_symlink(path: Path) -> bool:
    """Return True only for an existing regular non-symlink file."""
    return path.is_file() and not path.is_symlink()


def _resolve_module_path(skill_root: Path, dotted_module: str) -> Optional[Path]:
    """Resolve one dotted module path under ``skill_root`` to ``.py`` or ``__init__.py``."""
    if not dotted_module:
        return None
    parts = dotted_module.split(".")
    base = skill_root.joinpath(*parts)
    module_file = base.with_suffix(".py")
    if _is_regular_non_symlink(module_file):
        return module_file
    package_init = base / "__init__.py"
    if _is_regular_non_symlink(package_init):
        return package_init
    return None


def _parent_package_inits(skill_root: Path, file_path: Path) -> list[Path]:
    """Return all existing parent ``__init__.py`` files under ``skill_root / 'lib'``."""
    lib_root = skill_root / "lib"
    inits: list[Path] = []
    current = file_path.parent
    while current != skill_root and current.is_relative_to(lib_root):
        init_file = current / "__init__.py"
        if _is_regular_non_symlink(init_file):
            inits.append(init_file)
        current = current.parent
    return inits


def _module_string_constants(tree: ast.AST) -> dict[str, str]:
    """Extract top-level string constant assignments from one AST module."""
    constants: dict[str, str] = {}
    if not isinstance(tree, ast.Module):
        return constants
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant):
            if isinstance(stmt.value.value, str):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = stmt.value.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            constants[stmt.target.id] = stmt.value.value
    return constants


def _imported_string_constants(
    skill_root: Path,
    file_path: Path,
    tree: ast.AST,
    parsed_constants: Mapping[Path, Mapping[str, str]],
) -> dict[str, str]:
    """Resolve string constants imported from other modules in the closure."""
    imported: dict[str, str] = {}
    if not isinstance(tree, ast.Module):
        return imported
    rel_parts = file_path.relative_to(skill_root).parts
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        target_mod: Optional[str] = None
        if node.level > 0:
            pkg_parts = rel_parts[:-1]
            if node.level - 1 <= len(pkg_parts):
                base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                mod_parts = list(base_parts) + (
                    node.module.split(".") if node.module else []
                )
                target_mod = ".".join(mod_parts)
        elif node.module and (node.module == "lib" or node.module.startswith("lib.")):
            target_mod = node.module
        if not target_mod:
            continue
        target_path = _resolve_module_path(skill_root, target_mod)
        if target_path is None or target_path not in parsed_constants:
            continue
        target_consts = parsed_constants[target_path]
        for alias in node.names:
            if alias.name in target_consts:
                local_name = alias.asname or alias.name
                imported[local_name] = target_consts[alias.name]
    return imported


def _catalog_command_schemas(
    catalog_tree: ast.AST,
    capability: str,
    entrypoints: Sequence[str],
    catalog_constants: Mapping[str, str],
) -> set[str]:
    """Extract schema strings only from the matching ``COMMANDS`` entry in ``catalog.py``."""
    if not isinstance(catalog_tree, ast.Module):
        return set()
    script_names = {
        alias for ep in entrypoints for alias in (ep, ep.removeprefix("bin/"))
    }
    commands_dict: Optional[ast.Dict] = None
    for stmt in catalog_tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "COMMANDS"
                for target in stmt.targets
            )
            and isinstance(stmt.value, ast.Dict)
        ):
            commands_dict = stmt.value
            break
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "COMMANDS"
            and isinstance(stmt.value, ast.Dict)
        ):
            commands_dict = stmt.value
            break
    if commands_dict is None:
        return set()

    matched_schemas: set[str] = set()
    for key_node, value_node in zip(commands_dict.keys, commands_dict.values):
        if key_node is None:
            continue
        entry_matches = (
            isinstance(key_node, ast.Constant)
            and isinstance(key_node.value, str)
            and key_node.value in script_names
        )
        if not entry_matches and isinstance(value_node, ast.Dict):
            for k, v in zip(value_node.keys, value_node.values):
                if (
                    isinstance(k, ast.Constant)
                    and k.value == "kind"
                    and isinstance(v, ast.Constant)
                    and v.value == capability
                ):
                    entry_matches = True
                    break
        if not entry_matches:
            continue
        for subnode in ast.walk(value_node):
            text: Optional[str] = None
            if isinstance(subnode, ast.Constant) and isinstance(subnode.value, str):
                text = subnode.value
            elif isinstance(subnode, ast.Name) and subnode.id in catalog_constants:
                text = catalog_constants[subnode.id]
            if text is not None:
                for match in _SCHEMA_REF_RE.findall(text):
                    if not match.startswith("*"):
                        matched_schemas.add(match)
    return matched_schemas


def _collect_json_refs(document: object) -> set[str]:
    """Recursively gather all ``$ref`` strings from a decoded JSON Schema."""
    refs: set[str] = set()
    if isinstance(document, Mapping):
        raw_ref = document.get("$ref")
        if isinstance(raw_ref, str):
            refs.add(raw_ref)
        for value in document.values():
            refs.update(_collect_json_refs(value))
    elif isinstance(document, list):
        for item in document:
            refs.update(_collect_json_refs(item))
    return refs


def _resolve_schema_file(schemas_root: Path, schema_ref: str, capability: str) -> Path:
    """Resolve one relative schema name under ``schemas_root``."""
    relative = schema_ref.removeprefix("schemas/")
    candidate = (schemas_root / relative).resolve()
    if not candidate.is_relative_to(schemas_root) or not _is_regular_non_symlink(
        candidate
    ):
        raise AcceptanceError(f"capability_schema_missing:{capability}:{schema_ref}")
    return candidate


def _capability_files(root: Path, capability: str) -> tuple[Path, ...]:
    """Compute the deterministic runtime + schema file closure for ``capability``.

    :param root: Skill root directory containing ``bin/``, ``lib/``, and ``schemas/``.
    :param capability: Canonical capability key or entrypoint script identifier.
    :returns: Sorted regular non-symlink files in the capability's closure.
    :raises AcceptanceError: If the root, entrypoint, import, asset, or schema
        closure cannot be resolved or contains invalid syntax/JSON.
    """
    skill_root = Path(root).resolve()
    if not skill_root.is_dir():
        raise AcceptanceError(f"capability_root_missing:{skill_root}")
    canonical, entrypoints = _resolve_capability(capability)

    queue: list[Path] = []
    for rel in entrypoints:
        entry_path = (skill_root / rel).resolve()
        if not entry_path.is_relative_to(
            skill_root / "bin"
        ) or not _is_regular_non_symlink(entry_path):
            raise AcceptanceError(f"capability_entrypoint_missing:{canonical}")
        queue.append(entry_path)

    visited_py: set[Path] = set()
    collected_files: set[Path] = set()
    parsed_asts: dict[Path, ast.AST] = {}
    non_catalog_strings: list[tuple[Path, str]] = []
    validate_calls: list[tuple[Path, ast.AST]] = []

    def enqueue_lib_file(path: Path) -> None:
        resolved = path.resolve()
        if not resolved.is_relative_to(skill_root) or not _is_regular_non_symlink(
            resolved
        ):
            raise AcceptanceError(f"capability_unresolved_import:{canonical}")
        if resolved not in visited_py:
            queue.append(resolved)
        if resolved.is_relative_to(skill_root / "lib"):
            for init_path in _parent_package_inits(skill_root, resolved):
                init_resolved = init_path.resolve()
                if init_resolved not in visited_py:
                    queue.append(init_resolved)

    while queue:
        current = queue.pop(0)
        if current in visited_py:
            continue
        if not _is_regular_non_symlink(current):
            raise AcceptanceError(f"capability_unresolved_import:{canonical}")
        visited_py.add(current)
        collected_files.add(current)

        rel_current = current.relative_to(skill_root)
        is_catalog = rel_current.as_posix() == "lib/python/core/catalog.py"
        try:
            tree = ast.parse(current.read_text(encoding="utf-8"), filename=str(current))
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            raise AcceptanceError(f"capability_parse_failed:{canonical}") from exc
        parsed_asts[current] = tree

        visitor = _RuntimeImportVisitor(collect_strings=not is_catalog)
        visitor.visit(tree)
        for text in visitor.strings:
            non_catalog_strings.append((current, text))
        if not is_catalog:
            for schema_arg in visitor.validate_calls:
                validate_calls.append((current, schema_arg))

        in_bin = rel_current.parts[0] == "bin"
        for imp in visitor.imports:
            for alias in imp.names:
                mod = alias.name
                if in_bin and mod == "_bootstrap":
                    bootstrap = skill_root / "bin" / "_bootstrap.py"
                    if not _is_regular_non_symlink(bootstrap):
                        raise AcceptanceError(
                            f"capability_unresolved_import:{canonical}"
                        )
                    enqueue_lib_file(bootstrap)
                elif mod == "lib" or mod.startswith("lib."):
                    resolved = _resolve_module_path(skill_root, mod)
                    if resolved is None:
                        raise AcceptanceError(
                            f"capability_unresolved_import:{canonical}"
                        )
                    enqueue_lib_file(resolved)

        for imp_from in visitor.import_froms:
            if imp_from.level > 0:
                pkg_parts = rel_current.parts[:-1]
                if imp_from.level - 1 > len(pkg_parts):
                    raise AcceptanceError(f"capability_unresolved_import:{canonical}")
                base_parts = pkg_parts[: len(pkg_parts) - (imp_from.level - 1)]
                mod_parts = list(base_parts) + (
                    imp_from.module.split(".") if imp_from.module else []
                )
                target_mod = ".".join(mod_parts)
                resolved_any = False
                resolved_mod = _resolve_module_path(skill_root, target_mod)
                if resolved_mod is not None:
                    enqueue_lib_file(resolved_mod)
                    resolved_any = True
                for alias in imp_from.names:
                    if alias.name == "*":
                        continue
                    sub_mod = f"{target_mod}.{alias.name}" if target_mod else alias.name
                    resolved_sub = _resolve_module_path(skill_root, sub_mod)
                    if resolved_sub is not None:
                        enqueue_lib_file(resolved_sub)
                        resolved_any = True
                if not resolved_any:
                    raise AcceptanceError(f"capability_unresolved_import:{canonical}")
            else:
                mod = imp_from.module or ""
                if in_bin and mod == "_bootstrap":
                    bootstrap = skill_root / "bin" / "_bootstrap.py"
                    if not _is_regular_non_symlink(bootstrap):
                        raise AcceptanceError(
                            f"capability_unresolved_import:{canonical}"
                        )
                    enqueue_lib_file(bootstrap)
                elif mod == "lib" or mod.startswith("lib."):
                    resolved_any = False
                    resolved_mod = _resolve_module_path(skill_root, mod)
                    if resolved_mod is not None:
                        enqueue_lib_file(resolved_mod)
                        resolved_any = True
                    for alias in imp_from.names:
                        if alias.name == "*":
                            continue
                        sub_mod = f"{mod}.{alias.name}"
                        resolved_sub = _resolve_module_path(skill_root, sub_mod)
                        if resolved_sub is not None:
                            enqueue_lib_file(resolved_sub)
                            resolved_any = True
                    if not resolved_any:
                        raise AcceptanceError(
                            f"capability_unresolved_import:{canonical}"
                        )

    # Non-Python runtime assets under lib/
    lib_root = (skill_root / "lib").resolve()
    bash_root = (lib_root / "bash").resolve()
    bash_by_name: dict[str, list[Path]] = {}
    if bash_root.is_dir():
        for bash_file in sorted(bash_root.rglob("*")):
            if _is_regular_non_symlink(bash_file) and bash_file.suffix in {
                ".sh",
                ".bash",
            }:
                bash_by_name.setdefault(bash_file.name, []).append(bash_file.resolve())

    for source_file, text in non_catalog_strings:
        if text.startswith("lib/"):
            asset = (skill_root / text).resolve()
            if asset.is_relative_to(lib_root) and _is_regular_non_symlink(asset):
                collected_files.add(asset)
        elif "/" not in text and text.endswith((".sh", ".bash")):
            for asset in bash_by_name.get(text, ()):
                collected_files.add(asset)
        elif "/" not in text and text.endswith((".yml", ".yaml", ".py")):
            sibling = (source_file.parent / text).resolve()
            if sibling.is_relative_to(lib_root) and _is_regular_non_symlink(sibling):
                collected_files.add(sibling)

    # Referenced schemas + transitive $ref closure
    schemas_root = (skill_root / "schemas").resolve()
    parsed_constants = {
        path: _module_string_constants(tree) for path, tree in parsed_asts.items()
    }
    direct_schema_refs: set[str] = set()
    for _, text in non_catalog_strings:
        if (
            text.endswith(".schema.json")
            and "*" not in text
            and not text.startswith(("http://", "https://"))
        ):
            direct_schema_refs.add(text)
    for source_file, schema_arg in validate_calls:
        if isinstance(schema_arg, ast.Constant) and isinstance(schema_arg.value, str):
            direct_schema_refs.add(schema_arg.value)
        elif isinstance(schema_arg, ast.Name):
            local_consts = parsed_constants.get(source_file, {})
            if schema_arg.id in local_consts:
                direct_schema_refs.add(local_consts[schema_arg.id])
            else:
                imported_consts = _imported_string_constants(
                    skill_root, source_file, parsed_asts[source_file], parsed_constants
                )
                if schema_arg.id in imported_consts:
                    direct_schema_refs.add(imported_consts[schema_arg.id])

    catalog_path = (skill_root / "lib/python/core/catalog.py").resolve()
    if catalog_path in parsed_asts:
        direct_schema_refs.update(
            _catalog_command_schemas(
                parsed_asts[catalog_path],
                canonical,
                entrypoints,
                parsed_constants.get(catalog_path, {}),
            )
        )

    if direct_schema_refs:
        if not schemas_root.is_dir():
            raise AcceptanceError(f"capability_schema_missing:{canonical}:schemas")
        id_to_path: dict[str, Path] = {}
        for schema_file in sorted(schemas_root.rglob("*.schema.json")):
            if not _is_regular_non_symlink(schema_file):
                continue
            resolved_schema = schema_file.resolve()
            try:
                schema_doc = json.loads(resolved_schema.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AcceptanceError(
                    f"capability_schema_invalid:{canonical}:{schema_file.name}"
                ) from exc
            if isinstance(schema_doc, Mapping) and isinstance(
                schema_doc.get("$id"), str
            ):
                id_to_path[schema_doc["$id"]] = resolved_schema

        schema_queue: list[Path] = [
            _resolve_schema_file(schemas_root, ref, canonical)
            for ref in sorted(direct_schema_refs)
        ]
        visited_schemas: set[Path] = set()
        while schema_queue:
            current_schema = schema_queue.pop(0)
            if current_schema in visited_schemas:
                continue
            visited_schemas.add(current_schema)
            collected_files.add(current_schema)
            try:
                schema_doc = json.loads(current_schema.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise AcceptanceError(
                    f"capability_schema_invalid:{canonical}:{current_schema.name}"
                ) from exc
            for raw_ref in sorted(_collect_json_refs(schema_doc)):
                target_part, _, _ = raw_ref.partition("#")
                if not target_part:
                    continue
                if target_part in id_to_path:
                    target_path = id_to_path[target_part]
                else:
                    candidate = (current_schema.parent / target_part).resolve()
                    if candidate.is_relative_to(
                        schemas_root
                    ) and _is_regular_non_symlink(candidate):
                        target_path = candidate
                    elif target_part.startswith("schemas/"):
                        target_path = _resolve_schema_file(
                            schemas_root, target_part, canonical
                        )
                    else:
                        raise AcceptanceError(
                            f"capability_schema_missing:{canonical}:{target_part}"
                        )
                if target_path not in visited_schemas:
                    schema_queue.append(target_path)

    filtered: list[Path] = []
    for path in collected_files:
        if not _is_regular_non_symlink(path):
            continue
        relative = path.relative_to(skill_root)
        if any(part in EXCLUDED_DIRECTORIES for part in relative.parts):
            continue
        if (
            path.suffix in EXCLUDED_SUFFIXES
            or path.suffix in FUNCTIONAL_EXCLUDED_SUFFIXES
            or path.name in EXCLUDED_NAMES
        ):
            continue
        filtered.append(path)
    return tuple(sorted(filtered, key=lambda item: item.relative_to(skill_root)))


def capability_digest(root: Path, capability: str) -> str:
    """Hash one capability's runtime code, assets, and referenced schemas.

    Walks the capability's entrypoint(s), static AST runtime imports under
    ``lib/`` (skipping ``if TYPE_CHECKING:`` blocks), referenced non-Python runtime
    assets under ``lib/``, and referenced JSON schemas including their transitive
    ``$ref`` targets, hashing with the same deterministic tree encoder used by
    ``functional_digest``.

    :param root: Installed or checked-out ``ci-skills`` directory.
    :param capability: Canonical capability key (e.g., ``gitlab_mirror``) or
        entrypoint script name.
    :returns: Lowercase SHA-256 hex digest of the capability's closure.
    :raises AcceptanceError: If the capability is unknown or any closure file,
        import, asset, or schema cannot be resolved.
    :raises OSError: If a closure file cannot be read for hashing.
    """  # noqa: DOC502 - File reading propagates OSError.
    skill_root = Path(root).resolve()
    files = _capability_files(skill_root, capability)
    return _digest_entries(_file_entries(skill_root, files))[DIGEST_VALUE_KEY]


def _operation_key(receipt: JSONObject) -> Optional[OperationKey]:
    """Normalize envelope and capability-specific operation keys.

    :param receipt: Selected receipt whose shape will be independently validated.
    :returns: Comparable operation key, or None for malformed key fields.
    """
    kind = receipt.get(KIND_FIELD)
    operation = receipt.get("operation")
    if kind == AGENT_KIND:
        return agent_operation_key(receipt)
    action = receipt.get("result_action")
    if kind == MIRROR_KIND:
        records = receipt.get(MirrorReceiptField.RECORDS)
        if (
            not isinstance(records, list)
            or len(records) != 1
            or not isinstance(records[0], dict)
        ):
            return None
        action = records[0].get(MirrorReceiptField.ACTION)
    if (
        not isinstance(kind, str)
        or not (operation is None or isinstance(operation, str))
        or not (action is None or isinstance(action, str))
    ):
        return None
    return kind, operation, action


class AcceptanceError(RuntimeError):
    """Acceptance inputs could not be read."""


class AcceptancePolicy(TypedDict):
    """Declared receipt locations and freshness window for live acceptance.

    :param max_receipt_age_days: Whole days after which a receipt is stale.
    :param receipt_directories: Repository-relative directories holding receipts.
    :param required_operations: Validated operation keys required in every mode.
    :param historical_directory: Repository-relative directory never evaluated.
    :param scheduled_workflow: Workflow that re-evaluates receipts on a schedule.
    :param scheduled_cron: Cron expression declared for that workflow.
    :param rerun_procedure: Document anchor describing how receipts are refreshed.

    .. attribute :: max_receipt_age_days
        :type: int

        Whole days after which a receipt is stale.

    .. attribute :: receipt_directories
        :type: Sequence[str]

        Repository-relative directories holding receipts.

    .. attribute :: required_operations
        :type: Sequence[OperationKey]

        Validated operation keys required in both targeted and aggregate mode.

    .. attribute :: historical_directory
        :type: str

        Repository-relative directory never evaluated.

    .. attribute :: scheduled_workflow
        :type: str

        Workflow that re-evaluates receipts on a schedule.

    .. attribute :: scheduled_cron
        :type: str

        Cron expression declared for that workflow.

    .. attribute :: rerun_procedure
        :type: str

        Document anchor describing how receipts are refreshed.
    """

    max_receipt_age_days: int
    receipt_directories: Sequence[str]
    required_operations: Sequence[OperationKey]
    historical_directory: str
    scheduled_workflow: str
    scheduled_cron: str
    rerun_procedure: str


def load_policy(path: Path, schema_path: Path) -> AcceptancePolicy:
    """Read the tracked live-acceptance policy and validate it against its schema.

    The JSON Schema owns every field rule; this loader adds only the relation the
    schema cannot express: historical receipts are excluded and required operations
    must have an implemented validator.

    :param path: Policy file selected by the caller or the repository default.
    :param schema_path: Schema file that defines the policy document.
    :returns: Validated freshness window, receipt directories, and schedule.
    :raises AcceptanceError: If the policy or schema is missing or unreadable (each
        failure names its own file), the schema is invalid, the policy violates the
        schema, the historical directory is also a receipt directory, or a required
        operation has no implemented validator.
    """
    if not path.is_file():
        raise AcceptanceError(f"policy_missing:{path}")
    if not schema_path.is_file():
        raise AcceptanceError(f"policy_schema_missing:{schema_path}")
    try:
        document = response_decoder().decode(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise AcceptanceError(f"policy_unreadable:{path}") from exc
    try:
        schema = response_decoder().decode(schema_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise AcceptanceError(f"policy_schema_unreadable:{schema_path}") from exc
    try:
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(document)
    except SchemaError as exc:
        raise AcceptanceError(f"policy_schema_invalid:{schema_path}") from exc
    except ValidationError as exc:
        location = ".".join(str(part) for part in exc.absolute_path) or "keys"
        raise AcceptanceError(f"policy_invalid:{location}") from exc
    receipt_directories = [str(item) for item in document["receiptDirectories"]]
    historical = str(document["historicalDirectory"])
    if historical in receipt_directories:
        raise AcceptanceError("policy_invalid:historicalDirectory")
    required_operations: tuple[OperationKey, ...] = tuple(
        (
            str(entry["kind"]),
            str(entry["operation"]) if entry["operation"] is not None else None,
            str(entry["action"]) if entry["action"] is not None else None,
        )
        for entry in document["requiredOperations"]
    )
    if any(key not in SUPPORTED_REQUIRED_OPERATIONS for key in required_operations):
        raise AcceptanceError("policy_invalid:requiredOperations")
    scheduled = document["scheduledCheck"]
    return {
        "max_receipt_age_days": int(document["maxReceiptAgeDays"]),
        "receipt_directories": receipt_directories,
        "required_operations": required_operations,
        "historical_directory": historical,
        "scheduled_workflow": str(scheduled["workflow"]),
        "scheduled_cron": str(scheduled["cron"]),
        "rerun_procedure": str(document["rerunProcedure"]),
    }


def _mapping(value: JSONValue) -> JSONObject:
    """Guard a receipt field before reading child keys.

    :param value: Untrusted decoded receipt field.
    :returns: Read-only object view, or an empty object for a missing/nonobject field.
    """
    return value if isinstance(value, Mapping) else {}


def _load_receipts_with_paths(
    directory: Path,
) -> tuple[dict[str, JSONObject], dict[str, Path]]:
    """Load and validate JSON receipt objects and their resolved paths from one directory.

    :param directory: Existing directory containing committed JSON receipts.
    :returns: Pair of receipt mappings and resolved file paths, keyed by filename.
    :raises AcceptanceError: If the directory is absent, a file cannot be decoded,
        a receipt root is not an object, or no JSON receipts exist.
    """
    if not directory.is_dir():
        raise AcceptanceError(f"receipt_directory_missing:{directory}")
    receipts: dict[str, JSONObject] = {}
    located: dict[str, Path] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            receipt = response_decoder().decode(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise AcceptanceError(f"receipt_unreadable:{path.name}") from exc
        if not isinstance(receipt, dict):
            raise AcceptanceError(f"receipt_invalid_shape:{path.name}")
        receipts[path.name] = receipt
        located[path.name] = path.resolve()
    if not receipts:
        raise AcceptanceError("receipts_missing")
    return receipts, located


def _load_receipts(directory: Path) -> Mapping[str, JSONObject]:
    """Load and validate JSON receipt objects from one directory.

    :param directory: Existing directory containing committed JSON receipts.
    :returns: Receipt mappings keyed by their file names.
    :raises AcceptanceError: If the directory is absent, a file cannot be decoded,
        a receipt root is not an object, or no JSON receipts exist.
    """  # noqa: DOC502 - Delegates validation errors to _load_receipts_with_paths.
    return _load_receipts_with_paths(directory)[0]


def _load_receipt_dirs_with_paths(
    paths: Sequence[Path],
) -> tuple[dict[str, JSONObject], dict[str, Path]]:
    """Load committed acceptance receipts and resolved paths in one pass.

    :param paths: Declared receipt directories in priority order.
    :returns: Pair of unique receipt objects and resolved file paths keyed by filename.
    :raises AcceptanceError: If a declared directory is absent or unreadable, a
        receipt is malformed, or two directories contain the same receipt name.
    """
    receipts: dict[str, JSONObject] = {}
    located: dict[str, Path] = {}
    for directory in paths:
        if not directory.is_dir():
            raise AcceptanceError(f"receipt_directory_missing:{directory}")
        loaded, dir_paths = _load_receipts_with_paths(directory)
        for name, receipt in loaded.items():
            if name in receipts:
                raise AcceptanceError(f"receipt_duplicate:{name}")
            receipts[name] = receipt
            located[name] = dir_paths[name]
    if not receipts:
        raise AcceptanceError("receipts_missing")
    return receipts, located


def _load_receipt_dirs(paths: Sequence[Path]) -> Mapping[str, JSONObject]:
    """Load committed acceptance receipts from one or more directories.

    :param paths: Declared receipt directories in priority order.
    :returns: Mapping of unique file names to parsed receipt objects.
    :raises AcceptanceError: If a declared directory is absent or unreadable, a
        receipt is malformed, or two directories contain the same receipt name.
    """  # noqa: DOC502 - Delegates validation errors to _load_receipt_dirs_with_paths.
    return _load_receipt_dirs_with_paths(paths)[0]


def _receipt_recorded_revision(receipt: JSONObject) -> Optional[str]:
    """Extract the recorded source revision from a receipt mapping.

    :param receipt: Parsed receipt object.
    :returns: Recorded source revision string, or None when absent.
    """
    revision = receipt.get(TESTED_REVISION_FIELD)
    if receipt.get(KIND_FIELD) == GITLAB_ACCESS_KIND and revision is None:
        # Access receipts carry the same verified source under skill.revision.
        revision = _mapping(_mapping(receipt.get(SKILL_FIELD)).get(REVISION_FIELD)).get(
            REVISION_VALUE_FIELD
        )
    return revision if isinstance(revision, str) else None


def _check_source_revision(receipt: JSONObject) -> Sequence[str]:
    """Validate recorded source provenance independently of local Git history.

    :param receipt: Live receipt retaining its original tested source revision.
    :returns: Stable reasons when the revision is unverified or inconsistent.
    """
    skill = _mapping(receipt.get(SKILL_FIELD))
    source = _mapping(skill.get(REVISION_FIELD))
    revision = _receipt_recorded_revision(receipt)
    if (
        revision is None
        or re.fullmatch(r"[0-9a-f]{40}", revision) is None
        or source.get("verified") is not True
        or source.get(REVISION_VALUE_FIELD) != revision
    ):
        return ["candidate_revision_unverified"]
    return []


def check_candidate_identity(receipt: JSONObject, skill_root: Path) -> Sequence[str]:
    """Compare recorded functional bytes with the candidate runtime and schemas.

    :param receipt: Live receipt with a verified source and functional checksum.
    :param skill_root: Candidate's ``ci-skills`` directory.
    :returns: Stable reasons when the source or functional checksum cannot match.
    """
    problems = _check_source_revision(receipt)
    if problems:
        return problems
    try:
        from lib.python.core.provenance import functional_digest

        current = functional_digest(skill_root)
    except (ImportError, OSError, ValueError):
        return ["candidate_digest_unavailable"]
    if _mapping(receipt.get(SKILL_FIELD)).get(FUNCTIONAL_DIGEST_KEY) != current:
        return ["candidate_functional_digest_mismatch"]
    return []


def _committed_receipt_matches(
    repo_root: Path,
    commit: str,
    rel_path: str,
    expected_receipt: JSONObject,
    expected_revision: str,
    expected_functional_digest: str,
) -> bool:
    """Verify the git blob at ``commit:rel_path`` matches ``expected_receipt`` verbatim.

    :param repo_root: Resolved git repository root directory.
    :param commit: Candidate commit SHA in git history.
    :param rel_path: Repo-relative POSIX path to the receipt file.
    :param expected_receipt: Exact decoded receipt under evaluation.
    :param expected_revision: Pre-squash revision claimed by the receipt.
    :param expected_functional_digest: Functional digest claimed by the receipt.
    :returns: True when the committed blob is valid and equals ``expected_receipt``.
    """
    try:
        blob = subprocess.run(
            [GIT_EXECUTABLE, "-C", str(repo_root), "show", f"{commit}:{rel_path}"],
            capture_output=True,
            check=False,
            text=True,
            timeout=GIT_SUBPROCESS_TIMEOUT_SECONDS,
        )
        if blob.returncode:
            return False
        committed = response_decoder().decode(blob.stdout)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return False
    if not isinstance(committed, dict):
        return False
    if _check_source_revision(committed):
        return False
    if _receipt_recorded_revision(committed) != expected_revision:
        return False
    committed_digest = _mapping(committed.get(SKILL_FIELD)).get(FUNCTIONAL_DIGEST_KEY)
    if committed_digest != expected_functional_digest:
        return False
    return committed == expected_receipt


def _squash_commit_for_receipt(
    skill_root: Path,
    receipt_path: Path,
    expected_receipt: JSONObject,
    expected_revision: str,
    expected_functional_digest: str,
    *,
    hint_commit: Optional[str] = None,
) -> Optional[str]:
    """Resolve the squash-merge commit that landed ``receipt_path`` into git history.

    When GitHub squash-merges a PR, the pre-squash ``tested_revision`` recorded
    inside the receipt is dropped from reachable history while the squash commit
    retains both the identical ``ci-skills`` tree and the exact receipt file.
    Fail closed unless the committed receipt equals ``expected_receipt`` verbatim
    and carries verified source provenance matching ``expected_revision`` and
    ``expected_functional_digest``.

    :param skill_root: Current repository's installable skill directory.
    :param receipt_path: Filesystem path to the receipt being verified.
    :param expected_receipt: Exact decoded receipt under evaluation.
    :param expected_revision: Pre-squash revision claimed by the receipt.
    :param expected_functional_digest: Functional digest claimed by the receipt.
    :param hint_commit: Optional verified squash commit from a sibling receipt,
        checked via an O(1) ``git show`` before walking ``git log``.
    :returns: Reachable commit SHA that landed the receipt, or None on mismatch.
    """
    try:
        repo_root = skill_root.parent.resolve()
        rel_path = receipt_path.resolve().relative_to(repo_root).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    if hint_commit is not None and _committed_receipt_matches(
        repo_root,
        hint_commit,
        rel_path,
        expected_receipt,
        expected_revision,
        expected_functional_digest,
    ):
        return hint_commit
    try:
        log = subprocess.run(
            [
                GIT_EXECUTABLE,
                "-C",
                str(repo_root),
                "log",
                "-n1",
                "--format=%H",
                "--",
                rel_path,
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=GIT_SUBPROCESS_TIMEOUT_SECONDS,
        )
        if log.returncode:
            return None
        commit = log.stdout.strip()
        if not commit:
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not _committed_receipt_matches(
        repo_root,
        commit,
        rel_path,
        expected_receipt,
        expected_revision,
        expected_functional_digest,
    ):
        return None
    return commit


def _extract_source_snapshot(
    skill_root: Path, revision: str, destination: Path
) -> bool:
    """Extract ``revision:skill_root.name`` into ``destination`` without altering checkout."""
    try:
        archive = subprocess.run(
            [
                GIT_EXECUTABLE,
                "-C",
                str(skill_root.parent),
                "archive",
                "--format=tar",
                f"{revision}:{skill_root.name}",
            ],
            capture_output=True,
            check=False,
            timeout=GIT_SUBPROCESS_TIMEOUT_SECONDS,
        )
        if archive.returncode:
            return False
        with tarfile.open(fileobj=BytesIO(archive.stdout)) as source:
            source.extractall(destination, filter="data")
        return True
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError):
        return False


@lru_cache(maxsize=32)
def _source_functional_digest(skill_root: Path, revision: str) -> Optional[str]:
    """Measure a retained source snapshot without altering the checkout.

    :param skill_root: Current repository's installable skill directory.
    :param revision: Verified forty-character source commit from the receipt.
    :returns: Original functional digest, or None when source is unavailable.
    """
    from lib.python.core.provenance import functional_digest

    try:
        with TemporaryDirectory(prefix="ci-skills-receipt-source-") as directory:
            if not _extract_source_snapshot(skill_root, revision, Path(directory)):
                return None
            return functional_digest(Path(directory))
    except (OSError, ValueError):
        return None


def check_recorded_identity(receipt: JSONObject, skill_root: Path) -> Sequence[str]:
    """Verify historical receipt bytes against their captured source revision.

    Equal candidate bytes remain sufficient when a squash source is unavailable.
    This verifies historical identity, not execution on a changed candidate.

    :param receipt: Captured receipt whose identity must remain unchanged.
    :param skill_root: Candidate repository's skill directory.
    :returns: Source-provenance or original functional-checksum failures.
    """
    problems = _check_source_revision(receipt)
    if problems:
        return problems
    if not check_candidate_identity(receipt, skill_root):
        return []
    skill = _mapping(receipt.get(SKILL_FIELD))
    revision = _mapping(skill.get(REVISION_FIELD))["value"]
    original = _source_functional_digest(skill_root, json_string(revision))
    if original is None:
        return ["recorded_source_unavailable"]
    if skill.get(FUNCTIONAL_DIGEST_KEY) != original:
        return ["recorded_functional_digest_mismatch"]
    return []


def _parse_time(value: JSONValue) -> Optional[datetime]:
    """Parse a receipt timestamp, treating a naive value as UTC.

    :param value: Untrusted captured-at field from a receipt.
    :returns: A timezone-aware timestamp, or None for invalid input.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _check_common(
    name: str,
    receipt: JSONObject,
    digest: str,
    now: datetime,
    max_age_days: int,
) -> MutableSequence[str]:
    """Check schema, status, functional identity, freshness, and sanitization.

    :param name: Receipt file name prefixed to each reported problem.
    :param receipt: Parsed diagnostic or GitLab operation receipt.
    :param digest: Expected functional digest of the candidate runtime and schemas.
    :param now: Reference time used for freshness and future-date checks.
    :param max_age_days: Maximum accepted age of the receipt in whole days.
    :returns: Mutable problem list owned by the caller for additional checks.
    :raises TypeError: If now is naive while a receipt timestamp is timezone-aware.
    :raises RecursionError: If caller-supplied cyclic data exceeds redaction nesting.
    """  # noqa: DOC502 - Datetime comparison and recursive redaction can fail.
    problems: MutableSequence[str] = []
    if receipt.get("schema_version") not in RECEIPT_SCHEMA_VERSIONS:
        problems.append(f"{name}:schema_version_unexpected")
    if receipt.get(STATUS_FIELD) != PASS:
        problems.append(f"{name}:status_not_pass")
    skill = _mapping(receipt.get(SKILL_FIELD))
    if not skill.get(DIGEST_VALUE_KEY):
        problems.append(f"{name}:skill_digest_absent")
    reported = skill.get(FUNCTIONAL_DIGEST_KEY)
    if not reported:
        problems.append(f"{name}:functional_digest_absent")
    elif reported != digest:
        problems.append(f"{name}:functional_digest_mismatch")
    captured = _parse_time(receipt.get(CAPTURED_AT_FIELD))
    if captured is None:
        problems.append(f"{name}:captured_at_unreadable")
    elif captured > now:
        problems.append(f"{name}:captured_in_the_future")
    elif (now - captured).days > max_age_days:
        problems.append(f"{name}:receipt_stale")
    redactor = _redactor()
    if redactor is None:
        problems.append(f"{name}:sanitization_check_unavailable")
    elif redactor(receipt) != receipt:
        problems.append(f"{name}:receipt_not_sanitized")
    return problems


def _callback_record(
    records: Sequence[JSONValue], callback: str
) -> Optional[JSONObject]:
    """Select one exact callback result from a workflow report.

    :param records: Schema-validated callback result objects.
    :param callback: Concrete callback class name to select.
    :returns: The sole matching result, or None when absent or ambiguous.
    """
    matching = [
        item
        for item in records
        if isinstance(item, dict) and item.get("callback") == callback
    ]
    return matching[0] if len(matching) == 1 else None


def _probe_runtime_verified(probe: Optional[JSONObject]) -> bool:
    """Check the authoritative Pod termination retained by the probe callback.

    :param probe: Sole RunPodmanProbe result, or None when missing or ambiguous.
    :returns: Whether the callback proves a successful nested Podman execution.
    """
    if probe is None:
        return False
    pod = _mapping(probe.get("pod"))
    return (
        probe.get("verified") is True
        and probe.get("action") == "APPLIED"
        and probe.get("claim") == "nested_podman_runtime_readiness"
        and probe.get("outcome") == "ready"
        and probe.get("nested_runtime_ready") is True
        and pod.get("exit_code") == 0
        and bool(pod.get("image_id"))
    )


def _probe_markers_verified(probe: Optional[JSONObject]) -> bool:
    """Re-evaluate reported marker rows through the production marker parser.

    :param probe: Sole RunPodmanProbe result, or None when missing or ambiguous.
    :returns: Whether every row exactly matches the production PASS evidence.
    """
    rows = probe.get("rows") if probe is not None else None
    row_list = rows if isinstance(rows, list) else []
    try:
        marker_log = "\n".join(
            f"{MARKER_PREFIX}|{json_string(row['check'])}|"
            f"{json_string(row['observed'])}"
            for row in row_list
            if isinstance(row, Mapping)
        )
        marker_evidence = parse_probe_markers(marker_log)
    except (KeyError, TypeError, ValueError):
        return False
    return marker_evidence.verified is True and list(marker_evidence.rows) == row_list


def _object_identity(value: JSONValue) -> Optional[tuple[str, str, str]]:
    """Read one exact Kubernetes kind, name, and namespace.

    :param value: Schema-validated Kubernetes resource evidence.
    :returns: Exact resource identity, or None when incomplete.
    """
    if not isinstance(value, Mapping):
        return None
    kind, name, namespace = (
        value.get("kind"),
        value.get("name"),
        value.get("namespace"),
    )
    if (
        not isinstance(kind, str)
        or not kind
        or not isinstance(name, str)
        or not name
        or not isinstance(namespace, str)
    ):
        return None
    return kind, name, namespace


def _cleanup_identity(value: JSONValue) -> Optional[tuple[str, str, str]]:
    """Require one absent PASS resource and return its exact identity.

    :param value: Schema-validated cleanup resource object.
    :returns: Exact resource identity, or None when not proven absent.
    """
    identity = _object_identity(value)
    if (
        not isinstance(value, Mapping)
        or identity is None
        or value.get("status") != PASS
        or value.get("absent") is not True
    ):
        return None
    return identity


def _expected_probe_cleanup(
    records: Sequence[JSONValue],
) -> Optional[tuple[set[tuple[str, str, str]], str]]:
    """Derive cleanup identities only from resources callbacks say they own.

    :param records: Schema-validated callback results from the installed command.
    :returns: Expected exact identities and run namespace, or None if ambiguous.
    """
    scope = _callback_record(records, "OpenProbeNamespace")
    access = _callback_record(records, "EnsureSCCAccess")
    probe = _callback_record(records, "RunPodmanProbe")
    if scope is None or access is None or probe is None:
        return None
    namespace = scope.get("namespace")
    job = _mapping(probe.get("job"))
    if (
        not isinstance(namespace, str)
        or not namespace
        or probe.get("namespace") != namespace
        or not isinstance(job.get("name"), str)
        or not job.get("name")
    ):
        return None
    expected = {("Job", str(job["name"]), namespace)}
    owns_namespace = scope.get("owns_namespace")
    if owns_namespace is True:
        expected.add(("Namespace", namespace, ""))
    elif owns_namespace is not False:
        return None
    permission_source = access.get("permission_source")
    if permission_source == "temporary_role_binding":
        binding_record = _mapping(access.get("role_binding"))
        binding = _object_identity(binding_record)
        if (
            binding is None
            or binding[0] != "RoleBinding"
            or binding[2] != namespace
            or binding_record.get("action") != "APPLIED"
        ):
            return None
        expected.add(binding)
    elif permission_source not in {"existing", "not_applicable"}:
        return None
    return expected, namespace


def _probe_cleanup_verified(records: Sequence[JSONValue], cleanup: JSONObject) -> bool:
    """Match every owned probe resource to a successful absence read-back.

    :param records: Schema-validated callback results declaring resource ownership.
    :param cleanup: Final cleanup report emitted after reverse callback cleanup.
    :returns: Whether cleanup proves exactly the resources owned by this run absent.
    """
    resources = cleanup.get("resources")
    resource_list = resources if isinstance(resources, list) else []
    expected = _expected_probe_cleanup(records)
    identities = [_cleanup_identity(item) for item in resource_list]
    if (
        cleanup.get("status") != PASS
        or cleanup.get("failures") != []
        or expected is None
        or not resource_list
        or any(identity is None for identity in identities)
    ):
        return False
    expected_identities, namespace = expected
    observed = {identity for identity in identities if identity is not None}
    configmaps = {
        identity
        for identity in observed
        if identity[0] == "ConfigMap" and identity[2] == namespace
    }
    return (
        len(observed) == len(resource_list)
        and len(configmaps) == 1
        and observed == expected_identities | configmaps
    )


def _check_image_build_readiness_receipt(
    name: str,
    receipt: JSONObject,
    digest: str,
    review: AcceptanceReview,
) -> MutableSequence[str]:
    """Validate one installed Podman readiness result and its API read-backs.

    :param name: Receipt file name prefixed to each reported problem.
    :param receipt: Parsed image-build readiness result from the installed command.
    :param digest: Expected functional digest of the candidate runtime and schemas.
    :param review: Current review supplying freshness settings and schema validator.
    :returns: Problems proving a schema, runtime, read-back, or cleanup failure.
    :raises RecursionError: If receipt containers exceed recursive validation limits.
    """  # noqa: DOC502 - Shared validators propagate recursion failures.
    problems = _check_common(name, receipt, digest, review.now, review.max_age_days)
    try:
        review.validate_receipt_schema(receipt, IMAGE_BUILD_READINESS_SCHEMA)
    except (
        KeyError,
        OSError,
        SchemaError,
        SpecificationError,
        TypeError,
        ValidationError,
        ValueError,
    ):
        problems.append(f"{name}:result_schema_invalid")
        return problems

    problems.extend(f"{name}:{reason}" for reason in _check_source_revision(receipt))
    records = receipt.get("records")
    record_list = records if isinstance(records, list) else []
    summary = _mapping(receipt.get("summary"))
    if (
        receipt.get("operation") != "probe"
        or receipt.get("errors") != []
        or summary.get("error_count") != 0
        or summary.get("record_count") != len(record_list)
    ):
        problems.append(f"{name}:execution_readback_unproven")
    probe = _callback_record(record_list, "RunPodmanProbe")
    if not _probe_runtime_verified(probe):
        problems.append(f"{name}:runtime_readback_unproven")
    if not _probe_markers_verified(probe):
        problems.append(f"{name}:runtime_checks_incomplete")
    if not _probe_cleanup_verified(record_list, _mapping(receipt.get("cleanup"))):
        problems.append(f"{name}:cleanup_unproven")
    return problems


def _check_receipt(
    name: str,
    receipt: JSONObject,
    digest: str,
    now: datetime,
    max_age_days: int,
) -> MutableSequence[str]:
    """Validate the initial full live access receipt and its live read-backs.

    The gate binds GitLab and Kubernetes proof to the candidate runtime. It does
    not read this repository's branch protection: the GitHub surface of the
    receipt is tolerated but never required, because repository merge policy
    lives in GitHub and the workflow, not in the skill's target file.

    :param name: Receipt file name prefixed to each reported problem.
    :param receipt: Parsed full live access receipt to inspect.
    :param digest: Expected functional digest of the candidate runtime and schemas.
    :param now: Reference time used for receipt freshness.
    :param max_age_days: Maximum accepted receipt age in whole days.
    :returns: Mutable problem list for missing identity, target, or live proof.
    :raises TypeError: If a nested readback has an incompatible type or now is naive
        while receipt timestamps are timezone-aware.
    :raises RecursionError: If caller-supplied cyclic data exceeds redaction nesting.
    """  # noqa: DOC502 - Shared validators propagate failures.
    problems = _check_common(name, receipt, digest, now, max_age_days)
    if receipt.get(KIND_FIELD) != RECEIPT_KIND:
        problems.append(f"{name}:kind_unexpected")
    revision = _mapping(_mapping(receipt.get(SKILL_FIELD)).get(REVISION_FIELD))
    tested_revision = receipt.get(TESTED_REVISION_FIELD)
    if (
        not isinstance(revision, dict)
        or revision.get("verified") is not True
        or not isinstance(tested_revision, str)
        or re.fullmatch(r"[0-9a-f]{40}", tested_revision) is None
        or revision.get("value") != tested_revision
    ):
        problems.append(f"{name}:tested_revision_unverified")
    if not receipt.get(EXECUTION_HOST_FIELD):
        problems.append(f"{name}:execution_host_missing")
    surfaces = _mapping(receipt.get("surfaces"))
    sources = _mapping(receipt.get("credential_sources"))
    targets = _mapping(receipt.get("targets"))
    for surface in GATE_SURFACES:
        observed = _mapping(surfaces.get(surface))
        if not observed.get("identity"):
            problems.append(f"{name}:identity_missing:{surface}")
        if observed.get("status") != PASS:
            problems.append(f"{name}:surface_not_pass:{surface}")
        source = sources.get(surface)
        if not source or observed.get("credential_source") != source:
            problems.append(f"{name}:credential_source_mismatch:{surface}")
        target = targets.get(surface)
        if surface == KUBERNETES_AUTHORITY:
            cluster = _mapping(target)
            if not cluster.get("context") or not cluster.get("server"):
                problems.append(f"{name}:surface_target_missing:{surface}")
            target = f"{cluster.get('context')} -> {cluster.get('server')}"
        if not target or observed.get("target") != target:
            problems.append(f"{name}:surface_target_mismatch:{surface}")

    live = _mapping(receipt.get("live_checks"))
    for required in REQUIRED_LIVE_CHECKS:
        check = live.get(required)
        if check is None:
            problems.append(f"{name}:live_check_missing:{required}")
        elif not isinstance(check, dict):
            problems.append(f"{name}:live_check_invalid:{required}")
        elif check.get("access_proven") is not True:
            problems.append(f"{name}:live_check_unproven:{required}")
        if isinstance(check, dict) and (
            check.get("status") not in {PASS, PARTIAL}
            or not isinstance(check.get("readback_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", check["readback_sha256"]) is None
        ):
            problems.append(f"{name}:live_readback_missing:{required}")
    job = _mapping(live.get("gitlab_job"))
    readback = job.get("job_readback")
    if not job.get("job_url"):
        problems.append(f"{name}:job_target_missing")
    if (
        not isinstance(readback, dict)
        or any(
            type(readback.get(field)) is not int or readback[field] <= 0
            for field in ("job_id", "pipeline_id", "runner_id")
        )
        or (
            type(_mapping(readback).get("trace_line_count")) is not int
            or readback["trace_line_count"] < 0
        )
    ):
        problems.append(f"{name}:job_readback_missing")
    if not _mapping(live.get("ceph_cluster")).get("namespace"):
        problems.append(f"{name}:ceph_namespace_missing")
    if receipt.get("blocking_live_checks"):
        problems.append(f"{name}:live_checks_blocking")
    return problems


def _gitlab_context(receipt: JSONObject) -> JSONObject:
    """Extract host, identity, credential, and target context from access proof.

    :param receipt: Initial GitLab access receipt with target and identity fields.
    :returns: Expected runtime context for matching later GitLab receipts.
    """
    target = _mapping(receipt.get("target"))
    identity = _mapping(receipt.get("identity"))
    return {
        EXECUTION_HOST_FIELD: receipt.get(EXECUTION_HOST_FIELD),
        "origin": receipt.get("origin"),
        "username": identity.get("username"),
        "identity_id": identity.get("id"),
        "target_kind": target.get("kind"),
        "target_id": target.get("id"),
        "target_path": target.get("full_path"),
        "credential_source": receipt.get("credential_source"),
        "credential_digest": receipt.get("credential_digest"),
    }


def _matches_context(receipt: JSONObject, context: JSONObject) -> bool:
    """Match an operation receipt to an exact access host and target.

    :param receipt: GitLab operation receipt carrying verified target details.
    :param context: Host, origin, and target identity from an access receipt.
    :returns: True when the operation's host, origin, and target all match.
    """
    target = _mapping(receipt.get("verified_target"))
    return (
        receipt.get(EXECUTION_HOST_FIELD) == context.get(EXECUTION_HOST_FIELD)
        and receipt.get("origin") == context.get("origin")
        and target.get("kind") == context.get("target_kind")
        and target.get("id") == context.get("target_id")
        and target.get("full_path") == context.get("target_path")
    )


def _check_gitlab_receipt(
    name: str,
    receipt: JSONObject,
    required: JSONObject,
    digest: str,
    now: datetime,
    max_age_days: int,
) -> MutableSequence[str]:
    """Validate one GitLab receipt against selected access and operation proof.

    :param name: Receipt file name prefixed to each reported problem.
    :param receipt: Parsed GitLab access, read, or mutation receipt.
    :param required: Expected host, credential, target, kind, and operation fields.
    :param digest: Expected functional digest of the candidate runtime and schemas.
    :param now: Reference time used for receipt freshness.
    :param max_age_days: Maximum accepted receipt age in whole days.
    :returns: Mutable problem list for context or read-back mismatch.
    :raises KeyError: If the required context lacks its kind field.
    :raises TypeError: If nested evidence has an incompatible type or now is naive
        while receipt timestamps are timezone-aware.
    :raises RecursionError: If caller-supplied cyclic data exceeds redaction nesting.
    """  # noqa: DOC502 - Context indexing and shared validators propagate failures.
    problems = _check_common(name, receipt, digest, now, max_age_days)
    kind = required[KIND_FIELD]
    operation = required.get("operation") if kind != "gitlab_access" else None
    if (
        kind not in GITLAB_RECEIPT_KINDS
        and not is_gitlab_combo_operation(kind, operation)
    ) or receipt.get(KIND_FIELD) != kind:
        problems.append(f"{name}:kind_unexpected")
    for field in (EXECUTION_HOST_FIELD, "origin"):
        if receipt.get(field) != required.get(field):
            problems.append(f"{name}:{field}_mismatch")
    identity = _mapping(receipt.get("identity"))
    if identity.get("username") != required.get("username") or identity.get(
        "id"
    ) != required.get("identity_id"):
        problems.append(f"{name}:identity_mismatch")
    if any(
        receipt.get(field) != required.get(field)
        for field in ("credential_source", "credential_digest")
    ):
        problems.append(f"{name}:credential_context_mismatch")
    if not receipt.get("credential_source") or not receipt.get("credential_digest"):
        problems.append(f"{name}:credential_source_unresolved")
    if not receipt.get("target_source"):
        problems.append(f"{name}:target_source_unresolved")
    target = _mapping(
        receipt.get("target")
        if kind == "gitlab_access"
        else receipt.get("verified_target")
    )
    if (
        target.get("kind") != required.get("target_kind")
        or target.get("id") != required.get("target_id")
        or target.get("full_path") != required.get("target_path")
    ):
        problems.append(f"{name}:target_mismatch")
    readback = receipt.get("readback")
    if kind == "gitlab_access":
        if not {"identity_read", "target_read"} <= set(
            json_strings(receipt.get("observed_capability") or [])
        ):
            problems.append(f"{name}:access_readback_missing")
    elif (kind, operation) in READ_ONLY_GITLAB_OPERATIONS:
        problems.extend(_check_gitlab_read_receipt(name, receipt, required))
    elif (
        kind == "gitlab_branch_protection"
        and isinstance(operation, str)
        and operation in BRANCH_PROTECTION_READ_OPERATIONS
    ):
        problems.extend(
            _check_scoped_gitlab_read_receipt(
                name,
                receipt,
                required,
                presence_field="protected",
                resource_field="rule",
                prefix="branch_protection",
            )
        )
    elif (
        kind == VARIABLE_KIND
        and isinstance(operation, str)
        and operation in VARIABLE_READ_OPERATIONS
    ):
        problems.extend(
            _check_scoped_gitlab_read_receipt(
                name,
                receipt,
                required,
                presence_field="present",
                resource_field="variable",
                prefix="variable",
            )
        )
    elif is_resource_read_operation(kind, operation) or (
        isinstance(operation, str) and (kind, operation) in GITLAB_COMBO_READ_OPERATIONS
    ):
        records = receipt.get("records")
        summary = receipt.get("summary")
        if (
            receipt.get("phase") != "READ"
            or receipt.get("mutated") is not False
            or receipt.get("operation") != operation
            or receipt.get("result_action") is not None
            or not isinstance(readback, dict)
            or readback.get("verified") is not True
            or readback.get("target_id") != required.get("target_id")
            or not isinstance(records, list)
            or readback.get("record_count") != len(records)
            or not isinstance(readback.get("truncated"), bool)
            or not isinstance(summary, dict)
            or summary.get("record_count") != len(records)
            or receipt.get("errors")
        ):
            problems.append(f"{name}:operation_readback_missing")
        elif (
            is_resource_read_operation(kind, operation)
            and operation == "get"
            and not _resource_read_get_verified(kind, receipt, readback, records)
        ):
            problems.append(f"{name}:resource_read_get_mismatch")
        elif (
            isinstance(operation, str)
            and (kind, operation) in GITLAB_COMBO_READ_OPERATIONS
            and not _combo_read_selector_verified(kind, operation, receipt, records)
        ):
            problems.append(f"{name}:combo_read_selector_mismatch")
    elif (
        receipt.get("phase") != "APPLY"
        or receipt.get("mutated") is not (required.get("result_action") == APPLIED)
        or receipt.get("operation") != operation
        or receipt.get("result_action") != required.get("result_action")
        or not isinstance(readback, dict)
        or readback.get("verified") is not True
        or readback.get("action") != required.get("result_action")
        or receipt.get("errors")
    ):
        problems.append(f"{name}:operation_readback_missing")
    if (
        kind == "gitlab_runner"
        and required.get("operation") == "create"
        and required.get("result_action") == APPLIED
        and not _runner_smoke_cleanup_verified(receipt, required, now, max_age_days)
    ):
        problems.append(f"{name}:runner_smoke_cleanup_unproven")
    if (
        kind == "gitlab_runner"
        and operation == "delete"
        and not _runner_delete_readback_verified(receipt, required)
    ):
        problems.append(f"{name}:runner_delete_readback_unproven")
    if (
        kind == "gitlab_runner"
        and isinstance(operation, str)
        and operation in RUNNER_CONTROLS
        and not _runner_control_readback_verified(receipt, operation, required)
    ):
        problems.append(f"{name}:runner_control_readback_unproven")
    if (
        kind == VARIABLE_KIND
        and operation == VariableOperation.UPDATE
        and not _variable_update_readback_verified(receipt, required)
    ):
        problems.append(f"{name}:variable_update_readback_unproven")
    return problems


def _resource_read_get_verified(
    kind: str,
    receipt: JSONObject,
    readback: Mapping[str, JSONValue],
    records: Sequence[object],
) -> bool:
    """Verify single-record read-back and plan resource identity for resource ``get``.

    :param kind: Resource receipt kind (MR, issue, milestone, or wiki).
    :param receipt: Parsed resource read receipt.
    :param readback: Validated read-back object from the receipt.
    :param records: Validated records list from the receipt.
    :returns: Whether ``records`` contains exactly the single planned resource.
    """
    plan = _mapping(receipt.get("plan"))
    id_field = RESOURCE_READ_ID_FIELDS.get(kind)
    expected_id = plan.get("resource_id")
    if (
        id_field is None
        or plan.get("operation") != "get"
        or expected_id is None
        or isinstance(expected_id, bool)
        or readback.get("truncated") is not False
        or len(records) != 1
    ):
        return False
    record = records[0]
    if not isinstance(record, Mapping):
        return False
    observed_id = record.get(id_field)
    return type(observed_id) is type(expected_id) and observed_id == expected_id


def _combo_read_selector_verified(
    kind: str,
    operation: str,
    receipt: JSONObject,
    records: Sequence[object],
) -> bool:
    """Verify single-record combo read-back matches ``plan`` operation and ``resource_id``.

    :param kind: Combo receipt kind (pipeline, job, or merge request).
    :param operation: Combo read verb (``trace``, ``triage``, or ``audit``).
    :param receipt: Parsed combo read receipt.
    :param records: Validated records list from the receipt.
    :returns: Whether the returned single record matches the planned selector.
    """
    if "plan" not in receipt:
        return True
    plan = _mapping(receipt.get("plan"))
    if plan.get("operation") != operation:
        return False
    expected_id = plan.get("resource_id")
    if expected_id is None:
        return (kind, operation) != (KIND_GITLAB_JOB, OP_TRACE)
    if isinstance(expected_id, bool) or len(records) != 1:
        return False
    record = records[0]
    if not isinstance(record, Mapping):
        return False
    if (kind, operation) == (KIND_GITLAB_JOB, OP_TRACE):
        observed_id = record.get("job_id")
    elif (kind, operation) == (KIND_GITLAB_PIPELINE, OP_TRIAGE):
        pipeline = record.get("pipeline")
        observed_id = pipeline.get("id") if isinstance(pipeline, Mapping) else None
    elif (kind, operation) == (KIND_GITLAB_MERGE_REQUEST, OP_AUDIT):
        mr = record.get("mr")
        observed_id = mr.get("iid") if isinstance(mr, Mapping) else None
    else:
        return True
    return type(observed_id) is type(expected_id) and observed_id == expected_id


def _runner_control_readback_verified(
    receipt: JSONObject, operation: str, required: JSONObject
) -> bool:
    """Verify the exact runner, target, and requested field transition.

    :param receipt: Runner control apply or no-op receipt.
    :param operation: Selected control verb.
    :param required: Authenticated project and expected action.
    :returns: Whether before, desired, and observed fields prove the action.
    :raises TypeError: Tag evidence does not contain a valid string sequence.
    """  # noqa: DOC502 - The shared JSON tag reader rejects malformed values.
    plan = _mapping(receipt.get("plan"))
    control = _mapping(plan.get("runner_control"))
    observed = _mapping(receipt.get("readback"))
    runner_id = control.get("runner_id")
    project_id = control.get("project_id")
    before = _mapping(control.get("before"))
    desired = _mapping(control.get("desired"))
    field = RUNNER_CONTROLS[operation]
    changed = {
        key
        for key in before.keys() | desired.keys()
        if before.get(key) != desired.get(key)
    }
    action = required.get("result_action")
    projects = before.get("project_ids")
    if (
        type(runner_id) is not int
        or runner_id <= 0
        or runner_id != plan.get("resource_id")
        or runner_id != observed.get("id")
        or type(project_id) is not int
        or project_id <= 0
        or project_id != required.get("target_id")
        or required.get("target_kind") != "project"
        or plan.get("target_kind") != "project"
        or plan.get("operation") != operation
        or receipt.get("plan_digest") != runner_control_plan_digest(receipt, plan)
        or plan.get("plan_digest") != receipt["plan_digest"]
        or plan.get("confirmation_ready") is not True
        or receipt.get("records") != [observed]
        or observed.get("runner_control") != control
        or observed.get("observed") != desired
        or action not in (APPLIED, NO_OP)
        or observed.get("mutated") is not (action == APPLIED)
        or not isinstance(projects, list)
        or project_id not in projects
        or changed != ({field} if action == APPLIED else set())
    ):
        return False
    if operation == "bind-project":
        return projects == [project_id] and desired.get(field) is True
    if operation == "set-name":
        value = desired.get(field)
        return isinstance(value, str) and bool(value.strip())
    if operation == "rename-tag" and action == APPLIED:
        old = set(json_strings(before.get(field)))
        new = set(json_strings(desired.get(field)))
        return len(old - new) == 1 and len(new - old) <= 1
    return True


def _variable_update_readback_verified(
    receipt: JSONObject, required: JSONObject
) -> bool:
    """Verify the confirmed variable snapshot, preserved attributes, and SHA transition.

    :param receipt: Project CI/CD variable ``update`` apply or no-op receipt.
    :param required: Authenticated project context and expected result action.
    :returns: Whether before, desired, and observed snapshots prove the update.
    """
    plan = _mapping(receipt.get("plan"))
    snap = _mapping(plan.get("variable"))
    readback = _mapping(receipt.get("readback"))
    before = _mapping(snap.get("before"))
    desired = _mapping(snap.get("desired"))
    observed = _mapping(readback.get("observed"))
    project_id = snap.get("project_id")
    key = snap.get("key")
    scope = snap.get("environment_scope")
    action = required.get("result_action")
    preserved_fields = (
        "key",
        "variable_type",
        "protected",
        "masked",
        "raw",
        "environment_scope",
        "description",
    )
    if (
        type(project_id) is not int
        or project_id <= 0
        or project_id != required.get("target_id")
        or required.get("target_kind") != "project"
        or plan.get("target_kind") != "project"
        or plan.get("operation") != VariableOperation.UPDATE
        or plan.get("confirmation_ready") is not True
        or plan.get("plan_digest") != receipt.get("plan_digest")
        or not isinstance(key, str)
        or not key
        or plan.get("resource_id") != key
        or readback.get("key") != key
        or not isinstance(scope, str)
        or not scope
        or readback.get("environment_scope") != scope
        or before.get("key") != key
        or before.get("environment_scope") != scope
        or receipt.get("records") != [readback]
        or readback.get("variable") != snap
        or observed != desired
        or action not in (APPLIED, NO_OP)
        or readback.get("mutated") is not (action == APPLIED)
        or any(before.get(field) != desired.get(field) for field in preserved_fields)
    ):
        return False
    before_sha = before.get("value_sha256")
    desired_sha = desired.get("value_sha256")
    if not isinstance(before_sha, str) or not isinstance(desired_sha, str):
        return False
    return (
        (before_sha != desired_sha)
        if action == APPLIED
        else (before_sha == desired_sha)
    )


def _check_scoped_gitlab_read_receipt(
    name: str,
    receipt: JSONObject,
    required: JSONObject,
    *,
    presence_field: str,
    resource_field: str,
    prefix: str,
) -> Sequence[str]:
    """Validate a read-only ``get`` or ``list`` receipt for a scoped GitLab resource.

    :param name: Receipt file name used in diagnostics.
    :param receipt: Parsed ``get`` or ``list`` receipt.
    :param required: Expected operation metadata.
    :param presence_field: Boolean read-back field indicating presence on ``get``.
    :param resource_field: Read-back field mirroring the single returned resource on ``get``.
    :param prefix: Diagnostic prefix identifying the capability.
    :returns: Acceptance problems for this scoped read receipt.
    """
    problems: MutableSequence[str] = []
    records = receipt.get("records")
    readback = receipt.get("readback")
    operation = required.get("operation")
    if (
        receipt.get(STATUS_FIELD) != PASS
        or receipt.get("phase") != "READ"
        or receipt.get("mutated") is not False
        or receipt.get("operation") != operation
        or receipt.get("result_action") is not None
        or receipt.get("errors")
        or not isinstance(records, list)
        or not isinstance(readback, dict)
        or readback.get("verified") is not True
        or readback.get("project_id") != required.get("target_id")
    ):
        problems.append(f"{name}:read_operation_readback_missing")
        return problems
    if operation == VariableOperation.LIST and readback.get("count") != len(records):
        problems.append(f"{name}:{prefix}_list_count_mismatch")
    if operation == VariableOperation.GET:
        present = readback.get(presence_field)
        expected_resource = records[0] if present and len(records) == 1 else None
        plan = _mapping(receipt.get("plan"))
        if (
            not isinstance(present, bool)
            or (present and len(records) != 1)
            or (not present and records)
            or readback.get("count") != len(records)
            or readback.get(resource_field) != expected_resource
            or (
                prefix == "variable"
                and (
                    readback.get("key") != plan.get("resource_id")
                    or (
                        isinstance(expected_resource, Mapping)
                        and (
                            expected_resource.get("key") != readback.get("key")
                            or expected_resource.get("environment_scope")
                            != readback.get("environment_scope")
                        )
                    )
                )
            )
        ):
            problems.append(f"{name}:{prefix}_get_readback_mismatch")
    return problems


def _check_gitlab_read_receipt(
    name: str, receipt: JSONObject, required: JSONObject
) -> Sequence[str]:
    """Validate a live read receipt that must not mutate GitLab.

    :param name: Receipt file name used in diagnostics.
    :param receipt: Parsed receipt object.
    :param required: Expected operation and target entry.
    :returns: Acceptance problems for this read receipt.
    """
    problems: MutableSequence[str] = []
    records = receipt.get("records")
    readback = receipt.get("readback")
    if (
        receipt.get(STATUS_FIELD) != PASS
        or receipt.get("phase") != "READ"
        or receipt.get("mutated") is not False
        or receipt.get("operation") != required.get("operation")
        or receipt.get("result_action") is not None
        or receipt.get("errors")
        or not isinstance(records, list)
        or not records
        or not isinstance(readback, dict)
        or readback.get("verified") is not True
        or readback.get("record_count") != len(records)
    ):
        problems.append(f"{name}:read_operation_readback_missing")
    if required.get("operation") == "get" and (
        not isinstance(records, list) or len(records) != 1
    ):
        problems.append(f"{name}:runner_get_cardinality_unexpected")
    if isinstance(records, list) and any(
        not isinstance(record, dict)
        or type(record.get("id")) is not int
        or record["id"] <= 0
        for record in records
    ):
        problems.append(f"{name}:runner_record_identity_missing")
    return problems


def _runner_delete_readback_verified(receipt: JSONObject, required: JSONObject) -> bool:
    """Check delete-specific before/action/absence evidence.

    :param receipt: Parsed runner delete receipt.
    :param required: Expected delete operation and result action.
    :returns: ``True`` when delete read-back proves the declared result.
    """
    record = receipt.get("readback")
    records = receipt.get("records")
    plan = receipt.get("plan")
    if (
        not isinstance(record, dict)
        or not isinstance(records, list)
        or records != [record]
        or not isinstance(plan, dict)
        or record.get("action") != required.get("result_action")
        or record.get("verified") is not True
        or record.get("id") != plan.get("resource_id")
        or type(record.get("id")) is not int
        or record["id"] <= 0
    ):
        return False
    after = record.get("after")
    if (
        not isinstance(after, dict)
        or after.get("global_get_status") != 404
        or after.get("scoped_absent") is not True
        or after.get("write_error") not in (None, "")
    ):
        return False
    before = record.get("before")
    snapshot = plan.get("runner_snapshot")
    if required.get("result_action") == "APPLIED":
        return (
            record.get("mutated") is True
            and isinstance(before, dict)
            and before.get("id") == record["id"]
            and isinstance(snapshot, dict)
            and snapshot.get("id") == record["id"]
            and snapshot.get("present") is True
        )
    return (
        record.get("mutated") is False
        and before is None
        and isinstance(snapshot, dict)
        and snapshot.get("id") == record["id"]
        and snapshot.get("present") is False
    )


def _smoke_cleanup_matches_execution(
    receipt: JSONObject,
    cleanup: JSONObject,
    now: datetime,
    max_age_days: int,
) -> bool:
    """Bind independent smoke cleanup to its execution identity and time window.

    :param receipt: Original execution whose objects the smoke caller removes.
    :param cleanup: Independently observed cleanup supplement.
    :param now: Reference time for future-date and age checks.
    :param max_age_days: Existing maximum accepted receipt age.
    :returns: Whether cleanup belongs to this execution and follows it within the window.
    :raises TypeError: Datetime comparisons reject mixed timezone awareness.
    """
    captured = _parse_time(cleanup.get(CAPTURED_AT_FIELD))
    executed = _parse_time(receipt.get(CAPTURED_AT_FIELD))
    skill = _mapping(receipt.get(SKILL_FIELD))
    revision = _mapping(skill.get(REVISION_FIELD))
    return (
        cleanup.get(STATUS_FIELD) == PASS
        and cleanup.get(EXECUTION_HOST_FIELD) == receipt.get(EXECUTION_HOST_FIELD)
        and cleanup.get(SKILL_DIGEST_FIELD) == skill.get(DIGEST_VALUE_KEY)
        and revision.get("verified") is True
        and isinstance(revision.get("value"), str)
        and bool(revision["value"])
        and cleanup.get(TESTED_REVISION_FIELD) == revision["value"]
        and captured is not None
        and executed is not None
        and executed <= captured <= now
        and (now - captured).days <= max_age_days
    )


def _mirror_smoke_cleanup_verified(
    applied: JSONObject,
    noop: JSONObject,
    now: datetime,
    max_age_days: int,
) -> bool:
    """Require exact run-owned mirror and destination removal with repeat absence.

    :param applied: Original creation receipt retaining its before-state and ownership.
    :param noop: Subsequent execution with the caller's independent cleanup supplement.
    :param now: Reference time for cleanup freshness checks.
    :param max_age_days: Existing maximum accepted receipt age.
    :returns: Whether only the created objects were removed and the source was retained.
    :raises TypeError: Datetime comparisons reject mixed timezone awareness.
    """
    cleanup = _mapping(noop.get(SMOKE_CLEANUP_FIELD))
    records = applied.get(MirrorReceiptField.RECORDS)
    if not isinstance(records, list) or len(records) != 1:
        return False
    record = _mapping(records[0])
    created = _mapping(record.get(MirrorReceiptField.CREATED))
    mirror = _mapping(record.get(MirrorReceiptField.MIRROR))
    record_before = _mapping(record.get(MirrorReceiptField.BEFORE))
    before = _mapping(cleanup.get(BEFORE_FIELD))
    deletion = _mapping(cleanup.get(DELETE_FIELD))
    if (
        cleanup.get(KIND_FIELD) != MIRROR_CLEANUP_KIND
        or not _smoke_cleanup_matches_execution(noop, cleanup, now, max_age_days)
        or created.get(MirrorReceiptField.REPOSITORY) is not True
        or created.get(MirrorReceiptField.MIRROR) is not True
        or record_before.get(MirrorReceiptField.MIRROR) is not None
        or record.get(MirrorReceiptField.REPLACEMENT_REQUIRED) is not False
        or before.get(SOURCE_FIELD) != record.get(MirrorReceiptField.SOURCE)
        or before.get(DESTINATION_FIELD) != record.get(MirrorReceiptField.DESTINATION)
        or before.get(MIRROR_ID_FIELD) != mirror.get(MirrorField.ID)
        or deletion.get(MIRROR_HTTP_STATUS_FIELD) != HTTPStatus.NO_CONTENT
        or deletion.get(DESTINATION_HTTP_STATUS_FIELD) != HTTPStatus.NO_CONTENT
        or _mapping(cleanup.get(REPEAT_FIELD)).get(MUTATED_FIELD) is not False
    ):
        return False
    return all(
        observed.get(SOURCE_FIELD) == record.get(MirrorReceiptField.SOURCE)
        and observed.get(MIRROR_ABSENT_FIELD) is True
        and observed.get(DESTINATION_HTTP_STATUS_FIELD) == HTTPStatus.NOT_FOUND
        and observed.get(DESTINATION_ID_HTTP_STATUS_FIELD) == HTTPStatus.NOT_FOUND
        for observed in (
            _mapping(cleanup.get(AFTER_FIELD)),
            _mapping(cleanup.get(REPEAT_FIELD)),
        )
    )


def _runner_smoke_cleanup_verified(
    receipt: JSONObject,
    required: JSONObject,
    now: datetime,
    max_age_days: int,
) -> bool:
    """Verify a disposable runner's deletion and independent absence read-back.

    :param receipt: Runner creation receipt containing smoke cleanup evidence.
    :param required: Expected project target identity from setup access.
    :param now: Reference time bounding cleanup receipt freshness.
    :param max_age_days: Maximum accepted cleanup receipt age in whole days.
    :returns: True only when the exact created runner is absent afterward.
    :raises TypeError: If now is naive while receipt timestamps are timezone-aware.
    """  # noqa: DOC502 - Datetime comparisons reject mixed timezone awareness.
    cleanup = receipt.get(SMOKE_CLEANUP_FIELD)
    if not isinstance(cleanup, dict):
        return False
    runner_id = _mapping(receipt.get("readback")).get("id")
    before = cleanup.get(BEFORE_FIELD)
    deletion = cleanup.get(DELETE_FIELD)
    after = cleanup.get(AFTER_FIELD)
    if (
        cleanup.get("schema_version") != SCHEMA_VERSION
        or cleanup.get(KIND_FIELD) != RUNNER_CLEANUP_KIND
        or not _smoke_cleanup_matches_execution(receipt, cleanup, now, max_age_days)
        or cleanup.get("origin") != receipt.get("origin")
        or cleanup.get("credential_source") != receipt.get("credential_source")
        or type(runner_id) is not int
        or runner_id <= 0
        or cleanup.get("runner_id") != runner_id
        or not isinstance(before, dict)
        or before.get("id") != runner_id
        or not isinstance(deletion, dict)
        or deletion.get("method") != "DELETE"
        or deletion.get("endpoint") != f"runners/{runner_id}"
        or deletion.get("exit_code") != 0
        or not isinstance(after, dict)
        or after.get("global_get_http_status") != HTTPStatus.NOT_FOUND
        or type(after.get("global_get_exit_code")) is not int
        or after["global_get_exit_code"] == 0
    ):
        return False
    project_ids = before.get("project_ids")
    if (
        not isinstance(project_ids, list)
        or not project_ids
        or any(
            type(project_id) is not int or project_id <= 0 for project_id in project_ids
        )
        or required.get("target_id") not in project_ids
    ):
        return False
    return all(
        after.get(f"project_{project_id}_absent") is True for project_id in project_ids
    )


def _redactor() -> Optional[Callable[[JSONObject], JSONObject]]:
    """Load the installed skill's receipt redactor for acceptance review.

    :returns: Shared object redaction function, or None when the skill library is absent.
    """
    try:
        from lib.python.core.runtime import redact_tree
    except ImportError:
        return None
    return redact_tree


def _resource_identity(receipt: JSONObject) -> Optional[tuple[str, JSONValue]]:
    """Select a stable resource identifier from an operation read-back.

    :param receipt: GitLab operation receipt with a readback object.
    :returns: First available id, iid, or slug pair, or None when absent.
    """
    readback = receipt.get("readback") or {}
    if not isinstance(readback, Mapping):
        return None
    for key in ("id", "iid", "slug"):
        if readback.get(key):
            return (key, readback[key])
    return None


SCHEMA_VALIDATOR_CACHE_MAXSIZE: Final[int] = 64


def _schema_directory_signature() -> tuple[Path, tuple[tuple[str, int, int], ...]]:
    """Snapshot installed schema paths, mtimes, and sizes for cache safety.

    :returns: Schema root directory and ordered stat tuples for every schema file.
    """
    root = schema_module.SCHEMA_DIRECTORY
    entries: list[tuple[str, int, int]] = []
    for path in sorted(root.rglob("*.schema.json")):
        stat = path.stat()
        entries.append(
            (path.relative_to(root).as_posix(), stat.st_mtime_ns, stat.st_size)
        )
    return root, tuple(entries)


@lru_cache(maxsize=SCHEMA_VALIDATOR_CACHE_MAXSIZE)
def _cached_specification_validator(
    schema_root: Path,
    directory_signature: tuple[tuple[str, int, int], ...],
    schema: str,
) -> Draft202012Validator:
    """Compile and cache one Draft 2020-12 validator bounded by LRU capacity.

    ``schema_root`` and ``directory_signature`` form the cache key so any edit,
    addition, deletion, or directory redirection invalidates cached validators.

    :param schema_root: Installed schema root directory path.
    :param directory_signature: Sorted ``(relpath, mtime_ns, size)`` tuples.
    :param schema: Relative schema path under ``ci-skills/schemas``.
    :returns: Compiled Draft 2020-12 validator for ``schema``.
    """
    del schema_root, directory_signature
    return specification_validator(schema)


class AcceptanceReview:
    """Evaluate setup, operation, and repeated-readback receipts in declared order."""

    def __init__(
        self,
        setup: Mapping[str, JSONObject],
        receipts: Mapping[str, JSONObject],
        skill_root: Path,
        now: datetime,
        max_age_days: int,
        *,
        receipt_paths: Optional[Mapping[str, Path]] = None,
    ) -> None:
        """Retain receipt views and initialize candidate-bound evaluation state.

        :param setup: Existing access receipts captured before writes, keyed by name.
        :param receipts: Setup and operation receipt objects keyed by unique name.
        :param skill_root: Candidate skill tree whose current bytes are fingerprinted.
        :param now: Timezone-aware reference time for receipt freshness.
        :param max_age_days: Declared maximum receipt age in whole days.
        :param receipt_paths: Optional mapping of receipt filenames to on-disk
            paths for verifying squash-merged carry-forward sources.
        :raises ImportError: If shared provenance code cannot be loaded.
        :raises OSError: If a candidate skill source file cannot be read.
        :raises ValueError: If the candidate source tree cannot be fingerprinted.
        """  # noqa: DOC502 - The provenance import and tree_digest propagate failures.
        from lib.python.core.provenance import functional_digest, tree_digest

        self.setup = setup
        self.receipts = receipts
        self.receipt_paths: Mapping[str, Path] = (
            dict(receipt_paths) if receipt_paths is not None else {}
        )
        self.skill_root = skill_root
        self.now = now
        self.max_age_days = max_age_days
        self.digest = tree_digest(skill_root)[DIGEST_VALUE_KEY]
        self.functional_digest = functional_digest(skill_root)
        self.problems: MutableSequence[str] = []
        self.accepted: MutableSequence[str] = []
        self.contexts: MutableSequence[JSONObject] = []
        self.access_hosts: set[str] = set()
        self.observed_operations: set[OperationKey] = set()
        self.matched_operations: MutableMapping[
            ReceiptPairKey, MutableMapping[str, tuple[str, JSONObject]]
        ] = {}
        self._head_capability_digests: dict[str, str] = {}
        self._snapshot_root_dirs: dict[str, Optional[Path]] = {}
        self._snapshot_func_digests: dict[str, Optional[str]] = {}
        self._snapshot_cap_digests: dict[tuple[str, str], Optional[str]] = {}
        self._resolved_sources: dict[
            tuple[str, int, str, str], tuple[Optional[str], Optional[str]]
        ] = {}
        self._squash_commit_hints: dict[tuple[str, str], str] = {}
        self._snapshot_tmpdir = TemporaryDirectory(
            prefix="ci-skills-acceptance-snapshots-"
        )
        weakref.finalize(self, self._snapshot_tmpdir.cleanup)

    def validate_receipt_schema(self, receipt: JSONObject, schema: str) -> None:
        """Validate one receipt against a bounded cached JSON Schema validator.

        Reuses a compiled validator across receipts and reviews whenever the
        installed schema directory signature is unchanged, and wraps raw
        ``ValidationError`` into sanitized ``SpecificationError`` matching
        ``lib.python.core.schema.validate_specification``.

        :param receipt: Receipt mapping to validate against the schema.
        :param schema: Relative schema path under ``ci-skills/schemas``.
        :raises SpecificationError: If the receipt violates the installed schema.
        """
        root, signature = _schema_directory_signature()
        validator = _cached_specification_validator(root, signature, schema)
        try:
            validator.validate(receipt)
        except ValidationError as exc:
            location = ".".join(str(part) for part in exc.path) or "document"
            raise SpecificationError(
                f"invalid_specification:{location}:{exc.validator}"
            ) from None

    def close(self) -> None:
        """Release temporary source snapshot directories allocated during review."""
        self._snapshot_tmpdir.cleanup()

    def _snapshot_root(self, revision: str) -> Optional[Path]:
        """Extract and cache ``revision`` once per review."""
        if revision in self._snapshot_root_dirs:
            return self._snapshot_root_dirs[revision]
        dest = Path(self._snapshot_tmpdir.name) / revision
        dest.mkdir(parents=True, exist_ok=True)
        if not _extract_source_snapshot(self.skill_root, revision, dest):
            self._snapshot_root_dirs[revision] = None
            return None
        self._snapshot_root_dirs[revision] = dest
        return dest

    def _source_functional_digest(self, revision: str) -> Optional[str]:
        """Compute and cache ``functional_digest`` for ``revision``."""
        if revision in self._snapshot_func_digests:
            return self._snapshot_func_digests[revision]
        from lib.python.core.provenance import functional_digest

        snapshot = self._snapshot_root(revision)
        if snapshot is None:
            self._snapshot_func_digests[revision] = None
            return None
        try:
            digest = functional_digest(snapshot)
        except (OSError, ValueError):
            digest = None
        self._snapshot_func_digests[revision] = digest
        return digest

    def _head_capability_digest(self, capability: str) -> str:
        """Compute and cache ``capability_digest`` for the candidate ``skill_root``."""
        if capability not in self._head_capability_digests:
            self._head_capability_digests[capability] = capability_digest(
                self.skill_root, capability
            )
        return self._head_capability_digests[capability]

    def _source_capability_digest(
        self, revision: str, capability: str
    ) -> Optional[str]:
        """Compute and cache ``capability_digest`` at ``revision``."""
        key = (revision, capability)
        if key in self._snapshot_cap_digests:
            return self._snapshot_cap_digests[key]
        snapshot = self._snapshot_root(revision)
        if snapshot is None:
            self._snapshot_cap_digests[key] = None
            return None
        try:
            digest = capability_digest(snapshot, capability)
        except (AcceptanceError, OSError, ValueError):
            digest = None
        self._snapshot_cap_digests[key] = digest
        return digest

    def _resolve_source_revision(
        self,
        name: str,
        receipt: JSONObject,
        revision: str,
        expected_functional_digest: str,
    ) -> tuple[Optional[str], Optional[str]]:
        """Resolve ``revision`` or the squash-merge commit that landed ``name``.

        When ``revision`` is directly reachable in git history, its exact
        ``functional_digest`` is returned without fallback (so a tampered
        receipt against an existing commit still triggers
        ``recorded_functional_digest_mismatch``). Only when ``revision`` is
        unreachable (for example, dropped after a GitHub squash-merge) is the
        commit that last landed ``self.receipt_paths[name]`` checked, requiring
        the committed receipt to equal ``receipt`` verbatim and the commit's
        ``ci-skills`` tree to produce the identical ``expected_functional_digest``.

        :param name: Receipt filename under evaluation.
        :param receipt: Parsed receipt object under evaluation.
        :param revision: Verified forty-character ``tested_revision`` from the receipt.
        :param expected_functional_digest: SHA-256 ``functional_digest`` claimed by the receipt.
        :returns: Pair of ``(resolved_revision, functional_digest)``, or ``(None, None)``
            if neither ``revision`` nor a verified squash-merge commit matches.
        """
        cache_key = (name, id(receipt), revision, expected_functional_digest)
        if cache_key in self._resolved_sources:
            return self._resolved_sources[cache_key]
        direct = self._source_functional_digest(revision)
        if direct is not None:
            resolved: tuple[Optional[str], Optional[str]] = (revision, direct)
            self._resolved_sources[cache_key] = resolved
            return resolved
        receipt_path = self.receipt_paths.get(name)
        if receipt_path is None:
            self._resolved_sources[cache_key] = (None, None)
            return None, None
        hint_key = (revision, expected_functional_digest)
        squash_rev = _squash_commit_for_receipt(
            self.skill_root,
            receipt_path,
            receipt,
            revision,
            expected_functional_digest,
            hint_commit=self._squash_commit_hints.get(hint_key),
        )
        if squash_rev is None:
            self._resolved_sources[cache_key] = (None, None)
            return None, None
        squash_digest = self._source_functional_digest(squash_rev)
        if squash_digest != expected_functional_digest:
            self._resolved_sources[cache_key] = (None, None)
            return None, None
        self._squash_commit_hints[hint_key] = squash_rev
        resolved = (squash_rev, squash_digest)
        self._resolved_sources[cache_key] = resolved
        return resolved

    def resolve_receipt_digest(
        self, name: str, receipt: JSONObject
    ) -> tuple[str, list[str]]:
        """Resolve the expected functional digest for ``receipt``, allowing safe carry-forward.

        When ``receipt.skill.functional_digest`` equals the candidate's current
        ``functional_digest``, that digest is returned directly. When they differ,
        carry-forward succeeds only if the receipt's source revision is verified,
        its ``kind`` maps to a known capability, ``receipt.skill.functional_digest``
        matches ``functional_digest(R)`` from git history (either at ``R`` itself
        or at the verified squash-merge commit that landed the receipt with the
        identical functional digest), and
        ``capability_digest(HEAD, C) == capability_digest(R, C)``. Otherwise the
        current candidate's ``functional_digest`` is returned alongside any
        specific carry-forward failure tokens so callers also preserve
        ``<name>:functional_digest_mismatch``.

        :param name: Receipt file name prefixed to each reported problem.
        :param receipt: Parsed receipt object under evaluation.
        :returns: Expected digest for ``_check_common`` and carry-forward problems.
        """
        reported = _mapping(receipt.get(SKILL_FIELD)).get(FUNCTIONAL_DIGEST_KEY)
        if (
            not isinstance(reported, str)
            or not reported
            or reported == self.functional_digest
        ):
            return self.functional_digest, []
        if _check_source_revision(receipt):
            return self.functional_digest, []
        revision = _receipt_recorded_revision(receipt)
        if revision is None:
            return self.functional_digest, []
        capability = _receipt_capability(receipt)
        if capability is None:
            return self.functional_digest, [f"{name}:capability_unknown"]
        source_revision, original_functional = self._resolve_source_revision(
            name, receipt, revision, reported
        )
        if source_revision is None or original_functional is None:
            return self.functional_digest, [f"{name}:carry_forward_source_unavailable"]
        if reported != original_functional:
            return self.functional_digest, [
                f"{name}:recorded_functional_digest_mismatch"
            ]
        try:
            head_cap = self._head_capability_digest(capability)
        except (AcceptanceError, OSError, ValueError):
            return self.functional_digest, [f"{name}:capability_digest_mismatch"]
        orig_cap = self._source_capability_digest(source_revision, capability)
        if orig_cap is None or head_cap != orig_cap:
            return self.functional_digest, [f"{name}:capability_digest_mismatch"]
        return reported, []

    def setup_receipts(self) -> None:
        """Require the full live access receipt and retain each GitLab access context.

        :raises RecursionError: If receipt containers exceed recursive redaction limits.
        """  # noqa: DOC502 - Receipt helpers propagate recursion failures.
        for name, receipt in self.setup.items():
            kind = receipt.get(KIND_FIELD)
            try:
                digest, carry_problems = self.resolve_receipt_digest(name, receipt)
                if kind == RECEIPT_KIND:
                    found = _check_receipt(
                        name,
                        receipt,
                        digest,
                        self.now,
                        self.max_age_days,
                    )
                    host = receipt.get(EXECUTION_HOST_FIELD)
                    if not isinstance(host, str):
                        found.append(f"{name}:receipt_invalid_shape")
                    elif host in self.access_hosts:
                        found.append(f"{name}:receipt_ambiguous")
                    if isinstance(host, str):
                        self.access_hosts.add(host)
                elif kind == "gitlab_access":
                    context = _gitlab_context(receipt)
                    found = _check_gitlab_receipt(
                        name,
                        receipt,
                        {**context, KIND_FIELD: kind},
                        digest,
                        self.now,
                        self.max_age_days,
                    )
                    if (
                        any(not value for value in context.values())
                        or type(context["identity_id"]) is not int
                        or context["identity_id"] <= 0
                        or type(context["target_id"]) is not int
                        or context["target_id"] <= 0
                        or receipt.get("errors")
                    ):
                        found.append(f"{name}:setup_context_incomplete")
                else:
                    found = [f"{name}:setup_kind_unexpected"]
                found.extend(carry_problems)
                found.extend(
                    f"{name}:{reason}" for reason in _check_source_revision(receipt)
                )
            except (AttributeError, KeyError, TypeError, ValueError):
                found = [f"{name}:receipt_invalid_shape"]
            self.problems.extend(found)
            if not found:
                self.accepted.append(name)
                if kind == "gitlab_access":
                    self.contexts.append(context)
                    self.observed_operations.add((kind, None, None))
        if not any(
            self.setup[name].get(KIND_FIELD) == RECEIPT_KIND for name in self.accepted
        ):
            self.problems.append("access_check:setup_missing")

    def operation_receipts(self) -> None:
        """Validate capability proof or match an operation to one setup context.

        Malformed fields contribute classified problems; accepted receipts retain
        their original bytes and must still match the candidate identity.
        """
        for name, receipt in self.receipts.items():
            if name in self.setup:
                if receipt != self.setup[name]:
                    self.problems.append(f"{name}:setup_receipt_mismatch")
                continue
            operation_key = _operation_key(receipt)
            if operation_key is None:
                self.problems.append(f"{name}:receipt_not_declared")
                continue
            kind, operation, result_action = operation_key
            if operation_key in AGENT_OPERATION_KEYS or (
                kind in {"image_build_readiness", MIRROR_KIND}
                and operation_key in REQUIRED_CAPABILITY_OPERATIONS
            ):
                try:
                    found = _check_targeted_receipt(name, receipt, self)
                except (AttributeError, KeyError, TypeError, ValueError):
                    found = [f"{name}:receipt_invalid_shape"]
                self.problems.extend(found)
                if not found:
                    if operation_key in self.observed_operations:
                        self.problems.append(f"{name}:receipt_ambiguous")
                        continue
                    self.accepted.append(name)
                    self.observed_operations.add(operation_key)
                continue
            if operation_key not in SUPPORTED_GITLAB_OPERATIONS and kind not in {
                "gitlab_repository",
                "gitlab_merge_request",
            }:
                self.problems.append(f"{name}:receipt_not_declared")
                continue
            candidates = [
                context
                for context in self.contexts
                if _matches_context(receipt, context)
            ]
            if len(candidates) != 1:
                self.problems.append(f"{name}:setup_context_missing_or_ambiguous")
                continue
            required = {
                **candidates[0],
                KIND_FIELD: kind,
                "operation": operation,
                "result_action": result_action,
            }
            try:
                found = _check_targeted_receipt(name, receipt, self, required=required)
            except (AttributeError, KeyError, TypeError, ValueError):
                found = [f"{name}:receipt_invalid_shape"]
            self.problems.extend(found)
            if not found:
                if (kind, operation) in REPEATABLE_GITLAB_OPERATIONS:
                    try:
                        pair = (
                            json_string(required[EXECUTION_HOST_FIELD]),
                            json_string(required["origin"]),
                            kind,
                            json_string(operation),
                            json_string(required["target_kind"]),
                            json_integer(required["target_id"]),
                            json_string(required["target_path"]),
                        )
                    except (KeyError, TypeError):
                        self.problems.append(f"{name}:receipt_invalid_shape")
                        continue
                    actions = self.matched_operations.setdefault(pair, {})
                    if result_action in actions:
                        self.problems.append(f"{name}:receipt_ambiguous")
                    actions[json_string(result_action)] = (name, receipt)
                self.accepted.append(name)
                self.observed_operations.add(operation_key)

    def repeated_receipts(self) -> None:
        """Require operation coverage and matching APPLIED/NO_OP resource evidence."""
        for kind, operation, action in sorted(
            (REQUIRED_GITLAB_OPERATIONS | REQUIRED_CAPABILITY_OPERATIONS)
            - self.observed_operations,
            key=lambda entry: tuple(str(value) for value in entry),
        ):
            self.problems.append(
                f"{kind}:{operation or 'check'}:{action or 'check'}:receipt_missing"
            )
        for pair, actions in self.matched_operations.items():
            if set(actions) != {"APPLIED", "NO_OP"}:
                self.problems.append(f"{pair[2]}:{pair[3]}:repeat_readback_missing")
                continue
            applied_name, applied = actions["APPLIED"]
            noop_name, noop = actions["NO_OP"]
            if (
                not applied.get("plan_digest")
                or applied.get("plan_digest") != noop.get("plan_digest")
                or not _resource_identity(applied)
                or _resource_identity(applied) != _resource_identity(noop)
                or applied.get("credential_source") != noop.get("credential_source")
                or applied.get("credential_digest") != noop.get("credential_digest")
            ):
                self.problems.append(
                    f"{applied_name}:{noop_name}:repeat_readback_mismatch"
                )

    def runner_control_receipts(self) -> None:
        """Require an ordered applied and repeat no-op pair for selected controls."""
        pairs: dict[tuple[JSONValue, ...], list[JSONObject]] = {}
        for name in self.accepted:
            receipt = self.receipts.get(name, {})
            if _operation_key(receipt) not in RUNNER_CONTROL_OPERATIONS:
                continue
            record = _mapping(receipt.get("readback"))
            key = (
                receipt["operation"],
                receipt[EXECUTION_HOST_FIELD],
                receipt["origin"],
                receipt["credential_source"],
                receipt["credential_digest"],
                _mapping(receipt.get("verified_target")).get("id"),
                record["id"],
            )
            pairs.setdefault(key, []).append(receipt)
        for key, receipts in pairs.items():
            actions = {item["result_action"]: item for item in receipts}
            if len(receipts) != 2 or set(actions) != {APPLIED, NO_OP}:
                self.problems.append(f"gitlab_runner:{key[0]}:repeat_readback_missing")
                continue
            applied, noop = actions[APPLIED], actions[NO_OP]
            applied_time = _parse_time(applied.get(CAPTURED_AT_FIELD))
            noop_time = _parse_time(noop.get(CAPTURED_AT_FIELD))
            if (
                applied_time is None
                or noop_time is None
                or applied_time >= noop_time
                or applied.get("plan_digest") == noop.get("plan_digest")
                or _mapping(applied.get("plan")).get("body_sha256")
                != _mapping(noop.get("plan")).get("body_sha256")
                or _mapping(applied.get("readback")).get("observed")
                != _mapping(noop.get("readback")).get("observed")
            ):
                self.problems.append(f"gitlab_runner:{key[0]}:repeat_readback_mismatch")

    def mirror_receipts(self) -> None:
        """Require an ordered, compatible applied/no-op pair in either mode.

        Only receipts that passed their individual validators can satisfy this
        transition. Confirmation digests may differ as observed state changes.
        """
        selected = [
            self.receipts[name]
            for name in self.accepted
            if name in self.receipts
            and self.receipts[name].get(KIND_FIELD) == MIRROR_KIND
        ]
        if not selected:
            return
        prefix = f"{MIRROR_KIND}:{MIRROR_OPERATION}:"
        actions = {
            action: [
                receipt
                for receipt in selected
                if _operation_key(receipt) == (MIRROR_KIND, MIRROR_OPERATION, action)
            ]
            for action in (MirrorOutcome.APPLIED, MirrorOutcome.NO_OP)
        }
        if len(selected) != 2 or any(len(items) != 1 for items in actions.values()):
            self.problems.append(prefix + "repeat_readback_missing")
            return
        applied = actions[MirrorOutcome.APPLIED][0]
        noop = actions[MirrorOutcome.NO_OP][0]
        record = _mapping(applied[MirrorReceiptField.RECORDS][0])
        created = _mapping(record.get(MirrorReceiptField.CREATED))
        if created.get(MirrorReceiptField.REPOSITORY) is not True:
            self.problems.append(prefix + "create_if_absent_unproven")
        if not _mirror_smoke_cleanup_verified(
            applied, noop, self.now, self.max_age_days
        ):
            self.problems.append(prefix + "smoke_cleanup_unverified")
        applied_time = _parse_time(applied.get(CAPTURED_AT_FIELD))
        noop_time = _parse_time(noop.get(CAPTURED_AT_FIELD))
        if applied_time is None or noop_time is None or applied_time >= noop_time:
            self.problems.append(prefix + "repeat_readback_order_invalid")
        try:
            self.problems.extend(
                prefix + reason for reason in check_mirror_pair(applied, noop)
            )
        except (
            KeyError,
            OSError,
            SchemaError,
            SpecificationError,
            TypeError,
            ValueError,
        ):
            self.problems.append(prefix + "mirror_pair_invalid_shape")

    def agent_receipts(self) -> None:
        """Require one complete Agent lifecycle from individually verified receipts."""
        selected = [
            self.receipts[name]
            for name in self.accepted
            if name in self.receipts
            and self.receipts[name].get(KIND_FIELD) == AGENT_KIND
        ]
        if selected:
            self.problems.extend(
                f"{AGENT_KIND}:{problem}"
                for problem in check_agent_series(selected, now=self.now)
            )

    def required_coverage(self, required_operations: Sequence[OperationKey]) -> None:
        """Require policy coverage from receipts that passed their full validators.

        :param required_operations: Nonempty validated operation keys from policy.
        """
        if not required_operations or any(
            key not in SUPPORTED_REQUIRED_OPERATIONS for key in required_operations
        ):
            self.problems.append("policy_invalid:requiredOperations")
            return
        accepted_operations: set[OperationKey] = set()
        for name in self.accepted:
            receipt = self.receipts.get(name, self.setup.get(name, {}))
            key = _operation_key(receipt)
            if key is not None:
                accepted_operations.add(key)
        for kind, operation, action in sorted(
            set(required_operations) - accepted_operations,
            key=lambda entry: tuple(str(value) for value in entry),
        ):
            self.problems.append(
                f"coverage_missing:{kind}:{operation or 'check'}:{action or 'check'}"
            )

    def result(self) -> AcceptanceResult:
        """Serialize the accumulated acceptance outcome without changing receipts.

        :returns: Existing live-acceptance envelope with sorted names and problems.
        """
        return {
            "schema_version": SCHEMA_VERSION,
            KIND_FIELD: "live_acceptance",
            STATUS_FIELD: PASS if not self.problems else BLOCKED,
            SKILL_DIGEST_FIELD: self.digest,
            FUNCTIONAL_DIGEST_KEY: self.functional_digest,
            "accepted": sorted(self.accepted),
            "problems": sorted(self.problems),
        }


def _check_chain_runner_readback(
    name: str, receipt: JSONObject, review: AcceptanceReview
) -> Sequence[str]:
    """Match delivered runner identity to an independent installed-command read.

    :param name: Chain receipt filename used in diagnostics.
    :param receipt: Delivered toolbox and runner chain result.
    :param review: Selected receipts and candidate validation settings.
    :returns: A missing or mismatched read-back diagnostic, or no problems.
    """
    reads = [
        (read_name, item)
        for read_name, item in review.receipts.items()
        if item.get(KIND_FIELD) == "gitlab_runner" and item.get("operation") == "get"
    ]
    if not reads:
        return [f"{name}:runner_get_receipt_missing"]
    access = _mapping(_mapping(receipt.get("access")).get("gitlab_runner"))
    context = _gitlab_context(access)
    records = receipt.get("records")
    created = _callback_record(
        records if isinstance(records, list) else [], "CreateRunner"
    )
    runner_id = created.get("id") if created else None
    if (
        type(runner_id) is not int
        or runner_id <= 0
        or any(not value for value in context.values())
        or _check_source_revision(access)
        or _mapping(_mapping(access.get(SKILL_FIELD)).get(REVISION_FIELD)).get("value")
        != receipt.get(TESTED_REVISION_FIELD)
    ):
        return [f"{name}:runner_get_readback_mismatch"]
    matching = 0
    for read_name, item in reads:
        digest, carry_problems = review.resolve_receipt_digest(read_name, item)
        found = _check_gitlab_receipt(
            read_name,
            item,
            {**context, KIND_FIELD: "gitlab_runner", "operation": "get"},
            digest,
            review.now,
            review.max_age_days,
        )
        found.extend(carry_problems)
        found.extend(_check_source_revision(item))
        read_records = item.get("records")
        record = (
            _mapping(read_records[0])
            if isinstance(read_records, list) and len(read_records) == 1
            else {}
        )
        if (
            not found
            and record.get("id") == runner_id
            and _mapping(item.get("plan")).get("resource_id") == runner_id
            and record.get("online") is True
            and record.get("status") == "online"
            and item.get(TESTED_REVISION_FIELD) == receipt.get(TESTED_REVISION_FIELD)
        ):
            matching += 1
    return [] if matching == 1 else [f"{name}:runner_get_readback_mismatch"]


def _check_ocp_verify_readback(name: str, receipt: JSONObject) -> Sequence[str]:
    """Bind native ISO verification to its resolved record and reader cleanup.

    :param name: Receipt filename prefixed to each reported problem.
    :param receipt: Schema-validated installed node-image verification report.
    :returns: Execution, artifact, embedded-output, or cleanup evidence failures.
    """
    records = receipt.get("records")
    records = records if isinstance(records, list) else []
    forward = [
        item
        for item in records
        if isinstance(item, Mapping) and item.get("hook") != "cleanup"
    ]
    cleanup_records = [
        item
        for item in records
        if isinstance(item, Mapping) and item.get("hook") == "cleanup"
    ]
    resolved = _mapping(_callback_record(forward, "ResolveNodeArtifactRecord"))
    verified = _mapping(_callback_record(forward, "VerifyArtifactReference"))
    staged = _mapping(_callback_record(forward, "StageToolPod"))
    readback = _mapping(receipt.get("readback"))
    record = _mapping(resolved.get("record"))
    expected = _mapping(record.get("artifact"))
    observed = _mapping(verified.get("artifact"))
    inspection = _mapping(verified.get("inspection"))
    embedded = _mapping(inspection.get("embedded_ignition"))
    summary = _mapping(receipt.get("summary"))
    problems: MutableSequence[str] = []
    if (
        receipt.get("errors") != []
        or summary.get("error_count") != 0
        or summary.get("record_count") != len(records)
        or any(row.get("verified") is not True for row in (resolved, verified, staged))
        or resolved.get("present") is not True
    ):
        problems.append(f"{name}:execution_readback_unproven")
    try:
        content_matches = (
            normalized_digest(json_string(observed["sha256"]))
            == normalized_digest(json_string(expected["sha256"]))
            and observed.get("size") == expected.get("size")
            and observed.get("path") == expected.get("path")
        )
    except (KeyError, TypeError, KubernetesError):
        content_matches = False
    if (
        not content_matches
        or record != readback.get("artifact_record")
        or resolved.get("run_id") != record.get("run_id")
        or verified.get("run_id") != record.get("run_id")
        or receipt.get("run_id") != record.get("run_id")
        or verified.get("lifetime") != record.get("lifetime")
        or receipt.get("artifact_lifetime") != record.get("lifetime")
        or receipt.get("artifact") != expected
        or observed != readback.get("artifact_live_readback")
        or observed != inspection.get("artifact")
        or observed.get("pod") != staged.get("pod")
    ):
        problems.append(f"{name}:artifact_readback_unproven")
    if not embedded or embedded != readback.get("embedded_ignition"):
        problems.append(f"{name}:embedded_readback_unproven")
    cleanup = _mapping(receipt.get("cleanup"))
    resources = cleanup.get("resources")
    resources = resources if isinstance(resources, list) else []
    stage_cleanup = _mapping(_callback_record(cleanup_records, "StageToolPod"))
    removed = stage_cleanup.get("resources")
    removed = removed if isinstance(removed, list) else []
    pod = _mapping(staged.get("pod"))
    identity = _object_identity({**pod, "kind": "Pod"})
    if (
        cleanup.get("status") != PASS
        or cleanup.get("failures") != []
        or (
            record.get("lifetime") == "caller_selected_volume"
            and (
                staged.get("reused") is not False
                or identity is None
                or identity not in {_cleanup_identity(item) for item in resources}
                or identity not in {_cleanup_identity(item) for item in removed}
            )
        )
    ):
        problems.append(f"{name}:cleanup_unproven")
    return problems


def _check_chain_delivery(name: str, receipt: JSONObject) -> Sequence[str]:
    """Verify the confirmed toolbox delivery and native runner deployment.

    :param name: Chain receipt file name used in diagnostics.
    :param receipt: Schema-validated delivery result.
    :returns: Missing or mismatched delivery evidence.
    """
    records = receipt.get("records")
    records = records if isinstance(records, list) else []
    toolbox = _mapping(_mapping(receipt.get("plan")).get("toolbox"))
    copy_mode = toolbox.get("mode") == "copy"
    source_callback = "ResolveChainPlan" if copy_mode else "HarborBuild"
    source, publish, created, deployed = (
        _mapping(_callback_record(records, callback))
        for callback in (
            source_callback,
            "HarborPush",
            "CreateRunner",
            "DeployManagerRunner",
        )
    )
    problems = []
    if any(
        item.get("verified") is not True
        for item in (source, publish, created, deployed)
    ):
        problems.append(f"{name}:delivery_readback_missing")
    image = publish.get("image")
    source_read = _mapping(_callback_record(records, "ConfirmWorkflow"))
    if (
        not isinstance(image, str)
        or deployed.get("image") != image
        or (
            (
                not _chain_copy_image_verified(
                    receipt, toolbox, source, publish, deployed
                )
                or source_read.get("image") != toolbox.get("source_image")
            )
            if copy_mode
            else source.get("digest") != publish.get("digest")
        )
    ):
        problems.append(f"{name}:delivery_image_mismatch")
    return problems


def _chain_copy_image_verified(
    receipt: JSONObject,
    toolbox: JSONObject,
    confirmation: JSONObject,
    publish: JSONObject,
    deployed: JSONObject,
) -> bool:
    """Link the plan's immutable source digest to the Harbor artifact and running Pods.

    :param receipt: Schema-validated chain result with the confirmed plan digest.
    :param toolbox: Harbor source and destination from the confirmed plan.
    :param confirmation: ResolveChainPlan execution record.
    :param publish: Independently verified Harbor publication result.
    :param deployed: Deployment result containing native running Pod image IDs.
    :returns: Whether the same SHA-256 identity is proven throughout delivery.
    """
    if (
        receipt.get("confirmable") is not True
        or receipt.get("plan_digest") != plan_digest(_mapping(receipt.get("plan")))
        or receipt["plan_digest"] != confirmation.get("plan_digest")
    ):
        return False
    source = toolbox.get("source_image")
    origin = toolbox.get("origin")
    project = toolbox.get("project")
    repository = toolbox.get("repository")
    if (
        not isinstance(source, str)
        or not isinstance(origin, str)
        or not isinstance(project, str)
        or not project
        or not isinstance(repository, str)
        or not repository
    ):
        return False
    source_repository, separator, digest = source.rpartition("@")
    try:
        authority = urlsplit(origin)
    except ValueError:
        return False
    prefix = f"{authority.netloc}/{project}/"
    expected_image = f"{prefix}{repository}@{digest}"
    pods = deployed.get("pods")
    return (
        bool(separator)
        and authority.scheme == "https"
        and bool(authority.netloc)
        and source_repository.startswith(prefix)
        and len(source_repository) > len(prefix)
        and is_registry_digest(digest)
        and publish.get("digest") == digest
        and publish.get("image") == expected_image
        and isinstance(pods, list)
        and bool(pods)
        and all(_running_pod_has_digest(item, digest) for item in pods)
    )


def _running_pod_has_digest(value: JSONValue, digest: str) -> bool:
    """Read a running Pod's native image ID independently of deployment spec.

    :param value: Pod image observation reported by the native deployment read-back.
    :param digest: Exact SHA-256 digest confirmed for publication.
    :returns: Whether the named Pod reports the confirmed digest as its image ID.
    """
    pod = _mapping(value)
    image_id = pod.get("image_id")
    name = pod.get("name")
    if not isinstance(name, str) or not name or not isinstance(image_id, str):
        return False
    _, scheme, reference = image_id.partition("://")
    return (reference if scheme else image_id).rpartition("@")[2] == digest


def _chain_smoke_cleanup_verified(
    receipt: JSONObject, review: AcceptanceReview
) -> bool:
    """Verify independent removal and repeat absence of the chain's smoke resources.

    :param receipt: Copy delivery report with an appended cleanup observation.
    :param review: Candidate validation identity and receipt freshness bounds.
    :returns: Whether the observations prove cleanup of the owned native identities.
    """
    plan = _mapping(receipt.get("plan"))
    toolbox = _mapping(plan.get("toolbox"))
    scope = _mapping(_mapping(plan.get("runner")).get("run_scope"))
    kubernetes = _mapping(plan.get("kubernetes"))
    records = receipt.get("records")
    if not isinstance(records, list):
        return False
    cleanup, created, published, scopes = (
        _mapping(_callback_record(records, callback))
        for callback in ("SmokeCleanup", "CreateRunner", "HarborPush", SCOPE_CALLBACK)
    )
    access = _mapping(_mapping(receipt.get("access")).get("gitlab_runner"))
    host = receipt.get(EXECUTION_HOST_FIELD) or access.get(EXECUTION_HOST_FIELD)
    gitlab_project = _mapping(access.get("target")).get("id")
    authorities = {
        "gitlab_origin": access.get("origin"),
        "harbor_origin": toolbox.get("origin"),
        "kubernetes_server": kubernetes.get("server"),
    }
    namespace = receipt.get("namespace")
    scopes_list = scopes.get("scopes")
    namespace_uid = _owned_manager_namespace_uid(scopes_list, namespace)
    runner_id = created.get("id")
    project = toolbox.get("project")
    repository = toolbox.get("repository")
    before = _mapping(cleanup.get(BEFORE_FIELD))
    repository_id = before.get("repository_id")
    baseline = _mapping(cleanup.get("preflight"))
    if (
        not host
        or any(
            not isinstance(value, str) or not value or cleanup.get(key) != value
            for key, value in authorities.items()
        )
        or type(gitlab_project) is not int
        or gitlab_project <= 0
        or cleanup.get("gitlab_project_id") != gitlab_project
        or not _smoke_cleanup_matches_execution(
            {**receipt, EXECUTION_HOST_FIELD: host},
            cleanup,
            review.now,
            review.max_age_days,
        )
        or created.get("action") != APPLIED
        or created.get(MUTATED_FIELD) is not True
        or type(runner_id) is not int
        or runner_id <= 0
        or scopes.get("verified") is not True
        or scope.get("owns_namespace") is not True
        or scope.get("namespace") != namespace
        or namespace_uid is None
        or published.get("action") != APPLIED
        or "destination_digest" not in toolbox
        or toolbox["destination_digest"] is not None
        or type(repository_id) is not int
        or repository_id <= 0
        or baseline.get("namespace_absent") is not True
        or baseline.get("repository_absent") is not True
        or baseline.get("namespace") != namespace
        or baseline.get("repository") != f"{project}/{repository}"
    ):
        return False
    identity = {
        "runner_id": runner_id,
        "namespace": namespace,
        "namespace_uid": namespace_uid,
        "repository": f"{project}/{repository}",
        "repository_id": repository_id,
        "digest": published.get("digest"),
    }
    deletion = _mapping(cleanup.get(DELETE_FIELD))
    after = _mapping(cleanup.get(AFTER_FIELD))
    repeat = _mapping(cleanup.get(REPEAT_FIELD))
    return (
        all(
            all(row.get(key) == value for key, value in identity.items())
            for row in (before, deletion, after, repeat)
        )
        and deletion.get(MUTATED_FIELD) is True
        and repeat.get(MUTATED_FIELD) is False
        and all(
            row.get("runner_http_status") == HTTPStatus.NOT_FOUND
            and row.get("namespace_absent") is True
            and row.get("repository_absent") is True
            and row.get("source_digest") == identity["digest"]
            for row in (after, repeat)
        )
    )


def _owned_manager_namespace_uid(
    observations: JSONValue, namespace: JSONValue
) -> Optional[str]:
    """Select the observed UID of the single run-owned manager namespace.

    :param observations: Shared runner-scope observations in the delivery report.
    :param namespace: Exact manager namespace retained in the delivery receipt.
    :returns: Native UID if ownership and presence were verified.
    """
    if (
        not isinstance(observations, list)
        or not isinstance(namespace, str)
        or not namespace
    ):
        return None
    managers = [
        item
        for item in observations
        if isinstance(item, dict) and item.get("purpose") == ScopePurpose.MANAGER
    ]
    if len(managers) != 1:
        return None
    manager = managers[0]
    uid = manager.get("uid")
    if (
        manager.get("namespace") == namespace
        and manager.get("ownership") == ScopeOwnership.OPERATION_OWNED
        and manager.get("state") == ScopeState.PRESENT
        and isinstance(uid, str)
        and uid
    ):
        return uid
    return None


def _check_targeted_receipt(
    name: str,
    receipt: JSONObject,
    review: AcceptanceReview,
    *,
    required: Optional[JSONObject] = None,
) -> Sequence[str]:
    """Validate selected candidate proof without demanding unrelated operations.

    :param name: Caller-selected receipt filename.
    :param receipt: Existing installed-command result envelope.
    :param review: Candidate identity and existing receipt freshness settings.
    :param required: Aggregate setup context, or None for a selected receipt.
    :returns: Provenance, schema, execution, read-back or cleanup failures.
    """
    kind = receipt.get(KIND_FIELD)
    operation = receipt.get("operation")
    digest, carry_problems = review.resolve_receipt_digest(name, receipt)
    arguments = (
        name,
        receipt,
        digest,
        review.now,
        review.max_age_days,
    )
    if kind == RECEIPT_KIND:
        return [
            *_check_receipt(*arguments),
            *carry_problems,
            *(f"{name}:{reason}" for reason in _check_source_revision(receipt)),
        ]
    if kind == "image_build_readiness" and operation == "probe":
        return [
            *_check_image_build_readiness_receipt(name, receipt, digest, review),
            *carry_problems,
        ]
    problems = _check_common(*arguments)
    problems.extend(carry_problems)
    problems.extend(f"{name}:{item}" for item in _check_source_revision(receipt))
    try:
        if kind == "image_build_readiness" and operation == "chain":
            review.validate_receipt_schema(receipt, IMAGE_BUILD_READINESS_SCHEMA)
            problems.extend(_check_chain_delivery(name, receipt))
            cleanup = _mapping(receipt.get("cleanup"))
            if cleanup.get("status") != PASS or cleanup.get("failures") != []:
                problems.append(f"{name}:cleanup_unproven")
            toolbox = _mapping(_mapping(receipt.get("plan")).get("toolbox"))
            if toolbox.get("mode") == "copy" and not _chain_smoke_cleanup_verified(
                receipt, review
            ):
                problems.append(f"{name}:smoke_cleanup_unverified")
            problems.extend(_check_chain_runner_readback(name, receipt, review))
        elif kind == MIRROR_KIND and operation == MIRROR_OPERATION:
            problems.extend(
                f"{name}:{problem}" for problem in check_mirror_receipt(receipt)
            )
        elif kind == AGENT_KIND:
            problems.extend(
                f"{name}:{problem}" for problem in check_agent_receipt(receipt)
            )
        elif kind == "ocp_node_onboard" and operation == "verify":
            review.validate_receipt_schema(
                receipt, "results/ocp-node-onboard.schema.json"
            )
            problems.extend(_check_ocp_verify_readback(name, receipt))
        elif kind in GITLAB_RECEIPT_KINDS or is_gitlab_combo_operation(kind, operation):
            context = _gitlab_context(
                receipt
                if kind == "gitlab_access"
                else {**receipt, "target": receipt.get("verified_target")}
            )
            problems = list(
                _check_gitlab_receipt(
                    name,
                    receipt,
                    required
                    or {
                        **context,
                        KIND_FIELD: kind,
                        "operation": operation,
                        "result_action": receipt.get("result_action"),
                    },
                    digest,
                    review.now,
                    review.max_age_days,
                )
            )
            problems.extend(carry_problems)
            problems.extend(
                f"{name}:{item}" for item in _check_source_revision(receipt)
            )
            operation_key = _operation_key(receipt)
            if kind == "gitlab_branch_protection":
                review.validate_receipt_schema(
                    receipt, "results/gitlab-branch-protection.schema.json"
                )
            elif kind == VARIABLE_KIND:
                review.validate_receipt_schema(receipt, VARIABLE_RESULT_SCHEMA)
            elif is_resource_read_operation(kind, operation):
                review.validate_receipt_schema(
                    receipt, GITLAB_RESOURCE_READ_RESULT_SCHEMA
                )
            elif is_gitlab_combo_operation(kind, operation):
                review.validate_receipt_schema(receipt, GITLAB_COMBO_RESULT_SCHEMA)
            elif (
                kind in {"gitlab_repository", "gitlab_merge_request"}
                or operation_key in RUNNER_CONTROL_OPERATIONS
            ):
                review.validate_receipt_schema(
                    receipt, "results/gitlab-action.schema.json"
                )
            if kind == "gitlab_repository":
                if operation != "commit":
                    problems.append(f"{name}:operation_unexpected")
            elif kind == "gitlab_merge_request":
                if operation not in {"get", "list", "audit", "create", "update"}:
                    problems.append(f"{name}:operation_unexpected")
            elif operation_key not in SUPPORTED_GITLAB_OPERATIONS:
                problems.append(f"{name}:receipt_not_declared")
            if any(not value for value in context.values()):
                problems.append(f"{name}:setup_context_incomplete")
        else:
            problems.append(f"{name}:receipt_not_declared")
    except (
        KeyError,
        OSError,
        SchemaError,
        SpecificationError,
        TypeError,
        ValidationError,
        ValueError,
    ):
        problems.append(f"{name}:result_schema_invalid")
    return problems


def evaluate(
    setup: Mapping[str, JSONObject],
    receipts: Mapping[str, JSONObject],
    skill_root: Path,
    now: Optional[datetime] = None,
    *,
    max_age_days: int,
    aggregate: bool = True,
    required_operations: Optional[Sequence[OperationKey]] = None,
    receipt_paths: Optional[Mapping[str, Path]] = None,
) -> AcceptanceResult:
    """Compare action receipts with the initial authenticated runtime setup.

    :param setup: Existing access receipts keyed by name, captured before writes.
    :param receipts: Parsed operation and setup receipts keyed by file name.
    :param skill_root: Candidate skill tree used for digest comparison.
    :param now: Reference time for freshness, or None to read the current UTC time.
    :param max_age_days: Declared maximum receipt age from the acceptance policy.
    :param aggregate: Require the full operation set in addition to policy coverage.
    :param required_operations: Policy keys required in either mode; None preserves
        legacy programmatic evaluation without policy. The CLI always supplies them.
    :param receipt_paths: Optional on-disk paths for each receipt filename, used
        to resolve squash-merged commits when a pre-squash ``tested_revision``
        is no longer directly reachable in git history.
    :returns: Acceptance status, accepted receipts, and stable problem reasons.
    :raises ImportError: If the shared provenance module cannot be loaded.
    :raises OSError: If a candidate source file cannot be read for its digest.
    :raises ValueError: If the candidate skill tree cannot be fingerprinted.
    :raises RecursionError: If receipt containers exceed recursive redaction limits.
    """  # noqa: DOC502 - Review construction and receipt helpers propagate failures.
    review = AcceptanceReview(
        setup,
        receipts,
        skill_root,
        now if now is not None else datetime.now(UTC),
        max_age_days,
        receipt_paths=receipt_paths,
    )
    try:
        if aggregate:
            review.setup_receipts()
            review.operation_receipts()
            review.repeated_receipts()
        else:
            if not receipts:
                review.problems.append("receipts_missing")
            for name, receipt in receipts.items():
                problems = _check_targeted_receipt(name, receipt, review)
                review.problems.extend(problems)
                if not problems:
                    review.accepted.append(name)
        review.runner_control_receipts()
        review.mirror_receipts()
        review.agent_receipts()
        if required_operations is not None:
            review.required_coverage(required_operations)
        result = review.result()
        result["mode"] = "aggregate" if aggregate else "targeted"
        revisions: set[str] = set()
        revisions_by_capability: dict[str, set[str]] = {}
        head_revisions: set[str] = set()
        for receipt in receipts.values():
            skill = _mapping(receipt.get(SKILL_FIELD))
            revision = _mapping(skill.get(REVISION_FIELD)).get("value")
            if not isinstance(revision, str):
                continue
            revisions.add(revision)
            capability = _receipt_capability(receipt)
            if capability is not None:
                revisions_by_capability.setdefault(capability, set()).add(revision)
            if skill.get(FUNCTIONAL_DIGEST_KEY) == review.functional_digest:
                head_revisions.add(revision)
        result[TESTED_REVISION_FIELD] = (
            next(iter(revisions)) if len(revisions) == 1 else None
        )
        same_capability_conflict = any(
            len(cap_revs) > 1 for cap_revs in revisions_by_capability.values()
        )
        head_revision_conflict = len(head_revisions) > 1
        if same_capability_conflict or head_revision_conflict:
            result["problems"] = sorted([*result["problems"], "mixed_tested_revisions"])
            result[STATUS_FIELD] = BLOCKED
        return result
    finally:
        review.close()


def main() -> int:
    """Evaluate committed live receipts and render the selected output format.

    :returns: Zero for accepted evidence or a dry run, or two for blocked acceptance.
    :raises SystemExit: If arguments are invalid or help is requested.
    :raises ImportError: If required shared modules or requested YAML support are absent.
    :raises OSError: If final output cannot be written.
    :raises UnicodeError: If final output cannot be encoded.
    :raises RecursionError: If receipt containers exceed recursive redaction limits.
    """  # noqa: DOC502 - Argument parsing, imports, and output helpers propagate failures.
    cli = argparse.ArgumentParser(
        description="Verify committed live-access receipts against this revision.",
        epilog="Example: check_live_acceptance.py --root . --json",
    )
    cli.add_argument("--root", required=True, metavar="PATH", help="repository root")
    cli.add_argument(
        "--aggregate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="require all declared operation coverage (default); --no-aggregate "
        "checks the explicit --receipts directory; both require policy coverage",
    )
    cli.add_argument(
        "--policy",
        metavar="PATH",
        help=f"acceptance policy file (default: <root>/{POLICY_FILE.as_posix()})",
    )
    cli.add_argument(
        "--receipts",
        metavar="PATH",
        help="one receipt directory (default: the directories the policy declares)",
    )
    cli.add_argument(
        "--skill",
        metavar="PATH",
        help="skill root (default: <root>/ci-skills)",
    )
    cli.add_argument(
        "--dry-run",
        action="store_true",
        help="list the policy and the receipts that would be evaluated, then exit",
    )
    modes = cli.add_mutually_exclusive_group()
    modes.add_argument("--json", action="store_true", help="print JSON")
    modes.add_argument("--yaml", action="store_true", help="print YAML")
    add_log_arguments(cli)
    args = cli.parse_args()
    if not args.aggregate and not args.receipts:
        cli.error("--no-aggregate requires --receipts PATH")

    root = Path(args.root).resolve()
    skill_path = Path(args.skill) if args.skill else root / "ci-skills"
    _redactor()
    try:
        policy = load_policy(
            Path(args.policy) if args.policy else root / POLICY_FILE,
            root / POLICY_SCHEMA_FILE,
        )
        receipts_paths = (
            [Path(args.receipts)]
            if args.receipts
            else [root / directory for directory in policy["receipt_directories"]]
        )
        receipts, located_paths = _load_receipt_dirs_with_paths(receipts_paths)
        setup = {
            name: receipt
            for name, receipt in receipts.items()
            if receipt.get(KIND_FIELD) in SETUP_RECEIPT_KINDS
        }
        if args.dry_run:
            data = {
                "schema_version": SCHEMA_VERSION,
                KIND_FIELD: "live_acceptance",
                STATUS_FIELD: DRY_RUN,
                "policy": dict(policy),
                "mode": "aggregate" if args.aggregate else "targeted",
                TESTED_REVISION_FIELD: None,
                "receipts": sorted(receipts),
                "accepted": [],
                "problems": [],
            }
        else:
            data = evaluate(
                setup,
                receipts,
                skill_path,
                max_age_days=policy["max_receipt_age_days"],
                aggregate=args.aggregate,
                required_operations=policy["required_operations"],
                receipt_paths=located_paths,
            )
    except (AcceptanceError, OSError, ValueError, TypeError) as exc:
        data = {
            "schema_version": SCHEMA_VERSION,
            KIND_FIELD: "live_acceptance",
            STATUS_FIELD: BLOCKED,
            "mode": "aggregate" if args.aggregate else "targeted",
            TESTED_REVISION_FIELD: None,
            "accepted": [],
            "problems": [str(exc)],
        }

    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    elif args.yaml:
        import yaml

        print(yaml.safe_dump(data, sort_keys=True), end="")
    else:
        print(f"Live acceptance: {data[STATUS_FIELD]} ({data['mode']})")
        print(f"  tested revision {data[TESTED_REVISION_FIELD] or 'unavailable'}")
        if data[STATUS_FIELD] == DRY_RUN:
            policy = data["policy"]
            print(f"  window    {policy['max_receipt_age_days']} days")
            for directory in policy["receipt_directories"]:
                print(f"  directory {directory}")
            for name in data["receipts"]:
                print(f"  receipt   {name}")
        for name in data["accepted"]:
            print(f"  accepted {name}")
        for problem in data["problems"]:
            print(f"  problem  {problem}")
    status = json_string(data[STATUS_FIELD])
    log_event(args, "live_acceptance", "result", status, persist=not args.dry_run)
    return exit_code(status)


if __name__ == "__main__":
    raise SystemExit(main())
