"""Human report rendering tests for nested diagnostic evidence.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import import_script_module

REPORT = import_script_module("lib.python.core.report")
ENDPOINTS = import_script_module("lib.python.core.endpoints")


if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject


@pytest.mark.parametrize(
    ("data", "expected"),
    (
        (
            {
                "kind": "k8s_verify_mtu_consistency",
                "status": "PASS",
                "target": "unit-context",
                "plan_digest": "unit-plan",
                "planned_nodes": ["worker-a"],
                "records": [
                    {
                        "node": "worker-a",
                        "interface": "ens3",
                        "pci_device": "0000:00:03.0",
                        "mtu": 1500,
                        "oper_state": "up",
                        "ipv4_addresses": ["192.0.2.10"],
                    }
                ],
                "findings": [{"code": "mtu_mismatch", "mtu_values": [1500, 9000]}],
                "errors": [],
                "cleanup": {"status": "PASS"},
            },
            (
                "Physical NIC MTU: PASS\n"
                "Target: unit-context\n"
                "Plan: unit-plan\n"
                "Nodes: 1 selected\n"
                "Selection: PCI Ethernet interfaces with an IPv4 address\n"
                "Apply creates temporary oc debug Pods and verifies cleanup.\n"
                "NODE                      INTERFACE     PCI DEVICE       MTU   STATE   IPv4\n"
                "worker-a                 ens3          0000:00:03.0      1500 up      192.0.2.10\n"
                "Finding: mtu_mismatch MTUs=[1500, 9000]\n"
                "Cleanup: PASS\n"
            ),
        ),
        (
            {
                "kind": "access_check",
                "status": "PASS",
                "surfaces": {
                    ENDPOINTS.GITLAB_AUTHORITY: {
                        "status": "PASS",
                        "target": "https://gitlab.example.test",
                        "reason": "authenticated",
                        "next_step": "run operation",
                    }
                },
            },
            (
                "Access: PASS\n"
                "  gitlab: PASS https://gitlab.example.test\n"
                "    reason: authenticated\n"
                "    next: run operation\n"
            ),
        ),
        (
            {
                "kind": "gitlab_runner",
                "status": "PASS",
                "target": "unit/repo",
                "operation": "list",
                "plan_digest": "unit-plan",
                "related_job": {"id": 123, "status": "success", "runner_id": 9},
                "plan": {"requested_tags": ["linux", "unit"]},
                "records": [
                    {
                        "id": 9,
                        "status": "online",
                        "online": True,
                        "access_level": "ref_protected",
                        "is_shared": False,
                        "tag_list": ["linux", "unit"],
                        "projects": ["unit/repo"],
                        "before_tags": ["legacy"],
                        "after_tags": ["linux", "unit"],
                    }
                ],
                "errors": [],
            },
            (
                "gitlab_runner: PASS\n"
                "Target: unit/repo\n"
                "Records: 1\n"
                "Operation: list\n"
                "Plan: unit-plan\n"
                "Related job: id=123 status=success runner_id=9\n"
                "Requested tags: linux,unit\n"
                "  runner_id=9  status=online  online=True  access=ref_protected  shared=False  tags=linux,unit\n"
                "    projects=['unit/repo']\n"
                "    before_tags=legacy\n"
                "    after_tags=linux,unit\n"
            ),
        ),
        (
            {
                "kind": "gitlab_job",
                "status": "PASS",
                "target": "unit/repo",
                "operation": "list",
                "records": [
                    {
                        "id": 321,
                        "name": "unit-test",
                        "stage": "test",
                        "status": "failed",
                        "ref": "main",
                        "failure_reason": "script_failure",
                        "stuck": True,
                    }
                ],
                "errors": [],
                "truncated": False,
            },
            (
                "gitlab_job: PASS\n"
                "Target: unit/repo\n"
                "Records: 1\n"
                "  id=321  name=unit-test  stage=test  status=failed  ref=main\n"
                "    failure_reason=script_failure\n"
                "    stuck=true\n"
                "Truncated: false\n"
            ),
        ),
        (
            {
                "kind": "gitlab_pipeline",
                "status": "PASS",
                "target": "unit/repo",
                "records": [
                    {
                        "name": "pipeline-77",
                        "status": "running",
                        "progress": {"terminal": 1, "total": 2},
                        "stages": [{"name": "test", "terminal": 1, "total": 2}],
                    }
                ],
                "errors": [],
            },
            (
                "gitlab_pipeline: PASS\n"
                "Target: unit/repo\n"
                "Records: 1\n"
                "  name=pipeline-77  status=running\n"
                "    jobs: 1/2 terminal\n"
                "    stage=test terminal=1/2\n"
            ),
        ),
        (
            {
                "kind": "ceph_cluster",
                "status": "PASS",
                "target": "unit-context",
                "records": [{"name": "osd.0", "status": "up"}],
                "errors": [],
                "health": "HEALTH_OK",
                "inactive_pgs": [],
                "osds": [{"status": "down"}, {"status": "up"}],
                "osd_tree": [
                    {
                        "name": "default",
                        "type": "root",
                        "id": -1,
                        "children": [
                            {
                                "name": "osd.0",
                                "type": "osd",
                                "id": 0,
                                "status": "up",
                                "children": [],
                            }
                        ],
                    }
                ],
                "actions": ["inspect osd.0"],
            },
            (
                "ceph_cluster: PASS\n"
                "Target: unit-context\n"
                "Records: 1\n"
                "  name=osd.0  status=up\n"
                "Ceph health: HEALTH_OK\n"
                "Inactive PGs: 0\n"
                "OSDs down: 1\n"
                "Ceph hierarchy:\n"
                "  default (root, id=-1)\n"
                "    osd.0 (osd, id=0, status=up)\n"
                "Action: inspect osd.0\n"
            ),
        ),
    ),
)
def test_human_output_is_byte_stable_for_specialized_reports(
    data: JSONObject,
    expected: str,
) -> None:
    """Preserve the established terminal text for each specialized report.

    :param data: Report fixture exercising one specialized renderer.
    :param expected: Exact rendered text required for that fixture.

    :returns: None; assertions in the body validate the regression.
    """
    assert REPORT.human(data) == expected


def _access_report() -> JSONObject:
    """Build the minimal access result used by persistence tests.

    :returns: PASS report containing one selected GitHub authority.
    """
    return {
        "kind": "access_check",
        "status": "PASS",
        "surfaces": {
            ENDPOINTS.GITHUB_AUTHORITY: {"status": "PASS", "target": "unit/repo"}
        },
    }


def test_emit_accepts_omitted_and_none_output_directories() -> None:
    """Omitting persistence produces the same human report as an explicit None.
    :returns: None; assertions in the body validate the regression.
    """
    expected = "Access: PASS\n  github: PASS unit/repo\n"

    assert REPORT.emit(_access_report(), "human") == expected
    assert REPORT.emit(_access_report(), "human", None) == expected


def test_emit_persists_paired_files_only_for_an_explicit_directory(
    tmp_path: Path,
) -> None:
    """Write matching JSON and human reports only to the requested directory.

    :param tmp_path: Scratch parent for the unique paired-report directory.

    :returns: None; assertions in the body validate the regression.
    """
    destination = tmp_path / "reports"
    rendered = REPORT.emit(_access_report(), "human", str(destination))
    run_directories = list(destination.iterdir())

    assert len(run_directories) == 1
    run_directory = run_directories[0]
    json_path = run_directory / "access_check.json"
    text_path = run_directory / "access_check.txt"
    expected = (
        "Access: PASS\n"
        "  github: PASS unit/repo\n"
        f"Report JSON: {json_path}\n"
        f"Report text: {text_path}\n"
    )
    assert rendered == expected
    assert json.loads(json_path.read_text(encoding="utf-8"))["report_files"] == {
        "json": str(json_path),
        "text": str(text_path),
    }
    assert text_path.read_text(encoding="utf-8") == expected


def test_human_storage_report_includes_nested_attachments_and_controllers() -> None:
    """Storage summaries show the matching attachment and controller context.
    :returns: None; assertions in the body validate the regression.
    """
    report = import_script_module("lib.python.core.report")
    data = {
        "kind": "storage_report",
        "status": "PASS",
        "target": "unit-context",
        "records": [
            {
                "namespace": "app",
                "name": "claim-selected",
                "attachments": [
                    {"name": "attach-selected", "node": "worker-a", "attached": True}
                ],
                "controllers": [{"name": "deploy-selected", "desired": 2, "ready": 1}],
            }
        ],
        "errors": [],
    }

    text = report.human(data)

    assert "attach-selected" in text
    assert "worker-a" in text
    assert "deploy-selected" in text


def test_human_gitlab_report_includes_matching_trace_tail() -> None:
    """CI job summaries include the trace line that matched the search.
    :returns: None; assertions in the body validate the regression.
    """
    report = import_script_module("lib.python.core.report")
    data = {
        "kind": "gitlab_job",
        "status": "PASS",
        "target": "https://gitlab.example.test",
        "records": [
            {"job_id": 123, "name": "selected-job", "trace_tail": "selected trace line"}
        ],
        "errors": [],
    }

    text = report.human(data)

    assert "selected-job" in text
    assert "selected trace line" in text


def test_human_cilium_report_includes_health_payload_summary() -> None:
    """Cilium summaries include nested health data from the agent command.
    :returns: None; assertions in the body validate the regression.
    """
    from unittest.mock import patch

    report = import_script_module("lib.python.core.report")
    health = {"connectivity": {"status": "reachable"}}
    data = {
        "kind": "cilium_status",
        "status": "PASS",
        "target": "unit-context",
        "records": [
            {
                "namespace": "kube-system",
                "name": "cilium-ready",
                "node": "worker-a",
                "status": "PASS",
                "health": health,
            }
        ],
        "errors": [],
    }

    with patch.object(report, "_nested", wraps=report._nested) as nested:
        text = report.human(data)

    nested.assert_called_once_with(health, None, limit=32)
    assert "cilium-ready" in text
    assert "worker-a" in text
    assert "reachable" in text


@pytest.mark.parametrize("operation", ["get", "list"])
def test_human_gitlab_read_metadata(operation: str) -> None:
    """Distinguish runner, branch and variable metadata from missing values.

    :param operation: Single-record or list rendering.
    """
    base = {
        "operation": operation,
        "plan_digest": "abc",
        "target": "team/test",
        "status": "PASS",
    }
    runner = REPORT.human(
        {
            **base,
            "kind": "gitlab_runner",
            "related_job": {
                "id": 17,
                "status": "failed",
                "runner_id": 12,
                "failure_reason": "x" * 125,
            },
            "plan": {"requested_tags": ["arm", "gpu"]},
            "records": [
                {
                    "id": 12,
                    "status": "online",
                    "online": True,
                    "access_level": "ref_protected",
                    "is_shared": False,
                    "tag_list": ["linux", "arm"],
                    "projects": [4, 8],
                },
                {},
            ],
        }
    )
    assert runner == (
        "gitlab_runner: PASS\nTarget: team/test\nRecords: 2\n"
        f"Operation: {operation}\nPlan: abc\nRelated job: id=17 status=failed runner_id=12\n"
        "  failure_reason=" + "x" * 120 + "\nRequested tags: arm,gpu\n"
        "  runner_id=12  status=online  online=True  access=ref_protected  shared=False  tags=linux,arm\n"
        "    projects=[4, 8]\n"
        "  runner_id=unknown  status=unknown  online=unknown  access=unknown  shared=unknown  tags=\n"
        "    projects=[]\n"
    )
    branch = REPORT.human(
        {
            **base,
            "kind": "gitlab_branch_protection",
            "readback": {"protected": True, "verified": False},
            "records": [
                {
                    "name": "b" * 125,
                    "push_access_levels": [
                        {"access_level": 30},
                        None,
                        {"access_level": 40},
                    ],
                    "merge_access_levels": [{"access_level": 40}, {"access_level": 50}],
                    "allow_force_push": True,
                },
                {},
            ],
        }
    )
    assert branch == (
        "gitlab_branch_protection: PASS\nTarget: team/test\nRecords: 2\n"
        f"Operation: {operation}\nPlan: abc\nProtected: true  verified=false\n"
        "  branch=" + "b" * 120 + "  push=30,40  merge=40,50  allow_force_push=true\n"
        "  branch=unknown  push=none  merge=none  allow_force_push=false\n"
    )
    variable = REPORT.human(
        {
            **base,
            "kind": "gitlab_variable",
            "readback": {"present": True, "verified": True},
            "records": [
                {
                    "key": "V" * 124,
                    "environment_scope": "e" * 68,
                    "variable_type": "file",
                    "value": "never display",
                    "masked": True,
                    "protected": True,
                    "raw": True,
                    "value_sha256": "abcdef0123456789",
                },
                {},
            ],
        }
    )
    assert variable == (
        "gitlab_variable: PASS\nTarget: team/test\nRecords: 2\n"
        f"Operation: {operation}\nPlan: abc\nPresent: true  verified=true\n"
        "  key="
        + "V" * 120
        + "  scope="
        + "e" * 64
        + "  type=file  masked=true  protected=true  raw=true  sha256=abcdef012345\n"
        "  key=unknown  scope=*  type=unknown  masked=false  protected=false  raw=false  sha256=none\n"
    )


def test_human_gitlab_write_readback_and_defaults() -> None:
    """Keep verification, observed state, deletion evidence and hash prefixes distinct."""
    base = {"status": "PASS", "target": "team/app", "plan_digest": "abcd"}
    assert REPORT.human(
        {
            "kind": "gitlab_runner",
            "operation": "delete",
            **base,
            "records": [
                {
                    "id": 11,
                    "action": "APPLIED",
                    "verified": True,
                    "after": {"absent": True},
                    "before_tags": ["gpu", "ci"],
                    "after_tags": [],
                },
                {},
            ],
        }
    ) == (
        "gitlab_runner: PASS\nTarget: team/app\nRecords: 2\nOperation: delete\nPlan: abcd\n"
        "  runner_id=11  action=APPLIED  verified=true\n    absence={'absent': True}\n"
        "    before_tags=gpu,ci\n    after_tags=\n"
        "  runner_id=unknown  action=unknown  verified=false\n    absence={}\n"
    )
    assert REPORT.human(
        {
            "kind": "gitlab_branch_protection",
            "operation": "protect",
            **base,
            "readback": {"protected": False},
            "records": [
                {
                    "branch": "b" * 124,
                    "action": "APPLIED",
                    "protected": True,
                    "verified": True,
                },
                {},
            ],
        }
    ) == (
        "gitlab_branch_protection: PASS\nTarget: team/app\nRecords: 2\nOperation: protect\nPlan: abcd\n"
        "Protected: false  verified=false\n  branch="
        + "b"
        * 120
        + "  action=APPLIED  protected=true  verified=true\n"
        "  branch=unknown  action=unknown  protected=false  verified=false\n"
    )
    snapshot = {
        "key": "K" * 125,
        "environment_scope": "s" * 67,
        "before": {
            "value_sha256": "0" * 64,
            "masked": True,
            "protected": True,
            "raw": True,
            "variable_type": "env_var",
            "value": "private",
        },
        "desired": {"value_sha256": "1" * 64},
    }
    assert REPORT.human(
        {
            "kind": "gitlab_variable",
            "operation": "update",
            **base,
            "readback": {"variable": snapshot},
            "records": [
                {
                    "key": "R" * 123,
                    "environment_scope": "e" * 69,
                    "action": "APPLIED",
                    "verified": True,
                    "observed": {"value_sha256": "2" * 64},
                },
                {},
                {"observed": {}},
            ],
        }
    ) == (
        "gitlab_variable: PASS\nTarget: team/app\nRecords: 3\nOperation: update\nPlan: abcd\n"
        "Variable: key="
        + "K" * 120
        + "  scope="
        + "s" * 64
        + "  type=env_var  masked=true  protected=true  raw=true  sha256=000000000000->111111111111\n"
        "  key="
        + "R" * 120
        + "  scope="
        + "e" * 64
        + "  action=APPLIED  verified=true  sha256=222222222222\n"
        "  key=unknown  scope=*  action=unknown  verified=false  sha256=none\n"
        "  key=unknown  scope=*  action=unknown  verified=false  sha256=none\n"
    )
    for kind in ("gitlab_runner", "gitlab_variable", "gitlab_branch_protection"):
        assert REPORT.human({"kind": kind}) == (
            f"{kind}: UNKNOWN\nTarget: unknown\nRecords: 0\nOperation: unknown\nPlan: unavailable\n"
        )
    assert REPORT.human(
        {
            "kind": "gitlab_variable",
            "readback": {"variable": {"before": {}, "desired": {}}},
        }
    ).endswith(
        "Variable: key=unknown  scope=*  type=unknown  masked=false  protected=false  raw=false  sha256=none->none\n"
    )


def test_human_watch_empty_and_completed_pipeline() -> None:
    """Render empty sections, sorted job states, transitions and error multiplicities."""
    data = {
        "kind": "gitlab_pipeline_watch",
        "target": "example",
        "filters": {},
        "status": "BLOCKED",
        "complete": False,
        "success": False,
        "polls": 0,
        "elapsed_seconds": 1,
        "captured_at": "now",
        "records": [],
        "changes": [],
        "choices": [],
        "errors": [
            {"source": "pipeline", "reason": "denied", "count": 2},
            {"source": "jobs", "reason": "missing"},
        ],
    }
    assert REPORT.human(data) == (
        "BLOCKED  complete: no  success: no\n"
        "example  project unresolved  pipeline unresolved  0 polls  1 s  captured now\n"
        "\nPipelines\n  none\n\nChanges\n  none\n\nResults\n  none\n"
        "Errors\n  pipeline: denied count=2\n  jobs: missing\n"
    )
    assert REPORT.human(
        {
            **data,
            "status": "PASS",
            "complete": True,
            "success": True,
            "filters": {
                "project": "team/test",
                "pipeline_id": 15,
                "related_name": "pack",
            },
            "records": [
                {
                    "pipeline_id": 15,
                    "status": "success",
                    "via": "root",
                    "depth": 0,
                    "project_id": 9,
                    "jobs": {"total": 3, "by_status": {"success": 2, "skipped": 1}},
                },
                {
                    "pipeline_id": 16,
                    "status": "skipped",
                    "via": "child",
                    "depth": 1,
                    "project_id": 10,
                    "jobs": {"total": 0, "by_status": {}},
                },
            ],
            "changes": [{"at_seconds": 1, "pipeline_id": 15, "status": "success"}],
            "errors": [],
        }
    ) == (
        "PASS  complete: yes  success: yes\n"
        "example  project team/test  pipeline 15  related 'pack'  0 polls  1 s  captured now\n"
        "\nPipelines\n  15  success  root  depth 0  project 9  3 jobs: skipped 1, success 2\n"
        "  16  skipped  child  depth 1  project 10  0 jobs\n"
        "\nChanges\n  1 s  15  success\n\nResults\n  none\n"
    )


def test_render_modes_and_digest_preserve_unicode_and_order() -> None:
    """Keep discovery output ordered and make plan fingerprints independent of insertion order."""
    import hashlib

    data = {"z": "café", "a": 3}
    escaped = '{"a":3,"z":"caf\\u00e9"}'
    assert REPORT.render_value(data, "json") == '{\n  "a": 3,\n  "z": "caf\\u00e9"\n}\n'
    assert REPORT.render_value(data, "json", True) == escaped + "\n"
    assert (
        REPORT.render_value(data, "json", True, ordered=True) == '{"z":"café","a":3}\n'
    )
    assert REPORT.render_value(data, "yaml") == "a: 3\nz: café\n"
    assert REPORT.render_value("café", "text") == "café\n"
    assert REPORT.plan_digest(data) == hashlib.sha256(escaped.encode()).hexdigest()
    assert (
        REPORT.plan_digest(data, False)
        == hashlib.sha256('{"a":3,"z":"café"}'.encode()).hexdigest()
    )
    with pytest.raises(TypeError, match="^text output requires a string$"):
        REPORT.render_value(data, "text")
    with pytest.raises(ValueError, match="^unsupported output mode$"):
        REPORT.render_value(data, "toml")
    with pytest.raises(ValueError):
        REPORT.render_value(float("nan"), "json")


def test_emit_result_forwards_receipt_and_log_once(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Check discovery isolation, diagnostic forwarding and the exit code for a partial report.

    :param capsys: Capture the public result channel.
    :param monkeypatch: Observe the separate receipt and logging sinks.
    :param tmp_path: Isolate caller-selected destinations.
    """
    from argparse import Namespace
    from unittest.mock import Mock

    portable = import_script_module("lib.python.core.portable")
    logging = import_script_module("lib.python.core.logging")
    receipt, log = Mock(), Mock()
    monkeypatch.setattr(portable, "write_portable_receipt", receipt)
    monkeypatch.setattr(logging, "log_event", log)
    data = {"status": "PARTIAL", "kind": "gitlab_job", "target": "team/test"}
    args = Namespace(
        describe=True,
        json=True,
        yaml=False,
        receipt_out=str(tmp_path / "receipt.json"),
        output_dir=str(tmp_path / "reports"),
    )
    with pytest.raises(ValueError, match="^workflow_report_missing$"):
        REPORT.emit_result({}, args)
    assert REPORT.emit_result(data, args) == 0
    assert capsys.readouterr().out == json.dumps(data, indent=2, sort_keys=True) + "\n"
    receipt.assert_not_called()
    log.assert_not_called()
    assert not list(tmp_path.iterdir())
    args.describe = False
    assert REPORT.emit_result(data, args) == 2
    receipt.assert_called_once_with(data, args.receipt_out)
    log.assert_called_once_with(args, "gitlab_job", "result", "PARTIAL")
    rendered = capsys.readouterr().out
    saved = json.loads(rendered)
    assert Path(saved["report_files"]["json"]).read_text(encoding="utf-8") == rendered
    assert (
        Path(saved["report_files"]["text"]).parent.parent
        == (tmp_path / "reports").resolve()
    )
    receipt.reset_mock()
    log.reset_mock()
    plain = Namespace(json=False, yaml=False, human=True)
    options = Mock(wraps=getattr)
    monkeypatch.setattr(REPORT, "getattr", options, raising=False)
    assert REPORT.emit_result(_access_report(), plain) == 0
    options.assert_any_call(plain, "describe", False)
    options.assert_any_call(plain, "receipt_out", None)
    options.assert_any_call(plain, "output_dir", None)
    assert capsys.readouterr().out == "Access: PASS\n  github: PASS unit/repo\n"
    receipt.assert_not_called()
    log.assert_called_once_with(plain, "access_check", "result", "PASS")


