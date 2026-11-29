"""Check exact tracked cleanup and refusal to delete a changed Agent identity."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from types import SimpleNamespace
from typing import Final
from unittest.mock import Mock, call, create_autospec

import pytest
import test_gitlab_agent_existing as ORIGINAL
from conftest import import_script_module
from test_gitlab_agent_connection import (
    installed_ownership as installed_ownership,  # noqa: PLC0414 - shared pytest fixture
)
from test_gitlab_agent_existing import (
    existing as existing,  # noqa: PLC0414 - shared pytest fixture
)
from test_gitlab_agent_recovery import (
    recovery_baseline as recovery_baseline,  # noqa: PLC0414 - shared pytest fixture
)

DELETE = import_script_module("lib.python.core.gitlab.cluster_agent.delete")
ABSENCE = import_script_module("lib.python.core.gitlab.cluster_agent.absence")
KINDS = import_script_module("lib.python.core.kubernetes.kinds")
TERMS = import_script_module("lib.python.core.gitlab.cluster_agent.terms")
REPORT = import_script_module("lib.python.core.report")
RECOVERY = ORIGINAL.RECOVERY
RECOVERY_TEST = ORIGINAL.RECOVERY_TEST
PROVIDER = ORIGINAL.PROVIDER
KUBERNETES = ORIGINAL.KUBERNETES
HELM = ORIGINAL.HELM
INSTALL = ORIGINAL.INSTALL_TEST
REGISTRATION = ORIGINAL.REGISTRATION
KUBE_AGENT = ORIGINAL.CONNECT_TEST.POD

NAMESPACE: Final = ORIGINAL.NAMESPACE
CLUSTER_UID: Final = RECOVERY_TEST.CLUSTER_UID
NAMESPACE_UID: Final = RECOVERY_TEST.NAMESPACE_UID
ORIGIN: Final = RECOVERY_TEST.ORIGIN
ORIGIN_FIELD: Final = "origin"
OTHER_ORIGIN: Final = "https://gitlab.other.example"
ORIGIN_ENDING_IN_X: Final = f"{ORIGIN}X"
FOREIGN_PROJECT_PATH: Final = "other/agent-consumer"
AGENT_ID: Final = RECOVERY_TEST.AGENT_ID
TOKEN_ID: Final = ORIGINAL.TOKEN_ID
SELECTED: Final = replace(
    ORIGINAL.SELECTION,
    release=RECOVERY_TEST.SELECTION.release_name(
        ORIGINAL.SELECTION.scope, ORIGINAL.SELECTION.agent_name
    ),
)
RELEASE: Final = replace(INSTALL.DEPLOYED, name=SELECTED.release)
STORAGE: Final = replace(
    INSTALL.STORAGE_IDENTITY, name=f"sh.helm.release.v1.{SELECTED.release}.v1"
)
AGENT: Final = ORIGINAL.CONNECT_TEST.AGENT
ABSENT: Final = "ABSENT"
PRESENT: Final = "PRESENT"
DELETING: Final = "DELETING"
CHANGED_UID: Final = "different-native-uid"
NEW_VERSION: Final = "142"
TIMEOUT: Final = ORIGINAL.TIMEOUT
SHORT_BUDGET: Final = 0.5
CLOCK_START: Final = 100.0
INVALID_BUDGETS: Final = (0.0, float("nan"))
DELETE_TIMEOUT: Final = "agent_delete_timeout"
UNVERIFIED_ABSENCE: Final = "agent_delete_native_absence_unverified"
FUNCTIONAL_DIGEST: Final = "functional_digest"
INITIAL_DIGEST: Final = "c" * 64
CHANGED_DIGEST: Final = "d" * 64
DELETION_STARTED: Final = "2026-01-01T00:00:00Z"
STATE: Final = ORIGINAL.STATE
RESOURCES: Final = ORIGINAL.RESOURCES
UID: Final = ORIGINAL.RESOURCE_UID
NAMESPACE_ROW: Final = ("Namespace", NAMESPACE, "")
CONFIGMAP_ROW: Final = ("ConfigMap", RECOVERY_TEST.RECORD_NAME, NAMESPACE)
POD_ROW: Final = ("Pod", ORIGINAL.CONNECT_TEST.POD_NAME, NAMESPACE)
STORAGE_ROW: Final = ("Secret", STORAGE.name, NAMESPACE)
RELEASE_STORAGE_NAME: Final = "release_storage_name"
WRONG_STORAGE_NAME: Final = f"{STORAGE.name}-stale"
ABSENT_SCOPE: Final = ABSENCE.LogicalAgentAbsence(
    SELECTED.project, SELECTED.release, CLUSTER_UID
)
REPLICA_SET_KIND: Final = KINDS.REPLICA_SET_KIND
LEASE_KIND: Final = KINDS.LEASE_KIND
LEASE_ROW: Final = (LEASE_KIND, KUBE_AGENT.agent_lease_name(AGENT_ID), NAMESPACE)
REPLICA_SET_NAME: Final = "agent-workload-replica-{index}"
REPLICA_SET_UID: Final = "replica-set-uid-{index}"
LEASE_UID: Final = "lease-uid-{index}"
AGENT_POD_LIMIT: Final = TERMS.AGENT_POD_LIMIT
EXTRA_POD_NAME: Final = "agent-workload-pod-{index}"
EXTRA_POD_UID: Final = "extra-pod-uid-{index}"
PENDING: Final = "PENDING"
CONNECTED: Final = ORIGINAL.CONNECTED
VERIFIED: Final = ORIGINAL.VERIFIED

Identity = tuple[str, str, str]


def _identity(row: dict[str, object]) -> Identity:
    """Extract the original kind, name and namespace as one exact key."""
    return str(row["kind"]), str(row["name"]), str(row["namespace"])


def _native(row: dict[str, object]) -> dict[str, object]:
    """Encode the native metadata required for exact return-to-owner checks."""
    kind, name, namespace = _identity(row)
    return {
        "apiVersion": row["api_version"],
        "kind": kind,
        "metadata": {
            "name": name,
            **({"namespace": namespace} if namespace else {}),
            "uid": row[UID],
            "labels": dict(RECOVERY_TEST.LABELS),
            "annotations": {
                ORIGINAL.CHART_TEST.RELEASE_NAME: SELECTED.release,
                ORIGINAL.CHART_TEST.RELEASE_NAMESPACE: NAMESPACE,
            },
        },
    }


@pytest.fixture
def tracked(
    existing: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Start with every original identity present and simulate only exact writes."""
    record = deepcopy(existing.record)
    document = record.document
    document["release"] = RELEASE.name
    document["release_storage_name"] = STORAGE.name
    for row in document[RESOURCES]:
        if row[UID] == STORAGE.uid:
            row["name"] = STORAGE.name
    rows = {_identity(row): row for row in document[RESOURCES]}
    case = SimpleNamespace(
        selection=SELECTED,
        gitlab=existing.gitlab,
        record=record,
        journal=deepcopy(record),
        rows=rows,
        objects={identity: _native(row) for identity, row in rows.items()},
        agent=AGENT,
        token=existing.token,
        tokens=(existing.token,),
        release=RELEASE,
        storage=STORAGE,
    )

    def delete_object(
        kind: str, name: str, namespace: str, *, expected_uid: str
    ) -> None:
        """Model a guarded native deletion, including namespace finalization."""
        identity = (kind, name, namespace)
        assert case.objects[identity]["metadata"][UID] == expected_uid
        del case.objects[identity]
        if identity == CONFIGMAP_ROW:
            case.journal = None
        if identity == STORAGE_ROW:
            case.release = case.storage = None
        if identity == NAMESPACE_ROW:
            assert CONFIGMAP_ROW in case.objects
            del case.objects[CONFIGMAP_ROW]
            case.journal = None

    def delete_token(agent_id: int, expected: object) -> bool:
        """Retire only the original token and preserve independent read paths."""
        assert (agent_id, expected) == (AGENT_ID, case.token)
        case.token = None
        case.tokens = ()
        return True

    def delete_agent(expected: object) -> bool:
        """Retire the original registration."""
        assert expected == case.agent
        case.agent = None
        return True

    def transition(_prior: object, document: dict[str, object]) -> object:
        """Record the native journals returned by a conditional replacement."""
        case.journal = RECOVERY.RecoveryRecord(
            record.uid, NEW_VERSION, deepcopy(document)
        )
        return deepcopy(case.journal)

    case.kube = create_autospec(KUBERNETES.KubernetesService, instance=True)
    case.kube.read.side_effect = lambda kind, name, namespace: deepcopy(
        case.objects.get((kind, name, namespace))
    )
    case.kube.delete.side_effect = delete_object
    case.provider = create_autospec(PROVIDER.AgentProvider, instance=True)
    case.provider.project.return_value = SELECTED.project
    case.provider.read_agent.side_effect = lambda *_: case.agent
    case.provider.find_agent.side_effect = lambda *_: case.agent
    case.provider.read_token.side_effect = lambda *_: case.token
    case.provider.list_tokens.side_effect = lambda *_: case.tokens
    case.provider.delete_agent.side_effect = delete_agent
    case.provider.delete_token.side_effect = delete_token
    case.helm = create_autospec(HELM.HelmClient, instance=True)
    case.helm.status.side_effect = lambda *_args, **_kwargs: case.release
    case.store = create_autospec(RECOVERY.AgentRecoveryStore, instance=True)
    case.store.name = RECOVERY_TEST.RECORD_NAME
    case.store.read.side_effect = lambda: deepcopy(case.journal)
    case.store.replace.side_effect = transition
    case.scope = Mock(return_value=(CLUSTER_UID, NAMESPACE_UID))
    case.helm_storage = Mock(side_effect=lambda *_args, **_kwargs: case.storage)
    case.namespace_guard = Mock()
    case.logical = Mock(return_value=ABSENT_SCOPE)
    monkeypatch.setattr(
        DELETE, "time", SimpleNamespace(monotonic=Mock(return_value=CLOCK_START))
    )
    for name, mock in (
        ("AgentProvider", case.provider),
        ("HelmClient", case.helm),
        ("AgentRecoveryStore", case.store),
    ):
        monkeypatch.setattr(DELETE, name, Mock(return_value=mock))
    for name, mock in (
        ("read_agent_cluster_scope", case.scope),
        ("read_helm_storage", case.helm_storage),
        ("verify_agent_namespace_cleanup", case.namespace_guard),
        ("verify_agent_logical_absence", case.logical),
    ):
        monkeypatch.setattr(DELETE, name, mock)
    trace = Mock()
    for name, mock in (
        ("gitlab", case.provider),
        ("kube", case.kube),
        ("journal", case.store),
        ("guard", case.namespace_guard),
        ("absence", case.logical),
    ):
        trace.attach_mock(mock, name)
    case.trace = trace
    return case


