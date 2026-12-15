"""Open code recognises an evaluation refused unsent, however it is wrapped."""

import pytest

from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)

# Stands in for the enterprise class, which open-code tests cannot import: only
# a class of that module and name is the refusal.
_Refusal = type(
    "InputTooLargeNotSent",
    (ValueError,),
    {
        "__module__": "ee.evals.llm.agent_evaluator.evaluator",
        "code": INPUT_TOO_LARGE_NOT_SENT,
    },
)


class _Coded(ValueError):
    """Carries the code but is not the refusal: its text is not fixed."""

    code = INPUT_TOO_LARGE_NOT_SENT


class _Wrapper(Exception):
    """Like the SDK's StandaloneEvaluationError: the cause is its first arg."""


def test_the_refusal_itself_is_recognised():
    refusal = _Refusal("too large")
    assert input_too_large_refusal(refusal) is refusal


def test_a_refusal_passed_as_the_first_argument_is_recognised():
    refusal = _Refusal("too large")
    assert input_too_large_refusal(_Wrapper(refusal)) is refusal


def test_a_refusal_raised_from_is_recognised():
    refusal = _Refusal("too large")
    try:
        try:
            raise refusal
        except _Refusal as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert input_too_large_refusal(outer) is refusal


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(None, id="none"),
        pytest.param(ValueError("input_too_large"), id="plain-error"),
        pytest.param(
            type("Other", (ValueError,), {"code": "input_too_large"})("x"),
            id="other-code",
        ),
    ],
)
def test_anything_else_is_not_the_refusal(error):
    assert input_too_large_refusal(error) is None


def test_an_error_that_only_carries_the_code_is_not_the_refusal():
    coded = _Coded("provider text")
    try:
        try:
            raise coded
        except _Coded as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert input_too_large_refusal(coded) is None
        assert input_too_large_refusal(_Wrapper(coded)) is None
        assert input_too_large_refusal(outer) is None


def test_a_cycle_of_causes_ends():
    first = RuntimeError("a")
    second = RuntimeError("b")
    first.__cause__ = second
    second.__cause__ = first
    assert input_too_large_refusal(first) is None


def test_an_unrelated_error_raised_while_handling_a_refusal_is_not_classified_as_refusal():
    refusal = _Refusal("too large")
    try:
        try:
            raise refusal
        except _Refusal:
            # Implicit __context__ (no `from`): an unrelated failure during cleanup
            # must not be misclassified as the refusal itself.
            raise RuntimeError("cleanup database timeout")  # noqa: B904
    except RuntimeError as unrelated:
        assert unrelated.__context__ is refusal
        assert unrelated.__cause__ is None
        assert input_too_large_refusal(unrelated) is None


@pytest.mark.requires_ee
def test_the_agent_evaluators_refusal_carries_this_code():
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    refusal = InputTooLargeNotSent()
    assert input_too_large_refusal(refusal) is refusal
