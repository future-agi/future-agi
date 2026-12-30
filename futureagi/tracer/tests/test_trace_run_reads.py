"""The root-span read behind "score traces already sent" (trace-runs).

Its cost must follow the cap, not the project's traffic: the first statement
reads only span identities (never input, output or attributes_extra), an
overflow stops there, and content is read for at most the cap, in bounded
batches of exact identities.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb import trace_run_reads
from tracer.services.trajectdb.trace_detail_reads import TraceDetailReadUnavailable
from tracer.services.trajectdb.trace_run_reads import (
    AttributeEquals,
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

    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any],
        *,
        timeout_ms: int,
        settings: dict[str, Any],
    ) -> SimpleNamespace:
        self.calls.append((query, params, settings))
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


def test_overflow_returns_identities_and_never_reads_content():
    analytics = FakeAnalytics(_identity_rows(6))

    rows = read_project_root_spans(analytics=analytics, project_id="p1", limit=6)

    assert len(analytics.calls) == 1
    assert len(rows) == 6
    assert set(rows[0]) == {"trace_id", "id", "start_time"}
    assert not _CONTENT.search(analytics.calls[0][0])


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


def test_too_many_attribute_filters_is_refused():
    filters = tuple(
        AttributeEquals(f"k{n}", "v")
        for n in range(trace_run_reads.MAX_ATTRIBUTE_FILTERS + 1)
    )
    with pytest.raises(ValueError):
        read_project_root_spans(
            analytics=FakeAnalytics([]), project_id="p1", filters=filters, limit=5
        )
