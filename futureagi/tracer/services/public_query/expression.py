"""Strict parser for the public ``filter=`` expression.

The grammar is the LangSmith run-filter subset that the conjunctive Observe
filter DSL can represent exactly::

    expression := call
    call       := NAME "(" [ argument ( "," argument )* ] ")"
    argument   := call | literal | list | field
    list       := "[" [ literal ( "," literal )* ] "]"
    literal    := STRING | NUMBER | true | false | null
    field      := NAME ( "." KEY )*

``and(...)`` may nest; every other call is a comparison
``op(field, value)``.  ``or`` and ``not`` are rejected with a clear message
because the Observe DSL is a conjunction of leaves. Nothing is evaluated: the
parser builds plain :class:`Comparison` tuples and every size is capped so one
request cannot build an unbounded tree.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

MAX_EXPRESSION_CHARS = 4096
MAX_COMPARISONS = 32
MAX_DEPTH = 8
MAX_LIST_VALUES = 64
MAX_FIELD_CHARS = 256

COMPARISON_OPERATORS = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "contains"}
)
CONJUNCTION = "and"
UNSUPPORTED_LOGICAL = {
    "or": "or(...) is not supported: filters are a conjunction, so combine "
    "conditions with and(...) or send separate requests.",
    "not": "not(...) is not supported: use the negated operator instead, "
    "for example neq(field, value).",
}


class PublicQueryError(ValueError):
    """A client error in a public query parameter, safe to return verbatim."""

    def __init__(self, code: str, message: str, *, param: str = "filter") -> None:
        self.code = code
        self.message = message
        self.param = param
        super().__init__(message)


@dataclass(frozen=True)
class Comparison:
    op: str
    field: str
    value: Any


@dataclass(frozen=True)
class _Field:
    path: str


@dataclass(frozen=True)
class _Call:
    name: str
    args: tuple[Any, ...]
    position: int


_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<punct>[(),\[\]])
  | (?P<string>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
  | (?P<number>-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<name>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_\-:/@$]+)*)
    """,
    re.VERBOSE,
)
_ESCAPES = {
    '"': '"',
    "'": "'",
    "\\": "\\",
    "/": "/",
    "n": "\n",
    "t": "\t",
    "r": "\r",
}
_KEYWORDS = {"true": True, "false": False, "null": None}


def _error(message: str) -> PublicQueryError:
    return PublicQueryError("invalid_filter", message)


def _hex4(text: str) -> int | None:
    if len(text) != 4 or not all(c in "0123456789abcdefABCDEF" for c in text):
        return None
    return int(text, 16)


def _unescape(raw: str, position: int) -> str:
    body = raw[1:-1]
    out: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 >= len(body):
            raise _error(f"Unterminated escape in string at position {position}.")
        escaped = body[index + 1]
        if escaped == "u":
            code = _hex4(body[index + 2 : index + 6])
            if code is None:
                raise _error(f"Invalid \\u escape in string at position {position}.")
            index += 6
            if 0xD800 <= code <= 0xDBFF and body[index : index + 2] == "\\u":
                low = _hex4(body[index + 2 : index + 6])
                if low is not None and 0xDC00 <= low <= 0xDFFF:
                    code = 0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)
                    index += 6
            if 0xD800 <= code <= 0xDFFF:
                raise _error(
                    f"Unpaired surrogate \\u escape in string at position {position}."
                )
            out.append(chr(code))
            continue
        if escaped not in _ESCAPES:
            raise _error(
                f"Invalid escape \\{escaped} in string at position {position}."
            )
        out.append(_ESCAPES[escaped])
        index += 2
    return "".join(out)


