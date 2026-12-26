"""What the gateway can read of a guardrail's ``expression``.

The rules have a small language of their own
(agentcc-gateway/internal/guardrails/expression/expression.go). The gateway
passes over what it cannot read, so a rule with a mistake is on and blocks
nothing. ``expression_error`` finds the mistake when the rule is saved.

It follows the gateway's parser, also where that one is generous: a closing
bracket may be missing, and a sign it does not know is passed over. Such a rule
runs today and is not refused. Both sides read the same cases, from
testdata/saved_rules.json beside the gateway's parser.
"""

from __future__ import annotations

import re
from typing import NamedTuple

ROOTS = ("request", "response", "metadata")
FUNCTIONS = ("has", "len", "lower", "upper")
BETWEEN = ("contains", "endsWith", "in", "matches", "startsWith")
# Not in the language, but a name that is no field reads as nothing, which is what
# these say: ``metadata.team == null`` finds a request without a team.
NOTHING = ("null", "nil", "none", "undefined")
DEEPEST = 100

_TOKEN = re.compile(
    r"""(?P<space>[ \t\n\r]+)
    |(?P<text>"(?:\\.|[^"\\])*(?:"|\\?\Z)|'(?:\\.|[^'\\])*(?:'|\\?\Z))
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


class _Token(NamedTuple):
    kind: str  # text, number, word, op, a sign itself, or end
    value: str
    at: int  # the first character is 1
    passed_over: tuple[str, int] | None  # the unknown sign right before it


class _Unreadable(Exception):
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
            closed = len(value) > 1 and value[-1] == value[0]
            value = value[1:-1] if closed else value[1:]
        tokens.append(_Token(value if kind == "sign" else kind, value, at, passed_over))
        passed_over = None
    tokens.append(_Token("end", "", len(expression) + 1, passed_over))
    return tokens


def _refuse(token: _Token, what: str, hint: str = "") -> _Unreadable:
    if token.passed_over:
        sign, at = token.passed_over
        what = f'"{sign}" at character {at} is not part of the rule language'
        hint = _HINTS.get(sign, "")
    return _Unreadable(f"{what}. {hint}" if hint else what)


def _place(token: _Token) -> str:
    return "at the end" if token.kind == "end" else f"at character {token.at}"


class _Reader:
    """The gateway's parser, by the same steps. Each step returns the kind of what
    it read: field, nothing, text, number, truth, list, call or a comparison."""

    def __init__(self, expression: str) -> None:
        self.tokens, self.next, self.depth = _tokens(expression), 0, 0

    @property
    def token(self) -> _Token:
        return self.tokens[self.next]

    def take(self) -> _Token:
        token = self.token
        self.next += token.kind != "end"
        return token

    def takes(self, kind: str) -> bool:
        """Whether the next token is of this kind, which is then taken."""
        found = self.token.kind == kind
        self.next += found
        return found

    def whole(self) -> None:
        self.either()
        token = self.token
        if token.kind != "end":
            shown = "(" if token.kind == "(" else token.value[:40]
            hint = _HINTS.get(token.value.lower(), "")
            if token.kind == "(":
                hint = (
                    "A call has one value, such as len(request.messages). contains, "
                    "startsWith, endsWith and matches stand between two values."
                )
            raise _refuse(token, f'"{shown}" is not expected {_place(token)}', hint)

    def either(self) -> str:
        self.depth += 1
        if self.depth > DEEPEST:
            raise _refuse(self.token, "the rule is nested too deeply")
        kind = self.comparison()
        while self.token.kind == "op" and self.token.value in ("&&", "||"):
            self.take()
            self.comparison()
            kind = "comparison"
        self.depth -= 1
        return kind

    def comparison(self) -> str:
        kind = self.value()
        while (self.token.kind == "op" and self.token.value not in ("&&", "||")) or (
            self.token.kind == "word" and self.token.value in BETWEEN
        ):
            sign, right = self.take().value, self.token
            found = self.value()
            if sign == "in" and found in ("text", "number", "truth"):
                raise _refuse(
                    right,
                    f'"in" needs a list {_place(right)}',
                    'Write it in square brackets, such as ["a", "b"].',
                )
            if sign == "matches" and found == "text":
                # Imported here: that module imports this one.
                from agentcc.guardrail_config_validation import go_pattern_error

                if reason := go_pattern_error(right.value):
                    raise _refuse(right, f"{_place(right)}: {reason}")
            kind = "comparison"
        return kind

    def value(self) -> str:
        turned = False
        while self.takes("!"):
            turned = True
        kind = self.primary()
        return "truth" if turned else kind

    def primary(self) -> str:
        token = self.token
        if self.takes("("):
            kind = self.either()
            self.takes(")")
            return kind
        if self.takes("["):
            while self.token.kind not in ("]", "end"):
                if self.token.kind != ",":
                    self.either()
                self.takes(",")
            self.takes("]")
            return "list"
        if self.takes("text"):
            return "text"
        if self.takes("number"):
            if token.value.count(".") > 1:
                raise _refuse(
                    token,
                    f"{token.value[:40]} {_place(token)} is no number",
                    "Write it as a text in quotes.",
                )
            return "number"
        if self.takes("word"):
            return self.named(token)
        raise _refuse(token, f"a value is missing {_place(token)}")

    def named(self, token: _Token) -> str:
        name = token.value
        if name in ("true", "false"):
            return "truth"
        if self.takes("("):
            if name not in FUNCTIONS:
                raise _refuse(
                    token,
                    f'"{name[:40]}" {_place(token)} is no function',
                    f"There are {', '.join(FUNCTIONS)}.",
                )
            self.either()
            self.takes(")")
            return "call"
        path = False
        while self.token.kind in (".", "["):
            path = True
            if self.take().kind == ".":
                self.takes("word")
            else:
                self.takes("number")
                self.takes("]")
        if name in ROOTS:
            return "field"
        if name.lower() in NOTHING and not path:
            return "nothing"
        raise _refuse(
            token,
            f'"{name[:40]}" {_place(token)} is no field',
            _HINTS.get(name.lower())
            or "A field starts with request, response or metadata, and a text "
            "stands in quotes.",
        )


def expression_error(expression: object) -> str | None:
    """Why the gateway cannot run this rule as it is written, with the place of the
    mistake, or None. A field of a request is not checked by its name, because a
    request may have fields of its own."""
    if not isinstance(expression, str):
        return "it must be a text"
    if not expression.strip():
        return "it is empty"
    try:
        _Reader(expression).whole()
    except _Unreadable as exc:
        return str(exc)
    return None
