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
import os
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

    assert data["status"] == SCHEMA.Verdict.FAIL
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
        "counts",
        "truncated",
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
            "path": SCHEMA.DOCUMENT_ROOT_PATH,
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
            "path": SCHEMA.DOCUMENT_ROOT_PATH,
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
        SCHEMA.failure("x.json", "", SCHEMA.Rule.KIND_UNKNOWN)
    ]


def test_record_kind_loads_its_named_schema(check_root: Path) -> None:
    """A kind with its own file is validated against that file."""
    store = SCHEMA.SchemaStore(check_root)
    record = SCHEMA.Record("x.json", _check_record())

    assert SCHEMA.schema_for_kind(check_root, SCHEMA.REPORT_KIND) == CHECK_SCHEMA
    assert SCHEMA.validate_kind(store, record) == []


def test_invalid_record_exits_65_naming_file_path_and_rule(
    tmp_path: Path, check_root: Path
) -> None:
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
    assert _validate_check_record(check_root, data) == []
    assert data["status"] == SCHEMA.Verdict.FAIL
    assert data["failures"] == [
        {
            "file": BROKEN_RECEIPT,
            "schema": f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}",
            "path": "$.status",
            "rule": "enum",
        }
    ]
    assert f"{BROKEN_RECEIPT} $.status enum" in _run(root).stdout


def test_failures_never_carry_the_offending_value(
    tmp_path: Path, check_root: Path
) -> None:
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
    assert _validate_check_record(check_root, json.loads(completed.stdout)) == []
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
        "path": SCHEMA.DOCUMENT_ROOT_PATH,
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
    words = (
        "Audience:",
        "--root",
        "--json",
        "--yaml",
        str(int(READ_TOOLS.ReadExit.DATA)),
    )
    for word in words:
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
        "path": SCHEMA.DOCUMENT_ROOT_PATH,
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
        "schema": undrafted,
        "path": SCHEMA.DOCUMENT_ROOT_PATH,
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


def _store_error(store: object, method: str, argument: str) -> tuple[object, ...]:
    """Call one store method expected to refuse its schema.

    :param store: The `SchemaStore` under test.
    :param method: Name of the method to call.
    :param argument: The schema path or tree passed to it.
    :returns: The arguments of the raised `SchemaUnusable`.
    """
    with pytest.raises(SCHEMA.SchemaUnusable) as caught:
        getattr(store, method)(argument)
    return caught.value.args


def test_store_refusals_name_the_schema(tmp_path: Path) -> None:
    """Each refusal of the store carries the root-relative schema path."""
    root = _fixture_root(tmp_path)
    _write(root, DOCUMENT_SCHEMA, _schema(DOCUMENT_SCHEMA, {"required": 5}))
    unnamed = f"{SCHEMA.INSTALLED_SCHEMA_TREE}/unnamed.schema.json"
    _write(root, unnamed, {"$schema": SCHEMA.METASCHEMA})
    undrafted = f"{SCHEMA.ROOT_SCHEMA_TREE}/undrafted.schema.json"
    _write(root, undrafted, {"$id": SCHEMA_ID_BASE + undrafted})
    store = SCHEMA.SchemaStore(root)

    assert _store_error(store, "validator", DOCUMENT_SCHEMA) == (DOCUMENT_SCHEMA,)
    assert _store_error(store, "registry", SCHEMA.INSTALLED_SCHEMA_TREE) == (unnamed,)
    assert _store_error(store, "registry", SCHEMA.ROOT_SCHEMA_TREE) == (undrafted,)


def test_each_tree_resolves_references_through_its_own_registry(
    tmp_path: Path,
) -> None:
    """A root copy with the installed `$id` never answers an installed `$ref`."""
    root = _fixture_root(tmp_path)
    copy = f"{SCHEMA.ROOT_SCHEMA_TREE}/shared.schema.json"
    _write(
        root,
        copy,
        {
            "$schema": SCHEMA.METASCHEMA,
            "$id": SCHEMA_ID_BASE + SHARED_SCHEMA,
            "$defs": {"status": {"enum": [STATUS.BLOCKED]}},
        },
    )

    data = SCHEMA.check(root)

    assert data["failures"] == []
    assert data["status"] == STATUS.PASS


