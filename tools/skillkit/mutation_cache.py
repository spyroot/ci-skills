"""Content-addressed per-module mutation cache keyed by transitive import closure.

Why this module exists:
    Running ``mutmut`` from scratch across unchanged modules burns 30-350
    minutes per workflow run and triggers duplicate timeouts when PR events or
    weekly schedules re-run identical code. Naively restoring raw ``mutants/``
    state across commits is unsafe because a change in a transitive import,
    ancestor package initializer, runtime asset, or owning test could mask
    surviving mutants.

What this module solves:
    * Derives default mutation ``source_paths``, test selection, and runtime
      ``also_copy`` assets directly from ``pyproject.toml`` ``[tool.mutmut]``.
    * Computes an exact SHA-256 closure digest for each target module covering
      the target bytes, ancestor package ``__init__.py`` files, every
      transitive local ``lib.*`` / ``skillkit.*`` import (including relative
      imports), ``also_copy`` runtime assets, owning tests, ``environment.yml``,
      ``pyproject.toml``, Python minor version, and ``mutmut`` version.
    * Validates cached per-module proofs fail-closed: corrupt JSON, digest
      mismatches, zero-mutant records, surviving mutants, timeouts, suspicious
      or unchecked mutants, or missing ``mutmut`` metadata always miss or raise.
    * Atomically writes verified zero-survivor proofs via
      ``skillkit.atomic_io.write_json_atomic`` and prunes obsolete entries so
      the cache directory stays bounded.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
import tomllib
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Final, Optional

from skillkit.atomic_io import write_json_atomic

CACHE_SCHEMA_VERSION: Final[str] = "1.0"
DEFAULT_ENV_FILES: Final[tuple[str, ...]] = ("environment.yml", "pyproject.toml")
DEFAULT_MAX_CACHE_ENTRIES: Final[int] = 1000
LOCAL_IMPORT_ROOTS: Final[tuple[tuple[str, str], ...]] = (
    ("lib", "ci-skills/lib"),
    ("skillkit", "tools/skillkit"),
)
MUTMUT_SOURCE_ROOT: Final[Path] = Path("src")
_EXCLUDED_ASSET_PARTS: Final[frozenset[str]] = frozenset(
    {"__pycache__", ".git", ".cache", "mutants", "reports"}
)
_MUTANT_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*([A-Za-z0-9_.-]+)\.(?:x_|x\u01c1)[^:\s]+__mutmut_\d+\s*:\s*([a-z][a-z _-]*)\s*$"
)
_PASS_STATUS: Final[str] = "PASS"


class MutationCacheError(ValueError):
    """Raised when a mutation target, closure, plan, or result cannot be trusted."""


class MutantOutcome(StrEnum):
    """Normalized per-mutant outcome buckets recognized by the mutation cache.

    .. attribute :: KILLED
        :type: str

        Mutant killed by tests or caught by type check.

    .. attribute :: SURVIVED
        :type: str

        Mutant survived the test suite.

    .. attribute :: TIMEOUT
        :type: str

        Mutant timed out while executing tests.

    .. attribute :: SUSPICIOUS
        :type: str

        Mutant was suspicious, segfaulted, or interrupted.

    .. attribute :: UNCHECKED
        :type: str

        Mutant was ``not checked`` or had ``no tests``.

    .. attribute :: SKIPPED
        :type: str

        Mutant was explicitly skipped via pragma.
    """

    KILLED = "killed"
    SURVIVED = "survived"
    TIMEOUT = "timeout"
    SUSPICIOUS = "suspicious"
    UNCHECKED = "unchecked"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class MutmutConfig:
    """Authoritative mutation configuration loaded from ``pyproject.toml``.

    .. attribute :: source_paths
        :type: tuple[str, ...]

        Source roots declared under ``[tool.mutmut].source_paths``.

    .. attribute :: test_paths
        :type: tuple[str, ...]

        Test roots derived from ``pytest_add_cli_args_test_selection``.

    .. attribute :: also_copy
        :type: tuple[str, ...]

        Runtime assets declared under ``[tool.mutmut].also_copy``.
    """

    source_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    also_copy: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ModuleMutationCounts:
    """Aggregated mutant outcomes for one Python module.

    .. attribute :: killed
        :type: int

        Mutants killed by tests or type checker.

    .. attribute :: survived
        :type: int

        Mutants that survived tests.

    .. attribute :: timeout
        :type: int

        Mutants that timed out.

    .. attribute :: suspicious
        :type: int

        Suspicious, segfaulted, or interrupted mutants.

    .. attribute :: unchecked
        :type: int

        Mutants marked ``not checked`` or ``no tests``.

    .. attribute :: skipped
        :type: int

        Mutants skipped via explicit pragma.
    """

    killed: int = 0
    survived: int = 0
    timeout: int = 0
    suspicious: int = 0
    unchecked: int = 0
    skipped: int = 0

    @property
    def is_clean_pass(self) -> bool:
        """Return ``True`` only when mutants ran, at least one died, and none failed."""
        return (
            self.killed > 0
            and self.survived == 0
            and self.timeout == 0
            and self.suspicious == 0
            and self.unchecked == 0
        )


@dataclass(frozen=True, slots=True)
class CachePlan:
    """Classification of mutation target modules into verified hits and misses.

    .. attribute :: schema_version
        :type: str

        Wire format schema version string.

    .. attribute :: cached
        :type: tuple[str, ...]

        Target modules matched by verified cache proofs.

    .. attribute :: uncached
        :type: tuple[str, ...]

        Target modules requiring ``mutmut`` execution.

    .. attribute :: uncached_selectors
        :type: tuple[str, ...]

        ``mutmut`` glob selectors for ``uncached`` modules.

    .. attribute :: digests
        :type: Mapping[str, str]

        Mapping of every evaluated target module to its SHA-256 digest.
    """

    schema_version: str
    cached: tuple[str, ...]
    uncached: tuple[str, ...]
    uncached_selectors: tuple[str, ...]
    digests: Mapping[str, str]

    def to_json_dict(self) -> dict[str, object]:
        """Serialize the cache plan into a JSON-compatible dictionary.

        :returns: Dictionary matching the cache plan wire format.
        """
        return {
            "schema_version": self.schema_version,
            "cached": list(self.cached),
            "uncached": list(self.uncached),
            "uncached_selectors": list(self.uncached_selectors),
            "digests": dict(self.digests),
        }


@dataclass(frozen=True, slots=True)
class RecordSummary:
    """Outcome summary emitted after recording results and pruning stale entries.

    .. attribute :: schema_version
        :type: str

        Wire format schema version string.

    .. attribute :: recorded
        :type: tuple[str, ...]

        Modules written to cache as verified clean passes.

    .. attribute :: not_recorded
        :type: tuple[str, ...]

        Modules omitted from cache because they did not pass cleanly.

    .. attribute :: pruned
        :type: tuple[str, ...]

        Obsolete or excess cache filenames removed during pruning.
    """

    schema_version: str
    recorded: tuple[str, ...]
    not_recorded: tuple[str, ...]
    pruned: tuple[str, ...]

    def to_json_dict(self) -> dict[str, object]:
        """Serialize the recording summary into a JSON-compatible dictionary.

        :returns: Dictionary matching the cache record wire format.
        """
        return {
            "schema_version": self.schema_version,
            "recorded": list(self.recorded),
            "not_recorded": list(self.not_recorded),
            "pruned": list(self.pruned),
        }


def load_mutmut_config(repo_root: Path) -> MutmutConfig:
    """Load authoritative ``[tool.mutmut]`` settings from ``pyproject.toml``.

    :param repo_root: Repository root containing ``pyproject.toml``.
    :returns: Parsed ``MutmutConfig`` with source paths, test roots, and assets.
    :raises MutationCacheError: If ``pyproject.toml`` cannot be read or lacks valid
        ``[tool.mutmut]`` lists.
    """
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        raise MutationCacheError("pyproject_missing")
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeError) as exc:
        raise MutationCacheError("pyproject_invalid") from exc
    tool_table = data.get("tool")
    mutmut_table = tool_table.get("mutmut") if isinstance(tool_table, Mapping) else None
    if not isinstance(mutmut_table, Mapping):
        raise MutationCacheError("mutmut_config_missing")

    raw_sources = mutmut_table.get("source_paths", [])
    raw_tests = mutmut_table.get("pytest_add_cli_args_test_selection", [])
    raw_copy = mutmut_table.get("also_copy", [])
    if (
        not isinstance(raw_sources, list)
        or not all(isinstance(item, str) for item in raw_sources)
        or not isinstance(raw_tests, list)
        or not all(isinstance(item, str) for item in raw_tests)
        or not isinstance(raw_copy, list)
        or not all(isinstance(item, str) for item in raw_copy)
    ):
        raise MutationCacheError("mutmut_config_invalid_types")

    source_paths = tuple(item.rstrip("/") for item in raw_sources if item.strip())
    test_paths: list[str] = []
    skip_next = False
    for token in raw_tests:
        if skip_next:
            skip_next = False
            continue
        if token in ("--deselect", "-k", "-m", "-c", "--ignore"):
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        cleaned = token.rstrip("/")
        if cleaned:
            test_paths.append(cleaned)
    also_copy = tuple(item.rstrip("/") for item in raw_copy if item.strip())
    return MutmutConfig(
        source_paths=source_paths,
        test_paths=tuple(dict.fromkeys(test_paths)),
        also_copy=also_copy,
    )


def _runtime_versions(
    *,
    mutmut_version: Optional[str] = None,
    python_version: Optional[str] = None,
) -> tuple[str, str]:
    """Resolve Python minor version and installed ``mutmut`` version fail-closed.

    :param mutmut_version: Explicit ``mutmut`` version override for tests.
    :param python_version: Explicit Python version override for tests.
    :returns: Tuple of ``(python_version, mutmut_version)``.
    :raises MutationCacheError: If ``mutmut`` is not installed and no explicit
        version was supplied.
    """
    py_ver = python_version or f"{sys.version_info.major}.{sys.version_info.minor}"
    if mutmut_version is not None:
        return py_ver, mutmut_version
    try:
        return py_ver, version("mutmut")
    except PackageNotFoundError as exc:
        raise MutationCacheError("mutmut_not_installed") from exc


def _resolve_local_module(repo_root: Path, dotted: str) -> Optional[str]:
    """Map an imported ``lib.*`` or ``skillkit.*`` module name to a repo path.

    :param repo_root: Repository root directory.
    :param dotted: Dotted Python module path (for example ``lib.python.core.schema``).
    :returns: Repo-relative POSIX path if the module exists locally, else ``None``.
    """
    parts = dotted.split(".")
    if not parts:
        return None
    for prefix, root_rel in LOCAL_IMPORT_ROOTS:
        if parts[0] != prefix:
            continue
        subparts = parts[1:]
        base = repo_root / root_rel
        if not subparts:
            init_file = base / "__init__.py"
            return (
                init_file.relative_to(repo_root).as_posix()
                if init_file.is_file()
                else None
            )
        candidate_py = base.joinpath(*subparts).with_suffix(".py")
        if candidate_py.is_file():
            return candidate_py.relative_to(repo_root).as_posix()
        candidate_pkg = base.joinpath(*subparts, "__init__.py")
        if candidate_pkg.is_file():
            return candidate_pkg.relative_to(repo_root).as_posix()
    return None


def _resolve_mutant_module(repo_root: Path, dotted: str) -> Optional[str]:
    """Map a dotted mutant module prefix back to a repo-relative Python file.

    Supports both full ``mutmut`` prefixes derived from ``source_paths`` (for
    example ``ci-skills.lib.python.core.schema``) and local import roots (for
    example ``lib.python.core.schema``).

    :param repo_root: Repository root directory.
    :param dotted: Dotted module prefix extracted from a ``mutmut`` key.
    :returns: Repo-relative POSIX path if found locally, else ``None``.
    """
    parts = [part for part in dotted.split(".") if part]
    if parts:
        candidate_py = repo_root.joinpath(*parts).with_suffix(".py")
        if candidate_py.is_file():
            return candidate_py.relative_to(repo_root).as_posix()
        candidate_pkg = repo_root.joinpath(*parts, "__init__.py")
        if candidate_pkg.is_file():
            return candidate_pkg.relative_to(repo_root).as_posix()
    return _resolve_local_module(repo_root, dotted)


def _ancestor_package_inits(repo_root: Path, rel_posix: str) -> tuple[str, ...]:
    """Collect existing ancestor ``__init__.py`` files executed when importing a module.

    :param repo_root: Repository root directory.
    :param rel_posix: Repo-relative POSIX path of a Python module.
    :returns: Ordered repo-relative POSIX paths of parent package ``__init__.py`` files.
    """
    found: list[str] = []
    for _prefix, root_rel in LOCAL_IMPORT_ROOTS:
        root_dir = repo_root / root_rel
        root_prefix = f"{root_rel}/"
        if not rel_posix.startswith(root_prefix):
            continue
        current_dir = (repo_root / rel_posix).parent
        while current_dir != repo_root and (
            current_dir == root_dir or root_dir in current_dir.parents
        ):
            init_file = current_dir / "__init__.py"
            if init_file.is_file():
                init_rel = init_file.relative_to(repo_root).as_posix()
                if init_rel != rel_posix:
                    found.append(init_rel)
            if current_dir == root_dir:
                break
            current_dir = current_dir.parent
    return tuple(dict.fromkeys(found))


def _package_prefix_for(rel_posix: str) -> Optional[str]:
    """Return the dotted local package name for a repo-relative Python module.

    :param rel_posix: Repo-relative POSIX path of the importing module.
    :returns: Dotted local package path (for example ``lib.python.core``), or
        ``None`` if the file is outside known local import roots.
    """
    for prefix, root_rel in LOCAL_IMPORT_ROOTS:
        root_prefix = f"{root_rel}/"
        if not (rel_posix.startswith(root_prefix) and rel_posix.endswith(".py")):
            continue
        sub = rel_posix[len(root_prefix) : -3].replace("/", ".")
        if sub == "__init__":
            return prefix
        if sub.endswith(".__init__"):
            return f"{prefix}.{sub[:-9]}"
        parent = sub.rpartition(".")[0]
        return f"{prefix}.{parent}" if parent else prefix
    return None


def _imported_modules(source_path: Path, rel_posix: str) -> tuple[str, ...]:
    """Extract dotted local module candidates imported by one Python file.

    :param source_path: Absolute path to the Python source file.
    :param rel_posix: Repo-relative POSIX path for diagnostics.
    :returns: Ordered unique dotted module names referenced in imports.
    :raises MutationCacheError: If the file cannot be read or parsed as Python.
    """
    try:
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=rel_posix)
    except (OSError, SyntaxError, UnicodeError) as exc:
        raise MutationCacheError(f"unparseable_module:{rel_posix}") from exc
    pkg_prefix = _package_prefix_for(rel_posix)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                base_mod = node.module
            elif node.level > 0 and pkg_prefix is not None:
                pkg_parts = pkg_prefix.split(".")
                up = node.level - 1
                if up >= len(pkg_parts):
                    continue
                anchor = ".".join(pkg_parts[: len(pkg_parts) - up])
                base_mod = f"{anchor}.{node.module}" if node.module else anchor
            else:
                continue
            found.append(base_mod)
            for alias in node.names:
                if alias.name != "*":
                    found.append(f"{base_mod}.{alias.name}")
    return tuple(dict.fromkeys(found))


def discover_local_closure(repo_root: Path, target_rel: str) -> tuple[str, ...]:
    """Discover a target module, ancestor package inits, and transitive local imports.

    :param repo_root: Repository root directory.
    :param target_rel: Repo-relative POSIX path to the target Python file.
    :returns: Sorted tuple of repo-relative POSIX paths in the local closure.
    :raises MutationCacheError: If the target is missing or any local import fails parsing.
    """  # noqa: DOC503 - _imported_modules propagates MutationCacheError.
    target_path = repo_root / target_rel
    if not target_path.is_file():
        raise MutationCacheError(f"target_missing:{target_rel}")
    visited: set[str] = set()
    queue: deque[str] = deque([Path(target_rel).as_posix()])
    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        for init_rel in _ancestor_package_inits(repo_root, current):
            if init_rel not in visited:
                queue.append(init_rel)
        for dotted in _imported_modules(repo_root / current, current):
            resolved = _resolve_local_module(repo_root, dotted)
            if resolved is not None and resolved not in visited:
                queue.append(resolved)
    return tuple(sorted(visited))


def _has_mutable_statements(path: Path) -> bool:
    """Return ``True`` when a Python file contains executable code beyond a docstring.

    :param path: Python file path to inspect.
    :returns: ``True`` if AST contains any statement other than a module docstring.
    :raises MutationCacheError: If the file cannot be read or parsed.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeError) as exc:
        raise MutationCacheError(f"unparseable_module:{path.name}") from exc
    body = tree.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    return bool(body)


