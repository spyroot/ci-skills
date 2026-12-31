"""Regression coverage for runtime-bound live acceptance receipts.

The initial access receipts establish the selected host, identity, target and
credential context.  Later GitLab operation receipts must prove that they ran
against that setup; an expectations file cannot supply a second set of values.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Optional

import pytest
from conftest import (
    REPO_ROOT,
    SCRIPT_ROOT,
    import_script_module,
    load_module,
)
from jsonschema import Draft202012Validator
from lib.python.core.catalog import ROUTED_RESULT_SCHEMA_VERSION, SCHEMA_VERSION
from lib.python.core.endpoints import (
    GITHUB_AUTHORITY,
    GITLAB_AUTHORITY,
    KUBERNETES_AUTHORITY,
)
from lib.python.core.git.remote import GIT_EXECUTABLE
from lib.python.core.provenance import DIGEST_VALUE_KEY, FUNCTIONAL_DIGEST_KEY
from lib.python.core.report import plan_digest
from lib.python.core.runner_identity import resolve_repository
from lib.python.core.runner_scope import (
    ScopeObservation,
    ScopeOwnership,
    ScopePurpose,
    ScopeRetention,
    ScopeSource,
    ScopeState,
    scope_record,
)
from test_gitlab_actions import _plan, _tag_output
from test_gitlab_mirror import (
    MIRROR_APPLIED_FILE,
    MIRROR_NO_OP_FILE,
    OTHER_OID,
    _mirror_pair_baseline,
)

ACCEPTANCE: Final = load_module(
    "proposed_check_live_acceptance", REPO_ROOT / "tools" / "check_live_acceptance.py"
)
PORTABLE: Final = import_script_module("lib.python.core.portable")
STATUS: Final = import_script_module("lib.python.sys.status")
SKILL_ROOT: Final = SCRIPT_ROOT.parent
NOW: Final = datetime(2026, 6, 1, tzinfo=UTC)
POLICY_FILE: Final = REPO_ROOT / ACCEPTANCE.POLICY_FILE
POLICY_SCHEMA: Final = REPO_ROOT / ACCEPTANCE.POLICY_SCHEMA_FILE
POLICY: Final = ACCEPTANCE.load_policy(POLICY_FILE, POLICY_SCHEMA)
MAX_AGE_DAYS: Final = POLICY["max_receipt_age_days"]
MIRROR_REQUIRED_OPERATIONS: Final = (
    ("gitlab_mirror", "sync", STATUS.APPLIED),
    ("gitlab_mirror", "sync", STATUS.NO_OP),
)
MIRROR_PAIR_PREFIX: Final[str] = "gitlab_mirror:sync:"
SMOKE_CLEANUP_REASON: Final = "smoke_cleanup_unverified"
COPY_CLEANUP_CALLBACK: Final = "SmokeCleanup"
COPY_IMAGE_REASON: Final = "delivery_image_mismatch"
WRONG_PLAN_DIGEST: Final = "b" * 64
WRONG_IMAGE_DIGEST: Final = f"sha256:{WRONG_PLAN_DIGEST}"
# Committed runner creation receipt in one of the policy's receipt directories.
RUNNER_CREATE_RECEIPT: Final[str] = "runner-create-applied.json"


if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject, JSONValue


def _digest() -> str:
    """Read the current skill tree digest used in synthetic receipts.

    :returns: SHA-256 digest of the checkout's ci-skills tree.
    """
    from lib.python.core.provenance import tree_digest

    return tree_digest(SKILL_ROOT)[DIGEST_VALUE_KEY]


def _functional_digest() -> str:
    """Read the current command-input digest used in synthetic receipts.

    :returns: SHA-256 digest of the checkout's bin, lib, and schemas inputs.
    """
    from lib.python.core.provenance import functional_digest

    return functional_digest(SKILL_ROOT)


def _access_setup() -> Mapping[str, JSONObject]:
    """Create matching full access and GitLab access receipts for one runtime.

    :returns: Synthetic setup receipts keyed by their fixture file names.
    """
    execution_host = "runtime-host.example.test"
    gitlab_target = {
        "kind": "project",
        "id": 712,
        "full_path": "runtime/team-repo",
    }
    access = {
        "schema_version": "1.0",
        "kind": "access_check",
        "status": STATUS.PASS,
        "execution_host": execution_host,
        "captured_at": (NOW - timedelta(days=1)).isoformat(),
        "tested_revision": "a" * 40,
        "skill": {
            DIGEST_VALUE_KEY: _digest(),
            FUNCTIONAL_DIGEST_KEY: _functional_digest(),
            "revision": {"value": "a" * 40, "verified": True},
        },
        "targets": {
            GITHUB_AUTHORITY: "github.example.test/runtime/repo",
            GITLAB_AUTHORITY: "https://gitlab.runtime.example.test",
            KUBERNETES_AUTHORITY: {
                "context": "runtime-context",
                "server": "https://api.runtime.example.test:6443",
            },
        },
        "credential_sources": {
            GITHUB_AUTHORITY: "gh-credential-store:github.example.test",
            GITLAB_AUTHORITY: "file:path:runtime",
            KUBERNETES_AUTHORITY: "env:KUBECONFIG",
        },
        "surfaces": {
            GITHUB_AUTHORITY: {
                "identity": "runtime-gh",
                "status": STATUS.PASS,
                "target": "github.example.test/runtime/repo",
                "credential_source": "gh-credential-store:github.example.test",
            },
            GITLAB_AUTHORITY: {
                "identity": "runtime-gl",
                "status": STATUS.PASS,
                "target": "https://gitlab.runtime.example.test",
                "credential_source": "file:path:runtime",
            },
            KUBERNETES_AUTHORITY: {
                "identity": "runtime-k8s",
                "status": STATUS.PASS,
                "target": "runtime-context -> https://api.runtime.example.test:6443",
                "credential_source": "env:KUBECONFIG",
            },
        },
        "live_checks": {
            **{
                name: {
                    "status": STATUS.PASS,
                    "access_proven": True,
                    "readback_sha256": "f" * 64,
                }
                for name in ACCEPTANCE.REQUIRED_LIVE_CHECKS
            },
            "ceph_cluster": {
                "status": STATUS.PASS,
                "access_proven": True,
                "readback_sha256": "f" * 64,
                "namespace": "runtime-ceph",
            },
            "gitlab_job": {
                "status": STATUS.PASS,
                "access_proven": True,
                "readback_sha256": "e" * 64,
                "job_url": "https://gitlab.runtime.example.test/runtime/team-repo/-/jobs/42",
                "job_readback": {
                    "job_id": 42,
                    "pipeline_id": 7,
                    "runner_id": 3,
                    "trace_line_count": 0,
                },
            },
        },
        "blocking_live_checks": [],
    }
    gitlab = {
        "schema_version": "1.0",
        "kind": "gitlab_access",
        "status": STATUS.PASS,
        "execution_host": execution_host,
        "origin": "https://gitlab.runtime.example.test",
        "captured_at": (NOW - timedelta(days=1)).isoformat(),
        "skill": {
            DIGEST_VALUE_KEY: _digest(),
            FUNCTIONAL_DIGEST_KEY: _functional_digest(),
            "revision": {"value": "a" * 40, "verified": True},
        },
        "identity": {"username": "runtime-gl", "id": 31},
        "target": gitlab_target,
        "credential_source": "file:path:runtime",
        "credential_digest": "sha256:" + "d" * 64,
        "target_source": "selected-runtime-target",
        "observed_capability": ["identity_read", "target_read"],
        "errors": [],
    }
    return {"access.json": access, "gitlab-access.json": gitlab}


def _context(setup: Mapping[str, JSONObject]) -> JSONObject:
    """Derive expected GitLab operation identity from the access receipt.

    :param setup: Fixture setup receipts containing gitlab-access.json.
    :returns: Host, origin, identity, credential, and target context.
    """
    return ACCEPTANCE._gitlab_context(setup["gitlab-access.json"])


def _base_operation(
    setup: Mapping[str, JSONObject],
    kind: str,
    operation: str,
    action: Optional[str],
) -> MutableMapping[str, JSONValue]:
    """Build one GitLab read or action receipt from initial access context.

    :param setup: Fixture setup receipts supplying the bound GitLab context.
    :param kind: GitLab receipt kind selected by the required operation set.
    :param operation: Read or mutation operation represented by the receipt.
    :param action: Applied or no-op action, or None for a read.
    :returns: Synthetic receipt with matching target, identity, and read-back.
    """
    context = _context(setup)
    revision = deepcopy(setup["gitlab-access.json"]["skill"]["revision"])
    receipt = {
        "schema_version": "1.0",
        "kind": kind,
        "status": STATUS.PASS,
        "execution_host": context["execution_host"],
        "origin": context["origin"],
        "captured_at": (NOW - timedelta(days=1)).isoformat(),
        "tested_revision": revision["value"],
        "skill": {
            DIGEST_VALUE_KEY: _digest(),
            FUNCTIONAL_DIGEST_KEY: _functional_digest(),
            "revision": revision,
        },
        "identity": {"username": context["username"], "id": context["identity_id"]},
        "credential_source": context["credential_source"],
        "credential_digest": context["credential_digest"],
        "target_source": "selected-runtime-target",
        "operation": operation,
        "errors": [],
        "verified_target": {
            "kind": context["target_kind"],
            "id": context["target_id"],
            "full_path": context["target_path"],
        },
    }
    if (kind, operation) in ACCEPTANCE.READ_ONLY_GITLAB_OPERATIONS:
        records = [{"id": 7}]
        receipt.update(
            phase="READ",
            mutated=False,
            records=records,
            readback={"verified": True, "record_count": len(records)},
        )
        return receipt
    receipt.update(
        phase="APPLY",
        mutated=action == STATUS.APPLIED,
        result_action=action,
        plan_digest=f"digest:{kind}:{operation}",
        readback={"id": 7, "action": action, "verified": True},
    )
    return receipt


def _runner_create(setup: Mapping[str, JSONObject]) -> MutableMapping[str, JSONValue]:
    """Attach independent cleanup evidence to a runner creation receipt.

    :param setup: Fixture setup receipts supplying host and project identity.
    :returns: Applied runner creation receipt with delete and absence read-back.
    """
    receipt = _base_operation(setup, "gitlab_runner", "create", STATUS.APPLIED)
    context = _context(setup)
    runner_id = receipt["readback"]["id"]
    receipt["smoke_cleanup"] = {
        "schema_version": "1.0",
        "kind": ACCEPTANCE.RUNNER_CLEANUP_KIND,
        "status": STATUS.PASS,
        "captured_at": receipt["captured_at"],
        "execution_host": context["execution_host"],
        "origin": context["origin"],
        "credential_source": context["credential_source"],
        "skill_digest": _digest(),
        "tested_revision": receipt["tested_revision"],
        "runner_id": runner_id,
        "before": {"id": runner_id, "project_ids": [context["target_id"]]},
        "delete": {
            "method": "DELETE",
            "endpoint": f"runners/{runner_id}",
            "exit_code": 0,
        },
        "after": {
            "global_get_http_status": 404,
            "global_get_exit_code": 1,
            f"project_{context['target_id']}_absent": True,
        },
    }
    return receipt


def _runner_delete(
    setup: Mapping[str, JSONObject], action: str
) -> MutableMapping[str, JSONValue]:
    """Attach before/action/absence proof to a runner deletion receipt.

    :param setup: Fixture setup receipts supplying the bound GitLab context.
    :param action: APPLIED or NO_OP deletion outcome to represent.
    :returns: Deletion receipt with matching plan, record, and read-back.
    """
    receipt = _base_operation(setup, "gitlab_runner", "delete", action)
    runner_id = receipt["readback"]["id"]
    mutated = action == STATUS.APPLIED
    record = {
        "id": runner_id,
        "action": action,
        "verified": True,
        "mutated": mutated,
        "before": {"id": runner_id} if mutated else None,
        "after": {"global_get_status": 404, "scoped_absent": True, "write_error": None},
    }
    receipt.update(
        plan={
            "resource_id": runner_id,
            "runner_snapshot": {"id": runner_id, "present": mutated},
        },
        records=[record],
        readback=record,
    )
    return receipt


def _podman_receipt(setup: Mapping[str, JSONObject]) -> JSONObject:
    """Reuse the captured probe shape with this fixture's time and candidate.

    :param setup: Synthetic access setup supplying verified candidate identity.
    :returns: A complete successful installed Podman probe receipt.
    """
    receipt = json.loads(
        (
            REPO_ROOT
            / "tests/acceptance/evidence/podman-readiness-final/success/receipt.json"
        ).read_text(encoding="utf-8")
    )
    receipt.update(
        captured_at=(NOW - timedelta(days=1)).isoformat(),
        tested_revision=setup["access.json"]["tested_revision"],
    )
    identity = setup["access.json"]["skill"]
    receipt["skill"].update(
        {
            DIGEST_VALUE_KEY: identity[DIGEST_VALUE_KEY],
            FUNCTIONAL_DIGEST_KEY: identity[FUNCTIONAL_DIGEST_KEY],
        }
    )
    receipt["skill"]["revision"].update(identity["revision"])
    return receipt


def _candidate_delivery_receipts(
    setup: Mapping[str, JSONObject],
) -> dict[str, JSONObject]:
    """Reuse the installed chain and independent runner read with synthetic context.

    :param setup: Existing runtime fixture supplying the selected GitLab context.
    :returns: Matching chain and runner-get receipts with current fixture provenance.
    """
    receipts = {}
    identity = setup["access.json"]
    gitlab = setup["gitlab-access.json"]
    fixtures = {
        "toolbox-runner.json": "chain-receipt.json",
        "toolbox-runner-get.json": "runner-readback.json",
    }
    for name, fixture in fixtures.items():
        receipt = json.loads(
            (
                REPO_ROOT
                / "tests/acceptance/evidence/image-build-chain/92713cc"
                / fixture
            ).read_text(encoding="utf-8")
        )
        receipt["captured_at"] = (NOW - timedelta(days=1)).isoformat()
        receipt["tested_revision"] = identity["tested_revision"]
        receipt["skill"].update(
            {
                DIGEST_VALUE_KEY: identity["skill"][DIGEST_VALUE_KEY],
                FUNCTIONAL_DIGEST_KEY: identity["skill"][FUNCTIONAL_DIGEST_KEY],
            }
        )
        receipt["skill"]["revision"].update(identity["skill"]["revision"])
        if receipt["operation"] == "chain":
            receipt["access"]["gitlab_runner"] = deepcopy(gitlab)
        else:
            for field in (
                "origin",
                "execution_host",
                "identity",
                "credential_source",
                "credential_digest",
                "target_source",
            ):
                receipt[field] = deepcopy(gitlab[field])
            receipt["verified_target"] = deepcopy(gitlab["target"])
            receipt["target"] = {
                "kind": gitlab["target"]["kind"],
                "reference": gitlab["target"]["full_path"],
            }
            receipt["plan"]["target_reference"] = gitlab["target"]["full_path"]
            receipt["records"][0]["projects"] = [gitlab["target"]["id"]]
        receipts[name] = receipt
    return receipts


def _consumer_action_receipt(
    setup: Mapping[str, JSONObject], kind: str, operation: str
) -> JSONObject:
    """Reuse the existing action envelope for supported repository and MR evidence.

    :param setup: Existing setup fixture selecting the synthetic GitLab context.
    :param kind: Repository or MR action kind delivered by PR103.
    :param operation: Commit, create, or update operation selected by the caller.
    :returns: Portable current-candidate action receipt with matching setup context.
    """
    gitlab = setup["gitlab-access.json"]
    if kind == "gitlab_repository":
        record = {
            "action": STATUS.APPLIED,
            "verified": True,
            "mutated": True,
            "branch": "consumer",
            "commit_sha": "b" * 40,
            "files": [{"file_path": "main.go", "content_sha256": "c" * 64}],
        }
    else:
        record = {
            "action": STATUS.APPLIED,
            "verified": True,
            "mutated": True,
            "id": 81,
            "iid": 7,
            "title": "Consumer files",
            "milestone_id": 113,
        }
    plan = replace(
        _plan(kind, operation, {}),
        origin=gitlab["origin"],
        target_reference=gitlab["target"]["full_path"],
    )
    receipt = _tag_output(plan, record)
    for field in (
        "origin",
        "execution_host",
        "identity",
        "credential_source",
        "credential_digest",
        "target_source",
    ):
        receipt[field] = deepcopy(gitlab[field])
    receipt["identity"]["web_url"] = (
        f"{gitlab['origin']}/{gitlab['identity']['username']}"
    )
    receipt["verified_target"] = deepcopy(gitlab["target"])
    receipt["verified_target"]["web_url"] = (
        f"{gitlab['origin']}/{gitlab['target']['full_path']}"
    )
    receipt["captured_at"] = (NOW - timedelta(days=1)).isoformat()
    receipt["skill"].update(
        {DIGEST_VALUE_KEY: _digest(), FUNCTIONAL_DIGEST_KEY: _functional_digest()}
    )
    return PORTABLE.portable(receipt)


def _mirror_receipts(
    setup: Mapping[str, JSONObject],
) -> MutableMapping[str, JSONObject]:
    """Bind the shared real-engine pair to this acceptance fixture's candidate.

    :param setup: Existing access evidence supplying candidate identity.
    :returns: Independent receipt copies; native mirror observations remain unchanged.
    """
    receipts = json.loads(_mirror_pair_baseline())
    access = setup["access.json"]
    captured = NOW - timedelta(days=1)
    for offset, name in enumerate((MIRROR_APPLIED_FILE, MIRROR_NO_OP_FILE)):
        receipt = receipts[name]
        receipt["captured_at"] = (captured + timedelta(seconds=offset)).isoformat()
        receipt["execution_host"] = access["execution_host"]
        receipt["tested_revision"] = access["tested_revision"]
        for key in (DIGEST_VALUE_KEY, FUNCTIONAL_DIGEST_KEY):
            receipt["skill"][key] = access["skill"][key]
        receipt["skill"]["revision"].update(access["skill"]["revision"])
    applied_record = receipts[MIRROR_APPLIED_FILE]["records"][0]
    noop = receipts[MIRROR_NO_OP_FILE]
    after = {
        "source": deepcopy(applied_record["source"]),
        "mirror_absent": True,
        "destination_http_status": HTTPStatus.NOT_FOUND,
        "destination_id_http_status": HTTPStatus.NOT_FOUND,
    }
    noop["smoke_cleanup"] = {
        "kind": ACCEPTANCE.MIRROR_CLEANUP_KIND,
        "status": STATUS.PASS,
        "captured_at": (captured + timedelta(seconds=len(receipts))).isoformat(),
        "execution_host": noop["execution_host"],
        "skill_digest": noop["skill"][DIGEST_VALUE_KEY],
        "tested_revision": noop["tested_revision"],
        "before": {
            "source": deepcopy(applied_record["source"]),
            "destination": deepcopy(applied_record["destination"]),
            "mirror_id": applied_record["mirror"]["id"],
        },
        "delete": {
            "mirror_http_status": HTTPStatus.NO_CONTENT,
            "destination_http_status": HTTPStatus.NO_CONTENT,
        },
        "after": deepcopy(after),
        "repeat": {**deepcopy(after), "mutated": False},
    }
    return receipts


def _complete_receipts(
    setup: Mapping[str, JSONObject],
) -> MutableMapping[str, JSONObject]:
    """Build every required operation receipt with matching candidate identity.

    :param setup: Fixture full access and GitLab access receipts.
    :returns: Setup plus all required GitLab and Podman operation receipts.
    """
    receipts = deepcopy(setup)
    for kind, operation, action in ACCEPTANCE.REQUIRED_GITLAB_OPERATIONS:
        if kind == "gitlab_access":
            continue
        name = f"{kind}-{operation}-{action or 'read'}.json"
        if kind == "gitlab_runner" and operation == "create":
            receipt = _runner_create(setup)
        elif kind == "gitlab_runner" and operation == "delete":
            receipt = _runner_delete(setup, action)
        else:
            receipt = _base_operation(setup, kind, operation, action)
        receipts[name] = receipt
    receipts["podman-probe.json"] = _podman_receipt(setup)
    receipts.update(_candidate_delivery_receipts(setup))
    receipts.update(_mirror_receipts(setup))
    for kind, operation in (
        ("gitlab_repository", "commit"),
        ("gitlab_merge_request", "create"),
        ("gitlab_merge_request", "update"),
    ):
        receipts[f"{kind}-{operation}-APPLIED.json"] = _consumer_action_receipt(
            setup, kind, operation
        )
    return receipts


def _evaluate(
    setup: Optional[Mapping[str, JSONObject]] = None,
    receipts: Optional[Mapping[str, JSONObject]] = None,
    max_age_days: int = MAX_AGE_DAYS,
) -> JSONObject:
    """Evaluate synthetic receipts against the checkout skill digest.

    :param setup: Optional setup fixture; generated when omitted.
    :param receipts: Optional operation set; generated from setup when omitted.
    :param max_age_days: Freshness window; the committed policy's value by default.
    :returns: Live-acceptance status, accepted names, and problem reasons.
    """
    initial = setup or _access_setup()
    return ACCEPTANCE.evaluate(
        initial,
        receipts or _complete_receipts(initial),
        SKILL_ROOT,
        now=NOW,
        max_age_days=max_age_days,
    )


def _write_policy(
    root: Path,
    max_age_days: int,
    name: str = "",
    directories: Optional[Sequence[str]] = None,
) -> Path:
    """Copy the committed policy and schema into a fixture root with changed values.

    :param root: Fixture repository root receiving the policy and its schema.
    :param max_age_days: Freshness window written into the copied policy.
    :param name: Optional policy file name outside the default location.
    :param directories: Optional receipt directories replacing the committed list.
    :returns: Path of the written policy file.
    """
    schema = root / ACCEPTANCE.POLICY_SCHEMA_FILE
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(POLICY_SCHEMA.read_text(encoding="utf-8"), encoding="utf-8")
    document = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
    document["maxReceiptAgeDays"] = max_age_days
    if directories is not None:
        document["receiptDirectories"] = list(directories)
    policy = root / name if name else root / ACCEPTANCE.POLICY_FILE
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(json.dumps(document), encoding="utf-8")
    return policy


def test_full_required_operation_set_is_bound_to_initial_runtime_setup() -> None:
    """Accept the complete declared operation set bound to setup receipts.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.PASS, result["problems"]
    assert set(result["accepted"]) == set(receipts)
    assert {
        (receipt.get("kind"), receipt.get("operation"), receipt.get("result_action"))
        for receipt in receipts.values()
        if receipt.get("kind") in ACCEPTANCE.GITLAB_RECEIPT_KINDS
    } == {
        operation
        for operation in (
            ACCEPTANCE.REQUIRED_GITLAB_OPERATIONS
            | ACCEPTANCE.REQUIRED_CAPABILITY_OPERATIONS
        )
        if operation[0] in ACCEPTANCE.GITLAB_RECEIPT_KINDS
    }