def test_schema_outside_the_trees_validates_with_an_empty_registry(
    tmp_path: Path,
) -> None:
    """A local schema without `$id`, outside every tree, still validates."""
    root = _fixture_root(tmp_path)
    _write(
        root, "config/local.schema.json", _closed(["name"], {"$schema": {}, "name": {}})
    )
    _write(root, "config/item.json", {"$schema": "local.schema.json", "name": 1})
    _write(root, "config/bad.json", {"$schema": "local.schema.json"})

    store = SCHEMA.SchemaStore(root)
    good = SCHEMA.read_record(root, "config/item.json")
    bad = SCHEMA.read_record(root, "config/bad.json")

    assert SCHEMA.validate_record(store, good, "config/local.schema.json") == []
    assert SCHEMA.validate_record(store, bad, "config/local.schema.json") == [
        {
            "file": "config/bad.json",
            "schema": "config/local.schema.json",
            "path": SCHEMA.DOCUMENT_ROOT_PATH,
            "rule": "required",
        }
    ]
    assert store.registries == {}


def test_committed_files_refuses_a_root_git_cannot_list(tmp_path: Path) -> None:
    """A directory outside any checkout raises with the stated message."""
    with pytest.raises(RuntimeError) as caught:
        SCHEMA.committed_files(tmp_path)

    assert str(caught.value) == SCHEMA.GIT_LIST_FAILED


def test_schema_files_lists_only_committed_schemas_inside_the_trees(
    tmp_path: Path,
) -> None:
    """Plain JSON in a tree and schemas outside the trees are not schema files."""
    root = _fixture_root(tmp_path)
    _write(root, f"{SCHEMA.ROOT_SCHEMA_TREE}/notes.json", {"kind": FIXTURE_KIND})
    _write(root, f"config/other{SCHEMA.SCHEMA_SUFFIX}", {})
    installed = f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}"

    assert SCHEMA.schema_files(root) == sorted(
        [installed, SHARED_SCHEMA, DOCUMENT_SCHEMA, SCHEMA.MANIFEST_SCHEMA]
    )
    assert SCHEMA.schema_files(root, (SCHEMA.INSTALLED_SCHEMA_TREE,)) == [
        installed,
        SHARED_SCHEMA,
    ]


@pytest.mark.parametrize(
    ("path", "tree"),
    [
        (DOCUMENT_SCHEMA, SCHEMA.ROOT_SCHEMA_TREE),
        (SHARED_SCHEMA, SCHEMA.INSTALLED_SCHEMA_TREE),
        (f"config/other{SCHEMA.SCHEMA_SUFFIX}", None),
        (f"{SCHEMA.ROOT_SCHEMA_TREE}x/a{SCHEMA.SCHEMA_SUFFIX}", None),
    ],
)
def test_schema_tree_names_the_tree_holding_a_path(path: str, tree: str | None) -> None:
    """A path belongs to the tree it sits under, or to none."""
    assert SCHEMA.schema_tree(path) == tree


def test_unreadable_record_keeps_its_path_and_is_not_parsed(tmp_path: Path) -> None:
    """A file that does not parse reads back as an unparsed record."""
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    (tmp_path / "text.json").write_bytes(b"\xff")

    for name in ("bad.json", "text.json", "absent.json"):
        assert SCHEMA.read_record(tmp_path, name) == SCHEMA.Record(
            name, None, parsed=False
        )
    (tmp_path / "ok.json").write_text('{"a": "\\u00e9"}', encoding="utf-8")
    assert SCHEMA.read_record(tmp_path, "ok.json") == SCHEMA.Record(
        "ok.json", {"a": "\u00e9"}
    )