def discover_default_targets(
    repo_root: Path, source_paths: Optional[Sequence[str]] = None
) -> tuple[str, ...]:
    """Discover mutable Python targets from ``pyproject.toml`` ``source_paths``.

    Includes non-empty ``__init__.py`` files that contain executable code or
    exports while skipping empty namespace initializers that produce zero mutants.

    :param repo_root: Repository root directory.
    :param source_paths: Optional explicit source directories/files; defaults to
        ``[tool.mutmut].source_paths`` in ``pyproject.toml``.
    :returns: Sorted tuple of repo-relative POSIX target paths.
    :raises MutationCacheError: If ``pyproject.toml`` is unreadable or a target
        file cannot be parsed.
    """  # noqa: DOC502 - load_mutmut_config and _has_mutable_statements propagate MutationCacheError.
    roots = (
        tuple(source_paths)
        if source_paths is not None
        else load_mutmut_config(repo_root).source_paths
    )
    targets: set[str] = set()
    for rel in roots:
        candidate = repo_root / rel
        if candidate.is_file() and candidate.suffix == ".py":
            if candidate.name != "__init__.py" or _has_mutable_statements(candidate):
                targets.add(candidate.relative_to(repo_root).as_posix())
        elif candidate.is_dir():
            for path in sorted(candidate.rglob("*.py")):
                rel_path = path.relative_to(repo_root)
                if any(part in _EXCLUDED_ASSET_PARTS for part in rel_path.parts):
                    continue
                if path.name != "__init__.py" or _has_mutable_statements(path):
                    targets.add(rel_path.as_posix())
    return tuple(sorted(targets))