def _delete(case: SimpleNamespace, *, timeout: float = TIMEOUT) -> DELETE.AgentCleanup:
    """Delete only the exact native owner record supplied by the caller."""
    return DELETE.delete_tracked_agent(
        case.gitlab, case.kube, case.selection, case.record, timeout=timeout
    )


def _own_namespace(case: SimpleNamespace) -> None:
    """Select a run-owned namespace and record the Namespace row as created.

    :param case: Tracked delete harness to change.
    """
    case.selection = replace(
        SELECTED, scope=replace(SELECTED.scope, owns_namespace=True)
    )
    case.record.document["created"]["namespace"] = True
    case.rows[NAMESPACE_ROW]["created"] = True
    case.journal = deepcopy(case.record)


@pytest.mark.parametrize("owns_namespace", (False, True), ids=("borrowed", "owned"))
def test_tracked_delete_removes_only_original_native_ids(
    tracked: SimpleNamespace, owns_namespace: bool
) -> None:
    """A fresh delete proves all old identities absent and protects borrowed state."""
    case = tracked
    if owns_namespace:
        _own_namespace(case)
    # Preserve the configured hostname spelling when trimming the path slash.
    case.record.document[ORIGIN_FIELD] = ORIGIN_ENDING_IN_X
    case.journal = deepcopy(case.record)
    case.gitlab.session.origin = f"{ORIGIN_ENDING_IN_X}/"
    before = deepcopy(case.record)
    original_token = case.token

    result = _delete(case, timeout=SHORT_BUDGET)

    assert result.ownership == before
    assert result.absence == ABSENT_SCOPE
    assert (
        result.agent_present is result.token_present is result.release_present is True
    )
    assert result.present == frozenset(row[UID] for row in case.rows.values())
    DELETE.AgentProvider.assert_called_once_with(case.gitlab)
    DELETE.AgentRecoveryStore.assert_called_once_with(
        case.kube,
        case.selection,
        case.gitlab.session.origin,
        CLUSTER_UID,
        NAMESPACE_UID,
    )
    DELETE.HelmClient.assert_called_once_with(case.kube)
    case.helm.status.assert_called_once_with(
        RELEASE.name, NAMESPACE, timeout=SHORT_BUDGET
    )
    case.helm_storage.assert_called_once_with(case.kube, RELEASE)
    scope_reads = 2 if owns_namespace else 1
    assert case.scope.call_args_list == [call(case.kube, NAMESPACE)] * scope_reads
    case.provider.find_agent.assert_called_once_with(AGENT.name)
    case.provider.list_tokens.assert_called_once_with(AGENT_ID)
    case.logical.assert_called_once_with(
        case.gitlab, case.kube, case.selection, timeout=SHORT_BUDGET
    )
    assert {_identity(row): (row[UID], row[STATE]) for row in result.resources} == {
        key: (row[UID], ABSENT if row["created"] else PRESENT)
        for key, row in case.rows.items()
    }
    assert case.record == before
    case.store.replace.assert_called_once()
    replaced, updated = case.store.replace.call_args.args
    assert replaced == before
    assert updated == {**before.document, STATE: DELETING}
    case.provider.delete_token.assert_called_once_with(AGENT_ID, original_token)
    case.provider.delete_agent.assert_called_once_with(AGENT)

    deleted = case.kube.delete.call_args_list
    expected = {key: row[UID] for key, row in case.rows.items() if row["created"]}
    if owns_namespace:
        del expected[CONFIGMAP_ROW]
    assert len(deleted) == len(expected)
    assert {item.args: item.kwargs.get("expected_uid") for item in deleted} == expected
    kinds = [item.args[0] for item in deleted]
    assert kinds.index("Deployment") < kinds.index("Pod")

    events = [item[0] for item in case.trace.mock_calls]
    assert events.index("journal.replace") < events.index("gitlab.delete_token")
    assert events.index("gitlab.delete_token") < events.index("gitlab.delete_agent")
    assert events.index("gitlab.delete_agent") < events.index("kube.delete")
    assert events[-1] == "absence"
    assert case.provider.read_agent.call_args_list == [call(AGENT_ID)] * 2
    assert case.provider.read_token.call_args_list == [call(AGENT_ID, TOKEN_ID)] * 2
    reads = {key: 2 for key in case.rows}
    if owns_namespace:
        # The record has no Lease row, so delete reads the Agent's Lease once.
        reads[LEASE_ROW] = 1
    assert Counter(item.args for item in case.kube.read.call_args_list) == reads
    if owns_namespace:
        case.namespace_guard.assert_called_once()
        assert case.namespace_guard.call_args.args == (
            case.kube,
            NAMESPACE,
            NAMESPACE_UID,
            SELECTED.scope.run_id,
            frozenset(row[UID] for row in case.rows.values()),
        )
        assert case.namespace_guard.call_args.kwargs == {"timeout": SHORT_BUDGET}
        assert deleted[-1].args == NAMESPACE_ROW
        assert case.objects == {}
    else:
        case.namespace_guard.assert_not_called()
        assert case.objects == {NAMESPACE_ROW: _native(case.rows[NAMESPACE_ROW])}


