"""A bounded expression language, compiled once and evaluated per unit.

The text is parsed, checked against a small whitelist and turned into closures
over the unit's reduced inputs; it never reaches ``eval``. ``numerator`` and
``denominator`` are the same expressions as SQL text, for display and for a
statement that needs them.

Aggregates operate on complete cases at the definition's selection unit. Probability
weights apply once per unit, after each input has independently been reduced.
"""

from __future__ import annotations

import ast
import math
import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction

ALIAS = re.compile(r"[a-z][a-z0-9_]{0,39}\Z")
AGGREGATES = {"ratio": 2, "mean": 1, "sum": 1, "count_if": 1}
BINARY = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}
COMPARE = {
    ast.Eq: "=",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
}


# A term's value over the inputs; ``None`` is SQL's NULL.
_Term = Callable[[Mapping[str, float | None]], float | None]


class FormulaError(ValueError):
    """A formula cannot be compiled safely or has an unsupported shape."""


_ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
_COMPARISONS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}


def _term(node: ast.AST) -> _Term:
    """Closure of a node ``compile_formula`` has already accepted.

    NULL follows SQL: arithmetic and comparisons with it are NULL, while AND
    and OR are decided by the other operand where they can be.
    """
    if isinstance(node, ast.Name):
        name = node.id
        return lambda inputs: inputs[name]
    if isinstance(node, ast.Constant):
        value = float(node.value)  # type: ignore[arg-type]
        return lambda inputs: value
    if isinstance(node, ast.BinOp | ast.Compare):
        compare = isinstance(node, ast.Compare)
        left = _term(node.left)
        right = _term(node.comparators[0] if compare else node.right)
        kind = type(node.ops[0] if compare else node.op)
        if kind is ast.Div:

            def divide(inputs):
                a, b = left(inputs), right(inputs)
                return None if a is None or b is None or b == 0 else a / b

            return divide
        apply = _COMPARISONS[kind] if compare else _ARITHMETIC[kind]

        def binary(inputs):
            a, b = left(inputs), right(inputs)
            return None if a is None or b is None else float(apply(a, b))

        return binary
    if isinstance(node, ast.BoolOp):
        operands = [_term(value) for value in node.values]
        # The value that decides the whole expression whatever else is NULL.
        decisive = 0.0 if isinstance(node.op, ast.And) else 1.0

        def logical(inputs):
            unknown = False
            for operand in operands:
                value = operand(inputs)
                if value is None:
                    unknown = True
                elif float(value != 0) == decisive:
                    return decisive
            return None if unknown else 1.0 - decisive

        return logical
    assert isinstance(node, ast.UnaryOp)
    operand, unary = _term(node.operand), type(node.op)

    def single(inputs):
        value = operand(inputs)
        if value is None:
            return None
        if unary is ast.Not:
            return float(value == 0)
        return -value if unary is ast.USub else value

    return single


def _indicator_term(term: _Term) -> _Term:
    def indicator(inputs):
        value = term(inputs)
        return None if value is None else float(value != 0)

    return indicator


@dataclass(frozen=True)
class Formula:
    kind: str
    numerator: str
    denominator: str
    required: tuple[str, ...]
    parameters: dict[str, float]
    # Proven from the immutable formula, never inferred from observed input values.
    rate_eligible: bool = False
    numerator_constant: float | None = None
    denominator_constant: float | None = None
    proportionality: float | None = None
    # (numerator, denominator) closures over complete inputs.
    terms: tuple[_Term, _Term] | None = field(default=None, compare=False, repr=False)

    @property
    def complete_sql(self) -> str:
        return " AND ".join(
            f"isNotNull(v_{name}) AND isFinite(v_{name})" for name in self.required
        )

    def missing(self, inputs: Mapping[str, float | None]) -> bool:
        """Whether a required input has no value (a non-finite one is a value)."""
        return any(inputs.get(name) is None for name in self.required)

    def parts(
        self, inputs: Mapping[str, float | None]
    ) -> tuple[float | None, float | None, bool]:
        """``(n, d, complete)`` of one unit.

        A unit is complete when every required input and both terms are finite.
        A term is ``None`` where the expression has no value, for example after
        a division by zero.
        """
        for name in self.required:
            value = inputs.get(name)
            if value is None or not math.isfinite(value):
                return None, None, False
        assert self.terms is not None  # compile_formula always sets it
        n, d = (term(inputs) for term in self.terms)
        complete = (
            n is not None and math.isfinite(n) and d is not None and math.isfinite(d)
        )
        return n, d, complete


