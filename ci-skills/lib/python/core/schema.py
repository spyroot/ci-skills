"""Load and validate the schemas shipped with the installed skill.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from lib.python.core.cli_api import response_decoder
from lib.python.core.json_types import JSONObject
from lib.python.core.paths import SKILL_ROOT

if TYPE_CHECKING:
    from jsonschema import Draft202012Validator

SCHEMA_DIRECTORY: Final = SKILL_ROOT / "schemas"
TOOLBOX_SCHEMA: Final = "toolbox.schema.json"


class SpecificationError(ValueError):
    """A supplied document does not satisfy its installed schema."""


def load_schema(name: str) -> JSONObject:
    """Read a schema by its path relative to the installed schema directory.

    :param name: Relative schema path declared by the consuming operation.
    :returns: The installed JSON Schema object.
    :raises OSError: If the installed schema cannot be read.
    :raises ValueError: If the installed JSON is malformed.
    :raises TypeError: If the installed schema is not a JSON object.
    :raises RecursionError: If the schema exceeds the supported nesting depth.
    """  # noqa: DOC502,DOC503 - Schema file readers and validators propagate failures.
    value = response_decoder().decode(
        (SCHEMA_DIRECTORY / name).read_text(encoding="utf-8")
    )
    if not isinstance(value, Mapping):
        raise TypeError("schema_object_required")
    return value


def specification_validator(name: str) -> Draft202012Validator:
    """Build a validator that resolves every installed schema locally.

    :param name: Relative path of the authoritative installed schema.
    :returns: Draft 2020-12 validator whose registry holds every installed schema,
        so a ``$ref`` to a sibling schema never triggers network retrieval.
    :raises OSError: If a required installed schema is unavailable.
    :raises ValueError: If an installed schema document is malformed.
    :raises TypeError: If an installed schema document is not a JSON object.
    :raises SchemaError: If an installed schema fails its meta-schema.
    :raises KeyError: If an installed dependency schema lacks its required $id.
    """  # noqa: DOC502,DOC503 - Schema file readers and validators propagate failures.
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    resources = []
    for path in sorted(SCHEMA_DIRECTORY.rglob("*.schema.json")):
        schema = load_schema(path.relative_to(SCHEMA_DIRECTORY).as_posix())
        Draft202012Validator.check_schema(schema)
        resources.append((str(schema["$id"]), Resource.from_contents(schema)))
    registry = Registry().with_resources(resources)
    return Draft202012Validator(load_schema(name), registry=registry)


def validate_specification(document: JSONObject, name: str) -> None:
    """Validate a document against installed schemas without network retrieval.

    :param document: Caller-supplied specification to validate before mutation.
    :param name: Relative path of its authoritative installed schema.
    :raises SpecificationError: If a field violates the schema; the diagnostic
        identifies its path and rule without exposing the supplied value.
    :raises OSError: If a required installed schema is unavailable.
    :raises ValueError: If an installed schema document is malformed.
    :raises TypeError: If an installed schema document is not a JSON object.
    :raises SchemaError: If an installed schema fails its meta-schema.
    :raises KeyError: If an installed dependency schema lacks its required $id.
    :raises RecursionError: If a schema exceeds the supported nesting depth.
    """  # noqa: DOC502,DOC503 - Schema file readers and validators propagate failures.
    from jsonschema.exceptions import ValidationError

    validator = specification_validator(name)
    try:
        validator.validate(document)
    except ValidationError as exc:
        location = "/".join(str(part) for part in exc.absolute_path) or "/"
        raise SpecificationError(
            f"invalid_specification:{location}:{exc.validator}"
        ) from None
