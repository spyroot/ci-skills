"""Select changed mutation targets and verify focused Mutmut results."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import tomllib
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, TypedDict

_TOOLS_DIR: Final[str] = str(Path(__file__).resolve().parents[1])
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from skillkit import mutation_cache as _mutation_cache
from skillkit.mutation_cache import (
    LOCAL_IMPORT_ROOTS,
    MUTMUT_SOURCE_ROOT,
)


class ScopeError(ValueError):
    """A focused selection or its result cannot be verified."""


class Scope(TypedDict):
    """Machine-readable proof of changed-path selection.

    .. attribute :: applicable
        :type: bool

        Whether focused mutation must run for this candidate.

    .. attribute :: reason
        :type: str

        Machine-readable classification reason for the selection.

    .. attribute :: selected_targets
        :type: list[str]

        Ordered repo-relative target Python modules selected for mutation.
    """

    applicable: bool
    reason: str
    selected_targets: list[str]


# The bootstrap and development tools import these packages without the
# repository directory prefixes. Derived from mutation_cache.LOCAL_IMPORT_ROOTS
# so focused discovery and closure caching share one authoritative root table.
IMPORT_ROOTS: Final[Mapping[Path, Path]] = MappingProxyType(
    {Path(root_rel): Path(prefix) for prefix, root_rel in LOCAL_IMPORT_ROOTS}
)
_SKILLKIT_ROOT: Final[str] = next(
    root_rel for prefix, root_rel in LOCAL_IMPORT_ROOTS if prefix == "skillkit"
)


def resolve_scope(
    policy: Mapping[str, object], changed: Sequence[str], targets: Sequence[str]
) -> Scope:
    """Resolve source and test ownership in declared target order.

    :param policy: Parsed ``[tool.ci-skills.focused-mutation]`` table.
    :param changed: Candidate changed repository paths.
    :param targets: Ordered discoverable mutation target paths.
    :returns: Resolved ``Scope`` mapping with applicability, reason, and targets.
    :raises ScopeError: If ownership config is malformed or a changed test lacks
        an owner declaration.
    """
    changed_paths = set(changed)
    owners = policy["test_owners"]
    shared = policy["shared_paths"]
    if not isinstance(owners, Mapping) or not isinstance(shared, (list, tuple)):
        raise ScopeError("invalid_mutation_ownership")
    unknown_tests = sorted(
        path
        for path in changed_paths - owners.keys() - set(shared)
        if path.startswith("tests/python/") and path.endswith(".py")
    )
    if unknown_tests:
        raise ScopeError(f"missing_test_owner:{','.join(unknown_tests)}")
    if changed_paths.intersection(shared):
        return {
            "applicable": bool(targets),
            "reason": "shared_input_changed",
            "selected_targets": list(targets),
        }
    selected = changed_paths.intersection(targets)
    for path in changed_paths.intersection(owners):
        selected.update(owners[path])
    ordered = [target for target in targets if target in selected]
    return {
        "applicable": bool(ordered),
        "reason": "owned_input_changed" if ordered else "no_owned_input_changed",
        "selected_targets": ordered,
    }


def validate_discovery(targets: Sequence[str], counts: Mapping[str, int]) -> list[str]:
    """Reject a selected module without any generated mutants.

    :param targets: Ordered selected target module paths.
    :param counts: Mapping from target path to generated mutant count.
    :returns: Copy of ``targets`` when every target produced at least one mutant.
    :raises ScopeError: If any target has a missing, non-integer, or non-positive count.
    """
    for target in targets:
        count = counts.get(target)
        if type(count) is not int or count <= 0:
            raise ScopeError(f"zero_mutants:{target}")
    return list(targets)


def _load_scope(changes: Path) -> tuple[dict[str, Any], list[str], Scope]:
    """Read the repository mutation policy and candidate path classification."""
    with Path("pyproject.toml").open("rb") as profile:
        config = tomllib.load(profile)["tool"]
    policy = config["ci-skills"]["focused-mutation"]
    changed = json.loads(changes.read_bytes())["changed"]
    source_roots = [
        *config["mutmut"]["source_paths"],
        _SKILLKIT_ROOT,
    ]
    owners = policy["test_owners"]
    targets = list(
        dict.fromkeys(
            [
                *policy["targets"],
                *(target for test in changed for target in owners.get(test, ())),
                *sorted(
                    path
                    for path in changed
                    if any(Path(path).is_relative_to(root) for root in source_roots)
                    and path.endswith(".py")
                    and Path(path).name != "__init__.py"
                ),
            ]
        )
    )
    changed_targets = set(changed)
    # The classifier keeps old rename and deletion paths for test ownership.
    # Only changed paths absent from the candidate are ineligible for discovery.
    discoverable = [
        target
        for target in targets
        if target not in changed_targets or Path(target).is_file()
    ]
    return config, changed, resolve_scope(policy, changed, discoverable)


def _import_path(path: str) -> Path:
    """Return a scratch path that matches the module's actual import name."""
    source = Path(path)
    for repository_path, import_root in IMPORT_ROOTS.items():
        if source.is_relative_to(repository_path):
            return (
                MUTMUT_SOURCE_ROOT / import_root / source.relative_to(repository_path)
            )
    return source