def discover_default_tests(
    repo_root: Path, test_paths: Optional[Sequence[str]] = None
) -> tuple[str, ...]:
    """Discover Python test files declared in ``pyproject.toml`` ``[tool.mutmut]``.

    :param repo_root: Repository root directory.
    :param test_paths: Optional explicit test paths; defaults to ``[tool.mutmut]``
        test selection roots.
    :returns: Sorted tuple of repo-relative POSIX Python test file paths.
    :raises MutationCacheError: If ``pyproject.toml`` cannot be loaded.
    """  # noqa: DOC502 - load_mutmut_config propagates MutationCacheError.
    roots = (
        tuple(test_paths)
        if test_paths is not None
        else load_mutmut_config(repo_root).test_paths
    )
    found: set[str] = set()
    for rel in roots:
        candidate = repo_root / rel
        if candidate.is_file():
            found.add(candidate.relative_to(repo_root).as_posix())
        elif candidate.is_dir():
            for path in sorted(candidate.rglob("*.py")):
                rel_path = path.relative_to(repo_root)
                if any(part in _EXCLUDED_ASSET_PARTS for part in rel_path.parts):
                    continue
                found.add(rel_path.as_posix())
    return tuple(sorted(found))


def discover_also_copy_files(
    repo_root: Path, also_copy: Optional[Sequence[str]] = None
) -> tuple[str, ...]:
    """Expand ``[tool.mutmut].also_copy`` and auto-copied ``tests/`` data files.

    ``mutmut`` copies the entire ``tests/`` directory into its sandbox in
    addition to ``also_copy``, so non-Python test fixtures and receipts under
    ``tests/`` are hashed alongside ``also_copy`` assets.

    :param repo_root: Repository root directory.
    :param also_copy: Optional explicit list of asset paths; defaults to
        ``[tool.mutmut].also_copy`` in ``pyproject.toml`` plus ``tests``.
    :returns: Sorted tuple of existing repo-relative POSIX asset file paths.
    :raises MutationCacheError: If ``pyproject.toml`` cannot be loaded when
        ``also_copy`` is omitted.
    """  # noqa: DOC502 - load_mutmut_config propagates MutationCacheError.
    entries = (
        tuple(also_copy)
        if also_copy is not None
        else (*load_mutmut_config(repo_root).also_copy, "tests")
    )
    found: set[str] = set()
    for rel in entries:
        candidate = repo_root / rel
        if candidate.is_file():
            found.add(candidate.relative_to(repo_root).as_posix())
        elif candidate.is_dir():
            for path in sorted(candidate.rglob("*")):
                if not path.is_file() or path.suffix == ".pyc":
                    continue
                rel_path = path.relative_to(repo_root)
                if any(part in _EXCLUDED_ASSET_PARTS for part in rel_path.parts):
                    continue
                found.add(rel_path.as_posix())
    return tuple(sorted(found))