def test_required_podman_runtime_receipt_cannot_be_missing() -> None:
    """Reject live acceptance when the installed Podman probe has no receipt.

    :returns: None; assertions prove the capability cannot be omitted.
    """
    setup = _access_setup()
    receipts = {
        name: receipt
        for name, receipt in _complete_receipts(setup).items()
        if receipt.get("kind") != "image_build_readiness"
    }

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert "image_build_readiness:probe:check:receipt_missing" in result["problems"]


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    (
        (FUNCTIONAL_DIGEST_KEY, "b" * 64, "functional_digest_mismatch"),
        ("nested_runtime_ready", False, "runtime_readback_unproven"),
        ("exit_code", 7, "runtime_readback_unproven"),
        ("rows", [], "runtime_checks_incomplete"),
        ("resources", [], "cleanup_unproven"),
        ("errors", "invalid", "result_schema_invalid"),
    ),
)
def test_podman_receipt_requires_current_runtime_and_cleanup_proof(
    field: str, value: JSONValue, reason: str
) -> None:
    """Reject malformed, stale-code, failed, or incomplete Podman proof.

    :param field: Receipt field whose evidence is invalidated.
    :param value: Invalid value replacing the otherwise valid captured field.
    :param reason: Classified acceptance failure required for that field.
    :returns: None; assertions prove valid proof passes before corruption.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    baseline = _evaluate(setup, receipts)
    assert baseline["status"] == STATUS.PASS, baseline["problems"]
    assert "podman-probe.json" in baseline["accepted"]
    receipt = receipts["podman-probe.json"]
    probe = next(
        record
        for record in receipt["records"]
        if record["callback"] == "RunPodmanProbe"
    )
    targets = {
        FUNCTIONAL_DIGEST_KEY: receipt["skill"],
        "nested_runtime_ready": probe,
        "exit_code": probe["pod"],
        "rows": probe,
        "resources": receipt["cleanup"],
        "errors": receipt,
    }
    targets[field][field] = value

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert f"podman-probe.json:{reason}" in result["problems"]
    assert "podman-probe.json" not in result["accepted"]


@pytest.mark.parametrize("kind", ("Job", "Namespace", "RoleBinding"))
@pytest.mark.parametrize("change", ("missing", "mismatched"))
def test_podman_cleanup_requires_each_owned_resource_identity(
    kind: str, change: str
) -> None:
    """Reject absence evidence that omits or substitutes an owned resource.

    :param kind: Probe-owned resource whose exact absence must be proved.
    :param change: Remove its evidence or substitute another resource name.
    :returns: None; assertions prove valid cleanup passes before corruption.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    baseline = _evaluate(setup, receipts)
    assert baseline["status"] == STATUS.PASS, baseline["problems"]
    cleanup = receipts["podman-probe.json"]["cleanup"]
    if change == "missing":
        cleanup["resources"] = [
            item for item in cleanup["resources"] if item["kind"] != kind
        ]
    else:
        resource = next(item for item in cleanup["resources"] if item["kind"] == kind)
        resource["name"] += "-unrelated"

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert "podman-probe.json:cleanup_unproven" in result["problems"]
    assert "podman-probe.json" not in result["accepted"]


@pytest.mark.parametrize(
    ("callback", "fields", "kind"),
    (
        ("OpenProbeNamespace", {"owns_namespace": False}, "Namespace"),
        ("EnsureSCCAccess", {"permission_source": "existing"}, "RoleBinding"),
        ("EnsureSCCAccess", {"permission_source": "not_applicable"}, "RoleBinding"),
    ),
)
def test_podman_cleanup_preserves_caller_owned_resources(
    callback: str, fields: Mapping[str, JSONValue], kind: str
) -> None:
    """Accept cleanup without claiming deletion of caller-owned resources.

    :param callback: Ownership record changed to represent a preexisting resource.
    :param fields: Observed ownership fields for this supported reuse case.
    :param kind: Resource kind whose absence the probe must not require.
    :returns: None; assertions prove ownership determines required cleanup.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    receipt = receipts["podman-probe.json"]
    record = next(item for item in receipt["records"] if item["callback"] == callback)
    record.update(fields)
    receipt["cleanup"]["resources"] = [
        item for item in receipt["cleanup"]["resources"] if item["kind"] != kind
    ]

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.PASS, result["problems"]
    assert "podman-probe.json" in result["accepted"]


def test_policy_selected_directories_load_the_successful_podman_receipt() -> None:
    """Require the normal gate route to load the delivered Podman evidence.

    :returns: None; assertions prove the receipt is reachable through policy.
    """
    receipts = ACCEPTANCE._load_receipt_dirs(
        [REPO_ROOT / directory for directory in POLICY["receipt_directories"]]
    )

    assert any(
        receipt.get("kind") == "image_build_readiness"
        and receipt.get("operation") == "probe"
        and receipt.get("status") == STATUS.PASS
        for receipt in receipts.values()
    )


def test_committed_runner_receipt_records_the_runner_cleanup_kind() -> None:
    """Compare the runner cleanup kind with the committed runner creation receipt.

    The expected value is the ``smoke_cleanup`` kind that the committed receipt
    holds, so a change to ``RUNNER_CLEANUP_KIND`` in
    `tools/skillkit/smoke_cleanup.py` fails against recorded output.

    :returns: None; assertions in the body validate the regression.
    """
    paths = [
        REPO_ROOT / directory / RUNNER_CREATE_RECEIPT
        for directory in POLICY["receipt_directories"]
        if (REPO_ROOT / directory / RUNNER_CREATE_RECEIPT).is_file()
    ]
    assert len(paths) == 1, paths
    receipt = json.loads(paths[0].read_text(encoding="utf-8"))

    cleanup = receipt[ACCEPTANCE.SMOKE_CLEANUP_FIELD]

    assert cleanup[ACCEPTANCE.KIND_FIELD] == ACCEPTANCE.RUNNER_CLEANUP_KIND


def test_operation_identity_must_match_the_initial_synthetic_setup() -> None:
    """Block an operation whose GitLab user differs from initial access.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    operation = receipts["gitlab_issue-open-bug-APPLIED.json"]
    operation["identity"] = {"username": "different-user", "id": 99}

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert "gitlab_issue-open-bug-APPLIED.json:identity_mismatch" in result["problems"]


def test_operation_target_cannot_switch_away_from_initial_synthetic_setup() -> None:
    """Block an operation that changes project identity after access setup.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    operation = receipts["gitlab_issue-open-bug-APPLIED.json"]
    operation["verified_target"] = {
        "kind": "project",
        "id": 999,
        "full_path": "other/project",
    }

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert (
        "gitlab_issue-open-bug-APPLIED.json:setup_context_missing_or_ambiguous"
        in result["problems"]
    )


@pytest.mark.parametrize(
    ("mutate", "reason"),
    (
        (
            lambda setup: setup["access.json"].update(status=STATUS.BLOCKED),
            "status_not_pass",
        ),
        (
            lambda setup: setup["access.json"].update(captured_at="nonsense"),
            "captured_at_unreadable",
        ),
        (
            lambda setup: setup["access.json"]["live_checks"].pop("event_trace"),
            "live_check_missing:event_trace",
        ),
        (
            lambda setup: setup["access.json"].update(blocking_live_checks=["blocked"]),
            "live_checks_blocking",
        ),
        (
            lambda setup: setup["access.json"]["surfaces"][KUBERNETES_AUTHORITY].update(
                status=STATUS.BLOCKED
            ),
            f"surface_not_pass:{KUBERNETES_AUTHORITY}",
        ),
        (
            lambda setup: setup["access.json"]["surfaces"].pop(GITLAB_AUTHORITY),
            f"identity_missing:{GITLAB_AUTHORITY}",
        ),
        (
            lambda setup: setup["gitlab-access.json"].update(credential_digest=""),
            "credential_source_unresolved",
        ),
    ),
)
def test_setup_receipts_preserve_freshness_and_shape_checks(
    mutate: bool, reason: str
) -> None:
    """Retain setup status, time, live-read, surface, and credential checks.

    :param mutate: Case-specific change that invalidates a setup receipt.
    :param reason: Expected acceptance problem suffix for that change.

    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    mutate(setup)

    result = _evaluate(setup)

    assert result["status"] == STATUS.BLOCKED
    name = (
        "gitlab-access.json"
        if reason == "credential_source_unresolved"
        else "access.json"
    )
    assert f"{name}:{reason}" in result["problems"]


@pytest.mark.parametrize(
    ("version", "accepted"),
    (
        (SCHEMA_VERSION, True),
        (ROUTED_RESULT_SCHEMA_VERSION, True),
        ("2.0", False),
        (None, False),
    ),
    ids=("historical", "routing-minor", "unknown-major", "absent"),
)
def test_receipt_schema_version_accepts_the_routing_minor_version(
    version: Optional[str], accepted: bool
) -> None:
    """Accept 1.0 and 1.1 receipts; 1.1 only adds the optional routing object.

    :param version: ``schema_version`` written into the access receipt.
    :param accepted: Whether the checker must accept that version.
    :returns: None; assertions verify the exact problem reason.
    """
    setup = _access_setup()
    setup["access.json"]["schema_version"] = version

    result = _evaluate(setup)

    problem = "access.json:schema_version_unexpected"
    assert (problem not in result["problems"]) is accepted
    if accepted:
        assert result["status"] == STATUS.PASS, result["problems"]


def test_repeat_operations_require_matching_plan_and_resource() -> None:
    """Block a no-op receipt whose plan differs from the applied receipt.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    receipts["gitlab_issue-open-bug-NO_OP.json"]["plan_digest"] = "changed"

    result = _evaluate(setup, receipts)

    assert (
        "gitlab_issue-open-bug-APPLIED.json:gitlab_issue-open-bug-NO_OP.json:repeat_readback_mismatch"
        in result["problems"]
    )


def test_runner_cleanup_and_delete_readback_remain_required() -> None:
    """Block missing created-runner cleanup and deleted-runner absence proof.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    receipts["gitlab_runner-create-APPLIED.json"]["smoke_cleanup"]["after"][
        f"project_{_context(setup)['target_id']}_absent"
    ] = False
    receipts["gitlab_runner-delete-APPLIED.json"]["readback"]["after"][
        "scoped_absent"
    ] = False

    result = _evaluate(setup, receipts)

    assert (
        "gitlab_runner-create-APPLIED.json:runner_smoke_cleanup_unproven"
        in result["problems"]
    )
    assert (
        "gitlab_runner-delete-APPLIED.json:runner_delete_readback_unproven"
        in result["problems"]
    )


def test_missing_or_undeclared_operation_receipt_blocks_without_local_allowlist() -> (
    None
):
    """Use the required operation set to reject missing and unknown receipts.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    del receipts["gitlab_runner-list-read.json"]
    receipts["unexpected.json"] = _base_operation(
        setup, "gitlab_issue", "other", STATUS.APPLIED
    )

    result = _evaluate(setup, receipts)

    assert "gitlab_runner:list:check:receipt_missing" in result["problems"]
    assert "unexpected.json:receipt_not_declared" in result["problems"]


def test_access_setup_receipts_cannot_be_replaced_in_the_operation_set() -> None:
    """Reject an operation set that rewrites an initial access receipt.
    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    receipts["gitlab-access.json"]["identity"]["id"] = 99

    result = _evaluate(setup, receipts)

    assert "gitlab-access.json:setup_receipt_mismatch" in result["problems"]


def test_real_operation_envelope_keeps_cleanup_shape(tmp_path: Path) -> None:
    """Preserve cleanup evidence shape through portable receipt serialization.

    :param tmp_path: Pytest directory receiving a serialized runner receipt.

    :returns: None; assertions in the body validate the regression.
    """
    actions = import_script_module("lib.python.core.gitlab.gitlab_actions")
    portable = import_script_module("lib.python.core.portable")
    plan = actions.ActionPlan(
        kind="gitlab_runner",
        operation="create",
        origin="https://gitlab.runtime.example.test",
        target_kind="project",
        target_reference="runtime/team-repo",
        target_file="/selected/target.toml",
        target_source="selected-runtime-target",
        body={"runner_type": "project_type"},
        token_out="/selected/runner-secret",
    )
    record = {
        "action": STATUS.APPLIED,
        "id": 9,
        "verified": True,
        "sink_persisted": True,
    }
    report = actions._result(
        plan,
        STATUS.PASS,
        phase="APPLY",
        mutated=True,
        result_action=STATUS.APPLIED,
        skill={
            DIGEST_VALUE_KEY: _digest(),
            FUNCTIONAL_DIGEST_KEY: _functional_digest(),
            "revision": {"value": "a" * 40, "verified": True},
        },
        identity={"username": "runtime-gl", "id": 31},
        verified_target={
            "kind": "project",
            "id": 712,
            "full_path": "runtime/team-repo",
        },
        credential_source="env:GITLAB_TOKEN",
        credential_digest="sha256:" + "d" * 64,
        readback=record,
        records=[record],
        cleanup={"status": "NOT_PERFORMED"},
    )
    path = tmp_path / "runner.json"
    portable.write_portable_receipt(report, str(path))
    receipt = json.loads(path.read_text(encoding="utf-8"))
    required = {
        "kind": "gitlab_runner",
        "operation": "create",
        "result_action": STATUS.APPLIED,
        "execution_host": report["execution_host"],
        "origin": plan.origin,
        "username": report["identity"]["username"],
        "identity_id": report["identity"]["id"],
        "target_kind": report["verified_target"]["kind"],
        "target_id": report["verified_target"]["id"],
        "target_path": report["verified_target"]["full_path"],
        "credential_source": report["credential_source"],
        "credential_digest": report["credential_digest"],
    }

    assert receipt["plan"]["one_time_sink_required"] is True
    assert ACCEPTANCE._check_gitlab_receipt(
        path.name,
        receipt,
        required,
        _functional_digest(),
        datetime.now(UTC),
        MAX_AGE_DAYS,
    ) == ["runner.json:runner_smoke_cleanup_unproven"]


