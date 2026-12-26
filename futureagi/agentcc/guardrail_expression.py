"""What the gateway makes of a guardrail's ``expression``.

The rules have a small language of their own
(agentcc-gateway/internal/guardrails/expression/expression.go). The gateway
passes over what it cannot read, so a rule with a mistake is on and may block
nothing, or everything. ``read_expression`` names the mistakes and says what
becomes of the rule.

It takes the gateway's steps one by one, also where they are generous: a closing
bracket may be missing, and a sign that is unknown is passed over. Both sides
read the same cases, from testdata/saved_rules.json beside the gateway's parser.
"""

from __future__ import annotations

import operator
import re
from typing import NamedTuple

ROOTS = ("request", "response", "metadata")
FUNCTIONS = ("has", "len", "lower", "upper")
BETWEEN = ("contains", "endsWith", "in", "matches", "startsWith")
# Not in the language, but a name that is no field reads as nothing, which is what
# these say: ``metadata.team == null`` finds a request without a team.
NOTHING = ("null", "nil", "none", "undefined")
# A longer or deeper rule is not judged: nobody writes one by hand.
LONGEST = 10_000
DEEPEST = 60

NEVER, SOMETIMES, ALWAYS = "never", "sometimes", "always"

_TOKEN = re.compile(
    r"""(?P<space>[ \t\n\r]+)
    |(?P<text>"(?:\\.|[^"\\])*(?:(?P<double>")|\\?\Z)
              |'(?:\\.|[^'\\])*(?:(?P<single>')|\\?\Z))
    |(?P<number>[0-9][0-9.]*)
    |(?P<word>[A-Za-z_][A-Za-z0-9_]*)
    |(?P<op>==|!=|>=|<=|&&|\|\||>|<)
    |(?P<sign>[!()\[\],.])
    |(?P<other>.)""",
    re.VERBOSE | re.DOTALL,
)
_HINTS = {
    "=": "Compare with ==.",
    "&": "Write && for and.",
    "|": "Write || for or.",
    "and": "Write && for and.",
    "or": "Write || for or.",
    "not": "Write ! for not.",
    "is": "Compare with ==.",
    "equals": "Compare with ==.",
    "eq": "Compare with ==.",
    **dict.fromkeys(
        "\u201c\u201d\u201e\u2018\u2019`", "Write a text in straight quotes."
    ),
}


class Reading(NamedTuple):
    """``mistakes`` each say what is wrong and where. ``acts`` is what the rule does
    all the same: never, sometimes or always."""

    mistakes: tuple[str, ...]
    acts: str


class _Token(NamedTuple):
    kind: str  # text, number, word, op, a sign itself, or end
    value: str
    at: int  # the first character is 1
    passed_over: tuple[str, int] | None  # the unknown sign right before it


class _Value(NamedTuple):
    """What is known of a value before any request is seen."""

    kind: str  # nothing, text, number, truth, list, field, call
    # For a truth whether it is one, else whether it has a letter when it is written as
    # a text. None when a request decides.
    sure: bool | None = None
    text: str = ""
    number: float = 0.0
    items: tuple[_Value, ...] = ()

    @property
    def empty(self) -> bool:
        """Nothing is compared as the empty text."""
        return self.kind == "nothing" or (self.kind == "text" and self.sure is False)


_NIL = _Value("nothing", False)


def _number(value: float) -> _Value:
    return _Value("number", True, number=value)


def _text(value: str) -> _Value:
    return _Value("text", bool(value), value)


_ORDER = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "<=": operator.le,
    ">=": operator.ge,
}


class _TooDeep(Exception):
    pass


def _tokens(expression: str) -> list[_Token]:
    tokens, passed_over = [], None
    for found in _TOKEN.finditer(expression):
        kind, value, at = found.lastgroup or "other", found[0], found.start() + 1
        if kind == "space":
            continue
        if kind == "other":
            passed_over = passed_over or (value, at)
            continue
        if kind == "text":
            value = value[1:-1] if found["double"] or found["single"] else value[1:]
        tokens.append(_Token(value if kind == "sign" else kind, value, at, passed_over))
        passed_over = None
    tokens.append(_Token("end", "", len(expression) + 1, passed_over))
    return tokens


