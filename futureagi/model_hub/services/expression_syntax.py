"""The grid's fixed expression grammar; tokens never become executable code."""

import json
import re
from typing import Any

FUNCTIONS = {
    "len": (1, 1),
    "lower": (1, 1),
    "upper": (1, 1),
    "abs": (1, 1),
    "round": (1, 2),
    "min": (1, 2000),
    "max": (1, 2000),
    "coalesce": (1, 2000),
}
PRECEDENCE = {
    "or": 1,
    "and": 2,
    "=": 3,
    "!=": 3,
    "<": 3,
    "<=": 3,
    ">": 3,
    ">=": 3,
    "in": 3,
    "contains": 3,
    "startswith": 3,
    "is": 3,
    "+": 4,
    "-": 4,
    "*": 5,
    "/": 5,
}
KEYWORDS = set(PRECEDENCE) | {"not", "empty", "true", "false", "null"}
VERDICTS = {"pass", "fail", "skipped", "na", "error"}
NUMBER = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
RUN = re.compile(r"#[0-9]+[A-Za-z]+(?:·[0-9]+)?")
TOO_DEEP = "Expression is nested too deeply (32 levels at most)."


class ExpressionError(ValueError):
    pass


def tokenize(text):
    tokens: list[tuple[str, Any]] = []
    index = 0
    if len(text.encode("utf-16-le", errors="surrogatepass")) // 2 > 2000:
        raise ExpressionError("Expression is too long (2,000 characters at most).")
    while index < len(text):
        char = text[index]
        if char in " \t\r\n":
            index += 1
            continue
        if char in "\"'“‘`":
            close = {"“": "”", "‘": "’"}.get(char, char)
            index += 1
            value = ""
            while index < len(text) and text[index] != close:
                if text[index] == "\\" and char != "`" and index + 1 < len(text):
                    index += 1
                value += text[index]
                index += 1
            if index == len(text):
                raise ExpressionError(
                    "Missing closing back quote (`)."
                    if char == "`"
                    else f"Missing closing quote ({char})."
                )
            if char == "`" and not value.strip():
                raise ExpressionError("Empty back-quoted name.")
            tokens.append(("name" if char == "`" else "literal", value))
            index += 1
            continue
        after_name = tokens and (
            tokens[-1][0] in ("name", "word", "run") or tokens[-1] == ("op", ")")
        )
        match = None if char == "." and after_name else NUMBER.match(text, index)
        if match:
            suffix = NAME.match(text, match.end())
            if suffix:
                bad = text[index : suffix.end()]
                raise ExpressionError(f"“{bad}” is not a number or a name.")
            tokens.append(("literal", float(match[0])))
            index = match.end()
            continue
        match = RUN.match(text, index) if char == "#" else NAME.match(text, index)
        if match:
            tokens.append(("run" if char == "#" else "word", match[0]))
            index = match.end()
            continue
        if char == "#":
            raise ExpressionError("A run is written like #2B.")
        op = text[index : index + 2]
        if op in ("==", "!=", ">=", "<="):
            index += 2
        elif char in "=<>+-*/(),.≠≥≤":
            op = {"≠": "!=", "≥": ">=", "≤": "<="}.get(char, char)
            index += 1
        else:
            raise ExpressionError(f"Unexpected “{char}”.")
        tokens.append(("op", "=" if op == "==" else op))
    return tokens + [("end", "")]


def show(token):
    kind, value = token
    if kind == "name":
        return f"`{value}`"
    if kind == "literal" and isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    return (
        str(int(value))
        if isinstance(value, float) and value.is_integer()
        else str(value)
    )