@pytest.mark.parametrize("body", ["[]", "{"])
def test_schema_that_is_not_an_object_is_unusable(tmp_path: Path, body: str) -> None:
    """A schema file must parse as one JSON object."""
    (tmp_path / "s.schema.json").write_text(body, encoding="utf-8")

    with pytest.raises(SCHEMA.SchemaUnusable) as caught:
        SCHEMA.load_schema(tmp_path, "s.schema.json")

    assert caught.value.args == ("s.schema.json",)


class _Error:
    """A validation error stand-in carrying only what `failures_of` reads."""

    def __init__(self, index: int) -> None:
        """Place one error at its own JSON path.

        :param index: Distinguishes the path.
        """
        self.json_path = f"$.k{index:03d}"
        self.validator = "type"


@pytest.mark.parametrize(
    ("count", "truncated"),
    [
        (SCHEMA.MAX_FAILURES_PER_RECORD, False),
        (SCHEMA.MAX_FAILURES_PER_RECORD + 1, True),
    ],
)
def test_truncation_marker_appears_only_past_the_bound(
    count: int, truncated: bool
) -> None:
    """The bound itself fits; one more error adds the exact marker."""
    errors = [_Error(index) for index in range(count)]

    failures = SCHEMA.failures_of("x.json", DOCUMENT_SCHEMA, errors)

    assert len(failures) == SCHEMA.MAX_FAILURES_PER_RECORD + int(truncated)
    marker = SCHEMA.failure("x.json", DOCUMENT_SCHEMA, SCHEMA.Rule.TRUNCATED)
    assert (failures[-1] == marker) is truncated


def test_unparsable_schema_file_fails_the_metaschema_check(tmp_path: Path) -> None:
    """A schema file that does not parse is named with the metaschema."""
    (tmp_path / "s.schema.json").write_text("{", encoding="utf-8")

    assert SCHEMA.check_metaschema(tmp_path, "s.schema.json") == [
        {
            "file": "s.schema.json",
            "schema": SCHEMA.METASCHEMA,
            "path": SCHEMA.DOCUMENT_ROOT_PATH,
            "rule": SCHEMA.Rule.UNPARSABLE.value,
        }
    ]


def test_validate_record_names_each_unusable_case_exactly(tmp_path: Path) -> None:
    """Missing, metaschema-invalid and unresolvable schemas fail exactly."""
    root = _fixture_root(tmp_path)
    broken = f"{SCHEMA.ROOT_SCHEMA_TREE}/broken.schema.json"
    _write(root, broken, _schema(broken, {"required": 5}))
    dangling = f"{SCHEMA.ROOT_SCHEMA_TREE}/dangling.schema.json"
    _write(root, dangling, _schema(dangling, {"$ref": "absent.schema.json"}))
    store = SCHEMA.SchemaStore(root)
    record = SCHEMA.read_record(root, "config/document.json")
    absent = f"{SCHEMA.ROOT_SCHEMA_TREE}/absent.schema.json"

    def expected(schema: str, rule: SCHEMA.Rule) -> list[dict[str, str]]:
        """Build the one failure a case yields.

        :param schema: Schema of the case.
        :param rule: Rule of the case.
        :returns: The expected failure list.
        """
        return [SCHEMA.failure("config/document.json", schema, rule)]

    cases = [
        (absent, SCHEMA.Rule.SCHEMA_MISSING),
        ("/abs.schema.json", SCHEMA.Rule.SCHEMA_MISSING),
        (broken, SCHEMA.Rule.SCHEMA_UNUSABLE),
        (dangling, SCHEMA.Rule.SCHEMA_UNUSABLE),
    ]
    for schema, rule in cases:
        assert SCHEMA.validate_record(store, record, schema) == expected(schema, rule)


@pytest.mark.parametrize(
    ("path", "inside"),
    [
        ("a/b.json", True),
        ("/a/b.json", False),
        ("a/../b.json", False),
        ("../b.json", False),
    ],
)
def test_inside_root_refuses_absolute_and_parent_paths(path: str, inside: bool) -> None:
    """Only relative paths without a parent step stay inside the root."""
    assert SCHEMA.inside_root(path) is inside


