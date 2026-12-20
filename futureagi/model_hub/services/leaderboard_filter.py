"""Bounded runs-scope expressions. Fixed grammar/functions, never Python eval."""

import json
import math
import operator
import re

NUMBER = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?")
NAME = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*")
WORDS = {"pass", "fail", "skipped", "na", "error"}
KINDS = {"prompt", "agent", "code", "harness", "voice", "external", "http"}
ARITY = {
    "len": (1, 1),
    "lower": (1, 1),
    "upper": (1, 1),
    "abs": (1, 1),
    "round": (1, 2),
    "min": (1, 1000),
    "max": (1, 1000),
    "coalesce": (1, 1000),
}
OPS = {
    "=": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
}


class Word(str):
    """Bare enumerated words compare case-insensitively, unlike quoted text."""


def number(value):
    if isinstance(value, (bool, Word)) or value is None:
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def missing(value):
    return value is None or (type(value) is float and not math.isfinite(value))


def empty(value):
    return (
        isinstance(value, Word)
        or missing(value)
        or value == ""
        or value == []
        or value == {}
    )


def text(value):
    if isinstance(value, Word):
        return "{}"
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    )


def truth(value):
    return not isinstance(value, Word) and not empty(value) and bool(value)


def equal(a, b):
    if isinstance(a, Word):
        return isinstance(b, str) and b.lower() == a
    if isinstance(b, Word):
        return equal(b, a)
    if isinstance(a, list) and not isinstance(b, list):
        return any(not missing(v) and equal(v, b) for v in a)
    if isinstance(b, list) and not isinstance(a, list):
        return equal(b, a)
    if isinstance(a, bool) or isinstance(b, bool):
        return text(a).lower() == text(b).lower()
    x, y = number(a), number(b)
    if (
        x is not None
        and y is not None
        and (type(a) in (float, int) or type(b) in (float, int))
    ):
        return x == y
    return text(a) == text(b) if isinstance(a, (dict, list)) else a == b


def contains(a, b):
    needle = str(b) if isinstance(b, Word) else text(b).lower()
    if isinstance(a, list):
        return any(not missing(v) and text(v).lower() == needle for v in a)
    return needle in text(a).lower()


def call(fn, args):
    v = args[0]
    if fn == "coalesce":
        return next((x for x in args if not empty(x)), None)
    ns = [n for x in args if (n := number(x)) is not None]
    if fn in {"min", "max"}:
        return (min(ns) if fn == "min" else max(ns)) if ns else None
    if missing(v):
        return None
    if fn == "len":
        if isinstance(v, Word):
            return 0
        return len(v) if isinstance(v, (list, dict)) else len(text(v))
    if fn in {"lower", "upper"}:
        return text(v).lower() if fn == "lower" else text(v).upper()
    n = number(v)
    if n is None:
        return None
    if fn == "abs":
        return abs(n)
    places = number(args[1]) if len(args) > 1 else 0
    factor = 10 ** max(0, min(12, int(places or 0)))
    scaled = n * factor
    return math.floor(scaled + 0.5) / factor if math.isfinite(scaled) else None


def tokens_of(source):
    tokens, pos = [], 0
    while pos < len(source):
        char = source[pos]
        if char.isspace():
            pos += 1
            continue
        if char in "\"'“‘`":
            close = {"“": "”", "‘": "’"}.get(char, char)
            pos, value = pos + 1, ""
            while pos < len(source) and source[pos] != close:
                if source[pos] == "\\" and char != "`" and pos + 1 < len(source):
                    pos += 1
                value += source[pos]
                pos += 1
            if pos == len(source):
                raise ValueError(f"Missing closing quote ({char}).")
            if char == "`" and not value.strip():
                raise ValueError("Empty back-quoted name.")
            tokens.append(("name" if char == "`" else "lit", value))
            pos += 1
            continue
        after_name = tokens and tokens[-1][0] in {"name", "ident"}
        match = None if char == "." and after_name else NUMBER.match(source, pos)
        if match:
            tokens.append(("lit", float(match[0])))
            pos = match.end()
            continue
        match = NAME.match(source, pos)
        if match:
            tokens.append(("ident", match[0]))
            pos = match.end()
            continue
        op = source[pos : pos + 2]
        if op not in {"!=", "<=", ">=", "=="}:
            op = char
        op = {"==": "=", "≠": "!=", "≤": "<=", "≥": ">="}.get(op, op)
        if op not in {*OPS, "(", ")", ",", "."}:
            raise ValueError(f"Unexpected “{char}”.")
        tokens.append(("op", op))
        pos += 2 if source[pos : pos + 2] in {"!=", "<=", ">=", "=="} else 1
    return tokens + [("end", "")]


