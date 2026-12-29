"""Bounded expression parser/interpreter. Never executes user code."""

import ast
import json
import math
import operator
import re

from model_hub.services.results_catalog import ResultsReadError

TOKEN = re.compile(
    r"""\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|"(?:\\.|[^"\\])*"|"""
    r"'(?:\\.|[^'\\])*'|[A-Za-z_][A-Za-z_0-9]*|!=|<=|>=|[().,+*/=<>-])"
)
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
FUNCTIONS = {
    "len": (1, 1),
    "lower": (1, 1),
    "upper": (1, 1),
    "abs": (1, 1),
    "round": (1, 2),
    "min": (1, 32),
    "max": (1, 32),
    "coalesce": (1, 32),
}


def text(value):
    return (
        value
        if isinstance(value, str)
        else json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    )


def contains_value(haystack, needle):
    needle = text(needle).lower()
    if isinstance(haystack, list):
        return any(v is not None and text(v).lower() == needle for v in haystack)
    return needle in text(haystack).lower()


BINARY = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
    "=": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "in": lambda a, b: a in b,
    "contains": contains_value,
    "startswith": lambda a, b: (
        not isinstance(a, (list, dict)) and text(a).lower().startswith(text(b).lower())
    ),
}


def invalid(message="Invalid expression."):
    raise ResultsReadError(message, 400)


class EvaluationLimit(ValueError):
    def __init__(self):
        super().__init__("The expression exceeds its evaluation limits.")


