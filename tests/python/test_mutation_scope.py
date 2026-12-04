"""Exercise changed-path selection and focused mutation preflight.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tomllib
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Final

import pytest
from conftest import REPO_ROOT, git, load_module

AGENT_DIR: Final = "ci-skills/lib/python/core/gitlab/cluster_agent"
AUTHORITY: Final = f"{AGENT_DIR}/authority.py"
ACCESS: Final = f"{AGENT_DIR}/ci_access.py"
TARGETS: Final = (AUTHORITY, ACCESS)
AUTHORITY_TEST: Final = "tests/python/test_gitlab_agent_authority.py"
ACCESS_TEST: Final = "tests/python/test_gitlab_agent_ci_access.py"
SHARED_TEST: Final = "tests/python/conftest.py"
CONFIG: Final = "pyproject.toml"
WORKFLOW: Final = ".github/workflows/validate.yml"
PIPELINE_TEST: Final = "tests/python/test_gitlab_pipeline.py"
PIPELINES: Final = "ci-skills/lib/python/core/gitlab/gitlab_pipelines.py"
SCOPE_SOURCE: Final = "tools/skillkit/mutation_scope.py"
REQUIRED_RESULT: Final = "tools/ci_required_result.py"
REQUIRED_RESULT_TEST: Final = "tests/python/test_ci_required_result.py"
RELOCATED_TEST: Final = "docs/authority-example.md"
DESELECT: Final = "--deselect"
DESELECTED_TEST: Final = "tests/python/test_exact_bytes.py"
PACKED_DESELECT: Final = "--deselect=tests/python/test_provenance.py"
BROAD_SELECTION: Final = ("tests/python/", PACKED_DESELECT, DESELECT, DESELECTED_TEST)
FIXTURE_VERSION: Final = "3.fixture"
FIXTURE_SOURCE: Final = "def observe():\n    return True\n"
RESULT_MODULE: Final = (
    AUTHORITY.removeprefix("ci-skills/").removesuffix(".py").replace("/", ".")
)
ACCESS_RESULT_MODULE: Final = (
    ACCESS.removeprefix("ci-skills/").removesuffix(".py").replace("/", ".")
)
KILLED_RESULTS: Final = (
    f"    {RESULT_MODULE}.x_read__mutmut_1: killed\n",
    f"    {RESULT_MODULE}.x_read__mutmut_2: killed\n",
    f"    {ACCESS_RESULT_MODULE}.x_fetch__mutmut_1: killed\n",
)
RESULT_COUNTS: Final = MappingProxyType({AUTHORITY: 2, ACCESS: 1})
FIXTURE_VARIANTS: Final = ("x_observe__mutmut_2", "x_observe__mutmut_1")
UNOWNED_TEST: Final = "tests/python/test_without_owner.py"
NEW_TOOL: Final = "tools/skillkit/fixture_helper.py"
PACKAGE_INIT: Final = f"{AGENT_DIR}/__init__.py"
IMPORT_BINDINGS: Final = (("ci-skills/lib", "lib"), ("tools/skillkit", "skillkit"))
FIXTURE_PROFILE: Final = f"""[tool.ci-skills.focused-mutation]
targets = {json.dumps(TARGETS)}
shared_paths = []

[tool.ci-skills.focused-mutation.test_owners]
{json.dumps(AUTHORITY_TEST)} = {json.dumps((AUTHORITY,))}

[tool.pytest.ini_options]
addopts = "-ra"

[tool.mutmut]
source_paths = ["ci-skills/lib/python/"]
pytest_add_cli_args_test_selection = [
    {", ".join(json.dumps(argument) for argument in BROAD_SELECTION)},
]

