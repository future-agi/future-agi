"""Bounded editor grammar; a flat expression tree, never executable code."""

import math
import operator
import re

RUN_FIELDS = (
    "cost_usd",
    "latency_p50",
    "latency_p90",
    "tokens",
    "rows",
    "errors",
    "error_rate",
)
WORDS = {"pass", "fail", "skipped", "na", "error"}
CONSTANTS = {"null": None, "true": True, "false": False}
PRECEDENCE = {
    "or": 1,
    "and": 2,
    "=": 4,
    "!=": 4,
    "<": 4,
    "<=": 4,
    ">": 4,
    ">=": 4,
    "in": 4,
    "contains": 4,
    "startswith": 4,
    "is": 4,
    "not": 4,
    "+": 5,
    "-": 5,
    "*": 6,
    "/": 6,
}
OPS = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
NUMBER = r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
TOKEN = re.compile(
    rf"({NUMBER})|([a-zA-Z_][a-zA-Z0-9_]*)|"
    r"(`[^`]+`)|(!=|>=|<=|==|[=<>+*/(),.−≠≥≤-])"
)


def finite(value):
    try:
        return (
            float(value)
            if type(value) in (int, float) and math.isfinite(value)
            else None
        )
    except (OverflowError, ValueError):
        return None


def field_name(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _lex(text):
    tokens, i = [], 0
    while i < len(text):
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue
        if c in "\"'“‘":
            close, out = {"“": "”", "‘": "’"}.get(c, c), ""
            i += 1
            while i < len(text) and text[i] != close:
                if text[i] == "\\" and i + 1 < len(text):
                    i += 1
                out += text[i]
                i += 1
            if i == len(text):
                raise ValueError(f"Missing closing quote ({c}).")
            tokens.append(("lit", out))
            i += 1
            continue
        match = TOKEN.match(text, i)
        if not match:
            raise ValueError("Invalid formula syntax.")
        raw, group = match.group(), match.lastindex
        kind = {1: "lit", 2: "ident", 3: "name", 4: "op"}[group]
        value = float(raw) if group == 1 else raw.strip("`").lower()
        value = {"==": "=", "≠": "!=", "≥": ">=", "≤": "<="}.get(value, value)
        tokens.append((kind, value))
        i = match.end()
    return tokens + [("end", "")]


def compile_formula(text, fields):
    if not text.strip():
        raise ValueError("Write a formula.")
    if len(text.encode("utf-16-le", errors="surrogatepass")) // 2 > 2000:
        raise ValueError("Expression is too long (2,000 characters at most).")
    tokens, nodes, refs, value_positions, pos = _lex(text), [], set(), set(), 0

    def add(kind, value, *children):
        nodes.append((kind, value, children))
        return len(nodes) - 1

    def peek():
        kind, value = tokens[pos]
        return value if kind in {"op", "ident", "end"} else None

    def take(expected=None):
        nonlocal pos
        token = tokens[pos]
        if token[0] == "end" or (expected is not None and peek() != expected):
            raise ValueError("Invalid formula syntax.")
        pos += 1
        return token

    def expression(minimum=1, depth=0, literal=False):
        if depth > 32:
            raise ValueError("Expression is nested too deeply (32 levels at most).")
        kind, value = take()
        if kind == "lit":
            left = add("lit", value)
        elif kind == "ident" and value in CONSTANTS:
            left = add("lit", CONSTANTS[value])
        elif literal and kind == "op" and value == "-":
            number_kind, number = take()
            if number_kind != "lit" or type(number) is not float:
                raise ValueError("A list holds literal values.")
            left = add("lit", -number)
        elif not literal and (kind, value) in {("op", "-"), ("ident", "not")}:
            if value == "not" and minimum > 3:
                raise ValueError("Invalid formula syntax.")
            left = add(value, None, expression(7 if value == "-" else 3, depth + 1))
        elif kind == "op" and value == "(" and not literal:
            left = expression(depth=depth + 1)
            take(")")
        elif kind in {"ident", "name"}:
            if kind == "ident" and value in {*PRECEDENCE, "empty"}:
                raise ValueError("Invalid formula syntax.")
            if kind == "ident" and peek() == "(" and not literal:
                if value not in {"min", "max", "abs", "round"}:
                    raise ValueError("A run metric uses min, max, abs, round only.")
                take("(")
                args = []
                if peek() != ")":
                    args.append(expression(depth=depth + 1))
                    while peek() == ",":
                        take(",")
                        args.append(expression(depth=depth + 1))
                take(")")
                if (
                    not args
                    or (value == "abs" and len(args) != 1)
                    or (value == "round" and len(args) > 2)
                ):
                    raise ValueError(f"Invalid number of arguments to {value}().")
                left = add("call", value, *args)
            elif kind == "ident" and value in WORDS and peek() != ".":
                left = add("word", value)
            else:
                while peek() == "." and not literal:
                    take(".")
                    segment, part = take()
                    if segment not in {"ident", "name"}:
                        raise ValueError("Invalid formula syntax.")
                    value += "." + part
                if literal:
                    raise ValueError(f'Text goes in quotes: "{value}".')
                refs.add(value)
                left = add("field", value)
        else:
            raise ValueError("Invalid formula syntax.")
        if literal:
            return left
        compared = False
        while PRECEDENCE.get(peek(), 0) >= minimum:
            op = peek()
            precedence = PRECEDENCE[op]
            if precedence == 4 and compared:
                break
            take()
            negated = op == "not"
            if negated:
                op = take()[1]
                if op not in {"in", "contains", "startswith"}:
                    raise ValueError("Invalid formula syntax.")
            if op == "is":
                negated = peek() == "not"
                if negated:
                    take("not")
                take("empty")
                left = add("empty", None, left)
            elif op == "in" and peek() == "(":
                take("(")
                args = [expression(depth=depth + 1, literal=True)]
                while peek() == ",":
                    take(",")
                    args.append(expression(depth=depth + 1, literal=True))
                take(")")
                value_positions.update(args)
                left = add("in_list", None, left, *args)
            else:
                right = expression(precedence + 1, depth)
                if precedence == 4 and op != "in":
                    value_positions.add(right)
                left = add(op, None, left, right)
            if negated:
                kind, value, children = nodes[left]
                nodes[left] = ("not_" + kind, value, children)
            compared = precedence == 4
        return left

    root = expression()
    if tokens[pos][0] != "end":
        raise ValueError("Invalid formula syntax.")
    for index, (kind, value, children) in enumerate(nodes):
        if kind == "word" and index not in value_positions and value in fields:
            kind = "field"
            nodes[index] = (kind, value, children)
        if kind == "field":
            if value not in fields:
                raise ValueError(f"Unknown field “{value}”.")
            if fields[value] is None:
                raise ValueError(f"Ambiguous field “{value}”; rename the evaluators.")
        if kind in {"<", "<=", ">", ">="} and any(
            nodes[child][0] == "word" for child in children
        ):
            raise ValueError(f"“{kind}” needs a number; a verdict is a word.")
    return nodes, root, [name for name in fields if name in refs]


def _number(value):
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+", text):
            return finite(int(text, 0))
        if re.fullmatch(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
            return finite(float(text))
        return None
    return finite(value)


def _text(value):
    if type(value) is bool:
        return "true" if value else "false"
    if isinstance(value, tuple):
        return value[0]
    if type(value) is float and value.is_integer():
        return str(int(value))
    return str(value)


def _missing(value):
    return value is None or type(value) is float and not math.isfinite(value)


def _truthy(value):
    return not isinstance(value, tuple) and not _missing(value) and bool(value)


def _equal(a, b):
    if isinstance(a, tuple):
        return isinstance(b, str) and b.lower() == a[0]
    if isinstance(b, tuple):
        return _equal(b, a)
    if type(a) is bool or type(b) is bool:
        return _text(a).lower() == _text(b).lower()
    x, y = _number(a), _number(b)
    if (
        x is not None
        and y is not None
        and (type(a) in (int, float) or type(b) in (int, float))
    ):
        return x == y
    return a == b


def _apply(kind, args):
    negated, kind = kind.startswith("not_"), kind.removeprefix("not_")
    a, b = args[0], args[1] if len(args) > 1 else None
    x, y = _number(a), _number(b)
    if kind in {"min", "max"}:
        numbers = [n for v in args if (n := _number(v)) is not None]
        return (min(numbers) if kind == "min" else max(numbers)) if numbers else None
    if kind in {"abs", "round"}:
        if x is None:
            return None
        if kind == "abs":
            return abs(x)
        factor = 10 ** max(0, min(12, math.trunc(y or 0)))
        scaled = x * factor
        if not math.isfinite(scaled):
            return scaled
        floor = math.floor(scaled)
        return (floor + (scaled - floor >= 0.5)) / factor
    if kind == "empty":
        return (_missing(a) or a == "" or isinstance(a, tuple)) != negated
    if kind == "not":
        return not _truthy(a)
    if kind in {"and", "or"}:
        return all(map(_truthy, args)) if kind == "and" else any(map(_truthy, args))
    if kind == "-" and len(args) == 1:
        return -x if x is not None else None
    if kind == "+" and isinstance(a, str) and isinstance(b, str):
        return a + b
    if kind in {"+", "-", "*", "/"}:
        return (
            OPS[kind](x, y)
            if x is not None and y is not None and not (kind == "/" and y == 0)
            else None
        )
    if kind in {"in_list", "in"} and (_missing(a) or a == "" or isinstance(a, tuple)):
        return False
    if kind == "in_list":
        return any(not _missing(v) and _equal(a, v) for v in args[1:]) != negated
    if _missing(a) or _missing(b):
        return False
    if kind in {"=", "!="}:
        return _equal(a, b) if kind == "=" else not _equal(a, b)
    if kind in {"contains", "startswith", "in"}:
        if kind == "in":
            a, b = b, a
        if kind == "startswith" and isinstance(a, tuple):
            return False
        hay, needle = _text(a).lower(), _text(b).lower()
        hit = hay.startswith(needle) if kind == "startswith" else needle in hay
        return hit != negated
    if x is not None and y is not None:
        return OPS[kind](x, y)
    return OPS[kind](a, b) if isinstance(a, str) and isinstance(b, str) else False


def evaluate_formula(compiled, scope):
    nodes, root, refs = compiled
    values = []
    for kind, value, children in nodes:
        if kind in {"lit", "field", "word"}:
            raw = (
                scope.get(value)
                if kind == "field"
                else (value,)
                if kind == "word"
                else value
            )
        else:
            raw = _apply(
                value if kind == "call" else kind, [values[child] for child in children]
            )
        values.append(raw)
    return {
        "value": finite(values[root]),
        "parts": {name: scope.get(name) for name in refs},
    }
