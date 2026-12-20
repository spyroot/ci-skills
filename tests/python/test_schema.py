"""Tests for the CI07 record schema check.

`tools/skillkit/schema.py` pairs committed records with schemas and validates
them; `tools/check_schemas.py` is its main. The cases are those of
docs/phases/CI07-SCHEMA.md, Delivery, test and proof, part 2, restricted to
this module and its own `schema_check` schema.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import json
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import pytest
import yaml
from conftest import REPO_ROOT, git, import_script_module

READ_TOOLS = import_script_module("lib.python.core.read_tools")
STATUS = import_script_module("lib.python.sys.status")
# Imported by its package name, as `tools/check_schemas.py` imports it, so the
# focused mutation job attributes test hits to the `skillkit.schema` module.
sys.path.insert(0, str(REPO_ROOT / "tools"))
SCHEMA = import_module("skillkit.schema")
TOOL = REPO_ROOT / "tools" / "check_schemas.py"
CHECK_SCHEMA = f"{SCHEMA.ROOT_SCHEMA_TREE}/{SCHEMA.REPORT_KIND}{SCHEMA.SCHEMA_SUFFIX}"
FIXTURE_KIND = "fixture_result"
FIXTURE_VERB = "read"
RESULT_SCHEMA = "schemas/results/fixture.schema.json"
DOCUMENT_SCHEMA = f"{SCHEMA.ROOT_SCHEMA_TREE}/document.schema.json"
SHARED_SCHEMA = f"{SCHEMA.INSTALLED_SCHEMA_TREE}/shared.schema.json"
SCHEMA_ID_BASE = "https://example.invalid/schemas/"
RECEIPT = f"{SCHEMA.RECEIPTS_DIRECTORY}/read.json"
BROKEN_RECEIPT = f"{SCHEMA.RECEIPTS_DIRECTORY}/broken.json"
PRIVATE_RECEIPT = f"{SCHEMA.RECEIPTS_DIRECTORY}/private.json"


def _closed(required: list[str], properties: dict[str, object]) -> dict[str, object]:
    """Build a closed object schema in the shape every generated record uses.

    :param required: Fields the record must carry.
    :param properties: Field schemas by name.
    :returns: Object schema refusing unknown fields.
    """
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _schema(relative: str, body: dict[str, object]) -> dict[str, object]:
    """Wrap one schema body with its draft and identifier.

    :param relative: Root-relative schema path, used to derive `$id`.
    :param body: Schema keywords.
    :returns: Complete 2020-12 schema document.
    """
    return {"$schema": SCHEMA.METASCHEMA, "$id": SCHEMA_ID_BASE + relative, **body}


def _write(root: Path, relative: str, value: object) -> None:
    """Write one JSON file into a fixture root and stage it.

    :param root: Fixture repository root.
    :param relative: Root-relative path.
    :param value: JSON value to write.
    """
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    git(root, "add", relative)


def _fixture_root(tmp_path: Path) -> Path:
    """Build a Git root holding one record per pairing rule, all valid.

    :param tmp_path: Directory owned by the test.
    :returns: Root whose committed records all pass.
    """
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    _write(root, SCHEMA.MANIFEST_SCHEMA, _schema(SCHEMA.MANIFEST_SCHEMA, {}))
    _write(
        root,
        SCHEMA.MANIFEST,
        {
            "commands": {
                "fixture.py": {
                    "report_kind": FIXTURE_KIND,
                    "subcommands": {FIXTURE_VERB: {"result_schema": RESULT_SCHEMA}},
                }
            }
        },
    )
    _write(
        root,
        SHARED_SCHEMA,
        _schema(SHARED_SCHEMA, {"$defs": {"status": {"enum": [STATUS.PASS]}}}),
    )
    installed = f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}"
    _write(
        root,
        installed,
        _schema(
            installed,
            _closed(
                ["schema_version", "kind", "operation", "status"],
                {
                    "schema_version": {"type": "string", "pattern": "^1\\.[0-9]+$"},
                    "kind": {"const": FIXTURE_KIND},
                    "operation": {"const": FIXTURE_VERB},
                    "status": {"$ref": "../shared.schema.json#/$defs/status"},
                },
            ),
        ),
    )
    _write(
        root,
        RECEIPT,
        {
            "schema_version": SCHEMA.SCHEMA_VERSION,
            "kind": FIXTURE_KIND,
            "operation": FIXTURE_VERB,
            "status": STATUS.PASS,
        },
    )
    _write(
        root,
        DOCUMENT_SCHEMA,
        _schema(
            DOCUMENT_SCHEMA,
            _closed(["$schema", "name"], {"$schema": {}, "name": {"type": "string"}}),
        ),
    )
    _write(
        root,
        "config/document.json",
        {"$schema": f"../{DOCUMENT_SCHEMA}", "name": FIXTURE_KIND},
    )
    return root


def _run(
    root: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the main against one root.

    :param root: Root passed as `--root`.
    :param *args: Further arguments.
    :param env: Child environment; inherited when None.
    :returns: Child process status and captured text streams.
    """
    return subprocess.run(
        [sys.executable, str(TOOL), "--root", str(root), *args],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
        env=env,
    )


