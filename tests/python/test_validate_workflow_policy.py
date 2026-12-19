"""Regression tests for the required validation workflow gates.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import email.message
import io
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self
from urllib.parse import urlsplit

import pytest
import yaml
from conftest import (
    REPO_ROOT,
    import_script_module,
    install_executable,
    load_module,
    read_journal,
    selected_test_paths,
)

if TYPE_CHECKING:
    from lib.python.core.json_types import JSONObject

WORKFLOW: Final = REPO_ROOT / ".github" / "workflows" / "validate.yml"
SMOKE_INVENTORY: Final = REPO_ROOT / "inventory" / "ci" / "smoke-tests.yaml"
FOCUSED_JOB: Final = "mutation-focused"
FOCUSED_STEPS: Final = frozenset({"tools", "scope", "baseline", "mutation", "evidence"})
ACCEPTANCE: Final = load_module(
    "workflow_policy_check_live_acceptance",
    REPO_ROOT / "tools" / "check_live_acceptance.py",
)
POLICY: Final = ACCEPTANCE.load_policy(
    REPO_ROOT / ACCEPTANCE.POLICY_FILE, REPO_ROOT / ACCEPTANCE.POLICY_SCHEMA_FILE
)
CHECKER_COMMAND: Final = "python tools/check_live_acceptance.py"
GITHUB_STATUS_TOOL: Final = REPO_ROOT / "tools" / "github_status.py"
GITHUB_STATUS: Final = load_module(
    "workflow_policy_github_status",
    GITHUB_STATUS_TOOL,
)
PROVENANCE: Final = import_script_module("lib.python.core.provenance")


def _workflow_text() -> str:
    """Read the committed GitHub validation workflow for policy assertions.

    :returns: Full UTF-8 workflow source text.
    :raises OSError: The workflow file cannot be read.
    """  # noqa: DOC502 - Path.read_text propagates filesystem errors.
    return WORKFLOW.read_text(encoding="utf-8")


def test_validate_workflow_runs_required_static_policy_gates() -> None:
    """Keep the shared registry unconditional and visible to required aggregation.

    :returns: None; assertions verify required workflow wiring and failure propagation.
    """
    text = _workflow_text()
    workflow = yaml.safe_load(text)
    validate = workflow["jobs"]["validate"]
    matching = [
        step
        for step in validate["steps"]
        if 'scripts/ci/static.sh --base "$base_sha"' in str(step.get("run", ""))
    ]

    assert len(matching) == 1
    step = matching[0]
    assert step["id"] == "static"
    assert "if" not in step
    assert step.get("continue-on-error") in (None, False)
    assert "|| true" not in str(step["run"])
    assert "git diff --check" in text
    assert "validate" in workflow["jobs"]["required-result"]["needs"]
    evidence = next(
        item
        for item in validate["steps"]
        if "ci_required_result.py emit" in str(item.get("run", ""))
    )
    assert "steps.static.outcome" in evidence["env"]["STEP_RESULTS"]


def test_focused_mutation_supplies_required_exact_candidate_evidence() -> None:
    """Require one automatic focused gate and keep its evidence aggregatable."""
    workflow = yaml.safe_load(_workflow_text())
    records = yaml.safe_load(SMOKE_INVENTORY.read_text(encoding="utf-8"))["jobs"]
    (focused,) = [record for record in records if record["job"] == FOCUSED_JOB]
    jobs = workflow["jobs"]
    assert set(jobs) == {record["job"] for record in records}
    assert "pull_request" in workflow["on"]
    assert "main" in workflow["on"]["push"]["branches"]
    assert workflow["env"]["CI_SOURCE_SHA"] == (
        "${{ github.event.pull_request.head.sha || github.sha }}"
    )
    assert focused["releaseBlocking"] is True
    assert focused["evidencePath"] == f"reports/smoke/{FOCUSED_JOB}.json"
    assert len(focused["requiredSteps"]) == len(FOCUSED_STEPS)
    assert set(focused["requiredSteps"]) == FOCUSED_STEPS

    job = jobs[FOCUSED_JOB]
    assert "if" not in job
    assert job.get("continue-on-error") in (None, False)
    assert FOCUSED_JOB in jobs["required-result"]["needs"]
    steps = job["steps"]
    required = [step for step in steps if step.get("id") in FOCUSED_STEPS]
    assert len(required) == len(FOCUSED_STEPS)
    assert {step["id"] for step in required} == FOCUSED_STEPS
    assert all(step.get("continue-on-error") in (None, False) for step in required)

    (checkout,) = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]
    assert checkout["with"]["ref"] == "${{ env.CI_SOURCE_SHA }}"
    (emitter,) = [
        step
        for step in steps
        if "ci_required_result.py emit" in str(step.get("run", ""))
    ]
    assert emitter["if"] == "always()"
    assert json.loads(emitter["env"]["STEP_RESULTS"]) == {
        name: f"${{{{ steps.{name}.outcome }}}}" for name in FOCUSED_STEPS
    }
    arguments = shlex.split(emitter["run"])
    assert arguments[arguments.index("--job") + 1] == FOCUSED_JOB
    assert arguments[arguments.index("--commit") + 1] == "$CI_SOURCE_SHA"
    assert arguments[arguments.index("--output-dir") + 1] == "reports"

    upload, diagnostics = [
        step
        for step in steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert upload["if"] == "always()"
    assert upload["with"]["name"] == f"ci-evidence-{FOCUSED_JOB}"
    assert upload["with"]["path"] == "reports"
    assert not diagnostics["with"]["name"].startswith("ci-evidence-")
    assert diagnostics["with"]["path"] == "${{ env.FOCUSED_WORKSPACE }}/mutants"


def test_validate_workflow_runs_installed_package_smoke() -> None:
    """The validation workflow runs the isolated installed-package smoke."""
    text = _workflow_text()

    assert "tests/python/test_installed_package.py" in text


def test_acceptance_evaluator_is_offline_and_unconditional() -> None:
    """GitHub runs the offline evaluator without invoking live publication."""
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["validate"]["steps"]

    matching = [
        step
        for step in steps
        if "tests/python/test_live_acceptance.py"
        in selected_test_paths(str(step.get("run", "")))
    ]
    assert len(matching) == 1, "exactly one offline acceptance evaluator must run"
    step = matching[0]
    assert "offline" in str(step.get("name", "")).lower()
    assert "if" not in step
    assert step.get("continue-on-error") in (None, False)
    assert "|| true" not in str(step.get("run"))


def test_validate_workflow_evaluates_committed_receipts_unconditionally() -> None:
    """GitHub runs the committed-receipt checker as one unconditional step."""
    workflow = yaml.safe_load(_workflow_text())
    steps = workflow["jobs"]["validate"]["steps"]

    matching = [step for step in steps if CHECKER_COMMAND in str(step.get("run", ""))]
    assert len(matching) == 1, "exactly one committed-receipt evaluation must run"
    step = matching[0]
    assert step.get("id") == "live_acceptance"
    assert "if" not in step
    assert step.get("continue-on-error") in (None, False)
    assert "|| true" not in str(step.get("run"))
    named = [step.get("id") for step in steps if step.get("id")]
    assert named.index("live_acceptance") > named.index("whitespace"), (
        "the live-acceptance step runs after every other check step"
    )


def test_validate_workflow_schedules_the_declared_freshness_check() -> None:
    """The workflow's schedule matches the tracked live-acceptance policy."""
    workflow = yaml.safe_load(_workflow_text())
    triggers = workflow["on"]

    assert POLICY["scheduled_workflow"] == ".github/workflows/validate.yml"
    assert [entry["cron"] for entry in triggers["schedule"]] == [
        POLICY["scheduled_cron"]
    ]
    assert triggers["workflow_dispatch"]["inputs"]["aggregate"]["default"] is False
    publication = next(
        item
        for item in workflow["jobs"]["validate"]["steps"]
        if item.get("id") == "live_acceptance"
    )
    assert "inputs.aggregate" in publication["env"]["AGGREGATE_ACCEPTANCE"]
    concurrency = workflow["concurrency"]
    assert "github.sha" in concurrency["group"]
    assert "pull_request.number" in concurrency["group"]
    assert (
        concurrency["cancel-in-progress"]
        == "${{ github.event_name == 'pull_request' }}"
    )


