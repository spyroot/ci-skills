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
from types import MappingProxyType
from typing import TYPE_CHECKING, Final
from unittest.mock import Mock

import pytest
import yaml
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
JUNIT_SINGLE: Final = "suite.xml"
JUNIT_NESTED: Final = "suites.xml"
JUNIT_DEFAULT: Final = "default.xml"
TAP_REPORT: Final = "suite.tap"
TAP_SECOND: Final = "second.tap"
DELETE_FIELD: Final = object()
TEST_REPORTS: Final = MappingProxyType(
    {
        JUNIT_SINGLE: '<testsuite tests="3" skipped="0"/>',
        JUNIT_DEFAULT: '<testsuite tests="1"/>',
        JUNIT_NESTED: (
            '<testsuites><testsuite tests="1" skipped="0"/>'
            '<testsuite name="other" tests="3"/></testsuites>'
        ),
        TAP_REPORT: "1..1\nok 1 - native fixture\n",
        TAP_SECOND: "1..1\nok 1 - second fixture\n",
    }
)
YAML_MAPPING: Final = (
    "defaults: &defaults\n"
    "  enabled: true\n"
    "  release: 2026-10-13\n"
    "job:\n"
    "  <<: *defaults\n"
    "  enabled: false\n"
    "on: true\n"
)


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


def _emit_with_test_reports(root: Path) -> argparse.Namespace:
    """Copy the valid reports and create one focused emission invocation."""
    for name, content in TEST_REPORTS.items():
        (root / name).write_text(content, encoding="utf-8")
    job = FOCUSED_RECEIPT.stem
    args = _emit_args(job, _success_steps(job), root / "reports")
    args.junit = [root / JUNIT_SINGLE, root / JUNIT_DEFAULT, root / JUNIT_NESTED]
    args.tap = [root / TAP_REPORT, root / TAP_SECOND]
    return args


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


@pytest.mark.parametrize(
    "invalid",
    (
        YAML_MAPPING + "on: false\n",
        YAML_MAPPING.replace(
            "  enabled: false\n", "  enabled: false\n  enabled: true\n"
        ),
        YAML_MAPPING.replace("on: true\n", "[one, two]: true\n"),
    ),
    ids=("root-duplicate", "nested-duplicate", "unhashable-key"),
)
def test_yaml_loader_rejects_each_invalid_key_and_preserves_input(
    tmp_path: Path, invalid: str
) -> None:
    """Mutate one key invariant of a valid document with merges and scalars."""
    source = tmp_path / "duplicate.yaml"
    source.write_text(invalid, encoding="utf-8")
    original = source.read_bytes()

    with pytest.raises(GATE.EvidenceError, match="unreadable_evidence") as rejected:
        GATE._load_yaml_mapping(source)

    cause = rejected.value.__cause__
    assert isinstance(cause, yaml.constructor.ConstructorError)
    if not invalid.endswith("[one, two]: true\n"):
        assert cause.problem == "duplicate_yaml_key"
        assert cause.problem_mark is not None
        assert (
            invalid.splitlines()[cause.problem_mark.line]
            .lstrip()
            .startswith(("on:", "enabled:"))
        )
    assert source.read_bytes() == original


def test_yaml_loader_keeps_valid_merges_boolean_keys_and_date_scalars(
    tmp_path: Path,
) -> None:
    """Retain the supported SafeLoader behavior around unique explicit keys.

    :param tmp_path: Scratch directory receiving the accepted YAML document.

    :returns: None; assertions in the body validate the preservation contract.
    """
    source = tmp_path / "supported.yaml"
    source.write_text(YAML_MAPPING, encoding="utf-8")

    loaded = GATE._load_yaml_mapping(source)
    job = loaded["job"]

    assert isinstance(job, Mapping)
    assert job["enabled"] is False
    assert job["release"] == date(2026, 10, 13)
    assert loaded[True] is True


