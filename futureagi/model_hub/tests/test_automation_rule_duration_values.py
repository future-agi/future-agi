"""Automation rule duration values: a number of seconds the rule evaluator can
turn into a duration, refused on save otherwise."""

from datetime import timedelta

import pytest
from rest_framework import serializers

from model_hub.serializers.annotation_queues import AutomationRuleRulesField
from model_hub.utils.annotation_queue_helpers import duration_from_seconds


@pytest.mark.unit
class TestDurationFromSeconds:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            ("30", timedelta(seconds=30)),
            (1.5, timedelta(seconds=1.5)),
            (0, timedelta()),
        ],
    )
    def test_a_finite_number_of_seconds(self, seconds, expected):
        assert duration_from_seconds(seconds) == expected

    @pytest.mark.parametrize("seconds", ["inf", "-inf", "nan", float("inf")])
    def test_inf_and_nan_are_refused(self, seconds):
        with pytest.raises(ValueError):
            duration_from_seconds(seconds)

    def test_a_duration_too_long_for_a_timedelta_is_refused(self):
        with pytest.raises(OverflowError):
            duration_from_seconds("1e14")

    @pytest.mark.parametrize("seconds", [None, "abc", ""])
    def test_text_that_is_not_a_number_is_refused(self, seconds):
        with pytest.raises((ValueError, TypeError)):
            duration_from_seconds(seconds)


@pytest.mark.unit
class TestRulesFieldDurationValues:
    def _clean(self, rules):
        return AutomationRuleRulesField().to_internal_value(rules)

    @pytest.mark.parametrize("field", ["duration", "duration_seconds"])
    @pytest.mark.parametrize("value", ["1e14", "inf", "nan", "abc"])
    def test_an_unusable_duration_is_refused(self, field, value):
        with pytest.raises(serializers.ValidationError) as exc:
            self._clean([{"field": field, "op": "gt", "value": value}])
        assert "rules[0].value must be a finite number of seconds." in str(
            exc.value.detail
        )

    @pytest.mark.parametrize("value", [["1", "inf"], "1,1e14", ["5"]])
    def test_an_unusable_duration_range_is_refused(self, value):
        with pytest.raises(serializers.ValidationError):
            self._clean([{"field": "duration", "op": "between", "value": value}])

    def test_usable_durations_are_kept(self):
        rules = [
            {"field": "duration", "op": "gt", "value": "30"},
            {"field": "duration_seconds", "op": "between", "value": [1, 2.5]},
            {"field": "duration", "op": "is_null"},
        ]
        assert self._clean(rules) == rules

    def test_other_fields_keep_their_values(self):
        rules = [{"field": "total_cost", "op": "gt", "value": "1e400"}]
        assert self._clean(rules) == rules