def test_tracked_delete_resume_skips_old_objects_already_absent(
    tracked: SimpleNamespace,
) -> None:
    """An exact DELETING record resumes without issuing repeat native deletes."""
    case = tracked
    case.record.document[STATE] = DELETING
    case.journal = deepcopy(case.record)
    case.token = None
    case.tokens = ()
    del case.objects[POD_ROW]

    result = _delete(case)

    case.store.replace.assert_not_called()
    case.provider.delete_token.assert_not_called()
    case.provider.delete_agent.assert_called_once_with(AGENT)
    assert all(item.args != POD_ROW for item in case.kube.delete.call_args_list)
    assert {_identity(row): row[STATE] for row in result.resources}[POD_ROW] == ABSENT
    assert result.absence == ABSENT_SCOPE


SCOPE_MISMATCH: Final = "agent_delete_scope_mismatch"
JOURNAL_CHANGED: Final = "agent_delete_journal_changed"
PROJECT_MISMATCH: Final = "agent_delete_project_mismatch"
REGISTRATION_MISMATCH: Final = "agent_delete_registration_mismatch"
TOKEN_MISMATCH: Final = "agent_delete_token_mismatch"
RELEASE_MISMATCH: Final = "agent_delete_release_mismatch"
RESOURCE_MISMATCH: Final = "agent_delete_resource_mismatch"
RECORD_MISMATCH: Final = "agent_delete_record_mismatch"
CONFIRMATION_MISMATCH: Final = "confirm_plan_mismatch_rerun_live_plan"


def _replace_pod(case: SimpleNamespace) -> None:
    """Present a replacement Kubernetes object at the original native address."""
    case.objects[POD_ROW]["metadata"][UID] = CHANGED_UID


def _named_replacement(case: SimpleNamespace) -> None:
    """Present another Agent for the exact logical name while keeping the old ID."""
    case.provider.find_agent.side_effect = None
    case.provider.find_agent.return_value = replace(AGENT, id=AGENT_ID + 1)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    (
        (
            lambda case: setattr(
                case.scope, "return_value", (CHANGED_UID, NAMESPACE_UID)
            ),
            SCOPE_MISMATCH,
        ),
        (
            lambda case: setattr(
                case, "journal", replace(case.journal, resource_version=NEW_VERSION)
            ),
            JOURNAL_CHANGED,
        ),
        (
            lambda case: setattr(
                case.provider.project,
                "return_value",
                replace(SELECTED.project, id=SELECTED.project.id + 1),
            ),
            PROJECT_MISMATCH,
        ),
        (_named_replacement, REGISTRATION_MISMATCH),
        (
            lambda case: setattr(
                case, "tokens", (case.token, replace(case.token, id=TOKEN_ID + 1))
            ),
            TOKEN_MISMATCH,
        ),
        (
            lambda case: setattr(
                case, "release", replace(RELEASE, revision=ORIGINAL.SECOND_REVISION)
            ),
            RELEASE_MISMATCH,
        ),
        (
            lambda case: setattr(case, "storage", replace(STORAGE, uid=CHANGED_UID)),
            RELEASE_MISMATCH,
        ),
        (_replace_pod, RESOURCE_MISMATCH),
        (lambda case: case.objects.pop(NAMESPACE_ROW), RESOURCE_MISMATCH),
    ),
    ids=(
        "cluster-replaced",
        "journal-advanced",
        "provider-project-replaced",
        "same-name-agent-replaced",
        "unexpected-token-id",
        "helm-revision-replaced",
        "helm-storage-replaced",
        "pod-replaced",
        "borrowed-namespace-missing",
    ),
)
def test_tracked_delete_refuses_one_changed_observation_before_writing(
    tracked: SimpleNamespace,
    mutate: Callable[[SimpleNamespace], object],
    reason: str,
) -> None:
    """One inconsistent preflight observation must prevent every mutation."""
    case = tracked
    mutate(case)

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        _delete(case)

    case.store.replace.assert_not_called()
    case.provider.delete_agent.assert_not_called()
    case.provider.delete_token.assert_not_called()
    case.kube.delete.assert_not_called()
    case.logical.assert_not_called()