def test_workflows_bound_artifact_retention_and_keep_required_result_lightweight() -> (
    None
):
    """Every artifact upload bounds retention and workflows enforce mutation/agg rules."""
    for workflow_name in ("validate.yml", "mutation.yml"):
        workflow = yaml.safe_load(
            (REPO_ROOT / ".github" / "workflows" / workflow_name).read_text(
                encoding="utf-8"
            )
        )
        uploads = [
            step["with"]
            for job in workflow["jobs"].values()
            for step in job["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ]
        assert uploads, f"{workflow_name} must declare artifact uploads"
        for upload in uploads:
            assert "retention-days" in upload, (
                f"{workflow_name}:{upload.get('name')} missing retention-days"
            )
            retention = upload["retention-days"]
            if isinstance(retention, int):
                assert 1 <= retention <= 30, (
                    f"{workflow_name}:{upload.get('name')} retention out of bounds: {retention}"
                )
            else:
                numbers = [int(tok) for tok in re.findall(r"\b\d+\b", str(retention))]
                assert numbers and all(1 <= n <= 30 for n in numbers), (
                    f"{workflow_name}:{upload.get('name')} expression retention out of bounds: {retention}"
                )

    validate_wf = yaml.safe_load(_workflow_text())
    req_job = validate_wf["jobs"]["required-result"]
    assert "!cancelled()" in str(req_job.get("if", ""))
    assert "contains(needs.*.result, 'cancelled')" in str(req_job.get("if", ""))
    agg_install = next(
        step
        for step in req_job["steps"]
        if step.get("name") == "Install aggregation tools"
    )
    assert "mamba env create" not in str(agg_install.get("run", ""))
    assert "PyYAML>=6,<7" in str(agg_install.get("run", ""))

    mutation_wf = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "mutation.yml").read_text(
            encoding="utf-8"
        )
    )
    mut_steps = mutation_wf["jobs"]["mutation-broad"]["steps"]
    for step in mut_steps:
        assert "|| true" not in str(step.get("run", "")), (
            f"mutation.yml step {step.get('name')!r} must not use || true"
        )
    mut_step = next(step for step in mut_steps if step.get("id") == "mutmut")
    assert (
        mut_step["timeout-minutes"]
        < mutation_wf["jobs"]["mutation-broad"]["timeout-minutes"]
    )
    record_step = next(
        step
        for step in mut_steps
        if step.get("name")
        == "Record verified zero-survivor modules into mutation cache"
    )
    assert record_step.get("if") == "steps.mutmut.outcome == 'success'"
    save_step = next(
        step
        for step in mut_steps
        if str(step.get("uses", "")).startswith("actions/cache/save@")
    )
    assert "steps.mutmut.outcome == 'success'" in str(save_step.get("if", ""))
    assert "cache_updated == 'true'" in str(save_step.get("if", ""))
    assert "github.run_attempt" in str(save_step["with"]["key"])

    focused_steps = validate_wf["jobs"][FOCUSED_JOB]["steps"]
    focused_restore = next(
        step
        for step in focused_steps
        if step.get("id") == "mutation_cache"
        and str(step.get("uses", "")).startswith("actions/cache/restore@")
    )
    assert focused_restore["with"]["path"] == ".cache/mutation"
    # Unified mut- prefix across mutation-focused and mutation-broad
    broad_restore = next(
        step
        for step in mut_steps
        if step.get("id") == "mutation_cache"
        and str(step.get("uses", "")).startswith("actions/cache/restore@")
    )
    assert (
        focused_restore["with"]["restore-keys"].strip()
        == broad_restore["with"]["restore-keys"].strip()
    )
    focused_save = next(
        step
        for step in focused_steps
        if str(step.get("uses", "")).startswith("actions/cache/save@")
    )
    assert "github.run_attempt" in str(focused_save["with"]["key"])
    assert "mut-" in str(focused_save["with"]["key"])
    assert "mut-focused-" not in str(focused_save["with"]["key"])
    assert "steps.mutation.outcome == 'success'" in str(focused_save.get("if", ""))
    assert "cache_updated == 'true'" in str(focused_save.get("if", ""))
    focused_scope = next(step for step in focused_steps if step.get("id") == "scope")
    assert "--cache-dir .cache/mutation" in str(focused_scope.get("run", ""))
    focused_mut = next(step for step in focused_steps if step.get("id") == "mutation")
    assert "--cache-dir .cache/mutation" in str(focused_mut.get("run", ""))
    assert ".all_cached == true" in str(focused_mut.get("run", ""))
    assert "(.uncached_targets | length == 0)" in str(focused_mut.get("run", ""))
    assert "(.cached_targets | sort) == (.selected_targets | sort)" in str(
        focused_mut.get("run", "")
    )
    focused_diag = next(
        step
        for step in focused_steps
        if step.get("with", {}).get("name") == "mutation-focused-diagnostics"
    )
    assert "failure()" in str(focused_diag.get("if", ""))
    assert 1 <= int(focused_diag["with"]["retention-days"]) <= 7


