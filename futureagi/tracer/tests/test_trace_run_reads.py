"""The root-span read behind "score traces already sent" (trace-runs).

Its cost must follow the cap, not the project's traffic: the first statement
reads only span identities (never input, output or attributes_extra), an
overflow stops there, and content is read for at most the cap, in bounded
batches of exact identities.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import trace_run_reads
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailReadUnavailable
from tracer.services.clickhouse.v2.trace_run_reads import (
    HYDRATE_BATCH_SIZE,
    AttributeEquals,
    RootSpanIdentity,
    build_root_span_content_query,
    build_root_spans_query,
    read_project_root_spans,
)

pytestmark = pytest.mark.unit

_CONTENT = re.compile(r"\b(input|output|attributes_extra|attrs_bool)\b")
_START_US = 1_797_840_000_123_456  # 2026-12-21 08:00:00.123456 UTC


class FakeAnalytics:
    """Records each statement; answers identities first, then content."""

    def __init__(self, identities: list[dict[str, Any]]) -> None:
        self.identities = identities
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.server_caps_ms: list[int] = []

    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any],
        *,
        timeout_ms: int,
        settings: dict[str, Any],
        server_execution_cap_ms: int,
    ) -> SimpleNamespace:
        self.calls.append((query, params, settings))
        self.server_caps_ms.append(server_execution_cap_ms)
        if "trace_run_identities" not in params:
            return SimpleNamespace(data=self.identities)
        return SimpleNamespace(
            data=[
                {
                    "trace_id": trace_id,
                    "id": span_id,
                    "start_time": start_us,
                    "output": f"out-{span_id}",
                }
                for trace_id, span_id, start_us in params["trace_run_identities"]
            ]
        )


def _identity_rows(count: int) -> list[dict[str, Any]]:
    return [
        {"trace_id": f"t{n}", "id": f"s{n}", "start_us": _START_US + n}
        for n in range(count)
    ]


def test_identity_query_reads_no_content_and_only_root_candidates():
    query, params = build_root_spans_query(
        project_id="p1",
        start=datetime(2026, 12, 14, tzinfo=UTC),
        end=datetime(2026, 12, 21, tzinfo=UTC),
        filters=(),
        limit=5001,
    )

    assert not _CONTENT.search(query)
    assert "attrs_string" not in query and "attrs_number" not in query
    assert "AND id IN (\n" in query
    assert "WHERE parent_span_id = '' AND is_deleted = 0" in query
    assert query.count("start_time >= %(trace_run_start)s") == 2
    assert query.count("start_time < %(trace_run_end)s") == 2
    assert "latest_is_deleted = 0 AND latest_parent_span_id = ''" in query
    assert "ORDER BY grouped_start_time ASC, grouped_id ASC" in query
    assert params["trace_run_project_id"] == "p1"
    assert params["trace_run_limit"] == 5001


def test_identity_query_filters_on_each_spans_latest_attributes():
    query, params = build_root_spans_query(
        project_id="p1",
        start=None,
        end=None,
        filters=(AttributeEquals("env", "prod"), AttributeEquals("tier", "2")),
        limit=11,
    )

    assert not _CONTENT.search(query)
    assert "start_time" not in query.split("GROUP BY")[0].split("PREWHERE")[1]
    for index in (0, 1):
        assert f"_version) AS latest_match_{index}" in query
        assert f"latest_match_{index} = 1" in query
        assert f"mapContains(attrs_string, %(trace_run_fk{index})s)" in query
        assert f"toString(attrs_number[%(trace_run_fk{index})s])" in query
    assert params["trace_run_fk0"] == "env" and params["trace_run_fv0"] == "prod"
    assert params["trace_run_fk1"] == "tier" and params["trace_run_fv1"] == "2"


def test_content_query_reads_exact_identities_with_the_fields_scoring_uses():
    identity = RootSpanIdentity(trace_id="t1", span_id="s1", start_us=_START_US)
    query, params = build_root_span_content_query(
        project_id="p1", identities=[identity]
    )

    for alias in (
        "trace_id",
        "id",
        "start_time",
        "status",
        "status_message",
        "latency_ms",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input",
        "output",
        "span_attributes",
        "attrs_string",
        "attrs_number",
        "attrs_bool",
    ):
        assert f" AS {alias}\n" in query or f" AS {alias}," in query
    assert "WHERE latest_is_deleted = 0 AND latest_parent_span_id = ''" in query
    assert params["trace_run_project_id"] == "p1"
    assert params["trace_run_identities"] == (("t1", "s1", _START_US),)
    assert params["trace_run_dates"] == (date(2026, 12, 21),)
    assert params["trace_run_content_limit"] == 2
    assert identity.start_time == datetime(2026, 12, 21, 8, 0, 0, 123456, tzinfo=UTC)


def test_overflow_returns_identities_and_never_reads_content():
    analytics = FakeAnalytics(_identity_rows(6))

    rows = read_project_root_spans(analytics=analytics, project_id="p1", limit=6)

    assert len(analytics.calls) == 1
    assert len(rows) == 6
    assert set(rows[0]) == {"trace_id", "id", "start_time"}
    assert not _CONTENT.search(analytics.calls[0][0])


def test_content_is_read_in_bounded_batches_in_identity_order():
    count = HYDRATE_BATCH_SIZE + 3
    analytics = FakeAnalytics(_identity_rows(count))

    rows = read_project_root_spans(analytics=analytics, project_id="p1", limit=5001)

    content_calls = analytics.calls[1:]
    assert len(content_calls) == 2
    assert [len(c[1]["trace_run_identities"]) for c in content_calls] == [
        HYDRATE_BATCH_SIZE,
        3,
    ]
    assert [row["id"] for row in rows] == [f"s{n}" for n in range(count)]
    assert rows[0]["output"] == "out-s0"
    identity_settings = analytics.calls[0][2]
    assert identity_settings["max_result_rows"] == 0
    assert content_calls[0][2]["max_result_rows"] == HYDRATE_BATCH_SIZE + 1
    assert content_calls[1][2]["max_result_rows"] == 4


def test_no_root_span_reads_no_content():
    analytics = FakeAnalytics([])

    assert read_project_root_spans(analytics=analytics, project_id="p1", limit=5) == []
    assert len(analytics.calls) == 1


def test_a_read_budget_failure_fails_closed():
    class Failing(FakeAnalytics):
        def execute_ch_query(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
            raise ReadDeadlineExceeded("slow")

    with pytest.raises(TraceDetailReadUnavailable) as caught:
        read_project_root_spans(analytics=Failing([]), project_id="p1", limit=5)
    assert caught.value.code == "read_budget_exceeded"


def test_all_statements_share_one_wall_that_the_server_enforces(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(
        "tracer.services.clickhouse.read_budget.time.monotonic", lambda: clock[0]
    )

    class Slow(FakeAnalytics):
        def execute_ch_query(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
            result = super().execute_ch_query(*args, **kwargs)
            clock[0] += 50
            return result

    analytics = Slow(_identity_rows(HYDRATE_BATCH_SIZE * 3))

    with pytest.raises(TraceDetailReadUnavailable) as caught:
        read_project_root_spans(
            analytics=analytics, project_id="p1", limit=5001, deadline_ms=120_000
        )

    # The third content batch would start after the wall, so it is not sent.
    assert analytics.server_caps_ms == [120_000, 70_000, 20_000]
    assert caught.value.code == "read_budget_exceeded"


def test_too_many_root_spans_is_reported_without_reading_content():
    from model_hub.services import trace_run_source

    analytics = FakeAnalytics(_identity_rows(trace_run_source.MAX_SPANS + 1))

    with (
        patch(
            "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        pytest.raises(trace_run_source.TooManySpans),
    ):
        trace_run_source.read_and_match(
            version=cast(Any, None),
            project_id="p1",
            match_key="example_id",
            start=None,
            end=None,
            filters=[],
        )
    assert len(analytics.calls) == 1


def test_too_many_attribute_filters_is_refused():
    filters = tuple(
        AttributeEquals(f"k{n}", "v")
        for n in range(trace_run_reads.MAX_ATTRIBUTE_FILTERS + 1)
    )
    with pytest.raises(ValueError):
        read_project_root_spans(
            analytics=FakeAnalytics([]), project_id="p1", filters=filters, limit=5
        )