@pytest.mark.parametrize(
    ("changed", "reason"),
    (
        (None, None),
        ("journal_replaced", JOURNAL_CHANGED),
        ("missing_chart_uid", RECORD_MISMATCH),
    ),
)
def test_pending_installation_compensation_rejects_changed_or_incomplete_journal(
    tracked: SimpleNamespace, changed: str | None, reason: str | None
) -> None:
    """One fixture varies a single post-install recovery boundary per rejection."""
    case = tracked
    _pending(case)
    if changed == "journal_replaced":
        case.journal = replace(case.journal, resource_version=NEW_VERSION)
    elif changed == "missing_chart_uid":
        rows = case.record.document[RESOURCES]
        rows.remove(next(row for row in rows if row["kind"] == "Deployment"))

    args = (case.gitlab, case.kube, case.selection, case.record)
    if reason is None:
        result = DELETE.compensate_installed_agent(*args, timeout=TIMEOUT)
        assert result.absence == ABSENT_SCOPE
        assert set(case.objects) == {NAMESPACE_ROW}
        assert case.journal is None
        assert case.agent is None
        assert case.token is None
        case.store.replace.assert_called_once()
        case.namespace_guard.assert_not_called()
    else:
        before = _delete_snapshot(case)
        with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
            DELETE.compensate_installed_agent(*args, timeout=TIMEOUT)
        _assert_no_delete_writes(case)
        assert _delete_snapshot(case) == before


def _delete_snapshot(case: SimpleNamespace) -> str:
    """Freeze the caller record, read-back journal, and native object rows."""
    return json.dumps(
        (asdict(case.record), asdict(case.journal), sorted(case.objects.items())),
        sort_keys=True,
    )


def _assert_no_delete_writes(case: SimpleNamespace) -> None:
    """Prove no journal, provider, or Kubernetes mutation was attempted."""
    case.store.replace.assert_not_called()
    case.kube.delete.assert_not_called()
    case.provider.delete_agent.assert_not_called()
    case.provider.delete_token.assert_not_called()
    case.logical.assert_not_called()


@pytest.mark.parametrize(
    ("state", "changed", "reason"),
    (
        pytest.param(CONNECTED, None, None, id="connected"),
        pytest.param(VERIFIED, None, None, id="verified"),
        pytest.param(PENDING, None, None, id="pending"),
        pytest.param(DELETING, None, None, id="installation-resume"),
        pytest.param(
            PENDING, "confirmation", CONFIRMATION_MISMATCH, id="changed-confirmation"
        ),
        pytest.param(PENDING, "project", PROJECT_MISMATCH, id="changed-identity"),
        pytest.param(
            CONNECTED, "journal_version", CONFIRMATION_MISMATCH, id="advanced-journal"
        ),
        pytest.param(
            CONNECTED, "candidate_revision", CONFIRMATION_MISMATCH, id="new-candidate"
        ),
        pytest.param(
            CONNECTED,
            FUNCTIONAL_DIGEST,
            CONFIRMATION_MISMATCH,
            id="new-functional-digest",
        ),
        pytest.param(
            CONNECTED, REPLICA_SET_KIND, CONFIRMATION_MISMATCH, id="lost-native-uid"
        ),
    ),
)
def test_public_tracked_delete_plan_and_confirmation(
    tracked: SimpleNamespace, state: str, changed: str | None, reason: str | None
) -> None:
    """Plan the saved install and require one exact observation before writing."""
    # The harness starts from the immutable installed ownership fixture. Only
    # the selected fault changes after planning.
    case = tracked
    if state in (PENDING, DELETING):
        _pending(case)
    case.record.document[STATE] = state
    if state == DELETING:
        case.record = replace(case.record, resource_version=NEW_VERSION)
        case.token = None
        case.tokens = ()
        case.release = case.storage = None
        del case.objects[STORAGE_ROW]
    case.journal = deepcopy(case.record)
    case.gitlab.session.skill = {
        "revision": {"value": "a" * 40},
        FUNCTIONAL_DIGEST: INITIAL_DIGEST,
    }
    if changed == REPLICA_SET_KIND:
        _record_rows(case, [_replica_set(0)], native=True)
    baseline = _delete_snapshot(case)
    args = (case.gitlab, case.kube, case.selection, case.record)
    digest = DELETE.plan_tracked_delete(*args, timeout=TIMEOUT)

    # Bind the saved confirmation to the caller's immutable intent and the
    # native identities observed during planning.
    assert digest == REPORT.plan_digest(
        {
            "operation": TERMS.DELETE,
            "ownership": case.record.document,
            "journal_uid": case.record.uid,
            "journal_version": case.record.resource_version,
            "present_uids": sorted(case.rows[key][UID] for key in case.objects),
            "agent_present": True,
            "token_present": state != DELETING,
            "release_present": state != DELETING,
            "candidate_revision": case.gitlab.session.skill["revision"]["value"],
            FUNCTIONAL_DIGEST: INITIAL_DIGEST,
        }
    )
    _assert_no_delete_writes(case)
    assert _delete_snapshot(case) == baseline

    if changed == "journal_version":
        case.record = replace(case.record, resource_version=NEW_VERSION)
        case.journal = deepcopy(case.record)
    elif changed == "candidate_revision":
        case.gitlab.session.skill["revision"]["value"] = "b" * 40
    elif changed == FUNCTIONAL_DIGEST:
        case.gitlab.session.skill[FUNCTIONAL_DIGEST] = CHANGED_DIGEST
    elif changed == REPLICA_SET_KIND:
        del case.objects[_identity(_replica_set(0))]
    elif changed == "confirmation":
        digest = "0" * 64
    elif changed == "project":
        case.provider.project.return_value = replace(
            SELECTED.project, id=SELECTED.project.id + 1
        )

    current = (case.gitlab, case.kube, case.selection, case.record)
    if reason is not None:
        before = (_delete_snapshot(case), case.agent, case.token, case.tokens)
        with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
            DELETE.delete_tracked_agent(*current, timeout=TIMEOUT, confirmation=digest)
        _assert_no_delete_writes(case)
        assert (_delete_snapshot(case), case.agent, case.token, case.tokens) == before
        return

    original = deepcopy(case.record)
    token = case.token
    result = DELETE.delete_tracked_agent(*current, timeout=TIMEOUT, confirmation=digest)

    assert result.ownership == case.record == original
    assert result.absence == ABSENT_SCOPE
    assert {_identity(row): (row[UID], row[STATE]) for row in result.resources} == {
        key: (row[UID], ABSENT if row["created"] else PRESENT)
        for key, row in case.rows.items()
    }
    assert case.objects == {NAMESPACE_ROW: _native(case.rows[NAMESPACE_ROW])}
    assert case.journal is case.agent is case.token is None
    case.provider.delete_agent.assert_called_once_with(AGENT)
    if state == DELETING:
        assert result.release_present is result.token_present is False
        assert STORAGE.uid not in result.present
        case.store.replace.assert_not_called()
        case.provider.delete_token.assert_not_called()
        assert all(item.args != STORAGE_ROW for item in case.kube.delete.call_args_list)
    else:
        case.store.replace.assert_called_once_with(
            original, {**original.document, STATE: DELETING}
        )
        case.provider.delete_token.assert_called_once_with(AGENT_ID, token)


