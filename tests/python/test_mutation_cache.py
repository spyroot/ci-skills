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

import json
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
    import os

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
