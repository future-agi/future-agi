"""Input schemas, trimmed for the generator and for the default tool list."""

from __future__ import annotations

from typing import Any


def without_unused_definitions(schema: dict[str, Any]) -> None:
    """Leave out the definitions that only dropped inputs referred to."""
    definitions = schema.pop("definitions", {})
    used: dict[str, Any] = {}

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            name = str(value.get("$ref", "")).removeprefix("#/definitions/")
            if name in definitions and name not in used:
                used[name] = definitions[name]
                collect(used[name])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)

    collect(schema)
    if used:
        schema["definitions"] = dict(sorted(used.items()))


def _plain(node: Any) -> Any:
    """What a model needs to fill an input in. The server still checks the whole
    schema: null means the same as leaving an input out, and an empty default, a
    minimum length of 1 or a limit of thousands of characters says nothing."""
    if isinstance(node, list):
        return [_plain(item) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: _plain(value) for key, value in node.items()}
    if out.get("type") == "string":
        if out.get("minLength") == 1:
            del out["minLength"]
        if out.get("maxLength", 0) > 1000:
            del out["maxLength"]
        if out.get("default") in ("", "[]", "{}"):
            del out["default"]
    branches = out.get("anyOf")
    if isinstance(branches, list) and {"type": "null"} in branches:
        kept = [branch for branch in branches if branch != {"type": "null"}]
        if len(kept) == 1:
            del out["anyOf"]
            out = {**kept[0], **out}
        else:
            out["anyOf"] = kept
    return out


def for_the_default_list(
    schema: dict[str, Any], left_out: tuple[str, ...]
) -> dict[str, Any]:
    """The schema of a core tool, without the inputs ``left_out`` and without what
    only the server needs. A call is checked against the whole schema."""
    short = {
        **schema,
        "properties": {
            name: field
            for name, field in schema["properties"].items()
            if name not in left_out
        },
    }
    if left_out:
        # It would tell the client to refuse an input that the server accepts.
        short.pop("additionalProperties", None)
    without_unused_definitions(short)
    listed: dict[str, Any] = _plain(short)
    return listed