@pytest.mark.parametrize("deep", (None, True))
def test_yaml_loader_preserves_safe_constructor_depth(
    monkeypatch: pytest.MonkeyPatch, deep: bool | None
) -> None:
    """Forward explicit deep construction and retain the default shallow call."""
    document = "one: value\n"
    loader = GATE.UniqueKeySafeLoader(document)
    node = yaml.compose(document)
    keys = Mock(wraps=loader.construct_object)
    parent = Mock(return_value={"one": "value"})
    monkeypatch.setattr(loader, "construct_object", keys)
    monkeypatch.setattr(yaml.SafeLoader, "construct_mapping", parent)
    options = {} if deep is None else {"deep": deep}
    try:
        assert loader.construct_mapping(node, **options) == {"one": "value"}
        keys.assert_called_once_with(node.value[0][0], deep=bool(deep))
        parent.assert_called_once_with(node, deep=bool(deep))
    finally:
        loader.dispose()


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


@pytest.mark.parametrize(
    ("dry_run", "include_reports"),
    (
        pytest.param(False, True, id="write"),
        pytest.param(True, True, id="dry-run"),
        pytest.param(False, False, id="default-without-test-reports"),
    ),
)
def test_emit_cli_validates_receipts_with_or_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    include_reports: bool,
) -> None:
    """Validate the same successful evidence in emit and dry-run modes."""
    job = FOCUSED_RECEIPT.stem
    steps = _success_steps(job)
    args = _emit_with_test_reports(tmp_path)
    reports = args.output_dir
    args.dry_run = dry_run
    args.log_format = "json"
    args.log_file = tmp_path / "emission.jsonl"
    args.run_id = PIPELINE_ID
    if not include_reports:
        args.junit = []
        args.tap = []

    collect_skips = Mock(wraps=GATE._skip_count)
    monkeypatch.setattr(GATE, "_skip_count", collect_skips)
    assert _run_cli("emit", args, monkeypatch) == 0
    collect_skips.assert_called_once_with(args.junit, args.tap)
    diagnostic = capsys.readouterr()
    assert diagnostic.out == ""
    assert args.log_file.read_text(encoding="utf-8") == diagnostic.err
    events = [json.loads(line) for line in diagnostic.err.splitlines()]
    assert [(event["event"], event["result"]) for event in events] == [
        ("start", "PASS"),
        ("finish", "PASS"),
    ]
    assert all(event["component"] == "ci_required_result" for event in events)
    assert all(event["operation"] == "emit" for event in events)
    assert all(
        event["run_id"] == PIPELINE_ID and event["level"] == "info" for event in events
    )
    assert all(event["error_class"] is None for event in events)
    assert all(event["mode"] == ("dry_run" if dry_run else "live") for event in events)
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
        assert record["warnings"] == 0
        assert record["evidence_sanitized"] is True
    ci_result = json.loads((reports / FOCUSED_RECEIPT).read_bytes())
    assert ci_result["step_results"] == steps
    assert ci_result["blocking_reasons"] == []
    assert ci_result["cleanup"] == {"status": "passed", "remaining": []}


@pytest.mark.parametrize(
    ("name", "replacement", "count", "reason"),
    (
        (JUNIT_SINGLE, TEST_REPORTS[JUNIT_SINGLE].replace('"0"', '"2"'), 2, ""),
        (
            JUNIT_NESTED,
            TEST_REPORTS[JUNIT_NESTED].replace(
                'name="other"', 'name="other" skipped="3"'
            ),
            3,
            "",
        ),
        (
            TAP_REPORT,
            TEST_REPORTS[TAP_REPORT].rstrip() + " # SkIp unavailable\n",
            1,
            "",
        ),
        (JUNIT_SINGLE, "<testsuite", None, "junit_unreadable"),
        (JUNIT_SINGLE, None, None, "junit_unreadable"),
        (TAP_REPORT, None, None, "tap_unreadable"),
    ),
    ids=(
        "junit-suite",
        "junit-suites",
        "tap-skip",
        "bad-xml",
        "missing-xml",
        "missing-tap",
    ),
)
def test_emit_cli_rejects_one_invalid_test_report_and_preserves_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    replacement: str | None,
    count: int | None,
    reason: str,
) -> None:
    """Require every selected test to run and every declared report to be readable."""
    args = _emit_with_test_reports(tmp_path)
    path = tmp_path / name
    if replacement is None:
        path.unlink()
    else:
        path.write_text(replacement, encoding="utf-8")
    inputs = tuple(p for p in (*args.junit, *args.tap) if p.exists())
    snapshot = tuple(p.read_bytes() for p in inputs)

    exit_code = _run_cli("emit", args, monkeypatch)

    if count is None:
        assert exit_code == 2
        assert f"{reason}:{path}" in capsys.readouterr().err
        assert not args.output_dir.exists()
    else:
        assert exit_code == 1
        record = json.loads((args.output_dir / FOCUSED_RECEIPT).read_bytes())
        assert record["status"] == "failed"
        assert record["skipped_required_tests"] == count
        assert record["blocking_reasons"] == [f"skipped_required_tests:{count}"]
    assert tuple(p.read_bytes() for p in inputs) == snapshot
    if replacement is None:
        assert not path.exists()