class EvaluationBudget:
    """Shared by a cell and every dependency, including row-scoped columns."""

    def __init__(self, remaining=4096):
        self.remaining = remaining
        self.depth = 0

    def spend(self, amount=1):
        self.remaining -= amount
        if self.remaining < 0:
            raise EvaluationLimit()

    def check(self, value, depth=0):
        self.spend()
        if depth > 8:
            raise EvaluationLimit()
        if type(value) is int and value.bit_length() > 256:
            raise EvaluationLimit()
        if type(value) is float and (not math.isfinite(value) or abs(value) > 1e100):
            raise EvaluationLimit()
        if isinstance(value, str):
            if len(value) > 8192:
                raise EvaluationLimit()
            self.spend(len(value) // 32)
        if isinstance(value, (list, dict)):
            if len(value) > 256:
                raise EvaluationLimit()
            for child in value:
                self.check(child, depth + 1)
                if isinstance(value, dict):
                    self.check(value[child], depth + 1)
        return value


def parse(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 2048:
        invalid("Type an expression of at most 2048 characters.")
    tokens, position = [], 0
    while position < len(text.rstrip()):
        match = TOKEN.match(text, position)
        if not match:
            invalid()
        tokens.append(match[1])
        position = match.end()
    if len(tokens) > 256:
        invalid("The expression is too long.")
    tokens.append("")
    index = 0

    def take(expected=None):
        nonlocal index
        token = tokens[index]
        if not token or (expected is not None and token != expected):
            invalid()
        index += 1
        return token

    def expression(minimum=0, depth=0):
        if depth > 24:
            invalid("The expression is too deeply nested.")
        token = take()
        if token in ("-", "not"):
            left = (token, expression(6 if token == "-" else 3, depth + 1))
        elif token == "(":
            left = expression(0, depth + 1)
            take(")")
        elif token[0] in "\"'" or token[0].isdigit():
            try:
                value = ast.literal_eval(token)
            except (ValueError, SyntaxError):
                invalid()
            try:
                EvaluationBudget().check(value)
            except EvaluationLimit as exc:
                invalid(str(exc))
            left = ("literal", value)
        elif token in ("true", "false", "null", "pass", "fail", "error", "na"):
            left = (
                "literal",
                {"true": True, "false": False, "null": None}.get(token, token),
            )
        elif re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", token):
            if tokens[index] == "(":
                if token not in FUNCTIONS:
                    invalid(f"Unknown function “{token}”.")
                take("(")
                args = []
                if tokens[index] != ")":
                    args.append(expression(0, depth + 1))
                    while tokens[index] == ",":
                        take(",")
                        args.append(expression(0, depth + 1))
                take(")")
                low, high = FUNCTIONS[token]
                if not low <= len(args) <= high:
                    invalid(f"Invalid argument count for {token}().")
                left = ("call", token, args)
            else:
                parts = [token]
                while tokens[index] == ".":
                    take(".")
                    part = take()
                    if not re.fullmatch(r"[A-Za-z_0-9]+", part):
                        invalid()
                    parts.append(part)
                left = ("field", parts)
        else:
            invalid()
        while tokens[index] in PRECEDENCE and PRECEDENCE[tokens[index]] >= minimum:
            op = take()
            if op == "is":
                negate = tokens[index] == "not"
                if negate:
                    take("not")
                take("empty")
                left = ("not", ("empty", left)) if negate else ("empty", left)
            elif op == "in" and tokens[index] == "(":
                take("(")
                args = [expression(4, depth + 1)]
                while tokens[index] == ",":
                    take(",")
                    args.append(expression(4, depth + 1))
                take(")")
                left = ("in", left, ("list", args))
            else:
                left = (op, left, expression(PRECEDENCE[op] + 1, depth + 1))
        return left

    tree = expression()
    if tokens[index]:
        invalid()
    return tree


def fields(tree):
    if tree[0] == "field":
        yield tree[1]
    elif tree[0] == "call":
        for child in tree[2]:
            yield from fields(child)
    elif tree[0] == "list":
        for child in tree[1]:
            yield from fields(child)
    elif tree[0] != "literal":
        for child in tree[1:]:
            yield from fields(child)


def evaluate(tree, read, budget=None):
    budget = budget or EvaluationBudget()
    budget.spend()
    if budget.depth >= 64:
        raise EvaluationLimit()
    budget.depth += 1
    try:
        return budget.check(_evaluate(tree, read, budget))
    finally:
        budget.depth -= 1


def _evaluate(tree, read, budget):
    kind = tree[0]
    if kind == "literal":
        return tree[1]
    if kind == "field":
        return read(tree[1])
    if kind == "list":
        return [evaluate(child, read, budget) for child in tree[1]]
    if kind == "call":
        args = [evaluate(child, read, budget) for child in tree[2]]
        name = tree[1]
        if name == "coalesce":
            return next((v for v in args if v is not None), None)
        if any(v is None for v in args):
            return None
        if name in ("lower", "upper"):
            return getattr(args[0], name)()
        if name in ("abs", "round", "min", "max") and any(
            type(v) not in (int, float) for v in args
        ):
            return None
        functions = {
            "len": len,
            "abs": abs,
            "round": round,
            "min": lambda *v: min(v),
            "max": lambda *v: max(v),
        }
        if (
            name == "round"
            and len(args) == 2
            and (type(args[1]) is not int or abs(args[1]) > 100)
        ):
            raise EvaluationLimit()
        value = functions[name](*args)
    else:
        left = evaluate(tree[1], read, budget)
        if kind == "empty":
            return left is None or left == "" or left == []
        if kind == "not":
            return not bool(left)
        if len(tree) == 2:
            return -left if type(left) in (int, float) else None
        if kind == "and":
            return bool(left) and bool(evaluate(tree[2], read, budget))
        if kind == "or":
            return bool(left) or bool(evaluate(tree[2], read, budget))
        right = evaluate(tree[2], read, budget)
        if left is None or right is None:
            return None
        if kind in ("+", "-", "*", "/") and (
            type(left) not in (int, float) or type(right) not in (int, float)
        ):
            return None
        # Reject an oversized product before arbitrary-precision multiplication.
        if kind == "*" and type(left) is int and type(right) is int:
            if left.bit_length() + right.bit_length() > 256:
                raise EvaluationLimit()
        value = BINARY[kind](left, right)
    return value