def _replica_set(index: int) -> dict[str, object]:
    """Build the ownership row connect writes for one controlling ReplicaSet.

    :param index: Distinguishes the name and UID of each ReplicaSet.
    :returns: Created, present ReplicaSet row in the Agent namespace.
    """
    return REGISTRATION.observed_resource(
        REPLICA_SET_KIND,
        REPLICA_SET_NAME.format(index=index),
        NAMESPACE,
        REPLICA_SET_UID.format(index=index),
        created=True,
        api_version=KINDS.APPS_API_VERSION,
    )


def _lease(index: int) -> dict[str, object]:
    """Build the ownership row connect writes for an agentk Lease.

    :param index: 0 names this Agent's Lease; another value names the Lease of
        Agent ID ``AGENT_ID + index``, so each row has its own name and UID.
    :returns: Created, present Lease row in the Agent namespace.
    """
    return REGISTRATION.observed_resource(
        LEASE_KIND,
        KUBE_AGENT.agent_lease_name(AGENT_ID + index),
        NAMESPACE,
        LEASE_UID.format(index=index),
        created=True,
        api_version=KINDS.COORDINATION_API_VERSION,
    )


def _extra_pods(count: int) -> list[dict[str, object]]:
    """Build Pod rows that connect writes for more connected Pods.

    :param count: Number of Pod rows besides the baseline ``POD_ROW``.
    :returns: Created, present Pod rows in the Agent namespace, each with its own
        name and UID.
    """
    return [
        REGISTRATION.observed_resource(
            KINDS.POD_KIND,
            EXTRA_POD_NAME.format(index=index),
            NAMESPACE,
            EXTRA_POD_UID.format(index=index),
            created=True,
        )
        for index in range(count)
    ]


def _pending(case: SimpleNamespace) -> None:
    """Turn the harness into a PENDING install journal without a Pod row.

    :param case: Tracked delete harness to change.
    """
    case.record.document[STATE] = PENDING
    case.record.document[RESOURCES].remove(case.rows.pop(POD_ROW))
    del case.objects[POD_ROW]
    case.journal = deepcopy(case.record)


def _runtime_rows(replica_sets: int, leases: int) -> list[dict[str, object]]:
    """Build fresh ReplicaSet and Lease rows.

    :param replica_sets: Number of ReplicaSet rows.
    :param leases: Number of Lease rows.
    :returns: New row objects; no two cases share one.
    """
    return [
        *(_replica_set(index) for index in range(replica_sets)),
        *(_lease(index) for index in range(leases)),
    ]


def _record_rows(
    case: SimpleNamespace, rows: list[dict[str, object]], *, native: bool
) -> None:
    """Add rows to the ownership record and the journal read back for it.

    :param case: Tracked delete harness to change.
    :param rows: Ownership rows to append.
    :param native: Whether the cluster still holds each recorded object.
    """
    for row in rows:
        case.record.document[RESOURCES].append(row)
        case.rows[_identity(row)] = row
        if native:
            case.objects[_identity(row)] = _native(row)
    case.journal = deepcopy(case.record)


def _assert_nothing_read_or_written(case: SimpleNamespace) -> None:
    """Check that a rejected record caused no native read and no write.

    :param case: Tracked delete harness after the rejected call.
    """
    case.scope.assert_not_called()
    case.kube.read.assert_not_called()
    _assert_no_delete_writes(case)


@pytest.mark.parametrize(
    ("pending", "pods", "replica_sets", "leases"),
    (
        pytest.param(False, AGENT_POD_LIMIT, 0, 0, id="pods-over-bound"),
        pytest.param(False, 0, AGENT_POD_LIMIT + 1, 0, id="replica-sets-over-bound"),
        pytest.param(False, 0, 0, 2, id="two-leases"),
        pytest.param(True, 1, 0, 0, id="installation-only-pod"),
        pytest.param(True, 0, 1, 0, id="installation-only-replica-set"),
        pytest.param(True, 0, 0, 1, id="installation-only-lease"),
    ),
)
def test_delete_refuses_record_with_runtime_rows_out_of_bounds(
    tracked: SimpleNamespace, pending: bool, pods: int, replica_sets: int, leases: int
) -> None:
    """Refuse an ownership record whose Pod, ReplicaSet or Lease rows connect cannot write.

    ``confirm_fresh_agent_connection`` writes at most ``terms.AGENT_POD_LIMIT``
    connected Pods, one row per distinct ReplicaSet of those Pods and one Lease row,
    in the same update that sets the state CONNECTED, so a PENDING install journal
    has neither runtime kind. ``pods-over-bound`` adds ``AGENT_POD_LIMIT`` Pods to
    the baseline Pod. The passing neighbours are
    ``test_tracked_delete_removes_runtime_rows_at_bound`` and the PENDING
    compensation without runtime rows in
    ``test_pending_installation_compensation_rejects_changed_or_incomplete_journal``.

    :param tracked: Tracked delete harness.
    :param pending: Use the PENDING journal and ``compensate_installed_agent``.
    :param pods: Pod rows added to the record besides the baseline Pod.
    :param replica_sets: ReplicaSet rows added to the record.
    :param leases: Lease rows added to the record.
    """
    case = tracked
    operation = DELETE.delete_tracked_agent
    if pending:
        _pending(case)
        operation = DELETE.compensate_installed_agent
    rows = [*_extra_pods(pods), *_runtime_rows(replica_sets, leases)]
    _record_rows(case, rows, native=True)

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{RECORD_MISMATCH}$"):
        operation(case.gitlab, case.kube, case.selection, case.record, timeout=TIMEOUT)

    _assert_nothing_read_or_written(case)