def _file_digest_entry(
    repo_root: Path, rel_path: str, file_hash_cache: Optional[dict[str, bytes]] = None
) -> bytes:
    """Return one formatted ``rel_path:size:sha256\\n`` digest record, memoized if requested.

    :param repo_root: Repository root directory.
    :param rel_path: Repo-relative POSIX path to hash.
    :param file_hash_cache: Optional shared per-plan memoization dictionary.
    :returns: Encoded UTF-8 digest line for ``rel_path``.
    :raises MutationCacheError: If ``rel_path`` does not exist as a regular file.
    """
    if file_hash_cache is not None and rel_path in file_hash_cache:
        return file_hash_cache[rel_path]
    full = repo_root / rel_path
    if not full.is_file():
        raise MutationCacheError(f"input_missing:{rel_path}")
    payload = full.read_bytes()
    entry = (
        f"{rel_path}:{len(payload)}:{hashlib.sha256(payload).hexdigest()}\n".encode()
    )
    if file_hash_cache is not None:
        file_hash_cache[rel_path] = entry
    return entry


def _compute_closure_digest(
    repo_root: Path,
    target_rel: str,
    ordered_tests: tuple[str, ...],
    ordered_env: tuple[str, ...],
    resolved_assets: tuple[str, ...],
    *,
    py_ver: str,
    mut_ver: str,
    file_hash_cache: Optional[dict[str, bytes]] = None,
) -> str:
    """Compute one module closure digest using pre-resolved shared inputs.

    :param repo_root: Repository root directory.
    :param target_rel: Repo-relative POSIX path of the mutated module.
    :param ordered_tests: Sorted unique test paths.
    :param ordered_env: Sorted unique environment/config paths.
    :param resolved_assets: Sorted unique runtime asset paths.
    :param py_ver: Python ``major.minor`` version string.
    :param mut_ver: Installed ``mutmut`` version string.
    :param file_hash_cache: Optional shared per-file digest cache.
    :returns: 64-character lowercase hexadecimal SHA-256 digest.
    """
    closure = discover_local_closure(repo_root, target_rel)
    hasher = hashlib.sha256()
    hasher.update(f"schema={CACHE_SCHEMA_VERSION}\n".encode())
    hasher.update(f"python={py_ver}\nmutmut={mut_ver}\n".encode())
    hasher.update(f"target={Path(target_rel).as_posix()}\n".encode())
    for group_name, rel_paths in (
        ("env", ordered_env),
        ("closure", closure),
        ("assets", resolved_assets),
        ("tests", ordered_tests),
    ):
        hasher.update(f"[{group_name}]\n".encode())
        for rel_path in rel_paths:
            hasher.update(_file_digest_entry(repo_root, rel_path, file_hash_cache))
    return hasher.hexdigest()


