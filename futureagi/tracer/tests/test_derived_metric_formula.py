from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.derived_metrics.formula import FormulaError, compile_formula


@pytest.mark.parametrize(
    "formula",
    [
        "__import__('os').system('id')",
        "mean(x.__class__)",
        "mean(x[0])",
        "mean([x for x in y])",
        "mean(open('/etc/passwd'))",
        "mean(x ** 100000)",
        "ratio(x)",
        "mean(x, x)",
        "mean(x, key=1)",
        "mean(1e999)",
        "mean(1)",
        "mean(unknown)",
        "sum(sum(x))",
        "mean(x); DROP TABLE spans",
        "mean('value')",
        "mean(lambda: x)",
    ],
)
def test_rejects_unsafe_or_unbounded_expressions(formula):
    with pytest.raises(FormulaError):
        compile_formula(formula, ["x"])


def test_formula_is_parameterized_and_null_aware():
    result = compile_formula(
        "ratio(resolved == 1 and escalated == 0, resolved >= 0)",
        ["resolved", "escalated"],
    )
    assert result.kind == "ratio"
    assert result.required == ("escalated", "resolved")
    assert "%(constant_0)s" in result.numerator
    assert result.parameters == {
        "constant_0": 1.0,
        "constant_1": 0.0,
        "constant_2": 0.0,
    }
    assert "isNotNull(v_resolved)" in result.complete_sql
    assert "isFinite(v_escalated)" in result.complete_sql


@pytest.mark.parametrize(
    "text,eligible",
    [
        ("mean(x)", False),
        ("mean(x / 100)", False),
        ("ratio(x, y)", False),
        ("ratio(x, 1)", False),
        ("mean(x == 1)", True),
        ("mean(not x)", True),
        ("mean(x and y)", True),
        ("mean(x or y)", True),
        ("mean(1 - (x > 0))", True),
        ("mean(+(x > 0))", True),
        ("mean(-(x > 0))", False),
        ("mean((x > 0) + (y > 0))", False),
        ("mean((x > 0) * (y > 0))", True),
        ("mean(x * (y > 0))", False),
        ("ratio(x > 0, 1.0)", True),
        ("ratio(x > 0, True)", True),
        ("ratio(x > 0, x > 0)", True),
        ("ratio(x > 0 and y > 0, x > 0)", True),
        ("ratio((x > 0) * (y > 0), x > 0)", True),
        ("ratio(x > 0, y > 0)", False),
        ("ratio(x > 0 or y > 0, x > 0)", False),
        ("ratio(x and y, x)", False),
        # Numeric multiplication may underflow even when both operands are true.
        ("ratio(x and y, x * y and True)", False),
        ("ratio(x > 0, 0)", False),
        ("ratio(x > 0, 2)", False),
        ("sum(x > 0)", False),
        ("count_if(x > 0)", False),
    ],
)
def test_rate_eligibility_requires_formula_proof(text, eligible):
    # Numeric input bindings have no population bound, regardless of their sample.
    # This proof is re-derived from immutable definition text, never a live input.
    assert compile_formula(text, ["x", "y"]).rate_eligible is eligible


def test_row_division_uses_nullif_not_infinity():
    assert "nullIf(v_y, 0)" in compile_formula("mean(x / y)", ["x", "y"]).numerator


@pytest.mark.parametrize(
    "aliases", [["x", "x"], ["x); DROP TABLE spans"], ["mean"], ["A"], []]
)
def test_rejects_invalid_aliases(aliases):
    with pytest.raises(FormulaError):
        compile_formula("mean(x)", aliases)


def test_complexity_limit():
    with pytest.raises(FormulaError):
        compile_formula("mean(" + "+".join(["x"] * 129) + ")", ["x"])


def definition(**changes):
    values = {
        "formula": "ratio(resolved == 1 and escalated == 0, resolved >= 0)",
        "selection_unit": "session",
        "weighting": "inverse_probability",
        "cohort_key": "region",
        "inputs": [
            {
                "alias": alias,
                "source": "eval",
                "config_id": str(uuid4()),
                "config_hash": "a" * 64,
                "reducer": "latest",
            }
            for alias in ["resolved", "escalated"]
        ],
    }
    return SimpleNamespace(**{**values, **changes})








