"""Tool schemas in the form every provider reads."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import unquote

# Keywords that hold named definitions. Pydantic and most connectors write "$defs"; the
# tools made from our own API ("mcp_server/tool_generation.py") write "definitions".
_DEFINITIONS = ("$defs", "definitions")
# Maps from a name of the author's choice to a schema. A tool may well have an
# argument called "definitions".
_NAMED = ("properties", "patternProperties")
# Values, not schemas.
_DATA = ("default", "const", "enum")
# A type that is used in many places is written out in each of them, and types that
# refer to each other double with every level: 2.5 KB of a connector became 334 KB in
# every model call. So a tool may grow to twice what its author wrote, or to this much.
# None of our own tools needs that.
_MIN_TOOL_CHARS = 2_000
# The same for an answer schema, which must not lose a field.
_MAX_ANSWER_CHARS = 200_000
# How deep a schema is read at all, and references are followed. Where the result is too
# long, they are followed less deep.
_MAX_DEPTH = 120
_REF_DEPTHS = (40, 4, 3, 2, 1, 0)
_MAX_OUTLINE_CHARS = 200
_MISSING = object()


def holds_definitions(node: Any) -> bool:
    return isinstance(node, dict) and any(
        isinstance(node.get(keyword), dict) for keyword in _DEFINITIONS
    )


def targets_of(ref: str, root: Any, scopes: tuple) -> list[Any]:
    """Everything that a reference may name, the likeliest first. It is a JSON pointer from
    the root of the schema; many servers nest definitions and count from there.

    ``scopes``: the schemas around the reference that hold definitions, innermost last."""
    if ref == "#":
        # An answer schema stands in a wrapper, which is not its root.
        return [scopes[0] if scopes else root]
    if not ref.startswith("#/"):
        return []
    steps = [
        unquote(step).replace("~1", "/").replace("~0", "~")
        for step in ref[2:].split("/")
    ]
    around = (root, *scopes)
    if steps[0] in _DEFINITIONS:
        around = around[::-1]
    found: list[Any] = []
    for start in around:
        target = _follow(start, steps)
        if isinstance(target, (dict, bool)) and target not in found:
            found.append(target)
    return found


class _TooLong(Exception):
    pass


class _Inliner:
    """Writes out one schema. ``refs``: how many references may stand in each other."""

    def __init__(self, root: Any, refs: int, chars: int, *, bare: bool = False) -> None:
        self.root, self.refs, self.left, self.bare = root, refs, chars, bare
        # Whether a reference stays that only a server with the definitions can read.
        self.unresolved = self.has_definitions = False

    def schema(self, node: Any, scopes: tuple, inside: tuple, depth: int = 0) -> Any:
        """``scopes``: the schemas around this one that hold definitions, innermost last.
        ``inside``: the targets of the references this node stands in."""
        if depth > _MAX_DEPTH or not isinstance(node, (dict, list)):
            self._spend(node)
            return node
        if isinstance(node, list):
            self.left -= 2
            return [self.schema(item, scopes, inside, depth + 1) for item in node]
        if holds_definitions(node):
            scopes = (*scopes, node)
            self.has_definitions = True
        ref = node.get("$ref")
        named = targets_of(ref, self.root, scopes) if isinstance(ref, str) else []
        target = named[0] if named else _MISSING
        rest = {}
        for key, value in node.items():
            if key in _DEFINITIONS or (key == "$ref" and target is not _MISSING):
                continue
            self.left -= len(key) + 6
            rest[key] = self._keyword(key, value, scopes, inside, depth + 1)
        if target is _MISSING:
            if isinstance(ref, str) and not ref.startswith("#/"):
                self.unresolved = True
            return _without_wrapper(rest)
        if id(target) in inside or len(inside) > self.refs:
            outline = _outline(target, bare=self.bare)
            self._spend(outline)
            return {**outline, **rest}
        inlined = self.schema(target, scopes, (*inside, id(target)), depth + 1)
        # What stands beside a reference wins over what it names (2020-12).
        return {**inlined, **rest} if isinstance(inlined, dict) else inlined

    def _keyword(self, key: str, value: Any, scopes: tuple, inside: tuple, depth: int):
        if key in _DATA:
            self._spend(value)
            return value
        if key in _NAMED and isinstance(value, dict):
            self.left -= sum(len(name) + 6 for name in value)
            return {
                name: self.schema(item, scopes, inside, depth + 1)
                for name, item in value.items()
            }
        return self.schema(value, scopes, inside, depth)

    def _spend(self, value: Any) -> None:
        self.left -= len(json.dumps(value, default=str))
        if self.left < 0:
            raise _TooLong


def _without_wrapper(node: dict[str, Any]) -> dict[str, Any]:
    """Our catalogue writes a described reference as {"allOf": [it], "description": ...}.
    Our gateway passes no "allOf" on to Gemini, so the fields would be lost there."""
    parts = node.get("allOf")
    if not (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)):
        return node
    rest = {key: value for key, value in node.items() if key != "allOf"}
    if set(parts[0]) & set(rest) - {"title", "description", "default"}:
        return node
    return {**parts[0], **rest}


def _follow(node: Any, steps: list[str]) -> Any:
    for step in steps:
        if isinstance(node, dict) and step in node:
            node = node[step]
        elif isinstance(node, list) and step.isdecimal() and int(step) < len(node):
            node = node[int(step)]
        else:
            return _MISSING
    return node


def _outline(target: Any, *, bare: bool) -> dict[str, Any]:
    """What is said of a definition that is not written out again. One that can be of
    several types has none here: a wrong one would be worse."""
    target = target if isinstance(target, dict) else {}
    outline: dict[str, Any] = {}
    if target.get("type"):
        outline["type"] = target["type"]
    elif not any(key in target for key in ("anyOf", "oneOf", "allOf", "enum")):
        outline["type"] = "object"
    if target.get("type") == "array":
        # OpenAI refuses a list without it.
        entry = target.get("items")
        kind = entry.get("type") if isinstance(entry, dict) else None
        outline["items"] = {"type": kind} if isinstance(kind, str) else {}
    if bare:
        return outline
    if isinstance(target.get("description"), str):
        outline["description"] = target["description"][:_MAX_OUTLINE_CHARS]
    if isinstance(target.get("enum"), list):
        outline["enum"] = target["enum"][:20]
    return outline


def _written_out(schema: Any, most: int, depths: tuple = _REF_DEPTHS) -> Any:
    """The schema without references, in at most about ``most`` characters."""
    for refs in depths:
        # The last form says of a reference only its type, and is hardly ever longer
        # than the reference itself.
        last = refs == depths[-1]
        inliner = _Inliner(schema, refs, 10**9 if last else most, bare=last)
        try:
            flat = inliner.schema(schema, (), (id(schema),))
        except _TooLong:
            continue
        if inliner.unresolved and inliner.has_definitions:
            # A name ("#row", a whole address) that only the definitions explain. What
            # some provider may read is better than what none can.
            return schema
        if last or len(json.dumps(flat, default=str)) <= most:
            return flat
    return schema


def inline_refs(schema: Any) -> Any:
    """The schema with every reference replaced by what it refers to.

    Gemini takes no references, and our gateway drops them together with the
    definitions: the model then sees ``items: {}`` and has to guess the fields.
    OpenAI and Anthropic read both forms. What stands beside a reference (a
    description, a default) is kept. One that leads nowhere stays as it is.
    """
    if isinstance(schema, list):
        return [inline_refs(item) for item in schema]
    return _written_out(schema, _MAX_ANSWER_CHARS)


def tool_form(schema: Any, *, short: bool = False) -> Any:
    """The arguments of a tool without references, and not much longer than they were
    written. ``short``: every reference is only an outline."""
    written = len(json.dumps(schema, default=str))
    most = max(2 * written, _MIN_TOOL_CHARS)
    return _written_out(schema, most, _REF_DEPTHS[-1:] if short else _REF_DEPTHS)


def tools_form(tools: list[Any], *, short: bool = False) -> list[Any]:
    """Tools in OpenAI's form, each with the ``tool_form`` of its arguments."""
    return [_one_tool(tool, short) for tool in tools]


def _one_tool(tool: Any, short: bool) -> Any:
    function = tool.get("function") if isinstance(tool, dict) else None
    if not isinstance(function, dict) or "parameters" not in function:
        return tool
    parameters = tool_form(function["parameters"], short=short)
    return {**tool, "function": {**function, "parameters": parameters}}