def _commit_current_index(repository: Path, message: str) -> str:
    """Create a fixture commit from the current Git index tree.

    :param repository: Temporary Git repository holding the staged skill tree.
    :param message: Commit message distinguishing fixture source revisions.
    :returns: SHA of the created commit, without changing the checked-out tree.
    """
    tree = subprocess.check_output(
        [GIT_EXECUTABLE, "-C", str(repository), "write-tree"], text=True
    ).strip()
    return subprocess.check_output(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repository),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit-tree",
            tree,
            "-m",
            message,
        ],
        text=True,
    ).strip()


def _candidate_identity_receipt(revision: str, skill_root: Path) -> JSONObject:
    """Build verified candidate identity evidence for a selected skill tree.

    :param revision: Tested source commit recorded in the receipt.
    :param skill_root: Skill directory whose tree digest is recorded.
    :returns: Receipt fragment containing commit and skill digest identity.
    """
    from lib.python.core.provenance import functional_digest, tree_digest

    return {
        "tested_revision": revision,
        "skill": {
            **tree_digest(skill_root),
            FUNCTIONAL_DIGEST_KEY: functional_digest(skill_root),
            "revision": {"value": revision, "verified": True},
        },
    }


def _sibling_skill_commits(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create nonancestor fixture commits sharing one ci-skills tree.

    :param tmp_path: Pytest directory receiving the temporary Git repository.
    :returns: Repository, skill path, tested commit, and candidate commit.
    """
    repository = tmp_path / "repository"
    skill_root = repository / "ci-skills"
    bin_root = skill_root / "bin"
    lib_root = skill_root / "lib" / "python"
    schema_root = skill_root / "schemas"
    bin_root.mkdir(parents=True)
    lib_root.mkdir(parents=True)
    schema_root.mkdir()
    (skill_root / "SKILL.md").write_text("fixture skill\n", encoding="utf-8")
    (bin_root / "fixture.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (lib_root / "fixture.py").write_text("VALUE = 1\n", encoding="utf-8")
    (schema_root / "fixture.json").write_text('{"type":"object"}\n', encoding="utf-8")
    subprocess.run([GIT_EXECUTABLE, "init", "-q", str(repository)], check=True)
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repository), "add", "ci-skills"], check=True
    )
    tested = _commit_current_index(repository, "tested skill")
    candidate = _commit_current_index(repository, "squash candidate")
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repository),
            "update-ref",
            "refs/heads/main",
            candidate,
        ],
        check=True,
    )
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repository), "checkout", "-q", candidate], check=True
    )
    return repository, skill_root, tested, candidate


def test_candidate_identity_accepts_document_change_from_nonancestor_commit(
    tmp_path: Path,
) -> None:
    """Accept a documentation-only sibling commit with equal functional inputs.

    :param tmp_path: Pytest directory holding sibling fixture commits.

    :returns: None; assertions in the body validate the regression.
    """
    repository, skill_root, tested, candidate = _sibling_skill_commits(tmp_path)
    receipt = _candidate_identity_receipt(tested, skill_root)
    assert (
        subprocess.run(
            [
                GIT_EXECUTABLE,
                "-C",
                str(repository),
                "merge-base",
                "--is-ancestor",
                tested,
                candidate,
            ],
            check=False,
        ).returncode
        == 1
    )
    assert ACCEPTANCE.check_candidate_identity(receipt, skill_root) == []
    (skill_root / "SKILL.md").write_text("different\n", encoding="utf-8")
    test_file = skill_root / "tests" / "python" / "test_fixture.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_fixture() -> None:\n    pass\n", encoding="utf-8")
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repository), "add", "ci-skills"], check=True
    )
    candidate = _commit_current_index(repository, "documentation and test updates")
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repository),
            "update-ref",
            "refs/heads/main",
            candidate,
        ],
        check=True,
    )
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repository), "checkout", "-q", candidate], check=True
    )
    assert ACCEPTANCE.check_candidate_identity(receipt, skill_root) == []


def test_candidate_identity_rejects_runtime_change(
    tmp_path: Path,
) -> None:
    """Reject changed functional input even with valid recorded provenance.

    :param tmp_path: Pytest directory holding divergent fixture commits.

    :returns: None; assertions in the body validate the regression.
    """
    repository, skill_root, tested, _candidate = _sibling_skill_commits(tmp_path)
    receipt = _candidate_identity_receipt(tested, skill_root)
    (skill_root / "bin" / "fixture.sh").write_text(
        "#!/bin/sh\necho different\n", encoding="utf-8"
    )
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repository), "add", "ci-skills/bin/fixture.sh"],
        check=True,
    )
    candidate = _commit_current_index(repository, "different skill")
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repository),
            "update-ref",
            "refs/heads/main",
            candidate,
        ],
        check=True,
    )
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repository), "checkout", "-q", candidate], check=True
    )
    assert ACCEPTANCE.check_candidate_identity(receipt, skill_root) == [
        "candidate_functional_digest_mismatch"
    ]


def test_candidate_identity_accepts_source_absent_from_fresh_clone(
    tmp_path: Path,
) -> None:
    """Keep equal functional evidence usable after squash source refs disappear.

    :param tmp_path: Pytest directory holding source and fresh candidate clones.
    :returns: None; assertions validate absent source and accepted evidence.
    """
    repository, skill_root, tested, _candidate = _sibling_skill_commits(tmp_path)
    receipt = _candidate_identity_receipt(tested, skill_root)
    candidate_repository = tmp_path / "candidate"
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "clone",
            "--quiet",
            "--no-local",
            "--single-branch",
            "--branch",
            "main",
            str(repository),
            str(candidate_repository),
        ],
        check=True,
        capture_output=True,
    )
    assert (
        subprocess.run(
            [
                GIT_EXECUTABLE,
                "-C",
                str(candidate_repository),
                "cat-file",
                "-e",
                f"{tested}^{{commit}}",
            ],
            capture_output=True,
            check=False,
        ).returncode
        != 0
    )

    assert (
        ACCEPTANCE.check_candidate_identity(receipt, candidate_repository / "ci-skills")
        == []
    )


@pytest.mark.parametrize(
    "revision_fields",
    [{"value": "not-a-full-sha"}, {"verified": False}, {"value": "0" * 40}],
    ids=["malformed", "unverified", "inconsistent"],
)
def test_candidate_identity_rejects_invalid_recorded_revision(
    tmp_path: Path,
    revision_fields: JSONObject,
) -> None:
    """Reject malformed, unverified or inconsistent revision provenance.

    :param tmp_path: Pytest directory containing the candidate skill tree.
    :param revision_fields: Invalid fields overriding valid source provenance.
    :returns: None; assertions validate rejection without changing runtime bytes.
    """
    _repository, skill_root, tested, _candidate = _sibling_skill_commits(tmp_path)
    receipt = _candidate_identity_receipt(tested, skill_root)
    receipt["skill"]["revision"].update(revision_fields)

    assert ACCEPTANCE.check_candidate_identity(receipt, skill_root) == [
        "candidate_revision_unverified"
    ]


def test_acceptance_requires_recorded_functional_digest() -> None:
    """Block a live receipt without a measured functional digest.

    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    del setup["access.json"]["skill"][FUNCTIONAL_DIGEST_KEY]

    result = _evaluate(setup, receipts)

    assert "access.json:functional_digest_absent" in result["problems"]


def test_gate_never_reads_repository_merge_policy_from_the_skill_target() -> None:
    """Accept the full access receipt without publication or required-checks proof.

    The skill's target file belongs to whoever installs the skill and never
    carries this repository's merge policy. The repository gate binds GitLab and
    Kubernetes proof only: it never reads the receipt's GitHub surface, so a
    receipt without one, and one that still carries publication fields with a
    blocked GitHub surface, are both accepted. The installed `access_check.py`
    itself still needs a `[github]` table with some readable repository to run;
    that is the producer's contract, not this gate's.

    :returns: None; assertions in the body validate the boundary.
    """
    setup = _access_setup()
    access = setup["access.json"]
    del access["surfaces"][GITHUB_AUTHORITY]
    del access["targets"][GITHUB_AUTHORITY]
    del access["credential_sources"][GITHUB_AUTHORITY]

    without_github = _evaluate(setup, _complete_receipts(setup))

    assert without_github["status"] == STATUS.PASS, without_github["problems"]
    assert not [
        problem
        for problem in without_github["problems"]
        if GITHUB_AUTHORITY in problem or "publication" in problem
    ]

    access["publication"] = True
    access["surfaces"][GITHUB_AUTHORITY] = {
        "status": STATUS.BLOCKED,
        "observed_capability": ["required_checks_read"],
        "details": {"required_checks": []},
    }

    with_publication_fields = _evaluate(setup, _complete_receipts(setup))

    assert with_publication_fields["status"] == STATUS.PASS, with_publication_fields[
        "problems"
    ]


def test_cli_blocks_without_the_tracked_policy_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emit a blocked JSON result when the acceptance policy is absent.

    :param tmp_path: Empty fixture repository root supplied to the CLI.
    :param monkeypatch: Pytest fixture replacing process arguments.
    :param capsys: Pytest fixture capturing the CLI's JSON output.

    :returns: None; assertions in the body validate the regression.
    """
    monkeypatch.setattr(
        sys, "argv", ["check_live_acceptance.py", "--root", str(tmp_path), "--json"]
    )

    assert ACCEPTANCE.main() == STATUS.exit_code(STATUS.BLOCKED)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == STATUS.BLOCKED
    assert report["kind"] == "live_acceptance"
    assert report["problems"] == [
        f"policy_missing:{tmp_path / 'inventory/ci/live-acceptance.json'}"
    ]


def test_cli_reports_receipt_loading_shape_without_an_expectations_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Emit a blocked JSON result when the policy's first receipt directory is absent.

    :param tmp_path: Fixture repository root holding only the policy file.
    :param monkeypatch: Pytest fixture replacing process arguments.
    :param capsys: Pytest fixture capturing the CLI's JSON output.

    :returns: None; assertions in the body validate the regression.
    """
    _write_policy(tmp_path, MAX_AGE_DAYS)
    monkeypatch.setattr(
        sys, "argv", ["check_live_acceptance.py", "--root", str(tmp_path), "--json"]
    )

    assert ACCEPTANCE.main() == STATUS.exit_code(STATUS.BLOCKED)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == STATUS.BLOCKED
    assert report["kind"] == "live_acceptance"
    assert report["problems"] == [
        f"receipt_directory_missing:{tmp_path / POLICY['receipt_directories'][0]}"
    ]


def test_every_declared_receipt_directory_must_exist(tmp_path: Path) -> None:
    """Block when a declared directory other than the first one is absent.

    :param tmp_path: Pytest directory holding one existing receipt directory.

    :returns: None; assertions in the body validate the regression.
    """
    present = tmp_path / "present"
    present.mkdir()
    (present / "receipt.json").write_text("{}", encoding="utf-8")

    with pytest.raises(ACCEPTANCE.AcceptanceError, match="receipt_directory_missing"):
        ACCEPTANCE._load_receipt_dirs([present, tmp_path / "absent"])


def test_committed_policy_matches_its_schema_and_repository_layout() -> None:
    """The tracked policy validates against its schema and names real locations.

    :returns: None; assertions in the body validate the regression.
    """
    schema = json.loads(POLICY_SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(
        json.loads(POLICY_FILE.read_text(encoding="utf-8"))
    )

    document = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
    assert (POLICY_FILE.parent / document["$schema"]).resolve() == POLICY_SCHEMA
    for directory in POLICY["receipt_directories"]:
        assert (REPO_ROOT / directory).is_dir(), directory
    assert (REPO_ROOT / POLICY["historical_directory"]).is_dir()
    assert POLICY["historical_directory"] not in POLICY["receipt_directories"]
    assert (REPO_ROOT / POLICY["scheduled_workflow"]).is_file()
    assert POLICY["max_receipt_age_days"] >= 1


@pytest.mark.parametrize(
    ("field", "value", "reason", "schema_rejects"),
    [
        ("schemaVersion", "2.0", "policy_invalid:schemaVersion", True),
        ("maxReceiptAgeDays", 0, "policy_invalid:maxReceiptAgeDays", True),
        ("maxReceiptAgeDays", True, "policy_invalid:maxReceiptAgeDays", True),
        ("maxReceiptAgeDays", 30.5, "policy_invalid:maxReceiptAgeDays", True),
        ("requiredOperations", [], "policy_invalid:requiredOperations", True),
        (
            "requiredOperations",
            [
                {"kind": "access_check", "operation": None, "action": None},
                {"kind": "access_check", "operation": None, "action": None},
            ],
            "policy_invalid:requiredOperations",
            True,
        ),
        (
            "requiredOperations",
            [{"kind": "unimplemented", "operation": None, "action": None}],
            "policy_invalid:requiredOperations",
            False,
        ),
        (
            "requiredOperations",
            [{"kind": "access_check", "operation": "unimplemented", "action": None}],
            "policy_invalid:requiredOperations",
            False,
        ),
        (
            "requiredOperations",
            [{"kind": "access_check", "operation": None}],
            "policy_invalid:requiredOperations",
            True,
        ),
        (
            "requiredOperations",
            [
                {
                    "kind": "access_check",
                    "operation": None,
                    "action": None,
                    "extra": True,
                }
            ],
            "policy_invalid:requiredOperations",
            True,
        ),
        ("receiptDirectories", [], "policy_invalid:receiptDirectories", True),
        ("receiptDirectories", ["a", "a"], "policy_invalid:receiptDirectories", True),
        ("receiptDirectories", ["../x"], "policy_invalid:receiptDirectories", True),
        ("receiptDirectories", ["a b"], "policy_invalid:receiptDirectories", True),
        ("historicalDirectory", "/abs", "policy_invalid:historicalDirectory", True),
        (
            "historicalDirectory",
            "tests/acceptance/receipts",
            "policy_invalid:historicalDirectory",
            False,
        ),
        (
            "scheduledCheck",
            {"workflow": "w.yml"},
            "policy_invalid:scheduledCheck",
            True,
        ),
        (
            "scheduledCheck",
            {"workflow": "README.md", "cron": "0 6 * * 1"},
            "policy_invalid:scheduledCheck.workflow",
            True,
        ),
        (
            "scheduledCheck",
            {"workflow": ".github/workflows/validate.yml", "cron": "0 6 * *"},
            "policy_invalid:scheduledCheck.cron",
            True,
        ),
        (
            "scheduledCheck",
            {"workflow": ".github/workflows/validate.yml", "cron": "0  6 * * 1"},
            "policy_invalid:scheduledCheck.cron",
            True,
        ),
        ("rerunProcedure", "", "policy_invalid:rerunProcedure", True),
        ("rerunProcedure", " ", "policy_invalid:rerunProcedure", True),
        ("extra", True, "policy_invalid:keys", True),
        ("$schema", 5, r"policy_invalid:\$schema", True),
    ],
)
def test_policy_rejects_undeclared_or_unsafe_values(
    tmp_path: Path, field: str, value: JSONValue, reason: str, schema_rejects: bool
) -> None:
    """Block an invalid policy, with the schema as the only source of field rules.

    :param tmp_path: Pytest directory receiving the altered policy copy.
    :param field: Policy key overwritten or added for this case.
    :param value: Invalid replacement value.
    :param reason: Stable classified failure expected from the loader.
    :param schema_rejects: Whether the JSON Schema alone rejects this document.

    :returns: None; assertions in the body validate the regression.
    """
    document = json.loads(POLICY_FILE.read_text(encoding="utf-8"))
    document[field] = value
    altered = tmp_path / "live-acceptance.json"
    altered.write_text(json.dumps(document), encoding="utf-8")
    schema = json.loads(POLICY_SCHEMA.read_text(encoding="utf-8"))

    assert Draft202012Validator(schema).is_valid(document) is not schema_rejects
    with pytest.raises(ACCEPTANCE.AcceptanceError, match=reason):
        ACCEPTANCE.load_policy(altered, POLICY_SCHEMA)


def test_policy_schema_must_exist_and_be_valid(tmp_path: Path) -> None:
    """Block when the policy schema is absent or is not a valid JSON Schema.

    :param tmp_path: Pytest directory holding a policy copy and a broken schema.

    :returns: None; assertions in the body validate the regression.
    """
    policy = tmp_path / "live-acceptance.json"
    policy.write_text(POLICY_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    missing = tmp_path / "missing.schema.json"
    with pytest.raises(ACCEPTANCE.AcceptanceError, match="policy_schema_missing"):
        ACCEPTANCE.load_policy(policy, missing)

    broken = tmp_path / "broken.schema.json"
    broken.write_text(json.dumps({"type": "not-a-type"}), encoding="utf-8")
    with pytest.raises(ACCEPTANCE.AcceptanceError, match="policy_schema_invalid"):
        ACCEPTANCE.load_policy(policy, broken)

    malformed = tmp_path / "malformed.schema.json"
    malformed.write_text("{", encoding="utf-8")
    with pytest.raises(
        ACCEPTANCE.AcceptanceError, match=f"policy_schema_unreadable:{malformed}"
    ):
        ACCEPTANCE.load_policy(policy, malformed)


def test_cli_dry_run_lists_policy_and_receipts_without_evaluating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Report the policy and selected receipts as DRY_RUN without any evaluation.

    :param tmp_path: Fixture repository root holding the policy and one receipt.
    :param monkeypatch: Pytest fixture replacing process arguments.
    :param capsys: Pytest fixture capturing the CLI's JSON output.

    :returns: None; assertions in the body validate the regression.
    """
    receipts = tmp_path / POLICY["receipt_directories"][0]
    _write_policy(tmp_path, MAX_AGE_DAYS, directories=POLICY["receipt_directories"][:1])
    receipts.mkdir(parents=True)
    (receipts / "stale.json").write_text(json.dumps({"kind": "gitlab_access"}))
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_live_acceptance.py", "--root", str(tmp_path), "--json", "--dry-run"],
    )

    assert ACCEPTANCE.main() == STATUS.exit_code(STATUS.DRY_RUN)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == STATUS.DRY_RUN
    assert report["receipts"] == ["stale.json"]
    assert report["policy"]["max_receipt_age_days"] == MAX_AGE_DAYS
    assert report["problems"] == []


def test_cli_dry_run_text_mode_lists_window_directories_and_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Show a human the window, directories and receipt names in a text dry run.

    :param tmp_path: Fixture repository root holding the policy and one receipt.
    :param monkeypatch: Pytest fixture replacing process arguments.
    :param capsys: Pytest fixture capturing the CLI's text output.

    :returns: None; assertions in the body validate the regression.
    """
    receipts = tmp_path / POLICY["receipt_directories"][0]
    _write_policy(tmp_path, 7, directories=POLICY["receipt_directories"][:1])
    receipts.mkdir(parents=True)
    (receipts / "one.json").write_text(json.dumps({"kind": "gitlab_access"}))
    monkeypatch.setattr(
        sys, "argv", ["check_live_acceptance.py", "--root", str(tmp_path), "--dry-run"]
    )

    assert ACCEPTANCE.main() == STATUS.exit_code(STATUS.DRY_RUN)
    text = capsys.readouterr().out
    assert "Live acceptance: DRY_RUN" in text
    assert "window    7 days" in text
    assert f"directory {POLICY['receipt_directories'][0]}" in text
    assert "receipt   one.json" in text


@pytest.mark.parametrize(("window", "stale"), [(1, True), (3, False)])
def test_cli_reads_the_freshness_window_from_the_selected_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    window: int,
    stale: bool,
) -> None:
    """Classify a two-day-old setup receipt by the window the --policy file declares.

    :param tmp_path: Fixture repository root holding the policy, schema and receipt.
    :param monkeypatch: Pytest fixture replacing process arguments.
    :param capsys: Pytest fixture capturing the CLI's JSON output.
    :param window: Freshness window written into the selected policy.
    :param stale: Whether the receipt must be reported stale under that window.

    :returns: None; assertions in the body validate the regression.
    """
    receipts = tmp_path / POLICY["receipt_directories"][0]
    policy = _write_policy(
        tmp_path,
        window,
        name="custom-policy.json",
        directories=POLICY["receipt_directories"][:1],
    )
    receipts.mkdir(parents=True)
    receipt = _access_setup()["access.json"]
    receipt["captured_at"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    (receipts / "access.json").write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_live_acceptance.py",
            "--root",
            str(tmp_path),
            "--skill",
            str(SKILL_ROOT),
            "--policy",
            str(policy),
            "--json",
        ],
    )

    assert ACCEPTANCE.main() == STATUS.exit_code(STATUS.BLOCKED)
    report = json.loads(capsys.readouterr().out)
    assert ("access.json:receipt_stale" in report["problems"]) is stale


def test_receipt_older_than_the_policy_window_is_stale() -> None:
    """Block a setup receipt captured outside the declared freshness window.

    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    setup["access.json"]["captured_at"] = (
        NOW - timedelta(days=MAX_AGE_DAYS + 1)
    ).isoformat()
    receipts = _complete_receipts(setup)

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert "access.json:receipt_stale" in result["problems"]
    assert "access.json:setup_receipt_mismatch" not in result["problems"]


def test_window_applies_to_every_setup_receipt() -> None:
    """A zero-day window stales the one-day-old access and GitLab setup receipts.

    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)

    narrow = _evaluate(setup, receipts, max_age_days=0)
    wide = _evaluate(setup, receipts, max_age_days=1)

    assert "access.json:receipt_stale" in narrow["problems"]
    assert "gitlab-access.json:receipt_stale" in narrow["problems"]
    assert not [problem for problem in wide["problems"] if "stale" in problem]


