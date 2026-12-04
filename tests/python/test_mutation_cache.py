"""Unit tests for closure-keyed per-module mutation caching.

Why this suite exists:
    Proves that ``tools/skillkit/mutation_cache.py`` and ``tools/mutation_cache.py``
    hit cache only when a module, its ancestor package initializers, all
    transitive local imports (including relative imports), ``also_copy`` runtime
    assets, owning tests, and runtime environment files are byte-for-byte
    unchanged, and fail closed on any survivor, timeout, unchecked/suspicious
    mutant, unparseable line, missing ``mutmut``, tampered entry, or malformed
    plan.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from conftest import REPO_ROOT, load_module

if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))

from skillkit import mutation_cache as CACHE

CLI = load_module("unit_mutation_cache_cli", REPO_ROOT / "tools" / "mutation_cache.py")


def _seed_mini_repo(tmp_path: Path) -> Path:
    """Create a minimal synthetic repository with transitive imports and assets.

    :param tmp_path: Temporary pytest directory.
    :returns: Synthetic repository root path.
    """
    (tmp_path / "environment.yml").write_text("name: test\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        "[tool.mutmut]\n"
        'source_paths = ["ci-skills/lib/python/"]\n'
        'pytest_add_cli_args_test_selection = ["tests/python/", "--deselect", "tests/python/ignored.py"]\n'
        'also_copy = ["ci-skills/schemas/", "ci-skills/bin/"]\n',
        encoding="utf-8",
    )
    lib_dir = tmp_path / "ci-skills" / "lib" / "python" / "core"
    sub_dir = lib_dir / "nested"
    sub_dir.mkdir(parents=True)
    (tmp_path / "ci-skills" / "lib" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "ci-skills" / "lib" / "python" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (lib_dir / "__init__.py").write_text("CORE_TAG = 'v1'\n", encoding="utf-8")
    (sub_dir / "__init__.py").write_text("", encoding="utf-8")
    (lib_dir / "leaf.py").write_text("VALUE = 1\n", encoding="utf-8")
    (lib_dir / "consumer.py").write_text(
        "from lib.python.core.leaf import VALUE\n\ndef read():\n    return VALUE\n",
        encoding="utf-8",
    )
    (sub_dir / "deep.py").write_text(
        "from ..leaf import VALUE\n\ndef deep_read():\n    return VALUE\n",
        encoding="utf-8",
    )
    schemas_dir = tmp_path / "ci-skills" / "schemas"
    schemas_dir.mkdir(parents=True)
    (schemas_dir / "sample.schema.json").write_text(
        '{"type": "object"}\n', encoding="utf-8"
    )
    bin_dir = tmp_path / "ci-skills" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "cli_helper.py").write_text("FLAG = True\n", encoding="utf-8")
    tests_dir = tmp_path / "tests" / "python"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_consumer.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    fixtures_dir = tmp_path / "tests" / "fixtures"
    fixtures_dir.mkdir(parents=True)
    (fixtures_dir / "sample-input.json").write_text(
        '{"fixture": "v1"}\n', encoding="utf-8"
    )
    return tmp_path


def test_closure_invalidation_on_import_ancestor_init_asset_test_and_version_edits(
    tmp_path: Path,
) -> None:
    """Editing transitive imports, ancestor __init__.py, assets, tests, or version misses."""
    repo = _seed_mini_repo(tmp_path)
    cache_dir = tmp_path / ".cache"
    target = "ci-skills/lib/python/core/consumer.py"
    tests = ("tests/python/test_consumer.py",)

    initial = CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    assert initial.cached == ()
    assert initial.uncached == (target,)
    digest = initial.digests[target]

    written = CACHE.record_result(
        cache_dir,
        module=target,
        closure_digest=digest,
        counts=CACHE.ModuleMutationCounts(killed=5),
    )
    assert written is not None and written.is_file()
    # Atomic publication must never leave .partial staging files behind.
    assert list(cache_dir.glob("*.partial")) == []

    # Exact repeat hits cache
    hit = CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    assert hit.cached == (target,)
    assert hit.uncached == ()

    # Ancestor __init__.py edit invalidates consumer's cache
    init_file = repo / "ci-skills/lib/python/core/__init__.py"
    init_file.write_text("CORE_TAG = 'v2'\n", encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)
    init_file.write_text("CORE_TAG = 'v1'\n", encoding="utf-8")

    # Transitive import edit invalidates consumer's cache
    leaf_file = repo / "ci-skills/lib/python/core/leaf.py"
    leaf_file.write_text("VALUE = 2\n", encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)
    leaf_file.write_text("VALUE = 1\n", encoding="utf-8")

    # Runtime also_copy schema edit invalidates cache
    schema_file = repo / "ci-skills/schemas/sample.schema.json"
    schema_file.write_text('{"type": "array"}\n', encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)
    schema_file.write_text('{"type": "object"}\n', encoding="utf-8")

    # Runtime also_copy bin script edit invalidates cache
    bin_file = repo / "ci-skills/bin/cli_helper.py"
    bin_file.write_text("FLAG = False\n", encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)
    bin_file.write_text("FLAG = True\n", encoding="utf-8")

    # Non-Python test fixture under tests/fixtures/ invalidates cache
    fixture_file = repo / "tests/fixtures/sample-input.json"
    fixture_file.write_text('{"fixture": "v2"}\n', encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)
    fixture_file.write_text('{"fixture": "v1"}\n', encoding="utf-8")

    # Owning test edit invalidates cache
    test_file = repo / "tests/python/test_consumer.py"
    test_file.write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    # Mutmut version bump invalidates cache
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.9.0",
        python_version="3.11",
    ).uncached == (target,)


def test_pyproject_config_nonempty_init_targets_and_multilevel_relative_imports(
    tmp_path: Path,
) -> None:
    """Default targets/tests derive from pyproject.toml and include non-empty __init__.py."""
    repo = _seed_mini_repo(tmp_path)
    cfg = CACHE.load_mutmut_config(repo)
    assert cfg.source_paths == ("ci-skills/lib/python",)
    assert cfg.test_paths == ("tests/python",)
    assert cfg.also_copy == ("ci-skills/schemas", "ci-skills/bin")

    targets = CACHE.discover_default_targets(repo)
    assert "ci-skills/lib/python/core/__init__.py" in targets
    assert "ci-skills/lib/python/core/nested/__init__.py" not in targets
    assert "ci-skills/lib/python/core/nested/deep.py" in targets

    # Multi-level relative import (`from ..leaf import VALUE`) + ancestor inits in closure
    closure = CACHE.discover_local_closure(
        repo, "ci-skills/lib/python/core/nested/deep.py"
    )
    assert "ci-skills/lib/python/core/leaf.py" in closure
    assert "ci-skills/lib/python/core/__init__.py" in closure
    assert "ci-skills/lib/python/core/nested/__init__.py" in closure


def test_survivors_timeouts_unchecked_suspicious_and_corrupt_entries_never_hit_cache(
    tmp_path: Path,
) -> None:
    """Non-clean runs are never recorded; tampered/corrupt entries miss."""
    repo = _seed_mini_repo(tmp_path)
    cache_dir = tmp_path / ".cache"
    target = "ci-skills/lib/python/core/consumer.py"
    tests = ("tests/python/test_consumer.py",)

    digest = CACHE.module_closure_digest(
        repo, target, tests, mutmut_version="3.8.0", python_version="3.11"
    )
    for bad_counts in (
        CACHE.ModuleMutationCounts(killed=4, survived=1),
        CACHE.ModuleMutationCounts(killed=4, timeout=1),
        CACHE.ModuleMutationCounts(killed=4, suspicious=1),
        CACHE.ModuleMutationCounts(killed=4, unchecked=1),
        CACHE.ModuleMutationCounts(killed=0),
    ):
        assert (
            CACHE.record_result(
                cache_dir, module=target, closure_digest=digest, counts=bad_counts
            )
            is None
        )

    written = CACHE.record_result(
        cache_dir,
        module=target,
        closure_digest=digest,
        counts=CACHE.ModuleMutationCounts(killed=3),
    )
    assert written is not None

    # Tamper survived=1 on disk -> fail closed as cache miss
    tampered = json.loads(written.read_text(encoding="utf-8"))
    tampered["survived"] = 1
    written.write_text(json.dumps(tampered), encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)

    # Corrupt JSON -> cache miss
    written.write_text("{broken", encoding="utf-8")
    assert CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    ).uncached == (target,)


def test_fail_closed_parsing_missing_mutmut_selectors_and_malformed_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing mutmut metadata, unparseable lines, bad selectors, and bad plans fail closed."""
    repo = _seed_mini_repo(tmp_path)

    def _raise_missing(_pkg: str) -> str:
        raise PackageNotFoundError("mutmut")

    monkeypatch.setattr(CACHE, "version", _raise_missing)
    with pytest.raises(CACHE.MutationCacheError, match="mutmut_not_installed"):
        CACHE.module_closure_digest(
            repo,
            "ci-skills/lib/python/core/leaf.py",
            ("tests/python/test_consumer.py",),
        )

    with pytest.raises(CACHE.MutationCacheError, match="unparseable_mutant_line"):
        CACHE.parse_mutmut_results(
            "    ci-skills.lib.python.core.leaf.x_val__mutmut_1: EXIT_CODE -11\n", repo
        )

    with pytest.raises(CACHE.MutationCacheError, match="unresolved_mutant_module"):
        CACHE.parse_mutmut_results(
            "    ci-skills.lib.python.core.nonexistent.x_val__mutmut_1: killed\n", repo
        )

    # segfault / interrupted map to suspicious and block caching
    parsed = CACHE.parse_mutmut_results(
        "    ci-skills.lib.python.core.leaf.x\u01c1Box\u01c1get__mutmut_1: killed\n"
        "    ci-skills.lib.python.core.leaf.x_val__mutmut_2: segfault\n",
        repo,
    )
    leaf_counts = parsed["ci-skills/lib/python/core/leaf.py"]
    assert leaf_counts.killed == 1
    assert leaf_counts.suspicious == 1
    assert not leaf_counts.is_clean_pass

    # Selector checks
    assert (
        CACHE.module_to_selector("ci-skills/lib/python/core/leaf.py")
        == "ci-skills.lib.python.core.leaf.*"
    )
    assert (
        CACHE.module_to_selector("ci-skills/lib/python/core/__init__.py")
        == "ci-skills.lib.python.core.x*"
    )
    with pytest.raises(CACHE.MutationCacheError, match="unsupported_module_root"):
        CACHE.module_to_selector("scripts/unrelated.py")

    # Malformed --plan JSON exits with code 2
    bad_plan = tmp_path / "bad-plan.json"
    bad_plan.write_text('{"schema_version": "9.9"}\n', encoding="utf-8")
    empty_results = tmp_path / "empty.txt"
    empty_results.write_text("", encoding="utf-8")
    assert (
        CLI.main(
            [
                "record",
                "--root",
                str(repo),
                "--cache-dir",
                str(tmp_path / ".cache"),
                "--plan",
                str(bad_plan),
                "--results",
                str(empty_results),
            ]
        )
        == 2
    )


