"""Generate MCP tool definitions from the committed OpenAPI contract.

The catalog decides which API operations are public MCP tools. The OpenAPI
contract remains the source of truth for their request shapes.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import yaml

from mcp_server.constants import TOOL_GROUPS, validate_tool_group_consent
from mcp_server.input_schemas import without_unused_definitions
from mcp_server.request_headers import ALLOWED_REQUEST_HEADERS

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
SUPPORTED_PARAMETER_LOCATIONS = {"path", "query", "body", "header"}
PATH_PARAMETER_PATTERN = re.compile(r"{([^}]+)}")


class ToolGenerationError(ValueError):
    """Raised when the curated catalog cannot be generated safely."""


def _apply_pagination_policy(
    entry: dict[str, Any],
    input_schema: dict[str, Any],
    request_mapping: dict[str, list[str]],
) -> None:
    """Cap reviewed MCP page sizes without changing the REST contract.

    Only a ceiling is applied. The policy deliberately cannot set a default:
    every one of these endpoints already applies its own default page size when
    the parameter is omitted, so injecting one here would silently resize pages
    for MCP callers while claiming the REST contract is untouched. A page number
    marked `{last: true}` also takes `last`, which the paginator reads as the
    last page and Swagger 2.0 cannot spell as a union.
    """
    policy = entry.get("pagination", {})
    if not isinstance(policy, dict):
        raise ToolGenerationError(f"Invalid pagination policy for {entry['name']}")
    for field, bounds in policy.items():
        schema = input_schema["properties"].get(field, {})
        if (
            bounds == {"last": True}
            and field in request_mapping["query"]
            and schema.get("type") == "integer"
        ):
            description = schema.pop("description", None)
            input_schema["properties"][field] = {
                "anyOf": [schema, {"type": "string", "enum": ["last"]}],
                **({"description": description} if description else {}),
            }
            continue
        if (
            field not in request_mapping["query"] + request_mapping["body"]
            or schema.get("type") != "integer"
            or not isinstance(bounds, dict)
            or set(bounds) != {"maximum"}
            or type(bounds["maximum"]) is not int
            or bounds["maximum"] < 1
        ):
            raise ToolGenerationError(
                f"Invalid pagination policy for {entry['name']}.{field}"
            )
        schema["minimum"] = max(1, schema.get("minimum", 1))
        schema["maximum"] = min(
            bounds["maximum"], schema.get("maximum", bounds["maximum"])
        )


def _load_document(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        if path.suffix in {".yaml", ".yml"}:
            document = yaml.safe_load(handle)
        else:
            document = json.load(handle)
    if not isinstance(document, dict):
        raise ToolGenerationError(f"Expected an object in {path}")
    return document


def _parameter_schema(parameter: dict[str, Any]) -> dict[str, Any]:
    if parameter.get("in") == "body":
        schema = copy.deepcopy(parameter.get("schema") or {})
    else:
        schema = {
            key: copy.deepcopy(parameter[key])
            for key in (
                "type",
                "format",
                "enum",
                "default",
                "items",
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
                "pattern",
                "x-nullable",
            )
            if key in parameter
        }
    if (
        parameter.get("in") == "query"
        and schema.get("type") == "array"
        and isinstance(schema.get("items"), dict)
    ):
        default = schema.pop("default", None)
        schema = {"anyOf": [copy.deepcopy(schema["items"]), schema, {"type": "null"}]}
        if default is not None:
            schema["default"] = default
    if parameter.get("description") and "description" not in schema:
        schema["description"] = parameter["description"]
    return schema


def _json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Translate Swagger extensions without changing the accepted request values."""
    result = copy.deepcopy(schema)
    if "x-oneOf" in result:
        result["oneOf"] = result.pop("x-oneOf")
    if result.pop("x-json-value", False):
        json_value = {
            key: value
            for key, value in result.items()
            if key in {"description", "title", "default"}
        }
        if result.get("x-nullable") is False:
            json_value["not"] = {"type": "null"}
        return json_value
    for extension, kind in (
        ("x-string-or-object", "object"),
        ("x-string-or-array", "array"),
    ):
        if result.pop(extension, False):
            result.pop("type", None)
            result["anyOf"] = [{"type": "string"}, {"type": kind}]
    for key in ("properties", "definitions", "patternProperties"):
        if key in result:
            result[key] = {
                name: _json_schema(child) for name, child in result[key].items()
            }
    for key in ("items", "additionalProperties", "not"):
        if isinstance(result.get(key), dict):
            result[key] = _json_schema(result[key])
    for key in ("allOf", "anyOf", "oneOf"):
        if key in result:
            result[key] = [_json_schema(child) for child in result[key]]
    if result.pop("x-nullable", False):
        # A union also handles nullable references and enums: merely appending
        # null to `type` would still leave their other constraints rejecting it.
        result = {"anyOf": [result, {"type": "null"}]}
    return result