def test_window_applies_to_operation_receipts_and_the_cleanup_proof() -> None:
    """The GitLab receipt check and the runner cleanup proof use the same window.

    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    receipt = _runner_create(setup)
    required = {
        **_context(setup),
        "kind": "gitlab_runner",
        "operation": "create",
        "result_action": STATUS.APPLIED,
    }

    narrow = ACCEPTANCE._check_gitlab_receipt(
        "runner.json", receipt, required, _functional_digest(), NOW, 0
    )
    wide = ACCEPTANCE._check_gitlab_receipt(
        "runner.json", receipt, required, _functional_digest(), NOW, 1
    )

    assert "runner.json:receipt_stale" in narrow
    assert "runner.json:runner_smoke_cleanup_unproven" in narrow
    assert "runner.json:receipt_stale" not in wide
    assert "runner.json:runner_smoke_cleanup_unproven" not in wide


def test_receipt_inside_the_policy_window_is_fresh() -> None:
    """Accept a setup receipt captured exactly at the declared window.

    :returns: None; assertions in the body validate the regression.
    """
    setup = _access_setup()
    setup["access.json"]["captured_at"] = (
        NOW - timedelta(days=MAX_AGE_DAYS)
    ).isoformat()
    receipts = _complete_receipts(setup)

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.PASS, result["problems"]


def test_no_committed_receipt_carries_a_host_path() -> None:
    """Require every committed acceptance JSON receipt to be portable.
    :returns: None; assertions in the body validate the regression.
    """
    for path in (REPO_ROOT / "tests" / "acceptance").rglob("*.json"):
        receipt = json.loads(path.read_text(encoding="utf-8"))
        assert PORTABLE.portable(receipt) == receipt, path.name


def test_targeted_acceptance_requires_only_the_selected_current_capability() -> None:
    """Check one current proof without requiring unrelated operation coverage.

    :returns: None after verifying targeted acceptance and aggregate refusal.
    """
    setup = _access_setup()
    receipts = {"probe.json": _podman_receipt(setup)}
    result = ACCEPTANCE.evaluate(
        {}, receipts, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert result["status"] == STATUS.PASS
    assert result["accepted"] == ["probe.json"]
    aggregate = ACCEPTANCE.evaluate(
        {}, receipts, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS
    )
    assert aggregate["status"] == STATUS.BLOCKED


@pytest.mark.parametrize(
    "failure", ("none", "artifact", "record", "embedded", "cleanup")
)
def test_targeted_iso_verification_requires_matching_readbacks_and_reader_cleanup(
    failure: str,
) -> None:
    """Accept native ISO verification only with bound artifact and cleanup evidence.

    :param failure: Valid proof or the single evidence relationship to invalidate.
    """
    receipt = json.loads(
        (
            REPO_ROOT
            / "tests/acceptance/evidence/ocp-node-image-final/yaml/03-verify.json"
        ).read_text(encoding="utf-8")
    )
    identity = _access_setup()["access.json"]
    receipt["captured_at"] = identity["captured_at"]
    receipt["tested_revision"] = identity["tested_revision"]
    receipt["skill"].update(
        {
            DIGEST_VALUE_KEY: identity["skill"][DIGEST_VALUE_KEY],
            FUNCTIONAL_DIGEST_KEY: identity["skill"][FUNCTIONAL_DIGEST_KEY],
        }
    )
    receipt["skill"]["revision"].update(identity["skill"]["revision"])
    name = "iso-verify.json"
    baseline = ACCEPTANCE.evaluate(
        {}, {name: receipt}, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert baseline["status"] == STATUS.PASS, baseline["problems"]
    assert baseline["accepted"] == [name]
    if failure == "none":
        return
    forward = {
        item["callback"]: item
        for item in receipt["records"]
        if item.get("hook") != "cleanup"
    }
    if failure == "artifact":
        forward["VerifyArtifactReference"]["artifact"]["sha256"] = "b" * 64
        reason = "artifact_readback_unproven"
    elif failure == "record":
        forward["ResolveNodeArtifactRecord"]["record"]["run_id"] = "other-build-run"
        reason = "artifact_readback_unproven"
    elif failure == "embedded":
        receipt["readback"]["embedded_ignition"]["version"] = (
            "different-observed-version"
        )
        reason = "embedded_readback_unproven"
    else:
        receipt["cleanup"]["resources"] = [
            resource
            for resource in receipt["cleanup"]["resources"]
            if resource.get("kind") != "Pod"
        ]
        reason = "cleanup_unproven"

    rejected = ACCEPTANCE.evaluate(
        {}, {name: receipt}, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )

    assert rejected["status"] == STATUS.BLOCKED
    assert name not in rejected["accepted"]
    assert f"{name}:{reason}" in rejected["problems"]


def test_targeted_acceptance_still_rejects_other_candidate_bytes() -> None:
    """Keep current runtime identity mandatory for selected capability proof.

    :returns: None after verifying that an unrelated digest cannot pass.
    """
    receipt = _podman_receipt(_access_setup())
    receipt["skill"][FUNCTIONAL_DIGEST_KEY] = "b" * 64
    result = ACCEPTANCE.evaluate(
        {},
        {"probe.json": receipt},
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert result["status"] == STATUS.BLOCKED
    assert "probe.json:functional_digest_mismatch" in result["problems"]


def test_targeted_acceptance_rejects_an_empty_selection() -> None:
    """Refuse to turn an empty targeted directory into successful evidence.

    :returns: None after checking the missing-receipt failure.
    """
    result = ACCEPTANCE.evaluate(
        {}, {}, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert result["status"] == STATUS.BLOCKED
    assert result["problems"] == ["receipts_missing"]


def test_recorded_identity_verifies_original_source_after_candidate_changes(
    tmp_path: Path,
) -> None:
    """Keep original evidence truthful while refusing a changed claimed digest.

    :param tmp_path: Temporary Git fixture containing retained source objects.
    :returns: None after independent original-source and tampering checks.
    """
    _, skill_root, tested, _ = _sibling_skill_commits(tmp_path)
    receipt = _candidate_identity_receipt(tested, skill_root)
    (skill_root / "bin/fixture.sh").write_text("#!/bin/sh\necho changed\n")
    assert ACCEPTANCE.check_candidate_identity(receipt, skill_root) == [
        "candidate_functional_digest_mismatch"
    ]
    assert ACCEPTANCE.check_recorded_identity(receipt, skill_root) == []
    receipt["skill"][FUNCTIONAL_DIGEST_KEY] = "b" * 64
    assert ACCEPTANCE.check_recorded_identity(receipt, skill_root) == [
        "recorded_functional_digest_mismatch"
    ]


def test_targeted_acceptance_rejects_mixed_installed_revisions() -> None:
    """Refuse proof combined from different installed skill revisions.

    :returns: None after verifying the shared-revision failure and mode report.
    """
    first = _podman_receipt(_access_setup())
    second = deepcopy(first)
    second["skill"]["revision"]["value"] = "b" * 40
    second["tested_revision"] = "b" * 40
    result = ACCEPTANCE.evaluate(
        {},
        {"first.json": first, "second.json": second},
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert result["status"] == STATUS.BLOCKED
    assert result["mode"] == "targeted"
    assert result["tested_revision"] is None
    assert "mixed_tested_revisions" in result["problems"]


@pytest.mark.parametrize("failure", ("image", "missing-runner", "runner-id", "target"))
def test_targeted_chain_requires_matching_independent_runner_read(failure: str) -> None:
    """Accept complete delivery proof and reject missing or mismatched independent reads.

    :param failure: The image, companion presence, runner identity, or target to invalidate.
    :returns: None after checking successful pairing and failure refusal.
    """
    receipts = _candidate_delivery_receipts(_access_setup())
    result = ACCEPTANCE.evaluate(
        {}, receipts, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert result["status"] == STATUS.PASS, result["problems"]
    assert set(result["accepted"]) == set(receipts)
    assert result["mode"] == "targeted"
    assert result["tested_revision"] == "a" * 40
    chain = receipts["toolbox-runner.json"]
    runner = receipts["toolbox-runner-get.json"]
    if failure == "image":
        publish = next(
            item for item in chain["records"] if item["callback"] == "HarborPush"
        )
        publish["digest"] = "sha256:" + "b" * 64
        reason = "delivery_image_mismatch"
    elif failure == "missing-runner":
        del receipts["toolbox-runner-get.json"]
        reason = "runner_get_receipt_missing"
    else:
        if failure == "runner-id":
            runner["records"][0]["id"] += 1
        else:
            runner["verified_target"]["id"] += 1
        reason = "runner_get_readback_mismatch"

    rejected = ACCEPTANCE.evaluate(
        {}, receipts, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )

    assert rejected["status"] == STATUS.BLOCKED
    assert "toolbox-runner.json" not in rejected["accepted"]
    assert f"toolbox-runner.json:{reason}" in rejected["problems"]


@pytest.fixture(scope="module")
def copy_chain_baseline() -> str:
    """Store complete copy delivery, independent runner read, and owned cleanup proof.

    :returns: Serialized receipts retaining the historical native deployment.
    """
    receipts = _candidate_delivery_receipts(_access_setup())
    chain = receipts["toolbox-runner.json"]
    records = chain["records"]
    publish = next(row for row in records if row["callback"] == "HarborPush")
    created = next(row for row in records if row["callback"] == "CreateRunner")
    host, project, repository = publish["image"].split("@", 1)[0].split("/", 2)
    digest = publish["digest"]
    source = f"{host}/{project}/reference-toolbox@{digest}"
    namespace = chain["namespace"]
    scope = ScopeObservation(
        ScopePurpose.MANAGER,
        namespace,
        ScopeSource.OPERATION_CREATED,
        uid="copy-smoke-namespace-uid",
        ownership=ScopeOwnership.OPERATION_OWNED,
        state=ScopeState.PRESENT,
        retention=ScopeRetention.RETAINED,
    )
    plan = chain["plan"]
    plan["kubernetes"] = {
        key: chain["access"]["kubernetes"][key] for key in ("server", "context")
    }
    plan["toolbox"].update(
        mode="copy",
        source_image=source,
        origin=f"https://{host}",
        project=project,
        repository=repository,
        destination_digest=None,
    )
    plan["runner"]["run_scope"] = {
        "run_id": chain["run_id"],
        "namespace": namespace,
        "owns_namespace": True,
    }
    next(row for row in records if row["callback"] == "ConfirmWorkflow")["image"] = (
        source
    )
    confirmation = next(row for row in records if row["callback"] == "ResolveChainPlan")
    chain["plan_digest"] = confirmation["plan_digest"] = plan_digest(plan)

    access = chain["access"]["gitlab_runner"]
    repository_path = f"{project}/{repository}"
    identity = {
        "runner_id": created["id"],
        "namespace": namespace,
        "namespace_uid": scope.uid,
        "repository": repository_path,
        "repository_id": 312,
        "digest": digest,
    }
    absent = {
        **identity,
        "runner_http_status": HTTPStatus.NOT_FOUND,
        "namespace_absent": True,
        "repository_absent": True,
        "source_digest": digest,
    }
    cleanup = {
        "callback": COPY_CLEANUP_CALLBACK,
        "verified": True,
        "status": STATUS.PASS,
        "captured_at": NOW.isoformat(),
        "tested_revision": chain["tested_revision"],
        "skill_digest": chain["skill"][DIGEST_VALUE_KEY],
        "execution_host": access["execution_host"],
        "gitlab_origin": access["origin"],
        "gitlab_project_id": access["target"]["id"],
        "harbor_origin": plan["toolbox"]["origin"],
        "kubernetes_server": plan["kubernetes"]["server"],
        "preflight": {
            "namespace": namespace,
            "namespace_absent": True,
            "repository": repository_path,
            "repository_absent": True,
        },
        "before": identity,
        "delete": {**identity, "mutated": True},
        "after": absent,
        "repeat": {**absent, "mutated": False},
    }
    scopes = scope_record(
        resolve_repository(access["target"]["full_path"]), None, None, (scope,)
    )
    chain["records"] = [
        *(row for row in records if row["callback"] != "HarborBuild"),
        scopes,
        cleanup,
    ]
    chain["summary"]["record_count"] = len(chain["records"])
    return json.dumps(receipts)


@pytest.mark.parametrize(
    ("path", "replacement", "reason"),
    (
        pytest.param((), None, None, id="complete-proof"),
        pytest.param(
            ("ResolveChainPlan", "plan_digest"),
            WRONG_PLAN_DIGEST,
            COPY_IMAGE_REASON,
            id="callback-digest",
        ),
        pytest.param(
            ("receipt", "plan_digest"),
            WRONG_PLAN_DIGEST,
            COPY_IMAGE_REASON,
            id="outer-digest",
        ),
        pytest.param(
            ("plan", "toolbox", "tag"),
            "other-destination-tag",
            COPY_IMAGE_REASON,
            id="edited-plan-tag",
        ),
        pytest.param(
            ("plan", "toolbox", "source_image"),
            "harbor.example.test/hott/reference:latest",
            COPY_IMAGE_REASON,
            id="mutable-source",
        ),
        pytest.param(
            ("ConfirmWorkflow", "image"),
            "harbor.example.test/hott/other:latest",
            COPY_IMAGE_REASON,
            id="source-readback",
        ),
        pytest.param(
            ("HarborPush", "digest"),
            WRONG_IMAGE_DIGEST,
            COPY_IMAGE_REASON,
            id="publication-digest",
        ),
        pytest.param(
            ("DeployManagerRunner", "pods", 0, "image_id"),
            f"containerd://{WRONG_IMAGE_DIGEST}",
            COPY_IMAGE_REASON,
            id="pod-image-id",
        ),
        pytest.param(
            ("DeployManagerRunner", "pods"), [], COPY_IMAGE_REASON, id="no-pods"
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "callback"),
            "UnrelatedCleanup",
            SMOKE_CLEANUP_REASON,
            id="missing-independent-cleanup",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "execution_host"),
            "other.example.test",
            SMOKE_CLEANUP_REASON,
            id="cleanup-host",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "tested_revision"),
            OTHER_OID,
            SMOKE_CLEANUP_REASON,
            id="cleanup-revision",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "captured_at"),
            (NOW - timedelta(days=2)).isoformat(),
            SMOKE_CLEANUP_REASON,
            id="cleanup-precedes-delivery",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "preflight", "repository_absent"),
            False,
            SMOKE_CLEANUP_REASON,
            id="preexisting-repository",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "preflight", "namespace_absent"),
            False,
            SMOKE_CLEANUP_REASON,
            id="preexisting-namespace",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "gitlab_origin"),
            "https://other-gitlab.example.test",
            SMOKE_CLEANUP_REASON,
            id="cleanup-other-gitlab",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "gitlab_project_id"),
            999,
            SMOKE_CLEANUP_REASON,
            id="cleanup-other-project",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "harbor_origin"),
            "https://other-harbor.example.test",
            SMOKE_CLEANUP_REASON,
            id="cleanup-other-harbor",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "kubernetes_server"),
            "https://other-cluster.example.test:6443",
            SMOKE_CLEANUP_REASON,
            id="cleanup-other-cluster",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "delete", "runner_id"),
            999,
            SMOKE_CLEANUP_REASON,
            id="other-runner-deleted",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "delete", "namespace_uid"),
            "different-namespace-uid",
            SMOKE_CLEANUP_REASON,
            id="other-namespace-deleted",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "delete", "repository_id"),
            999,
            SMOKE_CLEANUP_REASON,
            id="other-repository-deleted",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "delete", "mutated"),
            False,
            SMOKE_CLEANUP_REASON,
            id="deletion-unproven",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "after", "runner_http_status"),
            HTTPStatus.OK,
            SMOKE_CLEANUP_REASON,
            id="runner-still-present",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "after", "namespace_absent"),
            False,
            SMOKE_CLEANUP_REASON,
            id="namespace-still-present",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "after", "repository_absent"),
            False,
            SMOKE_CLEANUP_REASON,
            id="repository-still-present",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "repeat", "mutated"),
            True,
            SMOKE_CLEANUP_REASON,
            id="cleanup-repeat-mutated",
        ),
        pytest.param(
            (COPY_CLEANUP_CALLBACK, "repeat", "source_digest"),
            WRONG_IMAGE_DIGEST,
            SMOKE_CLEANUP_REASON,
            id="source-image-changed",
        ),
    ),
)
def test_targeted_copy_chain_requires_native_digest_continuity(
    copy_chain_baseline: str,
    path: tuple[str | int, ...],
    replacement: JSONValue,
    reason: str | None,
) -> None:
    """Accept complete copy evidence and reject one independently broken link.

    :param copy_chain_baseline: Immutable verified-chain fixture decoded per case.
    :param path: Location of the sole changed receipt field, if any.
    :param replacement: Deliberately wrong observation supplied at that location.
    :param reason: Expected refusal diagnostic for a changed receipt.
    """
    receipts = json.loads(copy_chain_baseline)
    chain = receipts["toolbox-runner.json"]
    if path:
        target = {
            "receipt": chain,
            "plan": chain["plan"],
            **{row["callback"]: row for row in chain["records"]},
        }
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = replacement
    result = ACCEPTANCE.evaluate(
        {}, receipts, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    if reason is None:
        assert result["status"] == STATUS.PASS, result["problems"]
        assert set(result["accepted"]) == set(receipts)
    else:
        assert result["status"] == STATUS.BLOCKED
        assert "toolbox-runner.json" not in result["accepted"]
        assert f"toolbox-runner.json:{reason}" in result["problems"]


@pytest.fixture(scope="module", params=tuple(ACCEPTANCE.RUNNER_CONTROLS))
def runner_control_pair_baseline(request: pytest.FixtureRequest) -> str:
    """Retain an immutable applied and repeat no-op pair for each control.

    :param request: Fixture selection naming the runner operation.
    :returns: Serialized pair rendered through the real action result builder.
    """
    operation = request.param
    setup = _access_setup()
    access = setup["gitlab-access.json"]
    project = access["target"]
    before = {
        "description": "unit-runner",
        "project_ids": [project["id"]],
        "tag_list": ["original", "preserved"],
        "locked": False,
        "access_level": "ref_protected",
    }
    field = ACCEPTANCE.RUNNER_CONTROLS[operation]
    selected = {
        "description": "renamed-runner",
        "tag_list": ["preserved", "renamed"],
        "locked": True,
        "access_level": "not_protected",
    }
    desired = {**before, field: selected[field]}
    body = (
        {"from_tag": "original", "to_tag": "renamed"}
        if field == "tag_list"
        else {field: selected[field]}
    )
    pair = {}
    for action, prior in ((STATUS.APPLIED, before), (STATUS.NO_OP, desired)):
        snapshot = {
            "runner_id": 107,
            "project_id": project["id"],
            "before": prior,
            "desired": desired,
        }
        plan = replace(
            _plan("gitlab_runner", operation, body, resource_id=107),
            origin=access["origin"],
            target_reference=project["full_path"],
            target_source=access["target_source"],
            revision=access["skill"]["revision"]["value"],
            runner_snapshot=snapshot,
        )
        record = {
            "id": 107,
            "action": action,
            "verified": True,
            "mutated": action == STATUS.APPLIED,
            "runner_control": snapshot,
            "observed": desired,
        }
        receipt = _tag_output(plan, record)
        for key in (
            "execution_host",
            "credential_source",
            "credential_digest",
        ):
            receipt[key] = access[key]
        receipt["identity"] = {
            **access["identity"],
            "web_url": f"{access['origin']}/{access['identity']['username']}",
        }
        receipt["verified_target"] = {
            **project,
            "web_url": f"{access['origin']}/{project['full_path']}",
        }
        receipt["captured_at"] = (
            NOW - timedelta(days=1) + timedelta(seconds=len(pair))
        ).isoformat()
        receipt["skill"].update(
            {DIGEST_VALUE_KEY: _digest(), FUNCTIONAL_DIGEST_KEY: _functional_digest()}
        )
        pair[f"{action}.json"] = receipt
    return json.dumps(pair)


@pytest.mark.parametrize(
    ("failure", "reason"),
    (
        (None, ""),
        ("runner-id", "runner_control_readback_unproven"),
        ("project", "runner_control_readback_unproven"),
        ("missing-field-change", "runner_control_readback_unproven"),
        ("mutated", "runner_control_readback_unproven"),
        ("observed", "runner_control_readback_unproven"),
        ("missing-repeat", "repeat_readback_missing"),
        ("target-source", "runner_control_readback_unproven"),
        ("changed-repeat-intent", "runner_control_readback_unproven"),
        ("same-confirmation", "runner_control_readback_unproven"),
        ("same-capture-time", "repeat_readback_mismatch"),
    ),
)
def test_targeted_runner_controls_require_exact_readback_and_repeat(
    runner_control_pair_baseline: str, failure: str | None, reason: str
) -> None:
    """Classify a single runner identity, field, or repeat invariant violation.

    :param runner_control_pair_baseline: Immutable complete pair for one control.
    :param failure: Sole invariant changed independently for this case.
    :param reason: Expected acceptance diagnostic suffix.
    """
    pair = json.loads(runner_control_pair_baseline)
    applied = pair["APPLIED.json"]
    noop = pair["NO_OP.json"]
    if failure == "runner-id":
        applied["plan"]["resource_id"] += 1
    elif failure == "project":
        applied["verified_target"]["id"] += 1
    elif failure == "missing-field-change":
        for control in (
            applied["plan"]["runner_control"],
            applied["records"][0]["runner_control"],
            applied["readback"]["runner_control"],
        ):
            control["before"] = deepcopy(control["desired"])
    elif failure == "mutated":
        applied["readback"]["mutated"] = False
        applied["records"][0]["mutated"] = False
    elif failure == "observed":
        for readback in (applied["readback"], applied["records"][0]):
            readback["observed"]["description"] = "unexpected"
    elif failure == "missing-repeat":
        del pair["NO_OP.json"]
    elif failure == "target-source":
        applied["target_source"] = "other-runtime-target"
    elif failure == "changed-repeat-intent":
        noop["plan"]["body_sha256"] = WRONG_PLAN_DIGEST
    elif failure == "same-confirmation":
        noop["plan_digest"] = noop["plan"]["plan_digest"] = applied["plan_digest"]
    elif failure == "same-capture-time":
        noop["captured_at"] = applied["captured_at"]
    result = ACCEPTANCE.evaluate(
        {}, pair, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    if failure is None:
        assert result["status"] == STATUS.PASS, result["problems"]
        assert set(result["accepted"]) == set(pair)
        if applied["operation"] == "rename-tag":
            setup = _access_setup()
            complete = _complete_receipts(setup)
            complete.update(pair)
            aggregate = _evaluate(setup, complete)
            assert aggregate["status"] == STATUS.PASS, aggregate["problems"]
            assert set(pair) <= set(aggregate["accepted"])
    else:
        assert result["status"] == STATUS.BLOCKED
        assert any(problem.endswith(f":{reason}") for problem in result["problems"])


def test_aggregate_acceptance_requires_the_delivered_chain() -> None:
    """Reject the old complete operation set when delivered chain proof is absent.

    :returns: None after verifying aggregate success and missing delivery refusal.
    """
    setup = _access_setup()
    receipts = _complete_receipts(setup)
    baseline = _evaluate(setup, receipts)
    assert baseline["status"] == STATUS.PASS, baseline["problems"]
    del receipts["toolbox-runner.json"]

    result = _evaluate(setup, receipts)

    assert result["status"] == STATUS.BLOCKED
    assert "image_build_readiness:chain:check:receipt_missing" in result["problems"]


@pytest.mark.parametrize(
    ("kind", "operation"),
    (
        ("gitlab_repository", "commit"),
        ("gitlab_merge_request", "create"),
        ("gitlab_merge_request", "update"),
    ),
)
def test_targeted_gitlab_actions_and_aggregate_require_delivery_readback(
    kind: str, operation: str
) -> None:
    """Require each delivered action in full coverage and consistent targeted read-back.

    :param kind: Installed repository or MR capability whose evidence is selected.
    :param operation: Commit, MR creation, or milestone update operation to prove.
    :returns: None after targeted success, read-back failure, and aggregate omission checks.
    """
    setup = _access_setup()
    receipt = _consumer_action_receipt(setup, kind, operation)
    selected = {"action.json": receipt}
    result = ACCEPTANCE.evaluate(
        {}, selected, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert result["status"] == STATUS.PASS, result["problems"]
    assert result["accepted"] == ["action.json"]
    receipt["readback"]["action"] = STATUS.NO_OP
    rejected = ACCEPTANCE.evaluate(
        {}, selected, SKILL_ROOT, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert rejected["status"] == STATUS.BLOCKED
    assert rejected["accepted"] == []
    assert "action.json:operation_readback_missing" in rejected["problems"]

    complete = _complete_receipts(setup)
    baseline = _evaluate(setup, complete)
    assert baseline["status"] == STATUS.PASS, baseline["problems"]
    del complete[f"{kind}-{operation}-APPLIED.json"]
    missing = _evaluate(setup, complete)
    assert missing["status"] == STATUS.BLOCKED
    assert f"{kind}:{operation}:APPLIED:receipt_missing" in missing["problems"]


@pytest.fixture(scope="module")
def policy_coverage_baseline() -> str:
    """Reuse complete receipts as an immutable baseline for coverage cases.

    :returns: JSON text that each case decodes into its own mutable copy.
    """
    return json.dumps(_complete_receipts(_access_setup()), sort_keys=True)


@pytest.mark.parametrize("aggregate", (False, True), ids=("targeted", "aggregate"))
def test_policy_coverage_accepts_validated_behavior_in_both_modes(
    policy_coverage_baseline: str, aggregate: bool
) -> None:
    """Keep full validated behavior acceptable with required policy coverage.

    :param policy_coverage_baseline: Immutable complete-receipt fixture.
    :param aggregate: Targeted or full historical coverage evaluation.
    :returns: None; assertions prove adding policy requirements preserves success.
    """
    receipts = json.loads(policy_coverage_baseline)
    setup = {name: receipts[name] for name in ("access.json", "gitlab-access.json")}
    required = (("access_check", None, None), ("image_build_readiness", "probe", None))

    result = ACCEPTANCE.evaluate(
        setup,
        receipts,
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=aggregate,
        required_operations=required,
    )

    assert result["status"] == STATUS.PASS, result["problems"]
    assert set(result["accepted"]) == set(receipts)
    assert json.dumps(receipts, sort_keys=True) == policy_coverage_baseline


@pytest.mark.parametrize("aggregate", (False, True), ids=("targeted", "aggregate"))
@pytest.mark.parametrize(
    ("failure", "receipt_problem"),
    (
        ("missing", None),
        ("functional-digest", "podman-probe.json:functional_digest_mismatch"),
        ("failed-status", "podman-probe.json:status_not_pass"),
        ("cleanup", "podman-probe.json:cleanup_unproven"),
    ),
)
def test_rejected_behavior_receipt_cannot_satisfy_policy_coverage(
    policy_coverage_baseline: str,
    aggregate: bool,
    failure: str,
    receipt_problem: Optional[str],
) -> None:
    """Reject one receipt invariant without counting its declared operation key.

    :param policy_coverage_baseline: Immutable valid baseline decoded per case.
    :param aggregate: Targeted or full historical coverage evaluation.
    :param failure: Single evidence invariant removed or invalidated.
    :param receipt_problem: Expected rejection reason when a receipt is present.
    :returns: None; assertions prove coverage counts only fully accepted receipts.
    """
    receipts = json.loads(policy_coverage_baseline)
    setup = {name: receipts[name] for name in ("access.json", "gitlab-access.json")}
    if failure == "missing":
        del receipts["podman-probe.json"]
    elif failure == "functional-digest":
        receipts["podman-probe.json"]["skill"][FUNCTIONAL_DIGEST_KEY] = "b" * 64
    elif failure == "failed-status":
        receipts["podman-probe.json"]["status"] = STATUS.BLOCKED
    else:
        receipts["podman-probe.json"]["cleanup"]["resources"] = []

    result = ACCEPTANCE.evaluate(
        setup,
        receipts,
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=aggregate,
        required_operations=(("image_build_readiness", "probe", None),),
    )

    assert result["status"] == STATUS.BLOCKED
    assert "podman-probe.json" not in result["accepted"]
    assert "coverage_missing:image_build_readiness:probe:check" in result["problems"]
    if receipt_problem is not None:
        assert receipt_problem in result["problems"]


def test_access_only_receipts_do_not_prove_required_behavior() -> None:
    """Keep a valid access receipt distinct from an operation's behavioral proof.

    :returns: None; assertions verify an access-only targeted selection is blocked.
    """
    receipt = _access_setup()["access.json"]

    result = ACCEPTANCE.evaluate(
        {},
        {"access.json": receipt},
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
        required_operations=(
            ("access_check", None, None),
            ("image_build_readiness", "probe", None),
        ),
    )

    assert result["status"] == STATUS.BLOCKED
    assert result["accepted"] == ["access.json"]
    assert result["problems"] == ["coverage_missing:image_build_readiness:probe:check"]


@pytest.mark.parametrize(
    "behavior_present", (True, False), ids=("complete", "access-only")
)
def test_cli_no_aggregate_cannot_bypass_required_behavior(
    policy_coverage_baseline: str,
    behavior_present: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Enforce the selected policy through the real targeted CLI adapter.

    :param policy_coverage_baseline: Shared complete baseline copied for this run.
    :param behavior_present: Whether the single required behavioral proof is present.
    :param tmp_path: Isolated policy, schema, and receipt directory.
    :param monkeypatch: Fixture selecting CLI arguments without external commands.
    :param capsys: Fixture capturing the CLI JSON result.
    :returns: None; assertions verify targeted mode cannot weaken policy coverage.
    """
    policy = _write_policy(tmp_path, MAX_AGE_DAYS)
    document = json.loads(policy.read_text(encoding="utf-8"))
    document["requiredOperations"] = [
        {"kind": "access_check", "operation": None, "action": None},
        {"kind": "image_build_readiness", "operation": "probe", "action": None},
    ]
    policy.write_text(json.dumps(document), encoding="utf-8")
    receipts = json.loads(policy_coverage_baseline)
    directory = tmp_path / "selected"
    directory.mkdir()
    names = (
        ("access.json", "podman-probe.json") if behavior_present else ("access.json",)
    )
    for name in names:
        receipt = receipts[name]
        receipt["captured_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        (directory / name).write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_live_acceptance.py",
            "--root",
            str(tmp_path),
            "--skill",
            str(SKILL_ROOT),
            "--no-aggregate",
            "--receipts",
            str(directory),
            "--json",
        ],
    )

    code = ACCEPTANCE.main()
    result = json.loads(capsys.readouterr().out)

    expected = STATUS.PASS if behavior_present else STATUS.BLOCKED
    assert (code, result["status"]) == (STATUS.exit_code(expected), expected)
    assert result["mode"] == "targeted"
    assert "access.json" in result["accepted"]
    assert (
        "coverage_missing:image_build_readiness:probe:check" in result["problems"]
    ) is not behavior_present


