"""Regression coverage for closed-world required CI evidence.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, MutableMapping
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from conftest import REPO_ROOT, load_module

GATE = load_module(
    "tools.ci_required_result", REPO_ROOT / "tools" / "ci_required_result.py"
)
CONTRACT_ROOT = REPO_ROOT
COMMIT = "a" * 40
PIPELINE_ID = "regression-pipeline"
RUNNER_DIGEST = "sha256:" + "b" * 64
FOCUSED_RECEIPT: Final = Path("ci/mutation-focused.json")
MUTATION_STEP: Final = "mutation"


if TYPE_CHECKING:
    from lib.python.core.json_types import JSONValue


def _contract_path(*parts: str) -> Path:
    """Resolve an inventoried CI contract path from the repository root.

    :param *parts: Path or command fragments joined by the helper.
    :returns: Joined repository path.

    """
    return CONTRACT_ROOT.joinpath(*parts)


def _emit_args(
    job: str, outcomes: Mapping[str, str], output: Path
) -> argparse.Namespace:
    """Build one required-job evidence emitter invocation.

    :param job: Inventoried CI job whose steps are reported.
    :param outcomes: Step names mapped to observed result states.
    :param output: Directory receiving CI and smoke evidence files.
    :returns: Parsed-argument-shaped namespace for the emitter.
    """
    return argparse.Namespace(
        inventory=_contract_path("inventory", "ci", "smoke-tests.yaml"),
        binding=REPO_ROOT / "standards-binding.yaml",
        job=job,
        commit=COMMIT,
        pipeline_id=PIPELINE_ID,
        runner_digest=RUNNER_DIGEST,
        step_results=json.dumps(outcomes, sort_keys=True),
        junit=[],
        tap=[],
        output_dir=output,
        dry_run=False,
    )


def _aggregate_args(output: Path, *, commit: str = COMMIT) -> argparse.Namespace:
    """Build the required-result aggregator invocation.

    :param output: Directory containing predecessor evidence files.
    :param commit: Commit identity expected to match every file.
    :returns: Argument namespace selecting inventory, workflow, and runtime ID.
    """
    return argparse.Namespace(
        inventory=_contract_path("inventory", "ci", "smoke-tests.yaml"),
        binding=REPO_ROOT / "standards-binding.yaml",
        job="required-result",
        workflow=_contract_path(".github", "workflows", "validate.yml"),
        commit=commit,
        pipeline_id=PIPELINE_ID,
        runner_digest=RUNNER_DIGEST,
        input_dir=output,
        dry_run=False,
    )


def _run_cli(
    mode: str, args: argparse.Namespace, monkeypatch: pytest.MonkeyPatch
) -> int:
    """Invoke the real adapter using the existing evidence arguments."""
    argv = ["ci_required_result.py", mode]
    for name, value in vars(args).items():
        option = "--" + name.replace("_", "-")
        if isinstance(value, bool):
            if value:
                argv.append(option)
        elif isinstance(value, list):
            for item in value:
                argv.extend((option, str(item)))
        else:
            argv.extend((option, str(value)))
    monkeypatch.setattr(sys, "argv", argv)
    return GATE.main()


def _success_steps(job: str) -> Mapping[str, str]:
    """Mark every inventoried step of one job successful.

    :param job: Job key looked up in smoke-test inventory.
    :returns: Required step names mapped to ``success``.
    """
    record = GATE._inventory(_emit_args(job, {}, Path("unused")).inventory)[job]
    return {step: "success" for step in record["requiredSteps"]}


def _complete_predecessors(output: Path) -> None:
    """Emit matching passing evidence for every non-aggregate job.

    :param output: Directory receiving CI and smoke predecessor records.

    :returns: None; the helper records behavior through its side effects.
    """
    inventory = GATE._inventory(_aggregate_args(output).inventory)
    for job, record in inventory.items():
        if not record.get("aggregationJob"):
            assert GATE.emit(_emit_args(job, _success_steps(job), output)) == 0


def _alter(path: Path, field: str, value: JSONValue) -> None:
    """Change one field in a generated JSON evidence file.

    :param path: Existing evidence file under the scratch output directory.
    :param field: Top-level evidence key to overwrite.
    :param value: Replacement used to simulate a failed gate.

    :returns: None; the helper records behavior through its side effects.
    """
    record: MutableMapping[str, JSONValue] = json.loads(
        path.read_text(encoding="utf-8")
    )
    record[field] = value
    path.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")


def test_yaml_loader_rejects_duplicate_explicit_mapping_keys(tmp_path: Path) -> None:
    """Refuse YAML whose repeated key would overwrite prior evidence.

    :param tmp_path: Scratch directory receiving the malformed YAML document.

    :returns: None; assertions in the body validate the regression.
    """
    source = tmp_path / "duplicate.yaml"
    source.write_text("job: first\njob: second\n", encoding="utf-8")

    with pytest.raises(GATE.EvidenceError, match="unreadable_evidence"):
        GATE._load_yaml_mapping(source)


def test_yaml_loader_keeps_valid_merges_boolean_keys_and_date_scalars(
    tmp_path: Path,
) -> None:
    """Retain the supported SafeLoader behavior around unique explicit keys.

    :param tmp_path: Scratch directory receiving the accepted YAML document.

    :returns: None; assertions in the body validate the preservation contract.
    """
    source = tmp_path / "supported.yaml"
    source.write_text(
        "defaults: &defaults\n"
        "  enabled: true\n"
        "  release: 2026-10-13\n"
        "job:\n"
        "  <<: *defaults\n"
        "  enabled: false\n"
        "on: true\n",
        encoding="utf-8",
    )

    loaded = GATE._load_yaml_mapping(source)
    job = loaded["job"]

    assert isinstance(job, Mapping)
    assert job["enabled"] is False
    assert job["release"] == date(2026, 10, 13)
    assert loaded[True] is True


def test_complete_required_evidence_aggregates_only_when_every_job_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accept a closed set of matching successful predecessor receipts.

    :param tmp_path: Scratch evidence directory for all inventoried jobs.
    :param monkeypatch: Set the real aggregate adapter's arguments.

    :returns: None; assertions in the body validate the regression.
    """
    _complete_predecessors(tmp_path)

    assert _run_cli("aggregate", _aggregate_args(tmp_path), monkeypatch) == 0