LIVE_SHA: Final = "a" * 40
LIVE_DIGEST: Final = "b" * 64
LIVE_TESTED_REVISION: Final = "c" * 40
LIVE_REPORT_URL: Final = "https://github.example.test/unit/repo/actions/runs/19"
LIVE_REPOSITORY: Final = "/".join(
    urlsplit(LIVE_REPORT_URL).path.strip("/").split("/")[:2]
)
FAKE_PUBLICATION_TOOLS: Final = r"""
import json
import os
import pathlib
import sys

if pathlib.Path(sys.argv[0]).name == "python":
    expected = ["tools/check_live_acceptance.py", "--root", ".", "--json"]
    aggregate = os.environ["AGGREGATE_ACCEPTANCE"] == "true"
    expected += ["--aggregate"] if aggregate else ["--no-aggregate", "--receipts", "tests/acceptance/candidate"]
    assert sys.argv[1:] == expected
    print(json.dumps({
        "status": os.environ["FAKE_ACCEPTANCE_STATUS"],
        "functional_digest": os.environ["FAKE_DIGEST"],
        "mode": "aggregate" if aggregate else "targeted",
        "tested_revision": os.environ["FAKE_TESTED_REVISION"],
    }))
    raise SystemExit(0 if os.environ["FAKE_ACCEPTANCE_STATUS"] == "PASS" else 1)

args = sys.argv[1:]
url = next(arg for arg in args if arg.startswith("https://"))
route = url.split("/repos/unit/repo/", 1)[1]
method = args[args.index("--request") + 1] if "--request" in args else "GET"
body = json.loads(args[args.index("--data") + 1]) if "--data" in args else {}
with pathlib.Path(os.environ["FAKE_JOURNAL"]).open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({"method": method, "route": route, "body": body}) + "\n")

mismatch = os.environ["FAKE_READBACK_MISMATCH"]
if route == "deployments" and method == "POST":
    response = {"id": 71}
elif route == "deployments/71" and method == "GET":
    response = {
        "sha": os.environ["CI_SOURCE_SHA"],
        "environment": os.environ["LIVE_ENVIRONMENT"],
        "payload": {
            "report_url": os.environ["REPORT_URL"],
            "functional_digest": os.environ["FAKE_DIGEST"],
            "mode": "aggregate" if os.environ["AGGREGATE_ACCEPTANCE"] == "true" else "targeted",
            "tested_revision": os.environ["FAKE_TESTED_REVISION"],
        },
    }
    if mismatch in {"sha", "environment"}:
        response[mismatch] = "different"
    elif mismatch == "report_url":
        response["payload"]["report_url"] = "https://example.test/different"
    elif mismatch in {"functional_digest", "mode", "tested_revision"}:
        response["payload"][mismatch] = "different"
elif route == "deployments/71/statuses":
    response = {
        "state": "success",
        "log_url": os.environ["REPORT_URL"],
        "environment_url": os.environ["REPORT_URL"],
    }
    if mismatch in response:
        response[mismatch] = "different"
    if method == "GET":
        response = [response]
else:
    raise SystemExit(98)
print(json.dumps(response))
"""


def _run_live_publication(
    fake_bin: Path,
    call_journal: Path,
    tmp_path: Path,
    *,
    checker_status: str = "PASS",
    mismatch: str = "",
    aggregate: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Sequence[JSONObject]]:
    """Execute workflow Bash with only checker and HTTP transport replaced.

    :param fake_bin: Fixture directory receiving offline command doubles.
    :param call_journal: Sanitized request journal owned by this test.
    :param tmp_path: Isolated workspace containing the generated report.
    :param checker_status: Receipt evaluator outcome and matching exit status.
    :param mismatch: Read-back field deliberately changed by the transport.
    :param aggregate: Manual aggregate mode instead of automatic targeted evaluation.
    :returns: Shell result and the recorded HTTP requests in execution order.
    """
    workflow = yaml.safe_load(_workflow_text())
    step = next(
        item
        for item in workflow["jobs"]["validate"]["steps"]
        if item.get("id") == "live_acceptance"
    )
    for tool in ("python", "curl"):
        install_executable(
            fake_bin, tool, f"#!{sys.executable}\n{FAKE_PUBLICATION_TOOLS}"
        )
    environment = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_TOKEN": "offline-test-token",
        "GITHUB_API_URL": "https://api.github.example.test",
        "GITHUB_REPOSITORY": LIVE_REPOSITORY,
        "CI_SOURCE_SHA": LIVE_SHA,
        "LIVE_ENVIRONMENT": step.get("env", {}).get("LIVE_ENVIRONMENT", ""),
        "REPORT_URL": LIVE_REPORT_URL,
        "FAKE_JOURNAL": str(call_journal),
        "FAKE_ACCEPTANCE_STATUS": checker_status,
        "FAKE_DIGEST": LIVE_DIGEST,
        "FAKE_TESTED_REVISION": LIVE_TESTED_REVISION,
        "AGGREGATE_ACCEPTANCE": str(aggregate).lower(),
        "FAKE_READBACK_MISMATCH": mismatch,
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result, read_journal(call_journal)