@pytest.mark.parametrize(
    ("name", "source"),
    (
        (JUNIT_SINGLE, TEST_REPORTS[JUNIT_SINGLE].replace('"0"', '"-1"')),
        (
            JUNIT_NESTED,
            TEST_REPORTS[JUNIT_NESTED].replace('"0"', '"-1"'),
        ),
    ),
)
def test_negative_junit_count_cannot_cancel_a_real_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    source: str,
) -> None:
    """Reject one negative suite count even when the report total would be zero."""
    args = _emit_with_test_reports(tmp_path)
    args.tap[0].write_text(
        TEST_REPORTS[TAP_REPORT].rstrip() + " # SKIP unavailable\n",
        encoding="utf-8",
    )
    changed = tmp_path / name
    changed.write_text(source, encoding="utf-8")
    before = _receipt_bytes(tmp_path)

    assert _run_cli("emit", args, monkeypatch) == 2
    assert f"junit_negative_skipped:{changed}" in capsys.readouterr().err.splitlines()
    assert _receipt_bytes(tmp_path) == before
    assert not args.output_dir.exists()


@pytest.mark.parametrize(
    ("change", "code", "reason"),
    (
        ("missing", 2, f"step_results_missing:{MUTATION_STEP}"),
        ("missing-group", 2, "step_results_missing:baseline,mutation"),
        ("wrong-type", 2, "step_results_invalid"),
        ("malformed-json", 2, "step_results_invalid"),
        ("wrong-root", 2, "step_results_invalid"),
        ("failed-step", 1, f"step_{MUTATION_STEP}_failure"),
        ("unlisted-job", 2, "job_not_in_smoke_inventory:unlisted-job"),
    ),
)
def test_emit_rejects_one_invalid_step_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    code: int,
    reason: str,
) -> None:
    """Corrupt one required outcome and verify invalid or failed evidence."""
    args = _emit_with_test_reports(tmp_path)
    outcomes = json.loads(args.step_results)
    if change == "missing":
        del outcomes[MUTATION_STEP]
    elif change == "missing-group":
        for step in ("baseline", MUTATION_STEP):
            del outcomes[step]
    elif change == "unlisted-job":
        args.job = "unlisted-job"
    elif change == "wrong-type":
        outcomes[MUTATION_STEP] = False
    elif change == "failed-step":
        outcomes[MUTATION_STEP] = "failure"
    args.step_results = {
        "malformed-json": "{",
        "wrong-root": "[]",
    }.get(change, json.dumps(outcomes))
    inputs = tuple(args.junit + args.tap)
    snapshot = tuple(path.read_bytes() for path in inputs)

    assert _run_cli("emit", args, monkeypatch) == code
    if code == 2:
        assert reason in capsys.readouterr().err.splitlines()
        assert not args.output_dir.exists()
    else:
        ci = json.loads((args.output_dir / FOCUSED_RECEIPT).read_bytes())
        smoke_path = args.output_dir / "smoke" / FOCUSED_RECEIPT.name
        smoke = json.loads(smoke_path.read_bytes())
        assert ci["status"] == smoke["status"] == "failed"
        assert ci["blocking_reasons"] == [reason]
        assert ci["step_results"] == outcomes
        assert smoke["checks"]["negative_path"] == "failed"
        assert smoke["checks"]["cleanup"] == "passed"
    assert tuple(path.read_bytes() for path in inputs) == snapshot