@pytest.mark.parametrize("dry_run", (False, True), ids=("write", "dry-run"))
def test_emit_cli_validates_receipts_with_or_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Validate the same successful evidence in emit and dry-run modes."""
    job = FOCUSED_RECEIPT.stem
    steps = _success_steps(job)
    reports = tmp_path / "reports"
    args = _emit_args(job, steps, reports)
    args.dry_run = dry_run
    junit = tmp_path / "suite.xml"
    tap = tmp_path / "suite.tap"
    junit.write_text('<testsuite tests="1" skipped="0"/>', encoding="utf-8")
    tap.write_text("1..1\nok 1 - native fixture\n", encoding="utf-8")
    args.junit = [junit]
    args.tap = [tap]

    assert _run_cli("emit", args, monkeypatch) == 0
    if dry_run:
        assert not reports.exists()
        return

    for path in (FOCUSED_RECEIPT, Path("smoke") / FOCUSED_RECEIPT.name):
        record = json.loads((reports / path).read_bytes())
        assert record["job"] == job
        assert record["commit"] == COMMIT
        assert record["pipeline_id"] == PIPELINE_ID
        assert record["runner_digest"] == RUNNER_DIGEST
        assert record["status"] == "passed"
        assert record["skipped_required_tests"] == 0
    ci_result = json.loads((reports / FOCUSED_RECEIPT).read_bytes())
    assert ci_result["step_results"] == steps


def test_emit_rejects_missing_required_step(tmp_path: Path) -> None:
    """Refuse evidence that omits one required inventory step.

    :param tmp_path: Scratch output directory for the attempted receipt.

    :returns: None; assertions in the body validate the regression.
    """
    outcomes = _success_steps("validate")
    outcomes.pop(next(iter(outcomes)))

    with pytest.raises(GATE.EvidenceError, match="step_results_missing"):
        GATE.emit(_emit_args("validate", outcomes, tmp_path))


def test_aggregate_rejects_warning_or_skipped_evidence(tmp_path: Path) -> None:
    """Fail aggregate when CI or smoke evidence has warnings or skips.

    :param tmp_path: Scratch evidence directory modified between checks.

    :returns: None; assertions in the body validate the regression.
    """
    _complete_predecessors(tmp_path)
    for kind in ("ci", "smoke"):
        _alter(tmp_path / kind / "validate.json", "warnings", 1)

    assert GATE.aggregate(_aggregate_args(tmp_path)) == 1

    _complete_predecessors(tmp_path)
    for kind in ("ci", "smoke"):
        _alter(tmp_path / kind / "validate.json", "skipped_required_tests", 1)

    assert GATE.aggregate(_aggregate_args(tmp_path)) == 1


@pytest.mark.parametrize(
    ("kind", "path", "field"),
    (
        ("ci", "cleanup", "status"),
        ("smoke", "checks", "cleanup"),
    ),
)
def test_aggregate_rejects_failed_cleanup_despite_passed_top_status(
    tmp_path: Path, kind: str, path: Path, field: str
) -> None:
    """Fail aggregate for nested cleanup failure beneath a PASS receipt.

    :param tmp_path: Scratch evidence directory for predecessor jobs.
    :param kind: CI or smoke receipt branch to corrupt.
    :param path: Parent object containing the nested cleanup field.
    :param field: Nested status key changed to failed.

    :returns: None; assertions in the body validate the regression.
    """
    _complete_predecessors(tmp_path)
    record = json.loads((tmp_path / kind / "validate.json").read_text(encoding="utf-8"))
    record[path][field] = "failed"
    (tmp_path / kind / "validate.json").write_text(
        json.dumps(record, sort_keys=True), encoding="utf-8"
    )

    assert GATE.aggregate(_aggregate_args(tmp_path)) == 1


def test_aggregate_rejects_wrong_runtime_identity(tmp_path: Path) -> None:
    """Reject evidence whose commit differs from aggregator identity.

    :param tmp_path: Scratch evidence directory for predecessor jobs.

    :returns: None; assertions in the body validate the regression.
    """
    _complete_predecessors(tmp_path)

    assert GATE.aggregate(_aggregate_args(tmp_path, commit="d" * 40)) == 1


def test_aggregate_rejects_missing_or_extra_inventoried_job(tmp_path: Path) -> None:
    """Reject both absent required jobs and undeclared extra receipts.

    :param tmp_path: Scratch evidence directory modified between checks.

    :returns: None; assertions in the body validate the regression.
    """
    _complete_predecessors(tmp_path)
    for kind in ("ci", "smoke"):
        (tmp_path / kind / "test-install.json").unlink()

    with pytest.raises(GATE.EvidenceError, match="unreadable_evidence"):
        GATE.aggregate(_aggregate_args(tmp_path))

    _complete_predecessors(tmp_path)
    for kind in ("ci", "smoke"):
        source = tmp_path / kind / "validate.json"
        (tmp_path / kind / "unexpected.json").write_text(source.read_text())

    assert GATE.aggregate(_aggregate_args(tmp_path)) == 1


class FocusedReceiptChange(StrEnum):
    """A single invariant broken on an otherwise valid focused receipt."""

    MISSING_RECEIPT = "missing-receipt"
    STALE_SHA = "stale-sha"
    FAILED_STATUS = "failed-status"
    MISSING_STEP = "missing-step"
    FAILED_STEP = "failed-step"


def _receipt_bytes(root: Path) -> tuple[tuple[Path, bytes], ...]:
    """Capture receipt bytes and paths for comparison without shared mutable state."""
    return tuple(
        (path.relative_to(root), path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    )


@pytest.fixture(scope="module")
def focused_receipt_baseline(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[tuple[Path, bytes], ...]:
    """Freeze a complete predecessor set once for all rejection cases."""
    root = tmp_path_factory.mktemp("focused-receipt-baseline")
    _complete_predecessors(root)
    assert GATE.aggregate(_aggregate_args(root)) == 0
    return _receipt_bytes(root)


@pytest.mark.parametrize("change", FocusedReceiptChange)
def test_aggregate_rejects_invalid_focused_receipt_without_rewriting_inputs(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    change: FocusedReceiptChange,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject one bad focused invariant while preserving all input evidence."""
    for relative, content in focused_receipt_baseline:
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    receipt = tmp_path / FOCUSED_RECEIPT
    assert receipt.is_file(), "the focused job must emit a CI receipt"

    if change is FocusedReceiptChange.MISSING_RECEIPT:
        receipt.unlink()
    elif change is FocusedReceiptChange.STALE_SHA:
        _alter(receipt, "commit", "d" * 40)
    elif change is FocusedReceiptChange.FAILED_STATUS:
        _alter(receipt, "status", "failed")
    else:
        steps = json.loads(receipt.read_bytes())["step_results"]
        if change is FocusedReceiptChange.MISSING_STEP:
            del steps[MUTATION_STEP]
        else:
            steps[MUTATION_STEP] = "failure"
        _alter(receipt, "step_results", steps)

    before = _receipt_bytes(tmp_path)
    if change is FocusedReceiptChange.MISSING_RECEIPT:
        assert _run_cli("aggregate", _aggregate_args(tmp_path), monkeypatch) == 2
        assert "unreadable_evidence" in capsys.readouterr().err
    else:
        assert _run_cli("aggregate", _aggregate_args(tmp_path), monkeypatch) == 1
    assert _receipt_bytes(tmp_path) == before
