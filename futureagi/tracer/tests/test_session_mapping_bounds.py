"""Unit tests for per-request trace and span caps on session eval mappings."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tracer.utils import eval as eval_utils
from tracer.utils.eval import (
    SESSION_MAPPING_MAX_SPANS,
    SESSION_MAPPING_MAX_TRACES,
    SessionMappingLimitExceeded,
    _ordered_trace_spans,
    _session_mapping_span_budget,
    _session_traces_ch,
)


def test_session_mapping_caps_are_positive_reusable_constants() -> None:
    assert SESSION_MAPPING_MAX_TRACES > 0
    assert SESSION_MAPPING_MAX_SPANS > 0


def test_session_traces_ch_allows_at_limit_and_refuses_over_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(eval_utils, "SESSION_MAPPING_MAX_TRACES", 3)

    session = SimpleNamespace(id="sess-1", project_id="proj-1")
    now = datetime(2026, 1, 1, tzinfo=UTC)

    def _make_reader(trace_ids: list[str]) -> MagicMock:
        reader = MagicMock()
        reader.session_trace_ids.return_value = trace_ids
        reader.per_trace_root_span_start_times.return_value = dict.fromkeys(
            trace_ids, now
        )
        return reader

    @contextmanager
    def _reader_ctx(reader: MagicMock):
        yield reader

    # At limit (3 traces): succeeds and hydrates each trace.
    at_limit_reader = _make_reader(["t1", "t2", "t3"])
    hydrated = []

    def _fake_get_trace(tid, *, reader=None, project_id=None):
        hydrated.append(tid)
        return SimpleNamespace(id=tid, project_id=project_id, created_at=now)

    with (
        patch(
            "tracer.services.clickhouse.v2.get_reader",
            side_effect=lambda: _reader_ctx(at_limit_reader),
        ),
        patch(
            "tracer.services.clickhouse.v2.eval_loader.get_trace",
            side_effect=_fake_get_trace,
        ),
    ):
        traces = _session_traces_ch(session)
        assert [t.id for t in traces] == ["t1", "t2", "t3"]
        assert hydrated == ["t1", "t2", "t3"]

    # Over limit (4 traces): raises SessionMappingLimitExceeded before any get_trace calls.
    over_limit_reader = _make_reader(["t1", "t2", "t3", "t4"])
    get_trace_mock = MagicMock()
    with (
        patch(
            "tracer.services.clickhouse.v2.get_reader",
            side_effect=lambda: _reader_ctx(over_limit_reader),
        ),
        patch(
            "tracer.services.clickhouse.v2.eval_loader.get_trace",
            get_trace_mock,
        ),
    ):
        with pytest.raises(SessionMappingLimitExceeded) as exc_info:
            _session_traces_ch(session)

    assert exc_info.value.resource == "traces"
    assert exc_info.value.limit == 3
    assert exc_info.value.observed == 4
    assert "3" in str(exc_info.value)
    get_trace_mock.assert_not_called()
    over_limit_reader.per_trace_root_span_start_times.assert_not_called()


def test_ordered_trace_spans_enforces_session_mapping_span_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(eval_utils, "SESSION_MAPPING_MAX_SPANS", 4)
    now = datetime(2026, 1, 1, tzinfo=UTC)

    def _make_spans(prefix: str, count: int) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(id=f"{prefix}-{i}", start_time=now) for i in range(count)
        ]

    t1: Any = SimpleNamespace(id="t1", project_id="proj-1")
    t2: Any = SimpleNamespace(id="t2", project_id="proj-1")
    t3: Any = SimpleNamespace(id="t3", project_id="proj-1")

    spans_by_trace = {
        "t1": _make_spans("s1", 2),
        "t2": _make_spans("s2", 2),
        "t3": _make_spans("s3", 1),
    }

    token = _session_mapping_span_budget.set([0])
    try:
        with (
            patch(
                "tracer.services.clickhouse.v2.eval_loader._read_source",
                return_value="clickhouse",
            ),
            patch(
                "tracer.services.clickhouse.v2.eval_loader.filter_observation_spans_by_trace",
                side_effect=lambda tid, **kwargs: spans_by_trace[tid],
            ),
            patch.object(eval_utils, "_prime_span_attributes_gate"),
        ):
            # 2 + 2 == 4 spans (at limit): succeeds.
            assert len(_ordered_trace_spans(t1)) == 2
            assert len(_ordered_trace_spans(t2)) == 2

            # +1 == 5 spans (over limit): raises SessionMappingLimitExceeded.
            with pytest.raises(SessionMappingLimitExceeded) as exc_info:
                _ordered_trace_spans(t3)

        assert exc_info.value.resource == "spans"
        assert exc_info.value.limit == 4
        assert exc_info.value.observed == 5
        assert "4" in str(exc_info.value)
    finally:
        _session_mapping_span_budget.reset(token)
