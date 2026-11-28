"""Exercise changed-path selection and focused mutation preflight.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import MappingProxyType, ModuleType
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
UNMAPPED_TEST: Final = "tests/python/test_new_behavior.py"
CONFIG: Final = "pyproject.toml"
WORKFLOW: Final = ".github/workflows/validate.yml"
PIPELINE_TEST: Final = "tests/python/test_gitlab_pipeline.py"
PIPELINES: Final = "ci-skills/lib/python/core/gitlab/gitlab_pipelines.py"
SCOPE_SOURCE: Final = "tools/skillkit/mutation_scope.py"
REQUIRED_RESULT: Final = "tools/ci_required_result.py"
REQUIRED_RESULT_TEST: Final = "tests/python/test_ci_required_result.py"
RELOCATED_TEST: Final = "docs/authority-example.md"
POLICY: Final = MappingProxyType(
    {
        "test_owners": MappingProxyType(
            {AUTHORITY_TEST: (AUTHORITY,), ACCESS_TEST: TARGETS}
        ),
        "shared_paths": (SHARED_TEST, CONFIG, WORKFLOW),
    }
)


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
    ),
)
def test_scope_selects_sorted_targets_or_explains_inapplicability(
    changed: tuple[str, ...], expected: tuple[str, ...]
) -> None:
    """Resolve ownership from changed paths and produce serializable evidence."""
    evidence = _resolver().resolve_scope(POLICY, changed, TARGETS)

    assert evidence["selected_targets"] == list(expected)
    assert evidence["applicable"] is bool(expected)
    assert isinstance(evidence["reason"], str) and evidence["reason"].strip()
    assert json.loads(json.dumps(evidence)) == evidence


def test_scope_rejects_unknown_test_ownership() -> None:
    """Preserve test-only mutation coverage when a test has no declared owner."""
    resolver = _resolver()
    with pytest.raises(
        resolver.ScopeError, match=f"missing_test_owner:{UNMAPPED_TEST}"
    ):
        resolver.resolve_scope(POLICY, (UNMAPPED_TEST,), TARGETS)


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


def test_scratch_copies_preserve_installed_and_import_paths(tmp_path: Path) -> None:
    """Prove Mutmut can scan packages and consumers see instrumented bytes."""
    (tmp_path / "lib/bash").mkdir(parents=True)
    (tmp_path / "ci-skills/lib").mkdir(parents=True)
    (tmp_path / "tools/skillkit").mkdir(parents=True)
    for source in _resolver().IMPORT_ROOTS:
        (tmp_path / source / "evidence.py").write_bytes(b"original")
    resolver = _resolver()
    resolver._bind_import_roots(tmp_path)

    for source, alias in resolver.IMPORT_ROOTS.items():
        staged = resolver.MUTMUT_SOURCE_ROOT / alias
        assert not (tmp_path / staged).is_symlink()
        assert (tmp_path / staged / "evidence.py").read_bytes() == b"original"
        instrumented = tmp_path / "mutants" / staged / "evidence.py"
        instrumented.write_bytes(b"instrumented")
        installed = tmp_path / "mutants" / source / instrumented.name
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


def test_focused_selection_preserves_only_sandbox_deselections() -> None:
    """Keep owner tests narrow while retaining Mutmut-only exclusions."""
    broad = (
        "tests/python/",
        "--deselect",
        "tests/python/test_exact_bytes.py",
        "--deselect=tests/python/test_provenance.py",
    )

    assert _resolver()._focused_test_selection((AUTHORITY_TEST,), broad) == [
        AUTHORITY_TEST,
        "--deselect",
        "tests/python/test_exact_bytes.py",
        "--deselect=tests/python/test_provenance.py",
    ]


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
    "invalid_count", (pytest.param(0, id="zero"), pytest.param(-1, id="negative"))
)
def test_discovery_rejects_one_empty_target_before_mutation(
    invalid_count: int,
) -> None:
    """Reject an empty owner despite valid discovery for another owner."""
    resolver = _resolver()
    baseline = MappingProxyType({AUTHORITY: 2, ACCESS: 3})
    counts = {**baseline, AUTHORITY: invalid_count}
    invocations: list[list[str]] = []

    assert resolver.validate_discovery(list(TARGETS), baseline) == list(TARGETS)
    reason = re.escape(f"zero_mutants:{AUTHORITY}")
    with pytest.raises(resolver.ScopeError, match=reason):
        invocations.append(resolver.validate_discovery(list(TARGETS), counts))

    assert invocations == []
    assert counts == {AUTHORITY: invalid_count, ACCESS: 3}
    assert dict(baseline) == {AUTHORITY: 2, ACCESS: 3}


@pytest.mark.parametrize(
    ("status", "passed"),
    (
        ("killed", True),
        ("survived", False),
        ("no tests", False),
        ("timeout", False),
        ("suspicious", False),
        ("not checked", False),
    ),
)
def test_result_requires_every_selected_mutant_to_be_killed(
    status: str, passed: bool
) -> None:
    """Verify result status as well as per-target coverage."""
    module = AUTHORITY.removeprefix("ci-skills/").removesuffix(".py").replace("/", ".")
    results = f"    {module}.x_read__mutmut_1: {status}\n"
    evidence = _resolver().verify_results({AUTHORITY: 1}, results)

    assert evidence["passed"] is passed
    assert evidence["mutants_by_target"] == {AUTHORITY: 1}
    assert evidence["statuses"] == {status: 1}


def test_result_rejects_duplicate_and_incomplete_mutant_evidence() -> None:
    """A duplicate mutant cannot account for another required result."""
    resolver = _resolver()
    module = AUTHORITY.removeprefix("ci-skills/").removesuffix(".py").replace("/", ".")
    line = f"    {module}.x_read__mutmut_1: killed\n"
    counts = {AUTHORITY: 2}

    with pytest.raises(resolver.ScopeError, match="invalid_mutation_result"):
        resolver.verify_results(counts, line + line)
    with pytest.raises(resolver.ScopeError, match="incomplete_mutation_results"):
        resolver.verify_results(counts, line)
