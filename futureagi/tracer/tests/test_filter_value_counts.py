"""The value list's per-value counts (tracer.services.clickhouse
.filter_value_counts): one bounded statement counts the sessions that
carried each listed value of a System field this week; anything that can't
be counted leaves the values as they were."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.core.cache import cache

from tracer.serializers.dashboard import DashboardFilterValueOptionSerializer
from tracer.services.clickhouse import filter_value_counts as counts
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
PROJECT_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


class Analytics:
    def __init__(self, rows=(), fail=False, raises=None):
        self.rows = list(rows)
        self.fail = fail
        self.raises = raises
        self.calls = []

    def execute_ch_query(self, query, params, **kwargs):
        self.calls.append((query, params, kwargs))
        if self.raises is not None:
            raise self.raises
        if self.fail:
            raise TimeoutError("too slow")
        return SimpleNamespace(data=self.rows)


def _cap_hit() -> ReadDeadlineExceeded:
    err = ReadDeadlineExceeded("count cap exceeded")
    err.__cause__ = ServerException("timeout", code=ErrorCodes.TIMEOUT_EXCEEDED)
    return err


def _count(analytics, metric_name="model", values=("gpt-5.1", "claude"), **kwargs):
    return counts.count_system_filter_values(
        analytics,
        project_ids=[PROJECT_ID],
        metric_name=metric_name,
        values=values,
        now=NOW,
        **kwargs,
    )


def test_counts_the_sessions_of_each_listed_value_over_the_week():
    analytics = Analytics([{"val": "gpt-5.1", "n": 1204}, {"val": "claude", "n": 7}])

    assert _count(analytics) == {"gpt-5.1": 1204, "claude": 7}

    ((query, params, kwargs),) = analytics.calls
    assert params["values"] == ("gpt-5.1", "claude")
    assert params["project_ids"] == (PROJECT_ID,)
    assert params["window_end"] - params["window_start"] == timedelta(days=7)
    # Sessions, with a trace that has none counted as one.
    assert "uniqExact(unit_key)" in query
    assert "trace_session_id" in query
    assert kwargs["settings"]["max_result_rows"] == 3


def test_a_trace_name_counts_root_spans_only_as_its_values_are_read():
    analytics = Analytics()
    _count(analytics, metric_name="trace_name")
    _count(analytics, metric_name="span_name")
    trace_query, span_query = (call[0] for call in analytics.calls)
    assert "latest_parent_span_id IS NULL" in trace_query
    assert "latest_parent_span_id IS NULL" not in span_query


@pytest.mark.parametrize("metric_name", ["trace_id", "session", "user", "tag"])
def test_ids_users_and_tags_are_not_counted(metric_name):
    analytics = Analytics([{"val": "x", "n": 1}])
    assert _count(analytics, metric_name=metric_name, values=["x"]) == {}
    assert analytics.calls == []


def test_a_failed_count_leaves_no_counts_and_the_next_read_tries_again():
    failing = Analytics(fail=True)
    assert _count(failing) == {}
    working = Analytics([{"val": "claude", "n": 3}])
    assert _count(working) == {"claude": 3}


def test_rows_that_are_not_counts_give_no_counts():
    analytics = Analytics([{"val": "claude"}])
    assert _count(analytics) == {}


def test_a_count_is_kept_for_the_hour():
    first = Analytics([{"val": "claude", "n": 3}])
    assert _count(first) == {"claude": 3}
    second = Analytics([{"val": "claude", "n": 99}])
    assert _count(second) == {"claude": 3}
    assert second.calls == []


def test_too_little_time_left_skips_the_count():
    analytics = Analytics([{"val": "claude", "n": 3}])
    deadline = SimpleNamespace(remaining_ms=lambda cap: 200)
    assert _count(analytics, deadline=deadline) == {}
    assert analytics.calls == []


def test_an_expired_request_gives_no_counts_rather_than_failing():
    def expired(cap):
        raise RuntimeError("the request ran out of time")

    analytics = Analytics([{"val": "claude", "n": 3}])
    deadline = SimpleNamespace(remaining_ms=expired)
    assert _count(analytics, deadline=deadline) == {}
    assert analytics.calls == []


def test_model_values_the_catalog_lists_are_counted_too(monkeypatch):
    """Model's values come from the property catalog: its page is counted
    the same way, for an explicit project scope only."""
    from tracer.views import dashboard as dashboard_view

    analytics = Analytics([{"val": "gpt-5.1", "n": 9}])
    monkeypatch.setattr(dashboard_view, "V2AnalyticsQueryService", lambda: analytics)
    monkeypatch.setattr(
        dashboard_view,
        "parse_property_registry_id",
        lambda property_id: {"metric_name": "model"},
    )
    values = [{"value": "gpt-5.1", "label": "gpt-5.1"}]
    params = {
        "_property_kind": "system_attribute",
        "property_id": "system:traces:model",
        "project_ids": [PROJECT_ID],
    }
    assert dashboard_view._catalog_value_counts(params, values, None) == {"gpt-5.1": 9}
    workspace = {**params, "project_ids": []}
    assert dashboard_view._catalog_value_counts(workspace, values, None) == {}
    attribute = {**params, "_property_kind": "custom_attribute"}
    assert dashboard_view._catalog_value_counts(attribute, values, None) == {}


def test_options_carry_counts_and_omit_uncounted_values():
    options = [
        {"value": "gpt-5.1", "label": "gpt-5.1"},
        {"value": "o3", "label": "o3"},
        {"value": None, "label": "None"},
    ]
    assert counts.with_value_counts(options, {"gpt-5.1": 12, "None": 4}) == [
        {"value": "gpt-5.1", "label": "gpt-5.1", "count": 12},
        {"value": "o3", "label": "o3"},
        {"value": None, "label": "None"},
    ]
    # Zero counts are not stamped onto options either.
    assert counts.with_value_counts(options[:2], {"gpt-5.1": 12, "o3": 0}) == [
        {"value": "gpt-5.1", "label": "gpt-5.1", "count": 12},
        {"value": "o3", "label": "o3"},
    ]
    # Nothing counted: the options stay as they were.
    assert counts.with_value_counts(options, {}) is options


def test_catalog_value_options_omit_count_for_values_older_than_7d(monkeypatch):
    from tracer.views import dashboard as dashboard_view

    monkeypatch.setattr(dashboard_view, "V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        dashboard_view,
        "count_system_filter_values",
        lambda *_args, **_kwargs: {"gpt-5.1": 9},
    )
    monkeypatch.setattr(
        dashboard_view,
        "parse_property_registry_id",
        lambda _property_id: {"metric_name": "model"},
    )
    values = [
        {"value": "gpt-5.1", "label": "gpt-5.1", "type": "string"},
        {"value": "gpt-4o-legacy", "label": "gpt-4o-legacy", "type": "string"},
    ]
    params = {
        "_property_kind": "system_attribute",
        "property_id": "system_attribute:traces:model",
        "project_ids": [PROJECT_ID],
    }

    counted = counts.with_value_counts(
        values,
        dashboard_view._catalog_value_counts(params, values, None),
    )

    assert counted == [
        {"value": "gpt-5.1", "label": "gpt-5.1", "type": "string", "count": 9},
        {"value": "gpt-4o-legacy", "label": "gpt-4o-legacy", "type": "string"},
    ]


def test_the_response_option_takes_a_count_additively():
    with_count = DashboardFilterValueOptionSerializer(
        data={"value": "gpt-5.1", "label": "gpt-5.1", "count": 12}
    )
    assert with_count.is_valid(), with_count.errors
    without = DashboardFilterValueOptionSerializer(
        data={"value": "gpt-5.1", "label": "gpt-5.1"}
    )
    assert without.is_valid(), without.errors


def test_the_count_statement_is_capped_at_the_count_timeout():
    analytics = Analytics([{"val": "gpt-5.1", "n": 4}])
    assert _count(analytics, values=("gpt-5.1",)) == {"gpt-5.1": 4}
    ((_query, _params, kwargs),) = analytics.calls
    assert kwargs["timeout_ms"] == counts.COUNT_TIMEOUT_MS
    assert kwargs["server_execution_cap_ms"] == counts.COUNT_TIMEOUT_MS
    # The list waits for this statement: no longer than about a second.
    assert counts.COUNT_TIMEOUT_MS <= 1000

    short_deadline = SimpleNamespace(remaining_ms=lambda _default: 1600)
    short_analytics = Analytics([{"val": "claude", "n": 2}])
    short_result = _count(short_analytics, values=("claude",), deadline=short_deadline)
    assert short_result == {"claude": 2}
    ((_query2, _params2, short_kwargs),) = short_analytics.calls
    assert short_kwargs["timeout_ms"] == 850
    assert short_kwargs["server_execution_cap_ms"] == 850


def test_a_count_that_hits_the_full_cap_skips_counting_for_other_pages_of_the_field():
    failing = Analytics(raises=_cap_hit())
    assert _count(failing, values=("gpt-5.1",)) == {}
    assert len(failing.calls) == 1

    # Another page of the same field in the same hour is skipped.
    next_page = Analytics([{"val": "o3", "n": 9}])
    assert _count(next_page, values=("o3",)) == {}
    assert next_page.calls == []

    # A different field still runs.
    other_field = Analytics([{"val": "openai", "n": 5}])
    assert _count(other_field, metric_name="provider", values=("openai",)) == {
        "openai": 5
    }
    assert len(other_field.calls) == 1

    # A later hour bucket still runs.
    next_hour = Analytics([{"val": "o3", "n": 9}])
    next_hour_result = counts.count_system_filter_values(
        next_hour,
        project_ids=[PROJECT_ID],
        metric_name="model",
        values=("o3",),
        now=NOW + timedelta(hours=1),
    )
    assert next_hour_result == {"o3": 9}
    assert len(next_hour.calls) == 1


def test_an_expired_request_sets_no_skip_marker():
    def expired(_default):
        raise ReadDeadlineExceeded("request expired")

    first = Analytics([{"val": "gpt-5.1", "n": 4}])
    deadline = SimpleNamespace(remaining_ms=expired)
    assert _count(first, values=("gpt-5.1",), deadline=deadline) == {}
    assert first.calls == []

    second = Analytics([{"val": "o3", "n": 3}])
    assert _count(second, values=("o3",)) == {"o3": 3}
    assert len(second.calls) == 1


def test_a_cap_shortened_by_the_request_sets_no_skip_marker():
    short_deadline = SimpleNamespace(remaining_ms=lambda _default: 1600)
    failing = Analytics(raises=_cap_hit())
    assert _count(failing, values=("gpt-5.1",), deadline=short_deadline) == {}
    assert len(failing.calls) == 1

    second = Analytics([{"val": "o3", "n": 3}])
    assert _count(second, values=("o3",)) == {"o3": 3}
    assert len(second.calls) == 1


def test_a_transport_timeout_sets_no_skip_marker():
    transport_timeout = ReadDeadlineExceeded("socket timeout")
    transport_timeout.__cause__ = TimeoutError("socket")
    failing = Analytics(raises=transport_timeout)
    assert _count(failing, values=("gpt-5.1",)) == {}
    assert len(failing.calls) == 1

    second = Analytics([{"val": "o3", "n": 3}])
    assert _count(second, values=("o3",)) == {"o3": 3}
    assert len(second.calls) == 1