def test_tracked_delete_removes_runtime_rows_at_bound(
    tracked: SimpleNamespace,
) -> None:
    """Delete the maximum recorded Pods and ReplicaSets and the Lease by UID, in kind order.

    ``terms.AGENT_POD_LIMIT`` bounds both the Pods and the ReplicaSets. The order is
    ``_DELETE_ORDER`` in delete.py: Deployment, then ReplicaSet, then Pod, then
    Lease.

    :param tracked: Tracked delete harness.
    """
    case = tracked
    rows = [*_extra_pods(AGENT_POD_LIMIT - 1), *_runtime_rows(AGENT_POD_LIMIT, 1)]
    _record_rows(case, rows, native=True)
    expected = {key: row[UID] for key, row in case.rows.items() if row["created"]}

    result = _delete(case)

    deleted = case.kube.delete.call_args_list
    assert len(deleted) == len(expected)
    assert {item.args: item.kwargs["expected_uid"] for item in deleted} == expected
    kinds = [item.args[0] for item in deleted]
    assert (
        kinds.index("Deployment")
        < kinds.index(REPLICA_SET_KIND)
        < kinds.index("Pod")
        < kinds.index(LEASE_KIND)
    )
    assert {_identity(row): row[STATE] for row in result.resources} == {
        key: ABSENT if row["created"] else PRESENT for key, row in case.rows.items()
    }
    assert result.present == frozenset(row[UID] for row in case.rows.values())


@pytest.mark.parametrize(
    "gone",
    (
        pytest.param((REPLICA_SET_KIND,), id="replica-set-gone"),
        pytest.param((LEASE_KIND,), id="lease-gone"),
        pytest.param((REPLICA_SET_KIND, LEASE_KIND), id="both-gone"),
    ),
)
def test_tracked_delete_accepts_recorded_runtime_rows_already_gone(
    tracked: SimpleNamespace, gone: tuple[str, ...]
) -> None:
    """A first delete does not require recorded ReplicaSet or Lease objects to exist.

    delete.py excludes ``terms.AGENT_RUNTIME_KINDS`` from the rows that must be present before
    the first write; it deletes the ones still present and reports every one ABSENT.
    ``AgentCleanup.present`` names only the objects read present before the writes.

    :param tracked: Tracked delete harness.
    :param gone: Kinds whose recorded objects no longer exist at the first read.
    """
    case = tracked
    _record_rows(case, _runtime_rows(1, 1), native=True)
    missing = {key: row for key, row in case.rows.items() if key[0] in gone}
    for key in missing:
        del case.objects[key]

    result = _delete(case)

    deleted = {item.args for item in case.kube.delete.call_args_list}
    assert deleted.isdisjoint(missing)
    for key, row in case.rows.items():
        if key[0] in TERMS.AGENT_RUNTIME_KINDS and key not in missing:
            case.kube.delete.assert_any_call(*key, expected_uid=row[UID])
    assert {_identity(row): row[STATE] for row in result.resources} == {
        key: ABSENT if row["created"] else PRESENT for key, row in case.rows.items()
    }
    assert result.present == frozenset(
        row[UID] for key, row in case.rows.items() if key not in missing
    )
    assert (result.agent_present, result.token_present) == (True, True)


def test_tracked_delete_refuses_recorded_pod_already_gone(
    tracked: SimpleNamespace,
) -> None:
    """A first delete still requires every recorded install object, here the Pod.

    Control for the runtime-row exception: only ReplicaSet and Lease rows may be
    absent before the first write.

    :param tracked: Tracked delete harness.
    """
    case = tracked
    del case.objects[POD_ROW]

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{RESOURCE_MISMATCH}$"):
        _delete(case)

    case.store.replace.assert_not_called()
    case.kube.delete.assert_not_called()
    case.provider.delete_agent.assert_not_called()
    case.provider.delete_token.assert_not_called()


@pytest.mark.parametrize(
    "kind",
    (
        pytest.param(REPLICA_SET_KIND, id="replica-set-replaced"),
        pytest.param(LEASE_KIND, id="lease-replaced"),
    ),
)
def test_tracked_delete_refuses_recorded_runtime_row_replaced_under_same_name(
    tracked: SimpleNamespace, kind: str
) -> None:
    """Refuse every write when a recorded ReplicaSet or Lease now has another UID.

    A recorded runtime row may be absent, but an object under the recorded name with
    another UID was deleted and created again after connect recorded it, so it is
    not the recorded object; delete stops before its first write and leaves that
    object in place.

    :param tracked: Tracked delete harness.
    :param kind: Kind of the recorded runtime row whose object is replaced.
    """
    case = tracked
    _record_rows(case, _runtime_rows(1, 1), native=True)
    (key,) = [item for item in case.rows if item[0] == kind]
    case.objects[key]["metadata"][UID] = CHANGED_UID
    replaced = deepcopy(case.objects[key])

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{RESOURCE_MISMATCH}$"):
        _delete(case)

    case.store.replace.assert_not_called()
    case.kube.delete.assert_not_called()
    case.provider.delete_agent.assert_not_called()
    case.provider.delete_token.assert_not_called()
    case.logical.assert_not_called()
    assert case.objects[key] == replaced