def _response_policy(
    entry: dict[str, Any], operation: dict[str, Any], contract: dict[str, Any]
) -> dict[str, Any]:
    """Shape the MCP result without changing the REST response.

    ``omit`` drops fields an agent does not need and that would push the result
    past the MCP size limit. Each dotted path must exist in the contract's 200
    schema, so renaming the field fails generation instead of letting it back in.
    """
    response = {"unwrap": "result", **(entry.get("response") or {})}
    omit = response.get("omit", [])
    if (
        set(response) - {"unwrap", "omit", "whole_text"}
        or not isinstance(omit, list)
        or not isinstance(response.get("whole_text", False), bool)
    ):
        raise ToolGenerationError(f"Invalid response policy for {entry['name']}")
    root = operation.get("responses", {}).get("200", {}).get("schema", {})
    for dotted in omit:
        if not isinstance(dotted, str) or not dotted:
            raise ToolGenerationError(f"Invalid response policy for {entry['name']}")
        schema = root
        unwrap = [response["unwrap"]] if response["unwrap"] else []
        for key in unwrap + dotted.split("."):
            deref = _dereference_root_schema(schema, contract)
            if deref.get("type") == "array" and isinstance(deref.get("items"), dict):
                deref = _dereference_root_schema(deref["items"], contract)
            properties = deref.get("properties", {})
            if key not in properties:
                raise ToolGenerationError(
                    f"Response field to omit not found for {entry['name']}: {dotted}"
                )
            schema = properties[key]
    return response


def _resolve_parameter(
    parameter: dict[str, Any], contract: dict[str, Any]
) -> dict[str, Any]:
    ref = parameter.get("$ref")
    if not ref:
        return parameter
    prefix = "#/parameters/"
    if not ref.startswith(prefix):
        raise ToolGenerationError(f"Unsupported parameter reference: {ref}")
    name = ref.removeprefix(prefix)
    try:
        return copy.deepcopy(contract["parameters"][name])
    except KeyError as exc:
        raise ToolGenerationError(f"Missing parameter reference: {ref}") from exc


def _schema_with_definitions(
    schema: dict[str, Any], contract: dict[str, Any]
) -> dict[str, Any]:
    """Attach only the OpenAPI definitions reachable from a request schema."""

    definitions = contract.get("definitions", {})
    reachable: dict[str, Any] = {}

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            ref = value.get("$ref")
            prefix = "#/definitions/"
            if isinstance(ref, str) and ref.startswith(prefix):
                name = ref.removeprefix(prefix)
                if name not in definitions:
                    raise ToolGenerationError(f"Missing schema reference: {ref}")
                if name not in reachable:
                    reachable[name] = copy.deepcopy(definitions[name])
                    collect(reachable[name])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    result = copy.deepcopy(schema)
    collect(result)
    if reachable:
        result["definitions"] = dict(sorted(reachable.items()))
    return result


def _dereference_root_schema(
    schema: dict[str, Any], contract: dict[str, Any]
) -> dict[str, Any]:
    ref = schema.get("$ref")
    prefix = "#/definitions/"
    if not isinstance(ref, str) or not ref.startswith(prefix):
        return copy.deepcopy(schema)
    name = ref.removeprefix(prefix)
    try:
        return copy.deepcopy(contract["definitions"][name])
    except KeyError as exc:
        raise ToolGenerationError(f"Missing schema reference: {ref}") from exc