def _indicator(node: ast.AST) -> bool:
    """Prove a validated expression is 0/1 on every complete unit.

    Bindings are arbitrary numeric evaluations/attributes, even when all observed
    values are zero or one. Only formula operations can establish a population
    bound. Unsupported identities conservatively use generic numeric inference.
    """
    if isinstance(node, ast.Constant):
        return node.value in (0, 1)
    if isinstance(node, ast.Compare | ast.BoolOp):
        # SQL AND/OR produce booleans (not Python's operand-valued result).
        return True
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, ast.Not) or (
            isinstance(node.op, ast.UAdd) and _indicator(node.operand)
        )
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Mult):
            return _indicator(node.left) and _indicator(node.right)
        if isinstance(node.op, ast.Sub):
            return (
                isinstance(node.left, ast.Constant)
                and node.left.value == 1
                and _indicator(node.right)
            )
    return False


def _indicator_factors(node: ast.AST) -> set[str]:
    """Conjuncts of a proven indicator, for a conservative subset proof."""
    if isinstance(node, ast.Constant) and node.value == 1:
        return set()
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
        return _indicator_factors(node.operand)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        return set().union(*(_indicator_factors(value) for value in node.values))
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Mult)
        and _indicator(node)
    ):
        return _indicator_factors(node.left) | _indicator_factors(node.right)
    return {ast.dump(node)}


def _constant(node: ast.AST) -> float | None:
    """Tiny proof whitelist on the validated AST, never on observed values.

    No division cancellation or general algebraic simplification: those can erase
    NULLs, overflow or rounding. Constant arithmetic is accepted only when its
    exact binary-rational result is finite and exactly representable as Float64.
    Names are finite on complete units; predicates, when defined, are Boolean.
    """
    if isinstance(node, ast.Constant):
        # The validated formula AST only holds int/float/bool constants.
        return float(node.value)  # type: ignore[arg-type]
    if isinstance(node, ast.UnaryOp):
        value = _constant(node.operand)
        if value is not None:
            if isinstance(node.op, ast.Not):
                return float(not value)
            return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        left, right = _constant(node.left), _constant(node.right)
        if (
            isinstance(node.op, ast.Sub)
            and isinstance(node.left, ast.Name | ast.Compare)
            and ast.dump(node.left) == ast.dump(node.right)
        ):
            return 0.0
        if isinstance(node.op, ast.Mult) and (
            (left == 0 and isinstance(node.right, ast.Name | ast.Compare))
            or (right == 0 and isinstance(node.left, ast.Name | ast.Compare))
        ):
            return 0.0
        if left is not None and right is not None:
            a, b = Fraction(left), Fraction(right)
            if isinstance(node.op, ast.Add):
                exact = a + b
            elif isinstance(node.op, ast.Sub):
                exact = a - b
            elif isinstance(node.op, ast.Mult):
                exact = a * b
            elif isinstance(node.op, ast.Div) and b:
                exact = a / b
            else:
                return None
            try:
                value = float(exact)
            except OverflowError:
                return None
            if math.isfinite(value) and Fraction(value) == exact:
                return value
    return None