def test_cli_plan_record_roundtrip_and_cache_pruning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI plan + record parses mutmut 3.x results, caches clean passes, and prunes stale files."""
    repo = _seed_mini_repo(tmp_path)
    cache_dir = tmp_path / ".cache"
    cache_dir.mkdir()
    stale = cache_dir / "obsolete-0000000000000000.json"
    stale.write_text('{"stale": true}\n', encoding="utf-8")
    plan_file = tmp_path / "plan.json"
    results_file = tmp_path / "results.txt"

    rc = CLI.main(
        [
            "plan",
            "--root",
            str(repo),
            "--cache-dir",
            str(cache_dir),
            "--target",
            "ci-skills/lib/python/core/leaf.py",
            "--target",
            "ci-skills/lib/python/core/consumer.py",
            "--test",
            "tests/python/test_consumer.py",
        ]
    )
    assert rc == 0
    plan_file.write_text(capsys.readouterr().out, encoding="utf-8")

    results_file.write_text(
        "    ci-skills.lib.python.core.leaf.x_val__mutmut_1: killed\n"
        "    ci-skills.lib.python.core.leaf.x\u01c1Leaf\u01c1read__mutmut_2: caught by type check\n"
        "    ci-skills.lib.python.core.consumer.x_read__mutmut_1: killed\n"
        "    ci-skills.lib.python.core.consumer.x_read__mutmut_2: not checked\n",
        encoding="utf-8",
    )
    rc = CLI.main(
        [
            "record",
            "--root",
            str(repo),
            "--cache-dir",
            str(cache_dir),
            "--plan",
            str(plan_file),
            "--results",
            str(results_file),
        ]
    )
    assert rc == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["recorded"] == ["ci-skills/lib/python/core/leaf.py"]
    assert recorded["not_recorded"] == ["ci-skills/lib/python/core/consumer.py"]
    assert recorded["pruned"] == ["obsolete-0000000000000000.json"]
    assert not stale.exists()

    # Second plan call hits cache for leaf.py and misses for consumer.py
    rc = CLI.main(
        [
            "plan",
            "--root",
            str(repo),
            "--cache-dir",
            str(cache_dir),
            "--target",
            "ci-skills/lib/python/core/leaf.py",
            "--target",
            "ci-skills/lib/python/core/consumer.py",
            "--test",
            "tests/python/test_consumer.py",
        ]
    )
    assert rc == 0
    second = json.loads(capsys.readouterr().out)
    assert second["cached"] == ["ci-skills/lib/python/core/leaf.py"]
    assert second["uncached"] == ["ci-skills/lib/python/core/consumer.py"]
    assert second["uncached_selectors"] == ["ci-skills.lib.python.core.consumer.*"]

    # Bounded max_entries pruning evicts oldest entries when capacity is exceeded
    extra = cache_dir / "keep-me-1.json"
    extra.write_text("{}\n", encoding="utf-8")
    active = {entry for entry in cache_dir.glob("*.json")}
    pruned_cap = CACHE.prune_cache(cache_dir, active, max_entries=1)
    assert len(pruned_cap) == 1
    assert len(list(cache_dir.glob("*.json"))) == 1
    with pytest.raises(CACHE.MutationCacheError, match="invalid_max_entries"):
        CACHE.prune_cache(cache_dir, active, max_entries=-1)


def test_discovery_ignores_excluded_ancestor_directory_names_outside_repo(
    tmp_path: Path,
) -> None:
    """Checkout nested under an excluded directory name like 'reports' still discovers files."""
    nested_root = tmp_path / "reports" / "repo"
    nested_root.mkdir(parents=True)
    repo = _seed_mini_repo(nested_root)
    assert "ci-skills/lib/python/core/consumer.py" in CACHE.discover_default_targets(
        repo
    )
    assert "tests/python/test_consumer.py" in CACHE.discover_default_tests(repo)
    assert "ci-skills/schemas/sample.schema.json" in CACHE.discover_also_copy_files(
        repo
    )
    planned = CACHE.plan_cache(
        repo,
        tmp_path / ".cache",
        ("ci-skills/lib/python/core/consumer.py",),
        ("tests/python/test_consumer.py",),
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    direct = CACHE.module_closure_digest(
        repo,
        "ci-skills/lib/python/core/consumer.py",
        ("tests/python/test_consumer.py",),
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    assert planned.digests["ci-skills/lib/python/core/consumer.py"] == direct
    assert (
        CACHE.module_to_selector("tools/ci_required_result.py")
        == "tools.ci_required_result.*"
    )

    cap_dir = tmp_path / ".cache-cap"
    assert CACHE.prune_cache_cap(cap_dir, max_entries=1) == ()
    cap_dir.mkdir()
    oldest = cap_dir / "oldest.json"
    newest = cap_dir / "newest.json"
    oldest.write_text("{}\n", encoding="utf-8")
    newest.write_text("{}\n", encoding="utf-8")
    os.utime(oldest, (1_000_000_000, 1_000_000_000))
    os.utime(newest, (2_000_000_000, 2_000_000_000))
    # Under cap -> nothing removed
    assert CACHE.prune_cache_cap(cap_dir, max_entries=2) == ()
    # Over cap -> strictly evicts oldest, retaining newest
    assert CACHE.prune_cache_cap(cap_dir, max_entries=1) == ("oldest.json",)
    assert [p.name for p in cap_dir.glob("*.json")] == ["newest.json"]
    with pytest.raises(CACHE.MutationCacheError, match="invalid_max_entries"):
        CACHE.prune_cache_cap(cap_dir, max_entries=-1)

    # prune_cache preserves tools__ entries when requested (broad/focused shared cache)
    shared_dir = tmp_path / ".cache-shared"
    shared_dir.mkdir()
    tool_proof = shared_dir / "tools__ci_required_result.py-aaaaaaaaaaaaaaaa.json"
    stale_lib = shared_dir / "ci-skills__old.py-bbbbbbbbbbbbbbbb.json"
    tool_proof.write_text("{}\n", encoding="utf-8")
    stale_lib.write_text("{}\n", encoding="utf-8")
    assert CACHE.prune_cache(shared_dir, set(), preserve_prefixes=("tools__",)) == (
        "ci-skills__old.py-bbbbbbbbbbbbbbbb.json",
    )
    assert tool_proof.is_file()

    # Optional [tool.mutmut] lists default cleanly when omitted
    minimal = tmp_path / "minimal-repo"
    minimal.mkdir()
    (minimal / "pyproject.toml").write_text(
        '[tool.mutmut]\nsource_paths = ["ci-skills/lib/python/"]\n', encoding="utf-8"
    )
    cfg = CACHE.load_mutmut_config(minimal)
    assert cfg.source_paths == ("ci-skills/lib/python",)
    assert cfg.test_paths == ()
    assert cfg.also_copy == ()


def test_load_mutmut_config_validation_flags_and_trailing_slashes(
    tmp_path: Path,
) -> None:
    """Config loader validates pyproject errors, types, pytest flags, and slash trimming."""
    empty_dir = tmp_path / "no-pyproject"
    empty_dir.mkdir()
    with pytest.raises(CACHE.MutationCacheError, match=r"^pyproject_missing$"):
        CACHE.load_mutmut_config(empty_dir)

    bad_toml = tmp_path / "bad-toml"
    bad_toml.mkdir()
    (bad_toml / "pyproject.toml").write_text("[tool.mutmut\nbroken", encoding="utf-8")
    with pytest.raises(CACHE.MutationCacheError, match=r"^pyproject_invalid$"):
        CACHE.load_mutmut_config(bad_toml)

    for content in (
        "[project]\nname = 'x'\n",
        "tool = 'not-a-table'\n",
        "[tool]\nmutmut = 'not-a-table'\n",
    ):
        missing_tbl = tmp_path / f"missing-{abs(hash(content))}"
        missing_tbl.mkdir()
        (missing_tbl / "pyproject.toml").write_text(content, encoding="utf-8")
        with pytest.raises(CACHE.MutationCacheError, match=r"^mutmut_config_missing$"):
            CACHE.load_mutmut_config(missing_tbl)

    empty_mutmut = tmp_path / "empty-mutmut"
    empty_mutmut.mkdir()
    (empty_mutmut / "pyproject.toml").write_text("[tool.mutmut]\n", encoding="utf-8")
    empty_cfg = CACHE.load_mutmut_config(empty_mutmut)
    assert empty_cfg == CACHE.MutmutConfig(source_paths=(), test_paths=(), also_copy=())

    for bad_fields in (
        'source_paths = "str"\n',
        "source_paths = [123]\n",
        'pytest_add_cli_args_test_selection = "str"\n',
        "pytest_add_cli_args_test_selection = [123]\n",
        'also_copy = "str"\n',
        "also_copy = [123]\n",
    ):
        bad_types = tmp_path / f"types-{abs(hash(bad_fields))}"
        bad_types.mkdir()
        (bad_types / "pyproject.toml").write_text(
            f"[tool.mutmut]\n{bad_fields}", encoding="utf-8"
        )
        with pytest.raises(
            CACHE.MutationCacheError, match=r"^mutmut_config_invalid_types$"
        ):
            CACHE.load_mutmut_config(bad_types)

    flags_repo = tmp_path / "flags-repo"
    flags_repo.mkdir()
    (flags_repo / "pyproject.toml").write_text(
        "[tool.mutmut]\n"
        'source_paths = ["pkgX/", "   "]\n'
        "pytest_add_cli_args_test_selection = [\n"
        '  "--deselect", "tests/skip1.py",\n'
        '  "-k", "expr",\n'
        '  "-m", "slow",\n'
        '  "-c", "pytest.ini",\n'
        '  "--ignore", "tests/skip2.py",\n'
        '  "-q",\n'
        '  "tests/pkgX/",\n'
        '  "tests/pkgX",\n'
        '  "--deselect",\n'
        "]\n"
        'also_copy = ["assetsX/", "  "]\n',
        encoding="utf-8",
    )
    flags_cfg = CACHE.load_mutmut_config(flags_repo)
    assert flags_cfg.source_paths == ("pkgX",)
    assert flags_cfg.test_paths == ("tests/pkgX",)
    assert flags_cfg.also_copy == ("assetsX",)


def test_runtime_versions_and_exact_package_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime version helper respects overrides and looks up exact 'mutmut' package."""
    expected_py = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert CACHE._runtime_versions(mutmut_version="3.8.0", python_version="3.12") == (
        "3.12",
        "3.8.0",
    )
    assert CACHE._runtime_versions(mutmut_version="3.8.0") == (expected_py, "3.8.0")

    queried: list[str] = []

    def _fake_version(pkg: str) -> str:
        queried.append(pkg)
        return "3.8.1"

    monkeypatch.setattr(CACHE, "version", _fake_version)
    assert CACHE._runtime_versions(python_version="3.12") == ("3.12", "3.8.1")
    assert queried == ["mutmut"]

    def _missing_version(_pkg: str) -> str:
        raise PackageNotFoundError("mutmut")

    monkeypatch.setattr(CACHE, "version", _missing_version)
    with pytest.raises(CACHE.MutationCacheError, match=r"^mutmut_not_installed$"):
        CACHE._runtime_versions(python_version="3.12")


