"""Wording of the error raised when an eval's inputs are empty.

One empty input is named directly. "any of" is kept for two or more.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from model_hub.utils.eval_input_validation import (
    MissingEvalInputError,
    validate_eval_inputs,
)

SINGLE_OUTPUT = "No input received for 'output'. Please check your input."
SINGLE_CONTEXT = "No input received for 'context'. Please check your input."
CONTEXT_AND_OUTPUT = (
    "No input received for any of 'context', 'output'. Please check your inputs."
)


def _refusal(required_keys, values, *, custom_eval, mapped_keys=None):
    template = SimpleNamespace(
        config={"required_keys": required_keys, "custom_eval": custom_eval}
    )
    with pytest.raises(MissingEvalInputError) as raised:
        validate_eval_inputs(template, values, mapped_keys=mapped_keys)
    return raised.value


@pytest.mark.parametrize(
    ("values", "mapped_keys"),
    [
        pytest.param({"output": "an answer"}, [], id="nothing-mapped"),
        pytest.param({"output": "an answer"}, ["other"], id="only-undeclared-mapped"),
        pytest.param({"output": ""}, None, id="empty"),
        pytest.param({"output": "  "}, ["output"], id="mapped-and-blank"),
        pytest.param({}, ["output"], id="mapped-and-absent"),
    ],
)
def test_custom_eval_names_a_single_empty_input_directly(values, mapped_keys):
    error = _refusal(["output"], values, custom_eval=True, mapped_keys=mapped_keys)

    assert str(error) == SINGLE_OUTPUT
    assert str(error).startswith("No input received")
    assert error.fields == ("output",)


@pytest.mark.parametrize(
    ("values", "mapped_keys"),
    [
        pytest.param({"output": "an answer"}, [], id="nothing-mapped"),
        pytest.param({"output": "", "context": None}, None, id="all-empty"),
        pytest.param({}, ["output", "context"], id="all-mapped-and-absent"),
    ],
)
def test_custom_eval_lists_several_empty_inputs(values, mapped_keys):
    error = _refusal(
        ["output", "context"], values, custom_eval=True, mapped_keys=mapped_keys
    )

    assert str(error) == CONTEXT_AND_OUTPUT
    assert str(error).startswith("No input received")
    assert error.fields == ("context", "output")


def test_custom_eval_counts_only_the_mapped_inputs():
    """Two inputs are declared, but only the mapped one is reported."""
    error = _refusal(
        ["output", "context"],
        {"output": ""},
        custom_eval=True,
        mapped_keys=["output"],
    )

    assert str(error) == SINGLE_OUTPUT
    assert error.fields == ("output",)


@pytest.mark.parametrize(
    ("required_keys", "values", "message", "fields"),
    [
        pytest.param(
            ["output"], {"output": ""}, SINGLE_OUTPUT, ("output",), id="one-empty"
        ),
        pytest.param(
            ["output", "context"],
            {"output": "", "context": ""},
            SINGLE_CONTEXT,
            ("context",),
            id="several-empty-names-the-first",
        ),
    ],
)
def test_system_eval_names_the_first_empty_input(
    required_keys, values, message, fields
):
    error = _refusal(required_keys, values, custom_eval=False)

    assert str(error) == message
    assert error.fields == fields