@pytest.mark.parametrize("kind", ("ci", "smoke"))
@pytest.mark.parametrize("field", ("warnings", "skipped_required_tests"))
def test_aggregate_rejects_warning_or_skipped_evidence(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    capsys: pytest.CaptureFixture[str],
    kind: str,
    field: str,
) -> None:
    """Reject one warning or skip count without rewriting the predecessor set."""
    _copy_receipts(tmp_path, focused_receipt_baseline)
    _alter(tmp_path / kind / "validate.json", field, 1)
    before = _receipt_bytes(tmp_path)
    assert GATE.aggregate(_aggregate_args(tmp_path)) == 1
    assert capsys.readouterr().err == f"{kind}:validate:warnings_or_skips\n"
    assert _receipt_bytes(tmp_path) == before


@pytest.mark.parametrize(
    ("kind", "path", "field"),
    (
        ("ci", "cleanup", "status"),
        ("smoke", "checks", "cleanup"),
    ),
)
def test_aggregate_rejects_failed_cleanup_despite_passed_top_status(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    capsys: pytest.CaptureFixture[str],
    kind: str,
    path: str,
    field: str,
) -> None:
    """Fail aggregate for nested cleanup failure beneath a PASS receipt.

    :param tmp_path: Scratch evidence directory for predecessor jobs.
    :param focused_receipt_baseline: Immutable bytes for the valid predecessor set.
    :param capsys: Captured aggregator diagnostics.
    :param kind: CI or smoke receipt branch to corrupt.
    :param path: Parent object containing the nested cleanup field.
    :param field: Nested status key changed to failed.

    :returns: None; assertions in the body validate the regression.
    """
    _copy_receipts(tmp_path, focused_receipt_baseline)
    record = json.loads((tmp_path / kind / "validate.json").read_text(encoding="utf-8"))
    record[path][field] = "failed"
    (tmp_path / kind / "validate.json").write_text(
        json.dumps(record, sort_keys=True), encoding="utf-8"
    )

    before = _receipt_bytes(tmp_path)
    assert GATE.aggregate(_aggregate_args(tmp_path)) == 1
    assert capsys.readouterr().err == f"{kind}:validate:cleanup_not_passed\n"
    assert _receipt_bytes(tmp_path) == before


def test_aggregate_rejects_wrong_runtime_identity(tmp_path: Path) -> None:
    """Reject evidence whose commit differs from aggregator identity.

    :param tmp_path: Scratch evidence directory for predecessor jobs.

    :returns: None; assertions in the body validate the regression.
    """
    _complete_predecessors(tmp_path)

    assert GATE.aggregate(_aggregate_args(tmp_path, commit="d" * 40)) == 1


