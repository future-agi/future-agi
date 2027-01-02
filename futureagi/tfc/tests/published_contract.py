"""Compare a real answer with the contract stored in ``swagger.json``."""

import json
from functools import lru_cache
from pathlib import Path

import jsonschema

SWAGGER = Path(__file__).parents[3] / "api_contracts" / "openapi" / "swagger.json"


@lru_cache(maxsize=1)
def _published():
    return json.loads(SWAGGER.read_text())


def _closed(node, definitions):
    """Inline references, read the x- flags, and refuse an undocumented field."""
    if isinstance(node, list):
        return [_closed(item, definitions) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        return _closed(definitions[node["$ref"].rsplit("/", 1)[-1]], definitions)
    if node.get("x-json-value"):
        return {}
    out = {key: _closed(value, definitions) for key, value in node.items()}
    if out.get("x-nullable") and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
    if isinstance(out.get("properties"), dict):
        out.setdefault("additionalProperties", False)
    return out


def assert_documented(method, route, response):
    """The body is what the stored contract says for this route and status."""
    swagger = _published()
    documented = swagger["paths"][route][method]["responses"]
    schema = documented[str(response.status_code)]["schema"]
    jsonschema.Draft4Validator(_closed(schema, swagger["definitions"])).validate(
        response.json()
    )
