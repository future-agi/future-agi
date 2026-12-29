"""Unit tests for scenario edit validation of max_turns and background_noise."""

from __future__ import annotations

import pytest

from simulate.services.harness_provider import _scenario_value_problem

DOCUMENTED_NOISE_BEDS = (
    "street",
    "vehicle",
    "transit",
    "airport",
    "retail",
    "office",
    "home",
    "hospital",
    "outdoors",
    "crowd",
)


@pytest.mark.parametrize("value", [2, 10, 20])
def test_max_turns_accepts_documented_bounds(value: int) -> None:
    assert _scenario_value_problem("max_turns", value) is None


@pytest.mark.parametrize("value", [0, 1, 21, 5000, -3, True, False, 5.5, "10", None])
def test_max_turns_rejects_out_of_range_and_non_integer_values(value: object) -> None:
    problem = _scenario_value_problem("max_turns", value)
    assert problem is not None
    assert "max_turns" in problem


@pytest.mark.parametrize("value", [*DOCUMENTED_NOISE_BEDS, True, False])
def test_background_noise_accepts_documented_beds_and_booleans(
    value: str | bool,
) -> None:
    assert _scenario_value_problem("background_noise", value) is None


@pytest.mark.parametrize("value", ["jet engine", "", "STREET", "quiet_room", 123, None])
def test_background_noise_rejects_undocumented_values(value: object) -> None:
    problem = _scenario_value_problem("background_noise", value)
    assert problem is not None
    assert "background_noise" in problem


def test_other_scenario_field_checks_remain_unchanged() -> None:
    assert _scenario_value_problem("keywords", ["refund", "cancel"]) is None
    assert _scenario_value_problem("keywords", "refund") is not None
    assert _scenario_value_problem("tests", "Agent confirms refund.") is None
    assert _scenario_value_problem("tests", "   ") is not None


def test_tests_is_refused_when_only_the_reviewed_source_block_is_left() -> None:
    hidden = '\n\nReviewed source expectations: {"citations": [], "starting_facts": []}'
    assert _scenario_value_problem("tests", hidden) is not None
    assert _scenario_value_problem("tests", "   " + hidden) is not None
    assert _scenario_value_problem("tests", "Agent confirms refund." + hidden) is None


@pytest.mark.parametrize(
    "tail",
    [
        "refund is issued",
        '{"citations": []}',
        '{"citations": [], "starting_facts": {}}',
        "[]",
        "null",
        '{"citations": [], "starting_facts": []',
        pytest.param("[" * 100_000, id="deeply_nested"),
    ],
)
def test_tests_keeps_ordinary_text_that_repeats_the_reviewed_source_words(
    tail: str,
) -> None:
    value = "\n\nReviewed source expectations: " + tail
    assert _scenario_value_problem("tests", value) is None
