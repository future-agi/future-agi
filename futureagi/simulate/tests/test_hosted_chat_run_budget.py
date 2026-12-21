"""The hosted chat child's outer run deadline grows with its number of cases."""

import pytest

from simulate.services.hosted_runner import (
    _CHAT_CASE_SECONDS,
    _CHAT_MIN_RUN_SECONDS,
    _chat_run_seconds,
)
from simulate.temporal.constants import (
    HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS,
    HOSTED_RUNNER_PARENT_SLACK_SECONDS,
)

CEILING = HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS - HOSTED_RUNNER_PARENT_SLACK_SECONDS


@pytest.mark.parametrize("cases", [0, 1])
def test_a_small_run_keeps_the_kit_minimum(cases):
    assert _chat_run_seconds(cases) == int(_CHAT_MIN_RUN_SECONDS)


@pytest.mark.parametrize("cases", [2, 5, 10])
def test_the_deadline_grows_with_each_case(cases):
    assert _chat_run_seconds(cases) == int(cases * _CHAT_CASE_SECONDS)
    assert _chat_run_seconds(cases + 1) > _chat_run_seconds(cases)


def test_a_large_run_stops_at_the_parent_budget_less_its_slack():
    assert _chat_run_seconds(10_000) == CEILING
    assert CEILING < HOSTED_RUNNER_CHAT_TIMEOUT_SECONDS


def test_ten_cases_get_more_than_the_old_five_minutes():
    assert _chat_run_seconds(10) > 300