@pytest.mark.parametrize("aggregate", (False, True))
def test_live_acceptance_publishes_verified_candidate_and_report(
    fake_bin: Path, call_journal: Path, tmp_path: Path, aggregate: bool
) -> None:
    """Publish success only after candidate and report read-back agree."""
    result, calls = _run_live_publication(
        fake_bin, call_journal, tmp_path, aggregate=aggregate
    )

    assert result.returncode == 0, result.stderr
    assert [(item["method"], item["route"]) for item in calls] == [
        ("POST", "deployments"),
        ("GET", "deployments/71"),
        ("POST", "deployments/71/statuses"),
        ("GET", "deployments/71/statuses"),
    ]
    deployment = calls[0]["body"]
    assert isinstance(deployment, dict)
    assert deployment["ref"] == LIVE_SHA
    assert deployment["environment"] == "live-acceptance"
    assert deployment["auto_merge"] is False
    assert deployment["required_contexts"] == []
    assert deployment["production_environment"] is False
    assert deployment["payload"] == {
        "report_url": LIVE_REPORT_URL,
        PROVENANCE.FUNCTIONAL_DIGEST_KEY: LIVE_DIGEST,
        "mode": "aggregate" if aggregate else "targeted",
        "tested_revision": LIVE_TESTED_REVISION,
    }
    status = calls[2]["body"]
    assert isinstance(status, dict)
    assert status["state"] == "success"
    assert status["auto_inactive"] is False
    assert status["log_url"] == status["environment_url"] == LIVE_REPORT_URL


def test_failed_live_acceptance_makes_no_deployment_requests(
    fake_bin: Path, call_journal: Path, tmp_path: Path
) -> None:
    """A failed receipt evaluation stops before any deployment mutation."""
    result, calls = _run_live_publication(
        fake_bin, call_journal, tmp_path, checker_status="BLOCKED"
    )

    assert result.returncode != 0
    assert calls == []


@pytest.mark.parametrize(
    "mismatch",
    (
        "sha",
        "environment",
        "report_url",
        PROVENANCE.FUNCTIONAL_DIGEST_KEY,
        "mode",
        "tested_revision",
        "state",
        "log_url",
        "environment_url",
    ),
)
def test_live_acceptance_rejects_mismatched_deployment_readback(
    fake_bin: Path, call_journal: Path, tmp_path: Path, mismatch: str
) -> None:
    """Reject stale or unrelated deployment/status evidence from the API."""
    result, calls = _run_live_publication(
        fake_bin, call_journal, tmp_path, mismatch=mismatch
    )

    assert result.returncode != 0
    assert calls
    if mismatch in {
        "sha",
        "environment",
        "report_url",
        PROVENANCE.FUNCTIONAL_DIGEST_KEY,
        "mode",
        "tested_revision",
    }:
        assert all(item["method"] != "POST" for item in calls[1:])


REQUIRED_REPORT_URL: Final = LIVE_REPORT_URL.replace(
    "github.example.test", "github.com"
)
REQUIRED_STATUS_MAX_ATTEMPTS: Final = 5
FAKE_WORKFLOW_PYTHON: Final = r"""
import email.message
import importlib.util
import io
import json
import os
import pathlib
import socket
import sys
import urllib.error

args = sys.argv[1:]
journal = pathlib.Path(os.environ["FAKE_JOURNAL"])


def _record(entry):
    with journal.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry) + "\n")


if args[0] == "tools/ci_required_result.py":
    operation = args[1]
    entry = {"operation": operation}
    if operation == "emit":
        entry["outcomes"] = json.loads(args[args.index("--step-results") + 1])
    else:
        assert operation == "aggregate"
    _record(entry)
    raise SystemExit(0)

assert args[0] == "tools/github_status.py", f"unexpected python call: {args}"
spec = importlib.util.spec_from_file_location(
    "fake_github_status", os.environ["FAKE_STATUS_TOOL"]
)
assert spec is not None and spec.loader is not None
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class _FakeResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(url, code, headers=None):
    hdrs = email.message.Message()
    for key, value in (headers or {}).items():
        hdrs[key] = value
    return urllib.error.HTTPError(
        url, code, f"HTTP {code}", hdrs, io.BytesIO(b"{}")
    )


expected_state = os.environ["FAKE_EXPECTED_STATE"]
mismatch = os.environ["FAKE_STATUS_MISMATCH"]
post_fail_mode = os.environ.get("FAKE_POST_FAIL_MODE", "")
get_fail_mode = os.environ.get("FAKE_GET_FAIL_MODE", "")
post_count = 0
get_count = 0


def _fake_urlopen(request, timeout=None):
    global post_count, get_count
    method = request.get_method()
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers.get("authorization") == f"Bearer {os.environ['GH_TOKEN']}"
    assert headers.get("accept") == "application/vnd.github+json"
    assert headers.get("x-github-api-version") == "2022-11-28"
    entry = {"operation": method, "method": method, "url": request.full_url}
    if method == "POST":
        assert headers.get("content-type") == "application/json"
        post_count += 1
        entry["body"] = json.loads(request.data.decode("utf-8"))
        _record(entry)
        if post_fail_mode == "dns_once" and post_count == 1:
            raise urllib.error.URLError(
                socket.gaierror(-3, "Temporary failure in name resolution")
            )
        if post_fail_mode.startswith("http_"):
            code = int(post_fail_mode.split("_", 1)[1])
            raise _http_error(request.full_url, code)
        return _FakeResponse({"id": 1, "state": entry["body"]["state"]})

    get_count += 1
    _record(entry)
    if get_fail_mode == "transient_503_once" and get_count == 1:
        raise _http_error(request.full_url, 503, {"Retry-After": "0"})
    if get_fail_mode.startswith("http_"):
        code = int(get_fail_mode.split("_", 1)[1])
        raise _http_error(request.full_url, code)

    status = {
        "context": os.environ["STATUS_CONTEXT"],
        "state": expected_state,
        "target_url": os.environ["FAKE_TARGET_URL"],
    }
    response = {"sha": os.environ["CI_SOURCE_SHA"], "statuses": [status]}
    if mismatch == "delayed" and get_count == 1:
        status["state"] = "pending" if expected_state != "pending" else "failure"
    elif mismatch == "sha":
        response["sha"] = "different"
    elif mismatch:
        status[mismatch] = "different"
    return _FakeResponse(response)


def _fake_sleep(seconds):
    _record({"operation": "sleep", "method": "sleep", "seconds": seconds})


module.urllib.request.urlopen = _fake_urlopen
module.time.sleep = _fake_sleep
raise SystemExit(module.main(args[1:]))
"""


