"""Select the skill interpreter and put its library on the command import path.

All commands import this module before loading the skill library. Repository
tools also load it for the import path, without starting a command.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

LIBRARY = Path(__file__).resolve().parents[1]
ENVIRONMENT = "ci-skills"
OVERRIDE = "CI_SKILLS_PYTHON"
RESTARTED = "_CI_SKILLS_REEXEC"
MINIMUM = (3, 12)


def _prefixes() -> Iterator[Path]:
    """Find named Conda prefixes without activating an environment.

    :yields: Configured environment directories or registered named prefixes.
    """
    directories = os.environ.get("CONDA_ENVS_PATH") or os.environ.get("CONDA_ENVS_DIRS")
    if directories:
        for directory in directories.split(os.pathsep):
            if directory:
                yield Path(directory).expanduser() / ENVIRONMENT
        return

    current = Path(sys.prefix)
    if current.name == ENVIRONMENT:
        yield current
    registry = Path.home() / ".conda" / "environments.txt"
    try:
        with registry.open(encoding="utf-8") as entries:
            for entry in entries:
                prefix = Path(entry.strip())
                if prefix.name == ENVIRONMENT:
                    yield prefix
    except FileNotFoundError:
        pass

    # Conda can disable registration. Its executable still identifies the base.
    conda = os.environ.get("CONDA_EXE")
    if conda:
        yield Path(conda).parent.parent / "envs" / ENVIRONMENT


def _interpreter() -> tuple[Path, str]:
    """Prefer the operator's choice, then the named environment.

    :returns: Python executable and the source of the selection.
    :raises SystemExit: The explicit interpreter cannot be found.
    """
    explicit = os.environ.get(OVERRIDE)
    if explicit:
        from shutil import which

        path = which(os.path.expanduser(explicit))
        if not path:
            raise SystemExit(f"ci-skills: {OVERRIDE} must name an executable Python")
        return Path(path).absolute(), OVERRIDE

    for prefix in _prefixes():
        if prefix.is_absolute() and (prefix / "conda-meta" / "history").is_file():
            python = prefix / ("python.exe" if os.name == "nt" else "bin/python")
            return python, ENVIRONMENT
    return Path(sys.executable), "current"


def _report_runtime(selected_by: str) -> None:
    """Print the active process and skill identity for an offline version query.

    :param selected_by: How this command selected its interpreter.
    """
    import json

    from lib.python.core.provenance import skill_identity

    identity = skill_identity(LIBRARY, environ={})
    print(
        json.dumps(
            {
                "revision": identity["revision"],
                "digest": identity["digest"],
                "python_version": sys.version.split()[0],
                "executable": sys.executable,
                "prefix": sys.prefix,
                "selected_by": selected_by,
                "pid": os.getpid(),
                "ppid": os.getppid(),
                "cwd": os.getcwd(),
            },
            sort_keys=True,
        )
    )


def _start_command() -> None:
    """Replace only the command process when it needs a different Python.

    :raises SystemExit: The interpreter is unusable or the version was requested.
    """
    restarted = os.environ.pop(RESTARTED, None)
    try:
        python, source = _interpreter()
        current = Path(sys.executable)
        # Different environments can hard-link the same Python binary.
        if python.parent != current.parent or not python.samefile(current):
            if restarted:
                raise SystemExit(f"ci-skills: check {OVERRIDE}, Python changed twice")
            os.execve(
                python,
                [str(python), "-E", *sys.argv],
                {**os.environ, RESTARTED: "1"},
            )
    except OSError as error:
        raise SystemExit(
            f"ci-skills: {error}. Set {OVERRIDE} to a working Python."
        ) from None
    if sys.version_info[:2] < MINIMUM:
        required = ".".join(map(str, MINIMUM))
        raise SystemExit(
            f"ci-skills: {sys.executable} is Python {sys.version.split()[0]}. "
            f"Upgrade the ci-skills environment or set {OVERRIDE} to Python {required}+."
        )
    if sys.argv[1:] in (["--version"], ["--version", "--json"]):
        _report_runtime(source)
        raise SystemExit(0)


if str(LIBRARY) not in sys.path:
    sys.path.insert(0, str(LIBRARY))

# Importing a command from a test, installer or another Python host must never
# replace that host. Only direct script execution enters the command runtime.
if __name__ == "_bootstrap":
    _main = getattr(sys.modules["__main__"], "__file__", None)
    if _main and Path(_main).resolve().parent == LIBRARY / "bin":
        _start_command()