def _bind_import_roots(workspace: Path) -> None:
    """Stage scannable packages and bind consumers to instrumented copies."""
    sandbox = workspace / "mutants"
    (workspace / MUTMUT_SOURCE_ROOT).mkdir(exist_ok=True)
    (sandbox / MUTMUT_SOURCE_ROOT).mkdir(parents=True, exist_ok=True)
    for repository_path, import_root in IMPORT_ROOTS.items():
        staged = MUTMUT_SOURCE_ROOT / import_root
        shutil.copytree(
            workspace / repository_path,
            workspace / staged,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            symlinks=True,
        )
        # Keep the physical files inside the installed package. The skill
        # resolves its schema and reference paths from the library's real path.
        (sandbox / repository_path).mkdir(parents=True, exist_ok=True)
        (sandbox / staged).symlink_to(Path("..") / repository_path)


def _mutant_module(target: str) -> str:
    """Return the dotted module name Mutmut reports for a selected source."""
    return ".".join(_import_path(target).with_suffix("").parts).removeprefix(
        f"{MUTMUT_SOURCE_ROOT}."
    )


def _name_digest(names: set[str]) -> str:
    """Digest the sorted exact names without serializing them into the receipt."""
    digest = hashlib.sha256()
    for name in sorted(names):
        digest.update(f"{name}\n".encode())
    return digest.hexdigest()


def _discover(
    workspace: Path, targets: Sequence[str]
) -> tuple[dict[str, int], dict[str, str]]:
    """Count and fingerprint the candidates Mutmut discovers for each module."""
    from mutmut.mutation.file_mutation import mutate_file_contents

    counts = {}
    digests = {}
    for target in targets:
        file = workspace / target
        variants = (
            mutate_file_contents(target, file.read_bytes().decode()).mutant_names
            if file.is_file()
            else ()
        )
        module = _mutant_module(target)
        names = {f"{module}.{name}" for name in variants}
        counts[target] = len(names)
        digests[target] = _name_digest(names)
    validate_discovery(targets, counts)
    return counts, digests


def _mutation_paths(targets: Sequence[str]) -> tuple[list[Path], list[Path]]:
    """Return import-correct source roots and exact selected mutation paths."""
    selected = [_import_path(target) for target in targets]
    external = [
        path for path in selected if not path.is_relative_to(MUTMUT_SOURCE_ROOT)
    ]
    roots = [MUTMUT_SOURCE_ROOT] if len(external) != len(selected) else []
    return [*roots, *external], selected


def _focused_test_selection(
    tests: Sequence[str], broad_selection: Sequence[str]
) -> list[str]:
    """Keep focused owners plus the broad profile's sandbox deselections."""
    selection = list(tests)
    arguments = iter(broad_selection)
    for argument in arguments:
        if argument == "--deselect":
            value = next(arguments, None)
            if value is None:
                raise ScopeError("invalid_mutmut_deselect")
            selection.extend((argument, value))
        elif argument.startswith("--deselect="):
            selection.append(argument)
    return selection


