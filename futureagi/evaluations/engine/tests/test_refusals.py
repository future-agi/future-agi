"""Open code recognises an evaluation refused unsent, however it is wrapped."""

import pytest

from evaluations.engine.refusals import (
    INPUT_TOO_LARGE_NOT_SENT,
    input_too_large_refusal,
)


class _Refusal(ValueError):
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


def test_a_cycle_of_causes_ends():
    first = RuntimeError("a")
    second = RuntimeError("b")
    first.__cause__ = second
    second.__cause__ = first
    assert input_too_large_refusal(first) is None


@pytest.mark.requires_ee
def test_the_agent_evaluators_refusal_carries_this_code():
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    refusal = InputTooLargeNotSent()
    assert input_too_large_refusal(refusal) is refusal