[tool.fixture]
marker = "[tool.mutmut]"
"""
POLICY: Final = MappingProxyType(
    {
        "test_owners": MappingProxyType(
            {
                AUTHORITY_TEST: (AUTHORITY,),
                ACCESS_TEST: TARGETS,
                UNOWNED_TEST: (ACCESS,),
            }
        ),
        "shared_paths": (SHARED_TEST, CONFIG, WORKFLOW),
    }
)


def _result_digest(*names: str) -> str:
    """Calculate the independent expected fingerprint of a fixed name set."""
    ordered = "".join(f"{name}\n" for name in sorted(names))
    return hashlib.sha256(ordered.encode()).hexdigest()


def _resolver() -> ModuleType:
    """Load the focused mutation resolver by its repository path."""
    return load_module(
        "skillkit.mutation_scope", REPO_ROOT / "tools/skillkit/mutation_scope.py"
    )


@pytest.mark.parametrize(
    ("changed", "expected"),
    (
        pytest.param((AUTHORITY,), (AUTHORITY,), id="source-owner"),
        pytest.param((AUTHORITY_TEST,), (AUTHORITY,), id="test-owner"),
        pytest.param((ACCESS_TEST,), TARGETS, id="multi-owner-test"),
        pytest.param((ACCESS, AUTHORITY, ACCESS), TARGETS, id="ordered-unique-owners"),
        pytest.param((SHARED_TEST,), TARGETS, id="shared-test"),
        pytest.param((CONFIG,), TARGETS, id="mutation-config"),
        pytest.param((WORKFLOW,), TARGETS, id="workflow"),
        pytest.param(("README.md",), (), id="unrelated-docs"),
        pytest.param(("tests/python/notes.md",), (), id="test-directory-docs"),
        pytest.param(("docs/example.py",), (), id="python-outside-test-directory"),
    ),
)
def test_scope_selects_sorted_targets_or_explains_inapplicability(
    changed: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    """Resolve ownership from changed paths and produce serializable evidence."""
    evidence = _resolver().resolve_scope(POLICY, changed, TARGETS)

    assert evidence["selected_targets"] == list(expected)
    assert evidence["applicable"] is bool(expected)
    if any(path in POLICY["shared_paths"] for path in changed):
        reason = "shared_input_changed"
    else:
        reason = "owned_input_changed" if expected else "no_owned_input_changed"
    assert evidence["reason"] == reason
    assert json.loads(json.dumps(evidence)) == evidence


@pytest.mark.parametrize(
    ("field", "replacement", "reason"),
    (
        ("test_owners", (), "invalid_mutation_ownership"),
        ("shared_paths", CONFIG, "invalid_mutation_ownership"),
        (
            "test_owners",
            MappingProxyType({ACCESS_TEST: TARGETS}),
            f"missing_test_owner:{AUTHORITY_TEST},{UNOWNED_TEST}",
        ),
    ),
    ids=("owner-map", "shared-list", "unowned-test"),
)
def test_scope_rejects_one_invalid_ownership_invariant(
    field: str, replacement: object, reason: str
) -> None:
    """Reject an independently invalid input without altering its declarations."""
    resolver = _resolver()
    policy = {**POLICY, field: replacement}
    snapshot = dict(policy)
    changed = (UNOWNED_TEST, AUTHORITY_TEST, CONFIG)

    with pytest.raises(resolver.ScopeError, match=f"^{re.escape(reason)}$"):
        resolver.resolve_scope(policy, changed, TARGETS)

    assert policy == snapshot
    assert resolver.resolve_scope(POLICY, changed, TARGETS)["selected_targets"] == list(
        TARGETS
    )


@pytest.mark.parametrize(
    ("changed", "expected"),
    (
        (PIPELINE_TEST, PIPELINES),
        (SCOPE_SOURCE, SCOPE_SOURCE),
        (REQUIRED_RESULT, REQUIRED_RESULT),
        (REQUIRED_RESULT_TEST, REQUIRED_RESULT),
    ),
)
def test_real_scope_includes_test_only_and_reusable_tool_owners(
    tmp_path: Path, changed: str, expected: str
) -> None:
    """Verify the actual policy resolves beyond the original Agent targets."""
    changes = tmp_path / "changes.json"
    changes.write_text(json.dumps({"changed": [changed]}), encoding="utf-8")
    _config, _changed, evidence = _resolver()._load_scope(changes)
    assert expected in evidence["selected_targets"]
    if changed != SCOPE_SOURCE:
        assert evidence["selected_targets"] == [expected]


@pytest.mark.parametrize("old", (AUTHORITY, f"{AGENT_DIR}/removed.py"))
@pytest.mark.parametrize("renamed", (False, True), ids=("deleted", "renamed"))
def test_absent_source_stays_in_change_evidence_but_not_mutation_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, renamed: bool
) -> None:
    """Keep the old path for classification and run only the surviving module."""
    changed = [old]
    expected = []
    if renamed:
        new = f"{AGENT_DIR}/renamed.py"
        destination = tmp_path / new
        destination.parent.mkdir(parents=True)
        destination.write_text("def example():\n    return 1\n", encoding="utf-8")
        changed.append(new)
        expected.append(new)
    # Mutmut replaces source_paths in its own profile. This is the candidate
    # policy for the fixture rather than the profile executing the test.
    (tmp_path / CONFIG).write_text(
        f"""\
[tool.mutmut]
source_paths = [{json.dumps(AGENT_DIR)}]

[tool.ci-skills.focused-mutation]
targets = [{json.dumps(AUTHORITY)}]
shared_paths = []

