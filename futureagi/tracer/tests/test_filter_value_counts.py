"""The value list's per-value counts (tracer.services.trajectdb
.filter_value_counts): one bounded statement counts the sessions that
carried each listed value of a System field this week; anything that can't
be counted leaves the values as they were."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.cache import cache

from tracer.serializers.dashboard import DashboardFilterValueOptionSerializer
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb import filter_value_counts as counts
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbTimeoutError,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.tests._tdb_doubles import AnsweringClient, RecordingClient
from tracer.tests._tdb_seed import seed_spans

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
PROJECT_ID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


class Analytics(AnsweringClient):
    def __init__(self, rows=(), raises=None):
        def answer(_sql, _params):
            if raises is not None:
                raise raises
            return rows

        super().__init__(answer)


def _count(
    client,
    metric_name="model",
    values=("gpt-5.1", "claude"),
    project_id=PROJECT_ID,
    **kwargs,
):
    return counts.count_system_filter_values(
        TrajectDbQueryService(client),
        project_ids=[project_id],
        metric_name=metric_name,
        values=values,
        now=NOW,
        **kwargs,
    )


def _span(project_id, trace_id, session_id=None, **overrides):
    return {
        "id": uuid4().hex[:16],
        "project_id": project_id,
        "trace_id": trace_id,
        "trace_session_id": session_id,
        "name": "answer",
        "observation_type": "llm",
        "model": "gpt-5.1",
        "start_time": NOW - timedelta(days=1),
        "end_time": NOW - timedelta(days=1),
        **overrides,
    }


@pytest.mark.integration
def test_counts_the_sessions_of_each_listed_value_over_the_week():
    project, other_project, session = str(uuid4()), str(uuid4()), str(uuid4())
    traces = [str(uuid4()) for _ in range(5)]
    seed_spans(
        [
            # One session of two traces, and a trace of two spans without one.
            _span(project, traces[0], session),
            _span(project, traces[1], session),
            _span(project, traces[2]),
            _span(project, traces[2]),
            _span(project, traces[3], model="claude"),
            # Not listed, before the week, and another project's.
            _span(project, traces[3], model="o3"),
            _span(project, traces[4], start_time=NOW - timedelta(days=8)),
            _span(other_project, str(uuid4())),
        ]
    )
    client = RecordingClient()

    assert _count(client, project_id=project) == {"gpt-5.1": 2, "claude": 1}

    ((_query, params),) = client.calls
    assert params["values"] == ["gpt-5.1", "claude"]
    assert params["projects"] == [project]
    assert params["to_ns"] - params["from_ns"] == 7 * 86_400 * 10**9


@pytest.mark.integration
def test_a_trace_name_counts_root_spans_only_as_its_values_are_read():
    project, trace = str(uuid4()), str(uuid4())
    seed_spans(
        [
            _span(project, trace, id="root", name="chat"),
            _span(project, str(uuid4()), parent_span_id="gone", name="chat"),
        ]
    )

    def count(metric_name):
        return _count(
            RecordingClient(), metric_name, values=["chat"], project_id=project
        )

    assert count("trace_name") == {"chat": 1}
    assert count("span_name") == {"chat": 2}


@pytest.mark.parametrize("metric_name", ["trace_id", "session", "user", "tag"])
def test_ids_users_and_tags_are_not_counted(metric_name):
    analytics = Analytics([{"val": "x", "n": 1}])
    assert _count(analytics, metric_name=metric_name, values=["x"]) == {}
    assert analytics.calls == []


def test_a_failed_count_leaves_no_counts_and_the_next_read_tries_again():
    failing = Analytics(raises=TimeoutError("too slow"))
    assert _count(failing) == {}
    assert len(failing.calls) == 1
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

    monkeypatch.setattr(dashboard_view, "TrajectDbQueryService", lambda: object())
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
    # The client sends this limit to the server with the statement.
    assert [options["timeout_seconds"] for options in analytics.options] == [
        counts.COUNT_TIMEOUT_MS / 1000
    ]

    short_deadline = SimpleNamespace(remaining_ms=lambda _default: 3000)
    short_analytics = Analytics([{"val": "claude", "n": 2}])
    short_result = _count(short_analytics, values=("claude",), deadline=short_deadline)
    assert short_result == {"claude": 2}
    assert [options["timeout_seconds"] for options in short_analytics.options] == [2.25]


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


def test_a_lost_connection_sets_no_skip_marker():
    failing = Analytics(raises=TrajectDbConnectionError("reset", transient=True))
    assert _count(failing, values=("gpt-5.1",)) == {}
    assert len(failing.calls) == 1

    second = Analytics([{"val": "o3", "n": 3}])
    assert _count(second, values=("o3",)) == {"o3": 3}
    assert len(second.calls) == 1


def test_a_field_that_took_all_the_time_is_not_counted_again_on_its_next_page():
    slow = Analytics(raises=TrajectDbTimeoutError("deadline exceeded"))
    assert _count(slow, values=("gpt-5.1",)) == {}
    assert len(slow.calls) == 1

    next_page = Analytics([{"val": "o3", "n": 3}])
    assert _count(next_page, values=("o3",)) == {}
    assert next_page.calls == []
    # Only this field.
    assert _count(next_page, "status", values=("o3",)) == {"o3": 3}


def test_a_request_short_of_time_does_not_skip_the_field_for_others():
    slow = Analytics(raises=TrajectDbTimeoutError("deadline exceeded"))
    deadline = SimpleNamespace(remaining_ms=lambda _default: 3000)
    assert _count(slow, values=("gpt-5.1",), deadline=deadline) == {}

    second = Analytics([{"val": "o3", "n": 3}])
    assert _count(second, values=("o3",)) == {"o3": 3}


def test_prompt_counts_forward_organization_and_scope_cache(monkeypatch):
    seen_orgs: list[object] = []

    def fake_named(_analytics, ids, organization=None):
        seen_orgs.append(organization)
        org_id = getattr(organization, "id", organization)
        if org_id == "org-a":
            return {raw: "Org Prompt" for raw in ids}
        return {}

    monkeypatch.setitem(
        counts.reads.SYSTEM_FIELDS,
        "prompt_name",
        counts.reads.SystemField(
            counts.reads.SYSTEM_FIELDS["prompt_name"].sql,
            named=fake_named,
        ),
    )
    rows = [
        {"raw": "pv-1", "trace_id": "t-1", "session_id": "s-1"},
        {"raw": "pv-1", "trace_id": "t-2", "session_id": "s-2"},
    ]
    org_a = SimpleNamespace(id="org-a")
    org_b = SimpleNamespace(id="org-b")

    assert _count(
        Analytics(rows),
        metric_name="prompt_name",
        values=("Org Prompt",),
        organization=org_a,
    ) == {"Org Prompt": 2}
    assert _count(
        Analytics(rows),
        metric_name="prompt_name",
        values=("Org Prompt",),
        organization=org_b,
    ) == {}
    assert seen_orgs == [org_a, org_b]
