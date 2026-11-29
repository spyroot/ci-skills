"""Prove logical Agent absence without adopting, deleting, or emitting Secret data."""

from __future__ import annotations

from dataclasses import replace
from enum import IntEnum
from threading import Barrier
from types import SimpleNamespace
from typing import Final
from unittest.mock import Mock, create_autospec

import pytest
import test_gitlab_agent_recovery as RECOVERY_TEST
from conftest import import_script_module

ABSENCE = import_script_module("lib.python.core.gitlab.cluster_agent.absence")
API = import_script_module("lib.python.core.cli_api")
PROVIDER = import_script_module("lib.python.core.gitlab.cluster_agent.provider")
SELECTION = RECOVERY_TEST.SELECTION
KUBERNETES = RECOVERY_TEST.KUBERNETES
RUNTIME = RECOVERY_TEST.RUNTIME

PROJECT: Final = RECOVERY_TEST.SELECTION_CASE.project
SELECTED: Final = SELECTION.select_connect(
    PROJECT,
    project_name=None,
    agent_name=RECOVERY_TEST.AGENT,
    namespace=None,
    run_id=RECOVERY_TEST.RUN_ID,
)
REGISTERED: Final = PROVIDER.AgentRegistration(
    RECOVERY_TEST.AGENT_ID, SELECTED.agent_name, PROJECT.id
)
TIMEOUT: Final = 30.0
EMPTY: Final = RUNTIME.CommandResult((), 0, "", "")
FAILURE: Final = 1
CLUSTER_UID: Final = RECOVERY_TEST.CLUSTER_UID