def _place(token: _Token) -> str:
    return "at the end" if token.kind == "end" else f"at character {token.at}"


def _is_true(value: _Value) -> bool | None:
    """The gateway's toBool: None when a request decides."""
    if value.kind in ("nothing", "list"):
        return False
    if value.kind == "number":
        return value.number != 0
    return value.sure if value.kind in ("truth", "text") else None


def _is_written(value: _Value) -> bool | None:
    """Whether the value has a letter when it is written as a text."""
    return True if value.kind == "truth" else value.sure


def _not(truth: bool | None) -> bool | None:
    return None if truth is None else not truth


def _compared(sign: str, left: _Value, right: _Value) -> bool | None:
    """What a comparison gives when one side is nothing or can never fit, or both are
    numbers. Every other one depends on the request here, although two texts would not."""
    nil_left, nil_right = left.empty, right.empty
    if sign == "in":
        if right.kind != "list":
            return None if right.kind == "field" else False
        found = {_compared("==", left, item) for item in right.items}
        return True if True in found else None if None in found else False
    if sign == "matches":
        return True if nil_right else None
    if sign in ("contains", "startsWith", "endsWith"):
        if nil_right:
            return True  # every text has the empty one in it
        return _not(_is_written(right)) if nil_left else None
    if left.kind == right.kind == "number":
        return bool(_ORDER[sign](left.number, right.number))
    if not (nil_left or nil_right):
        return None
    # The empty text is before every other.
    same = _not(_is_written(right if nil_left else left))
    if sign == "==":
        return same
    if sign == "!=":
        return _not(same)
    before = sign in ("<", "<=")
    if nil_left == before:  # nothing <, nothing <=, > nothing, >= nothing
        return True if sign in ("<=", ">=") else _not(same)
    return same if sign in ("<=", ">=") else False


def _called(name: str, given: _Value) -> _Value:
    """What a function gives: a fixed value for nothing, and what is known of others."""
    nothing = given.kind == "nothing"
    if name == "has":
        # A field may be there and empty, so only one that has a letter is sure.
        there = given.sure or None if given.kind == "field" else not nothing
        return _Value("truth", there)
    if name == "len":
        if nothing or given.kind in ("number", "truth"):
            return _number(0)
        return _Value("call", True)
    return _text("") if nothing else _Value("call", _is_written(given))