@pytest.mark.parametrize("aggregate", (False, True), ids=("targeted", "aggregate"))
def test_mirror_pair_satisfies_required_behavior_in_both_acceptance_modes(
    policy_coverage_baseline: str, aggregate: bool
) -> None:
    """Accept the actual applied-to-no-op transition with two distinct plan digests.

    :param policy_coverage_baseline: Immutable full evidence set including the real-engine pair.
    :param aggregate: Targeted or complete historical acceptance mode.
    :returns: None; both pair actions are recognized from their sole validated records.
    """
    receipts = json.loads(policy_coverage_baseline)
    setup = {name: receipts[name] for name in ("access.json", "gitlab-access.json")}

    result = ACCEPTANCE.evaluate(
        setup,
        receipts,
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=aggregate,
        required_operations=MIRROR_REQUIRED_OPERATIONS,
    )

    assert result["status"] == STATUS.PASS, result["problems"]
    assert {MIRROR_APPLIED_FILE, MIRROR_NO_OP_FILE} <= set(result["accepted"])
    assert (
        receipts[MIRROR_APPLIED_FILE]["plan_digest"]
        != receipts[MIRROR_NO_OP_FILE]["plan_digest"]
    )


@pytest.mark.parametrize("aggregate", (False, True), ids=("targeted", "aggregate"))
@pytest.mark.parametrize(
    ("failure", "reason", "rejected"),
    (
        ("missing-applied", "repeat_readback_missing", MIRROR_APPLIED_FILE),
        ("missing-noop", "repeat_readback_missing", MIRROR_NO_OP_FILE),
        ("creation-not-proven", "create_if_absent_unproven", None),
        ("missing-cleanup", SMOKE_CLEANUP_REASON, None),
        ("cleanup-wrong-id", SMOKE_CLEANUP_REASON, None),
        ("cleanup-delete-failed", SMOKE_CLEANUP_REASON, None),
        ("cleanup-source-changed", SMOKE_CLEANUP_REASON, None),
        ("cleanup-repeat-mutated", SMOKE_CLEANUP_REASON, None),
        ("cleanup-wrong-revision", SMOKE_CLEANUP_REASON, None),
        ("cleanup-before-noop", SMOKE_CLEANUP_REASON, None),
        ("cleanup-future", SMOKE_CLEANUP_REASON, None),
        ("wrong-action", "repeat_readback_missing", None),
        ("native-id", "mirror_pair_identity_mismatch", None),
        ("before-refs", "mirror_pair_continuity_unverified", None),
        ("same-capture-time", "repeat_readback_order_invalid", None),
        ("rejected-receipt", "repeat_readback_missing", MIRROR_NO_OP_FILE),
        ("access-only", "coverage_missing:gitlab_mirror:sync:APPLIED", None),
    ),
)
def test_mirror_acceptance_cannot_substitute_missing_or_contradictory_pair_evidence(
    policy_coverage_baseline: str,
    aggregate: bool,
    failure: str,
    reason: str,
    rejected: Optional[str],
) -> None:
    """Change one evidence invariant per copied lifecycle and require rejection.

    :param policy_coverage_baseline: Shared immutable complete receipt baseline.
    :param aggregate: Mode whose mirror-pair enforcement must remain mandatory.
    :param failure: Single missing proof or contradictory observation for this case.
    :param reason: Stable pair or coverage reason expected from the acceptance gate.
    :param rejected: Missing or individually rejected receipt that cannot count as accepted.
    :returns: None; access, wrong actions, and incompatible pairs cannot close delivery.
    """
    receipts = json.loads(policy_coverage_baseline)
    setup = {name: receipts[name] for name in ("access.json", "gitlab-access.json")}
    noop = receipts[MIRROR_NO_OP_FILE]
    if failure == "missing-applied":
        del receipts[MIRROR_APPLIED_FILE]
    elif failure == "missing-noop":
        del receipts[MIRROR_NO_OP_FILE]
    elif failure == "creation-not-proven":
        applied_record = receipts[MIRROR_APPLIED_FILE]["records"][0]
        applied_record["before"]["destination"] = deepcopy(
            applied_record["destination"]
        )
        applied_record["created"]["repository"] = False
        assert not ACCEPTANCE.check_mirror_pair(receipts[MIRROR_APPLIED_FILE], noop)
    elif failure == "missing-cleanup":
        del noop["smoke_cleanup"]
    elif failure == "cleanup-wrong-id":
        noop["smoke_cleanup"]["before"]["destination"]["id"] += 1
    elif failure == "cleanup-delete-failed":
        noop["smoke_cleanup"]["delete"]["destination_http_status"] = HTTPStatus.OK
    elif failure == "cleanup-source-changed":
        noop["smoke_cleanup"]["after"]["source"]["id"] += 1
    elif failure == "cleanup-repeat-mutated":
        noop["smoke_cleanup"]["repeat"]["mutated"] = True
    elif failure == "cleanup-wrong-revision":
        noop["smoke_cleanup"]["tested_revision"] = OTHER_OID
    elif failure == "cleanup-before-noop":
        noop["smoke_cleanup"]["captured_at"] = (
            datetime.fromisoformat(noop["captured_at"]) - timedelta(seconds=1)
        ).isoformat()
    elif failure == "cleanup-future":
        noop["smoke_cleanup"]["captured_at"] = (NOW + timedelta(days=1)).isoformat()
    elif failure == "wrong-action":
        noop["records"][0]["action"] = STATUS.APPLIED
    elif failure == "native-id":
        noop["records"][0]["mirror"]["id"] += 1
    elif failure == "before-refs":
        noop["records"][0]["before"]["destination_refs"]["sha256"] = "b" * 64
    elif failure == "same-capture-time":
        noop["captured_at"] = receipts[MIRROR_APPLIED_FILE]["captured_at"]
    elif failure == "rejected-receipt":
        noop["skill"][FUNCTIONAL_DIGEST_KEY] = "b" * 64
    else:
        receipts = setup

    result = ACCEPTANCE.evaluate(
        setup,
        receipts,
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=aggregate,
        required_operations=MIRROR_REQUIRED_OPERATIONS,
    )

    assert result["status"] == STATUS.BLOCKED
    expected = (
        reason
        if reason.startswith("coverage_missing:")
        else MIRROR_PAIR_PREFIX + reason
    )
    assert expected in result["problems"]
    if rejected is not None:
        assert rejected not in result["accepted"]
    if failure == "rejected-receipt":
        assert f"{MIRROR_NO_OP_FILE}:functional_digest_mismatch" in result["problems"]
        assert "coverage_missing:gitlab_mirror:sync:NO_OP" in result["problems"]