class Parser:
    tokens: list[tuple[str, Any]]
    position: int

    def peek(self):
        kind, value = self.tokens[self.position]
        return value.lower() if kind == "word" else value if kind == "op" else ""

    def take(self):
        token = self.tokens[self.position]
        self.position += 1
        return token

    def close(self):
        if self.peek() == ")":
            self.take()
            return
        if self.tokens[self.position][0] == "end":
            raise ExpressionError("Missing “)”.")
        raise ExpressionError(
            f"Expected “)” or “,”, found “{show(self.tokens[self.position])}”."
        )

    def needed(self, token):
        if self.tokens[self.position][0] == "end":
            raise ExpressionError(f"Unexpected “{show(token)}” at the end.")

    def literal(self):
        kind, value = self.take()
        if kind == "end":
            raise ExpressionError("Expected a value after “in”.")
        if (kind, value) == ("op", "-"):
            kind, value = self.take()
            if kind == "literal" and isinstance(value, float):
                return ["literal", -value]
            raise ExpressionError('A list holds values ("es", 3, true), not “-”.')
        if kind == "literal":
            return [kind, value]
        lower = str(value).lower()
        if kind == "word" and lower in ("true", "false", "null"):
            return ["literal", {"true": True, "false": False, "null": None}[lower]]
        if kind == "word" and lower not in KEYWORDS:
            return ["word", lower]
        raise ExpressionError(
            f'A list holds values ("es", 3, true), not “{show((kind, value))}”.'
        )

    def parse(self, minimum=1, depth=0):
        if depth > 32:
            raise ExpressionError(TOO_DEEP)
        kind, value = token = self.take()
        lower = value.lower() if isinstance(value, str) else value
        if kind == "end":
            raise ExpressionError("Type an expression.")
        if token == ("op", "("):
            if self.tokens[self.position][0] == "end":
                raise ExpressionError("Missing “)”.")
            left = self.parse(depth=depth + 1)
            self.close()
        elif token == ("op", "-") or (
            kind == "word" and lower == "not" and minimum <= 3
        ):
            self.needed(token)
            left = [
                "op",
                "not" if lower == "not" else "neg",
                [self.parse(3 if lower == "not" else 6, depth + 1)],
            ]
        elif kind == "literal":
            left = [kind, value]
        elif kind == "word" and lower in ("true", "false", "null"):
            left = ["literal", {"true": True, "false": False, "null": None}[lower]]
        elif kind == "word" and lower in KEYWORDS:
            if self.position > 1:
                self.needed(token)
            raise ExpressionError(f"Expected a value, found “{value}”.")
        elif kind in ("word", "name", "run"):
            called = False
            run = kind == "run" or (
                kind == "word"
                and lower in ("any", "all", "baseline")
                and self.peek() == "."
            )
            if kind == "word" and self.peek() == "(":
                called = True
                if lower != "run" and lower not in FUNCTIONS:
                    raise ExpressionError(
                        f"Unknown function “{value}”. Functions: "
                        + ", ".join(FUNCTIONS)
                        + "."
                    )
                self.take()
                if self.tokens[self.position][0] == "end":
                    raise ExpressionError("Missing “)”.")
                args = []
                if self.peek() != ")":
                    args.append(self.parse(depth=depth + 1))
                    while self.peek() == ",":
                        self.needed(self.take())
                        args.append(self.parse(depth=depth + 1))
                self.close()
                if lower != "run":
                    left = ["call", lower, args]
                else:
                    if (
                        len(args) != 1
                        or args[0][0] != "literal"
                        or not isinstance(args[0][1], str)
                    ):
                        raise ExpressionError('Write run("<label or id>").')
                    run = True
            if run or not called:
                path = [] if run else [value]
                if run and self.peek() != ".":
                    raise ExpressionError(
                        f"A run needs a field after it, like {value}.output."
                    )
                while self.peek() == ".":
                    self.take()
                    part_kind, part = self.take()
                    if part_kind == "end":
                        previous = path[-1] if path else value
                        raise ExpressionError(
                            f"Expected a field name after “{previous}.”."
                        )
                    if part_kind == "literal" and isinstance(part, float):
                        part = str(int(part)) if part.is_integer() else None
                    elif part_kind not in ("word", "name"):
                        part = None
                    if part is None:
                        found = show(self.tokens[self.position - 1])
                        raise ExpressionError(
                            f"Expected a field name after “.”, found “{found}”."
                        )
                    path.append(part)
                left = (
                    ["word", lower]
                    if (
                        not run
                        and kind == "word"
                        and lower in VERDICTS
                        and len(path) == 1
                    )
                    else ["field", path, run]
                )
        else:
            raise ExpressionError(f"Expected a value, found “{show(token)}”.")
        compared = False
        while True:
            op = self.peek()
            negated = op == "not"
            if negated:
                op = str(self.tokens[self.position + 1][1]).lower()
                if op not in ("in", "contains", "startswith"):
                    break
            priority = PRECEDENCE.get(op, 0)
            if priority < minimum or priority == 3 and compared:
                break
            compared = priority == 3
            if negated:
                self.take()
            token = self.take()
            if op == "is":
                negated = self.peek() == "not"
                if negated:
                    self.take()
                if self.peek() != "empty":
                    if self.tokens[self.position][0] == "end":
                        suffix = " not" if negated else ""
                        raise ExpressionError(f"Unexpected “is{suffix}” at the end.")
                    raise ExpressionError("Write “is empty” or “is not empty”.")
                self.take()
                left = ["op", "empty", [left]]
            else:
                if op == "in" and self.peek() == "(":
                    self.take()
                    if self.peek() == ")":
                        raise ExpressionError("Expected a value after “in”.")
                    items = [self.literal()]
                    while self.peek() == ",":
                        self.take()
                        items.append(self.literal())
                    self.close()
                    right = ["op", "list", items]
                else:
                    if op == "in" and self.tokens[self.position][0] == "end":
                        raise ExpressionError("Expected a value after “in”.")
                    self.needed(token)
                    right = self.parse(priority + 1, depth)
                left = ["op", op, [left, right]]
            if negated:
                left = (
                    ["op", "not", [left]]
                    if op == "is"
                    else ["op", "not_" + op, left[2]]
                )
        return left