def module_closure_digest(
    repo_root: Path,
    target_rel: str,
    test_rels: Sequence[str],
    *,
    env_files: Sequence[str] = DEFAULT_ENV_FILES,
    asset_rels: Optional[Sequence[str]] = None,
    mutmut_version: Optional[str] = None,
    python_version: Optional[str] = None,
) -> str:
    """Compute a deterministic SHA-256 over a module's mutation inputs.

    :param repo_root: Repository root directory.
    :param target_rel: Repo-relative POSIX path of the mutated module.
    :param test_rels: Repo-relative POSIX paths of tests exercising the module.
    :param env_files: Repository environment/configuration files affecting execution.
    :param asset_rels: Optional runtime asset files (defaults to ``[tool.mutmut]``
        ``also_copy`` entries when present in ``pyproject.toml``).
    :param mutmut_version: Optional explicit ``mutmut`` version string.
    :param python_version: Optional explicit Python version string.
    :returns: 64-character lowercase hexadecimal SHA-256 digest.
    :raises MutationCacheError: If any target, import, asset, test, env file, or
        ``mutmut`` version is missing.
    """  # noqa: DOC502 - _runtime_versions and _compute_closure_digest propagate MutationCacheError.
    py_ver, mut_ver = _runtime_versions(
        mutmut_version=mutmut_version, python_version=python_version
    )
    if asset_rels is None:
        resolved_assets = (
            discover_also_copy_files(repo_root)
            if (repo_root / "pyproject.toml").is_file()
            else ()
        )
    else:
        resolved_assets = tuple(sorted({Path(item).as_posix() for item in asset_rels}))
    ordered_tests = tuple(sorted({Path(item).as_posix() for item in test_rels}))
    ordered_env = tuple(sorted({Path(item).as_posix() for item in env_files}))
    return _compute_closure_digest(
        repo_root,
        target_rel,
        ordered_tests,
        ordered_env,
        resolved_assets,
        py_ver=py_ver,
        mut_ver=mut_ver,
    )