def _with_definition(
    schema: dict[str, Any], name: str, contract: dict[str, Any]
) -> dict[str, Any]:
    """A bare JSON field with the fields that its view checks.

    The contract calls it an object and nothing more, because what was stored earlier
    may look different. A caller who writes one has to know the fields. Any other object
    stays allowed: the view knows the rare forms, and refuses what it does not take.
    """
    if schema.get("type") != "object" or schema.get("properties"):
        raise ToolGenerationError(f"Only a bare object can be given as {name}")
    if name not in contract.get("definitions", {}):
        raise ToolGenerationError(f"Missing schema definition: {name}")
    own = {key: schema[key] for key in ("title", "description") if key in schema}
    other = {"type": "object", "description": "Another form that the API knows."}
    return {**own, "anyOf": [{"$ref": f"#/definitions/{name}"}, other]}


def _without_prose(schema: Any) -> Any:
    """A form with its names, types and choices only. It goes out with every model call,
    and its titles only repeat the names."""
    if isinstance(schema, list):
        return [_without_prose(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: {name: _without_prose(child) for name, child in value.items()}
        if key == "properties"
        else _without_prose(value)
        for key, value in schema.items()
        if key not in ("title", "description")
    }


def _field_owner(
    node: Any, field: str, definitions: dict[str, Any]
) -> dict[str, Any] | None:
    """The object schema under ``node`` that declares ``field``."""
    if not isinstance(node, dict):
        return None
    ref = node.get("$ref")
    if isinstance(ref, str):
        name = ref.removeprefix("#/definitions/")
        return _field_owner(definitions.get(name), field, definitions)
    if field in node.get("properties", {}):
        return node
    for branch in [
        node.get("items"),
        *node.get("anyOf", ()),
        *node.get("oneOf", ()),
        *node.get("allOf", ()),
    ]:
        if (found := _field_owner(branch, field, definitions)) is not None:
            return found
    return None


def _described(
    schema: dict[str, Any], dotted: str, text: str, definitions: dict[str, Any]
) -> bool:
    """Put ``text`` on one input field. ``config.mapping`` reaches a nested one."""
    head, _, rest = dotted.partition(".")
    owner = _field_owner(schema, head, definitions)
    if owner is None:
        return False
    fields = owner["properties"]
    if rest:
        return _described(fields[head], rest, text, definitions)
    field = fields[head]
    if "$ref" in field:
        # Siblings of $ref are ignored in Draft 7, so the reference is wrapped.
        fields[head] = {"allOf": [field], "description": text}
    else:
        field["description"] = text
        field.pop("title", None)
    return True


def _dropped(schema: dict[str, Any], dotted: str, definitions: dict[str, Any]) -> bool:
    """Take one input field out of the schema, unless it is a required one."""
    head, _, rest = dotted.partition(".")
    owner = _field_owner(schema, head, definitions)
    if owner is None:
        return False
    if rest:
        return _dropped(owner["properties"][head], rest, definitions)
    if head in owner.get("required", []):
        return False
    del owner["properties"][head]
    return True


GUIDE_KEYS = {
    "title",
    "description",
    "keywords",
    "params",
    "drop",
    "require",
    "enum",
    "omit",
    "whole_text",
    "no_default",
}


def _load_guide(catalog_path: Path) -> dict[str, dict[str, Any]]:
    """The words a model reads about each tool: ``guide/<group>.yaml``.

    ``tools.yaml`` says what a tool is wired to; the guide says when to use it and
    what each input means, because the REST contract rarely does.
    """
    guide: dict[str, dict[str, Any]] = {}
    for path in sorted((catalog_path.parent / "guide").glob("*.yaml")):
        for name, words in _load_document(path).items():
            if name in guide:
                raise ToolGenerationError(f"{name} is in two guide files")
            if not isinstance(words, dict) or set(words) - GUIDE_KEYS:
                raise ToolGenerationError(f"Invalid guide entry for {name}")
            guide[name] = words
    return guide


def _load_surface(catalog_path: Path) -> dict[str, dict[str, Any]]:
    """Tier and place of each tool named in ``surface.yaml``."""
    path = catalog_path.parent / "surface.yaml"
    if not path.exists():
        return {}
    document = _load_document(path)
    placed: dict[str, dict[str, Any]] = {}
    short = dict(document.get("short") or {})
    for rank, name in enumerate(document.get("core") or []):
        if name in placed:
            raise ToolGenerationError(f"{name} is in surface.yaml twice")
        placed[name] = {"tier": "core", "rank": rank}
        if name in short:
            placed[name]["short"] = short.pop(name)
    if short:
        raise ToolGenerationError(f"Only a core tool can be short: {', '.join(short)}")
    for name, reason in (document.get("hidden") or {}).items():
        if name in placed:
            raise ToolGenerationError(f"{name} is in surface.yaml twice")
        if not isinstance(reason, str) or not reason.strip():
            raise ToolGenerationError(f"Say why {name} is hidden")
        placed[name] = {"tier": "hidden"}
    return placed


def _apply_guide(
    name: str, words: dict[str, Any], schema: dict[str, Any], mapping: dict[str, Any]
) -> None:
    properties = schema["properties"]
    for field in words.get("drop") or []:
        # A query parameter can have a dot in its own name, such as persona.name.
        if field in properties and field not in schema.get("required", []):
            del properties[field]
        elif field.partition(".")[0] not in properties or not _dropped(
            schema, field, schema.get("definitions", {})
        ):
            raise ToolGenerationError(f"Cannot drop {field!r} from {name}")
        for location in ("query", "body"):
            if field in mapping[location]:
                mapping[location].remove(field)
    if words.get("drop"):
        without_unused_definitions(schema)
    # A model copies the defaults it reads. Where sending one is not the same as
    # leaving the input out, the schema must not show it.
    for field in words.get("no_default") or []:
        if field not in properties:
            raise ToolGenerationError(f"Cannot take the default of {field!r} in {name}")
        for node in (properties[field], *properties[field].get("anyOf", ())):
            node.pop("default", None)
    for field in words.get("require") or []:
        if field not in properties:
            raise ToolGenerationError(f"Cannot require {field!r} in {name}")
        if field not in schema.setdefault("required", []):
            schema["required"].append(field)
    for field, values in (words.get("enum") or {}).items():
        if properties.get(field, {}).get("type") != "string" or not values:
            raise ToolGenerationError(f"Cannot list the values of {field!r} in {name}")
        properties[field]["enum"] = list(values)
        # Often "" for "not sent", which the list would refuse.
        if properties[field].get("default", values[0]) not in values:
            del properties[field]["default"]
    for field, text in (words.get("params") or {}).items():
        if not isinstance(text, str) or not text.strip():
            raise ToolGenerationError(f"Empty text for {field!r} in {name}")
        if not _described(
            schema, field, " ".join(text.split()), schema.get("definitions", {})
        ):
            raise ToolGenerationError(
                f"Guide names an unknown input of {name}: {field}"
            )


def _drop_repeated_words(node: Any, name: str = "") -> None:
    """Take out what says the same thing twice: "title": "Trace id" on trace_id, and
    the contract's own text inside a nullable input that the guide describes."""
    if isinstance(node, list):
        for item in node:
            _drop_repeated_words(item, name)
        return
    if not isinstance(node, dict):
        return
    title = node.get("title")
    if isinstance(title, str) and title.lower().replace(" ", "_") == name.lower():
        del node["title"]
    if "description" in node:
        for branch in node.get("anyOf", ()):
            branch.pop("description", None)
    for key, child in node.items():
        if key in ("properties", "definitions"):
            for field, schema in child.items():
                _drop_repeated_words(schema, field)
        elif key in ("anyOf", "oneOf", "allOf"):
            _drop_repeated_words(child, name)
        elif key in ("items", "additionalProperties"):
            _drop_repeated_words(child)


def _with_guide_answer(entry: dict[str, Any], words: dict[str, Any]) -> dict[str, Any]:
    """The guide's wishes for the answer, added to the ones of the catalog."""
    response = dict(entry.get("response") or {})
    if words.get("omit"):
        response["omit"] = [*response.get("omit", []), *words["omit"]]
    if "whole_text" in words:
        response["whole_text"] = words["whole_text"]
    return {**entry, "response": response}


def _operation_parameters(
    path_item: dict[str, Any], operation: dict[str, Any], contract: dict[str, Any]
) -> list[dict[str, Any]]:
    parameters: list[dict[str, Any]] = []
    positions: dict[tuple[str, str], int] = {}
    for raw_parameter in [
        *(path_item.get("parameters") or []),
        *(operation.get("parameters") or []),
    ]:
        parameter = _resolve_parameter(raw_parameter, contract)
        location = parameter.get("in")
        name = parameter.get("name")
        if location not in SUPPORTED_PARAMETER_LOCATIONS:
            raise ToolGenerationError(
                f"Unsupported parameter location {location!r} for {name!r}"
            )
        key = (str(location), str(name))
        if key in positions:
            parameters[positions[key]] = parameter
        else:
            positions[key] = len(parameters)
            parameters.append(parameter)
    return parameters


def _build_input_schema(
    parameters: list[dict[str, Any]],
    contract: dict[str, Any],
    *,
    method: str = "",
    body_schemas: dict[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    properties: dict[str, Any] = {}
    required: list[str] = []
    body_alternatives: list[dict[str, Any]] = []
    request_mapping: dict[str, list[str]] = {"path": [], "query": [], "body": []}

    def add_property(name: str, schema: dict[str, Any], is_required: bool) -> None:
        if name in properties:
            raise ToolGenerationError(f"Conflicting request field: {name}")
        if schema.get("readOnly"):
            return
        properties[name] = schema
        if is_required:
            required.append(name)

    for parameter in parameters:
        location = parameter["in"]
        if location != "body":
            name = parameter["name"]
            schema = _parameter_schema(parameter)
            if location == "header":
                if name not in ALLOWED_REQUEST_HEADERS:
                    raise ToolGenerationError(
                        f"Caller header mapping is forbidden: {name}"
                    )
                schema["format"] = "uuid"
            add_property(name, schema, parameter.get("required", False))
            request_mapping.setdefault(location, []).append(name)
            continue

        body_schema = _dereference_root_schema(_parameter_schema(parameter), contract)
        if body_schema.get("type") == "object" or "properties" in body_schema:
            # PATCH is partial: Django `partial_update` does not require the
            # create serializer's fields. Copying `required` onto MCP tools
            # would reject valid updates such as `{id, description}`.
            body_required = (
                set() if method == "patch" else set(body_schema.get("required") or [])
            )
            for name, field_schema in (body_schema.get("properties") or {}).items():
                if field_schema.get("readOnly"):
                    continue
                if definition := (body_schemas or {}).get(name):
                    field_schema = _with_definition(field_schema, definition, contract)
                add_property(name, copy.deepcopy(field_schema), name in body_required)
                request_mapping["body"].append(name)
            if method != "patch":
                body_alternatives = [
                    _dereference_root_schema(branch, contract)
                    for branch in body_schema.get(
                        "oneOf", body_schema.get("x-oneOf", [])
                    )
                ]
        else:
            name = parameter.get("name") or "body"
            add_property(name, body_schema, parameter.get("required", False))
            request_mapping["body"].append(name)

    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        input_schema["required"] = required
    if body_alternatives:
        # Closed body branches must also admit the flattened path/query
        # fields. Their types and requiredness remain enforced at the root.
        parameter_fields: dict[str, dict[str, Any]] = {
            name: {} for name in request_mapping["path"] + request_mapping["query"]
        }
        for branch in body_alternatives:
            branch.setdefault("properties", {}).update(parameter_fields)
        input_schema["oneOf"] = body_alternatives
    input_schema = _json_schema(_schema_with_definitions(input_schema, contract))
    if body_schemas and "definitions" in input_schema:
        input_schema["definitions"] = {
            name: _without_prose(form)
            for name, form in input_schema["definitions"].items()
        }
    return input_schema, request_mapping


def _annotations(method: str, access: str) -> dict[str, bool]:
    return {
        "readOnlyHint": access == "read",
        "destructiveHint": access == "destructive",
        "idempotentHint": method in {"get", "put", "patch", "delete"},
        # Closed by default: most operations only touch this deployment. Tools
        # that reach an external provider declare `open_world: true` in the
        # catalog, because only a human reviewer knows where a view ends up.
        "openWorldHint": False,
    }


def generate_tool_manifest(contract_path: Path, catalog_path: Path) -> dict[str, Any]:
    contract = _load_document(contract_path)
    catalog = _load_document(catalog_path)
    if contract.get("swagger") != "2.0":
        raise ToolGenerationError(
            "Only the repository's Swagger 2.0 contract is supported"
        )

    catalog_tools = catalog.get("tools")
    if not isinstance(catalog_tools, list):
        raise ToolGenerationError("Catalog must contain a tools list")
    expected_count = catalog.get("expected_tool_count")
    if expected_count is not None and expected_count != len(catalog_tools):
        raise ToolGenerationError(
            f"Catalog expected {expected_count} tools but contains {len(catalog_tools)}"
        )

    guide = _load_guide(catalog_path)
    surface = _load_surface(catalog_path)
    catalog_names = {entry.get("name") for entry in catalog_tools}
    if unknown := sorted((set(guide) | set(surface)) - catalog_names):
        raise ToolGenerationError(f"Not in the catalog: {', '.join(unknown)}")

    generated_tools: list[dict[str, Any]] = []
    names: set[str] = set()
    for entry in catalog_tools:
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ToolGenerationError("Every catalog tool requires a name")
        if name in names:
            raise ToolGenerationError(f"Duplicate MCP tool name: {name}")
        names.add(name)

        operation_ref = entry.get("operation") or {}
        method = str(operation_ref.get("method", "")).lower()
        path = operation_ref.get("path")
        if method not in HTTP_METHODS or not isinstance(path, str):
            raise ToolGenerationError(f"Invalid operation reference for {name}")
        try:
            path_item = contract["paths"][path]
            operation = path_item[method]
        except KeyError as exc:
            raise ToolGenerationError(
                f"OpenAPI operation not found for {name}: {method.upper()} {path}"
            ) from exc

        words = guide.get(name, {})
        description = (
            " ".join(str(words.get("description") or "").split())
            or entry.get("description")
            or operation.get("description")
            or operation.get("summary")
        )
        if not description:
            raise ToolGenerationError(f"Tool {name} requires a description")
        access = entry.get("access", "read" if method == "get" else "write")
        if access not in {"read", "write", "destructive"}:
            raise ToolGenerationError(
                f"Invalid access classification for {name}: {access}"
            )

        parameters = _operation_parameters(path_item, operation, contract)
        if entry.get("idempotency_header"):
            # A documented HTTP header uses the catalog's stable SDK argument.
            parameters = [
                param
                for param in parameters
                if not (
                    param.get("in") == "header"
                    and param.get("name") == "Idempotency-Key"
                )
            ]
        # A path parameter can take another name in the tool when the body has a
        # field of the same name, such as an environment `{id}` beside an actor `id`.
        for old, new in (entry.get("path_names") or {}).items():
            if not isinstance(new, str) or not new.isidentifier():
                raise ToolGenerationError(f"Invalid path name for {name}: {new!r}")
            index = next(
                (
                    i
                    for i, parameter in enumerate(parameters)
                    if parameter.get("in") == "path" and parameter.get("name") == old
                ),
                None,
            )
            if index is None:
                raise ToolGenerationError(f"Unknown path parameter for {name}: {old}")
            parameters[index] = {**parameters[index], "name": new}
            path = path.replace("{" + old + "}", "{" + new + "}")
        input_schema, request_mapping = _build_input_schema(
            parameters,
            contract,
            method=method,
            body_schemas=entry.get("body_schemas"),
        )
        if unknown_fields := set(entry.get("body_schemas") or {}) - set(
            request_mapping["body"]
        ):
            raise ToolGenerationError(
                f"Unknown body fields for {name}: {unknown_fields}"
            )
        _apply_pagination_policy(entry, input_schema, request_mapping)
        if "required" in entry:
            extra_required = entry["required"]
            if not isinstance(extra_required, list) or not all(
                isinstance(field, str) and field for field in extra_required
            ):
                raise ToolGenerationError(f"Invalid required fields for {name}")
            properties = input_schema.get("properties", {})
            existing_required = input_schema.setdefault("required", [])
            for field in extra_required:
                if field not in properties:
                    raise ToolGenerationError(
                        f"Required field {field!r} not in properties for {name}"
                    )
                if field not in existing_required:
                    existing_required.append(field)
        headers: dict[str, str] = {}
        # A view that requires an Idempotency-Key header gets it as a required argument, so a
        # client's retry with the same key returns the first answer instead of repeating the work.
        if entry.get("idempotency_header"):
            if (
                entry["idempotency_header"] is not True
                or "idempotency_key" in input_schema["properties"]
            ):
                raise ToolGenerationError(f"Invalid idempotency_header for {name}")
            input_schema["properties"]["idempotency_key"] = {
                "type": "string",
                "minLength": 1,
                "maxLength": 255,
                "description": "Any unique value; reuse it to repeat this call safely.",
            }
            input_schema.setdefault("required", []).append("idempotency_key")
            headers["idempotency_key"] = "Idempotency-Key"
        _apply_guide(name, words, input_schema, request_mapping)
        _drop_repeated_words(input_schema)
        for field in surface.get(name, {}).get("short", ()):
            if field not in input_schema["properties"] or field in input_schema.get(
                "required", ()
            ):
                raise ToolGenerationError(f"Cannot leave {field!r} out of {name}")
        annotations = _annotations(method, access)
        if "idempotent" in entry:
            if not isinstance(entry["idempotent"], bool):
                raise ToolGenerationError(f"Invalid idempotent hint for {name}")
            annotations["idempotentHint"] = entry["idempotent"]
        if "open_world" in entry:
            if not isinstance(entry["open_world"], bool):
                raise ToolGenerationError(f"Invalid open_world hint for {name}")
            annotations["openWorldHint"] = entry["open_world"]
        path_fields = set(PATH_PARAMETER_PATTERN.findall(path))
        mapped_path_fields = set(request_mapping["path"])
        if path_fields != mapped_path_fields:
            raise ToolGenerationError(
                f"Path parameter mismatch for {name}: expected "
                f"{sorted(path_fields)}, mapped {sorted(mapped_path_fields)}"
            )
        tool = {
            "name": name,
            "description": description,
            "group": entry["group"],
            "inputSchema": input_schema,
            "annotations": annotations,
            "request": {
                "method": method.upper(),
                "path": path,
                "parameters": {
                    **request_mapping,
                    **({"headers": headers} if headers else {}),
                },
            },
            "response": _response_policy(
                _with_guide_answer(entry, words), operation, contract
            ),
            "source": {"operationId": operation.get("operationId")},
            **({"title": words["title"]} if words.get("title") else {}),
            **({"keywords": words["keywords"]} if words.get("keywords") else {}),
            **surface.get(name, {}),
        }
        # The EE feature the tool's REST view checks; listing hides the tool
        # from an organization without it.
        if "entitlement" in entry:
            if not isinstance(entry["entitlement"], str) or not entry["entitlement"]:
                raise ToolGenerationError(f"Invalid entitlement for {name}")
            tool["entitlement"] = entry["entitlement"]
        # Server settings the tool's view needs; it answers 404 while one is off, so the
        # tool is not offered then.
        if "requires_settings" in entry:
            needed = entry["requires_settings"]
            if (
                not isinstance(needed, list)
                or not needed
                or not all(isinstance(one, str) and one.isupper() for one in needed)
            ):
                raise ToolGenerationError(f"Invalid requires_settings for {name}")
            tool["requires_settings"] = needed
        if "requires_api_key" in entry:
            if not isinstance(entry["requires_api_key"], bool):
                raise ToolGenerationError(f"Invalid requires_api_key for {name}")
            if entry["requires_api_key"]:
                tool["requires_api_key"] = True
        generated_tools.append(tool)

    consent_errors = validate_tool_group_consent(generated_tools, TOOL_GROUPS)
    if consent_errors:
        raise ToolGenerationError("; ".join(consent_errors))

    # A fingerprint of the tool NAMES, not of the whole contract. The manifest
    # used to carry a hash of all of swagger.json, so any two pull requests
    # that touched the API conflicted on that one line. This line changes only
    # when the set of tools changes. Two pull requests that both add or remove
    # a tool still conflict here, on purpose: each also set the catalog's
    # expected_tool_count to the same number, and that edit would otherwise
    # merge cleanly to a wrong count. `scripts/generate-mcp-tools.py --check`
    # regenerates the manifest and compares it, which is what keeps the
    # committed file in step with the contract.
    tool_names = "\n".join(sorted(tool["name"] for tool in generated_tools))
    return {
        "schema_version": 1,
        "source_contract": str(contract_path.name),
        "tool_names_sha256": hashlib.sha256(tool_names.encode()).hexdigest(),
        "tool_count": len(generated_tools),
        "tools": generated_tools,
    }


def write_tool_manifest(manifest: dict[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