@pytest.mark.parametrize(
    "fault", ("missing", "extra", "unknown-aggregator", "non-aggregator", "directory")
)
def test_aggregate_rejects_missing_or_extra_inventoried_job(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """Reject one staging or job-selection fault without touching input receipts."""
    _copy_receipts(tmp_path, focused_receipt_baseline)
    directory = tmp_path / "ci"
    args = _aggregate_args(tmp_path)
    if fault == "missing":
        path = directory / "test-install.json"
        path.unlink()
        reason = f"unreadable_evidence:{path}"
    elif fault == "extra":
        source = directory / "validate.json"
        (directory / "unexpected.json").write_bytes(source.read_bytes())
    elif fault == "directory":

        def refuse_glob(path: Path, _pattern: str) -> None:
            assert path == directory
            raise OSError("unreadable fixture directory")

        monkeypatch.setattr(Path, "glob", refuse_glob)
        reason = f"evidence_directory_unreadable:{directory}"
    else:
        args.job = "unexpected" if fault == "unknown-aggregator" else "validate"
        reason = f"aggregation_job_invalid:{args.job}"
    before = _receipt_bytes(tmp_path)
    if fault == "extra":
        assert GATE.aggregate(args) == 1
        assert capsys.readouterr().err == "ci:closed_world_inventory_mismatch\n"
    else:
        with pytest.raises(GATE.EvidenceError) as rejected:
            GATE.aggregate(args)
        assert str(rejected.value) == reason
    assert _receipt_bytes(tmp_path) == before


class FocusedReceiptChange(StrEnum):
    """A single invariant broken on an otherwise valid focused receipt."""

    MISSING_RECEIPT = "missing-receipt"
    STALE_SHA = "stale-sha"
    STALE_STANDARDS = "stale-standards"
    STALE_PIPELINE = "stale-pipeline"
    STALE_RUNNER = "stale-runner"
    STALE_ARTIFACT = "stale-artifact"
    FAILED_STATUS = "failed-status"
    MISSING_STEP = "missing-step"
    FAILED_STEP = "failed-step"
    UNSANITIZED = "unsanitized"
    MALFORMED_DOCUMENT = "malformed-document"
    NON_MAPPING_DOCUMENT = "non-mapping-document"


STALE_IDENTITY: Final = MappingProxyType(
    {
        FocusedReceiptChange.STALE_SHA: ("commit", "d" * 40),
        FocusedReceiptChange.STALE_STANDARDS: ("standards_revision", "d" * 40),
        FocusedReceiptChange.STALE_PIPELINE: ("pipeline_id", "old-pipeline"),
        FocusedReceiptChange.STALE_RUNNER: ("runner_digest", "sha256:" + "d" * 64),
        FocusedReceiptChange.STALE_ARTIFACT: ("artifact_digest", "sha256:" + "d" * 64),
    }
)


def _receipt_bytes(root: Path) -> tuple[tuple[Path, bytes], ...]:
    """Capture receipt bytes and paths for comparison without shared mutable state."""
    return tuple(
        (path.relative_to(root), path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    )


def _copy_receipts(root: Path, evidence: tuple[tuple[Path, bytes], ...]) -> None:
    """Restore a frozen receipt snapshot into a case-local directory."""
    for relative, content in evidence:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


@pytest.fixture(scope="module")
def focused_receipt_baseline(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[tuple[Path, bytes], ...]:
    """Freeze a complete predecessor set once for all rejection cases."""
    root = tmp_path_factory.mktemp("focused-receipt-baseline")
    _complete_predecessors(root)
    assert GATE.aggregate(_aggregate_args(root)) == 0
    return _receipt_bytes(root)


@pytest.mark.parametrize("replace_fails", (False, True), ids=("replace", "move-fails"))
def test_emit_preserves_or_atomically_replaces_prior_receipts(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    monkeypatch: pytest.MonkeyPatch,
    replace_fails: bool,
) -> None:
    """Stage a complete new receipt while retaining the prior file on a move error."""
    _copy_receipts(tmp_path, focused_receipt_baseline)
    job = FOCUSED_RECEIPT.stem
    args = _emit_args(job, _success_steps(job), tmp_path)
    args.pipeline_id = "replacement-pipeline"
    receipt = tmp_path / FOCUSED_RECEIPT
    smoke = tmp_path / "smoke" / FOCUSED_RECEIPT.name
    originals = _receipt_bytes(tmp_path)

    def refuse_move(staged: Path, destination: Path) -> Path:
        assert destination == receipt
        assert staged == receipt.with_suffix(".json.tmp")
        assert json.loads(staged.read_bytes())["pipeline_id"] == args.pipeline_id
        raise OSError("fixture atomic replace failed")

    if replace_fails:
        monkeypatch.setattr(Path, "replace", refuse_move)
        with pytest.raises(OSError, match="fixture atomic replace failed"):
            GATE.emit(args)
        assert all(
            (tmp_path / path).read_bytes() == content for path, content in originals
        )
        return

    assert GATE.emit(args) == 0
    replaced = dict(_receipt_bytes(tmp_path))
    assert replaced.keys() == dict(originals).keys()
    for path, before in originals:
        after = replaced[path]
        if tmp_path / path in (receipt, smoke):
            expected = {**json.loads(before), "pipeline_id": args.pipeline_id}
            expected_bytes = json.dumps(expected, indent=2, sort_keys=True) + "\n"
            assert after == expected_bytes.encode()
        else:
            assert after == before


@pytest.mark.parametrize(
    ("source", "location", "replacement", "reason"),
    (
        ("inventory", ("schemaVersion",), "2.0", "smoke_inventory_invalid"),
        ("inventory", ("jobs",), {}, "smoke_inventory_invalid"),
        ("inventory", ("jobs", 0), None, "smoke_inventory_job_invalid"),
        (
            "inventory",
            ("jobs", 0, "notes"),
            date(2026, 10, 13),
            "smoke_inventory_job_invalid",
        ),
        ("inventory", ("jobs", 0, "job"), 7, "smoke_inventory_job_invalid"),
        (
            "inventory",
            ("jobs", 0, "job"),
            "required-result",
            "smoke_inventory_duplicate:required-result",
        ),
        (
            "inventory",
            ("jobs", 0, "aggregationJob"),
            True,
            "smoke_inventory_aggregation_job_invalid",
        ),
        (
            "inventory",
            ("jobs", 0, "requiredSteps"),
            "tools",
            "required_steps_invalid:validate",
        ),
        (
            "inventory",
            ("jobs", 0, "requiredSteps", 0),
            None,
            "required_steps_invalid:validate",
        ),
        (
            "inventory",
            ("jobs", 0, "smokeChecks"),
            [],
            "smoke_checks_invalid:validate",
        ),
        (
            "inventory",
            ("jobs", 0, "smokeChecks", "cleanup"),
            False,
            "smoke_checks_invalid:validate",
        ),
        (
            "inventory",
            ("jobs", 0, "smokeChecks", "cleanup"),
            DELETE_FIELD,
            "smoke_schema_invalid:$.checks",
        ),
        ("workflow", ("jobs",), [], "workflow_jobs_invalid"),
        ("workflow", ("jobs", "validate"), 7, "workflow_jobs_invalid"),
        ("workflow", ("jobs", "validate"), None, "workflow_inventory_mismatch"),
        ("binding", (), [], "evidence_not_mapping:{path}"),
        ("binding", ("spec",), [], "standards_revision_invalid"),
        ("binding", ("spec", "source"), [], "standards_revision_invalid"),
        (
            "binding",
            ("spec", "source", "revision"),
            False,
            "standards_revision_invalid",
        ),
        (
            "binding",
            ("spec", "source", "revision"),
            "d" * 39,
            "standards_revision_invalid",
        ),
        (
            "binding",
            ("spec", "source", "revision"),
            "d" * 41,
            "standards_revision_invalid",
        ),
    ),
)
def test_required_result_cli_rejects_one_invalid_contract_field(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    location: tuple[str | int, ...],
    replacement: object,
    reason: str,
) -> None:
    """Reject a malformed job, workflow, or binding without modifying evidence."""
    _copy_receipts(tmp_path, focused_receipt_baseline)
    if location[-1:] == ("requiredSteps",) or "smokeChecks" in location:
        mode = "emit"
        args = _emit_args("validate", _success_steps("validate"), tmp_path)
    else:
        mode = "aggregate"
        args = _aggregate_args(tmp_path)
    original = getattr(args, source)
    baseline = original.read_bytes()
    modified = yaml.safe_load(baseline)
    if location:
        cursor = modified
        for key in location[:-1]:
            cursor = cursor[key]
        key = location[-1]
        if source == "workflow" and len(location) == 2:
            record = cursor.pop(key)
            if replacement is not None:
                cursor[replacement] = record
        elif replacement is DELETE_FIELD:
            del cursor[key]
        else:
            cursor[key] = replacement
    else:
        modified = replacement
    changed = tmp_path / original.name
    changed.write_text(yaml.safe_dump(modified, sort_keys=False), encoding="utf-8")
    setattr(args, source, changed)
    before = _receipt_bytes(tmp_path)

    assert _run_cli(mode, args, monkeypatch) == 2
    assert reason.format(path=changed) in capsys.readouterr().err.splitlines()
    assert original.read_bytes() == baseline
    assert _receipt_bytes(tmp_path) == before


@pytest.mark.parametrize(
    ("mode", "missing"),
    (
        ("emit", "inventory"),
        ("emit", "binding"),
        ("emit", "commit"),
        ("emit", "pipeline_id"),
        ("emit", "runner_digest"),
        ("emit", "job"),
        ("emit", "step_results"),
        ("emit", "output_dir"),
        ("aggregate", "job"),
        ("aggregate", "workflow"),
        ("aggregate", "input_dir"),
    ),
)
def test_cli_rejects_one_missing_required_argument_before_using_evidence(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    missing: str,
) -> None:
    """Require explicit inputs before processing or writing any evidence."""
    if mode == "emit":
        baseline = _emit_with_test_reports(tmp_path)
    else:
        _copy_receipts(tmp_path, focused_receipt_baseline)
        baseline = _aggregate_args(tmp_path)
    args = argparse.Namespace(**vars(baseline))
    delattr(args, missing)
    before = _receipt_bytes(tmp_path)

    with pytest.raises(SystemExit) as rejected:
        _run_cli(mode, args, monkeypatch)

    assert rejected.value.code == 2
    assert "--" + missing.replace("_", "-") in capsys.readouterr().err
    assert _receipt_bytes(tmp_path) == before


@pytest.mark.parametrize(
    ("argv", "exit_code", "expected"),
    (
        ((), 2, ("required", "mode")),
        (
            ("--help",),
            0,
            ("emit --job validate", "aggregate --input-dir reports"),
        ),
        (
            ("emit", "--help"),
            0,
            ("--junit", "--tap", "--output-dir", "without writing evidence"),
        ),
        (
            ("aggregate", "--help"),
            0,
            ("--workflow", "--input-dir", "--runner-digest"),
        ),
    ),
)
def test_cli_discloses_modes_and_evidence_inputs_in_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    exit_code: int,
    expected: tuple[str, ...],
) -> None:
    """Keep help available before opening the requested evidence or configuration."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["ci_required_result.py", *argv])

    with pytest.raises(SystemExit) as stopped:
        GATE.main()

    assert stopped.value.code == exit_code
    stdout, stderr = capsys.readouterr()
    observed, other = (stdout, stderr) if exit_code == 0 else (stderr, stdout)
    help_text = " ".join(observed.split())
    assert all(fragment in help_text for fragment in expected)
    if argv == ("--help",):
        assert (
            "Emit or aggregate required CI and smoke evidence." in observed.splitlines()
        )
        assert help_text.endswith(
            "Examples: emit one job with 'emit --job validate ...'; validate "
            "the closed world with 'aggregate --input-dir reports ...'."
        )
    if argv == ("emit", "--help"):
        assert (
            "--dry-run validate inputs without writing evidence or publishing state"
            in help_text
        )
    assert other == ""
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("change", FocusedReceiptChange)
def test_aggregate_rejects_invalid_focused_receipt_without_rewriting_inputs(
    tmp_path: Path,
    focused_receipt_baseline: tuple[tuple[Path, bytes], ...],
    change: FocusedReceiptChange,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reject one bad focused invariant while preserving all input evidence."""
    _copy_receipts(tmp_path, focused_receipt_baseline)
    receipt = tmp_path / FOCUSED_RECEIPT
    assert receipt.is_file(), "the focused job must emit a CI receipt"

    if change is FocusedReceiptChange.MISSING_RECEIPT:
        receipt.unlink()
        code, reason = 2, "unreadable_evidence"
    elif change in STALE_IDENTITY:
        _alter(receipt, *STALE_IDENTITY[change])
        code, reason = 1, "identity_mismatch"
    elif change is FocusedReceiptChange.FAILED_STATUS:
        _alter(receipt, "status", "failed")
        code, reason = 1, "not_passed"
    elif change is FocusedReceiptChange.UNSANITIZED:
        _alter(receipt, "evidence_sanitized", False)
        code, reason = 2, "ci_schema_invalid:$.evidence_sanitized"
    elif change is FocusedReceiptChange.MALFORMED_DOCUMENT:
        receipt.write_text(receipt.read_text(encoding="utf-8") + "{", encoding="utf-8")
        code, reason = 2, "unreadable_evidence"
    elif change is FocusedReceiptChange.NON_MAPPING_DOCUMENT:
        receipt.write_text("[]", encoding="utf-8")
        code, reason = 2, "evidence_not_mapping"
    else:
        steps = json.loads(receipt.read_bytes())["step_results"]
        if change is FocusedReceiptChange.MISSING_STEP:
            del steps[MUTATION_STEP]
        else:
            steps[MUTATION_STEP] = "failure"
        _alter(receipt, "step_results", steps)
        code, reason = 1, "required_steps_not_passed"

    before = _receipt_bytes(tmp_path)
    args = _aggregate_args(tmp_path)
    args.log_format = "json"
    assert _run_cli("aggregate", args, monkeypatch) == code
    diagnostics = capsys.readouterr().err.splitlines()
    assert any(reason in line for line in diagnostics if not line.startswith("{"))
    terminal = json.loads(diagnostics[-1])
    assert terminal["operation"] == "aggregate"
    assert terminal["component"] == "ci_required_result"
    assert terminal["event"] == "finish"
    assert terminal["result"] == "BLOCKED"
    assert terminal["error_class"] == (
        "evidence_invalid" if code == 2 else "required_result_failed"
    )
    assert _receipt_bytes(tmp_path) == before
