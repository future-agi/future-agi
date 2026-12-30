"""Which reductions and conditions each type of a metric input allows."""

import pytest

from tracer.services.derived_metrics.formula import FormulaError
from tracer.services.derived_metrics.typed_fields import (
    REDUCERS,
    compile_conditions,
    validate_descriptor,
    value_column,
)


def descriptor(kind="number", reducer="latest", **kwargs):
    return {
        "alias": "value",
        "source": "span",
        "value_type": kind,
        "field": {
            "number": "attribute_number",
            "boolean": "attribute_bool",
            "text": "attribute_text",
        }[kind],
        "attribute_key": "value",
        "reducer": reducer,
        **kwargs,
    }


@pytest.mark.parametrize("kind,reducers", list(REDUCERS.items()))
def test_capability_matrix_has_only_validated_pairs(kind, reducers):
    for reducer in reducers:
        validate_descriptor(descriptor(kind, reducer))
    for reducer in {"median", "min", "sum", "any", "all"} - reducers:
        with pytest.raises(FormulaError):
            validate_descriptor(descriptor(kind, reducer))
    assert (
        value_column(kind)
        == {"number": "value_number", "boolean": "value_bool", "text": "value_text"}[
            kind
        ]
    )


def test_conditions_compare_whole_values_and_need_every_input():
    inputs = [
        descriptor("text", alias="locale"),
        descriptor("boolean", alias="resolved", source="eval"),
    ]
    compiled = compile_conditions(
        [
            {"alias": "locale", "value": "fr' OR 1=1"},
            {"alias": "resolved", "value": True},
        ],
        inputs,
    )
    assert compiled.evaluate({"locale": "fr' OR 1=1", "resolved": True}) == 1.0
    assert compiled.evaluate({"locale": "fr", "resolved": True}) == 0.0
    assert compiled.evaluate({"locale": "en", "resolved": None}) is None


@pytest.mark.parametrize(
    "condition",
    [
        {"alias": "value", "operator": "lt", "value": "fr"},
        {"alias": "missing", "value": "fr"},
        {"alias": "value", "value": 0},
        {"alias": "value", "value": "fr", "condition_stage": "observation"},
    ],
)
def test_unsupported_typed_conditions_fail_closed(condition):
    with pytest.raises(FormulaError):
        compile_conditions([condition], [descriptor("text")])


def test_cross_source_observation_predicates_are_rejected():
    with pytest.raises(FormulaError, match="Cross-source"):
        validate_descriptor(
            descriptor(
                "text",
                "any",
                condition_stage="observation",
                condition={"right_alias": "other"},
            )
        )
    with pytest.raises(FormulaError):
        compile_conditions(
            [{"alias": "value", "right_alias": "other"}],
            [descriptor("text"), descriptor("number", alias="other")],
        )