def _run_required_result(
    fake_bin: Path,
    call_journal: Path,
    tmp_path: Path,
    *,
    mismatch: str = "delayed",
    post_fail_mode: str = "",
    get_fail_mode: str = "",
) -> tuple[subprocess.CompletedProcess[str], Sequence[JSONObject], int]:
    """Run the aggregate workflow against deterministic status visibility.

    :param fake_bin: Existing fixture directory for offline command doubles.
    :param call_journal: Request and emitter journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    :param mismatch: Persistent wrong status field, or one initially delayed read.
    :param post_fail_mode: Optional injected POST failure mode.
    :param get_fail_mode: Optional injected GET failure mode.
    :returns: Shell outcome, ordered operations, and configured retry bound.
    """
    workflow = yaml.safe_load(_workflow_text())
    step = next(
        item
        for item in workflow["jobs"]["required-result"]["steps"]
        if "ci_required_result.py aggregate" in str(item.get("run", ""))
    )
    install_executable(
        fake_bin, "python", f"#!{sys.executable}\n{FAKE_WORKFLOW_PYTHON}"
    )
    environment = {
        **os.environ,
        **{key: str(value) for key, value in step["env"].items()},
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_TOKEN": "offline-test-token",
        "GITHUB_REPOSITORY": LIVE_REPOSITORY,
        "GITHUB_RUN_ID": LIVE_REPORT_URL.rsplit("/", 1)[1],
        "CI_SOURCE_SHA": LIVE_SHA,
        "CI_RUNNER_IMAGE": f"unit/image@sha256:{LIVE_DIGEST}",
        "FAKE_JOURNAL": str(call_journal),
        "FAKE_STATUS_TOOL": str(GITHUB_STATUS_TOOL),
        "FAKE_TARGET_URL": REQUIRED_REPORT_URL,
        "FAKE_EXPECTED_STATE": "success",
        "FAKE_STATUS_MISMATCH": mismatch,
        "FAKE_POST_FAIL_MODE": post_fail_mode,
        "FAKE_GET_FAIL_MODE": get_fail_mode,
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    attempts = int(step["env"].get("STATUS_READBACK_ATTEMPTS", 1))
    return result, read_journal(call_journal), attempts


@pytest.mark.parametrize(
    "mismatch", ("delayed", "sha", "context", "state", "target_url")
)
def test_required_result_retries_readback_without_republishing(
    fake_bin: Path, call_journal: Path, tmp_path: Path, mismatch: str
) -> None:
    """Wait for visibility while rejecting persistent wrong commit or status.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Per-test operation journal.
    :param tmp_path: Isolated working directory.
    :param mismatch: Wrong field retained through every read, or initial delay only.
    """
    result, calls, attempts = _run_required_result(
        fake_bin, call_journal, tmp_path, mismatch=mismatch
    )
    assert 0 < attempts <= REQUIRED_STATUS_MAX_ATTEMPTS
    operations = [item["operation"] for item in calls]
    assert operations.count("POST") == 1
    post_call = next(item for item in calls if item["operation"] == "POST")
    get_call = next(item for item in calls if item["operation"] == "GET")
    assert post_call["url"] == (
        f"https://api.github.com/repos/{LIVE_REPOSITORY}/statuses/{LIVE_SHA}"
    )
    assert get_call["url"] == (
        f"https://api.github.com/repos/{LIVE_REPOSITORY}/commits/{LIVE_SHA}/status"
    )
    assert post_call["body"] == {
        "state": "success",
        "context": "ci-skills/required",
        "description": "Required CI passed",
        "target_url": REQUIRED_REPORT_URL,
    }
    if mismatch != "delayed":
        assert result.returncode != 0
        assert operations.count("GET") == attempts
        assert operations.count("sleep") == attempts - 1
    else:
        assert result.returncode == 0, result.stderr
        assert operations == ["aggregate", "POST", "GET", "sleep", "GET", "emit"]
    assert calls[-1] == {
        "operation": "emit",
        "outcomes": {
            "aggregate": "success",
            "status": "failure" if mismatch != "delayed" else "success",
        },
    }


@pytest.mark.parametrize("status_code", (401, 403, 404, 422))
def test_required_result_terminal_http_error_stops_without_retry(
    fake_bin: Path, call_journal: Path, tmp_path: Path, status_code: int
) -> None:
    """Terminal HTTP failures stop on attempt 1 and preserve failed status evidence.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Per-test operation journal.
    :param tmp_path: Isolated working directory.
    :param status_code: Terminal 4xx HTTP status returned by GitHub.
    """
    result, calls, _attempts = _run_required_result(
        fake_bin,
        call_journal,
        tmp_path,
        mismatch="",
        get_fail_mode=f"http_{status_code}",
    )

    assert result.returncode != 0
    assert [item["operation"] for item in calls] == ["aggregate", "POST", "GET", "emit"]
    assert calls[-1] == {
        "operation": "emit",
        "outcomes": {"aggregate": "success", "status": "failure"},
    }


def test_required_result_recovers_from_transient_dns_and_503(
    fake_bin: Path, call_journal: Path, tmp_path: Path
) -> None:
    """Recover from transient runner DNS and 503 blips on publish and read-back.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Per-test operation journal.
    :param tmp_path: Isolated working directory.
    """
    result, calls, _attempts = _run_required_result(
        fake_bin,
        call_journal,
        tmp_path,
        mismatch="",
        post_fail_mode="dns_once",
        get_fail_mode="transient_503_once",
    )

    assert result.returncode == 0, result.stderr
    assert [item["operation"] for item in calls] == [
        "aggregate",
        "POST",
        "sleep",
        "POST",
        "GET",
        "sleep",
        "GET",
        "emit",
    ]
    assert calls[-1] == {
        "operation": "emit",
        "outcomes": {"aggregate": "success", "status": "success"},
    }


def test_required_result_download_excludes_its_previous_artifact() -> None:
    """Keep producer selection dynamic while excluding the reporting job itself."""
    workflow = yaml.safe_load(_workflow_text())
    job = workflow["jobs"]["required-result"]
    downloads = [
        step["with"]
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    ]
    assert downloads == [
        {
            "pattern": "ci-evidence-!(${{ github.job }})",
            "path": "reports",
            "merge-multiple": True,
        }
    ]
    for producer in job["needs"]:
        uploads = [
            step["with"]["name"]
            for step in workflow["jobs"][producer]["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
            and step["with"]["name"].startswith("ci-evidence-")
        ]
        assert uploads == [f"ci-evidence-{producer}"]


PENDING_STEP_NAME: Final = "Publish and read back pending required status"


def _run_pending_status(
    fake_bin: Path,
    call_journal: Path,
    tmp_path: Path,
    *,
    mismatch: str = "",
    post_fail_mode: str = "",
    get_fail_mode: str = "",
) -> tuple[subprocess.CompletedProcess[str], Sequence[JSONObject], int]:
    """Run the shared pending-status step against a deterministic status API.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Request journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    :param mismatch: First-read staleness or persistent wrong status state.
    :param post_fail_mode: Optional injected POST failure mode.
    :param get_fail_mode: Optional injected GET failure mode.
    :returns: Shell outcome, ordered requests, and the configured retry bound.
    """
    workflow = yaml.safe_load(_workflow_text())
    step = next(
        item
        for item in workflow["jobs"]["validate"]["steps"]
        if item.get("name") == PENDING_STEP_NAME
    )
    install_executable(
        fake_bin, "python", f"#!{sys.executable}\n{FAKE_WORKFLOW_PYTHON}"
    )
    environment = {
        **os.environ,
        **{key: str(value) for key, value in step["env"].items()},
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "GH_TOKEN": "offline-test-token",
        "GITHUB_REPOSITORY": LIVE_REPOSITORY,
        "GITHUB_RUN_ID": LIVE_REPORT_URL.rsplit("/", 1)[1],
        "CI_SOURCE_SHA": LIVE_SHA,
        "FAKE_JOURNAL": str(call_journal),
        "FAKE_STATUS_TOOL": str(GITHUB_STATUS_TOOL),
        "FAKE_TARGET_URL": REQUIRED_REPORT_URL,
        "FAKE_EXPECTED_STATE": "pending",
        "FAKE_STATUS_MISMATCH": mismatch,
        "FAKE_POST_FAIL_MODE": post_fail_mode,
        "FAKE_GET_FAIL_MODE": get_fail_mode,
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    attempts = int(step["env"].get("STATUS_READBACK_ATTEMPTS", 1))
    return result, read_journal(call_journal), attempts


def test_pending_status_publishes_once_and_reads_back_immediate_visibility(
    fake_bin: Path, call_journal: Path, tmp_path: Path
) -> None:
    """Accept a first read that already shows the posted pending status.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Request journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    """
    result, calls, _attempts = _run_pending_status(fake_bin, call_journal, tmp_path)

    assert result.returncode == 0, result.stderr
    assert [item["method"] for item in calls] == ["POST", "GET"]
    assert calls[0]["url"] == (
        f"https://api.github.com/repos/{LIVE_REPOSITORY}/statuses/{LIVE_SHA}"
    )
    assert calls[1]["url"] == (
        f"https://api.github.com/repos/{LIVE_REPOSITORY}/commits/{LIVE_SHA}/status"
    )
    assert calls[0]["body"] == {
        "state": "pending",
        "context": "ci-skills/required",
        "description": "Required CI is running",
        "target_url": REQUIRED_REPORT_URL,
    }


def test_pending_status_retries_until_the_posted_status_is_visible(
    fake_bin: Path, call_journal: Path, tmp_path: Path
) -> None:
    """Wait for read-after-write visibility without republishing.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Request journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    """
    result, calls, _attempts = _run_pending_status(
        fake_bin, call_journal, tmp_path, mismatch="delayed"
    )

    assert result.returncode == 0, result.stderr
    assert [item["method"] for item in calls] == ["POST", "GET", "sleep", "GET"]


def test_pending_status_persistent_mismatch_fails_after_the_bound(
    fake_bin: Path, call_journal: Path, tmp_path: Path
) -> None:
    """Reject a read-back that never shows the posted pending status.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Request journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    """
    result, calls, attempts = _run_pending_status(
        fake_bin, call_journal, tmp_path, mismatch="state"
    )

    assert 0 < attempts <= REQUIRED_STATUS_MAX_ATTEMPTS
    assert result.returncode != 0
    methods = [item["method"] for item in calls]
    assert methods.count("POST") == 1
    assert methods.count("GET") == attempts
    assert methods.count("sleep") == attempts - 1


@pytest.mark.parametrize("status_code", (401, 403, 404, 422))
def test_pending_status_terminal_http_error_stops_without_retry(
    fake_bin: Path, call_journal: Path, tmp_path: Path, status_code: int
) -> None:
    """Stop immediately on terminal HTTP errors instead of retrying.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Request journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    :param status_code: Terminal 4xx HTTP status returned by GitHub.
    """
    result, calls, _attempts = _run_pending_status(
        fake_bin, call_journal, tmp_path, get_fail_mode=f"http_{status_code}"
    )

    assert result.returncode != 0
    assert [item["method"] for item in calls] == ["POST", "GET"]


def test_pending_status_recovers_from_transient_dns_failure(
    fake_bin: Path, call_journal: Path, tmp_path: Path
) -> None:
    """Pending status publication retries transient DNS resolution errors.

    :param fake_bin: Isolated command-double directory.
    :param call_journal: Request journal owned by this test.
    :param tmp_path: Isolated shell working directory.
    """
    result, calls, _attempts = _run_pending_status(
        fake_bin, call_journal, tmp_path, post_fail_mode="dns_once"
    )

    assert result.returncode == 0, result.stderr
    assert [item["method"] for item in calls] == ["POST", "sleep", "POST", "GET"]


UNIT_STATUS_CONTEXT: Final = "unit/required"
UNIT_STATUS_DESCRIPTION: Final = "Unit status check"
UNIT_API_URL: Final = "https://api.github.example.test"


class _StaticResponse:
    """Minimal context-managed response double for github_status unit tests."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        """Return the configured response payload bytes."""
        return self._body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _make_http_error(
    url: str, code: int, headers: dict[str, str] | None = None
) -> urllib.error.HTTPError:
    """Construct a closed-safe HTTPError for offline retry policy tests."""
    msg = email.message.Message()
    for key, value in (headers or {}).items():
        msg[key] = value
    return urllib.error.HTTPError(url, code, f"HTTP {code}", msg, io.BytesIO(b"{}"))


def test_github_status_exponential_backoff_and_retry_after(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify backoff, HTTP-date Retry-After, exact URLs/headers, and retry logs."""
    delays: list[float] = []
    seen_urls: list[tuple[str, str]] = []
    calls = 0
    secret = "secret-token-value"
    expected_post = f"{UNIT_API_URL}/repos/{LIVE_REPOSITORY}/statuses/{LIVE_SHA}"
    expected_get = f"{UNIT_API_URL}/repos/{LIVE_REPOSITORY}/commits/{LIVE_SHA}/status"

    def _opener(request: urllib.request.Request, *, timeout: float) -> _StaticResponse:
        nonlocal calls
        assert timeout == 15.0
        headers = {k.lower(): v for k, v in request.header_items()}
        assert headers["authorization"] == f"Bearer {secret}"
        assert headers["accept"] == "application/vnd.github+json"
        assert headers["x-github-api-version"] == "2022-11-28"
        method = request.get_method()
        seen_urls.append((method, request.full_url))
        if method == "POST":
            assert request.full_url == expected_post
            assert headers["content-type"] == "application/json"
        else:
            assert request.full_url == expected_get
        calls += 1
        if calls == 1:
            raise urllib.error.URLError(
                socket.gaierror(-3, "Temporary failure in name resolution")
            )
        if calls == 2:
            raise _make_http_error(request.full_url, 503)
        if calls == 3:
            raise _make_http_error(request.full_url, 429, {"Retry-After": "99"})
        if calls == 4:
            # 3.0s delta: strictly below http_max_delay (5.0) and backoff (5.0).
            raise _make_http_error(
                request.full_url,
                429,
                {"Retry-After": "Wed, 21 Oct 2015 07:28:03 GMT"},
            )
        if method == "POST":
            return _StaticResponse(b'{"id": 1}')
        return _StaticResponse(
            json.dumps(
                {
                    "sha": LIVE_SHA,
                    "statuses": [
                        {
                            "context": UNIT_STATUS_CONTEXT,
                            "state": GITHUB_STATUS.CommitStatusState.SUCCESS,
                            "target_url": REQUIRED_REPORT_URL,
                        }
                    ],
                }
            ).encode("utf-8")
        )

    GITHUB_STATUS.publish_and_verify(
        repo=LIVE_REPOSITORY,
        sha=LIVE_SHA,
        context=UNIT_STATUS_CONTEXT,
        state=GITHUB_STATUS.CommitStatusState.SUCCESS,
        description=UNIT_STATUS_DESCRIPTION,
        target_url=REQUIRED_REPORT_URL,
        token=secret,
        api_url=UNIT_API_URL,
        http_attempts=5,
        http_backoff=1.0,
        http_max_delay=5.0,
        timeout=15.0,
        opener=_opener,
        sleep=delays.append,
        now=lambda: 1445412480.0,
        jitter=lambda _u, _a, _d: 0.0,
    )
    stderr = capsys.readouterr().err
    assert calls == 6
    assert delays == [1.0, 2.0, 5.0, 3.0]
    assert seen_urls[-2:] == [("POST", expected_post), ("GET", expected_get)]
    assert stderr.count("github_status: retry POST") == 4
    assert secret not in stderr


def test_github_status_default_jitter_and_malformed_retry_after() -> None:
    """Default jitter stays bounded and malformed Retry-After falls back cleanly."""
    delays: list[float] = []
    headers_seq = ("nan", "-5", "not-a-date", "Wed, 21 Oct 99999 07:28:03 GMT")
    calls = 0

    def _opener(request: urllib.request.Request, *, timeout: float) -> _StaticResponse:
        nonlocal calls
        assert timeout > 0
        calls += 1
        if calls <= len(headers_seq):
            raise _make_http_error(
                request.full_url, 429, {"Retry-After": headers_seq[calls - 1]}
            )
        if request.get_method() == "POST":
            return _StaticResponse(b'{"id": 1}')
        return _StaticResponse(
            json.dumps(
                {
                    "sha": LIVE_SHA,
                    "statuses": [
                        {
                            "context": UNIT_STATUS_CONTEXT,
                            "state": GITHUB_STATUS.CommitStatusState.SUCCESS,
                            "target_url": REQUIRED_REPORT_URL,
                        }
                    ],
                }
            ).encode("utf-8")
        )

    GITHUB_STATUS.publish_and_verify(
        repo=LIVE_REPOSITORY,
        sha=LIVE_SHA,
        context=UNIT_STATUS_CONTEXT,
        state=GITHUB_STATUS.CommitStatusState.SUCCESS,
        description=UNIT_STATUS_DESCRIPTION,
        target_url=REQUIRED_REPORT_URL,
        token="offline-test-token",
        http_attempts=5,
        http_backoff=1.0,
        http_max_delay=10.0,
        opener=_opener,
        sleep=delays.append,
    )
    assert len(delays) == 4
    for attempt, delay in enumerate(delays, start=1):
        base = min(10.0, 1.0 * (2 ** (attempt - 1)))
        assert base <= delay <= min(10.0, base * 1.25)


@pytest.mark.parametrize("code", (400, 401, 403, 404, 422))
def test_github_status_terminal_4xx_fails_attempt_one_without_token_leak(
    code: int,
) -> None:
    """Terminal 4xx responses fail on attempt 1 with zero retries and no token leak."""
    delays: list[float] = []
    attempts = 0
    secret = "ghs_never_leak_this_token"

    def _opener(request: urllib.request.Request, *, timeout: float) -> _StaticResponse:
        nonlocal attempts
        assert timeout > 0
        attempts += 1
        raise _make_http_error(request.full_url, code)

    with pytest.raises(GITHUB_STATUS.StatusPublishError) as exc_info:
        GITHUB_STATUS.publish_and_verify(
            repo=LIVE_REPOSITORY,
            sha=LIVE_SHA,
            context=UNIT_STATUS_CONTEXT,
            state=GITHUB_STATUS.CommitStatusState.SUCCESS,
            description=UNIT_STATUS_DESCRIPTION,
            target_url=REQUIRED_REPORT_URL,
            token=secret,
            http_attempts=5,
            opener=_opener,
            sleep=delays.append,
        )

    assert attempts == 1
    assert delays == []
    assert str(code) in str(exc_info.value)
    assert secret not in str(exc_info.value)


def test_github_status_exhausted_dns_retries_fail_bounded() -> None:
    """Persistent DNS failures stop after the configured attempt bound."""
    delays: list[float] = []
    attempts = 0

    def _opener(_request: urllib.request.Request, *, timeout: float) -> _StaticResponse:
        nonlocal attempts
        assert timeout > 0
        attempts += 1
        raise urllib.error.URLError(
            socket.gaierror(-3, "Temporary failure in name resolution")
        )

    with pytest.raises(GITHUB_STATUS.StatusPublishError, match="after 4 attempt"):
        GITHUB_STATUS.publish_and_verify(
            repo=LIVE_REPOSITORY,
            sha=LIVE_SHA,
            context=UNIT_STATUS_CONTEXT,
            state=GITHUB_STATUS.CommitStatusState.SUCCESS,
            description=UNIT_STATUS_DESCRIPTION,
            target_url=REQUIRED_REPORT_URL,
            token="offline-test-token",
            http_attempts=4,
            http_backoff=1.0,
            http_max_delay=10.0,
            opener=_opener,
            sleep=delays.append,
            jitter=lambda _u, _a, _d: 0.0,
        )

    assert attempts == 4
    assert delays == [1.0, 2.0, 4.0]


def test_github_status_cli_help_dry_run_and_missing_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify --help, --dry-run (zero writes/no token), and missing-token fail-closed."""
    with pytest.raises(SystemExit) as help_exc:
        GITHUB_STATUS.main(["--help"])
    assert help_exc.value.code == 0
    assert "publish" in capsys.readouterr().out

    with pytest.raises(SystemExit) as sub_help_exc:
        GITHUB_STATUS.main(["publish", "--help"])
    assert sub_help_exc.value.code == 0
    assert "--dry-run" in capsys.readouterr().out

    monkeypatch.delenv("GH_TOKEN", raising=False)
    opened: list[object] = []

    def _forbid_open(*_args: object, **_kwargs: object) -> _StaticResponse:
        opened.append(True)
        raise AssertionError("network must not be called")

    monkeypatch.setattr(GITHUB_STATUS.urllib.request, "urlopen", _forbid_open)
    dry_rc = GITHUB_STATUS.main(
        [
            "publish",
            "--repo",
            LIVE_REPOSITORY,
            "--sha",
            LIVE_SHA,
            "--context",
            UNIT_STATUS_CONTEXT,
            "--state",
            GITHUB_STATUS.CommitStatusState.SUCCESS,
            "--description",
            UNIT_STATUS_DESCRIPTION,
            "--target-url",
            REQUIRED_REPORT_URL,
            "--api-url",
            UNIT_API_URL,
            "--dry-run",
        ]
    )
    assert dry_rc == 0
    assert opened == []
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == "dry-run"
    assert (
        plan["post_url"]
        == f"{UNIT_API_URL}/repos/{LIVE_REPOSITORY}/statuses/{LIVE_SHA}"
    )
    assert (
        plan["status_url"]
        == f"{UNIT_API_URL}/repos/{LIVE_REPOSITORY}/commits/{LIVE_SHA}/status"
    )
    assert plan["body"] == {
        "state": "success",
        "context": UNIT_STATUS_CONTEXT,
        "description": UNIT_STATUS_DESCRIPTION,
        "target_url": REQUIRED_REPORT_URL,
    }

    missing_rc = GITHUB_STATUS.main(
        [
            "publish",
            "--repo",
            LIVE_REPOSITORY,
            "--sha",
            LIVE_SHA,
            "--context",
            UNIT_STATUS_CONTEXT,
            "--state",
            GITHUB_STATUS.CommitStatusState.SUCCESS,
            "--description",
            UNIT_STATUS_DESCRIPTION,
            "--target-url",
            REQUIRED_REPORT_URL,
        ]
    )
    assert missing_rc == 1
    assert opened == []
    assert "token must be non-empty" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("param_name", "bad_value"),
    (
        ("readback_delay", float("nan")),
        ("http_backoff", float("inf")),
        ("http_max_delay", float("nan")),
        ("timeout", float("nan")),
    ),
)
def test_github_status_rejects_non_finite_numeric_parameters(
    param_name: str, bad_value: float
) -> None:
    """Reject NaN and Inf timing bounds before issuing any network call."""
    kwargs: dict[str, object] = {
        "repo": LIVE_REPOSITORY,
        "sha": LIVE_SHA,
        "context": UNIT_STATUS_CONTEXT,
        "state": GITHUB_STATUS.CommitStatusState.SUCCESS,
        "description": UNIT_STATUS_DESCRIPTION,
        "target_url": REQUIRED_REPORT_URL,
        "token": "offline-test-token",
        param_name: bad_value,
    }
    with pytest.raises(GITHUB_STATUS.StatusPublishError, match="finite"):
        GITHUB_STATUS.publish_and_verify(**kwargs)