[tool.ci-skills.focused-mutation.test_owners]
""",
        encoding="utf-8",
    )
    changes = tmp_path / "changes.json"
    changes.write_text(json.dumps({"changed": changed}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    _config, observed, selection = _resolver()._load_scope(changes)

    assert observed == changed
    assert selection["selected_targets"] == expected
    assert selection["applicable"] is renamed


@pytest.mark.parametrize("existing_roots", (False, True))
def test_scratch_copies_preserve_installed_and_import_paths(
    tmp_path: Path, existing_roots: bool
) -> None:
    """Prove Mutmut can scan packages and consumers see instrumented bytes."""
    (tmp_path / "lib/bash").mkdir(parents=True)
    sandbox = tmp_path / "mutants"
    if existing_roots:
        (sandbox / "src").mkdir(parents=True)
        (tmp_path / "src").mkdir()
    for source, _alias in IMPORT_BINDINGS:
        root = tmp_path / source
        (root / "__pycache__").mkdir(parents=True)
        (root / "evidence.py").write_bytes(b"original")
        (root / "alias.py").symlink_to("evidence.py")
        (root / "stale.pyc").touch()
        if existing_roots:
            (sandbox / source).mkdir(parents=True)
    resolver = _resolver()
    resolver._bind_import_roots(tmp_path)

    for source, alias in IMPORT_BINDINGS:
        staged = Path("src", alias)
        source_copy = tmp_path / staged
        assert not source_copy.is_symlink()
        assert (source_copy / "evidence.py").read_bytes() == b"original"
        assert (source_copy / "alias.py").readlink() == Path("evidence.py")
        assert not (source_copy / "__pycache__").exists()
        assert not (source_copy / "stale.pyc").exists()
        assert (sandbox / staged).readlink() == Path("..", source)
        instrumented = sandbox / staged / "evidence.py"
        instrumented.write_bytes(b"instrumented")
        installed = sandbox / source / instrumented.name
        assert installed.read_bytes() == b"instrumented"
        assert instrumented.resolve() == installed
    assert (tmp_path / "lib/bash").is_dir()


def test_mutation_paths_keep_one_import_root_and_external_tools() -> None:
    """Derive installed module names from one Mutmut source root."""
    external = "tools/qualify_agent_cleanup.py"
    roots, selected = _resolver()._mutation_paths((AUTHORITY, SCOPE_SOURCE, external))

    assert roots == [Path("src"), Path(external)]
    assert selected == [
        Path("src/lib/python/core/gitlab/cluster_agent/authority.py"),
        Path("src/skillkit/mutation_scope.py"),
        Path(external),
    ]
    expected = [Path(REQUIRED_RESULT), Path(external)]
    assert _resolver()._mutation_paths((REQUIRED_RESULT, external)) == (
        expected,
        expected,
    )


def test_focused_selection_preserves_only_sandbox_deselections() -> None:
    """Keep owner tests narrow while retaining Mutmut-only exclusions."""
    tests = [AUTHORITY_TEST]
    broad = list(BROAD_SELECTION)

    assert _resolver()._focused_test_selection(tests, broad) == [
        AUTHORITY_TEST,
        PACKED_DESELECT,
        DESELECT,
        DESELECTED_TEST,
    ]
    assert tests == [AUTHORITY_TEST]
    assert broad == list(BROAD_SELECTION)


def test_focused_selection_rejects_dangling_deselect_without_editing_inputs() -> None:
    """Reject a standalone deselect whose value is missing."""
    resolver = _resolver()
    tests = (AUTHORITY_TEST,)
    broad = BROAD_SELECTION[:-1]

    with pytest.raises(resolver.ScopeError, match="^invalid_mutmut_deselect$"):
        resolver._focused_test_selection(tests, broad)

    assert tests == (AUTHORITY_TEST,)
    assert broad == ("tests/python/", PACKED_DESELECT, DESELECT)


@pytest.mark.parametrize(
    ("changed", "target", "tests", "missing"),
    (
        pytest.param(
            AUTHORITY_TEST, AUTHORITY, (AUTHORITY_TEST,), None, id="owned-test"
        ),
        pytest.param(
            AUTHORITY_TEST, AUTHORITY, BROAD_SELECTION, None, id="deleted-owner"
        ),
        pytest.param(ACCESS, ACCESS, BROAD_SELECTION, None, id="broad-fallback"),
        pytest.param(NEW_TOOL, NEW_TOOL, BROAD_SELECTION, None, id="reusable-tool"),
        pytest.param("README.md", None, (), None, id="not-applicable"),
        pytest.param(PACKAGE_INIT, None, (), None, id="package-initializer"),
        pytest.param(AUTHORITY_TEST, AUTHORITY, (), "source", id="missing-source"),
        pytest.param(AUTHORITY_TEST, AUTHORITY, (), "profile", id="invalid-profile"),
        pytest.param(AUTHORITY_TEST, AUTHORITY, (), "roots", id="missing-roots"),
        pytest.param(AUTHORITY_TEST, AUTHORITY, (), "tests", id="missing-selection"),
        pytest.param(AUTHORITY_TEST, AUTHORITY, (), "configured", id="already-scoped"),
    ),
)
def test_prepare_cli_discovers_targets_and_configures_only_the_scratch_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    changed: str,
    target: str | None,
    tests: tuple[str, ...],
    missing: str | None,
) -> None:
    """Prepare a focused checkout without changing the source configuration."""
    from mutmut.mutation import file_mutation

    resolver = _resolver()
    monkeypatch.chdir(tmp_path)
    original = tmp_path / CONFIG
    original_text = FIXTURE_PROFILE
    if missing == "configured":
        original_text = FIXTURE_PROFILE.replace(
            "[tool.mutmut]\n", "[tool.mutmut]\nonly_mutate = []\n"
        )
    original.write_text(original_text, encoding="utf-8")
    workspace = tmp_path / "candidate"
    # Scope checks source availability before preparing the scratch copy.
    for root in (tmp_path, workspace):
        for path in (*TARGETS, NEW_TOOL, PACKAGE_INIT):
            source = root / path
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(FIXTURE_SOURCE, encoding="utf-8")
    if tests == (AUTHORITY_TEST,):
        owner_test = workspace / AUTHORITY_TEST
        owner_test.parent.mkdir(parents=True)
        owner_test.touch()
    profile = workspace / CONFIG
    profile.write_bytes(original.read_bytes())
    if missing == "source":
        (workspace / AUTHORITY).unlink()
    elif missing is not None and missing != "configured":
        scratch = {
            "profile": FIXTURE_PROFILE.replace("[tool.mutmut]", "[tool.other]", 1),
            "roots": FIXTURE_PROFILE.replace(
                'source_paths = ["ci-skills/lib/python/"]\n', ""
            ),
            "tests": FIXTURE_PROFILE.split("pytest_add_cli_args_test_selection", 1)[0],
        }[missing]
        profile.write_text(scratch, encoding="utf-8")
    changes = tmp_path / "changes.json"
    changes.write_text(json.dumps({"changed": [changed]}), encoding="utf-8")
    profile_before = profile.read_bytes()
    changes_before = changes.read_bytes()
    discovery: list[tuple[str, str]] = []

    def generate(name: str, source: str) -> SimpleNamespace:
        discovery.append((name, source))
        return SimpleNamespace(mutant_names=FIXTURE_VARIANTS)

    def version(distribution: str) -> str:
        assert distribution == "mutmut"
        return FIXTURE_VERSION

    monkeypatch.setattr(file_mutation, "mutate_file_contents", generate)
    monkeypatch.setattr(resolver, "version", version)

    status = resolver.main(
        ["prepare", "--changes", str(changes), "--workspace", str(workspace)]
    )
    streams = capsys.readouterr()
    assert changes.read_bytes() == changes_before
    assert original.read_text(encoding="utf-8") == original_text
    if missing is not None:
        reason = (
            f"zero_mutants:{AUTHORITY}"
            if missing == "source"
            else "cannot_configure_mutmut_scope"
        )
        assert status == 1
        assert streams.out == ""
        assert streams.err == f"Focused mutation blocked: {reason}\n"
        assert profile.read_bytes() == profile_before
        if missing == "source":
            assert discovery == []
            assert not (workspace / "src").exists()
        return

    assert status == 0
    assert streams.err == ""
    result = json.loads(streams.out)
    assert streams.out == json.dumps(result, sort_keys=True) + "\n"
    assert result["changed"] == [changed]
    assert result["mutmut_version"] == FIXTURE_VERSION
    assert isinstance(result["reason"], str) and result["reason"].strip()
    if target is None:
        assert result["applicable"] is False
        assert result["selected_targets"] == []
        assert "discovery" not in result
        assert "name_digests" not in result
        assert "baseline_tests" not in result
        assert discovery == []
        assert profile.read_bytes() == original.read_bytes()
        return

    assert result["applicable"] is True
    assert result["selected_targets"] == [target]
    assert result["discovery"] == {target: 2}
    module = target.removeprefix("ci-skills/").removeprefix("tools/")
    module = module.removesuffix(".py").replace("/", ".")
    assert result["name_digests"] == {
        target: _result_digest(*(f"{module}.{name}" for name in FIXTURE_VARIANTS))
    }
    assert result["baseline_tests"] == list(tests)
    assert discovery == [(target, FIXTURE_SOURCE)]
    prepared = tomllib.loads(profile.read_text(encoding="utf-8"))["tool"]
    assert prepared["ci-skills"] == tomllib.loads(FIXTURE_PROFILE)["tool"]["ci-skills"]
    assert prepared["pytest"] == {"ini_options": {"addopts": "-ra"}}
    assert prepared["fixture"] == {"marker": "[tool.mutmut]"}
    focused = prepared["mutmut"]
    assert focused["source_paths"] == ["src"]
    path = target.removeprefix("ci-skills/").removeprefix("tools/")
    assert focused["only_mutate"] == [f"src/{path}"]
    expected = (*tests, *BROAD_SELECTION[1:]) if tests == (AUTHORITY_TEST,) else tests
    assert focused["pytest_add_cli_args_test_selection"] == list(expected)


@pytest.mark.parametrize("operation", ("delete", "rename"))
def test_old_test_path_keeps_owner_after_delete_or_rename(
    tmp_path: Path, operation: str
) -> None:
    """Retain the owner of a changed test whose old path is absent at HEAD."""
    git(tmp_path, "init", "-q", ".")
    git(tmp_path, "config", "user.email", "unit@example.test")
    git(tmp_path, "config", "user.name", "unit")
    original = tmp_path / AUTHORITY_TEST
    original.parent.mkdir(parents=True)
    original.write_text("# owned test fixture\n", encoding="utf-8")
    git(tmp_path, "add", AUTHORITY_TEST)
    git(tmp_path, "commit", "-qm", "baseline")
    base = git(tmp_path, "rev-parse", "HEAD")
    if operation == "rename":
        (tmp_path / RELOCATED_TEST).parent.mkdir()
        git(tmp_path, "mv", AUTHORITY_TEST, RELOCATED_TEST)
    else:
        git(tmp_path, "rm", "-q", AUTHORITY_TEST)
    git(tmp_path, "commit", "-qm", operation)

    classify = load_module(
        "mutation_test_changed_paths", REPO_ROOT / "tools/classify_changed_paths.py"
    )
    changed = classify.classify(tmp_path, base, "HEAD")["changed"]
    evidence = _resolver().resolve_scope(POLICY, changed, TARGETS)

    assert AUTHORITY_TEST in changed
    assert evidence["selected_targets"] == [AUTHORITY]
    assert git(tmp_path, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    "invalid_count",
    (0, -1, True, 1.5, None),
    ids=("zero", "negative", "boolean", "non-integer", "missing"),
)
def test_discovery_rejects_one_empty_target_before_mutation(
    invalid_count: float | None,
) -> None:
    """Reject an empty owner despite valid discovery for another owner."""
    resolver = _resolver()
    baseline = MappingProxyType({AUTHORITY: 1, ACCESS: 3})
    counts: dict[str, int | float] = dict(baseline)
    if invalid_count is None:
        del counts[AUTHORITY]
    else:
        counts[AUTHORITY] = invalid_count
    before = dict(counts)
    invocations: list[list[str]] = []

    expected = list(reversed(TARGETS))
    declared = expected.copy()
    assert resolver.validate_discovery(declared, baseline) == expected
    assert declared == expected
    reason = re.escape(f"zero_mutants:{AUTHORITY}")
    with pytest.raises(resolver.ScopeError, match=reason):
        invocations.append(resolver.validate_discovery(list(TARGETS), counts))

    assert invocations == []
    assert counts == before
    assert dict(baseline) == {AUTHORITY: 1, ACCESS: 3}


@pytest.mark.parametrize(
    ("status", "passed"),
    (
        ("killed", True),
        ("survived", False),
        ("no tests", False),
        ("timeout", False),
        ("suspicious", False),
        ("not checked", False),
        ("survived: killed", False),
    ),
)
def test_result_requires_every_selected_mutant_to_be_killed(
    status: str, passed: bool
) -> None:
    """Verify result status as well as per-target coverage."""
    name = f"{RESULT_MODULE}.x_read__mutmut_1"
    results = f"    {name}: {status}\n"
    evidence = _resolver().verify_results(
        {AUTHORITY: 1}, {AUTHORITY: _result_digest(name)}, results
    )

    assert evidence["passed"] is passed
    assert evidence["mutants_by_target"] == {AUTHORITY: 1}
    assert evidence["statuses"] == {status: 1}


def _verify_inputs(root: Path, results: str) -> tuple[Path, Path]:
    """Write the scope and results consumed by the real verify command."""
    scope = root / "scope.json"
    output = root / "mutants.txt"
    first, second, third = (line.strip().partition(": ")[0] for line in KILLED_RESULTS)
    scope.write_text(
        json.dumps(
            {
                "discovery": dict(RESULT_COUNTS),
                "name_digests": {
                    AUTHORITY: _result_digest(first, second),
                    ACCESS: _result_digest(third),
                },
            }
        ),
        encoding="utf-8",
    )
    output.write_text(results, encoding="utf-8")
    return scope, output


@pytest.mark.parametrize(
    ("command", "missing"),
    (
        ("prepare", "--changes"),
        ("prepare", "--workspace"),
        ("verify", "--scope"),
        ("verify", "--results"),
    ),
)
def test_mutation_cli_rejects_one_missing_required_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str, missing: str
) -> None:
    """Check argument rejection before reading or preparing any evidence."""
    scope, results = _verify_inputs(tmp_path, "".join(KILLED_RESULTS))
    changes = tmp_path / "changes.json"
    changes.write_text('{"changed": ["README.md"]}', encoding="utf-8")
    # Unrelated preparation needs only the exact configuration, not a scratch copy.
    options = {
        "prepare": (("--changes", changes), ("--workspace", tmp_path / "candidate")),
        "verify": (("--scope", scope), ("--results", results)),
    }
    argv = [command]
    for option, value in options[command]:
        if option != missing:
            argv.extend((option, str(value)))
    inputs = (scope, results, changes)
    snapshot = tuple(path.read_bytes() for path in inputs)

    with pytest.raises(SystemExit) as rejected:
        _resolver().main(argv)

    assert rejected.value.code == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    assert missing in streams.err
    assert tuple(path.read_bytes() for path in inputs) == snapshot
    assert not (tmp_path / "candidate").exists()


@pytest.mark.parametrize(
    ("argv", "exit_code", "expected"),
    (
        ((), 2, ("required", "command")),
        (
            ("--help",),
            0,
            ("resolve scope and prepare Mutmut", "check every selected mutant result"),
        ),
        (("prepare", "--help"), 0, ("--changes", "--workspace")),
        (("verify", "--help"), 0, ("--scope", "--results")),
    ),
)
def test_mutation_cli_explains_prepare_and_verify_without_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    exit_code: int,
    expected: tuple[str, ...],
) -> None:
    """Discover the CLI modes without opening config, scope, or artifacts."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [SCOPE_SOURCE, *argv])

    with pytest.raises(SystemExit) as stopped:
        _resolver().main()

    assert stopped.value.code == exit_code
    stdout, stderr = capsys.readouterr()
    observed, other = (stdout, stderr) if exit_code == 0 else (stderr, stdout)
    help_text = " ".join(observed.split())
    assert all(fragment in help_text for fragment in expected)
    if argv == ("--help",):
        assert "Select changed mutation targets and verify focused Mutmut results." in (
            observed.splitlines()
        )
        assert "prepare resolve scope and prepare Mutmut" in (
            " ".join(line.split()) for line in observed.splitlines()
        )
        assert "verify check every selected mutant result" in (
            " ".join(line.split()) for line in observed.splitlines()
        )
    assert other == ""
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize(("status", "exit_code"), (("killed", 0), ("survived", 1)))
def test_verify_cli_reports_complete_results_and_exit_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], status: str, exit_code: int
) -> None:
    """Expose the actual verdict and observed counts for complete evidence."""
    first, second, third = KILLED_RESULTS
    results = third + second.replace("killed", status) + first
    scope, output = _verify_inputs(tmp_path, results)

    assert (
        _resolver().main(["verify", "--scope", str(scope), "--results", str(output)])
        == exit_code
    )
    output_text = capsys.readouterr().out
    report = json.loads(output_text)
    assert output_text == json.dumps(report, sort_keys=True) + "\n"
    assert report == {
        "passed": exit_code == 0,
        "mutants_by_target": RESULT_COUNTS,
        "statuses": {"killed": 3} if exit_code == 0 else {"killed": 2, "survived": 1},
    }