@pytest.mark.parametrize("kind", [None, "", "sub/nested"])
def test_schema_for_kind_refuses_a_missing_or_nested_kind(
    tmp_path: Path, kind: str | None
) -> None:
    """A kind must be one path segment naming an existing root schema."""
    nested = tmp_path / SCHEMA.ROOT_SCHEMA_TREE / f"sub/nested{SCHEMA.SCHEMA_SUFFIX}"
    nested.parent.mkdir(parents=True)
    nested.write_text("{}", encoding="utf-8")

    with pytest.raises(LookupError) as caught:
        SCHEMA.schema_for_kind(tmp_path, kind)

    assert caught.value.args == (kind,)


def test_record_without_a_kind_is_refused_by_kind(tmp_path: Path) -> None:
    """A record with no `kind` fails as an unknown kind, even when a file exists."""
    for name in ("", "None"):
        path = tmp_path / SCHEMA.ROOT_SCHEMA_TREE / f"{name}{SCHEMA.SCHEMA_SUFFIX}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    store = SCHEMA.SchemaStore(tmp_path)

    assert SCHEMA.validate_kind(store, SCHEMA.Record("r.json", {})) == [
        SCHEMA.failure("r.json", "", SCHEMA.Rule.KIND_UNKNOWN)
    ]


def test_result_schemas_skip_malformed_entries_and_keep_the_rest() -> None:
    """A malformed command, kind, verb table or verb never hides a later one."""
    good = {
        "report_kind": FIXTURE_KIND,
        "subcommands": {FIXTURE_VERB: {"result_schema": RESULT_SCHEMA}},
    }
    manifest = {
        "commands": {
            "a.py": "text",
            "b.py": {"report_kind": 1, "subcommands": {}},
            "c.py": {"report_kind": FIXTURE_KIND, "subcommands": []},
            "d.py": {"report_kind": "other", "subcommands": {"x": "y", "z": {}}},
            "e.py": good,
        }
    }

    assert SCHEMA.result_schemas(manifest) == {
        (FIXTURE_KIND, FIXTURE_VERB): f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}"
    }
    assert SCHEMA.result_schemas(None) == {}
    assert SCHEMA.result_schemas([manifest]) == {}


@pytest.mark.parametrize(
    ("path", "value", "schema"),
    [
        ("a.json", [], None),
        ("a.json", {"$schema": "https://example.invalid/s"}, None),
        ("a.json", {"$schema": "http://example.invalid/s"}, None),
        ("a.json", {"$schema": 5}, None),
        ("a/b.json", {"$schema": "./c.schema.json"}, "a/c.schema.json"),
        ("a/b.json", {"$schema": "../c.schema.json"}, "c.schema.json"),
        ("b.json", {"$schema": "../../c.schema.json"}, "../../c.schema.json"),
    ],
)
def test_document_schema_resolves_local_names_only(
    path: str, value: object, schema: str | None
) -> None:
    """URLs and non-text names pair nothing; local names resolve from the file."""
    assert SCHEMA.document_schema(SCHEMA.Record(path, value)) == schema


def test_check_lists_each_schema_file_with_the_metaschema(tmp_path: Path) -> None:
    """Every schema file is one exact metaschema entry."""
    root = _fixture_root(tmp_path)

    validated = SCHEMA.check(root)["validated"]

    assert [item for item in validated if item["schema"] == SCHEMA.METASCHEMA] == [
        {
            "file": path,
            "schema": SCHEMA.METASCHEMA,
            "pairing": SCHEMA.Pairing.METASCHEMA.value,
        }
        for path in SCHEMA.schema_files(root)
    ]


def test_check_walks_plain_json_in_a_tree_and_schemas_outside(
    tmp_path: Path,
) -> None:
    """Only a schema file inside a tree is skipped as a record."""
    root = _fixture_root(tmp_path)
    notes = f"{SCHEMA.ROOT_SCHEMA_TREE}/notes.json"
    _write(root, notes, {"kind": FIXTURE_KIND})
    outside = f"config/other{SCHEMA.SCHEMA_SUFFIX}"
    _write(root, outside, {"kind": FIXTURE_KIND})

    assert SCHEMA.check(root)["unpaired"] == [
        {"file": outside, "kind": FIXTURE_KIND},
        {"file": notes, "kind": FIXTURE_KIND},
    ]