@pytest.mark.parametrize(
    ("pending", "recorded", "native", "lease_reads"),
    (
        pytest.param(False, False, True, 1, id="unrecorded-lease-present"),
        pytest.param(False, False, False, 1, id="unrecorded-lease-absent"),
        pytest.param(False, True, True, 2, id="recorded-lease"),
        pytest.param(True, False, True, 1, id="compensation-lease-present"),
        pytest.param(True, False, False, 1, id="compensation-lease-absent"),
    ),
)
def test_owned_namespace_delete_removes_agent_lease_by_uid(
    tracked: SimpleNamespace,
    pending: bool,
    recorded: bool,
    native: bool,
    lease_reads: int,
) -> None:
    """Delete ``agent-<agent_id>-lock`` by UID before the run-owned namespace inventory.

    A record without a Lease row (written before connect recorded the Lease, or
    when no connected Pod held it during connect) makes delete re-read the cluster
    and namespace UIDs, read the Lease named after the recorded Agent ID, delete it
    by the UID it read and add that UID to the UIDs the namespace inventory accepts.
    A PENDING journal never has a Lease row, and ``_unrecorded_lease`` in delete.py
    handles a PENDING record under ``compensate_installed_agent`` the same way.
    A record with a Lease row deletes it as a recorded row, with no extra read.

    :param tracked: Tracked delete harness.
    :param pending: Use the PENDING journal and ``compensate_installed_agent``.
    :param recorded: Whether the ownership record has the Lease row.
    :param native: Whether the Lease exists in the namespace.
    :param lease_reads: Native reads of the Lease during the delete.
    """
    case = tracked
    operation = DELETE.delete_tracked_agent
    if pending:
        _pending(case)
        operation = DELETE.compensate_installed_agent
    _own_namespace(case)
    lease = _lease(0)
    if recorded:
        _record_rows(case, [lease], native=native)
    elif native:
        case.objects[LEASE_ROW] = _native(lease)
    recorded_uids = frozenset(row[UID] for row in case.rows.values())

    operation(case.gitlab, case.kube, case.selection, case.record, timeout=TIMEOUT)

    lease_deletes = [
        item for item in case.kube.delete.call_args_list if item.args[0] == LEASE_KIND
    ]
    assert lease_deletes == (
        [call(*LEASE_ROW, expected_uid=lease[UID])] if native else []
    )
    permitted = case.namespace_guard.call_args.args[-1]
    assert permitted == recorded_uids | (
        {lease[UID]} if native and not recorded else frozenset()
    )
    reads = Counter(item.args for item in case.kube.read.call_args_list)
    assert reads[LEASE_ROW] == lease_reads
    assert case.scope.call_count == (1 if recorded else 2)
    events = case.trace.mock_calls
    names = [item[0] for item in events]
    if native:
        removal = call.kube.delete(*LEASE_ROW, expected_uid=lease[UID])
        assert events.index(removal) < names.index("guard")
    assert case.objects == {}


@pytest.mark.parametrize(
    "changed",
    (
        pytest.param((CHANGED_UID, NAMESPACE_UID), id="cluster-replaced"),
        pytest.param((CLUSTER_UID, CHANGED_UID), id="namespace-replaced"),
    ),
)
def test_owned_namespace_delete_refuses_unrecorded_lease_after_scope_change(
    tracked: SimpleNamespace, changed: tuple[str, str]
) -> None:
    """Never read or delete an unrecorded Lease once the cluster or namespace UID changed.

    The first scope read gates the writes. Before the unrecorded Lease lookup the
    selected kubeconfig can point at another cluster, or the namespace can be
    deleted and recreated under the same name. Delete then raises
    ``agent_delete_scope_mismatch`` before it reads the Lease, runs the namespace
    inventory or deletes the Namespace, and the journal stays DELETING for a resume.

    :param tracked: Tracked delete harness.
    :param changed: Cluster and namespace UIDs read back by the second scope read.
    """
    case = tracked
    _own_namespace(case)
    native = _native(_lease(0))
    case.objects[LEASE_ROW] = deepcopy(native)
    case.scope.side_effect = ((CLUSTER_UID, NAMESPACE_UID), changed)

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{SCOPE_MISMATCH}$"):
        _delete(case)

    assert case.scope.call_count == 2
    assert all(item.args != LEASE_ROW for item in case.kube.read.call_args_list)
    assert all(item.args[0] != LEASE_KIND for item in case.kube.delete.call_args_list)
    case.namespace_guard.assert_not_called()
    case.logical.assert_not_called()
    assert case.objects[LEASE_ROW] == native
    assert NAMESPACE_ROW in case.objects
    assert case.journal.document[STATE] == DELETING


def test_borrowed_namespace_delete_leaves_unrecorded_lease_untouched(
    tracked: SimpleNamespace,
) -> None:
    """Never read or delete an unrecorded Lease in a namespace the run did not create.

    :param tracked: Tracked delete harness with a borrowed namespace.
    """
    case = tracked
    native = _native(_lease(0))
    case.objects[LEASE_ROW] = deepcopy(native)

    _delete(case)

    assert all(item.args != LEASE_ROW for item in case.kube.read.call_args_list)
    assert all(item.args[0] != LEASE_KIND for item in case.kube.delete.call_args_list)
    case.scope.assert_called_once()
    case.namespace_guard.assert_not_called()
    assert case.objects[LEASE_ROW] == native


@pytest.mark.parametrize("timeout", INVALID_BUDGETS, ids=("zero", "nonfinite"))
def test_tracked_delete_rejects_invalid_budget_before_native_reads(
    tracked: SimpleNamespace, timeout: float
) -> None:
    """A delete budget must be positive and bounded before any provider read."""
    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{DELETE_TIMEOUT}$"):
        _delete(tracked, timeout=timeout)

    _assert_nothing_read_or_written(tracked)


def _mismatched_journal_project(case: SimpleNamespace) -> None:
    """Read a consistent journal whose project differs from the selected one."""
    case.record.document["project_path"] = FOREIGN_PROJECT_PATH
    case.journal = deepcopy(case.record)