def _check_record() -> dict[str, object]:
    """Build a valid `schema_check` record from a passing fixture check.

    :returns: A record the tool itself produced.
    """
    return dict(
        SCHEMA.result(
            [
                {
                    "file": "a.json",
                    "schema": DOCUMENT_SCHEMA,
                    "pairing": SCHEMA.Pairing.MANIFEST.value,
                }
            ],
            [],
            [{"file": "b.json", "kind": FIXTURE_KIND}],
            [
                {
                    "file": "c.json",
                    "schema": DOCUMENT_SCHEMA,
                    "pairing": SCHEMA.Pairing.RESULT.value,
                }
            ],
        )
    )


@pytest.fixture
def check_root(tmp_path: Path) -> Path:
    """Build a Git root holding a copy of the committed `schema_check` schema.

    The mutation sandbox is an archive without Git, so no test lists the
    repository's own index.

    :param tmp_path: Directory owned by the test.
    :returns: Root whose only schema is the real `schema_check` schema.
    """
    root = tmp_path / "check-root"
    root.mkdir()
    git(root, "init", "-q")
    _write(root, CHECK_SCHEMA, json.loads((REPO_ROOT / CHECK_SCHEMA).read_text()))
    return root


def _validate_check_record(root: Path, value: object) -> list[dict[str, str]]:
    """Validate a value against the committed `schema_check` schema.

    :param root: Root from the `check_root` fixture.
    :param value: Candidate record.
    :returns: Failures the module reports.
    """
    store = SCHEMA.SchemaStore(root)
    record = SCHEMA.Record("candidate.json", value)
    return SCHEMA.validate_record(store, record, CHECK_SCHEMA)


def test_every_repository_schema_satisfies_the_2020_12_metaschema() -> None:
    """Every file under both schema trees passes the 2020-12 metaschema."""
    schemas = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for tree in SCHEMA.SCHEMA_TREES
        for path in (REPO_ROOT / tree).rglob(f"*{SCHEMA.SCHEMA_SUFFIX}")
    )
    assert CHECK_SCHEMA in schemas
    failures = [
        found for path in schemas for found in SCHEMA.check_metaschema(REPO_ROOT, path)
    ]
    assert failures == []


def test_metaschema_failure_names_file_path_and_rule(tmp_path: Path) -> None:
    """A schema with an invalid keyword value is reported at that keyword."""
    root = _fixture_root(tmp_path)
    broken = f"{SCHEMA.ROOT_SCHEMA_TREE}/broken.schema.json"
    _write(root, broken, _schema(broken, {"type": 7}))

    data = SCHEMA.check(root)

    assert data["status"] == SCHEMA.FAIL
    assert {
        "file": broken,
        "schema": SCHEMA.METASCHEMA,
        "path": "$.type",
        "rule": "anyOf",
    } in data["failures"]


def test_fixture_root_pairs_each_stated_rule_and_passes(tmp_path: Path) -> None:
    """Each stated pairing rule validates its record and the root passes."""
    data = SCHEMA.check(_fixture_root(tmp_path))

    assert data["status"] == STATUS.PASS
    assert data["failures"] == []
    pairs = {(item["file"], item["pairing"]) for item in data["validated"]}
    assert (SCHEMA.MANIFEST, SCHEMA.Pairing.MANIFEST) in pairs
    assert (RECEIPT, SCHEMA.Pairing.RESULT) in pairs
    assert ("config/document.json", SCHEMA.Pairing.DOCUMENT) in pairs
    assert (SHARED_SCHEMA, SCHEMA.Pairing.METASCHEMA) in pairs
    result = next(i for i in data["validated"] if i["file"] == RECEIPT)
    assert result["schema_version"] == SCHEMA.SCHEMA_VERSION