def test_report_routing_boundaries_and_fallbacks() -> None:
    """Show paired authority selection, nested record bounds and truncated report paths."""
    assert REPORT.human(
        {
            "routing": {
                "gitlab": "other",
                "kubernetes": None,
                "harbor": "images",
                "selected_by": "cli",
            },
            "inventory": {"z": 2, "a": 1},
            "errors": [{"source": "job", "reason": "failed"}],
            "report_files": {"json": "p" * 1025, "text": "q" * 1025},
        }
    ) == (
        "diagnostic: UNKNOWN\nRouting: gitlab=other kubernetes=none harbor=images (cli)\n"
        "Target: unknown\nRecords: 0\nInventory: a=1, z=2\nError: job: failed\n"
        "Report JSON: " + "p" * 1024 + "\nReport text: " + "q" * 1024 + "\n"
    )
    assert REPORT.human({"routing": {"gitlab": None}}).splitlines()[1] == (
        "Routing: gitlab=none kubernetes=none harbor=none (unknown)"
    )
    with pytest.raises(TypeError, match="^report search filter must be a string$"):
        REPORT.human({"filters": {"search": 5}})
    fields = {
        "id": 42,
        "name": "n" * 81,
        "stage": "s" * 41,
        "status": "p" * 25,
        "ref": "r" * 49,
        "failure_reason": "f" * 121,
    }
    assert REPORT.human(
        {"kind": "gitlab_job", "operation": "list", "records": [fields]}
    ).splitlines()[3:] == [
        "  id=42  name="
        + "n" * 80
        + "  stage="
        + "s" * 40
        + "  status="
        + "p" * 24
        + "  ref="
        + "r" * 48,
        "    failure_reason=" + "f" * 120,
        "Truncated: false",
    ]
    trace = ["Match " + str(i) for i in range(41)] + ["irrelevant", "MATCH" + "x" * 238]
    result = REPORT.human(
        {
            "kind": "gitlab_job",
            "filters": {"search": "mAtCh"},
            "records": [
                {
                    "pipeline": {"z": "match", "a": "other"},
                    "runner": {"name": "unrelated"},
                    "failure_reason": "timeout",
                    "trace_tail": "\n".join(trace),
                }
            ],
        }
    )
    assert result.split("    failure_reason=")[1].splitlines() == [
        "timeout",
        "    pipeline:",
        '        "z": "match"',
        "    runner:",
        "      {",
        '        "name": "unrelated"',
        "      }",
        "    trace_tail:",
        *["      Match " + str(i) for i in range(2, 41)],
        "      MATCH" + "x" * 235,
    ]
    assert REPORT.human(
        {
            "kind": "gitlab_pipeline",
            "records": [
                {
                    "stages": [{}, {"name": "s" * 125, "terminal": 3, "total": 4}],
                    "progress": {"terminal": 5, "total": 9},
                },
                {},
            ],
        }
    ).splitlines()[4:] == [
        "    jobs: 5/9 terminal",
        "    stage= terminal=0/0",
        "    stage=" + "s" * 120 + " terminal=3/4",
        "  ",
        "    jobs: 0/0 terminal",
    ]