def cache_entry_path(cache_dir: Path, module_rel: str, closure_digest: str) -> Path:
    """Derive a deterministic cache filename for one module and closure digest.

    :param cache_dir: Directory storing per-module mutation cache entries.
    :param module_rel: Repo-relative POSIX path of the target module.
    :param closure_digest: Full 64-char SHA-256 closure digest.
    :returns: Cache entry JSON file path inside ``cache_dir``.
    """
    slug = re.sub(r"[^A-Za-z0-9._-]+", "__", Path(module_rel).as_posix())
    return cache_dir / f"{slug}-{closure_digest[:16]}.json"


def _is_valid_cache_hit(entry_path: Path, module_rel: str, closure_digest: str) -> bool:
    """Verify one cached per-module proof fail-closed before accepting a hit.

    :param entry_path: Expected cache file path for the module and digest.
    :param module_rel: Repo-relative POSIX path of the module.
    :param closure_digest: Expected 64-char SHA-256 closure digest.
    :returns: ``True`` only when the entry proves a clean zero-survivor pass
        matching the exact module and closure digest.
    """
    if not entry_path.is_file():
        return False
    try:
        data = json.loads(entry_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, Mapping):
        return False
    counts_raw = {
        outcome: data.get(outcome.value)
        for outcome in (
            MutantOutcome.KILLED,
            MutantOutcome.SURVIVED,
            MutantOutcome.TIMEOUT,
            MutantOutcome.SUSPICIOUS,
            MutantOutcome.UNCHECKED,
        )
    }
    if not all(type(value) is int for value in counts_raw.values()):
        return False
    counts = ModuleMutationCounts(
        killed=counts_raw[MutantOutcome.KILLED],
        survived=counts_raw[MutantOutcome.SURVIVED],
        timeout=counts_raw[MutantOutcome.TIMEOUT],
        suspicious=counts_raw[MutantOutcome.SUSPICIOUS],
        unchecked=counts_raw[MutantOutcome.UNCHECKED],
    )
    return (
        data.get("schema_version") == CACHE_SCHEMA_VERSION
        and data.get("module") == Path(module_rel).as_posix()
        and data.get("closure_digest") == closure_digest
        and data.get("status") == _PASS_STATUS
        and counts.is_clean_pass
    )


def module_to_selector(module_rel: str) -> str:
    """Convert a repo-relative module path into a ``mutmut run`` glob selector.

    Matches ``mutmut.utils.format_utils.get_mutant_name`` for repository paths
    under ``source_paths`` (for example ``ci-skills/lib/python/core/schema.py``
    becomes ``ci-skills.lib.python.core.schema.*``).

    :param module_rel: Repo-relative POSIX path (for example
        ``ci-skills/lib/python/core/schema.py``).
    :returns: ``mutmut`` selector matching all mutants in that module.
    :raises MutationCacheError: If the path does not sit under a known import root.
    """
    posix = Path(module_rel).as_posix()
    valid_roots = (*(root_rel for _prefix, root_rel in LOCAL_IMPORT_ROOTS), "tools")
    source_prefix = f"{MUTMUT_SOURCE_ROOT.as_posix()}."
    for root_rel in valid_roots:
        root_prefix = f"{root_rel}/"
        if posix.startswith(root_prefix) and posix.endswith(".py"):
            dotted = posix[:-3].replace("/", ".").removeprefix(source_prefix)
            if dotted.endswith(".__init__"):
                return f"{dotted[:-9]}.x*"
            return f"{dotted}.*"
    raise MutationCacheError(f"unsupported_module_root:{module_rel}")


def plan_cache(
    repo_root: Path,
    cache_dir: Path,
    target_rels: Sequence[str],
    test_rels: Sequence[str],
    *,
    env_files: Sequence[str] = DEFAULT_ENV_FILES,
    asset_rels: Optional[Sequence[str]] = None,
    mutmut_version: Optional[str] = None,
    python_version: Optional[str] = None,
) -> CachePlan:
    """Split target modules into verified cache hits and uncached misses.

    :param repo_root: Repository root directory.
    :param cache_dir: Directory containing previously recorded cache proofs.
    :param target_rels: Target Python modules to evaluate.
    :param test_rels: Test files exercising those target modules.
    :param env_files: Repository environment/configuration files.
    :param asset_rels: Optional runtime asset paths to include in digests.
    :param mutmut_version: Optional explicit ``mutmut`` version string.
    :param python_version: Optional explicit Python version string.
    :returns: ``CachePlan`` with cached modules, uncached modules, selectors,
        and per-module digests.
    :raises MutationCacheError: If any target, import, asset, test, or selector
        cannot be resolved.
    """  # noqa: DOC502 - module_closure_digest and module_to_selector propagate MutationCacheError.
    py_ver, mut_ver = _runtime_versions(
        mutmut_version=mutmut_version, python_version=python_version
    )
    if asset_rels is None:
        resolved_assets = (
            discover_also_copy_files(repo_root)
            if (repo_root / "pyproject.toml").is_file()
            else ()
        )
    else:
        resolved_assets = tuple(sorted({Path(item).as_posix() for item in asset_rels}))
    ordered_tests = tuple(sorted({Path(item).as_posix() for item in test_rels}))
    ordered_env = tuple(sorted({Path(item).as_posix() for item in env_files}))
    file_hash_cache: dict[str, bytes] = {}
    cached: list[str] = []
    uncached: list[str] = []
    uncached_selectors: list[str] = []
    digests: dict[str, str] = {}
    for target in target_rels:
        normalized = Path(target).as_posix()
        digest = _compute_closure_digest(
            repo_root,
            normalized,
            ordered_tests,
            ordered_env,
            resolved_assets,
            py_ver=py_ver,
            mut_ver=mut_ver,
            file_hash_cache=file_hash_cache,
        )
        digests[normalized] = digest
        entry = cache_entry_path(cache_dir, normalized, digest)
        if _is_valid_cache_hit(entry, normalized, digest):
            cached.append(normalized)
        else:
            uncached.append(normalized)
            uncached_selectors.append(module_to_selector(normalized))
    return CachePlan(
        schema_version=CACHE_SCHEMA_VERSION,
        cached=tuple(cached),
        uncached=tuple(uncached),
        uncached_selectors=tuple(uncached_selectors),
        digests=digests,
    )