def _change_recorded_storage_name(case: SimpleNamespace) -> None:
    """Keep the scalar and row in agreement on a noncanonical Helm storage name."""
    case.record.document[RELEASE_STORAGE_NAME] = WRONG_STORAGE_NAME
    case.rows[STORAGE_ROW]["name"] = WRONG_STORAGE_NAME
    case.journal = deepcopy(case.record)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    (
        pytest.param(
            _mismatched_journal_project, RECORD_MISMATCH, id="wrong-journal-project"
        ),
        pytest.param(
            lambda case: case.record.document.update({ORIGIN_FIELD: OTHER_ORIGIN}),
            RECORD_MISMATCH,
            id="wrong-recorded-origin",
        ),
        pytest.param(
            _change_recorded_storage_name,
            RECORD_MISMATCH,
            id="noncanonical-recorded-helm-storage",
        ),
        pytest.param(
            lambda case: case.record.document.update({STATE: ABSENT}),
            RECORD_MISMATCH,
            id="invalid-journal-state",
        ),
        pytest.param(
            lambda case: setattr(case.gitlab, "target_id", AGENT_ID),
            RECORD_MISMATCH,
            id="wrong-selected-project",
        ),
        pytest.param(
            lambda case: setattr(
                case, "record", replace(case.record, resource_version="")
            ),
            RECORD_MISMATCH,
            id="empty-conditional-version",
        ),
        pytest.param(
            lambda case: case.record.document["created"].update({"release": False}),
            RECORD_MISMATCH,
            id="unowned-release",
        ),
        pytest.param(
            lambda case: case.record.document.update({"agent_id": None}),
            RECORD_MISMATCH,
            id="malformed-agent-id",
        ),
        pytest.param(
            lambda case: case.rows[POD_ROW].update({"api_version": "unsupported"}),
            RECORD_MISMATCH,
            id="wrong-recorded-api-version",
        ),
        pytest.param(
            lambda case: case.rows[POD_ROW].update({"namespace": ""}),
            RECORD_MISMATCH,
            id="wrong-recorded-namespace",
        ),
        pytest.param(
            lambda case: case.rows[POD_ROW].update({UID: ""}),
            RECORD_MISMATCH,
            id="empty-recorded-uid",
        ),
        pytest.param(
            lambda case: case.rows[POD_ROW].update({"name": ""}),
            RECORD_MISMATCH,
            id="empty-recorded-name",
        ),
        pytest.param(
            lambda case: case.rows[POD_ROW].update({"created": False}),
            RECORD_MISMATCH,
            id="unowned-recorded-pod",
        ),
        pytest.param(
            lambda case: case.objects[POD_ROW].update({"apiVersion": "unsupported"}),
            RESOURCE_MISMATCH,
            id="wrong-native-api-version",
        ),
        pytest.param(
            lambda case: case.objects[POD_ROW].update({"kind": "Secret"}),
            RESOURCE_MISMATCH,
            id="wrong-native-kind",
        ),
        pytest.param(
            lambda case: case.objects[POD_ROW]["metadata"].update({"name": "other"}),
            RESOURCE_MISMATCH,
            id="wrong-native-name",
        ),
        pytest.param(
            lambda case: case.objects[POD_ROW]["metadata"].update(
                {"deletionTimestamp": DELETION_STARTED}
            ),
            RESOURCE_MISMATCH,
            id="native-pod-terminating",
        ),
        pytest.param(
            lambda case: case.objects[POD_ROW]["metadata"].update({UID: 1}),
            RESOURCE_MISMATCH,
            id="malformed-native-uid",
        ),
        pytest.param(
            lambda case: case.objects[CONFIGMAP_ROW]["metadata"].update({"labels": {}}),
            RESOURCE_MISMATCH,
            id="wrong-native-journal-owner",
        ),
    ),
)
def test_tracked_delete_refuses_malformed_or_inconsistent_identity(
    tracked: SimpleNamespace, mutate: Callable[[SimpleNamespace], object], reason: str
) -> None:
    """Reject one bad record or native object field before writing any resource."""
    mutate(tracked)
    before = _delete_snapshot(tracked)

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        _delete(tracked)

    _assert_no_delete_writes(tracked)
    assert _delete_snapshot(tracked) == before


@pytest.mark.parametrize(
    ("resume", "agent_absent", "token_absent", "reason"),
    (
        pytest.param(
            False, True, False, REGISTRATION_MISMATCH, id="missing-first-agent"
        ),
        pytest.param(False, False, True, TOKEN_MISMATCH, id="missing-first-token"),
        pytest.param(True, True, False, TOKEN_MISMATCH, id="orphan-token"),
        pytest.param(True, True, True, None, id="provider-objects-already-absent"),
    ),
)
def test_delete_correlates_provider_absence_with_resume_state(
    tracked: SimpleNamespace,
    resume: bool,
    agent_absent: bool,
    token_absent: bool,
    reason: str | None,
) -> None:
    """Only a resume can continue after both original provider objects are gone."""
    case = tracked
    if resume:
        case.record.document[STATE] = DELETING
        case.journal = deepcopy(case.record)
    if agent_absent:
        case.agent = None
    if token_absent:
        case.token = None
        case.tokens = ()

    if reason is not None:
        with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
            _delete(case)
        _assert_no_delete_writes(case)
        return

    result = _delete(case)
    assert result.agent_present is result.token_present is False
    assert result.release_present is True
    case.provider.delete_agent.assert_not_called()
    case.provider.delete_token.assert_not_called()


def test_resumed_delete_revalidates_the_record_before_issuing_mutations(
    tracked: SimpleNamespace,
) -> None:
    """A concurrently advanced journal invalidates the resumed cleanup."""
    case = tracked
    case.record.document[STATE] = DELETING
    case.journal = deepcopy(case.record)
    advanced = replace(case.record, resource_version=NEW_VERSION)
    case.store.read.side_effect = (case.journal, advanced)

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{JOURNAL_CHANGED}$"):
        _delete(case)

    _assert_no_delete_writes(case)


@pytest.mark.parametrize(
    ("missing", "reason"),
    (
        pytest.param(CONFIGMAP_ROW, RESOURCE_MISMATCH, id="journal"),
        pytest.param(NAMESPACE_ROW, RESOURCE_MISMATCH, id="owned-namespace"),
        pytest.param(STORAGE_ROW, RELEASE_MISMATCH, id="storage-with-release-present"),
    ),
)
def test_resumed_delete_protects_markers_and_rejects_partial_helm_absence(
    tracked: SimpleNamespace,
    missing: Identity,
    reason: str,
) -> None:
    """Even a resumed delete must observe recorded markers and consistent Helm state."""
    case = tracked
    _own_namespace(case)
    case.record.document[STATE] = DELETING
    case.journal = deepcopy(case.record)
    del case.objects[missing]
    if missing == STORAGE_ROW:
        case.storage = None

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        _delete(case)

    _assert_no_delete_writes(case)
    case.namespace_guard.assert_not_called()


@pytest.mark.parametrize(
    ("mutate", "reason"),
    (
        pytest.param(
            lambda case: setattr(case.provider.read_agent, "side_effect", None),
            UNVERIFIED_ABSENCE,
            id="registration-still-present",
        ),
        pytest.param(
            lambda case: setattr(case.kube.delete, "side_effect", None),
            UNVERIFIED_ABSENCE,
            id="objects-still-present",
        ),
        pytest.param(
            lambda case: setattr(
                case.logical,
                "return_value",
                replace(ABSENT_SCOPE, cluster_uid=CHANGED_UID),
            ),
            SCOPE_MISMATCH,
            id="different-cluster-at-final-read",
        ),
    ),
)
def test_tracked_delete_rejects_unverified_postconditions(
    tracked: SimpleNamespace, mutate: Callable[[SimpleNamespace], object], reason: str
) -> None:
    """Independent read-back must verify both original absence and cluster identity."""
    case = tracked
    case.provider.read_agent.return_value = AGENT
    mutate(case)

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        _delete(case)

    case.store.replace.assert_called_once()
    if reason == UNVERIFIED_ABSENCE:
        case.logical.assert_not_called()