def _select_baseline_tests(
    workspace: Path, targets: Sequence[str], config: Mapping[str, Any]
) -> tuple[list[str], list[str]]:
    """Resolve focused baseline tests and sandbox pytest arguments for ``targets``."""
    mutmut = config["mutmut"]
    policy = config["ci-skills"]["focused-mutation"]
    tests = [
        test
        for test, owners in policy["test_owners"].items()
        if set(targets).intersection(owners) and (workspace / test).is_file()
    ]
    covered = {owner for test in tests for owner in policy["test_owners"][test]}
    if set(targets) - covered:
        tests = list(mutmut["pytest_add_cli_args_test_selection"])
        mutation_tests = list(tests)
    else:
        mutation_tests = _focused_test_selection(
            tests, mutmut["pytest_add_cli_args_test_selection"]
        )
    return tests, mutation_tests


def _prepare(
    workspace: Path, selection: Scope, config: Mapping[str, Any]
) -> dict[str, Any]:
    """Configure the temporary checkout and identify its baseline tests."""
    targets = selection["selected_targets"]
    counts, digests = _discover(workspace, targets)
    mutmut = config["mutmut"]
    tests, mutation_tests = _select_baseline_tests(workspace, targets, config)
    source_roots, source_paths = _mutation_paths(targets)
    _bind_import_roots(workspace)
    profile = workspace / "pyproject.toml"
    contents = profile.read_bytes().decode()
    header = "[tool.mutmut]"
    before, separator, section = contents.partition(header)
    if not separator or "only_mutate" in mutmut:
        raise ScopeError("cannot_configure_mutmut_scope")
    section, count = re.subn(
        r"(?m)^source_paths = .*?$",
        lambda _: "\n".join(
            (
                f"source_paths = {json.dumps([str(path) for path in source_roots])}",
                f"only_mutate = {json.dumps([str(path) for path in source_paths])}",
            )
        ),
        section,
    )
    section, selection_count = re.subn(
        r"(?ms)^pytest_add_cli_args_test_selection = \[.*?^\]",
        lambda _: "pytest_add_cli_args_test_selection = " + json.dumps(mutation_tests),
        section,
    )
    if count != 1 or selection_count != 1:
        raise ScopeError("cannot_configure_mutmut_scope")
    profile.write_bytes((before + header + section).encode())
    return {"discovery": counts, "name_digests": digests, "baseline_tests": tests}


def _plan_cached_targets(
    workspace: Path,
    cache_dir: Path,
    targets: Sequence[str],
    config: Mapping[str, Any],
    mutmut_version: str,
) -> dict[str, object]:
    """Partition selected targets into verified closure-keyed hits and misses."""
    candidate_root = workspace.resolve()
    baseline_tests, _mutation_tests = _select_baseline_tests(workspace, targets, config)
    # Hash the exact archived --workspace snapshot with canonical test discovery
    # so closure digests stay bound to the candidate and share proofs across PRs
    # and weekly mutation-broad runs.
    canonical_tests = _mutation_cache.discover_default_tests(candidate_root)
    plan = _mutation_cache.plan_cache(
        candidate_root,
        cache_dir,
        targets,
        canonical_tests,
        mutmut_version=mutmut_version,
    )
    return {
        "cached_targets": list(plan.cached),
        "uncached_targets": list(plan.uncached),
        "cache_digests": dict(plan.digests),
        "all_cached": not plan.uncached,
        "baseline_tests": baseline_tests,
    }


def _record_verified_targets(
    cache_dir: Path,
    scope: Mapping[str, object],
    mutants_by_target: Mapping[str, int],
) -> list[str]:
    """Atomically store verified zero-survivor focused targets into ``cache_dir``."""
    digests = scope.get("cache_digests")
    if not isinstance(digests, Mapping):
        return []
    recorded: list[str] = []
    for target, killed in sorted(mutants_by_target.items()):
        digest = digests.get(target)
        if not isinstance(digest, str):
            continue
        written = _mutation_cache.record_result(
            cache_dir,
            module=target,
            closure_digest=digest,
            counts=_mutation_cache.ModuleMutationCounts(killed=killed),
        )
        if written is not None:
            recorded.append(target)
    _mutation_cache.prune_cache_cap(cache_dir)
    return recorded