def parse_mutmut_results(
    results_text: str, repo_root: Path
) -> dict[str, ModuleMutationCounts]:
    """Aggregate ``mutmut results --all true`` lines by repo-relative module path.

    Fails closed on any mutant-like line that does not match the expected
    ``mutmut`` output grammar or cannot be mapped to a local Python module.

    :param results_text: Raw stdout from ``mutmut results --all true``.
    :param repo_root: Repository root used to resolve dotted module names.
    :returns: Mapping from repo-relative POSIX path to ``ModuleMutationCounts``.
    :raises MutationCacheError: If any mutant result line cannot be parsed or
        mapped to a local Python file.
    """
    buckets: dict[str, dict[MutantOutcome, int]] = {}
    for raw_line in results_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        match = _MUTANT_LINE_RE.match(raw_line)
        if not match:
            if "__mutmut_" in stripped or ":" in stripped:
                raise MutationCacheError(f"unparseable_mutant_line:{stripped}")
            continue
        dotted, outcome_text = match.group(1), match.group(2).strip()
        rel_path = _resolve_mutant_module(repo_root, dotted)
        if rel_path is None:
            raise MutationCacheError(f"unresolved_mutant_module:{dotted}")
        bucket = buckets.setdefault(
            rel_path,
            {outcome: 0 for outcome in MutantOutcome},
        )
        if outcome_text in ("killed", "caught by type check"):
            bucket[MutantOutcome.KILLED] += 1
        elif outcome_text == "survived":
            bucket[MutantOutcome.SURVIVED] += 1
        elif outcome_text == "timeout":
            bucket[MutantOutcome.TIMEOUT] += 1
        elif outcome_text == "skipped":
            bucket[MutantOutcome.SKIPPED] += 1
        elif outcome_text in ("not checked", "not_checked", "no tests", "no_tests"):
            bucket[MutantOutcome.UNCHECKED] += 1
        else:
            bucket[MutantOutcome.SUSPICIOUS] += 1
    return {
        rel_path: ModuleMutationCounts(
            killed=counts[MutantOutcome.KILLED],
            survived=counts[MutantOutcome.SURVIVED],
            timeout=counts[MutantOutcome.TIMEOUT],
            suspicious=counts[MutantOutcome.SUSPICIOUS],
            unchecked=counts[MutantOutcome.UNCHECKED],
            skipped=counts[MutantOutcome.SKIPPED],
        )
        for rel_path, counts in buckets.items()
    }


def record_result(
    cache_dir: Path,
    *,
    module: str,
    closure_digest: str,
    counts: ModuleMutationCounts,
) -> Optional[Path]:
    """Atomically write a cache entry only when a module passed with zero survivors.

    :param cache_dir: Cache directory to write into (created if absent).
    :param module: Repo-relative POSIX path of the mutated module.
    :param closure_digest: Exact 64-char SHA-256 closure digest for this run.
    :param counts: Aggregated mutant outcomes for the module.
    :returns: Written cache file path, or ``None`` if the module did not pass cleanly.
    """
    if not counts.is_clean_pass:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    normalized = Path(module).as_posix()
    entry_path = cache_entry_path(cache_dir, normalized, closure_digest)
    record: dict[str, object] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "module": normalized,
        "closure_digest": closure_digest,
        "status": _PASS_STATUS,
        MutantOutcome.KILLED.value: counts.killed,
        MutantOutcome.SURVIVED.value: counts.survived,
        MutantOutcome.TIMEOUT.value: counts.timeout,
        MutantOutcome.SUSPICIOUS.value: counts.suspicious,
        MutantOutcome.UNCHECKED.value: counts.unchecked,
        MutantOutcome.SKIPPED.value: counts.skipped,
        "recorded_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    write_json_atomic(entry_path, record, overwrite=True)
    return entry_path


def _evict_over_cap(entries: Sequence[Path], max_entries: int) -> list[str]:
    """Unlink oldest entries above ``max_entries`` ordered by mtime then filename.

    :param entries: Existing cache entry paths currently retained on disk.
    :param max_entries: Maximum total entries permitted; must be non-negative.
    :returns: Unlinked filenames in eviction order.
    :raises MutationCacheError: If ``max_entries`` is negative.
    """
    if max_entries < 0:
        raise MutationCacheError("invalid_max_entries")
    if len(entries) <= max_entries:
        return []
    by_age = sorted(entries, key=lambda path: (path.stat().st_mtime_ns, path.name))
    removed: list[str] = []
    for extra in by_age[: len(entries) - max_entries]:
        extra.unlink(missing_ok=True)
        removed.append(extra.name)
    return removed