def test_local_module_package_prefix_ancestor_inits_and_closure_edges(
    tmp_path: Path,
) -> None:
    """Module/package resolvers, import extraction, and diamond closures cover all roots."""
    repo = _seed_mini_repo(tmp_path)
    skillkit_sub = repo / "tools" / "skillkit" / "sub"
    skillkit_sub.mkdir(parents=True)
    (repo / "tools" / "skillkit" / "helper.py").write_text("X = 1\n", encoding="utf-8")
    (skillkit_sub / "__init__.py").write_text("", encoding="utf-8")
    (skillkit_sub / "mod.py").write_text("Y = 2\n", encoding="utf-8")

    # Root-level package resolution: lib has __init__.py, skillkit does not yet
    assert CACHE._resolve_local_module(repo, "lib") == "ci-skills/lib/__init__.py"
    assert CACHE._resolve_local_module(repo, "skillkit") is None
    assert (
        CACHE._resolve_local_module(repo, "skillkit.helper")
        == "tools/skillkit/helper.py"
    )
    assert (
        CACHE._resolve_local_module(repo, "lib.python.core")
        == "ci-skills/lib/python/core/__init__.py"
    )
    assert (
        CACHE._resolve_local_module(repo, "skillkit.sub")
        == "tools/skillkit/sub/__init__.py"
    )

    # Mutant module resolver supports package __init__.py and local root fallback
    assert (
        CACHE._resolve_mutant_module(repo, "ci-skills.lib.python.core")
        == "ci-skills/lib/python/core/__init__.py"
    )
    assert (
        CACHE._resolve_mutant_module(repo, "lib.python.core.leaf")
        == "ci-skills/lib/python/core/leaf.py"
    )

    # Ancestor inits collect every ancestor up to root_dir for both roots
    assert CACHE._ancestor_package_inits(
        repo, "ci-skills/lib/python/core/nested/deep.py"
    ) == (
        "ci-skills/lib/python/core/nested/__init__.py",
        "ci-skills/lib/python/core/__init__.py",
        "ci-skills/lib/python/__init__.py",
        "ci-skills/lib/__init__.py",
    )
    (repo / "tools" / "skillkit" / "__init__.py").write_text("", encoding="utf-8")
    assert CACHE._ancestor_package_inits(repo, "tools/skillkit/sub/mod.py") == (
        "tools/skillkit/sub/__init__.py",
        "tools/skillkit/__init__.py",
    )

    # Package prefix calculation across roots, __init__.py, top-level, and non-python
    assert CACHE._package_prefix_for("ci-skills/lib/readme.txt") is None
    assert CACHE._package_prefix_for("other/mod.py") is None
    assert CACHE._package_prefix_for("ci-skills/lib/__init__.py") == "lib"
    assert CACHE._package_prefix_for("ci-skills/lib/mod.py") == "lib"
    assert (
        CACHE._package_prefix_for("ci-skills/lib/python/core/__init__.py")
        == "lib.python.core"
    )
    assert CACHE._package_prefix_for("tools/skillkit/helper.py") == "skillkit"
    assert CACHE._package_prefix_for("tools/skillkit/sub/mod.py") == "skillkit.sub"

    # _imported_modules: syntax error with filename, plain import, star import,
    # level-1 relative without module, excessive relative level, and unknown root
    broken = repo / "ci-skills" / "lib" / "python" / "core" / "broken.py"
    broken.write_text("def broken(:\n", encoding="utf-8")
    broken_rel = "ci-skills/lib/python/core/broken.py"
    with pytest.raises(
        CACHE.MutationCacheError, match=rf"^unparseable_module:{re.escape(broken_rel)}$"
    ) as exc_info:
        CACHE._imported_modules(broken, broken_rel)
    assert isinstance(exc_info.value.__cause__, SyntaxError)
    assert exc_info.value.__cause__.filename == broken_rel

    star_and_plain = repo / "ci-skills" / "lib" / "python" / "core" / "imports.py"
    star_and_plain.write_text(
        "import lib.python.core.leaf\n"
        "from lib.python.core.leaf import *\n"
        "from . import leaf\n"
        "from .leaf import VALUE\n",
        encoding="utf-8",
    )
    assert CACHE._imported_modules(
        star_and_plain, "ci-skills/lib/python/core/imports.py"
    ) == (
        "lib.python.core.leaf",
        "lib.python.core",
        "lib.python.core.leaf.VALUE",
    )

    too_high = repo / "ci-skills" / "lib" / "top_rel.py"
    too_high.write_text(
        "from .. import outside\nimport lib.python.core.leaf\n",
        encoding="utf-8",
    )
    assert CACHE._imported_modules(too_high, "ci-skills/lib/top_rel.py") == (
        "lib.python.core.leaf",
    )

    outside_root = repo / "tools" / "standalone.py"
    outside_root.write_text(
        "from . import sibling\nimport lib.python.core.leaf\n",
        encoding="utf-8",
    )
    assert CACHE._imported_modules(outside_root, "tools/standalone.py") == (
        "lib.python.core.leaf",
    )

    # Missing target fails closed with exact message
    with pytest.raises(
        CACHE.MutationCacheError,
        match=r"^target_missing:ci-skills/lib/python/missing\.py$",
    ):
        CACHE.discover_local_closure(repo, "ci-skills/lib/python/missing.py")

    # Diamond queue: duplicate queued node before unvisited node still visits tail
    core = repo / "ci-skills" / "lib" / "python" / "core"
    (core / "node_d.py").write_text("D = 4\n", encoding="utf-8")
    (core / "node_c.py").write_text("C = 3\n", encoding="utf-8")
    (core / "node_b.py").write_text(
        "import lib.python.core.node_c\nimport lib.python.core.node_d\n",
        encoding="utf-8",
    )
    (core / "node_a.py").write_text(
        "import lib.python.core.node_b\nimport lib.python.core.node_c\n",
        encoding="utf-8",
    )
    diamond = CACHE.discover_local_closure(repo, "ci-skills/lib/python/core/node_a.py")
    assert "ci-skills/lib/python/core/node_d.py" in diamond


