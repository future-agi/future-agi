"""What a formula itself proves about its numerator and denominator."""

import pytest

from tracer.services.derived_metrics.formula import compile_formula


@pytest.mark.parametrize(
    "text,n,d,proportionality",
    [
        ("mean(y)", None, 1, None),
        ("ratio(y,x)", None, None, None),
        ("ratio(5 + 0*y,x)", 5, None, None),
        ("sum(y-y)", 0, 1, None),
        ("count_if(5+0*y)", 1, 1, None),
        ("ratio(y>0,y>0)", None, None, 1),
        ("ratio(0*(y>0),y>0)", 0, None, 0),
        ("mean(0*(y/y))", None, 1, None),
        ("mean((y/y)-(y/y))", None, 1, None),
        ("mean(0*y + 1/3)", None, 1, None),
    ],
)
def test_semantic_support_facts_are_narrow(text, n, d, proportionality):
    formula = compile_formula(text, ["y", "x"])
    assert formula.numerator_constant == n
    assert formula.denominator_constant == d
    assert formula.proportionality == proportionality
