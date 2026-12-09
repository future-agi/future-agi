"""The hosted Equals and Contains templates share one error path: a bad input
raises, and FunctionEvaluator turns that into a failed evaluation. A
non-string text must therefore raise for both, whatever the case mode, rather
than Equals quietly scoring it 0.0."""

import pytest

from agentic_eval.core_evals.fi_evals.function import functions


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_non_string_text_errors_the_same_for_equals_and_contains(case_sensitive):
    outcomes = []
    for call in (
        lambda: functions.equals("abc", None, case_sensitive=case_sensitive),
        lambda: functions.contains("abc", None, case_sensitive=case_sensitive),
    ):
        try:
            call()
            outcomes.append("scored")
        except Exception:
            outcomes.append("raised")
    assert "scored" not in outcomes, outcomes
    assert outcomes[0] == outcomes[1], outcomes