def test_discovery_explicit_paths_docstrings_pyc_and_excluded_dirs(
    tmp_path: Path,
) -> None:
    """Discovery handles docstrings, explicit files, .pyc exclusion, and __pycache__ skipping."""
    repo = _seed_mini_repo(tmp_path)
    core = repo / "ci-skills" / "lib" / "python" / "core"

    # _has_mutable_statements: docstring-only vs docstring+code vs unparseable
    doc_only = core / "doc_only.py"
    doc_only.write_text('"""Only a docstring."""\n', encoding="utf-8")
    assert not CACHE._has_mutable_statements(doc_only)

    doc_plus_one = core / "doc_plus_one.py"
    doc_plus_one.write_text('"""Doc."""\nX = 1\n', encoding="utf-8")
    assert CACHE._has_mutable_statements(doc_plus_one)

    bad_py = core / "syntax_err.py"
    bad_py.write_text("class :\n", encoding="utf-8")
    with pytest.raises(
        CACHE.MutationCacheError, match=r"^unparseable_module:syntax_err\.py$"
    ) as exc_info:
        CACHE._has_mutable_statements(bad_py)
    assert isinstance(exc_info.value.__cause__, SyntaxError)
    assert exc_info.value.__cause__.filename == str(bad_py)
    bad_py.unlink()

    # Explicit source_paths file handling (empty regular .py, non-empty/empty __init__.py, non-.py)
    empty_mod = core / "empty_mod.py"
    empty_mod.write_text("", encoding="utf-8")
    explicit_targets = CACHE.discover_default_targets(
        repo,
        source_paths=(
            "ci-skills/lib/python/core/leaf.py",
            "ci-skills/lib/python/core/empty_mod.py",
            "ci-skills/lib/python/core/__init__.py",
            "ci-skills/lib/python/core/nested/__init__.py",
            "ci-skills/schemas/sample.schema.json",
        ),
    )
    assert explicit_targets == (
        "ci-skills/lib/python/core/__init__.py",
        "ci-skills/lib/python/core/empty_mod.py",
        "ci-skills/lib/python/core/leaf.py",
    )

    # Excluded __pycache__ before lexicographically later files must continue, not break
    py_cache_src = core / "__pycache__"
    py_cache_src.mkdir()
    (py_cache_src / "cached.py").write_text("C = 1\n", encoding="utf-8")
    (core / "zzz_after.py").write_text("Z = 1\n", encoding="utf-8")
    discovered_targets = CACHE.discover_default_targets(repo)
    assert "ci-skills/lib/python/core/zzz_after.py" in discovered_targets
    assert "ci-skills/lib/python/core/__pycache__/cached.py" not in discovered_targets

    # discover_default_tests: __pycache__ skipping + explicit override differs from default
    py_cache_tests = repo / "tests" / "python" / "__pycache__"
    py_cache_tests.mkdir()
    (py_cache_tests / "test_cached.py").write_text(
        "def test_c(): pass\n", encoding="utf-8"
    )
    (repo / "tests" / "python" / "test_zzz.py").write_text(
        "def test_z(): pass\n", encoding="utf-8"
    )
    discovered_tests = CACHE.discover_default_tests(repo)
    assert "tests/python/test_zzz.py" in discovered_tests
    assert "tests/python/__pycache__/test_cached.py" not in discovered_tests
    assert CACHE.discover_default_tests(
        repo, test_paths=("tests/python/test_consumer.py",)
    ) == ("tests/python/test_consumer.py",)

    # discover_also_copy_files: explicit file + .pyc + __pycache__ skipping + lowercase tests/
    assert CACHE.discover_also_copy_files(
        repo, also_copy=("ci-skills/schemas/sample.schema.json",)
    ) == ("ci-skills/schemas/sample.schema.json",)
    (repo / "ci-skills" / "bin" / "compiled.pyc").write_bytes(b"\x00\x01")
    bin_pycache = repo / "ci-skills" / "bin" / "__pycache__"
    bin_pycache.mkdir()
    (bin_pycache / "junk.txt").write_text("junk\n", encoding="utf-8")
    (repo / "ci-skills" / "bin" / "zzz_script.py").write_text(
        "Z = 1\n", encoding="utf-8"
    )
    discovered_assets = CACHE.discover_also_copy_files(repo)
    assert "ci-skills/bin/zzz_script.py" in discovered_assets
    assert "tests/fixtures/sample-input.json" in discovered_assets
    assert "ci-skills/bin/compiled.pyc" not in discovered_assets
    assert "ci-skills/bin/__pycache__/junk.txt" not in discovered_assets