AGENT_KIND: Final = "gitlab_agent"
AGENT_CONNECT: Final = "connect"
AGENT_VERIFY: Final = "verify"
AGENT_DELETE: Final = "delete"
AGENT_REQUIRED_OPERATIONS: Final = (
    (AGENT_KIND, AGENT_CONNECT, STATUS.APPLIED),
    (AGENT_KIND, AGENT_CONNECT, STATUS.NO_OP),
    (AGENT_KIND, AGENT_VERIFY, None),
    (AGENT_KIND, AGENT_DELETE, STATUS.APPLIED),
    (AGENT_KIND, AGENT_DELETE, STATUS.NO_OP),
)
AGENT_VERIFY_RECEIPT: Final = "agent-verify-read.json"
AGENT_CONNECT_RECEIPT: Final = f"agent-connect-{STATUS.APPLIED}.json"
AGENT_DUPLICATE_RECEIPT: Final = "agent-duplicate.json"
AGENT_SERIES_INCOMPLETE: Final = "agent_series_required_operations_missing"
AGENT_SERIES_DUPLICATE: Final = "agent_series_duplicate_or_invalid_operation"


def test_agent_policy_preserves_existing_operations_and_requires_full_series() -> None:
    """Keep access and mirror coverage mandatory beside all five Agent keys."""
    required = POLICY["required_operations"]

    assert len(required) == 8
    assert set(required) == {
        ("access_check", None, None),
        *MIRROR_REQUIRED_OPERATIONS,
        *AGENT_REQUIRED_OPERATIONS,
    }


@pytest.fixture(scope="module")
def agent_gate_baseline(policy_coverage_baseline: str) -> str:
    """Build synthetic cross-receipt join observations for unit tests.

    :param policy_coverage_baseline: Immutable existing access and capability receipts.
    :returns: JSON fixture with a complete Agent series for isolated test cases.
    """
    receipts = json.loads(policy_coverage_baseline)
    access = receipts["access.json"]
    selected = receipts["gitlab-access.json"]["target"]
    start = NOW - timedelta(hours=1)
    owner = {
        "run_id": "unit-agent-run",
        "agent_id": 17,
        "agent_name": "unit-agent",
        "registration_credential_id": 29,
        "cluster_uid": "unit-cluster-uid",
        "resources": [],
    }
    selector = {
        "project": selected["full_path"],
        "agent_name": owner["agent_name"],
        "run_id": owner["run_id"],
    }
    candidate = {
        key: access[key] for key in ("execution_host", "tested_revision", "skill")
    }
    for offset, (kind, operation, action) in enumerate(AGENT_REQUIRED_OPERATIONS):
        name = f"agent-{operation}-{action or 'read'}.json"
        row = {
            "action": action or STATUS.VERIFIED,
            "ownership": owner,
            "installation": {"image_reference": f"fixture/agent@sha256:{'a' * 64}"},
            "prerequisites": {"cluster_uid": owner["cluster_uid"]},
        }
        if operation == AGENT_VERIFY:
            row["ci_access"] = {"proof": {"captured_at": start.isoformat()}}
        receipts[name] = {
            **candidate,
            "schema_version": SCHEMA_VERSION,
            "kind": kind,
            "status": STATUS.PASS,
            "operation": operation,
            "target": selected,
            "filters": selector,
            "captured_at": (start + timedelta(seconds=offset)).isoformat(),
            "records": [row],
        }
    absent = {
        name: {
            "id": owner[field],
            "http_status": HTTPStatus.NOT_FOUND,
            "absent": True,
            "preserved": False,
        }
        for name, field in (
            ("agent", "agent_id"),
            ("registration_credential", "registration_credential_id"),
        )
    }
    cleanup = {
        **absent,
        "resources": [],
        "release_absent": True,
        "run_resources_absent": True,
    }
    receipts[f"agent-delete-{STATUS.NO_OP}.json"]["smoke_cleanup"] = {
        "run_id": owner["run_id"],
        "skill_digest": access["skill"][DIGEST_VALUE_KEY],
        "execution_host": access["execution_host"],
        "tested_revision": access["tested_revision"],
        "captured_at": (
            start + timedelta(seconds=len(AGENT_REQUIRED_OPERATIONS))
        ).isoformat(),
        "original_ownership": owner,
        "after": cleanup,
        "repeat": cleanup,
    }
    return json.dumps(receipts, sort_keys=True)


