"""Pair committed records with their schemas and validate them offline.

The requirement owner is docs/phases/CI07-SCHEMA.md, section Validation: this
module loads a schema, validates one record, and names the file, the JSON path
and the rule on failure. Each operation is one callable; `check` composes them
and `tools/check_schemas.py` is its thin main.

A record is paired with a schema only by a rule the repository already states:

- every schema file under a schema tree is checked against the 2020-12
  metaschema (`bless_check_schemas` in `lib/bash/automation/bless.bash`);
- `ci-skills/tools.json` against `schemas/skill-manifest.schema.json`
  (CI07-SCHEMA, Schemas table);
- a JSON document whose `"$schema"` key names a local file, resolved from the
  document's directory (`bless_check_json` in the same library);
- a result whose `kind` and `operation` name a verb with a `result_schema` in
  `ci-skills/tools.json`; the result schemas declare `operation` as that verb.

Which records count toward the status follows CI07-SCHEMA, Validation, Gate:
the check validates every schema against the metaschema and "every committed
record against its schema: `ci-skills/tools.json`, each receipt under
`tests/acceptance/receipts/`". So a result pairing counts only under that
directory; a result paired anywhere else is listed under `inventory` and not
validated. The manifest and `"$schema"` pairings count wherever they occur.
A record that carries `kind` but matches no rule is listed as unpaired.
Diagnostics name the file, the JSON path and the validator keyword only, never
the offending value, as `lib.python.core.schema.validate_specification` does.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, NotRequired, Optional, TypedDict

from lib.python.core.cli_api import response_decoder
from lib.python.core.json_types import JSONObject, JSONValue

from skillkit.endpoint_gate import Verdict
from skillkit.layout import SKILL_DIRECTORY

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import ValidationError
    from referencing import Registry

SCHEMA_VERSION: Final = "1.0"
REPORT_KIND: Final = "schema_check"
METASCHEMA: Final = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_SUFFIX: Final = ".schema.json"
RECORD_PATTERN: Final = "*.json"
ROOT_SCHEMA_TREE: Final = "schemas"
INSTALLED_SCHEMA_TREE: Final = f"{SKILL_DIRECTORY}/schemas"
SCHEMA_TREES: Final = (ROOT_SCHEMA_TREE, INSTALLED_SCHEMA_TREE)
MANIFEST: Final = f"{SKILL_DIRECTORY}/tools.json"
MANIFEST_SCHEMA: Final = f"{ROOT_SCHEMA_TREE}/skill-manifest.schema.json"
DOCUMENT_ROOT_PATH: Final = "$"
# Bounded output: one broken record cannot flood an agent's context.
MAX_FAILURES_PER_RECORD: Final = 20
# Bounded output: each list prints at most this many entries; counts stay true.
MAX_LISTED_ENTRIES: Final = 50
# CI07-SCHEMA, Validation, Gate: the receipts whose results the check validates.
RECEIPTS_DIRECTORY: Final = "tests/acceptance/receipts"
GIT_LIST_FAILED: Final = "cannot list committed files"


class Pairing(StrEnum):
    """Stated rule that paired a record with its schema.

    .. attribute :: METASCHEMA

        A schema file checked against the 2020-12 metaschema.

    .. attribute :: MANIFEST

        `ci-skills/tools.json` checked against the skill-manifest schema.

    .. attribute :: DOCUMENT

        A document that names its local schema in its `"$schema"` key.

    .. attribute :: RESULT

        A result whose kind and operation name a manifest `result_schema`.

    .. attribute :: KIND

        A receipt without a result pairing, checked against its kind's file.
    """

    METASCHEMA = "metaschema"
    MANIFEST = "manifest"
    DOCUMENT = "document_schema"
    RESULT = "result_schema"
    KIND = "kind_schema"


class Rule(StrEnum):
    """Failure rules raised before any schema keyword is evaluated.

    A schema violation reports the failing JSON Schema keyword instead.

    .. attribute :: UNPARSABLE

        The committed JSON file does not parse as one JSON value.

    .. attribute :: SCHEMA_MISSING

        The paired schema file does not exist inside the root.

    .. attribute :: SCHEMA_UNUSABLE

        The paired schema cannot be read, lacks `$id`, or fails its metaschema.

    .. attribute :: KIND_UNKNOWN

        No schema file exists for the record's kind.

    .. attribute :: TRUNCATED

        More failures exist for this record than the output bound allows.

    .. attribute :: RECORD_MISSING

        A record the check requires, the skill manifest, is not committed.
    """

    UNPARSABLE = "json_parse"
    SCHEMA_MISSING = "schema_missing"
    SCHEMA_UNUSABLE = "schema_unusable"
    KIND_UNKNOWN = "kind_unknown"
    TRUNCATED = "failures_truncated"
    RECORD_MISSING = "record_missing"


class Validated(TypedDict):
    """One record checked against one schema.

    .. attribute :: file
        :type: str

        Root-relative POSIX path of the record.

    .. attribute :: schema
        :type: str

        Root-relative schema path, or the metaschema URI.

    .. attribute :: pairing
        :type: str

        Stated rule that paired the two.

    .. attribute :: schema_version
        :type: str

        The record's own `schema_version`, when it carries one.
    """

    file: str
    schema: str
    pairing: str
    schema_version: NotRequired[str]


class Failure(TypedDict):
    """One failing location of one record.

    .. attribute :: file
        :type: str

        Root-relative POSIX path of the record.

    .. attribute :: schema
        :type: str

        Schema the record was checked against, or empty when none applies.

    .. attribute :: path
        :type: str

        JSON path of the failing value, `$` for the whole document.

    .. attribute :: rule
        :type: str

        JSON Schema keyword that failed, or a `Rule` value.
    """

    file: str
    schema: str
    path: str
    rule: str


class Unpaired(TypedDict):
    """A committed record with a kind that no stated rule pairs.

    .. attribute :: file
        :type: str

        Root-relative POSIX path of the record.

    .. attribute :: kind
        :type: str

        The record's `kind` value.
    """

    file: str
    kind: str


class Counts(TypedDict):
    """True totals of each list, before the output bound.

    .. attribute :: validated
        :type: int

        Records checked, with their schema.

    .. attribute :: failures
        :type: int

        Failing locations.

    .. attribute :: unpaired
        :type: int

        Records no stated rule pairs.

    .. attribute :: inventory
        :type: int

        Results listed outside the receipts directory.
    """

    validated: int
    failures: int
    unpaired: int
    inventory: int


class SchemaCheck(TypedDict):
    """The `schema_check` result printed by `tools/check_schemas.py`.

    .. attribute :: schema_version
        :type: str

        Version of this result's schema.

    .. attribute :: kind
        :type: str

        Always `schema_check`.

    .. attribute :: status
        :type: Verdict

        `PASS` without failures, otherwise `FAIL`.

    .. attribute :: counts
        :type: Counts

        True length of each list below, before the output bound.

    .. attribute :: truncated
        :type: list[str]

        Names of the lists cut to `MAX_LISTED_ENTRIES` entries.

    .. attribute :: validated
        :type: list[Validated]

        Every record checked, with its schema.

    .. attribute :: failures
        :type: list[Failure]

        Every failing file, JSON path and rule.

    .. attribute :: unpaired
        :type: list[Unpaired]

        Records with a kind that no stated rule pairs with a schema.

    .. attribute :: inventory
        :type: list[Validated]

        Results paired outside the receipts directory, listed and not validated.
    """

    schema_version: str
    kind: str
    status: Verdict
    counts: Counts
    truncated: list[str]
    validated: list[Validated]
    failures: list[Failure]
    unpaired: list[Unpaired]
    inventory: list[Validated]


class SchemaUnusable(ValueError):
    """A schema cannot be read or compiled into a validator.

    :param schema: Root-relative path of the schema at fault.

    .. attribute :: schema
        :type: str

        Root-relative path of the schema at fault.
    """

    def __init__(self, schema: str) -> None:
        """Name the schema at fault.

        :param schema: Root-relative path of the schema at fault.
        """
        super().__init__(schema)
        self.schema = schema


@dataclass(frozen=True)
class Record:
    """One committed JSON file read from the root.

    :param path: Root-relative POSIX path.
    :param value: Parsed JSON value, or None when it did not parse.
    :param parsed: Whether the file parsed as one JSON value.

    .. attribute :: path
        :type: str

        Root-relative POSIX path.

    .. attribute :: value
        :type: JSONValue

        Parsed JSON value, or None when it did not parse.

    .. attribute :: parsed
        :type: bool

        Whether the file parsed as one JSON value.
    """

    path: str
    value: JSONValue
    parsed: bool = True


@dataclass
class SchemaStore:
    """Schemas of one root, one registry per schema tree.

    The root and installed trees hold copies with equal `$id`s, so each tree
    resolves its own `$ref`s through its own registry and never the network.

    :param root: Repository root that holds the schema trees.

    .. attribute :: root
        :type: Path

        Repository root that holds the schema trees.

    .. attribute :: registries
        :type: MutableMapping[str, Registry]

        Built registries keyed by tree.

    .. attribute :: validators
        :type: MutableMapping[str, Draft202012Validator]

        Compiled validators keyed by root-relative schema path.

    .. attribute :: broken
        :type: MutableMapping[str, str]

        Trees that failed to load, keyed by tree, valued by the schema at fault.
    """

    root: Path
    registries: MutableMapping[str, Registry] = field(default_factory=dict)
    validators: MutableMapping[str, Draft202012Validator] = field(default_factory=dict)
    broken: MutableMapping[str, str] = field(default_factory=dict)

    def validator(self, schema: str) -> Draft202012Validator:
        """Compile, once, the validator of one root-relative schema path.

        :param schema: Root-relative POSIX path of the schema.
        :returns: Draft 2020-12 validator resolving references in its tree.
        :raises SchemaUnusable: If the schema or its tree cannot be loaded, or
            the schema fails its metaschema.
        """
        if schema not in self.validators:
            from jsonschema import Draft202012Validator
            from jsonschema.exceptions import SchemaError
            from referencing import Registry

            document = load_schema(self.root, schema)
            try:
                # A schema that fails its metaschema can crash validation of a
                # record; the metaschema pass reports the schema itself.
                Draft202012Validator.check_schema(document)
            except SchemaError as exc:
                raise SchemaUnusable(schema) from exc
            tree = schema_tree(schema)
            # A schema outside the trees resolves only its own `$ref`s, offline.
            registry = self.registry(tree) if tree else Registry()
            self.validators[schema] = Draft202012Validator(document, registry=registry)
        return self.validators[schema]

    def registry(self, tree: str) -> Registry:
        """Build, once, the registry of every schema in one tree.

        :param tree: Root-relative schema tree.
        :returns: Registry keyed by each schema's `$id`.
        :raises SchemaUnusable: If a schema in the tree lacks `$id` or cannot
            load; a failed tree is remembered and refused again without loading.
        """
        if tree in self.broken:
            raise SchemaUnusable(self.broken[tree])
        if tree not in self.registries:
            try:
                self.registries[tree] = tree_registry(self.root, tree)
            except SchemaUnusable as exc:
                self.broken[tree] = exc.schema
                raise
        return self.registries[tree]


def tree_registry(root: Path, tree: str) -> Registry:
    """Load every committed schema of one tree into one registry.

    :param root: Repository root.
    :param tree: Root-relative schema tree.
    :returns: Registry keyed by each schema's `$id`.
    :raises SchemaUnusable: If a schema in the tree lacks `$id` or cannot load.
    """
    from referencing import Registry, Resource
    from referencing.exceptions import CannotDetermineSpecification

    resources = []
    for schema in schema_files(root, (tree,)):
        document = load_schema(root, schema)
        identifier = document.get("$id")
        if not isinstance(identifier, str):
            raise SchemaUnusable(schema)
        try:
            resource = Resource.from_contents(document)
        except CannotDetermineSpecification as exc:
            raise SchemaUnusable(schema) from exc
        resources.append((identifier, resource))
    return Registry().with_resources(resources)


def committed_files(root: Path, pattern: str = RECORD_PATTERN) -> list[str]:
    """List committed paths matching one pattern, as Git's index holds them.

    :param root: Repository root.
    :param pattern: Git pathspec glob of the files to list.
    :returns: Sorted root-relative POSIX paths that exist in the working tree.
    :raises RuntimeError: If Git cannot list the index.
    :raises OSError: If the Git executable cannot start.
    """  # noqa: DOC503 - Starting the Git process can raise OSError.
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", pattern],
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(GIT_LIST_FAILED) from exc
    paths = (os.fsdecode(raw) for raw in result.stdout.split(b"\0") if raw)
    return sorted(path for path in paths if (root / path).is_file())


def schema_files(root: Path, trees: Iterable[str] = SCHEMA_TREES) -> list[str]:
    """List every committed schema file under the selected trees.

    :param root: Repository root.
    :param trees: Root-relative schema trees to walk.
    :returns: Sorted root-relative POSIX schema paths.
    :raises RuntimeError: If Git cannot list the index.
    :raises OSError: If the Git executable cannot start.
    """  # noqa: DOC502 - committed_files propagates Git failures.
    selected = set(trees)
    return [
        path
        for path in committed_files(root, f"*{SCHEMA_SUFFIX}")
        if schema_tree(path) in selected
    ]


def schema_tree(schema: str) -> Optional[str]:
    """Name the schema tree that holds one schema path.

    :param schema: Root-relative POSIX schema path.
    :returns: The tree, or None for a schema outside every tree.
    """
    # No tree is a prefix of another, so at most one tree holds a path.
    return next((tree for tree in SCHEMA_TREES if schema.startswith(f"{tree}/")), None)


def read_record(root: Path, path: str) -> Record:
    """Read and parse one committed JSON file.

    :param root: Repository root.
    :param path: Root-relative POSIX path.
    :returns: The parsed record, or one marked unparsed.
    """
    try:
        text = (root / path).read_bytes().decode()
        return Record(path, response_decoder().decode(text))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return Record(path, None, parsed=False)


def load_schema(root: Path, schema: str) -> JSONObject:
    """Read one schema object by its root-relative path.

    :param root: Repository root.
    :param schema: Root-relative POSIX schema path.
    :returns: The schema object.
    :raises SchemaUnusable: If the file cannot be read or is not a JSON object.
    """
    record = read_record(root, schema)
    if not record.parsed or not isinstance(record.value, Mapping):
        raise SchemaUnusable(schema)
    return record.value


def json_path(error: ValidationError) -> str:
    """Render where a validation error sits, without its value.

    :param error: One error from a JSON Schema validator.
    :returns: JSON path such as `$.records[0].status`.
    """
    return str(error.json_path)


def failures_of(
    file: str, schema: str, errors: Iterable[ValidationError]
) -> list[Failure]:
    """Turn validator errors into bounded, value-free failures.

    :param file: Root-relative path of the record.
    :param schema: Schema path the record was checked against.
    :param errors: Errors from one validation pass.
    :returns: Failures ordered by path and rule, at most the bound plus one.
    """
    found = sorted(
        {(json_path(error), str(error.validator)) for error in errors},
    )
    failures: list[Failure] = [
        {"file": file, "schema": schema, "path": path, "rule": rule}
        for path, rule in found[:MAX_FAILURES_PER_RECORD]
    ]
    if len(found) > MAX_FAILURES_PER_RECORD:
        failures.append(failure(file, schema, Rule.TRUNCATED))
    return failures


def failure(file: str, schema: str, rule: str) -> Failure:
    """Build a whole-document failure.

    :param file: Root-relative path of the record.
    :param schema: Schema involved, or empty when none applies.
    :param rule: Rule that failed.
    :returns: One failure at the document root.
    """
    return {
        "file": file,
        "schema": schema,
        "path": DOCUMENT_ROOT_PATH,
        "rule": str(rule),
    }


def check_metaschema(root: Path, schema: str) -> list[Failure]:
    """Check one schema file against the 2020-12 metaschema.

    :param root: Repository root.
    :param schema: Root-relative POSIX schema path.
    :returns: Failures; empty when the schema is valid.
    """
    from jsonschema import Draft202012Validator

    try:
        document = load_schema(root, schema)
    except SchemaUnusable:
        return [failure(schema, METASCHEMA, Rule.UNPARSABLE)]
    # The same format checks `check_schema` applies, such as a valid regex.
    meta = Draft202012Validator(
        Draft202012Validator.META_SCHEMA,
        format_checker=Draft202012Validator.FORMAT_CHECKER,
    )
    return failures_of(schema, METASCHEMA, meta.iter_errors(document))


def validate_record(store: SchemaStore, record: Record, schema: str) -> list[Failure]:
    """Validate one parsed record against one root-relative schema.

    :param store: Schemas of the record's root.
    :param record: Parsed committed record.
    :param schema: Root-relative POSIX schema path.
    :returns: Failures; empty when the record is valid.
    """
    if not inside_root(schema) or not (store.root / schema).is_file():
        return [failure(record.path, schema, Rule.SCHEMA_MISSING)]
    try:
        validator = store.validator(schema)
    except SchemaUnusable as exc:
        # Name the schema at fault, which may be another schema of its tree.
        return [failure(record.path, exc.schema, Rule.SCHEMA_UNUSABLE)]
    from referencing.exceptions import Unresolvable

    try:
        return failures_of(record.path, schema, validator.iter_errors(record.value))
    except Unresolvable:
        return [failure(record.path, schema, Rule.SCHEMA_UNUSABLE)]


def inside_root(path: str) -> bool:
    """Tell whether a root-relative path stays inside the root.

    :param path: POSIX path as a pairing rule resolved it.
    :returns: False for an absolute path or one that climbs out with `..`.
    """
    pure = PurePosixPath(path)
    return not pure.is_absolute() and ".." not in pure.parts


def schema_for_kind(root: Path, kind: Optional[str]) -> str:
    """Name the root schema of one record kind, `schemas/<kind>.schema.json`.

    :param root: Repository root.
    :param kind: The record's `kind` value, or None when it has none.
    :returns: Root-relative schema path.
    :raises LookupError: If the kind is missing, has a `/`, or names no file.
    """
    schema = f"{ROOT_SCHEMA_TREE}/{kind}{SCHEMA_SUFFIX}"
    if not kind or "/" in kind or not (root / schema).is_file():
        raise LookupError(kind)
    return schema


def validate_kind(store: SchemaStore, record: Record) -> list[Failure]:
    """Validate a record against the schema its own `kind` names.

    :param store: Schemas of the record's root.
    :param record: Parsed committed record.
    :returns: Failures; a record whose kind has no schema file is refused.
    """
    return check_by_kind(store, record)[1]


def check_by_kind(
    store: SchemaStore, record: Record
) -> tuple[list[Validated], list[Failure]]:
    """Check a record against its kind's file, naming what was checked.

    :param store: Schemas of the record's root.
    :param record: Parsed committed record.
    :returns: The validated entry, if a schema exists, and the failures.
    """
    try:
        schema = schema_for_kind(store.root, record_kind(record))
    except LookupError:
        return [], [failure(record.path, "", Rule.KIND_UNKNOWN)]
    entry = validated_entry(record, schema, Pairing.KIND)
    return [entry], validate_record(store, record, schema)


def record_kind(record: Record) -> Optional[str]:
    """Read a record's `kind` when it is an object carrying a text kind.

    :param record: Parsed committed record.
    :returns: The kind, or None.
    """
    value = record.value
    if isinstance(value, Mapping) and isinstance(value.get("kind"), str):
        return value["kind"]
    return None


def result_schemas(manifest: JSONValue) -> Mapping[tuple[str, str], str]:
    """Map each (report kind, verb) the manifest declares to its result schema.

    :param manifest: Parsed `ci-skills/tools.json`.
    :returns: Root-relative result schema paths keyed by kind and verb.
    """
    pairs: dict[tuple[str, str], str] = {}
    commands = manifest.get("commands") if isinstance(manifest, Mapping) else None
    if not isinstance(commands, Mapping):
        return pairs
    for command in commands.values():
        if not isinstance(command, Mapping):
            continue
        kind, verbs = command.get("report_kind"), command.get("subcommands")
        if not isinstance(kind, str) or not isinstance(verbs, Mapping):
            continue
        for verb, entry in verbs.items():
            schema = entry.get("result_schema") if isinstance(entry, Mapping) else None
            if isinstance(schema, str):
                pairs[(kind, verb)] = f"{SKILL_DIRECTORY}/{schema}"
    return pairs


def document_schema(record: Record) -> Optional[str]:
    """Resolve the local schema a document names in its `"$schema"` key.

    A URL is a draft identifier, not a pairing (`bless_check_json`).

    :param record: Parsed committed record.
    :returns: Root-relative schema path, `..` collapsed, or None.
    """
    value = record.value
    named = value.get("$schema") if isinstance(value, Mapping) else None
    if not isinstance(named, str) or named.startswith("http"):
        return None
    parts: list[str] = []
    for part in (PurePosixPath(record.path).parent / named).parts:
        if part == ".." and parts and parts[-1] != "..":
            parts.pop()
        else:
            parts.append(part)
    return str(PurePosixPath(*parts))


def pairings(
    record: Record, results: Mapping[tuple[str, str], str]
) -> list[tuple[str, Pairing]]:
    """Every schema one record pairs with under the stated rules.

    :param record: Parsed committed record.
    :param results: Result schemas keyed by kind and verb.
    :returns: Schema paths with the rule that paired each.
    """
    found: list[tuple[str, Pairing]] = []
    if record.path == MANIFEST:
        found.append((MANIFEST_SCHEMA, Pairing.MANIFEST))
    named = document_schema(record)
    if named is not None:
        found.append((named, Pairing.DOCUMENT))
    value = record.value
    if isinstance(value, Mapping):
        key = (value.get("kind"), value.get("operation"))
        if all(isinstance(part, str) for part in key) and key in results:
            found.append((results[key], Pairing.RESULT))
    return found


def validated_entry(record: Record, schema: str, pairing: Pairing) -> Validated:
    """Describe one record checked against one schema.

    :param record: Parsed committed record.
    :param schema: Root-relative schema path.
    :param pairing: Stated rule that paired them.
    :returns: Entry carrying the record's own `schema_version` when present.
    """
    entry: Validated = {
        "file": record.path,
        "schema": schema,
        "pairing": pairing.value,
    }
    value = record.value
    if isinstance(value, Mapping) and isinstance(value.get("schema_version"), str):
        entry["schema_version"] = value["schema_version"]
    return entry


def check(root: Path) -> SchemaCheck:
    """Walk the committed records of one root and validate every pairing.

    :param root: Repository root.
    :returns: The `schema_check` result.
    :raises RuntimeError: If Git cannot list the committed files.
    :raises OSError: If the Git executable cannot start.
    """  # noqa: DOC502 - committed_files propagates Git failures.
    store = SchemaStore(root)
    validated: list[Validated] = []
    failures: list[Failure] = []
    unpaired: list[Unpaired] = []
    inventory: list[Validated] = []
    schemas = schema_files(root)
    for schema in schemas:
        validated.append(
            {"file": schema, "schema": METASCHEMA, "pairing": Pairing.METASCHEMA.value}
        )
        failures.extend(check_metaschema(root, schema))
    committed = committed_files(root)
    failures.extend(manifest_presence(committed, schemas))
    manifest = read_record(root, MANIFEST) if MANIFEST in committed else None
    results = result_schemas(manifest.value if manifest else None)
    for path in committed:
        if path.endswith(SCHEMA_SUFFIX) and schema_tree(path):
            continue
        record = read_record(root, path)
        if not record.parsed:
            failures.append(failure(path, "", Rule.UNPARSABLE))
            continue
        paired = pairings(record, results)
        for schema, pairing in paired:
            entry = validated_entry(record, schema, pairing)
            if counts_toward_status(path, pairing):
                validated.append(entry)
                failures.extend(validate_record(store, record, schema))
            else:
                inventory.append(entry)
        kind = record_kind(record)
        if is_receipt(path) and Pairing.RESULT not in {item[1] for item in paired}:
            # CI07-SCHEMA, Gate: each receipt validates, by its kind's file
            # when no manifest verb pairs it.
            entries, found = check_by_kind(store, record)
            validated.extend(entries)
            failures.extend(found)
        elif not paired and kind is not None:
            unpaired.append({"file": path, "kind": kind})
    return result(validated, failures, unpaired, inventory)


def manifest_presence(
    committed: Sequence[str], schemas: Sequence[str]
) -> list[Failure]:
    """Refuse a root whose skill manifest or manifest schema is not committed.

    Without both, no receipt can pair with its result schema.

    :param committed: Committed record paths of the root.
    :param schemas: Committed schema paths of the root.
    :returns: One failure per missing file.
    """
    found: list[Failure] = []
    if MANIFEST not in committed:
        found.append(failure(MANIFEST, MANIFEST_SCHEMA, Rule.RECORD_MISSING))
    if MANIFEST_SCHEMA not in schemas:
        found.append(failure(MANIFEST, MANIFEST_SCHEMA, Rule.SCHEMA_MISSING))
    return found


def is_receipt(path: str) -> bool:
    """Tell whether a record sits under the receipts directory.

    :param path: Root-relative path of the record.
    :returns: True under `RECEIPTS_DIRECTORY`.
    """
    return PurePosixPath(path).is_relative_to(RECEIPTS_DIRECTORY)


def counts_toward_status(path: str, pairing: Pairing) -> bool:
    """Tell whether one pairing is validated into the status (CI07, Gate).

    :param path: Root-relative path of the record.
    :param pairing: Rule that paired it.
    :returns: False for a result paired outside the receipts directory.
    """
    return pairing != Pairing.RESULT or is_receipt(path)


def result(
    validated: Sequence[Validated],
    failures: Sequence[Failure],
    unpaired: Sequence[Unpaired],
    inventory: Sequence[Validated],
) -> SchemaCheck:
    """Assemble the `schema_check` result from its four lists.

    :param validated: Every record checked.
    :param failures: Every failing location.
    :param unpaired: Records no stated rule pairs.
    :param inventory: Results paired outside the receipts directory.
    :returns: The result with its status, true counts and bounded lists.
    """
    counts: Counts = {
        "validated": len(validated),
        "failures": len(failures),
        "unpaired": len(unpaired),
        "inventory": len(inventory),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": REPORT_KIND,
        "status": Verdict.FAIL if failures else Verdict.PASS,
        "counts": counts,
        "truncated": [
            name for name, total in counts.items() if total > MAX_LISTED_ENTRIES
        ],
        "validated": list(validated[:MAX_LISTED_ENTRIES]),
        "failures": list(failures[:MAX_LISTED_ENTRIES]),
        "unpaired": list(unpaired[:MAX_LISTED_ENTRIES]),
        "inventory": list(inventory[:MAX_LISTED_ENTRIES]),
    }


def summary(data: SchemaCheck) -> list[str]:
    """Render a short terminal summary of one result.

    :param data: The `schema_check` result.
    :returns: Lines: the status and true counts, the cut lists, then one
        line per listed failure.
    """
    totals = data["counts"]
    counts = (
        f"{totals['validated']} validated, {totals['failures']} failures, "
        f"{totals['unpaired']} unpaired, {totals['inventory']} inventory"
    )
    lines = [f"Schema check: {data['status']} ({counts})"]
    if data["truncated"]:
        cut = ", ".join(data["truncated"])
        lines.append(f"  listed at most {MAX_LISTED_ENTRIES} each of: {cut}")
    lines.extend(
        f"  {item['file']} {item['path']} {item['rule']}" for item in data["failures"]
    )
    return lines
