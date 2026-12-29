from __future__ import annotations

from unittest.mock import patch

import pytest

from tracer.services.clickhouse import cluster_rca_spans
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)

PID = "11111111-1111-4111-8111-111111111111"
SID = "22222222-2222-4222-8222-222222222222"


@pytest.mark.unit
def test_traces_in_session_reports_has_error_when_child_span_errored():
    calls: list[tuple[str, dict]] = []

    def fake_read(query: str, params: dict):
        calls.append((query, dict(params)))
        if "toString(trace_session_id) = %(sid)s" in query:
            return [
                ("trace-child-err", "in1", "out1", "t1", 0, "2026-12-01 00:00:00"),
                ("trace-clean", "in2", "out2", "t2", 0, "2026-12-01 00:01:00"),
                ("trace-root-err", "in3", "out3", "t3", 1, "2026-12-01 00:02:00"),
            ]
        assert "status = 'ERROR'" in query
        assert params["tids"] == ["trace-child-err", "trace-clean"]
        return [("trace-child-err",)]

    with (
        pinned_read_state(TrajectoryReadState.NOT_READY),
        patch.object(cluster_rca_spans, "_required_read", side_effect=fake_read),
    ):
        result = cluster_rca_spans.traces_in_session(PID, SID)

    assert len(calls) == 2
    assert result["trace-child-err"]["has_error"] is True
    assert result["trace-clean"]["has_error"] is False
    assert result["trace-root-err"]["has_error"] is True


@pytest.mark.unit
def test_traces_in_session_skips_child_check_when_all_roots_already_errored():
    calls: list[tuple[str, dict]] = []

    def fake_read(query: str, params: dict):
        calls.append((query, dict(params)))
        return [("trace-root-err", "in", "out", "t", 1, "2026-12-01 00:00:00")]

    with (
        pinned_read_state(TrajectoryReadState.NOT_READY),
        patch.object(cluster_rca_spans, "_required_read", side_effect=fake_read),
    ):
        result = cluster_rca_spans.traces_in_session(PID, SID)

    assert len(calls) == 1
    assert result["trace-root-err"]["has_error"] is True