def test_digest_wire_format_memoization_assets_python_version_and_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Digest format, per-plan memoization, asset overrides, python_version, and selectors work."""
    repo = _seed_mini_repo(tmp_path)
    target = "ci-skills/lib/python/core/leaf.py"
    tests = ("tests/python/test_consumer.py",)
    assets = ("ci-skills/schemas/sample.schema.json",)

    with pytest.raises(
        CACHE.MutationCacheError, match=r"^input_missing:missing/file\.txt$"
    ):
        CACHE._file_digest_entry(repo, "missing/file.txt")

    # Exact SHA-256 wire format verification and file_hash_cache population
    memo: dict[str, bytes] = {}
    actual = CACHE._compute_closure_digest(
        repo,
        target,
        tests,
        ("environment.yml", "pyproject.toml"),
        assets,
        py_ver="3.11",
        mut_ver="3.8.0",
        file_hash_cache=memo,
    )
    assert "environment.yml" in memo
    closure = CACHE.discover_local_closure(repo, target)
    expected_hasher = hashlib.sha256()
    expected_hasher.update(f"schema={CACHE.CACHE_SCHEMA_VERSION}\n".encode())
    expected_hasher.update(b"python=3.11\nmutmut=3.8.0\n")
    expected_hasher.update(f"target={target}\n".encode())
    for group_name, rel_paths in (
        ("env", ("environment.yml", "pyproject.toml")),
        ("closure", closure),
        ("assets", assets),
        ("tests", tests),
    ):
        expected_hasher.update(f"[{group_name}]\n".encode())
        for rel_path in rel_paths:
            payload = (repo / rel_path).read_bytes()
            expected_hasher.update(
                f"{rel_path}:{len(payload)}:{hashlib.sha256(payload).hexdigest()}\n".encode()
            )
    assert actual == expected_hasher.hexdigest()

    # module_closure_digest & plan_cache respect python_version and explicit asset_rels
    d_py39 = CACHE.module_closure_digest(
        repo,
        target,
        tests,
        asset_rels=assets,
        mutmut_version="3.8.0",
        python_version="3.9",
    )
    d_py310 = CACHE.module_closure_digest(
        repo,
        target,
        tests,
        asset_rels=assets,
        mutmut_version="3.8.0",
        python_version="3.10",
    )
    d_no_assets = CACHE.module_closure_digest(
        repo,
        target,
        tests,
        asset_rels=(),
        mutmut_version="3.8.0",
        python_version="3.9",
    )
    assert d_py39 != d_py310
    assert d_py39 != d_no_assets

    plan_py39 = CACHE.plan_cache(
        repo,
        tmp_path / ".cache",
        (target,),
        tests,
        asset_rels=assets,
        mutmut_version="3.8.0",
        python_version="3.9",
    )
    plan_py310 = CACHE.plan_cache(
        repo,
        tmp_path / ".cache",
        (target,),
        tests,
        asset_rels=assets,
        mutmut_version="3.8.0",
        python_version="3.10",
    )
    assert plan_py39.digests[target] == d_py39
    assert plan_py310.digests[target] == d_py310

    # plan_cache memoizes shared file reads across multiple targets
    read_counts: dict[str, int] = {}
    orig_read_bytes = Path.read_bytes

    def _counting_read_bytes(self: Path) -> bytes:
        read_counts[self.name] = read_counts.get(self.name, 0) + 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _counting_read_bytes)
    CACHE.plan_cache(
        repo,
        tmp_path / ".cache",
        ("ci-skills/lib/python/core/leaf.py", "ci-skills/lib/python/core/consumer.py"),
        tests,
        asset_rels=assets,
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    assert read_counts["environment.yml"] == 1
    assert read_counts["test_consumer.py"] == 1
    monkeypatch.undo()

    # Default pyproject.toml lookup must match exact lowercase filename (even on case-insensitive FS)
    orig_is_file = Path.is_file

    def _case_sensitive_is_file(self: Path) -> bool:
        if not orig_is_file(self):
            return False
        try:
            return self.name in os.listdir(self.parent)
        except OSError:
            return False

    monkeypatch.setattr(Path, "is_file", _case_sensitive_is_file)
    d_default_assets = CACHE.module_closure_digest(
        repo,
        target,
        tests,
        mutmut_version="3.8.0",
        python_version="3.9",
    )
    p_default_assets = CACHE.plan_cache(
        repo,
        tmp_path / ".cache-cs",
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.9",
    )
    assert d_default_assets != d_no_assets
    assert p_default_assets.digests[target] == d_default_assets
    monkeypatch.undo()

    # Repo without pyproject.toml resolves empty default assets instead of failing
    no_pyproject = tmp_path / "no-pyproject-digest"
    (no_pyproject / "ci-skills" / "lib").mkdir(parents=True)
    (no_pyproject / "tests").mkdir(parents=True)
    (no_pyproject / "environment.yml").write_text("name: min\n", encoding="utf-8")
    (no_pyproject / "ci-skills" / "lib" / "m.py").write_text(
        "A = 1\n", encoding="utf-8"
    )
    (no_pyproject / "tests" / "test_m.py").write_text(
        "def test_a(): pass\n", encoding="utf-8"
    )
    d_bare = CACHE.module_closure_digest(
        no_pyproject,
        "ci-skills/lib/m.py",
        ("tests/test_m.py",),
        env_files=("environment.yml",),
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    p_bare = CACHE.plan_cache(
        no_pyproject,
        tmp_path / ".cache-bare",
        ("ci-skills/lib/m.py",),
        ("tests/test_m.py",),
        env_files=("environment.yml",),
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    assert p_bare.digests["ci-skills/lib/m.py"] == d_bare

    # cache_entry_path preserves case, replaces slashes with __, and slices 16 hex chars
    digest_hex = "0123456789abcdef" + "f" * 48
    assert (
        CACHE.cache_entry_path(tmp_path / ".c", "ci-skills/lib/MyMod.py", digest_hex)
        == tmp_path / ".c" / "ci-skills__lib__MyMod.py-0123456789abcdef.json"
    )

    # module_to_selector strips configured MUTMUT_SOURCE_ROOT prefix (not suffix)
    monkeypatch.setattr(CACHE, "MUTMUT_SOURCE_ROOT", Path("tools"))
    assert (
        CACHE.module_to_selector("tools/ci_required_result.py")
        == "ci_required_result.*"
    )


def test_cache_hit_validation_and_record_result_overwrite_and_timestamp(
    tmp_path: Path,
) -> None:
    """Cache validation rejects non-mappings, non-int counts, and tampered failure fields."""
    nested_cache = tmp_path / "deep" / "nested" / ".cache"
    module = "ci-skills/lib/python/core/leaf.py"
    digest = "a" * 64

    first = CACHE.record_result(
        nested_cache,
        module=module,
        closure_digest=digest,
        counts=CACHE.ModuleMutationCounts(killed=3),
    )
    assert first is not None and first.is_file()
    payload = json.loads(first.read_text(encoding="utf-8"))
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
        str(payload["recorded_at"]),
    )

    # Overwriting an existing cache proof replaces it atomically
    second = CACHE.record_result(
        nested_cache,
        module=module,
        closure_digest=digest,
        counts=CACHE.ModuleMutationCounts(killed=7),
    )
    assert second == first
    assert json.loads(first.read_text(encoding="utf-8"))["killed"] == 7
    assert CACHE._is_valid_cache_hit(first, module, digest)

    # Non-mapping JSON fails closed
    first.write_text("[]\n", encoding="utf-8")
    assert not CACHE._is_valid_cache_hit(first, module, digest)

    # Boolean / string counts fail closed (`type(value) is int`)
    base_record = {
        "schema_version": CACHE.CACHE_SCHEMA_VERSION,
        "module": module,
        "closure_digest": digest,
        "status": "PASS",
        "killed": 5,
        "survived": 0,
        "timeout": 0,
        "suspicious": 0,
        "unchecked": 0,
    }
    for bad_killed in (True, "5"):
        tampered = {**base_record, "killed": bad_killed}
        first.write_text(json.dumps(tampered), encoding="utf-8")
        assert not CACHE._is_valid_cache_hit(first, module, digest)

    # Non-zero timeout, suspicious, or unchecked each invalidate the cache hit
    for field in ("timeout", "suspicious", "unchecked"):
        tampered = {**base_record, field: 1}
        first.write_text(json.dumps(tampered), encoding="utf-8")
        assert not CACHE._is_valid_cache_hit(first, module, digest)


def test_parse_mutmut_results_all_outcomes_banners_and_malformed_lines(
    tmp_path: Path,
) -> None:
    """Parser skips blank/banner lines, fails on malformed lines, and counts all buckets."""
    repo = _seed_mini_repo(tmp_path)
    results_text = (
        "\n"
        "Legend\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_1: killed\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_2: caught by type check\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_3: survived\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_4: survived\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_5: timeout\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_6: timeout\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_7: skipped\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_8: skipped\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_9: not checked\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_10: not_checked\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_11: no tests\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_12: no_tests\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_13: segfault\n"
        "    ci-skills.lib.python.core.leaf.x_a__mutmut_14: interrupted\n"
        "    ci-skills.lib.python.core.x_tag__mutmut_1: killed\n"
    )
    parsed = CACHE.parse_mutmut_results(results_text, repo)
    leaf = parsed["ci-skills/lib/python/core/leaf.py"]
    assert leaf == CACHE.ModuleMutationCounts(
        killed=2,
        survived=2,
        timeout=2,
        suspicious=2,
        unchecked=4,
        skipped=2,
    )
    assert parsed[
        "ci-skills/lib/python/core/__init__.py"
    ] == CACHE.ModuleMutationCounts(killed=1)

    for bad_line in (
        "ci-skills.lib.python.core.leaf.x_val__mutmut_1",
        "unexpected: status",
    ):
        with pytest.raises(
            CACHE.MutationCacheError, match=r"^unparseable_mutant_line:"
        ):
            CACHE.parse_mutmut_results(bad_line + "\n", repo)


def test_pruning_zero_cap_bounds_and_concurrent_unlink_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pruning accepts max_entries=0, rejects negatives, avoids unnecessary stat, tolerates races."""
    with pytest.raises(CACHE.MutationCacheError, match=r"^invalid_max_entries$"):
        CACHE._evict_over_cap([], -1)
    with pytest.raises(CACHE.MutationCacheError, match=r"^invalid_max_entries$"):
        CACHE.prune_cache(tmp_path / "missing", set(), max_entries=-1)
    with pytest.raises(CACHE.MutationCacheError, match=r"^invalid_max_entries$"):
        CACHE.prune_cache_cap(tmp_path / "missing", max_entries=-1)

    # len(entries) == max_entries returns early without calling stat() on entries
    assert CACHE._evict_over_cap([tmp_path / "nonexistent.json"], max_entries=1) == []

    # max_entries=0 evicts all entries across _evict_over_cap, prune_cache, prune_cache_cap
    d1 = tmp_path / "cap0-a"
    d1.mkdir()
    f1 = d1 / "one.json"
    f1.write_text("{}\n", encoding="utf-8")
    assert CACHE._evict_over_cap([f1], max_entries=0) == ["one.json"]

    d2 = tmp_path / "cap0-b"
    d2.mkdir()
    f2 = d2 / "two.json"
    f2.write_text("{}\n", encoding="utf-8")
    assert CACHE.prune_cache(d2, {f2}, max_entries=0) == ("two.json",)

    d3 = tmp_path / "cap0-c"
    d3.mkdir()
    f3 = d3 / "three.json"
    f3.write_text("{}\n", encoding="utf-8")
    assert CACHE.prune_cache_cap(d3, max_entries=0) == ("three.json",)

    # Concurrent removal before unlink() succeeds because missing_ok=True is passed
    race_dir = tmp_path / "race-cache"
    race_dir.mkdir()
    stale = race_dir / "stale.json"
    keep_a = race_dir / "keep_a.json"
    keep_b = race_dir / "keep_b.json"
    for idx, entry in enumerate((stale, keep_a, keep_b), start=1):
        entry.write_text("{}\n", encoding="utf-8")
        os.utime(entry, (1_000_000_000 + idx, 1_000_000_000 + idx))

    orig_unlink = Path.unlink

    def _racy_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self.name in {"stale.json", "keep_a.json"} and self.exists():
            orig_unlink(self)
        orig_unlink(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "unlink", _racy_unlink)
    removed = CACHE.prune_cache(race_dir, {keep_a, keep_b}, max_entries=1)
    assert removed == ("keep_a.json", "stale.json")