def test_check_keeps_walking_after_an_unparsable_record(tmp_path: Path) -> None:
    """A broken first record does not stop the walk."""
    root = _fixture_root(tmp_path)
    (root / "aa.json").write_text("{", encoding="utf-8")
    git(root, "add", "aa.json")

    data = SCHEMA.check(root)

    assert data["failures"] == [SCHEMA.failure("aa.json", "", SCHEMA.Rule.UNPARSABLE)]
    assert RECEIPT in [item["file"] for item in data["validated"]]


def test_uncommitted_manifest_fails_and_receipts_fall_back_to_their_kind(
    tmp_path: Path,
) -> None:
    """A manifest left only on disk is missing; its receipt is checked by kind."""
    root = _fixture_root(tmp_path)
    git(root, "rm", "-q", "--cached", SCHEMA.MANIFEST)

    data = SCHEMA.check(root)

    assert data["status"] == SCHEMA.Verdict.FAIL
    assert data["failures"] == [
        SCHEMA.failure(
            SCHEMA.MANIFEST, SCHEMA.MANIFEST_SCHEMA, SCHEMA.Rule.RECORD_MISSING
        ),
        SCHEMA.failure(RECEIPT, "", SCHEMA.Rule.KIND_UNKNOWN),
    ]
    assert data["unpaired"] == []
    assert all(item["pairing"] != SCHEMA.Pairing.RESULT for item in data["validated"])


def test_uncommitted_manifest_schema_fails(tmp_path: Path) -> None:
    """The manifest schema must be committed, not only present on disk."""
    root = _fixture_root(tmp_path)
    git(root, "rm", "-q", "--cached", SCHEMA.MANIFEST_SCHEMA)

    assert SCHEMA.check(root)["failures"] == [
        SCHEMA.failure(
            SCHEMA.MANIFEST, SCHEMA.MANIFEST_SCHEMA, SCHEMA.Rule.SCHEMA_MISSING
        )
    ]


def test_summary_counts_each_list_and_names_each_failure() -> None:
    """The terminal summary is the status, four counts and one line per failure."""
    base = _check_record()
    data = SCHEMA.result(
        base["validated"],
        [
            {
                "file": "a.json",
                "schema": DOCUMENT_SCHEMA,
                "path": "$.x",
                "rule": "enum",
            },
            SCHEMA.failure("b.json", "", SCHEMA.Rule.UNPARSABLE),
        ],
        base["unpaired"],
        base["inventory"],
    )

    assert SCHEMA.summary(data) == [
        f"Schema check: {SCHEMA.Verdict.FAIL} (1 validated, 2 failures, 1 unpaired, 1 inventory)",
        "  a.json $.x enum",
        f"  b.json {SCHEMA.DOCUMENT_ROOT_PATH} {SCHEMA.Rule.UNPARSABLE}",
    ]


def test_receipt_without_an_operation_fails_by_its_kind(
    tmp_path: Path, check_root: Path
) -> None:
    """A receipt no manifest verb pairs is checked by kind and fails as 65."""
    root = _fixture_root(tmp_path)
    receipt = f"{SCHEMA.RECEIPTS_DIRECTORY}/no-operation.json"
    _write(root, receipt, {"kind": FIXTURE_KIND, "status": STATUS.PASS})

    completed = _run(root, "--json")
    data = json.loads(completed.stdout)

    assert completed.returncode == READ_TOOLS.ReadExit.DATA
    assert _validate_check_record(check_root, data) == []
    assert data["failures"] == [SCHEMA.failure(receipt, "", SCHEMA.Rule.KIND_UNKNOWN)]
    assert data["unpaired"] == []