@pytest.fixture
def logical_absence(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Bind known provider authority and metadata-only Kubernetes evidence."""
    gitlab = SimpleNamespace(target_id=PROJECT.id)
    provider = create_autospec(PROVIDER.AgentProvider, instance=True)
    provider.project.return_value = PROJECT
    provider.find_agent.return_value = None
    kube = create_autospec(KUBERNETES.KubernetesService, instance=True)
    kube.command.return_value = EMPTY
    cluster = Mock(return_value=CLUSTER_UID)
    provider_factory = Mock(return_value=provider)
    monkeypatch.setattr(ABSENCE, "AgentProvider", provider_factory)
    monkeypatch.setattr(ABSENCE, "read_agent_cluster_uid", cluster)
    trace = Mock()
    trace.attach_mock(provider, "provider")
    trace.attach_mock(kube.command, "kubectl")
    trace.attach_mock(cluster, "cluster")
    return SimpleNamespace(
        gitlab=gitlab,
        kube=kube,
        provider=provider,
        provider_factory=provider_factory,
        cluster=cluster,
        trace=trace,
    )


def _verify(
    case: SimpleNamespace, *, parallel: bool | None = None
) -> ABSENCE.LogicalAgentAbsence:
    """Exercise the public sequential default unless a mode is selected."""
    options = {} if parallel is None else {"parallel": parallel}
    return ABSENCE.verify_agent_logical_absence(
        case.gitlab, case.kube, SELECTED, timeout=TIMEOUT, **options
    )


def _assert_read_only(case: SimpleNamespace) -> None:
    """Reject any native write or broad output projection in a repeat check."""
    case.provider.create_agent.assert_not_called()
    case.provider.create_token.assert_not_called()
    case.provider.delete_agent.assert_not_called()
    case.provider.delete_token.assert_not_called()
    for invocation in case.kube.command.call_args_list:
        assert invocation.args[0] == "get"
        assert invocation.args[-2:] == ("-o", "name")
        assert invocation.kwargs.get("input_data") is None


class Probe(IntEnum):
    """One independently observable read in its required order."""

    PROJECT = -2
    AGENT = -1
    RUN = 0
    OPERATION = 1
    HELM_SELECTOR = 2
    HELM_NAME = 3
    CREDENTIAL_NAME = 4
    JOURNAL_NAME = 5
    CHART_SELECTOR = 6


CHART_TYPES: Final = (
    "pods,deployments,replicasets,services,serviceaccounts,"
    "rolebindings,clusterrolebindings"
)
OWNED_TYPES: Final = (
    "namespaces,pods,configmaps,secrets,deployments,replicasets,services,"
    "serviceaccounts,rolebindings,clusterrolebindings"
)
ALL_NAMESPACES: Final = "--all-namespaces"
FIELD: Final = "--field-selector"
LABEL: Final = "-l"
RUN: Final = SELECTED.scope.run_id
RELEASE: Final = SELECTED.release
STORAGE: Final = f"sh.helm.release.v1.{RELEASE}.v1"
CREDENTIAL: Final = SELECTED.scope.bounded_name(
    "agent-token", limit=RECOVERY_TEST.SCOPE.DNS_LABEL_LIMIT, prefix=SELECTED.agent_name
)
JOURNAL: Final = SELECTED.scope.bounded_name(
    "agent-recovery",
    limit=RECOVERY_TEST.SCOPE.DNS_LABEL_LIMIT,
    prefix=SELECTED.agent_name,
)
COMMANDS: Final = (
    (OWNED_TYPES, LABEL, f"{RECOVERY_TEST.SCOPE.RUN_ID_LABEL}={RUN}"),
    (OWNED_TYPES, LABEL, f"{RECOVERY_TEST.RESOURCES.OPERATION_LABEL}={RUN}"),
    ("secrets", LABEL, f"owner=helm,name={RELEASE}"),
    ("secrets", FIELD, f"metadata.name={STORAGE}"),
    ("secrets", FIELD, f"metadata.name={CREDENTIAL}"),
    ("configmaps", FIELD, f"metadata.name={JOURNAL}"),
    (CHART_TYPES, LABEL, f"app.kubernetes.io/instance={RELEASE}"),
)
NO_MARKERS: Final = (EMPTY,) * len(COMMANDS)
PROJECT_MISMATCH: Final = "agent_absence_project_mismatch"
AGENT_PRESENT: Final = "agent_absence_registration_present"
RUN_PRESENT: Final = "agent_absence_run_markers_present"
RELEASE_PRESENT: Final = "agent_absence_release_present"
CHART_PRESENT: Final = "agent_absence_chart_markers_present"
READ_UNCONFIRMED: Final = "agent_absence_kubernetes_read_unconfirmed"


@pytest.mark.parametrize("parallel", (False, True))
def test_logical_absence_checks_all_exact_markers_without_writes(
    logical_absence: SimpleNamespace,
    parallel: bool,
) -> None:
    """Prove the logical names and run selectors with only native metadata reads."""
    case = logical_absence
    case.kube.command.side_effect = NO_MARKERS

    assert _verify(case, parallel=parallel) == ABSENCE.LogicalAgentAbsence(
        PROJECT, RELEASE, CLUSTER_UID
    )

    case.provider_factory.assert_called_once_with(case.gitlab)
    case.provider.project.assert_called_once_with()
    case.provider.find_agent.assert_called_once_with(SELECTED.agent_name)
    case.cluster.assert_called_once_with(case.kube)
    assert [entry[0] for entry in case.trace.mock_calls] == [
        "provider.project",
        "provider.find_agent",
        *(("kubectl",) * len(COMMANDS)),
        "cluster",
    ]
    expected_commands = {
        ("get", kinds, ALL_NAMESPACES, flag, selector, "-o", "name")
        for kinds, flag, selector in COMMANDS
    }
    observed_commands = [observed.args for observed in case.kube.command.call_args_list]
    assert len(observed_commands) == len(expected_commands)
    assert set(observed_commands) == expected_commands
    if not parallel:
        assert observed_commands == [
            ("get", kinds, ALL_NAMESPACES, flag, selector, "-o", "name")
            for kinds, flag, selector in COMMANDS
        ]
    for observed in case.kube.command.call_args_list:
        assert 0 < observed.kwargs["timeout"] <= TIMEOUT
    _assert_read_only(case)


@pytest.mark.parametrize(
    ("probe", "changed", "reason"),
    (
        (Probe.PROJECT, replace(PROJECT, id=PROJECT.id + 1), PROJECT_MISMATCH),
        (Probe.AGENT, REGISTERED, AGENT_PRESENT),
        (
            Probe.RUN,
            replace(EMPTY, stdout=f"secret/{CREDENTIAL}\n"),
            RUN_PRESENT,
        ),
        (
            Probe.OPERATION,
            replace(EMPTY, stdout=f"configmap/{JOURNAL}\n"),
            RUN_PRESENT,
        ),
        (
            Probe.HELM_SELECTOR,
            replace(EMPTY, stdout=f"secret/{STORAGE}\n"),
            RELEASE_PRESENT,
        ),
        (
            Probe.HELM_NAME,
            replace(EMPTY, stdout=f"secret/{STORAGE}\n"),
            RELEASE_PRESENT,
        ),
        (
            Probe.CREDENTIAL_NAME,
            replace(EMPTY, stdout=f"secret/{CREDENTIAL}\n"),
            RUN_PRESENT,
        ),
        (
            Probe.JOURNAL_NAME,
            replace(EMPTY, stdout=f"configmap/{JOURNAL}\n"),
            RUN_PRESENT,
        ),
        (
            Probe.CHART_SELECTOR,
            replace(EMPTY, stdout=f"deployment.apps/{RELEASE}\n"),
            CHART_PRESENT,
        ),
        (Probe.RUN, replace(EMPTY, returncode=FAILURE), READ_UNCONFIRMED),
        (
            Probe.RUN,
            replace(EMPTY, stderr="Warning: incomplete discovery\n"),
            READ_UNCONFIRMED,
        ),
    ),
    ids=(
        "different-project-id",
        "agent-still-present",
        "only-a-labeled-secret-remains",
        "only-operation-label-remains",
        "release-storage-label-present",
        "exact-unlabeled-storage-present",
        "exact-unlabeled-credential-present",
        "exact-unlabeled-journal-present",
        "chart-instance-present",
        "failed-native-read",
        "ambiguous-native-read",
    ),
)
def test_logical_absence_rejects_one_changed_observation_without_writes(
    logical_absence: SimpleNamespace,
    probe: Probe,
    changed: object,
    reason: str,
) -> None:
    """Change exactly one native observation and stop before later proof reads."""
    case = logical_absence
    responses = list(NO_MARKERS)
    if probe == Probe.PROJECT:
        case.provider.project.return_value = changed
    elif probe == Probe.AGENT:
        case.provider.find_agent.return_value = changed
    else:
        responses[probe] = changed
    case.kube.command.side_effect = responses

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        _verify(case)

    assert case.kube.command.call_count == max(0, probe + 1)
    if probe == Probe.PROJECT:
        case.provider.find_agent.assert_not_called()
    case.cluster.assert_not_called()
    _assert_read_only(case)


@pytest.mark.parametrize(
    "timeout",
    (0, -1, float("nan"), float("inf"), float("-inf")),
    ids=("zero", "negative", "nan", "positive-infinity", "negative-infinity"),
)
def test_logical_absence_rejects_invalid_budget_before_native_reads(
    logical_absence: SimpleNamespace, timeout: float
) -> None:
    """An unusable budget cannot start provider or Kubernetes proof."""
    case = logical_absence

    with pytest.raises(KUBERNETES.KubernetesError, match="^agent_absence_timeout$"):
        ABSENCE.verify_agent_logical_absence(
            case.gitlab, case.kube, SELECTED, timeout=timeout
        )

    assert case.trace.mock_calls == []
    _assert_read_only(case)


@pytest.mark.parametrize("changed", ("release", "target-project"))
def test_logical_absence_rejects_changed_selection_before_native_reads(
    logical_absence: SimpleNamespace, changed: str
) -> None:
    """Only the selected project and derived release may supply absence proof."""
    case = logical_absence
    selection = SELECTED
    if changed == "release":
        selection = replace(SELECTED, release="different-release")
        reason = "agent_absence_release_selector_mismatch"
    else:
        case.gitlab.target_id = PROJECT.id + 1
        reason = PROJECT_MISMATCH

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        ABSENCE.verify_agent_logical_absence(
            case.gitlab, case.kube, selection, timeout=TIMEOUT
        )

    assert case.trace.mock_calls == []
    _assert_read_only(case)


@pytest.mark.parametrize(
    ("probe", "reason"),
    (
        (Probe.RUN, RUN_PRESENT),
        (Probe.OPERATION, RUN_PRESENT),
        (Probe.HELM_SELECTOR, RELEASE_PRESENT),
        (Probe.HELM_NAME, RELEASE_PRESENT),
        (Probe.CREDENTIAL_NAME, RUN_PRESENT),
        (Probe.JOURNAL_NAME, RUN_PRESENT),
        (Probe.CHART_SELECTOR, CHART_PRESENT),
    ),
)
def test_parallel_absence_propagates_each_marker_failure(
    logical_absence: SimpleNamespace, probe: Probe, reason: str
) -> None:
    """A failed worker cannot produce a successful empty-scope proof."""
    case = logical_absence
    kinds, flag, selector = COMMANDS[probe]
    failing = ("get", kinds, ALL_NAMESPACES, flag, selector, "-o", "name")

    def read(*arguments: str, **_kwargs: object) -> RUNTIME.CommandResult:
        if arguments == failing:
            return replace(EMPTY, stdout="remaining-object")
        return EMPTY

    case.kube.command.side_effect = read

    with pytest.raises(KUBERNETES.KubernetesError, match=f"^{reason}$"):
        _verify(case, parallel=True)

    assert case.kube.command.call_count == len(COMMANDS)
    case.cluster.assert_not_called()
    _assert_read_only(case)


def test_parallel_absence_overlaps_independent_native_reads(
    logical_absence: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fresh-connect metadata reads must progress while another read is pending."""
    case = logical_absence
    first_batch = set(COMMANDS[:3])
    ready = Barrier(3, timeout=5)
    executor = Mock(wraps=ABSENCE.ThreadPoolExecutor)
    monkeypatch.setattr(ABSENCE, "ThreadPoolExecutor", executor)

    def read(*arguments: str, **_kwargs: object) -> RUNTIME.CommandResult:
        if (arguments[1], arguments[3], arguments[4]) in first_batch:
            ready.wait()
        return EMPTY

    case.kube.command.side_effect = read

    assert _verify(case, parallel=True) == ABSENCE.LogicalAgentAbsence(
        PROJECT, RELEASE, CLUSTER_UID
    )
    executor.assert_called_once_with(max_workers=3)
    assert case.kube.command.call_count == len(COMMANDS)
    case.cluster.assert_called_once_with(case.kube)
    _assert_read_only(case)


def test_logical_absence_stops_when_provider_reads_exhaust_the_shared_deadline(
    logical_absence: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late provider response cannot reset the Kubernetes proof budget."""
    case = logical_absence
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(ABSENCE.time, "monotonic", lambda: clock.now)

    def project() -> PROVIDER.AgentProject:
        clock.now = TIMEOUT
        return PROJECT

    case.provider.project.side_effect = project

    with pytest.raises(API.APIError, match="^request_deadline_exceeded$"):
        _verify(case)

    case.provider.find_agent.assert_not_called()
    case.kube.command.assert_not_called()
    case.cluster.assert_not_called()
    _assert_read_only(case)


def test_absence_accepts_one_second_budget_and_defaults_to_serial_reads(
    logical_absence: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Honor the positive timeout boundary and use the bound monotonic clock."""
    case = logical_absence
    monkeypatch.setattr(ABSENCE.time, "monotonic", lambda: 100.0)
    factory = Mock(return_value=case.provider)
    executor = Mock(wraps=ABSENCE.ThreadPoolExecutor)
    monkeypatch.setattr(ABSENCE, "AgentProvider", factory)
    monkeypatch.setattr(ABSENCE, "ThreadPoolExecutor", executor)

    assert ABSENCE.verify_agent_logical_absence(
        case.gitlab, case.kube, SELECTED, timeout=1
    ) == ABSENCE.LogicalAgentAbsence(PROJECT, RELEASE, CLUSTER_UID)

    factory.assert_called_once_with(case.gitlab)
    executor.assert_not_called()
    assert len(case.kube.command.call_args_list) == len(COMMANDS)
    assert all(item.kwargs["timeout"] == 1 for item in case.kube.command.call_args_list)
    case.cluster.assert_called_once_with(case.kube)
    _assert_read_only(case)
