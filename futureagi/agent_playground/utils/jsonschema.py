"""JSON Schema validation with local-only reference resolution."""

from __future__ import annotations

from typing import Any, NoReturn, cast
from urllib.parse import urlparse

import jsonschema
from jsonschema.protocols import Validator
from referencing import Registry
from referencing.exceptions import Unretrievable

_EXTERNAL_REFERENCE_MESSAGE = "External JSON Schema references are not allowed"
_REFERENCE_KEYWORDS = ("$ref", "$dynamicRef", "$recursiveRef")
_SCHEMA_MAP_KEYWORDS = frozenset(
    {
        "properties",
        "patternProperties",
        "definitions",
        "$defs",
        "dependencies",
        "dependentSchemas",
    }
)
_SCHEMA_ARRAY_KEYWORDS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_SINGLE_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "additionalItems",
        "contains",
        "contentSchema",
        "if",
        "items",
        "not",
        "propertyNames",
        "then",
        "else",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)
_OPAQUE_KEYWORDS = frozenset({"default", "const", "enum", "examples"})


def _deny_remote_reference(uri: str) -> NoReturn:
    raise Unretrievable(uri)


_LOCAL_REGISTRY = cast(Any, Registry)(retrieve=_deny_remote_reference)


def _is_local_reference(reference: Any) -> bool:
    return isinstance(reference, str) and (reference == "" or reference.startswith("#"))


def _validate_schema_uri(value: dict[str, Any]) -> None:
    schema_uri = value.get("$schema")
    if schema_uri is None:
        return
    if not isinstance(schema_uri, str):
        raise jsonschema.SchemaError("$schema must be a URI string")
    try:
        urlparse(schema_uri)
    except ValueError as e:
        raise jsonschema.SchemaError("$schema must be a valid URI") from e


def _reject_external_references(value: Any) -> None:
    """Reject URI-bearing schema keywords outside the current document."""
    if not isinstance(value, dict):
        return

    _validate_schema_uri(value)
    for keyword in _REFERENCE_KEYWORDS:
        reference = value.get(keyword)
        if reference is not None and not _is_local_reference(reference):
            raise jsonschema.SchemaError(_EXTERNAL_REFERENCE_MESSAGE)

    schema_id = value.get("$id")
    if (
        schema_id is not None
        and isinstance(schema_id, str)
        and not _is_local_reference(schema_id)
    ):
        raise jsonschema.SchemaError(_EXTERNAL_REFERENCE_MESSAGE)

    for keyword, child in value.items():
        if keyword in _REFERENCE_KEYWORDS or keyword in {"$id", "$schema"}:
            continue
        if keyword in _OPAQUE_KEYWORDS:
            continue
        if keyword in _SCHEMA_MAP_KEYWORDS:
            if isinstance(child, dict):
                for subschema in child.values():
                    _reject_external_references(subschema)
            continue
        if keyword in _SCHEMA_ARRAY_KEYWORDS:
            if isinstance(child, list):
                for subschema in child:
                    _reject_external_references(subschema)
            continue
        if keyword in _SCHEMA_SINGLE_KEYWORDS:
            if keyword == "items" and isinstance(child, list):
                for subschema in child:
                    _reject_external_references(subschema)
            else:
                _reject_external_references(child)
            continue
        if isinstance(child, dict):
            _reject_external_references(child)
        elif isinstance(child, list):
            for item in child:
                _reject_external_references(item)


def reject_external_references(schema: Any) -> None:
    """Reject remote, relative, and local-file references without full validation."""
    _reject_external_references(schema)


def _validator_for(schema: Any) -> type[Validator]:
    if not isinstance(schema, dict):
        return cast(type[Validator], jsonschema.Draft202012Validator)
    return cast(type[Validator], jsonschema.validators.validator_for(schema))


def check_schema(
    schema: Any,
    validator: type[Validator] | None = None,
) -> None:
    """Check a schema and reject every non-fragment reference."""
    _reject_external_references(schema)
    (validator or _validator_for(schema)).check_schema(schema)


def validate(instance: Any, schema: Any) -> None:
    """Validate an instance without resolving remote schema references."""
    check_schema(schema)
    validator_cls = _validator_for(schema)
    validator = validator_cls(schema, registry=_LOCAL_REGISTRY)
    validator.validate(instance)