def prune_cache(
    cache_dir: Path,
    active_entries: set[Path],
    *,
    max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
    preserve_prefixes: Sequence[str] = (),
) -> tuple[str, ...]:
    """Remove obsolete cache files and enforce bounded cache directory capacity.

    :param cache_dir: Directory storing per-module JSON cache proofs.
    :param active_entries: Exact file paths referenced by the active cache plan.
    :param max_entries: Maximum total ``.json`` cache entries permitted on disk.
    :param preserve_prefixes: Filename prefixes (such as ``tools__``) preserved
        even when absent from ``active_entries``, still subject to ``max_entries``.
    :returns: Sorted filenames removed from ``cache_dir``.
    :raises MutationCacheError: If ``max_entries`` is negative.
    """
    if max_entries < 0:
        raise MutationCacheError("invalid_max_entries")
    if not cache_dir.is_dir():
        return ()
    removed: list[str] = []
    retained: list[Path] = []
    active_names = {path.name for path in active_entries}
    prefixes = tuple(preserve_prefixes)
    for entry in sorted(cache_dir.glob("*.json")):
        if entry.name in active_names or (prefixes and entry.name.startswith(prefixes)):
            retained.append(entry)
        else:
            entry.unlink(missing_ok=True)
            removed.append(entry.name)
    removed.extend(_evict_over_cap(retained, max_entries))
    return tuple(sorted(removed))


def prune_cache_cap(
    cache_dir: Path,
    *,
    max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
) -> tuple[str, ...]:
    """Enforce bounded capacity on ``cache_dir`` without removing other modules' proofs.

    Used by focused PR mutation jobs whose plan covers only a subset of
    repository modules, so previously cached proofs for untouched modules are
    retained until ``max_entries`` is exceeded.

    :param cache_dir: Directory storing per-module JSON cache proofs.
    :param max_entries: Maximum total ``.json`` cache entries permitted on disk.
    :returns: Sorted filenames evicted from ``cache_dir``.
    :raises MutationCacheError: If ``max_entries`` is negative.
    """
    if max_entries < 0:
        raise MutationCacheError("invalid_max_entries")
    if not cache_dir.is_dir():
        return ()
    entries = sorted(cache_dir.glob("*.json"))
    return tuple(sorted(_evict_over_cap(entries, max_entries)))


def _parse_plan_document(plan_path: Path) -> tuple[dict[str, str], set[str]]:
    """Validate and decode a serialized cache plan JSON document fail-closed.

    :param plan_path: Path to the JSON output emitted by the ``plan`` subcommand.
    :returns: Tuple of ``(digests_by_module, uncached_modules)``.
    :raises MutationCacheError: If the plan file is malformed or has an
        incompatible schema version.
    """
    try:
        raw = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MutationCacheError(f"plan_unreadable:{plan_path}") from exc
    if not isinstance(raw, Mapping):
        raise MutationCacheError("plan_not_object")
    if raw.get("schema_version") != CACHE_SCHEMA_VERSION:
        raise MutationCacheError("plan_schema_version_mismatch")
    digests_raw = raw.get("digests")
    uncached_raw = raw.get("uncached")
    if not isinstance(digests_raw, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in digests_raw.items()
    ):
        raise MutationCacheError("plan_digests_invalid")
    if not isinstance(uncached_raw, list) or not all(
        isinstance(item, str) for item in uncached_raw
    ):
        raise MutationCacheError("plan_uncached_invalid")
    return dict(digests_raw), set(uncached_raw)


def record_from_plan(
    repo_root: Path,
    cache_dir: Path,
    plan_path: Path,
    results_path: Path,
    *,
    max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
) -> RecordSummary:
    """Record verified zero-survivor modules from a plan and ``mutmut`` results.

    :param repo_root: Repository root directory.
    :param cache_dir: Cache directory to update and prune.
    :param plan_path: Path to the JSON plan file generated prior to ``mutmut``.
    :param results_path: Path to raw stdout captured from ``mutmut results --all true``.
    :param max_entries: Maximum total cache entries kept in ``cache_dir``.
    :returns: ``RecordSummary`` listing recorded, skipped, and pruned entries.
    :raises MutationCacheError: If the plan or ``mutmut`` results are malformed.
    """  # noqa: DOC502 - _parse_plan_document and parse_mutmut_results propagate MutationCacheError.
    digests, uncached = _parse_plan_document(plan_path)
    parsed = parse_mutmut_results(results_path.read_text(encoding="utf-8"), repo_root)
    recorded: list[str] = []
    not_recorded: list[str] = []
    for module in sorted(uncached):
        digest = digests.get(module)
        counts = parsed.get(module)
        if digest is None or counts is None:
            not_recorded.append(module)
            continue
        written = record_result(
            cache_dir,
            module=module,
            closure_digest=digest,
            counts=counts,
        )
        if written is not None:
            recorded.append(module)
        else:
            not_recorded.append(module)
    active_entries = {
        cache_entry_path(cache_dir, module, digest)
        for module, digest in digests.items()
    }
    pruned = prune_cache(
        cache_dir,
        active_entries,
        max_entries=max_entries,
        preserve_prefixes=("tools__",),
    )
    return RecordSummary(
        schema_version=CACHE_SCHEMA_VERSION,
        recorded=tuple(recorded),
        not_recorded=tuple(not_recorded),
        pruned=pruned,
    )