def compile_formula(text: str, aliases: list[str]) -> Formula:
    """Compile only named inputs, finite constants, arithmetic and predicates."""
    if len(text) > 2048 or not text.strip():
        raise FormulaError("Formula must contain 1–2048 characters.")
    if not aliases or len(aliases) > 16 or len(set(aliases)) != len(aliases):
        raise FormulaError("Use 1–16 uniquely named inputs.")
    if any(not ALIAS.fullmatch(name) or name in AGGREGATES for name in aliases):
        raise FormulaError(
            "Input aliases must start with a lowercase letter and contain only letters, digits or underscores."
        )
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise FormulaError("Formula syntax is invalid.") from exc
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise FormulaError("Formula exceeds the 128-node complexity limit.")
    call = tree.body
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        raise FormulaError("Start with ratio, mean, sum or count_if.")
    kind = call.func.id
    if kind not in AGGREGATES or len(call.args) != AGGREGATES[kind] or call.keywords:
        raise FormulaError(
            "Use ratio(numerator, denominator), mean(value), sum(value) or count_if(condition)."
        )
    required: set[str] = set()
    parameters: dict[str, float] = {}

    def expression(node: ast.AST, depth: int = 0) -> str:
        if depth > 16:
            raise FormulaError("Formula is too deeply nested.")
        if isinstance(node, ast.Name) and node.id in aliases:
            required.add(node.id)
            return f"v_{node.id}"
        if isinstance(node, ast.Constant) and type(node.value) in (int, float, bool):
            try:
                # The type() check above admits only int/float/bool values.
                value = float(node.value)  # type: ignore[arg-type]
            except OverflowError as exc:
                raise FormulaError("Constants must be finite numbers.") from exc
            if not math.isfinite(value) or abs(value) > 1e15:
                raise FormulaError(
                    "Constants must be finite numbers no larger than 1e15."
                )
            name = f"constant_{len(parameters)}"
            parameters[name] = value
            return f"%({name})s"
        if isinstance(node, ast.BinOp) and type(node.op) in BINARY:
            left, right = (
                expression(node.left, depth + 1),
                expression(node.right, depth + 1),
            )
            if isinstance(node.op, ast.Div):
                right = f"nullIf({right}, 0)"
            return f"({left} {BINARY[type(node.op)]} {right})"
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and type(node.ops[0]) in COMPARE
        ):
            return f"({expression(node.left, depth + 1)} {COMPARE[type(node.ops[0])]} {expression(node.comparators[0], depth + 1)})"
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And | ast.Or):
            joiner = " AND " if isinstance(node.op, ast.And) else " OR "
            return (
                "("
                + joiner.join(expression(value, depth + 1) for value in node.values)
                + ")"
            )
        if isinstance(node, ast.UnaryOp) and isinstance(
            node.op, ast.Not | ast.USub | ast.UAdd
        ):
            sign = {ast.Not: "NOT ", ast.USub: "-", ast.UAdd: "+"}[type(node.op)]
            return f"({sign}{expression(node.operand, depth + 1)})"
        raise FormulaError(
            "Only input aliases, numbers, + - * /, comparisons and and/or/not are allowed."
        )

    numerator = expression(call.args[0])
    denominator = expression(call.args[1]) if kind == "ratio" else "1.0"
    if kind == "count_if":
        numerator = f"toFloat64(({numerator}) != 0)"
    if not required:
        raise FormulaError("Reference at least one input.")
    # Ratios require more than two bounded operands: the numerator must be a
    # subset of the denominator on EVERY possible unit, not just this sample.
    rate_eligible = kind in {"mean", "ratio"} and _indicator(call.args[0])
    if kind == "ratio":
        rate_eligible = (
            rate_eligible
            and _indicator(call.args[1])
            and _indicator_factors(call.args[1]) <= _indicator_factors(call.args[0])
        )
    numerator_constant = _constant(call.args[0])
    denominator_constant = _constant(call.args[1]) if kind == "ratio" else 1.0
    if kind == "count_if" and numerator_constant is not None:
        numerator_constant = float(bool(numerator_constant))
    proportionality = None
    if kind in {"mean", "ratio"}:
        if kind == "ratio" and ast.dump(call.args[0]) == ast.dump(call.args[1]):
            proportionality = 1.0
        elif numerator_constant == 0:
            proportionality = 0.0
        elif (
            numerator_constant is not None
            and denominator_constant is not None
            and denominator_constant != 0
        ):
            value = numerator_constant / denominator_constant
            if math.isfinite(value):
                proportionality = value
    top = _term(call.args[0])
    terms = (
        _indicator_term(top) if kind == "count_if" else top,
        _term(call.args[1]) if kind == "ratio" else _term(ast.Constant(1.0)),
    )
    return Formula(
        kind,
        numerator,
        denominator,
        tuple(sorted(required)),
        parameters,
        rate_eligible,
        numerator_constant,
        denominator_constant,
        proportionality,
        terms,
    )