@pytest.mark.parametrize("aggregate", (False, True), ids=("targeted", "aggregate"))
@pytest.mark.parametrize("case", ("complete", "missing-verify", "duplicate-connect"))
def test_agent_policy_join_rejects_partial_or_duplicate_series(
    agent_gate_baseline: str,
    aggregate: bool,
    case: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep both acceptance modes fail-closed after individual validation.

    :param agent_gate_baseline: Immutable synthetic Agent lifecycle fixture.
    :param aggregate: Evaluate the aggregate mode when true, targeted otherwise.
    :param case: Complete, incomplete, or duplicate Agent evidence.
    :param monkeypatch: Replace Agent individual validation for the gate-focused case.
    """
    receipts = json.loads(agent_gate_baseline)
    setup = {}
    for name in ("access.json", "gitlab-access.json"):
        setup[name] = receipts.pop(name) if aggregate else receipts[name]
    if case == "missing-verify":
        del receipts[AGENT_VERIFY_RECEIPT]
    elif case == "duplicate-connect":
        receipts[AGENT_DUPLICATE_RECEIPT] = deepcopy(receipts[AGENT_CONNECT_RECEIPT])

    # Bypass only individual Agent receipt/schema validation: this fixture
    # exercises the real policy and cross-receipt join over accepted observations.
    individual = ACCEPTANCE._check_targeted_receipt

    def accept_individual(
        name: str,
        receipt: JSONObject,
        review: ACCEPTANCE.AcceptanceReview,
        *,
        required: Optional[JSONObject] = None,
    ) -> Sequence[str]:
        """Keep other command receipts under their original validators.

        :param name: Selected synthetic receipt filename.
        :param receipt: Receipt supplied to the production acceptance checker.
        :param review: Active checker state with candidate provenance and policy.
        :param required: Context used for aggregate validation of other receipts.
        :returns: Existing findings for other receipts, an empty tuple for Agent.
        """
        if receipt.get("kind") == AGENT_KIND:
            return ()
        return individual(name, receipt, review, required=required)

    monkeypatch.setattr(ACCEPTANCE, "_check_targeted_receipt", accept_individual)
    result = ACCEPTANCE.evaluate(
        setup,
        receipts,
        SKILL_ROOT,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=aggregate,
        required_operations=POLICY["required_operations"],
    )

    if case == "complete":
        assert result["status"] == STATUS.PASS, result["problems"]
        assert AGENT_VERIFY_RECEIPT in result["accepted"]
    elif case == "missing-verify":
        assert result["status"] == STATUS.BLOCKED
        assert f"{AGENT_KIND}:{AGENT_SERIES_INCOMPLETE}" in result["problems"]
        missing = f"coverage_missing:{AGENT_KIND}:{AGENT_VERIFY}:check"
        assert missing in result["problems"]
        assert AGENT_VERIFY_RECEIPT not in result["accepted"]
    else:
        assert result["status"] == STATUS.BLOCKED
        reason = (
            f"{AGENT_DUPLICATE_RECEIPT}:receipt_ambiguous"
            if aggregate
            else f"{AGENT_KIND}:{AGENT_SERIES_DUPLICATE}"
        )
        assert reason in result["problems"]


def _copy_skill_git_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    """Copy ``ci-skills/{bin,lib,schemas}`` into an isolated git repository at R1."""
    repo = tmp_path / "carry_forward_repo"
    skill = repo / "ci-skills"
    skill.mkdir(parents=True)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
    for folder in ("bin", "lib", "schemas"):
        shutil.copytree(SKILL_ROOT / folder, skill / folder, ignore=ignore)
    subprocess.run([GIT_EXECUTABLE, "init", "-q", str(repo)], check=True)
    subprocess.run([GIT_EXECUTABLE, "-C", str(repo), "add", "ci-skills"], check=True)
    rev1 = _commit_current_index(repo, "baseline r1")
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repo), "checkout", "-q", rev1], check=True
    )
    return repo, skill, rev1


def _commit_skill_change(repo: Path, rel_path: str, append_text: str, msg: str) -> str:
    """Append ``append_text`` to ``ci-skills/<rel_path>``, commit, and check out."""
    target = repo / "ci-skills" / rel_path
    target.write_text(
        target.read_text(encoding="utf-8") + append_text, encoding="utf-8"
    )
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repo), "add", f"ci-skills/{rel_path}"], check=True
    )
    rev2 = _commit_current_index(repo, msg)
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repo), "checkout", "-q", rev2], check=True
    )
    return rev2


def _stamp_receipt(receipt: JSONObject, skill_root: Path, revision: str) -> JSONObject:
    """Bind a synthetic receipt to ``skill_root`` and ``revision``."""
    from lib.python.core.provenance import functional_digest, tree_digest

    stamped = deepcopy(receipt)
    if "tested_revision" in stamped or stamped.get("kind") != "gitlab_access":
        stamped["tested_revision"] = revision
    skill = dict(stamped.get("skill") or {})
    rev_meta = dict(skill.get("revision") or {})
    rev_meta.update({"value": revision, "verified": True})
    skill.update(
        {
            **tree_digest(skill_root),
            FUNCTIONAL_DIGEST_KEY: functional_digest(skill_root),
            "revision": rev_meta,
        }
    )
    stamped["skill"] = skill
    return stamped


def test_capability_digest_covers_all_shipped_commands_and_rejects_unknown() -> None:
    """Resolve all 34 shipped capabilities and fail closed on unknown capabilities."""
    assert len(ACCEPTANCE.CAPABILITY_ENTRYPOINTS) == 34
    digests = {
        cap: ACCEPTANCE.capability_digest(SKILL_ROOT, cap)
        for cap in ACCEPTANCE.CAPABILITY_ENTRYPOINTS
    }
    assert all(len(val) == 64 for val in digests.values())
    assert (
        ACCEPTANCE.capability_digest(SKILL_ROOT, "bin/gitlab_mirror.py")
        == (digests["gitlab_mirror"])
    )
    with pytest.raises(ACCEPTANCE.AcceptanceError, match="capability_unknown:bogus"):
        ACCEPTANCE.capability_digest(SKILL_ROOT, "bogus")


def test_capability_digest_fails_closed_on_unresolved_import_and_syntax_error(
    tmp_path: Path,
) -> None:
    """Unresolved internal imports or syntax errors fail capability closure."""
    _, skill, _ = _copy_skill_git_repo(tmp_path)
    (skill / "bin" / "access_check.py").write_text(
        "from lib.python.core.definitely_missing_module import missing\n",
        encoding="utf-8",
    )
    with pytest.raises(
        ACCEPTANCE.AcceptanceError, match="capability_unresolved_import:access_check"
    ):
        ACCEPTANCE.capability_digest(skill, "access_check")

    (skill / "bin" / "gitlab_access.py").write_text("def broken(:\n", encoding="utf-8")
    with pytest.raises(
        ACCEPTANCE.AcceptanceError, match="capability_parse_failed:gitlab_access"
    ):
        ACCEPTANCE.capability_digest(skill, "gitlab_access")


def test_carry_forward_passes_on_unrelated_and_type_checking_only_changes(
    tmp_path: Path,
) -> None:
    """Carry forward unchanged capabilities when unrelated or TYPE_CHECKING files change."""
    from lib.python.core.provenance import functional_digest

    repo, skill, rev1 = _copy_skill_git_repo(tmp_path)
    access_r1 = _stamp_receipt(_access_setup()["access.json"], skill, rev1)
    mirror_raw = _complete_receipts(_access_setup())[MIRROR_APPLIED_FILE]
    mirror_r1 = _stamp_receipt(mirror_raw, skill, rev1)
    noop_raw = _complete_receipts(_access_setup())[MIRROR_NO_OP_FILE]
    noop_r1 = _stamp_receipt(noop_raw, skill, rev1)
    noop_r1["smoke_cleanup"]["skill_digest"] = access_r1["skill"][DIGEST_VALUE_KEY]
    noop_r1["smoke_cleanup"]["tested_revision"] = rev1

    cap_access_r1 = ACCEPTANCE.capability_digest(skill, "access_check")
    cap_mirror_r1 = ACCEPTANCE.capability_digest(skill, "gitlab_mirror")
    cap_agent_r1 = ACCEPTANCE.capability_digest(skill, "gitlab_agent")
    func_r1 = functional_digest(skill)

    # Edit toolbox.py (imported under `if TYPE_CHECKING:` in delivery_state.py)
    _commit_skill_change(
        repo, "lib/python/core/toolbox.py", "\n# unrelated change\n", "edit toolbox"
    )
    assert functional_digest(skill) != func_r1
    assert ACCEPTANCE.capability_digest(skill, "access_check") == cap_access_r1
    assert ACCEPTANCE.capability_digest(skill, "gitlab_mirror") == cap_mirror_r1
    assert ACCEPTANCE.capability_digest(skill, "gitlab_agent") == cap_agent_r1

    result = ACCEPTANCE.evaluate(
        {},
        {
            "access.json": access_r1,
            MIRROR_APPLIED_FILE: mirror_r1,
            MIRROR_NO_OP_FILE: noop_r1,
        },
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert result["status"] == STATUS.PASS, result["problems"]
    assert set(result["accepted"]) == {
        "access.json",
        MIRROR_APPLIED_FILE,
        MIRROR_NO_OP_FILE,
    }


def test_carry_forward_blocks_on_1_byte_entrypoint_lib_asset_or_schema_change(
    tmp_path: Path,
) -> None:
    """Any 1-byte change in entrypoint, transitive lib, asset, or schema blocks carry-forward."""
    repo, skill, rev1 = _copy_skill_git_repo(tmp_path)
    setup = _access_setup()
    access_r1 = _stamp_receipt(setup["access.json"], skill, rev1)
    gitlab_access_r1 = _stamp_receipt(setup["gitlab-access.json"], skill, rev1)
    mirror_r1 = _stamp_receipt(
        _complete_receipts(setup)[MIRROR_APPLIED_FILE], skill, rev1
    )

    # 1. 1-byte edit to transitive lib module in gitlab_mirror (not in access_check)
    _commit_skill_change(
        repo, "lib/python/core/gitlab/mirror/provider.py", " ", "1-byte mirror provider"
    )
    res_ac_ok = ACCEPTANCE.evaluate(
        {},
        {"access.json": access_r1},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_ac_ok["status"] == STATUS.PASS, res_ac_ok["problems"]
    res_mirror_lib = ACCEPTANCE.evaluate(
        {},
        {MIRROR_APPLIED_FILE: mirror_r1},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_mirror_lib["status"] == STATUS.BLOCKED
    assert (
        f"{MIRROR_APPLIED_FILE}:capability_digest_mismatch"
        in res_mirror_lib["problems"]
    )

    # 2. 1-byte edit to entrypoint bin/access_check.py (affects access_check, not gitlab_access)
    _commit_skill_change(repo, "bin/access_check.py", " ", "1-byte entrypoint")
    res = ACCEPTANCE.evaluate(
        {},
        {"access.json": access_r1},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res["status"] == STATUS.BLOCKED
    assert "access.json:capability_digest_mismatch" in res["problems"]
    assert "access.json:functional_digest_mismatch" in res["problems"]
    res_gl = ACCEPTANCE.evaluate(
        {},
        {"gitlab-access.json": gitlab_access_r1},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_gl["status"] == STATUS.PASS, res_gl["problems"]

    # 3. 1-byte edit to non-Python runtime asset under lib/ (ci_access_job.yml / ci_access_probe.py)
    agent_cap_before = ACCEPTANCE.capability_digest(skill, "gitlab_agent")
    _commit_skill_change(
        repo,
        "lib/python/core/gitlab/cluster_agent/ci_access_job.yml",
        " ",
        "1-byte ci_access_job.yml",
    )
    agent_cap_after_yml = ACCEPTANCE.capability_digest(skill, "gitlab_agent")
    assert agent_cap_after_yml != agent_cap_before
    _commit_skill_change(
        repo,
        "lib/python/core/gitlab/cluster_agent/ci_access_probe.py",
        " ",
        "1-byte ci_access_probe.py",
    )
    assert ACCEPTANCE.capability_digest(skill, "gitlab_agent") != agent_cap_after_yml

    # 4. 1-byte edit to referenced $ref target schema (gitlab-mirror.schema.json)
    _commit_skill_change(
        repo, "schemas/gitlab-mirror.schema.json", " ", "1-byte schema ref target"
    )
    res_mirror = ACCEPTANCE.evaluate(
        {},
        {MIRROR_APPLIED_FILE: mirror_r1},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_mirror["status"] == STATUS.BLOCKED
    assert f"{MIRROR_APPLIED_FILE}:capability_digest_mismatch" in res_mirror["problems"]
    assert f"{MIRROR_APPLIED_FILE}:functional_digest_mismatch" in res_mirror["problems"]


def test_carry_forward_fails_closed_on_provenance_and_revision_tampering(
    tmp_path: Path,
) -> None:
    """Missing git revision, unverified revision, tampered digest, or unknown kind fail closed."""
    repo, skill, rev1 = _copy_skill_git_repo(tmp_path)
    access_r1 = _stamp_receipt(_access_setup()["access.json"], skill, rev1)
    _commit_skill_change(repo, "lib/python/core/toolbox.py", " ", "advance head")

    # Missing git revision R
    unreachable = deepcopy(access_r1)
    unreachable["tested_revision"] = "c" * 40
    unreachable["skill"]["revision"]["value"] = "c" * 40
    res_unreach = ACCEPTANCE.evaluate(
        {},
        {"a.json": unreachable},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_unreach["status"] == STATUS.BLOCKED
    assert "a.json:carry_forward_source_unavailable" in res_unreach["problems"]
    assert "a.json:functional_digest_mismatch" in res_unreach["problems"]

    # Unverified revision
    unverified = deepcopy(access_r1)
    unverified["skill"]["revision"]["verified"] = False
    res_unver = ACCEPTANCE.evaluate(
        {},
        {"a.json": unverified},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_unver["status"] == STATUS.BLOCKED
    assert "a.json:candidate_revision_unverified" in res_unver["problems"]
    assert "a.json:functional_digest_mismatch" in res_unver["problems"]

    # Tampered recorded functional_digest != functional_digest(R1)
    tampered = deepcopy(access_r1)
    tampered["skill"][FUNCTIONAL_DIGEST_KEY] = "b" * 64
    res_tamp = ACCEPTANCE.evaluate(
        {}, {"a.json": tampered}, skill, NOW, max_age_days=MAX_AGE_DAYS, aggregate=False
    )
    assert res_tamp["status"] == STATUS.BLOCKED
    assert "a.json:recorded_functional_digest_mismatch" in res_tamp["problems"]
    assert "a.json:functional_digest_mismatch" in res_tamp["problems"]

    # Unknown kind
    unknown_kind = deepcopy(access_r1)
    unknown_kind["kind"] = "unknown_capability_kind"
    res_unk = ACCEPTANCE.evaluate(
        {},
        {"a.json": unknown_kind},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_unk["status"] == STATUS.BLOCKED
    assert "a.json:capability_unknown" in res_unk["problems"]
    assert "a.json:functional_digest_mismatch" in res_unk["problems"]


def test_carry_forward_resolves_squash_merged_receipt_commit_and_rejects_tampering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Squash-merged receipts carry forward via their squash commit and fail closed on tampering.

    :param tmp_path: Isolated directory for the temporary Git fixture repository.
    :param monkeypatch: Pytest fixture for CLI argv and subprocess counting.
    :param capsys: Pytest fixture capturing CLI JSON output.
    :returns: None; assertions validate squash carry-forward, caching, CLI wiring, and tamper rejection.
    """
    repo, skill, _rev1 = _copy_skill_git_repo(tmp_path)
    pre_squash_sha = "d" * 40
    receipt_dir = repo / "tests" / "acceptance" / "candidate"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    access_squashed = _stamp_receipt(
        _access_setup()["access.json"], skill, pre_squash_sha
    )
    access_copy_path = receipt_dir / "access-copy.json"
    receipt_path = receipt_dir / "access.json"
    receipt_path.write_text(json.dumps(access_squashed, indent=2), encoding="utf-8")
    access_copy_path.write_text(json.dumps(access_squashed, indent=2), encoding="utf-8")
    # Also commit a gitlab_access receipt without top-level tested_revision.
    gl_access_raw = _stamp_receipt(
        {
            **access_squashed,
            "kind": "gitlab_access",
        },
        skill,
        pre_squash_sha,
    )
    gl_access_raw.pop("tested_revision", None)
    gl_access_path = receipt_dir / "gitlab-access.json"
    gl_access_path.write_text(json.dumps(gl_access_raw, indent=2), encoding="utf-8")

    # Minimal acceptance policy inside the temp repo for end-to-end main() verification.
    policy_dir = repo / "inventory" / "ci"
    policy_dir.mkdir(parents=True, exist_ok=True)
    policy_path = policy_dir / "live-acceptance.json"
    policy_path.write_text(
        json.dumps(
            {
                "schemaVersion": "1.0",
                "maxReceiptAgeDays": 30,
                "requiredOperations": [
                    {"kind": "access_check", "operation": None, "action": None}
                ],
                "receiptDirectories": ["tests/acceptance/candidate"],
                "historicalDirectory": "tests/acceptance/historical",
                "scheduledCheck": {
                    "workflow": ".github/workflows/validate.yml",
                    "cron": "0 6 * * 1",
                },
                "rerunProcedure": "README.md#live-acceptance-reruns",
            }
        ),
        encoding="utf-8",
    )
    schemas_dir = repo / "schemas"
    schemas_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        REPO_ROOT / "schemas" / "live-acceptance-policy.schema.json",
        schemas_dir / "live-acceptance-policy.schema.json",
    )

    git_commit = [
        GIT_EXECUTABLE,
        "-C",
        str(repo),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
    ]
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repo),
            "add",
            "tests/acceptance/candidate",
            "inventory/ci/live-acceptance.json",
            "schemas/live-acceptance-policy.schema.json",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*git_commit, "-m", "squash-merge candidate receipts"],
        check=True,
        capture_output=True,
    )

    # 1. Unrelated capability edit after squash-merge carries forward cleanly and reuses squash hint.
    unrelated = skill / "lib/python/core/kubernetes/nvidia_gpu/models.py"
    unrelated.write_text(unrelated.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repo),
            "add",
            "ci-skills/lib/python/core/kubernetes/nvidia_gpu/models.py",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*git_commit, "-m", "unrelated edit"], check=True, capture_output=True
    )

    # Count git log invocations across two sibling receipts from the same squash commit.
    real_run = subprocess.run
    log_calls = 0

    def _counting_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal log_calls
        if isinstance(cmd, list) and "log" in cmd:
            log_calls += 1
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(ACCEPTANCE.subprocess, "run", _counting_run)
    res_ok = ACCEPTANCE.evaluate(
        {},
        {"access.json": access_squashed, "access-copy.json": deepcopy(access_squashed)},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
        receipt_paths={
            "access.json": receipt_path,
            "access-copy.json": access_copy_path,
        },
    )
    monkeypatch.setattr(ACCEPTANCE.subprocess, "run", real_run)
    assert res_ok["status"] == STATUS.PASS, res_ok["problems"]
    assert res_ok["accepted"] == ["access-copy.json", "access.json"]
    assert log_calls == 1

    # Verify gitlab_access revision extraction without top-level tested_revision.
    assert ACCEPTANCE._receipt_recorded_revision(gl_access_raw) == pre_squash_sha
    assert (
        ACCEPTANCE._squash_commit_for_receipt(
            skill,
            gl_access_path,
            gl_access_raw,
            pre_squash_sha,
            gl_access_raw["skill"][FUNCTIONAL_DIGEST_KEY],
        )
        is not None
    )

    # Verify CLI main() end-to-end passes located receipt_paths for squash carry-forward.
    cli_receipt_dir = repo / "tests" / "acceptance" / "cli_only"
    cli_receipt_dir.mkdir(parents=True, exist_ok=True)
    # Use receipt_dir containing only access.json + access-copy.json by removing gitlab-access.json?
    # Better: commit cli_only/access.json in a dedicated squash commit? Or pass --receipts receipt_dir
    # after removing gitlab-access.json? Even simpler: keep receipt_dir clean by testing access.json alone
    # via a committed dir without unrelated invalid gitlab_access schema fields.
    monkeypatch.setattr(
        ACCEPTANCE,
        "datetime",
        type(
            "_FixedDatetime",
            (),
            {
                "now": staticmethod(lambda tz=None: NOW),
                "fromisoformat": datetime.fromisoformat,
            },
        ),
    )
    gl_access_path.unlink()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "check_live_acceptance.py",
            "--root",
            str(repo),
            "--no-aggregate",
            "--receipts",
            str(receipt_dir),
            "--json",
        ],
    )
    assert ACCEPTANCE.main() == 0
    cli_doc = json.loads(capsys.readouterr().out)
    assert cli_doc["status"] == STATUS.PASS, cli_doc["problems"]
    assert cli_doc["accepted"] == ["access-copy.json", "access.json"]

    # 2. Tampering ANY non-revision field (e.g., captured_at) fails closed!
    tampered_time = deepcopy(access_squashed)
    tampered_time["captured_at"] = "2026-10-20T00:00:00+00:00"
    res_bad_time = ACCEPTANCE.evaluate(
        {},
        {"access.json": tampered_time},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
        receipt_paths={"access.json": receipt_path},
    )
    assert res_bad_time["status"] == STATUS.BLOCKED
    assert "access.json:carry_forward_source_unavailable" in res_bad_time["problems"]

    # 3. Tampering tested_revision or functional_digest fails closed.
    tampered_rev = deepcopy(access_squashed)
    tampered_rev["tested_revision"] = "e" * 40
    tampered_rev["skill"]["revision"]["value"] = "e" * 40
    res_bad_rev = ACCEPTANCE.evaluate(
        {},
        {"access.json": tampered_rev},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
        receipt_paths={"access.json": receipt_path},
    )
    assert res_bad_rev["status"] == STATUS.BLOCKED
    assert "access.json:carry_forward_source_unavailable" in res_bad_rev["problems"]

    # 4. Untracked receipt with fake unreachable revision & out-of-repo path both fail closed.
    untracked_path = receipt_dir / "untracked.json"
    untracked_path.write_text(json.dumps(access_squashed, indent=2), encoding="utf-8")
    outside_path = tmp_path / "outside.json"
    outside_path.write_text(json.dumps(access_squashed, indent=2), encoding="utf-8")
    for label, path_item in (
        ("untracked.json", untracked_path),
        ("outside.json", outside_path),
    ):
        res_missing = ACCEPTANCE.evaluate(
            {},
            {label: access_squashed},
            skill,
            NOW,
            max_age_days=MAX_AGE_DAYS,
            aggregate=False,
            receipt_paths={label: path_item},
        )
        assert res_missing["status"] == STATUS.BLOCKED
        assert f"{label}:carry_forward_source_unavailable" in res_missing["problems"]

    # 5. Committed receipt whose functional_digest disagrees with its commit's ci-skills tree fails closed!
    mismatch_receipt = deepcopy(access_squashed)
    mismatch_receipt["skill"][FUNCTIONAL_DIGEST_KEY] = "f" * 64
    mismatch_path = receipt_dir / "mismatch.json"
    mismatch_path.write_text(json.dumps(mismatch_receipt, indent=2), encoding="utf-8")
    subprocess.run(
        [
            GIT_EXECUTABLE,
            "-C",
            str(repo),
            "add",
            "tests/acceptance/candidate/mismatch.json",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*git_commit, "-m", "commit forged digest receipt"],
        check=True,
        capture_output=True,
    )
    res_tree_mismatch = ACCEPTANCE.evaluate(
        {},
        {"mismatch.json": mismatch_receipt},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
        receipt_paths={"mismatch.json": mismatch_path},
    )
    assert res_tree_mismatch["status"] == STATUS.BLOCKED
    assert (
        "mismatch.json:carry_forward_source_unavailable"
        in res_tree_mismatch["problems"]
    )

    # 6. Changing the capability itself after squash-merge blocks with capability_digest_mismatch.
    access_bin = skill / "bin/access_check.py"
    access_bin.write_text(
        access_bin.read_text(encoding="utf-8") + "\n# touched access\n",
        encoding="utf-8",
    )
    subprocess.run(
        [GIT_EXECUTABLE, "-C", str(repo), "add", "ci-skills/bin/access_check.py"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*git_commit, "-m", "touch access_check"], check=True, capture_output=True
    )
    res_changed = ACCEPTANCE.evaluate(
        {},
        {"access.json": access_squashed},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
        receipt_paths={"access.json": receipt_path},
    )
    assert res_changed["status"] == STATUS.BLOCKED
    assert "access.json:capability_digest_mismatch" in res_changed["problems"]