def test_diagnostic_limits_preserve_order_search_and_omissions() -> None:
    """Keep diagnostic fallback, nested data and omission messages bounded."""
    assert REPORT.human({"kind": "access_check"}) == "Access: UNKNOWN\n"
    assert (
        REPORT.human({"kind": "access_check", "surfaces": {"gitlab": {}}})
        == "Access: UNKNOWN\n  gitlab: DRY_RUN \n"
    )
    assert REPORT.human({"kind": "ceph_cluster"}).endswith(
        "Ceph health: UNKNOWN\nInactive PGs: 0\nOSDs down: 0\n"
    )
    roots = [
        {"name": "x" * 241, "type": "osd", "id": i, "children": []} for i in range(129)
    ]
    ceph = REPORT.human(
        {
            "kind": "ceph_cluster",
            "osd_tree": roots,
            "osds": [{"status": "down"}, {"status": "up"}, {"status": "up"}],
            "actions": ["inspect", "repair"],
        }
    ).splitlines()
    assert ceph[5:] == [
        "OSDs down: 1",
        "Ceph hierarchy:",
        *(["  " + "x" * 240] * 128),
        "  ... additional hierarchy nodes omitted",
        "Action: inspect",
        "Action: repair",
    ]
    values = {"z": "unrelated", "a": "Café"}
    assert REPORT._nested(values, "CAFÉ") == ['  "a": "Café",']
    assert REPORT._nested(values, "absent") == [
        "{",
        '  "a": "Café",',
        '  "z": "unrelated"',
        "}",
    ]
    assert REPORT._nested(["x" * 241] * 35, None) == ["["] + ['  "' + "x" * 237] * 31
    assert REPORT.human(
        {
            "kind": "storage_report",
            "filters": {"search": "cafÉ"},
            "records": [
                {"pods": [values], "attachments": [values], "controllers": [values]}
            ],
        }
    ).splitlines()[4:] == [
        "    pods:",
        '        "a": "Café",',
        "    attachments:",
        '        "a": "Café",',
        "    controllers:",
        '        "a": "Café",',
    ]
    assert (
        REPORT.human(
            {
                "kind": "cilium_node",
                "records": [{"findings": [values] * 33}],
                "filters": {"search": "CAFÉ"},
            }
        ).splitlines()[4:]
        == ["    findings:"] + ['        "a": "Café",'] * 32
    )
    assert REPORT.human(
        {
            "kind": "cilium_status",
            "records": [{"health": values}],
            "filters": {"search": "CAFÉ"},
        }
    ).splitlines()[4:] == ["    health:", '        "a": "Café",']
    assert REPORT.human(
        {"kind": "cilium_node", "records": [{"message": "x" * 250}]}
    ).splitlines()[3:] == ["  message=" + "x" * 232]