def _tokenize(text: str) -> list[tuple[str, Any, int]]:
    tokens: list[tuple[str, Any, int]] = []
    position = 0
    while position < len(text):
        match = _TOKEN_RE.match(text, position)
        if match is None:
            raise _error(
                f"Unexpected character {text[position]!r} at position {position}."
            )
        kind = match.lastgroup
        assert kind is not None
        raw = match.group(kind)
        if kind == "punct":
            tokens.append((raw, raw, position))
        elif kind == "string":
            tokens.append(("literal", _unescape(raw, position), position))
        elif kind == "number":
            number = float(raw) if any(c in raw for c in ".eE") else int(raw)
            if isinstance(number, float) and not math.isfinite(number):
                raise _error(f"Number at position {position} is not finite.")
            tokens.append(("literal", number, position))
        elif kind == "name":
            if raw in _KEYWORDS:
                tokens.append(("literal", _KEYWORDS[raw], position))
            else:
                if len(raw) > MAX_FIELD_CHARS:
                    raise _error(
                        f"Name at position {position} exceeds {MAX_FIELD_CHARS} "
                        "characters."
                    )
                tokens.append(("name", raw, position))
        position = match.end()
    tokens.append(("end", None, len(text)))
    return tokens


class _Parser:
    def __init__(self, tokens: list[tuple[str, Any, int]]) -> None:
        self.tokens = tokens
        self.index = 0

    def peek(self) -> tuple[str, Any, int]:
        return self.tokens[self.index]

    def take(self, kind: str) -> tuple[str, Any, int]:
        token = self.peek()
        if token[0] != kind:
            raise _error(self._expected(kind, token))
        self.index += 1
        return token

    @staticmethod
    def _expected(kind: str, token: tuple[str, Any, int]) -> str:
        found = "end of expression" if token[0] == "end" else repr(token[1])
        wanted = {"name": "a function or field name", "end": "end of expression"}
        return f"Expected {wanted.get(kind, repr(kind))} at position {token[2]}, found {found}."

    def parse(self) -> _Call:
        token = self.peek()
        if token[0] != "name":
            raise _error('A filter must be a function call such as eq(name, "chat").')
        call = self.call(depth=1)
        self.take("end")
        return call

    def call(self, depth: int) -> _Call:
        if depth > MAX_DEPTH:
            raise _error(f"Filter nesting exceeds the maximum depth of {MAX_DEPTH}.")
        _kind, name, position = self.take("name")
        self.take("(")
        args: list[Any] = []
        if self.peek()[0] != ")":
            while True:
                args.append(self.argument(depth))
                if self.peek()[0] == ",":
                    self.index += 1
                    continue
                break
        self.take(")")
        return _Call(name=name, args=tuple(args), position=position)

    def argument(self, depth: int) -> Any:
        kind, value, _position = self.peek()
        if kind == "name":
            if self.tokens[self.index + 1][0] == "(":
                return self.call(depth + 1)
            self.index += 1
            return _Field(value)
        if kind == "literal":
            self.index += 1
            return value
        if kind == "[":
            return self.list_literal()
        raise _error(self._expected("argument", self.peek()))

    def list_literal(self) -> list[Any]:
        _kind, _value, position = self.take("[")
        values: list[Any] = []
        if self.peek()[0] != "]":
            while True:
                kind, value, item_position = self.peek()
                if kind != "literal":
                    raise _error(
                        f"List members must be literals (position {item_position})."
                    )
                self.index += 1
                values.append(value)
                if len(values) > MAX_LIST_VALUES:
                    raise _error(
                        f"A list at position {position} has more than "
                        f"{MAX_LIST_VALUES} values."
                    )
                if self.peek()[0] == ",":
                    self.index += 1
                    continue
                break
        self.take("]")
        return values


def _comparison(call: _Call, operators: frozenset[str]) -> Comparison:
    name = call.name.lower()
    if name not in operators:
        supported = ", ".join(sorted(operators | {CONJUNCTION}))
        raise PublicQueryError(
            "unsupported_operator",
            f"Unknown operator {call.name!r}. Supported operators: {supported}.",
        )
    if len(call.args) != 2:
        raise _error(f"{name}(...) takes exactly two arguments: a field and a value.")
    field, value = call.args
    if not isinstance(field, _Field):
        raise _error(f"The first argument of {name}(...) must be a field name.")
    if isinstance(value, (_Field, _Call)):
        raise _error(
            f"The second argument of {name}(...) must be a literal value; "
            'quote strings, for example eq(name, "chat").'
        )
    if name == "in":
        if not isinstance(value, list) or not value:
            raise _error(
                'in(...) needs a non-empty list, for example in(status, ["OK"]).'
            )
    elif isinstance(value, list) and name != "contains":
        raise _error(f"{name}(...) needs a single value, not a list.")
    return Comparison(op=name, field=field.path, value=value)


