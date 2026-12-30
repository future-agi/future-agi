"""Direct-write routing contracts for customer-facing trace list/detail APIs."""

from unittest.mock import MagicMock

import pytest

PROJECT_ID = "00000000-0000-4000-8000-000000000001"
PROJECT_VERSION_ID = "00000000-0000-4000-8000-000000000099"


def _legacy_factory():
    return MagicMock(
        side_effect=AssertionError("legacy ClickHouse service must not be used")
    )


@pytest.mark.unit
def test_annotation_span_map_skips_clickhouse_without_span_linked_scores(monkeypatch):
    from tracer.views import trace as trace_view

    analytics = MagicMock()
    pg_builder = MagicMock(return_value={"trace-1": {}})
    monkeypatch.setattr(
        trace_view,
        "_annotation_score_span_ids",
        MagicMock(return_value=()),
    )
    monkeypatch.setattr(trace_view, "_build_annotation_map_from_scores_pg", pg_builder)

    assert trace_view._build_annotation_map_from_scores(
        ["trace-1"],
        ["label-1"],
        {"label-1": "numeric"},
        analytics=analytics,
        project_id=PROJECT_ID,
    ) == {"trace-1": {}}

    analytics.get_span_trace_map.assert_not_called()
    pg_builder.assert_called_once_with(
        ["trace-1"],
        ["label-1"],
        {"label-1": "numeric"},
        {},
        project_id=PROJECT_ID,
    )