def test_tool_output_satisfies_its_own_schema(tmp_path: Path, check_root: Path) -> None:
    """The printed `schema_check` record is valid against its committed schema."""
    completed = _run(_fixture_root(tmp_path), "--json")

    assert completed.returncode == READ_TOOLS.ReadExit.SUCCESS
    assert _validate_check_record(check_root, json.loads(completed.stdout)) == []


@pytest.mark.parametrize(
    "field",
    [
        "schema_version",
        "kind",
        "status",
        "validated",
        "failures",
        "unpaired",
        "inventory",
    ],
)
def test_schema_check_refuses_each_missing_required_field(
    check_root: Path, field: str
) -> None:
    """Removing one required field fails at the document root with `required`."""
    value = _check_record()
    assert _validate_check_record(check_root, value) == []
    del value[field]

    assert _validate_check_record(check_root, value) == [
        {
            "file": "candidate.json",
            "schema": CHECK_SCHEMA,
            "path": "$",
            "rule": "required",
        }
    ]


def test_schema_check_refuses_an_unknown_field(check_root: Path) -> None:
    """The generated record is closed: an unknown field fails."""
    value = {**_check_record(), "extra": True}

    assert _validate_check_record(check_root, value) == [
        {
            "file": "candidate.json",
            "schema": CHECK_SCHEMA,
            "path": "$",
            "rule": "additionalProperties",
        }
    ]


def test_schema_check_refuses_a_value_breaking_a_declared_rule(
    check_root: Path,
) -> None:
    """A status outside the declared values fails at that field."""
    value = {**_check_record(), "status": STATUS.BLOCKED}

    assert _validate_check_record(check_root, value) == [
        {
            "file": "candidate.json",
            "schema": CHECK_SCHEMA,
            "path": "$.status",
            "rule": "enum",
        }
    ]


def test_record_whose_kind_has_no_schema_file_is_refused(check_root: Path) -> None:
    """Loading by kind refuses a kind without `schemas/<kind>.schema.json`."""
    store = SCHEMA.SchemaStore(check_root)
    record = SCHEMA.Record("x.json", {"kind": "no_such_kind_for_test"})

    assert SCHEMA.validate_kind(store, record) == [
        {"file": "x.json", "schema": "", "path": "$", "rule": SCHEMA.Rule.KIND_UNKNOWN}
    ]


def test_record_kind_loads_its_named_schema(check_root: Path) -> None:
    """A kind with its own file is validated against that file."""
    store = SCHEMA.SchemaStore(check_root)
    record = SCHEMA.Record("x.json", _check_record())

    assert SCHEMA.schema_for_kind(check_root, SCHEMA.REPORT_KIND) == CHECK_SCHEMA
    assert SCHEMA.validate_kind(store, record) == []


def test_invalid_record_exits_65_naming_file_path_and_rule(tmp_path: Path) -> None:
    """A paired record that breaks its schema makes the main exit 65."""
    root = _fixture_root(tmp_path)
    _write(
        root,
        BROKEN_RECEIPT,
        {
            "schema_version": SCHEMA.SCHEMA_VERSION,
            "kind": FIXTURE_KIND,
            "operation": FIXTURE_VERB,
            "status": STATUS.BLOCKED,
        },
    )

    completed = _run(root, "--json")
    data = json.loads(completed.stdout)

    assert completed.returncode == READ_TOOLS.ReadExit.DATA
    assert data["status"] == SCHEMA.FAIL
    assert data["failures"] == [
        {
            "file": BROKEN_RECEIPT,
            "schema": f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}",
            "path": "$.status",
            "rule": "enum",
        }
    ]
    assert f"{BROKEN_RECEIPT} $.status enum" in _run(root).stdout


def test_failures_never_carry_the_offending_value(tmp_path: Path) -> None:
    """A failure names location and rule only, so private values stay out."""
    root = _fixture_root(tmp_path)
    secret = "value-that-must-not-appear"
    _write(
        root,
        "config/document.json",
        {"$schema": f"../{DOCUMENT_SCHEMA}", "name": 1, secret: 2},
    )
    _write(
        root,
        PRIVATE_RECEIPT,
        {
            "schema_version": SCHEMA.SCHEMA_VERSION,
            "kind": FIXTURE_KIND,
            "operation": FIXTURE_VERB,
            "status": secret,
        },
    )

    completed = _run(root, "--json")
    rules = {
        (item["file"], item["rule"])
        for item in json.loads(completed.stdout)["failures"]
    }

    assert completed.returncode == READ_TOOLS.ReadExit.DATA
    assert (PRIVATE_RECEIPT, "enum") in rules
    assert secret not in completed.stdout
    assert secret not in completed.stderr