def test_parse_plan_document_and_record_from_plan_edge_cases(tmp_path: Path) -> None:
    """Plan validation fails closed with exact codes and record_from_plan preserves tools__."""
    repo = _seed_mini_repo(tmp_path)
    missing_plan = tmp_path / "missing-plan.json"
    with pytest.raises(
        CACHE.MutationCacheError,
        match=rf"^plan_unreadable:{re.escape(str(missing_plan))}$",
    ):
        CACHE._parse_plan_document(missing_plan)

    cases: tuple[tuple[str, object, str], ...] = (
        ("not-obj", [], "plan_not_object"),
        ("bad-ver", {"schema_version": "9.9"}, "plan_schema_version_mismatch"),
        (
            "digests-str",
            {
                "schema_version": CACHE.CACHE_SCHEMA_VERSION,
                "digests": "bad",
                "uncached": [],
            },
            "plan_digests_invalid",
        ),
        (
            "digests-int-val",
            {
                "schema_version": CACHE.CACHE_SCHEMA_VERSION,
                "digests": {"a.py": 123},
                "uncached": [],
            },
            "plan_digests_invalid",
        ),
        (
            "uncached-str",
            {
                "schema_version": CACHE.CACHE_SCHEMA_VERSION,
                "digests": {},
                "uncached": "bad",
            },
            "plan_uncached_invalid",
        ),
        (
            "uncached-int",
            {
                "schema_version": CACHE.CACHE_SCHEMA_VERSION,
                "digests": {},
                "uncached": [123],
            },
            "plan_uncached_invalid",
        ),
    )
    for name, body, expected_err in cases:
        plan_file = tmp_path / f"plan-{name}.json"
        plan_file.write_text(json.dumps(body), encoding="utf-8")
        with pytest.raises(CACHE.MutationCacheError, match=rf"^{expected_err}$"):
            CACHE._parse_plan_document(plan_file)

    # record_from_plan handles missing digest, missing counts, tools__ preservation, and cap
    cache_dir = tmp_path / ".cache-record"
    cache_dir.mkdir()
    tool_proof = cache_dir / "tools__ci_required_result.py-aaaaaaaaaaaaaaaa.json"
    tool_proof.write_text("{}\n", encoding="utf-8")
    os.utime(tool_proof, (1_000_000_000, 1_000_000_000))

    plan_doc = {
        "schema_version": CACHE.CACHE_SCHEMA_VERSION,
        "digests": {
            "ci-skills/lib/python/core/leaf.py": "b" * 64,
            "ci-skills/lib/python/core/nested/deep.py": "c" * 64,
        },
        "uncached": [
            "ci-skills/lib/python/core/consumer.py",  # digest is None, counts present
            "ci-skills/lib/python/core/leaf.py",  # digest present, counts is None
            "ci-skills/lib/python/core/nested/deep.py",  # clean pass
        ],
    }
    plan_path = tmp_path / "plan-edge.json"
    plan_path.write_text(json.dumps(plan_doc), encoding="utf-8")
    results_path = tmp_path / "results-edge.txt"
    results_path.write_text(
        "    ci-skills.lib.python.core.consumer.x_read__mutmut_1: killed\n"
        "    ci-skills.lib.python.core.nested.deep.x_deep_read__mutmut_1: killed\n",
        encoding="utf-8",
    )

    summary = CACHE.record_from_plan(
        repo, cache_dir, plan_path, results_path, max_entries=10
    )
    assert summary.schema_version == CACHE.CACHE_SCHEMA_VERSION
    assert summary.recorded == ("ci-skills/lib/python/core/nested/deep.py",)
    assert summary.not_recorded == (
        "ci-skills/lib/python/core/consumer.py",
        "ci-skills/lib/python/core/leaf.py",
    )
    assert summary.pruned == ()
    assert tool_proof.is_file()
    assert summary.to_json_dict() == {
        "schema_version": CACHE.CACHE_SCHEMA_VERSION,
        "recorded": ["ci-skills/lib/python/core/nested/deep.py"],
        "not_recorded": [
            "ci-skills/lib/python/core/consumer.py",
            "ci-skills/lib/python/core/leaf.py",
        ],
        "pruned": [],
    }

    # max_entries parameter is forwarded to prune_cache inside record_from_plan
    capped_summary = CACHE.record_from_plan(
        repo, cache_dir, plan_path, results_path, max_entries=1
    )
    assert capped_summary.pruned == (tool_proof.name,)
    assert not tool_proof.exists()