@pytest.mark.parametrize(
    ("field", "replacement", "reason"),
    (
        pytest.param(
            "line", KILLED_RESULTS[0], "invalid_mutation_result", id="duplicate"
        ),
        pytest.param("line", "", "incomplete_mutation_results", id="missing-line"),
        pytest.param(
            "line",
            KILLED_RESULTS[1].replace(": ", ":"),
            "invalid_mutation_result",
            id="malformed-separator",
        ),
        pytest.param(
            "line",
            KILLED_RESULTS[1].replace(RESULT_MODULE, "unselected.module"),
            "invalid_mutation_result",
            id="foreign-owner",
        ),
        pytest.param(
            "line",
            KILLED_RESULTS[1].replace(RESULT_MODULE, ACCESS_RESULT_MODULE),
            "incomplete_mutation_results",
            id="wrong-per-target-totals",
        ),
        pytest.param(
            "line",
            KILLED_RESULTS[1].replace("x_read__mutmut_2", "x_read__mutmut_99"),
            "mutation_result_names_mismatch",
            id="same-count-foreign-name",
        ),
        pytest.param("scope", "{}", "'discovery'", id="missing-discovery"),
        pytest.param(
            "scope",
            json.dumps({"discovery": dict(RESULT_COUNTS)}),
            "'name_digests'",
            id="missing-name-digests",
        ),
        pytest.param("results", None, "mutants.txt", id="missing-results-file"),
    ),
)
def test_verify_cli_rejects_one_invalid_result_without_rewriting_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
    replacement: str | None,
    reason: str,
) -> None:
    """Change one result or input invariant of a complete killed-result baseline."""
    scope, output = _verify_inputs(tmp_path, "".join(KILLED_RESULTS))
    if field == "line":
        assert replacement is not None
        output.write_text(
            KILLED_RESULTS[0] + replacement + KILLED_RESULTS[2], encoding="utf-8"
        )
    elif field == "scope":
        scope.write_text(str(replacement), encoding="utf-8")
    else:
        output.unlink()
    inputs = (scope, output)
    before = tuple(path.read_bytes() if path.exists() else None for path in inputs)

    assert (
        _resolver().main(["verify", "--scope", str(scope), "--results", str(output)])
        == 1
    )
    observed = capsys.readouterr()
    assert observed.out == ""
    assert observed.err.startswith("Focused mutation blocked: ")
    assert reason in observed.err
    if reason in {"incomplete_mutation_results", "mutation_result_names_mismatch"}:
        assert observed.err == f"Focused mutation blocked: {reason}\n"
    after = tuple(path.read_bytes() if path.exists() else None for path in inputs)
    assert after == before