@pytest.mark.parametrize(
    ("named", "rule"),
    [
        ("../schemas/absent.schema.json", SCHEMA.Rule.SCHEMA_MISSING),
        ("../../outside.schema.json", SCHEMA.Rule.SCHEMA_MISSING),
    ],
)
def test_document_schema_that_cannot_be_used_fails(
    tmp_path: Path, named: str, rule: str
) -> None:
    """A `"$schema"` key naming an absent or escaping file fails."""
    root = _fixture_root(tmp_path)
    _write(root, "config/other.json", {"$schema": named})

    failures = SCHEMA.check(root)["failures"]

    assert [
        item["rule"] for item in failures if item["file"] == "config/other.json"
    ] == [rule]


def test_unparsable_committed_json_fails(tmp_path: Path) -> None:
    """A committed JSON file that does not parse is a failure."""
    root = _fixture_root(tmp_path)
    (root / "bad.json").write_text("{", encoding="utf-8")
    git(root, "add", "bad.json")

    assert {
        "file": "bad.json",
        "schema": "",
        "path": "$",
        "rule": SCHEMA.Rule.UNPARSABLE,
    } in SCHEMA.check(root)["failures"]


def test_record_with_a_kind_but_no_stated_pairing_is_listed_unpaired(
    tmp_path: Path,
) -> None:
    """A kind that no stated rule pairs is listed, not validated or failed."""
    root = _fixture_root(tmp_path)
    _write(root, "results/other.json", {"kind": FIXTURE_KIND, "operation": "other"})

    data = SCHEMA.check(root)

    assert data["status"] == STATUS.PASS
    assert data["unpaired"] == [{"file": "results/other.json", "kind": FIXTURE_KIND}]


def test_uncommitted_files_are_not_walked(tmp_path: Path) -> None:
    """Only files in Git's index are records of the root."""
    root = _fixture_root(tmp_path)
    (root / "loose.json").write_text("{", encoding="utf-8")

    assert SCHEMA.check(root)["status"] == STATUS.PASS


def test_failures_per_record_are_bounded() -> None:
    """One record reports at most the bound plus one truncation marker."""
    from jsonschema import Draft202012Validator

    extra = SCHEMA.MAX_FAILURES_PER_RECORD + 5
    validator = Draft202012Validator(
        {"type": "object", "additionalProperties": {"type": "string"}}
    )
    errors = validator.iter_errors({f"k{index}": index for index in range(extra)})

    failures = SCHEMA.failures_of("x.json", DOCUMENT_SCHEMA, errors)

    assert len(failures) == SCHEMA.MAX_FAILURES_PER_RECORD + 1
    assert failures[-1]["rule"] == SCHEMA.Rule.TRUNCATED


def test_root_that_is_not_a_checkout_is_blocked(tmp_path: Path) -> None:
    """A root Git cannot list exits with the unusable status."""
    completed = _run(tmp_path, "--json")

    assert completed.returncode == READ_TOOLS.ReadExit.BLOCKED
    assert completed.stdout == ""
    assert completed.stderr.startswith(STATUS.BLOCKED)


def test_help_exits_zero_with_an_empty_environment_and_lists_every_mode() -> None:
    """`--help` needs no environment and names every argument and mode."""
    completed = subprocess.run(
        [sys.executable, str(TOOL), "--help"],
        capture_output=True,
        check=False,
        text=True,
        timeout=60,
        env={},
    )

    assert completed.returncode == 0
    for word in ("--root", "--json", "--yaml", str(int(READ_TOOLS.ReadExit.DATA))):
        assert word in completed.stdout


def test_json_and_yaml_carry_the_same_data(tmp_path: Path) -> None:
    """Both machine modes print the same record."""
    root = _fixture_root(tmp_path)

    json_run, yaml_run = _run(root, "--json"), _run(root, "--yaml")
    assert json_run.returncode == yaml_run.returncode == READ_TOOLS.ReadExit.SUCCESS
    as_json = json.loads(json_run.stdout)
    as_yaml = yaml.safe_load(yaml_run.stdout)

    assert as_json == as_yaml
    assert as_json["kind"] == SCHEMA.REPORT_KIND


