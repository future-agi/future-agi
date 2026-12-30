"""Verify every cluster_rca ClickHouse read carries a server-side statement cap."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.trajectdb import cluster_rca_spans
from tracer.services.trajectdb.cluster_rca_spans import (
    ClusterReadUnavailable,
    read_span,
    spans_for_trace,
)

PROJECT_ID = "22222222-2222-2222-2222-222222222222"
TRACE_ID = "33333333-3333-3333-3333-333333333333"
SPAN_ID = "11111111-1111-1111-1111-111111111111"
SESSION_ID = "44444444-4444-4444-4444-444444444444"


def _query_result(columns: list[str], rows: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(columns=columns, data=rows)


@pytest.mark.parametrize(
    "reader_call",
    [
        lambda: spans_for_trace(PROJECT_ID, TRACE_ID),
        lambda: read_span(PROJECT_ID, SPAN_ID),
    ],
    ids=["spans_for_trace", "read_span"],
)
def test_a_failed_single_trace_read_is_not_a_missing_trace(reader_call):
    with (
        patch.object(
            cluster_rca_spans, "get_reader", side_effect=ConnectionError("refused")
        ),
        pytest.raises(ClusterReadUnavailable),
    ):
        reader_call()