def test_mtu_record_limit_and_column_widths() -> None:
    """Report overflow only beyond the last visible interface."""
    base = {"kind": "k8s_verify_mtu_consistency"}
    assert REPORT.human(base).splitlines()[:4] == [
        "Physical NIC MTU: UNKNOWN",
        "Target: unknown",
        "Plan: unavailable",
        "Nodes: 0 selected",
    ]
    record = {
        "node": "n" * 26,
        "interface": "i" * 14,
        "pci_device": "p" * 17,
        "mtu": 9000,
        "oper_state": "s" * 8,
        "ipv4_addresses": ["1.2.3.4"] * 7,
    }
    line = (
        "n" * 25
        + "i" * 13
        + " "
        + "p" * 16
        + "  9000 "
        + "s" * 7
        + " "
        + "1.2.3.4," * 6
    )
    for count in (128, 129):
        lines = REPORT.human(
            {**base, "records": [record] * count, "cleanup": {"verified": False}}
        ).splitlines()
        assert lines[7:135] == [line] * 128
        assert lines[135:] == (
            ["... 1 more interfaces in JSON"] if count == 129 else []
        ) + ["Cleanup: UNKNOWN"]


def test_emit_discovery_and_atomic_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve selected reference text and leave no report after failed publication.

    :param tmp_path: Caller-controlled report root.
    :param monkeypatch: Fail only the final directory rename.
    """
    from unittest.mock import Mock

    section = {
        "kind": "reference_section",
        "document": "guide",
        "anchor": "gitlab",
        "pinned": True,
        "text": "café\n",
        "reference": [],
    }
    assert REPORT.emit(section, "human") == "guide#gitlab  pinned True\n\ncafé\n"
    empty = {key: value for key, value in section.items() if key != "text"}
    assert json.loads(REPORT.emit(empty, "json")) == {**empty, "text": ""}
    next_node = {"kind": "reference_next", "tools": {"job.py": {}}, "reference": []}
    assert REPORT.emit(next_node, "human") == "Run\n  job.py  (job.py --help)\n"
    assert (
        REPORT.emit(section, "json")
        == json.dumps(section, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
    assert (
        REPORT.emit({"tools": {"job.py": {}}, "reference": []}, "human", discovery=True)
        == "Run\n  job.py  (job.py --help)\n"
    )
    destination = tmp_path / "nested" / "output"
    replace = Mock(side_effect=OSError("failed publication"))
    monkeypatch.setattr(REPORT.os, "replace", replace)
    with pytest.raises(OSError, match="failed publication"):
        REPORT.emit({"kind": "report/CI-7_a"}, "json", str(destination))
    temporary, final = replace.call_args.args
    assert temporary.name.startswith(".report_CI-7_a-") and final.name.startswith(
        "report_CI-7_a-"
    )
    assert temporary.parent == final.parent == destination.resolve()
    assert not list(destination.iterdir())


def test_readback_headers_handle_missing_and_partial_verification() -> None:
    """Separate a verified negative result from missing verification or a partial snapshot."""
    assert REPORT.human(
        {
            "kind": "gitlab_branch_protection",
            "readback": {"protected": False, "verified": True},
        }
    ).endswith("Protected: false  verified=true\n")
    assert REPORT.human(
        {
            "kind": "gitlab_variable",
            "readback": {"present": False},
        }
    ).endswith("Present: false  verified=false\n")
    for available in ("before", "desired"):
        output = REPORT.human(
            {
                "kind": "gitlab_variable",
                "readback": {"variable": {available: {"value_sha256": "a" * 64}}},
            }
        )
        assert "Variable:" not in output


@pytest.mark.parametrize(
    ("kind", "field", "limit"),
    [
        ("gitlab_job", "pipeline", 12),
        ("gitlab_job", "runner", 12),
        ("storage_report", "pods", 12),
        ("cilium_status", "health", 32),
        ("cilium_node", "findings", 8),
    ],
)
def test_human_caps_each_nested_section(kind: str, field: str, limit: int) -> None:
    """Retain just the first allowed evidence lines and an empty trace when none exists.

    :param kind: Diagnostic report type.
    :param field: Nested record field.
    :param limit: Maximum displayed lines for the section.
    """
    evidence = {f"field_{number:02}": number for number in range(40)}
    item = {field: [evidence] if field in ("pods", "findings") else evidence}
    lines = REPORT.human({"kind": kind, "records": [item]}).splitlines()
    start = lines.index(f"    {field}:") + 1
    expected = ["      {"] + [f'        "field_{i:02}": {i},' for i in range(limit - 1)]
    if kind == "gitlab_job":
        expected.append("    trace_tail:")
    assert lines[start:] == expected


def test_report_defaults_and_absent_cilium_health() -> None:
    """Use empty text selectors for generic records and do not invent missing health evidence."""
    from unittest.mock import Mock

    inputs = Mock(wraps={})
    render = REPORT._record_renderer(inputs)
    assert render({"name": "job"}) == ["  name=job"]
    inputs.get.assert_any_call("kind", "")
    inputs.get.assert_any_call("operation", "")
    assert REPORT.human(
        {"kind": "cilium_status", "records": [{"name": "agent"}]}
    ).splitlines()[3:] == ["  name=agent"]


def test_serialization_options_are_explicit_and_yaml_is_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the JSON and YAML encoders independent of library defaults and report absent YAML.

    :param monkeypatch: Observe encoder arguments and simulate a consumer without PyYAML.
    """
    import sys
    from unittest.mock import Mock

    import yaml

    data = {"z": "café", "a": 1}
    encode = Mock(wraps=json.dumps)
    dump = Mock(wraps=yaml.safe_dump)
    monkeypatch.setattr(REPORT.json, "dumps", encode)
    monkeypatch.setattr(yaml, "safe_dump", dump)
    assert REPORT._nested(data, None) == ["{", '  "a": 1,', '  "z": "café"', "}"]
    encode.assert_called_once_with(data, indent=2, ensure_ascii=False, sort_keys=True)
    encode.reset_mock()
    assert (
        REPORT.render_value(data, "json", ordered=True, compact=True)
        == '{"z":"café","a":1}\n'
    )
    encode.assert_called_once_with(
        data,
        indent=None,
        separators=(",", ":"),
        sort_keys=False,
        ensure_ascii=False,
        allow_nan=False,
    )
    assert REPORT.render_value(data, "yaml") == "a: 1\nz: café\n"
    dump.assert_called_once_with(data, sort_keys=True, allow_unicode=True)
    monkeypatch.setitem(sys.modules, "yaml", None)
    with pytest.raises(RuntimeError, match="^PyYAML is required for --yaml$"):
        REPORT.render_value(data, "yaml")


def test_paired_files_use_utf8_and_the_default_report_name(tmp_path: Path) -> None:
    """Observe the encoding requested for both outputs before atomic publication.

    :param tmp_path: Selected report destination.
    """
    from unittest.mock import patch

    data = {"target": "café"}
    with patch.object(
        Path, "write_text", autospec=True, side_effect=Path.write_text
    ) as write:
        rendered = REPORT.emit(data, "json", str(tmp_path))
    paths = json.loads(rendered)["report_files"]
    machine, human = Path(paths["json"]), Path(paths["text"])
    assert machine.name == "report.json" and human.name == "report.txt"
    assert machine.parent == human.parent and machine.parent.name.startswith("report-")
    assert machine.read_text(encoding="utf-8") == rendered
    assert "Target: café\n" in human.read_text(encoding="utf-8")
    assert write.call_count == 2
    for invocation in write.call_args_list:
        temporary, text = invocation.args
        assert invocation.kwargs == {"encoding": "utf-8"}
        saved = machine.parent / temporary.name
        assert saved in (machine, human) and saved.read_text(encoding="utf-8") == text