def test_record_with_non_text_kind_or_operation_is_not_paired(tmp_path: Path) -> None:
    """An array kind cannot crash the result pairing lookup."""
    root = _fixture_root(tmp_path)
    _write(
        root, "results/odd.json", {"kind": [FIXTURE_KIND], "operation": FIXTURE_VERB}
    )

    data = SCHEMA.check(root)

    assert data["status"] == STATUS.PASS
    assert all(item["file"] != "results/odd.json" for item in data["validated"])
    assert data["unpaired"] == []


def test_manifest_with_non_object_commands_pairs_no_result() -> None:
    """A malformed manifest yields no result pairing instead of a crash."""
    assert SCHEMA.result_schemas({"commands": [1]}) == {}


def test_record_paired_with_a_schema_failing_its_metaschema_is_unusable(
    tmp_path: Path,
) -> None:
    """A broken schema is reported itself and makes its records unusable."""
    root = _fixture_root(tmp_path)
    _write(root, DOCUMENT_SCHEMA, _schema(DOCUMENT_SCHEMA, {"required": 5}))

    failures = SCHEMA.check(root)["failures"]

    assert {
        "file": "config/document.json",
        "schema": DOCUMENT_SCHEMA,
        "path": "$",
        "rule": SCHEMA.Rule.SCHEMA_UNUSABLE,
    } in failures
    assert any(item["file"] == DOCUMENT_SCHEMA for item in failures)


def test_schema_without_a_draft_makes_its_tree_unusable(tmp_path: Path) -> None:
    """A tree schema whose draft cannot be determined is reported, not raised."""
    root = _fixture_root(tmp_path)
    undrafted = f"{SCHEMA.INSTALLED_SCHEMA_TREE}/undrafted.schema.json"
    _write(root, undrafted, {"$id": SCHEMA_ID_BASE + undrafted})

    failures = SCHEMA.check(root)["failures"]

    assert {
        "file": RECEIPT,
        "schema": f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}",
        "path": "$",
        "rule": SCHEMA.Rule.SCHEMA_UNUSABLE,
    } in failures


def test_uncommitted_schema_files_are_not_checked(tmp_path: Path) -> None:
    """Only schema files in Git's index are checked against the metaschema."""
    root = _fixture_root(tmp_path)
    loose = root / SCHEMA.ROOT_SCHEMA_TREE / "loose.schema.json"
    loose.write_text(json.dumps({"type": 7}), encoding="utf-8")

    assert SCHEMA.check(root)["status"] == STATUS.PASS


def test_result_outside_the_receipts_directory_is_inventory_only(
    tmp_path: Path,
) -> None:
    """A paired result elsewhere is listed, never validated into a failure."""
    root = _fixture_root(tmp_path)
    elsewhere = "tests/acceptance/historical/broken.json"
    _write(
        root,
        elsewhere,
        {"kind": FIXTURE_KIND, "operation": FIXTURE_VERB, "status": STATUS.BLOCKED},
    )

    data = SCHEMA.check(root)

    assert data["status"] == STATUS.PASS
    assert data["failures"] == []
    assert all(item["file"] != elsewhere for item in data["validated"])
    assert {
        "file": elsewhere,
        "schema": f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}",
        "pairing": SCHEMA.Pairing.RESULT,
    } in data["inventory"]


@pytest.mark.parametrize(
    ("path", "pairing", "counted"),
    [
        (f"{SCHEMA.RECEIPTS_DIRECTORY}/a.json", SCHEMA.Pairing.RESULT, True),
        (f"{SCHEMA.RECEIPTS_DIRECTORY}-old/a.json", SCHEMA.Pairing.RESULT, False),
        ("tests/acceptance/evidence/a.json", SCHEMA.Pairing.RESULT, False),
        ("tests/acceptance/evidence/a.json", SCHEMA.Pairing.DOCUMENT, True),
        (SCHEMA.MANIFEST, SCHEMA.Pairing.MANIFEST, True),
    ],
)
def test_only_receipt_results_count_toward_the_status(
    path: str, pairing: str, counted: bool
) -> None:
    """Result pairings count under the receipts directory only."""
    assert SCHEMA.counts_toward_status(path, pairing) is counted