def _seed_focused_workspace(
    directory: Path,
    *,
    profile: str = FIXTURE_PROFILE,
    authority_code: str = FIXTURE_SOURCE,
    access_code: str | None = None,
    include_access_test: bool = False,
) -> Path:
    """Create a complete candidate workspace matching git-archive layout."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "environment.yml").write_text("name: test\n", encoding="utf-8")
    (directory / "pyproject.toml").write_text(profile, encoding="utf-8")
    (directory / AUTHORITY).parent.mkdir(parents=True, exist_ok=True)
    (directory / AUTHORITY).write_text(authority_code, encoding="utf-8")
    if access_code is not None:
        (directory / ACCESS).write_text(access_code, encoding="utf-8")
    (directory / "tools" / "skillkit").mkdir(parents=True, exist_ok=True)
    (directory / AUTHORITY_TEST).parent.mkdir(parents=True, exist_ok=True)
    (directory / AUTHORITY_TEST).write_text(
        "def test_authority():\n    assert True\n", encoding="utf-8"
    )
    if include_access_test:
        (directory / ACCESS_TEST).write_text(
            "def test_access():\n    assert True\n", encoding="utf-8"
        )
    return directory


def test_focused_prepare_and_verify_roundtrip_with_closure_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Focused prepare/verify caches clean kills, skips warm repeats, and fails closed."""
    two_target_profile = FIXTURE_PROFILE.replace(
        f"{json.dumps(AUTHORITY_TEST)} = {json.dumps((AUTHORITY,))}",
        f"{json.dumps(AUTHORITY_TEST)} = {json.dumps((AUTHORITY,))}\n"
        f"{json.dumps(ACCESS_TEST)} = {json.dumps((ACCESS,))}",
    )
    repo = _seed_focused_workspace(
        tmp_path / "repo",
        profile=two_target_profile,
        access_code=FIXTURE_SOURCE,
        include_access_test=True,
    )
    changes = tmp_path / "changes.json"
    changes.write_text(json.dumps({"changed": [AUTHORITY]}), encoding="utf-8")
    cache_dir = tmp_path / ".cache"

    resolver = _resolver()
    monkeypatch.chdir(repo)
    monkeypatch.setattr(resolver, "version", lambda _pkg: FIXTURE_VERSION)
    fake_mutmut = ModuleType("mutmut.mutation.file_mutation")
    fake_mutmut.mutate_file_contents = lambda _t, _s: SimpleNamespace(
        mutant_names=FIXTURE_VARIANTS
    )
    monkeypatch.setitem(sys.modules, "mutmut", ModuleType("mutmut"))
    monkeypatch.setitem(sys.modules, "mutmut.mutation", ModuleType("mutmut.mutation"))
    monkeypatch.setitem(sys.modules, "mutmut.mutation.file_mutation", fake_mutmut)

    # 1. Cold cache: AUTHORITY is uncached and prepared for mutmut
    ws1 = _seed_focused_workspace(
        tmp_path / "ws1",
        profile=two_target_profile,
        access_code=FIXTURE_SOURCE,
        include_access_test=True,
    )
    assert (
        resolver.main(
            [
                "prepare",
                "--changes",
                str(changes),
                "--workspace",
                str(ws1),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    cold = json.loads(capsys.readouterr().out)
    assert cold["all_cached"] is False
    assert cold["cached_targets"] == []
    assert cold["uncached_targets"] == [AUTHORITY]
    assert cold["discovery"] == {AUTHORITY: 2}

    # 2. Fail-closed: surviving or timed-out mutant must NOT write any cache file
    scope_file = tmp_path / "scope.json"
    scope_file.write_text(json.dumps(cold), encoding="utf-8")
    for bad_status in ("survived", "timeout"):
        bad_results = tmp_path / f"results-{bad_status}.txt"
        bad_results.write_text(
            f"    {RESULT_MODULE}.{FIXTURE_VARIANTS[0]}: killed\n"
            f"    {RESULT_MODULE}.{FIXTURE_VARIANTS[1]}: {bad_status}\n",
            encoding="utf-8",
        )
        assert (
            resolver.main(
                [
                    "verify",
                    "--scope",
                    str(scope_file),
                    "--results",
                    str(bad_results),
                    "--cache-dir",
                    str(cache_dir),
                ]
            )
            == 1
        )
        failed_out = json.loads(capsys.readouterr().out)
        assert failed_out["passed"] is False
        assert "recorded_targets" not in failed_out
        assert not cache_dir.exists() or list(cache_dir.glob("*.json")) == []

    # 3. Clean verify records AUTHORITY proof atomically
    results_file = tmp_path / "results.txt"
    results_file.write_text(
        "".join(f"    {RESULT_MODULE}.{name}: killed\n" for name in FIXTURE_VARIANTS),
        encoding="utf-8",
    )
    assert (
        resolver.main(
            [
                "verify",
                "--scope",
                str(scope_file),
                "--results",
                str(results_file),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    verified = json.loads(capsys.readouterr().out)
    assert verified["passed"] is True
    assert verified["recorded_targets"] == [AUTHORITY]
    assert verified["cached_targets"] == []

    # 4. Warm cache repeat on identical workspace skips mutmut completely
    ws2 = _seed_focused_workspace(
        tmp_path / "ws2",
        profile=two_target_profile,
        access_code=FIXTURE_SOURCE,
        include_access_test=True,
    )
    assert (
        resolver.main(
            [
                "prepare",
                "--changes",
                str(changes),
                "--workspace",
                str(ws2),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    warm = json.loads(capsys.readouterr().out)
    assert warm["all_cached"] is True
    assert warm["cached_targets"] == [AUTHORITY]
    assert warm["uncached_targets"] == []
    assert warm["discovery"] == {}
    assert warm["name_digests"] == {}
    assert warm["baseline_tests"] == [AUTHORITY_TEST]

    # 5. Workspace differs from cwd -> hashes workspace and misses cache
    ws_drift = _seed_focused_workspace(
        tmp_path / "ws-drift",
        profile=two_target_profile,
        authority_code="def observe():\n    return False\n",
        access_code=FIXTURE_SOURCE,
        include_access_test=True,
    )
    assert (
        resolver.main(
            [
                "prepare",
                "--changes",
                str(changes),
                "--workspace",
                str(ws_drift),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    drifted = json.loads(capsys.readouterr().out)
    assert drifted["all_cached"] is False
    assert drifted["cached_targets"] == []
    assert drifted["uncached_targets"] == [AUTHORITY]

    # 6. Partial cache (AUTHORITY cached, ACCESS uncached): baseline keeps BOTH
    #    tests, discovery/only_mutate select only ACCESS, verify records ACCESS.
    both_changes = tmp_path / "changes-both.json"
    both_changes.write_text(
        json.dumps({"changed": [AUTHORITY, ACCESS]}), encoding="utf-8"
    )
    ws_partial = _seed_focused_workspace(
        tmp_path / "ws-partial",
        profile=two_target_profile,
        access_code=FIXTURE_SOURCE,
        include_access_test=True,
    )
    assert (
        resolver.main(
            [
                "prepare",
                "--changes",
                str(both_changes),
                "--workspace",
                str(ws_partial),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    partial = json.loads(capsys.readouterr().out)
    assert partial["all_cached"] is False
    assert partial["cached_targets"] == [AUTHORITY]
    assert partial["uncached_targets"] == [ACCESS]
    assert partial["discovery"] == {ACCESS: 2}
    assert partial["baseline_tests"] == [AUTHORITY_TEST, ACCESS_TEST]
    partial_cfg = tomllib.loads(
        (ws_partial / "pyproject.toml").read_text(encoding="utf-8")
    )["tool"]["mutmut"]
    assert partial_cfg["only_mutate"] == [f"src/{ACCESS.removeprefix('ci-skills/')}"]

    partial_scope = tmp_path / "partial-scope.json"
    partial_scope.write_text(json.dumps(partial), encoding="utf-8")
    partial_results = tmp_path / "partial-results.txt"
    partial_results.write_text(
        "".join(
            f"    {ACCESS_RESULT_MODULE}.{name}: killed\n" for name in FIXTURE_VARIANTS
        ),
        encoding="utf-8",
    )
    assert (
        resolver.main(
            [
                "verify",
                "--scope",
                str(partial_scope),
                "--results",
                str(partial_results),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    partial_verified = json.loads(capsys.readouterr().out)
    assert partial_verified["passed"] is True
    assert partial_verified["recorded_targets"] == [ACCESS]
    assert partial_verified["cached_targets"] == [AUTHORITY]

    # 7. Defensive _record_verified_targets guards, continue past invalid digest,
    #    mutmut_version forwarding, and prune_cache_cap invocation
    assert resolver._record_verified_targets(cache_dir, {}, {ACCESS: 2}) == []
    assert (
        resolver._record_verified_targets(
            cache_dir, {"cache_digests": {ACCESS: 123}}, {ACCESS: 2}
        )
        == []
    )
    # First sorted target (ACCESS) has non-string digest, second (AUTHORITY) is valid:
    # must continue rather than break so AUTHORITY is still recorded.
    assert sorted((ACCESS, AUTHORITY)) == [AUTHORITY, ACCESS]
    assert resolver._record_verified_targets(
        cache_dir,
        {"cache_digests": {AUTHORITY: 123, ACCESS: "b" * 64}},
        {AUTHORITY: 2, ACCESS: 2},
    ) == [ACCESS]

    seen_mutmut_versions: list[object] = []
    real_plan_cache = resolver._mutation_cache.plan_cache

    def _spy_plan_cache(*args: object, **kwargs: object) -> object:
        seen_mutmut_versions.append(kwargs.get("mutmut_version", "<missing>"))
        return real_plan_cache(*args, **kwargs)

    monkeypatch.setattr(resolver._mutation_cache, "plan_cache", _spy_plan_cache)
    monkeypatch.setattr(resolver, "version", lambda _pkg: "9.9.9-sentinel")
    assert (
        resolver.main(
            [
                "prepare",
                "--changes",
                str(changes),
                "--workspace",
                str(ws2),
                "--cache-dir",
                str(cache_dir),
            ]
        )
        == 0
    )
    sentinel_prepared = json.loads(capsys.readouterr().out)
    assert sentinel_prepared["mutmut_version"] == "9.9.9-sentinel"
    assert seen_mutmut_versions == ["9.9.9-sentinel"]
    assert sentinel_prepared["all_cached"] is False

    pruned_dirs: list[Path] = []
    monkeypatch.setattr(
        resolver._mutation_cache,
        "prune_cache_cap",
        lambda path: pruned_dirs.append(path) or (),
    )
    assert (
        resolver._record_verified_targets(
            cache_dir,
            {"cache_digests": {ACCESS: "a" * 64}},
            {ACCESS: 0},
        )
        == []
    )
    assert pruned_dirs == [cache_dir]


def test_repository_declares_ownership_for_every_python_test_and_caches_shared_paths() -> (
    None
):
    """Every tracked tests/python/*.py file has an explicit owner or shared_paths entry."""
    profile = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    policy = profile["tool"]["ci-skills"]["focused-mutation"]
    declared = set(policy["test_owners"]) | set(policy["shared_paths"])
    all_tests = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests" / "python").glob("*.py")
        if path.name != "__init__.py"
    )
    missing = [path for path in all_tests if path not in declared]
    assert missing == [], f"unowned test files in pyproject.toml: {missing}"
    assert "tools/skillkit/mutation_cache.py" in policy["shared_paths"]
    assert "tools/mutation_cache.py" in policy["shared_paths"]
    scope = _resolver().resolve_scope(
        policy, ("tools/skillkit/mutation_cache.py",), policy["targets"]
    )
    assert scope["reason"] == "shared_input_changed"
    assert scope["selected_targets"] == list(policy["targets"])