def _flatten(
    call: _Call,
    out: list[Comparison],
    operators: frozenset[str] = COMPARISON_OPERATORS,
) -> None:
    name = call.name.lower()
    if name in UNSUPPORTED_LOGICAL:
        raise PublicQueryError("unsupported_operator", UNSUPPORTED_LOGICAL[name])
    if name == CONJUNCTION:
        if not call.args:
            raise _error("and(...) needs at least one condition.")
        for argument in call.args:
            if not isinstance(argument, _Call):
                raise _error(
                    "Every argument of and(...) must be a condition such as "
                    "eq(field, value)."
                )
            _flatten(argument, out, operators)
        return
    out.append(_comparison(call, operators))
    if len(out) > MAX_COMPARISONS:
        raise _error(f"A filter may contain at most {MAX_COMPARISONS} conditions.")


def parse_filter_expression(
    text: str | None, operators: frozenset[str] = COMPARISON_OPERATORS
) -> list[Comparison]:
    """Parse ``text`` into a flat conjunction of comparisons.

    An empty or missing expression is no filter. ``operators`` names the
    comparisons a caller answers; the public Observe read keeps the default. Raises
    :class:`PublicQueryError` for every malformed, unsupported or oversized
    input.
    """

    if text is None:
        return []
    if not isinstance(text, str):
        raise _error("filter must be a string.")
    if len(text) > MAX_EXPRESSION_CHARS:
        raise _error(f"filter exceeds {MAX_EXPRESSION_CHARS} characters.")
    if not text.strip():
        return []
    root = _Parser(_tokenize(text)).parse()
    comparisons: list[Comparison] = []
    _flatten(root, comparisons, operators)
    return comparisons


@dataclass(frozen=True)
class Group:
    """An ``and``, ``or`` or ``not`` over comparisons and other groups."""

    op: str
    children: tuple[Any, ...]


def _tree(call: _Call, operators: frozenset[str], count: list[int]) -> Any:
    name = call.name.lower()
    if name in (CONJUNCTION, "or", "not"):
        if not call.args:
            raise _error(f"{name}(...) needs at least one condition.")
        if name == "not" and len(call.args) != 1:
            raise _error("not(...) takes exactly one condition.")
        for argument in call.args:
            if not isinstance(argument, _Call):
                raise _error(
                    f"Every argument of {name}(...) must be a condition such as "
                    "eq(field, value)."
                )
        return Group(name, tuple(_tree(a, operators, count) for a in call.args))
    comparison = _comparison(call, operators)
    count[0] += 1
    if count[0] > MAX_COMPARISONS:
        raise _error(f"A filter may contain at most {MAX_COMPARISONS} conditions.")
    return comparison


def parse_filter_tree(
    text: str | None, operators: frozenset[str] = COMPARISON_OPERATORS
) -> Any:
    """Parse ``text`` into a tree of comparisons joined by and/or/not.

    Opt-in for callers that can answer or(...) and not(...); the public Observe
    read keeps :func:`parse_filter_expression`, which refuses them. The same
    size caps apply. An empty or missing expression is ``None``.
    """

    if text is None:
        return None
    if not isinstance(text, str):
        raise _error("filter must be a string.")
    if len(text) > MAX_EXPRESSION_CHARS:
        raise _error(f"filter exceeds {MAX_EXPRESSION_CHARS} characters.")
    if not text.strip():
        return None
    return _tree(_Parser(_tokenize(text)).parse(), operators, [0])