def verify_results(
    counts: Mapping[str, int], name_digests: Mapping[str, str], results: str
) -> dict[str, object]:
    """Require the exact discovered mutant names and a killed result for each.

    :param counts: Discovered mutant count per selected source.
    :param name_digests: SHA-256 digest of the discovered names per source.
    :param results: Mutmut's complete textual results.
    :returns: Observed per-target counts, statuses and the gate verdict.
    :raises ScopeError: A result is malformed or differs from discovery.
    """
    selected = {_mutant_module(path): path for path in counts}
    observed_names: dict[str, set[str]] = {path: set() for path in counts}
    statuses: dict[str, int] = {}
    for line in results.splitlines():
        name, separator, status = line.strip().partition(": ")
        module = name.rpartition(".")[0]
        if not separator or module not in selected:
            raise ScopeError(f"invalid_mutation_result:{name}")
        names = observed_names[selected[module]]
        if name in names:
            raise ScopeError(f"invalid_mutation_result:{name}")
        names.add(name)
        statuses[status] = statuses.get(status, 0) + 1
    observed = {path: len(names) for path, names in observed_names.items()}
    if observed != counts:
        raise ScopeError("incomplete_mutation_results")
    if {path: _name_digest(names) for path, names in observed_names.items()} != (
        name_digests
    ):
        raise ScopeError("mutation_result_names_mismatch")
    return {
        "passed": statuses == {"killed": sum(counts.values())},
        "mutants_by_target": observed,
        "statuses": statuses,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Prepare a focused candidate or verify its complete Mutmut results.

    :param argv: Optional CLI arguments; defaults to ``sys.argv[1:]``.
    :returns: Exit code ``0`` on pass, ``1`` on blocked scope or surviving mutant.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="resolve scope and prepare Mutmut")
    prepare.add_argument("--changes", required=True, type=Path)
    prepare.add_argument("--workspace", required=True, type=Path)
    prepare.add_argument("--cache-dir", default=None, type=Path)
    verify = commands.add_parser("verify", help="check every selected mutant result")
    verify.add_argument("--scope", required=True, type=Path)
    verify.add_argument("--results", required=True, type=Path)
    verify.add_argument("--cache-dir", default=None, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            config, changed, scope = _load_scope(args.changes)
            mutmut_ver = version("mutmut")
            record: dict[str, object] = {
                **scope,
                "changed": changed,
                "mutmut_version": mutmut_ver,
            }
            if scope["applicable"]:
                if args.cache_dir is not None:
                    cached_plan = _plan_cached_targets(
                        args.workspace,
                        args.cache_dir,
                        scope["selected_targets"],
                        config,
                        mutmut_ver,
                    )
                    uncached = cached_plan["uncached_targets"]
                    record.update(cached_plan)
                    if uncached:
                        prepared = _prepare(
                            args.workspace,
                            {**scope, "selected_targets": uncached},
                            config,
                        )
                        record.update(prepared)
                        record["baseline_tests"] = cached_plan["baseline_tests"]
                    else:
                        record["discovery"] = {}
                        record["name_digests"] = {}
                else:
                    record.update(_prepare(args.workspace, scope, config))
            print(json.dumps(record, sort_keys=True))
            return 0
        scope = json.loads(args.scope.read_bytes())
        report = verify_results(
            scope["discovery"],
            scope["name_digests"],
            args.results.read_bytes().decode(),
        )
        if args.cache_dir is not None and report["passed"]:
            report["recorded_targets"] = _record_verified_targets(
                args.cache_dir, scope, report["mutants_by_target"]
            )
            if "cached_targets" in scope:
                report["cached_targets"] = list(scope["cached_targets"])
        print(json.dumps(report, sort_keys=True))
        return 0 if report["passed"] else 1
    except (OSError, ValueError, KeyError) as error:
        print(f"Focused mutation blocked: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
