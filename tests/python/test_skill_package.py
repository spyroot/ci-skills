"""Skill package structure and frontmatter validation tests.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from conftest import REPO_ROOT

SKILL_ROOT = REPO_ROOT / "ci-skills"
REQUIRED_PACKAGE_PATHS = (
    "SKILL.md",
    # Declared by SKILL.md's own frontmatter as the manifest, and step 2 of the
    # instructions is reading it, so an install without it ships a skill that
    # points at a contract that is not there.
    "tools.json",
    "references/access.md",
    "bin/access_check.py",
    "bin/gitlab_job.py",
    "bin/gitlab_access.py",
    "bin/gitlab_milestone.py",
    "bin/gitlab_issue.py",
    "bin/gitlab_wiki.py",
    "bin/gitlab_runner.py",
    "bin/storage_report.py",
    "bin/event_trace.py",
    "bin/cilium_status.py",
)


def _frontmatter(path: Path) -> Mapping[str, str]:
    """Parse YAML frontmatter from a selected skill document.

    :param path: SKILL.md file expected to start and end a YAML header.
    :returns: Parsed frontmatter mapping.
    :raises ValueError: Opening or closing frontmatter marker is missing.
    :raises TypeError: Parsed YAML header is not a mapping.
    """
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError("frontmatter missing")
    _start, marker, rest = text.partition("---\n")
    frontmatter, marker, _body = rest.partition("\n---\n")
    if not marker:
        raise ValueError("frontmatter terminator missing")
    data = yaml.safe_load(frontmatter)
    if not isinstance(data, dict):
        raise TypeError("frontmatter must be a mapping")
    return data


def _validate_skill_package(root: Path) -> Mapping[str, str]:
    """Validate installer-visible skill metadata, files, and reference link.

    :param root: Skill package directory to inspect.
    :returns: Parsed frontmatter after name, description, required files, and
        access-reference checks.
    :raises ValueError: Name, description, required path, or reference is invalid.
    """
    skill_file = root / "SKILL.md"
    frontmatter = _frontmatter(skill_file)
    if frontmatter.get("name") != root.name:
        raise ValueError("skill name must match package directory")
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise ValueError("skill description is required")
    missing = [
        relative
        for relative in REQUIRED_PACKAGE_PATHS
        if not (root / relative).is_file()
    ]
    if missing:
        raise ValueError(f"missing package paths: {', '.join(missing)}")
    skill_text = skill_file.read_text(encoding="utf-8")
    if "references/access.md" not in skill_text:
        raise ValueError("access reference link is required")
    return frontmatter


def test_skill_package_frontmatter_references_and_scripts_are_valid() -> None:
    """The committed skill package has installer-visible metadata and files.
    :returns: None; assertions in the body validate the regression.
    """
    frontmatter = _validate_skill_package(SKILL_ROOT)

    assert frontmatter["name"] == "ci-skills"
    assert "Kubernetes" in frontmatter["description"]


def test_skill_package_validation_rejects_malformed_package(tmp_path: Path) -> None:
    """Require a mismatched frontmatter name to reject a package.

    :param tmp_path: Directory for the malformed scratch skill.

    :returns: None; assertions in the body validate the regression.
    """
    root = tmp_path / "broken-skill"
    root.mkdir()
    (root / "SKILL.md").write_text(
        "---\nname: other-name\ndescription: broken\n---\n# Broken\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="skill name"):
        _validate_skill_package(root)


def test_docs_define_gitlab_token_file_storage_contract() -> None:
    """Package docs describe per-host dotfile token storage without inline secrets.
    :returns: None; assertions in the body validate the regression.
    """
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    access_doc = (SKILL_ROOT / "references" / "access.md").read_text(encoding="utf-8")
    combined = readme + "\n" + access_doc

    assert "gitlab.token_file" in combined
    assert "GITLAB_TOKEN" in combined
    assert "~/.ci-skills/" in combined
    assert "outside this repository" in combined
    assert "no fallback" in combined.casefold()
    assert "token =" not in combined
    assert "/Users/" not in combined


def test_all_shipped_clis_help_and_describe_without_third_party_packages(
    tmp_path: Path,
) -> None:
    """Every shipped CLI runs --help and --describe --json using stdlib Python only."""
    blocker_dir = tmp_path / "stdlib-only"
    blocker_dir.mkdir()
    (blocker_dir / "sitecustomize.py").write_text(
        "import sys\n"
        "BLOCKED = ('kubernetes', 'yaml', 'jsonschema', 'referencing')\n"
        "class _BlockThirdParty:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        root = fullname.split('.', 1)[0]\n"
        "        if root in BLOCKED:\n"
        "            raise ModuleNotFoundError(f'blocked in stdlib-only test: {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockThirdParty())\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": (
            f"{blocker_dir}{os.pathsep}{os.environ['PYTHONPATH']}"
            if os.environ.get("PYTHONPATH")
            else str(blocker_dir)
        ),
    }
    manifest_commands = {
        Path(name).name
        for name in json.loads((SKILL_ROOT / "tools.json").read_text(encoding="utf-8"))[
            "commands"
        ]
    }
    scripts = sorted(
        path
        for path in (SKILL_ROOT / "bin").iterdir()
        if path.is_file() and not path.name.startswith("_")
    )
    assert {path.name for path in scripts} == manifest_commands

    def _check(script: Path) -> tuple[str, str]:
        help_res = subprocess.run(
            [sys.executable, str(script), "--help"],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if help_res.returncode != 0 or not help_res.stdout.strip():
            return (
                script.name,
                f"--help rc={help_res.returncode} stderr={help_res.stderr}",
            )
        desc_res = subprocess.run(
            [sys.executable, str(script), "--describe", "--json"],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if desc_res.returncode != 0:
            return (
                script.name,
                f"--describe rc={desc_res.returncode} stderr={desc_res.stderr}",
            )
        decoded = json.loads(desc_res.stdout)
        if not isinstance(decoded, dict):
            return (script.name, f"--describe non-object JSON: {type(decoded)}")
        return (script.name, "")

    with ThreadPoolExecutor(max_workers=8) as pool:
        failures = [f"{name}: {err}" for name, err in pool.map(_check, scripts) if err]
    assert failures == []


def test_schema_module_enforces_utf8_object_and_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill all schema.py mutants for UTF-8 reading, non-object rejection, and paths."""
    from conftest import import_script_module

    schema_mod = import_script_module("lib.python.core.schema")
    seen_encodings: list[object] = []
    real_read_text = Path.read_text

    def _recording_read_text(self: Path, *args: object, **kwargs: object) -> str:
        seen_encodings.append(kwargs.get("encoding"))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _recording_read_text)
    loaded = schema_mod.load_schema("gitlab-agent.schema.json")
    assert isinstance(loaded, Mapping)
    assert seen_encodings == ["utf-8"]

    bad_dir = tmp_path / "schemas"
    bad_dir.mkdir()
    list_schema = bad_dir / "list.schema.json"
    list_schema.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(schema_mod, "SCHEMA_DIRECTORY", bad_dir)
    with pytest.raises(TypeError, match="^schema_object_required$"):
        schema_mod.load_schema("list.schema.json")
    list_schema.unlink()

    (bad_dir / "child.schema.json").write_text(
        json.dumps(
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "urn:ci-skills:test:child",
                "type": "integer",
            }
        ),
        encoding="utf-8",
    )
    (bad_dir / "nested.schema.json").write_text(
        json.dumps(
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "urn:ci-skills:test:nested",
                "type": "object",
                "required": ["outer"],
                "properties": {
                    "outer": {
                        "type": "object",
                        "required": ["inner"],
                        "properties": {"inner": {"$ref": "urn:ci-skills:test:child"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    schema_mod.validate_specification({"outer": {"inner": 7}}, "nested.schema.json")
    with pytest.raises(
        schema_mod.SpecificationError, match="^invalid_specification:/:required$"
    ):
        schema_mod.validate_specification({}, "nested.schema.json")
    with pytest.raises(
        schema_mod.SpecificationError, match="^invalid_specification:outer/inner:type$"
    ):
        schema_mod.validate_specification(
            {"outer": {"inner": "bad"}}, "nested.schema.json"
        )