def test_carry_forward_allows_distinct_revisions_across_capabilities_but_blocks_same_capability(
    tmp_path: Path,
) -> None:
    """Distinct carried-forward capabilities may come from R1 and R2; same-capability conflicts block."""
    repo, skill, rev1 = _copy_skill_git_repo(tmp_path)
    setup_r1 = _access_setup()
    access_r1 = _stamp_receipt(setup_r1["access.json"], skill, rev1)

    rev2 = _commit_skill_change(
        repo, "lib/python/core/toolbox.py", "\n# rev2 toolbox\n", "rev2"
    )
    podman_r2 = _stamp_receipt(_podman_receipt(setup_r1), skill, rev2)

    # Distinct capabilities: access_check at rev1 + image_build_readiness at rev2 -> PASS
    res_ok = ACCEPTANCE.evaluate(
        {},
        {"access.json": access_r1, "podman-probe.json": podman_r2},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_ok["status"] == STATUS.PASS, res_ok["problems"]
    assert res_ok["tested_revision"] is None
    assert "mixed_tested_revisions" not in res_ok["problems"]

    # Same capability at rev1 and rev2 -> BLOCKED with mixed_tested_revisions
    access_r2 = _stamp_receipt(setup_r1["access.json"], skill, rev2)
    res_conflict = ACCEPTANCE.evaluate(
        {},
        {"access1.json": access_r1, "access2.json": access_r2},
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert res_conflict["status"] == STATUS.BLOCKED
    assert res_conflict["tested_revision"] is None
    assert "mixed_tested_revisions" in res_conflict["problems"]


def test_gitlab_variable_receipts_pass_and_tampered_invariants_block(
    tmp_path: Path,
) -> None:
    """Validate gitlab_variable get, list, and update receipts and reject tampered proof."""
    _, skill, rev = _copy_skill_git_repo(tmp_path)
    setup = _access_setup()
    access_receipt = _stamp_receipt(setup["access.json"], skill, rev)
    gitlab_access_receipt = _stamp_receipt(setup["gitlab-access.json"], skill, rev)
    ctx = _context(setup)
    old_sha = "1" * 64
    new_sha = "2" * 64
    before_var = {
        "key": "CI_SKILLS_VAR",
        "variable_type": "env_var",
        "protected": True,
        "masked": True,
        "raw": False,
        "environment_scope": "*",
        "value_sha256": old_sha,
        "value": None,
        "description": None,
    }
    desired_var = {**before_var, "value_sha256": new_sha}
    snap = {
        "project_id": ctx["target_id"],
        "key": "CI_SKILLS_VAR",
        "environment_scope": "*",
        "before": before_var,
        "desired": desired_var,
    }
    plan_digest = "a" * 64
    base_envelope = {
        "schema_version": "1.1",
        "kind": "gitlab_variable",
        "status": STATUS.PASS,
        "captured_at": NOW.isoformat().replace("+00:00", "Z"),
        "execution_host": ctx["execution_host"],
        "origin": ctx["origin"],
        "target": {"kind": "project", "reference": ctx["target_path"]},
        "target_file": "~/.ci-skills/target.toml",
        "target_source": "env:CI_SKILLS_TARGET_FILE;argv:--project",
        "identity": {
            **setup["gitlab-access.json"]["identity"],
            "web_url": f"{ctx['origin']}/{ctx['username']}",
        },
        "verified_target": {
            **setup["gitlab-access.json"]["target"],
            "web_url": f"{ctx['origin']}/{ctx['target_path']}",
        },
        "credential_source": ctx["credential_source"],
        "credential_digest": ctx["credential_digest"],
        "skill": {
            "revision": {"source": "git"},
            "consuming_project": {"commit": None, "source": None},
        },
        "errors": [],
    }
    get_receipt = _stamp_receipt(
        {
            **base_envelope,
            "operation": "get",
            "phase": "READ",
            "mutated": False,
            "plan_digest": plan_digest,
            "plan": {
                "operation": "get",
                "target_kind": "project",
                "target_reference": ctx["target_path"],
                "resource_id": "CI_SKILLS_VAR",
                "project_ids": None,
                "confirmation_ready": True,
                "fields": ["key"],
                "body_sha256": "b" * 64,
                "plan_digest": plan_digest,
                "one_time_sink_required": False,
            },
            "records": [before_var],
            "readback": {
                "verified": True,
                "project_id": ctx["target_id"],
                "key": "CI_SKILLS_VAR",
                "environment_scope": "*",
                "present": True,
                "variable": before_var,
                "count": 1,
            },
            "summary": {"record_count": 1, "error_count": 0},
        },
        skill,
        rev,
    )
    list_receipt = _stamp_receipt(
        {
            **base_envelope,
            "operation": "list",
            "phase": "READ",
            "mutated": False,
            "plan_digest": plan_digest,
            "plan": {
                "operation": "list",
                "target_kind": "project",
                "target_reference": ctx["target_path"],
                "resource_id": None,
                "project_ids": None,
                "confirmation_ready": True,
                "fields": [],
                "body_sha256": "b" * 64,
                "plan_digest": plan_digest,
                "one_time_sink_required": False,
            },
            "records": [before_var],
            "readback": {
                "verified": True,
                "project_id": ctx["target_id"],
                "count": 1,
            },
            "summary": {"record_count": 1, "error_count": 0},
        },
        skill,
        rev,
    )
    applied_record = {
        "action": STATUS.APPLIED,
        "verified": True,
        "mutated": True,
        "key": "CI_SKILLS_VAR",
        "environment_scope": "*",
        "observed": desired_var,
        "variable": snap,
        "cleanup": {"status": STATUS.CLEANUP_NOT_APPLICABLE},
    }
    update_applied = _stamp_receipt(
        {
            **base_envelope,
            "operation": "update",
            "phase": "APPLY",
            "mutated": True,
            "result_action": STATUS.APPLIED,
            "plan_digest": plan_digest,
            "plan": {
                "operation": "update",
                "target_kind": "project",
                "target_reference": ctx["target_path"],
                "resource_id": "CI_SKILLS_VAR",
                "project_ids": None,
                "confirmation_ready": True,
                "fields": ["key", "value_sha256"],
                "body_sha256": "b" * 64,
                "plan_digest": plan_digest,
                "one_time_sink_required": False,
                "variable": snap,
            },
            "records": [applied_record],
            "readback": applied_record,
            "cleanup": {"status": STATUS.CLEANUP_NOT_APPLICABLE},
            "summary": {"record_count": 1, "error_count": 0},
        },
        skill,
        rev,
    )

    passed = ACCEPTANCE.evaluate(
        {},
        {
            "access.json": access_receipt,
            "gitlab-access.json": gitlab_access_receipt,
            "var-get.json": get_receipt,
            "var-list.json": list_receipt,
            "var-update.json": update_applied,
        },
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert passed["status"] == STATUS.PASS, passed["problems"]

    # Tampered update: APPLIED without SHA change -> BLOCKED
    bad_update = deepcopy(update_applied)
    bad_update["plan"]["variable"]["desired"]["value_sha256"] = old_sha
    bad_update["readback"]["variable"]["desired"]["value_sha256"] = old_sha
    bad_update["readback"]["observed"]["value_sha256"] = old_sha
    bad_update["records"] = [bad_update["readback"]]
    blocked_update = ACCEPTANCE.evaluate(
        {},
        {
            "access.json": access_receipt,
            "gitlab-access.json": gitlab_access_receipt,
            "var-update.json": bad_update,
        },
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert blocked_update["status"] == STATUS.BLOCKED
    assert (
        "var-update.json:variable_update_readback_unproven"
        in blocked_update["problems"]
    )

    # Tampered get: readback.variable does not match records[0] -> BLOCKED
    bad_get = deepcopy(get_receipt)
    bad_get["readback"]["variable"] = None
    blocked_get = ACCEPTANCE.evaluate(
        {},
        {
            "access.json": access_receipt,
            "gitlab-access.json": gitlab_access_receipt,
            "var-get.json": bad_get,
        },
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert blocked_get["status"] == STATUS.BLOCKED
    assert "var-get.json:variable_get_readback_mismatch" in blocked_get["problems"]


def test_resource_read_acceptance_verifies_get_cardinality_and_identity(
    tmp_path: Path,
) -> None:
    """Validate GitLab resource-read receipts and reject empty/wrong-id get proofs.

    :param tmp_path: Temporary directory for the isolated skill repository copy.
    :returns: None; assertions verify valid reads pass and tampered get proofs fail.
    """
    _, skill, rev = _copy_skill_git_repo(tmp_path)
    setup = _access_setup()
    access_receipt = _stamp_receipt(setup["access.json"], skill, rev)
    gitlab_access_receipt = _stamp_receipt(setup["gitlab-access.json"], skill, rev)
    ctx = _context(setup)
    plan_digest = "a" * 64

    def _make_receipt(
        kind: str,
        operation: str,
        resource_id: object,
        records: list[JSONObject],
        *,
        truncated: bool = False,
    ) -> JSONObject:
        return _stamp_receipt(
            {
                "schema_version": "1.1",
                "kind": kind,
                "status": STATUS.PASS,
                "captured_at": NOW.isoformat().replace("+00:00", "Z"),
                "execution_host": ctx["execution_host"],
                "origin": ctx["origin"],
                "target": {"kind": "project", "reference": ctx["target_path"]},
                "target_file": "~/.ci-skills/target.toml",
                "target_source": "env:CI_SKILLS_TARGET_FILE;argv:--project",
                "identity": {
                    **setup["gitlab-access.json"]["identity"],
                    "web_url": f"{ctx['origin']}/{ctx['username']}",
                },
                "verified_target": {
                    **setup["gitlab-access.json"]["target"],
                    "web_url": f"{ctx['origin']}/{ctx['target_path']}",
                },
                "credential_source": ctx["credential_source"],
                "credential_digest": ctx["credential_digest"],
                "skill": {
                    "revision": {"source": "git"},
                    "consuming_project": {"commit": None, "source": None},
                },
                "operation": operation,
                "phase": "READ",
                "mutated": False,
                "plan_digest": plan_digest,
                "plan": {
                    "operation": operation,
                    "target_kind": "project",
                    "target_reference": ctx["target_path"],
                    "resource_id": resource_id,
                    "project_ids": None,
                    "confirmation_ready": True,
                    "fields": [],
                    "body_sha256": "b" * 64,
                    "plan_digest": plan_digest,
                    "one_time_sink_required": False,
                },
                "records": records,
                "readback": {
                    "verified": True,
                    "target_id": ctx["target_id"],
                    "record_count": len(records),
                    "truncated": truncated,
                },
                "errors": [],
                "summary": {"record_count": len(records), "error_count": 0},
            },
            skill,
            rev,
        )

    mr_record: JSONObject = {
        "id": 101,
        "iid": 12,
        "title": "Harden CI",
        "state": "opened",
        "source_branch": "feat/harden",
        "target_branch": "main",
        "draft": False,
        "author": "alice",
        "labels": ["ci"],
        "milestone_id": None,
        "merge_status": "can_be_merged",
        "detailed_merge_status": "mergeable",
        "sha": "c" * 40,
        "updated_at": "2026-12-20T10:00:00Z",
        "web_url": f"{ctx['origin']}/{ctx['target_path']}/-/merge_requests/12",
    }
    wiki_record: JSONObject = {
        "slug": "ops/runbook",
        "title": "Ops Runbook",
        "format": "markdown",
        "encoding": "UTF-8",
        "content": "hello",
    }

    valid = ACCEPTANCE.evaluate(
        {},
        {
            "access.json": access_receipt,
            "gitlab-access.json": gitlab_access_receipt,
            "mr-get.json": _make_receipt(
                "gitlab_merge_request", "get", 12, [mr_record]
            ),
            "mr-list-empty.json": _make_receipt(
                "gitlab_merge_request", "list", None, [], truncated=False
            ),
            "wiki-get.json": _make_receipt(
                "gitlab_wiki", "get", "ops/runbook", [wiki_record]
            ),
        },
        skill,
        NOW,
        max_age_days=MAX_AGE_DAYS,
        aggregate=False,
    )
    assert valid["status"] == STATUS.PASS, valid["problems"]

    # Tampered get cases: empty records, multiple records, truncated=True, wrong resource ID
    tampered_cases = {
        "empty": _make_receipt("gitlab_merge_request", "get", 12, []),
        "multi": _make_receipt(
            "gitlab_merge_request", "get", 12, [mr_record, {**mr_record, "iid": 13}]
        ),
        "truncated": _make_receipt(
            "gitlab_merge_request", "get", 12, [mr_record], truncated=True
        ),
        "wrong-iid": _make_receipt("gitlab_merge_request", "get", 99, [mr_record]),
        "wrong-slug": _make_receipt("gitlab_wiki", "get", "other/page", [wiki_record]),
    }
    for label, receipt in tampered_cases.items():
        blocked = ACCEPTANCE.evaluate(
            {},
            {
                "access.json": access_receipt,
                "gitlab-access.json": gitlab_access_receipt,
                f"{label}.json": receipt,
            },
            skill,
            NOW,
            max_age_days=MAX_AGE_DAYS,
            aggregate=False,
        )
        assert blocked["status"] == STATUS.BLOCKED, label
        assert f"{label}.json:resource_read_get_mismatch" in blocked["problems"], label


def test_schema_validator_cache_reuses_invalidates_and_sanitizes_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stat-keyed schema cache hits, invalidates on dir edits, and raises SpecificationError."""
    schemas_dir = tmp_path / "schemas"
    schemas_dir.mkdir()
    schema_file = schemas_dir / "sample.schema.json"
    schema_file.write_text(
        json.dumps(
            {
                "$id": "https://example.test/sample.schema.json",
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ACCEPTANCE.schema_module, "SCHEMA_DIRECTORY", schemas_dir)
    ACCEPTANCE._cached_specification_validator.cache_clear()

    skill = REPO_ROOT / "ci-skills"
    review = ACCEPTANCE.AcceptanceReview({}, {}, skill, NOW, max_age_days=MAX_AGE_DAYS)
    try:
        # First call misses cache, second hits cache
        review.validate_receipt_schema({"ok": True}, "sample.schema.json")
        info_first = ACCEPTANCE._cached_specification_validator.cache_info()
        assert info_first.misses == 1
        assert info_first.hits == 0
        assert info_first.maxsize == ACCEPTANCE.SCHEMA_VALIDATOR_CACHE_MAXSIZE

        review.validate_receipt_schema({"ok": False}, "sample.schema.json")
        info_second = ACCEPTANCE._cached_specification_validator.cache_info()
        assert info_second.misses == 1
        assert info_second.hits == 1

        # Invalid receipt raises sanitized SpecificationError (not raw ValidationError)
        with pytest.raises(
            ACCEPTANCE.SpecificationError, match=r"^invalid_specification:"
        ):
            review.validate_receipt_schema(
                {"secret_field": "raw"}, "sample.schema.json"
            )

        # Editing schema invalidates cache and enforces new schema immediately
        schema_file.write_text(
            json.dumps(
                {
                    "$id": "https://example.test/sample.schema.json",
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "required": ["ok", "extra"],
                    "properties": {
                        "ok": {"type": "boolean"},
                        "extra": {"type": "integer"},
                    },
                    "additionalProperties": False,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ACCEPTANCE.SpecificationError):
            review.validate_receipt_schema({"ok": True}, "sample.schema.json")
        assert ACCEPTANCE._cached_specification_validator.cache_info().misses == 2

        # Adding a sibling schema file also invalidates the directory signature
        extra_schema = schemas_dir / "sibling.schema.json"
        extra_schema.write_text(
            json.dumps(
                {
                    "$id": "https://example.test/sibling.schema.json",
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                }
            ),
            encoding="utf-8",
        )
        review.validate_receipt_schema({"ok": True, "extra": 1}, "sample.schema.json")
        assert ACCEPTANCE._cached_specification_validator.cache_info().misses == 3

        # Removing sibling restores the v2 signature (cache hit) and prevents
        # loading the removed schema; switching SCHEMA_DIRECTORY causes a miss.
        extra_schema.unlink()
        review.validate_receipt_schema({"ok": True, "extra": 1}, "sample.schema.json")
        assert ACCEPTANCE._cached_specification_validator.cache_info().hits == 3
        with pytest.raises(FileNotFoundError):
            review.validate_receipt_schema({}, "sibling.schema.json")

        alt_dir = tmp_path / "schemas-alt"
        alt_dir.mkdir()
        (alt_dir / "sample.schema.json").write_text(
            schema_file.read_text(encoding="utf-8"), encoding="utf-8"
        )
        monkeypatch.setattr(ACCEPTANCE.schema_module, "SCHEMA_DIRECTORY", alt_dir)
        review.validate_receipt_schema({"ok": True, "extra": 1}, "sample.schema.json")
        assert ACCEPTANCE._cached_specification_validator.cache_info().misses == 5
    finally:
        review.close()
        ACCEPTANCE._cached_specification_validator.cache_clear()


def test_combo_read_selector_verified_enforces_operation_and_resource_id() -> None:
    """Verify combo readback selector checks enforce plan.operation and plan.resource_id."""
    digest = "d" * 64
    base_req = {
        "execution_host": "test-host",
        "origin": "https://gitlab.example.test",
        "username": "ci-bot",
        "identity_id": 9,
        "credential_source": "file:path:abc",
        "credential_digest": "sha256:" + "a" * 64,
        "target_kind": "project",
        "target_id": 42,
        "target_path": "team/repo",
    }
    base_rec: dict[str, Any] = {
        "schema_version": "1.1",
        "status": STATUS.PASS,
        "captured_at": NOW.isoformat(),
        "execution_host": "test-host",
        "origin": "https://gitlab.example.test",
        "tested_revision": "1" * 40,
        "identity": {
            "id": 9,
            "username": "ci-bot",
            "web_url": "https://gitlab.example.test/ci-bot",
        },
        "verified_target": {
            "kind": "project",
            "id": 42,
            "full_path": "team/repo",
            "web_url": "https://gitlab.example.test/team/repo",
        },
        "credential_source": "file:path:abc",
        "credential_digest": "sha256:" + "a" * 64,
        "target_source": "env:CI_SKILLS_TARGET",
        "skill": {
            "algorithm": "sha256-tree-v1",
            "digest": "b" * 64,
            "functional_digest": digest,
            "file_count": 100,
            "revision": {
                "source": "installer_record",
                "value": "1" * 40,
                "verified": True,
            },
            "consuming_project": {"commit": None, "source": None},
        },
        "errors": [],
        "phase": "READ",
        "mutated": False,
        "result_action": None,
    }

    for kind, op, rid, valid_record, bad_record in (
        ("gitlab_job", "trace", 901, {"job_id": 901}, {"job_id": 902}),
        (
            "gitlab_pipeline",
            "triage",
            301,
            {"pipeline": {"id": 301}},
            {"pipeline": {"id": 302}},
        ),
        ("gitlab_merge_request", "audit", 12, {"mr": {"iid": 12}}, {"mr": {"iid": 13}}),
    ):
        good = {
            **deepcopy(base_rec),
            "kind": kind,
            "operation": op,
            "plan": {"operation": op, "resource_id": rid},
            "records": [valid_record],
            "readback": {
                "verified": True,
                "target_id": 42,
                "record_count": 1,
                "truncated": False,
            },
            "summary": {"record_count": 1, "error_count": 0},
        }
        req = {**base_req, "kind": kind, "operation": op, "result_action": None}
        assert (
            ACCEPTANCE._check_gitlab_receipt(
                f"{op}.json", good, req, digest, NOW, MAX_AGE_DAYS
            )
            == []
        )

        # Mismatched record selector
        wrong = deepcopy(good)
        wrong["records"] = [bad_record]
        assert (
            f"{op}.json:combo_read_selector_mismatch"
            in ACCEPTANCE._check_gitlab_receipt(
                f"{op}.json", wrong, req, digest, NOW, MAX_AGE_DAYS
            )
        )

        # Mismatched plan.operation
        wrong_op = deepcopy(good)
        wrong_op["plan"]["operation"] = "list"
        assert (
            f"{op}.json:combo_read_selector_mismatch"
            in ACCEPTANCE._check_gitlab_receipt(
                f"{op}.json", wrong_op, req, digest, NOW, MAX_AGE_DAYS
            )
        )

        # Empty records when resource_id is set
        empty = deepcopy(good)
        empty["records"] = []
        empty["readback"]["record_count"] = 0
        empty["summary"]["record_count"] = 0
        assert (
            f"{op}.json:combo_read_selector_mismatch"
            in ACCEPTANCE._check_gitlab_receipt(
                f"{op}.json", empty, req, digest, NOW, MAX_AGE_DAYS
            )
        )

        assert not ACCEPTANCE._combo_read_selector_verified(
            kind, op, {"plan": {"operation": op, "resource_id": True}}, [valid_record]
        )
        assert not ACCEPTANCE._combo_read_selector_verified(
            kind, op, {"plan": {"operation": op, "resource_id": rid}}, ["not-a-dict"]
        )

    # trace MUST reject plan.resource_id=None (always requires --job-id); triage/audit/list allow None
    assert not ACCEPTANCE._combo_read_selector_verified(
        "gitlab_job",
        "trace",
        {"plan": {"operation": "trace", "resource_id": None}},
        [{"job_id": 901}],
    )
    assert ACCEPTANCE._combo_read_selector_verified(
        "gitlab_pipeline",
        "triage",
        {"plan": {"operation": "triage", "resource_id": None}},
        [{"pipeline": {"id": 301}}],
    )
    assert ACCEPTANCE._combo_read_selector_verified(
        "gitlab_merge_request",
        "audit",
        {"plan": {"operation": "audit", "resource_id": None}},
        [],
    )
    assert ACCEPTANCE._combo_read_selector_verified(
        "gitlab_pipeline",
        "list",
        {"plan": {"operation": "list", "resource_id": None}},
        [],
    )
    assert ACCEPTANCE._combo_read_selector_verified(
        "gitlab_pipeline",
        "list",
        {"plan": {"operation": "list", "resource_id": 1}},
        [{}],
    )