def test_receipt_without_an_operation_validates_against_its_kind_file(
    tmp_path: Path,
) -> None:
    """A receipt whose kind names a root schema is validated against it."""
    root = _fixture_root(tmp_path)
    kind_schema = f"{SCHEMA.ROOT_SCHEMA_TREE}/{FIXTURE_KIND}{SCHEMA.SCHEMA_SUFFIX}"
    _write(
        root,
        kind_schema,
        _schema(kind_schema, _closed(["kind"], {"kind": {"const": FIXTURE_KIND}})),
    )
    good = f"{SCHEMA.RECEIPTS_DIRECTORY}/good.json"
    _write(root, good, {"kind": FIXTURE_KIND})
    bad = f"{SCHEMA.RECEIPTS_DIRECTORY}/bad.json"
    _write(root, bad, {"kind": FIXTURE_KIND, "extra": 1})

    data = SCHEMA.check(root)

    kind_entries = [
        item for item in data["validated"] if item["pairing"] == SCHEMA.Pairing.KIND
    ]
    assert kind_entries == [
        {"file": bad, "schema": kind_schema, "pairing": SCHEMA.Pairing.KIND},
        {"file": good, "schema": kind_schema, "pairing": SCHEMA.Pairing.KIND},
    ]
    assert data["failures"] == [
        {
            "file": bad,
            "schema": kind_schema,
            "path": SCHEMA.DOCUMENT_ROOT_PATH,
            "rule": "additionalProperties",
        }
    ]
    assert SCHEMA.check_by_kind(
        SCHEMA.SchemaStore(root), SCHEMA.Record("x.json", {})
    ) == ([], [SCHEMA.failure("x.json", "", SCHEMA.Rule.KIND_UNKNOWN)])


def test_records_outside_the_receipts_directory_are_never_checked_by_kind(
    tmp_path: Path,
) -> None:
    """Only a receipt falls back to its kind; other kinds are listed unpaired."""
    root = _fixture_root(tmp_path)
    _write(root, "results/other.json", {"kind": FIXTURE_KIND})

    data = SCHEMA.check(root)

    assert data["failures"] == []
    assert data["unpaired"] == [{"file": "results/other.json", "kind": FIXTURE_KIND}]


@pytest.mark.parametrize(
    ("path", "receipt"),
    [
        (RECEIPT, True),
        (f"{SCHEMA.RECEIPTS_DIRECTORY}-old/a.json", False),
        ("results/a.json", False),
    ],
)
def test_is_receipt_matches_the_receipts_directory_only(
    path: str, receipt: bool
) -> None:
    """Only paths under the receipts directory are receipts."""
    assert SCHEMA.is_receipt(path) is receipt


def test_metaschema_pass_applies_format_checks(tmp_path: Path) -> None:
    """A schema with an invalid regular expression is named by the metaschema."""
    (tmp_path / "s.schema.json").write_text(
        json.dumps({"$schema": SCHEMA.METASCHEMA, "pattern": "["}), encoding="utf-8"
    )

    assert SCHEMA.check_metaschema(tmp_path, "s.schema.json") == [
        {
            "file": "s.schema.json",
            "schema": SCHEMA.METASCHEMA,
            "path": "$.pattern",
            "rule": "format",
        }
    ]


def test_failed_tree_names_its_culprit_and_is_not_loaded_again(
    tmp_path: Path,
) -> None:
    """The record names the schema at fault; a repaired file stays refused."""
    root = _fixture_root(tmp_path)
    undrafted = f"{SCHEMA.INSTALLED_SCHEMA_TREE}/undrafted.schema.json"
    _write(root, undrafted, {"$id": SCHEMA_ID_BASE + undrafted})
    store = SCHEMA.SchemaStore(root)
    record = SCHEMA.read_record(root, RECEIPT)
    installed = f"{SCHEMA.SKILL_DIRECTORY}/{RESULT_SCHEMA}"

    first = SCHEMA.validate_record(store, record, installed)
    _write(root, undrafted, _schema(undrafted, {}))
    again = SCHEMA.validate_record(store, record, installed)

    expected = [SCHEMA.failure(RECEIPT, undrafted, SCHEMA.Rule.SCHEMA_UNUSABLE)]
    assert first == again == expected
    assert store.broken == {SCHEMA.INSTALLED_SCHEMA_TREE: undrafted}
    with pytest.raises(SCHEMA.SchemaUnusable) as caught:
        store.registry(SCHEMA.INSTALLED_SCHEMA_TREE)
    assert caught.value.schema == undrafted
    assert caught.value.args == (undrafted,)