class _Reader:
    """The gateway's parser and evaluator, by the same steps, on values that no request
    has filled yet."""

    def __init__(self, expression: str) -> None:
        self.tokens, self.next, self.depth, self.lists = _tokens(expression), 0, 0, 0
        self.mistakes: list[str] = []

    @property
    def token(self) -> _Token:
        return self.tokens[self.next]

    def takes(self, kind: str) -> bool:
        """Whether the next token is of this kind, which is then taken."""
        found = self.token.kind == kind
        self.next += found and kind != "end"
        return found

    def mistake(self, token: _Token, what: str, hint: str = "") -> None:
        if token.passed_over:
            sign, at = token.passed_over
            what = f'"{sign}" at character {at} is not part of the rule language'
            hint = _HINTS.get(sign, "")
        self.mistakes.append(f"{what}. {hint}" if hint else what)

    def whole(self) -> Reading:
        value = self.either()
        token = self.token
        if token.kind != "end":
            # The gateway drops a rule with something left over.
            hint = _HINTS.get(token.value.lower(), "")
            if token.kind == "(":
                hint = (
                    "A call has one value, such as len(request.messages). contains, "
                    "startsWith, endsWith and matches stand between two values."
                )
            self.mistake(
                token, f'"{token.value[:40]}" is not expected {_place(token)}', hint
            )
            return Reading(tuple(self.mistakes), NEVER)
        acts = {None: SOMETIMES, True: ALWAYS, False: NEVER}[_is_true(value)]
        return Reading(tuple(self.mistakes), acts)

    def either(self) -> _Value:
        self.depth += 1
        if self.depth > DEEPEST:
            raise _TooDeep
        value = self.both()
        while self.token.kind == "op" and self.token.value == "||":
            self.next += 1
            sides = (_is_true(value), _is_true(self.both()))
            sure = True if True in sides else None if None in sides else False
            value = _Value("truth", sure)
        self.depth -= 1
        return value

    def both(self) -> _Value:
        value = self.comparison()
        while self.token.kind == "op" and self.token.value == "&&":
            self.next += 1
            sides = (_is_true(value), _is_true(self.comparison()))
            sure = False if False in sides else None if None in sides else True
            value = _Value("truth", sure)
        return value

    def comparison(self) -> _Value:
        left = self.value()
        while (self.token.kind == "op" and self.token.value not in ("&&", "||")) or (
            self.token.kind == "word" and self.token.value in BETWEEN
        ):
            sign = self.token.value
            self.next += 1
            at = self.token
            right = self.value()
            sure = _compared(sign, left, right)
            if sign == "in" and right.kind not in ("list", "field", "nothing"):
                self.mistake(
                    at,
                    f'"in" needs a list {_place(at)}',
                    'Write it in square brackets, such as ["a", "b"].',
                )
            if sign == "matches" and right.kind == "text":
                # Imported here: that module imports this one.
                from agentcc.guardrail_config_validation import go_pattern_error

                if reason := go_pattern_error(right.text):
                    self.mistake(at, f"{_place(at)}: {reason}")
                    sure = False
            left = _Value("truth", sure)
        return left

    def value(self) -> _Value:
        turned = 0
        while self.takes("!"):
            turned += 1
        value = self.primary()
        if not turned:
            return value
        sure = _is_true(value)
        return _Value("truth", _not(sure) if turned % 2 else sure)

    def primary(self) -> _Value:
        token = self.token
        if self.takes("("):
            value = self.either()
            self.takes(")")
            return value
        if self.takes("["):
            self.lists += 1
            items = []
            while self.token.kind not in ("]", "end"):
                items.append(self.either())
                self.takes(",")
            self.lists -= 1
            self.takes("]")
            return _Value("list", True, items=tuple(items))
        if self.takes("text"):
            return _text(token.value)
        if self.takes("number"):
            points = token.value.count(".")
            if points > 1:
                self.mistake(
                    token,
                    f"{token.value[:40]} {_place(token)} is no number",
                    "Write it as a text in quotes.",
                )
                return _number(0)
            # The gateway keeps a whole number in 64 bits.
            read = float(token.value)
            return _number(read if points else min(read, float(2**63 - 1)))
        if self.takes("word"):
            return self.named(token)
        # A doubled comma in a list is an item that is nothing, and hurts nobody.
        if not (self.lists and token.kind == ","):
            self.mistake(token, f"a value is missing {_place(token)}")
        self.next += token.kind != "end"
        return _NIL

    def named(self, token: _Token) -> _Value:
        name = token.value
        if name in ("true", "false"):
            return _Value("truth", name == "true")
        if self.takes("("):
            given = self.either()
            self.takes(")")
            if name in FUNCTIONS:
                return _called(name, given)
            self.mistake(
                token,
                f'"{name[:40]}" {_place(token)} is no function',
                f"There are {', '.join(FUNCTIONS)}.",
            )
            return _NIL
        path = [name]
        while self.token.kind in (".", "["):
            dot = self.token.kind == "."
            self.next += 1
            if self.token.kind == ("word" if dot else "number"):
                path.append(self.token.value)
                self.next += 1
            if not dot:
                self.takes("]")
        if name in ROOTS:
            # A call without a model is refused before any rule is asked.
            return _Value("field", True if path == ["request", "model"] else None)
        if name.lower() not in NOTHING or len(path) > 1:
            self.mistake(
                token,
                f'"{name[:40]}" {_place(token)} is no field',
                _HINTS.get(name.lower())
                or "A field starts with request, response or metadata, and a text "
                "stands in quotes.",
            )
        return _NIL


def read_expression(expression: object) -> Reading:
    """The mistakes in a rule, and what it does all the same. A field of a request is
    not checked by its name, because a request may have fields of its own."""
    if not isinstance(expression, str):
        return Reading(("it must be a text",), NEVER)
    if not expression:
        return Reading(("it is empty",), NEVER)
    if len(expression) > LONGEST:
        return Reading((), SOMETIMES)
    try:
        return _Reader(expression).whole()
    except _TooDeep:
        return Reading((), SOMETIMES)