def test_explicit_utf8_encoding_passed_to_all_read_text_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every text read in mutation_cache passes explicit lowercase encoding='utf-8'."""
    repo = _seed_mini_repo(tmp_path)
    cache_dir = tmp_path / ".cache-utf8"
    target = "ci-skills/lib/python/core/consumer.py"
    tests = ("tests/python/test_consumer.py",)

    seen_encodings: list[tuple[str, object]] = []
    orig_read_text = Path.read_text

    def _spy_read_text(
        self: Path,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> str:
        seen_encodings.append((self.name, encoding))
        return orig_read_text(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", _spy_read_text)

    CACHE.load_mutmut_config(repo)
    CACHE.discover_default_targets(repo)
    plan = CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    plan_path = tmp_path / "plan-utf8.json"
    plan_path.write_text(json.dumps(plan.to_json_dict()), encoding="utf-8")
    results_path = tmp_path / "results-utf8.txt"
    results_path.write_text(
        "    ci-skills.lib.python.core.consumer.x_read__mutmut_1: killed\n",
        encoding="utf-8",
    )
    CACHE.record_from_plan(repo, cache_dir, plan_path, results_path)
    # Trigger _is_valid_cache_hit reading the written JSON entry
    hit = CACHE.plan_cache(
        repo,
        cache_dir,
        (target,),
        tests,
        mutmut_version="3.8.0",
        python_version="3.11",
    )
    assert hit.cached == (target,)

    assert seen_encodings
    assert all(enc == "utf-8" for _name, enc in seen_encodings), seen_encodings
    names = {name for name, _enc in seen_encodings}
    assert {
        "pyproject.toml",
        "consumer.py",
        "__init__.py",
        "plan-utf8.json",
        "results-utf8.txt",
    }.issubset(names)