def _entries(count: int) -> list[dict[str, str]]:
    """Build distinct unpaired entries.

    :param count: How many entries.
    :returns: Entries with distinct files.
    """
    return [
        {"file": f"r{index:03d}.json", "kind": FIXTURE_KIND} for index in range(count)
    ]


@pytest.mark.parametrize(
    ("count", "cut"),
    [(SCHEMA.MAX_LISTED_ENTRIES, False), (SCHEMA.MAX_LISTED_ENTRIES + 1, True)],
)
def test_each_list_is_bounded_and_its_true_count_kept(count: int, cut: bool) -> None:
    """Past the bound a list is cut, named in truncated, and counted in full."""
    entry = {
        "file": "v.json",
        "schema": DOCUMENT_SCHEMA,
        "pairing": SCHEMA.Pairing.MANIFEST.value,
    }
    failure = SCHEMA.failure("f.json", "", SCHEMA.Rule.UNPARSABLE)
    entries = _entries(count)

    data = SCHEMA.result([entry] * count, [failure] * count, entries, [entry] * count)

    names = ["validated", "failures", "unpaired", "inventory"]
    assert data["counts"] == dict.fromkeys(names, count)
    assert data["truncated"] == (names if cut else [])
    assert data["unpaired"] == entries[: SCHEMA.MAX_LISTED_ENTRIES]
    for name in names:
        assert len(data[name]) == SCHEMA.MAX_LISTED_ENTRIES
    assert data["status"] == SCHEMA.Verdict.FAIL
    assert SCHEMA.result([], [], [], [])["status"] == SCHEMA.Verdict.PASS


def test_summary_names_the_cut_lists_and_true_counts() -> None:
    """A cut list is named once, with the bound, under the true counts."""
    extra = SCHEMA.MAX_LISTED_ENTRIES + 1
    entry = {
        "file": "v.json",
        "schema": DOCUMENT_SCHEMA,
        "pairing": SCHEMA.Pairing.RESULT.value,
    }
    data = SCHEMA.result([], [], _entries(extra), [entry] * extra)

    counts = f"0 validated, 0 failures, {extra} unpaired, {extra} inventory"
    assert SCHEMA.summary(data) == [
        f"Schema check: {SCHEMA.Verdict.PASS} ({counts})",
        f"  listed at most {SCHEMA.MAX_LISTED_ENTRIES} each of: unpaired, inventory",
    ]


def test_store_refusal_carries_the_schema_attribute() -> None:
    """The refusal keeps the schema both as its argument and its attribute."""
    refusal = SCHEMA.SchemaUnusable(DOCUMENT_SCHEMA)

    assert refusal.args == (DOCUMENT_SCHEMA,)
    assert refusal.schema == DOCUMENT_SCHEMA


def test_bootstrap_path_sits_in_the_skill_directory_of_the_same_checkout() -> None:
    """The bootstrap is found from `tools/` through the one skill directory name."""
    layout = import_module("skillkit.layout")

    assert layout.bootstrap_path(REPO_ROOT / "tools") == (
        REPO_ROOT / layout.SKILL_DIRECTORY / layout.BOOTSTRAP
    )
    assert layout.bootstrap_path(REPO_ROOT / "tools").is_file()
    assert SCHEMA.SKILL_DIRECTORY == layout.SKILL_DIRECTORY


def test_committed_path_that_is_not_utf_8_is_listed(tmp_path: Path) -> None:
    """A tracked file name with bytes outside UTF-8 decodes as the OS does."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    name = os.fsdecode(b"r\xff.json")
    try:
        (root / name).write_text("{}", encoding="utf-8")
    except (OSError, UnicodeError):
        pytest.skip("this file system refuses names outside UTF-8")
    git(root, "add", "--", name)

    assert SCHEMA.committed_files(root) == [name]
