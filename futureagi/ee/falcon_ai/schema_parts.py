"""What the schema of a tool says of its arguments: which there are, and of what type.

The schema of a connector is written by somebody else. Whatever cannot be read says nothing:
then a value may be anything, and it goes out as it was sent.
"""

from __future__ import annotations

from functools import cached_property
from typing import Any, TypeGuard

from ai_tools.base import is_nested_too_deeply
from ee.falcon_ai.tool_schema import holds_definitions, targets_of

Types = frozenset[str]

# None where anything fits.
ANYTHING: Types | None = None
_TYPES: dict[str, Types] = {
    name: frozenset({name})
    for name in ("string", "integer", "boolean", "array", "object", "null")
} | {"number": frozenset({"number", "integer"})}
# How many parts may stand in each other.
_MAX_DEPTH = 60


def _texts(value: Any) -> list[str]:
    return [one for one in value if isinstance(one, str)] if _is_list(value) else []


def _is_list(value: Any) -> TypeGuard[list[Any]]:
    return isinstance(value, list)


def _both(one: Types | None, other: Types | None) -> Types | None:
    if one is None or other is None:
        return other if one is None else one
    return one & other


class SchemaPart:
    """One part of a schema, with what it says through references and alternatives."""

    def __init__(self, node: Any, scopes: tuple[Any, ...] = (), depth: int = 0) -> None:
        # ``scopes``: the whole schema first, then those around this one that hold
        # definitions of their own.
        self.node = node if depth <= _MAX_DEPTH else True
        self.depth = depth
        inner = not scopes or holds_definitions(node)
        self.scopes: tuple[Any, ...] = (*scopes, node) if inner else scopes

    def _part(self, node: Any) -> SchemaPart:
        if isinstance(node, SchemaPart):
            return node
        return SchemaPart(node, self.scopes, self.depth + 1)

    @cached_property
    def _says(self) -> dict[Any, Any]:
        return self.node if isinstance(self.node, dict) else {}

    @cached_property
    def _always(self) -> list[SchemaPart]:
        """What holds beside this one, whatever the value is."""
        both = self._says.get("allOf")
        parts = [self._part(one) for one in both] if _is_list(both) else []
        return parts + (self._targets if len(self._targets) == 1 else [])

    @cached_property
    def _choices(self) -> list[list[SchemaPart]]:
        """Alternatives: of each list, one holds. Two things with the name that a
        reference gives are alternatives too, because nobody knows which is meant."""
        lists = [self._says.get(key) for key in ("anyOf", "oneOf")]
        parts = [
            [self._part(one) for one in found] for found in lists if _is_list(found)
        ]
        return [one for one in [*parts, self._targets[1:] and self._targets] if one]

    @cached_property
    def _targets(self) -> list[SchemaPart]:
        ref = self._says.get("$ref")
        if not isinstance(ref, str):
            return []
        return [self._part(one) for one in targets_of(ref, self.scopes[0], self.scopes)]

    @cached_property
    def types(self) -> Types | None:
        """The types of JSON that a value may have, or ``ANYTHING``."""
        return self._types({})

    def _types(self, seen: dict[int, Types | None]) -> Types | None:
        if self.node is False:
            return frozenset()
        if id(self.node) in seen:
            return seen[id(self.node)]
        # One that stands in itself says nothing more there.
        seen[id(self.node)] = ANYTHING
        own = self._says.get("type")
        names = [own] if isinstance(own, str) else _texts(own)
        found = ANYTHING
        if names and all(name in _TYPES for name in names):
            found = frozenset().union(*(_TYPES[name] for name in names))
        for part in self._always:
            found = _both(found, part._types(seen))
        for choice in self._choices:
            of_each = [part._types(seen) for part in choice]
            known = [one for one in of_each if one is not None]
            if len(known) == len(of_each):
                found = _both(found, frozenset().union(*known))
        seen[id(self.node)] = found
        return found

    @cached_property
    def takes_null(self) -> bool:
        """Whether null is a value as good as any other here."""
        return self._takes_null({})

    def _takes_null(self, seen: dict[int, bool]) -> bool:
        if self.node is False:
            return False
        if id(self.node) in seen:
            return seen[id(self.node)]
        seen[id(self.node)] = True
        own, one_of = self._says.get("type"), self._says.get("enum")
        found = (
            (own is None or own == "null" or (_is_list(own) and "null" in own))
            and (not _is_list(one_of) or None in one_of)
            and self._says.get("const") is None
            and all(part._takes_null(seen) for part in self._always)
            and all(any(p._takes_null(seen) for p in parts) for parts in self._choices)
        )
        seen[id(self.node)] = found
        return found

    @cached_property
    def fields(self) -> dict[str, SchemaPart]:
        """Every field that is declared anywhere for this value."""
        return self._fields({})

    def _fields(self, seen: dict[int, dict[str, SchemaPart]]) -> dict[str, SchemaPart]:
        if not self._says or id(self.node) in seen:
            return seen.get(id(self.node), {})
        seen[id(self.node)] = {}
        declared = self._says.get("properties")
        found: dict[str, list[Any]] = {
            name: [self._part(about)]
            for name, about in (declared if isinstance(declared, dict) else {}).items()
        }
        for part in self._always:
            for name, field in part._fields(seen).items():
                found.setdefault(name, []).append(field)
        for choice in self._choices:
            of_each = [(part, part._fields(seen)) for part in choice]
            for name in dict.fromkeys(name for _, fields in of_each for name in fields):
                # Where an alternative does not speak of the field, it may be anything,
                # unless that one forbids every other field.
                forms = [
                    fields.get(name, True)
                    for part, fields in of_each
                    if name in fields or not part._forbids_others
                ]
                found.setdefault(name, []).append(
                    forms[0] if len(forms) == 1 else self._part({"anyOf": forms})
                )
        fields = {
            name: parts[0] if len(parts) == 1 else self._part({"allOf": parts})
            for name, parts in found.items()
        }
        seen[id(self.node)] = fields
        return fields

    @property
    def _forbids_others(self) -> bool:
        return (
            self.node is False
            or self._says.get("additionalProperties") is False
            or any(part.node is False for part in self._always)
        )

    def _everywhere(self, seen: set[int]) -> list[SchemaPart]:
        """This part and all that may say something of the same value."""
        if not self._says or id(self.node) in seen:
            return []
        seen.add(id(self.node))
        beside = [*self._always, *(part for parts in self._choices for part in parts)]
        return [self, *(one for part in beside for one in part._everywhere(seen))]

    @cached_property
    def entry(self) -> SchemaPart | None:
        """What a list has in it, None where that is not said."""
        parts = [
            part._part(part._says["items"])
            for part in self._everywhere(set())
            if isinstance(part._says.get("items"), dict)
        ]
        return self._part({"anyOf": parts}) if parts else None

    @cached_property
    def takes_others(self) -> bool:
        """Whether its author says that fields without a name here are welcome. A pattern
        for their names is not tried: one of somebody else could stop the server."""
        return any(
            part._says.get("additionalProperties") not in (None, False)
            or bool(part._says.get("patternProperties"))
            for part in self._everywhere(set())
        )

    def default_of(self, name: str) -> Any:
        """What its author puts in for a field that is left out. That of an alternative is
        left to the server: it may not belong to this call."""
        own = self._says.get("properties")
        about = own.get(name) if isinstance(own, dict) else None
        default = about.get("default") if isinstance(about, dict) else None
        return None if is_nested_too_deeply(default) else default

    @cached_property
    def needed(self) -> frozenset[str]:
        """The fields that no call may leave out, whichever alternative it takes."""
        return self._needed({})

    def _needed(self, seen: dict[int, frozenset[str]]) -> frozenset[str]:
        if not self._says or id(self.node) in seen:
            return seen.get(id(self.node), frozenset())
        seen[id(self.node)] = frozenset()
        found = frozenset(_texts(self._says.get("required")))
        found = found.union(*(part._needed(seen) for part in self._always))
        for choice in self._choices:
            of_each = [part._needed(seen) for part in choice if part.node is not False]
            if of_each:
                found |= frozenset.intersection(*of_each)
        seen[id(self.node)] = found
        return found