def compile_filter(source, fields):
    source = source.strip()
    if not source:
        return lambda row: True
    if len(source) > 2000:
        raise ValueError("Expression is too long (2,000 characters at most).")
    tokens, index = tokens_of(source), 0
    if len(tokens) > 512:
        raise ValueError("Expression has too many terms (511 tokens at most).")

    def peek():
        kind, value = tokens[index]
        return value.lower() if kind == "ident" else value if kind == "op" else None

    def take(expected=None):
        nonlocal index
        if tokens[index][0] == "end" or (expected is not None and peek() != expected):
            raise ValueError("Invalid run filter.")
        token = tokens[index]
        index += 1
        return token

    def expression(level=0, depth=0):
        if depth > 32:
            raise ValueError("Expression is nested too deeply (32 levels at most).")
        if level in (0, 1, 4, 5):
            operators = ({"or"}, {"and"}, {}, {}, {"+", "-"}, {"*", "/"})[level]
            left = expression(level + 1, depth)
            while peek() in operators:
                op = take()[1].lower()
                left = (op, left, expression(level + 1, depth))
            return left
        if level in (2, 6):
            op = "not" if level == 2 else "-"
            if peek() == op:
                take()
                return ("not" if level == 2 else "neg", expression(level, depth + 1))
            return expression(level + 1, depth)
        if level == 3:
            left = expression(4, depth)
            op, neg = peek(), False
            if op == "not":
                take()
                op, neg = peek(), True
                if op not in {"in", "contains", "startswith"}:
                    raise ValueError("Expected in, contains or startswith after not.")
            if op not in {
                "=",
                "!=",
                "<",
                "<=",
                ">",
                ">=",
                "in",
                "contains",
                "startswith",
                "is",
            }:
                return left
            take()
            if op == "is":
                if peek() == "not":
                    take()
                    neg = True
                take("empty")
                node = ("empty", left)
            elif op == "in" and peek() == "(":
                take()
                items = []
                while True:
                    item = expression(6, depth + 1)
                    if item[0] == "field" and len(item[1]) == 1:
                        item = ("word", item[1][0].lower())
                    if item[0] not in {"lit", "word", "neg"}:
                        raise ValueError("A list holds values, not fields.")
                    items.append(item)
                    if peek() != ",":
                        break
                    take()
                take(")")
                node = (op, left, ("list", items))
            else:
                node = (op, left, expression(4, depth))
            return ("negated", node) if neg else node
        kind, value = take()
        lower = value.lower() if isinstance(value, str) else value
        if kind == "lit":
            return ("lit", value)
        if kind == "op" and value == "(":
            node = expression(0, depth + 1)
            take(")")
            return node
        if kind == "ident" and lower in {"true", "false", "null"}:
            return ("lit", {"true": True, "false": False, "null": None}[lower])
        if kind not in {"ident", "name"}:
            raise ValueError("Invalid run filter.")
        if peek() == "(":
            if lower not in ARITY:
                raise ValueError(f"Unknown function “{value}”.")
            take()
            args = []
            if peek() != ")":
                while True:
                    args.append(expression(0, depth + 1))
                    if peek() != ",":
                        break
                    take()
            take(")")
            lo, hi = ARITY[lower]
            if not lo <= len(args) <= hi:
                raise ValueError(f"Invalid number of values for {lower}().")
            return ("call", lower, args)
        path = [value]
        while peek() == ".":
            take()
            segment_kind, segment = take()
            if segment_kind == "lit" and type(segment) is float:
                segment = str(int(segment)) if segment.is_integer() else ""
            elif segment_kind not in {"ident", "name"}:
                raise ValueError("Expected a field name after “.”.")
            path.append(segment)
        return (
            ("word", lower)
            if kind == "ident" and lower in WORDS and (len(path) == 1)
            else ("field", path)
        )

    def bind(node, value_position=False, known=()):
        op = node[0]
        if op in {"field", "word"}:
            path = node[1] if op == "field" else [node[1]]
            name = ".".join(path).lower()
            if value_position and op == "word":
                return node
            if name in fields or (
                len(path) > 1 and path[0].lower() in {"metadata", "dataset_metadata"}
            ):
                return ("field", path)
            if op == "word" or (value_position and name in known):
                return ("word", name)
            raise ValueError(f"Unknown field “{'.'.join(path)}”.")
        if op == "lit":
            return node
        if op == "call":
            return (op, node[1], [bind(n) for n in node[2]])
        if op == "list":
            if any(n[0] == "word" and n[1] not in WORDS | set(known) for n in node[1]):
                raise ValueError("Text goes in quotes.")
            return (op, [bind(n, True, known) for n in node[1]])
        left = bind(node[1])
        if len(node) == 2:
            return (op, left)
        known = (
            KINDS
            if left[0] == "field" and (".".join(left[1]).lower() == "kind")
            else ()
        )
        right = bind(node[2], op in {*OPS, "contains", "startswith", "in"}, known)
        if op in {"<", "<=", ">", ">="}:
            if left[0] == "word" or right[0] == "word":
                raise ValueError(f"“{op}” needs a number, not a word.")
            texts = {
                "label",
                "name",
                "experiment",
                "kind",
                "model",
                "status",
                "created_at",
                "created_by",
                "dataset",
                "config_key",
            }
            for a, b in ((left, right), (right, left)):
                if (
                    a[0] == "field"
                    and ".".join(a[1]).lower() in texts
                    and (b[0] == "lit" and type(b[1]) in (int, float))
                ):
                    raise ValueError(f"“{op}” needs a number; {a[1][0]} is text.")
        return (op, left, right)

    root = bind(expression())
    if tokens[index][0] != "end":
        raise ValueError("Invalid run filter.")

    def evaluate(node, row):
        op = node[0]
        if op in {"lit", "word"}:
            return Word(node[1]) if op == "word" else node[1]
        if op == "field":
            name = ".".join(node[1]).lower()
            if name in row:
                return row[name]
            value = row.get(node[1][0].lower())
            for part in node[1][1:]:
                if isinstance(value, dict):
                    value = value.get(part)
                elif isinstance(value, list) and part.isdigit():
                    value = value[int(part)] if int(part) < len(value) else None
                else:
                    return None
            return value
        if op == "call":
            return call(node[1], [evaluate(n, row) for n in node[2]])
        if op == "list":
            return [evaluate(n, row) for n in node[1]]
        a = evaluate(node[1], row)
        if op == "not":
            return not truth(a)
        if op == "empty":
            return empty(a)
        if op == "neg":
            return -number(a) if number(a) is not None else None
        if op == "negated":
            inner = node[1]
            if inner[0] != "empty" and any(
                missing(evaluate(n, row)) for n in inner[1:]
            ):
                return False
            if inner[0] == "in":
                value = evaluate(inner[1], row)
                if empty(value) and not isinstance(value, list):
                    return False
            return not a
        b = evaluate(node[2], row)
        if op in {"or", "and"}:
            return (truth(a) or truth(b)) if op == "or" else truth(a) and truth(b)
        if missing(a) or missing(b):
            return False if op not in {"+", "-", "*", "/"} else None
        if op in {"=", "!="}:
            return equal(a, b) if op == "=" else not equal(a, b)
        if op == "in":
            if empty(a) and not isinstance(a, list):
                return False
            return (
                any(equal(a, v) for v in b if not missing(v))
                if isinstance(b, list)
                else contains(b, a)
            )
        if op == "contains":
            return contains(a, b)
        if op == "startswith":
            return not isinstance(a, (dict, list)) and text(a).lower().startswith(
                str(b) if isinstance(b, Word) else text(b).lower()
            )
        if op == "+" and isinstance(a, str) and isinstance(b, str):
            return a + b
        x, y = number(a), number(b)
        if x is None or y is None:
            if op in {"<", "<=", ">", ">="} and type(a) is type(b) is str:
                return OPS[op](a, b)
            return None
        return None if op == "/" and y == 0 else OPS[op](x, y)

    return lambda row: truth(evaluate(root, row))
