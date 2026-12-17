"""Verify reconcile_layout bounds system.query_log reads by event_date."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from tracer.services.derived_metrics.compaction import reconcile_layout
from tracer.services.derived_metrics.publication import MetricVisibilityError


def _fake_intent(requested_at):
    return SimpleNamespace(
        id=uuid4(),
        requested_at=requested_at,
        store_payload={
            "query_id": "opt-query-123",
            "table": "metric_checkpoint_v1",
            "partition_id": "202612",
        },
    )


def test_reconcile_layout_bounds_query_log_by_event_date():
    intent = _fake_intent(datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc))
    store = MagicMock()
    store.execute.side_effect = [[(1,)], [(0,)], [(0,)]]
    qs = MagicMock()
    qs.iterator.return_value = iter([intent])

    with (
        patch(
            "tracer.services.derived_metrics.compaction.layout_obligations",
            return_value=qs,
        ),
        patch("tracer.services.derived_metrics.compaction._completed") as mock_done,
    ):
        reconcile_layout(store, group=0, shard="shard-0")

    query_sql, query_params = store.execute.call_args_list[0].args
    assert "system.query_log" in query_sql
    assert "event_date >= toDate(%(since)s)" in query_sql
    assert query_params == {"since": "2026-12-14", "query": "opt-query-123"}
    mock_done.assert_called_once_with(intent)


def test_reconcile_layout_fails_closed_when_query_not_finished():
    intent = _fake_intent(datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc))
    store = MagicMock()
    store.execute.side_effect = [[(0,)], [(0,)], [(0,)]]
    qs = MagicMock()
    qs.iterator.return_value = iter([intent])

    with (
        patch(
            "tracer.services.derived_metrics.compaction.layout_obligations",
            return_value=qs,
        ),
        patch("tracer.services.derived_metrics.compaction._completed") as mock_done,
        pytest.raises(MetricVisibilityError),
    ):
        reconcile_layout(store, group=0, shard="shard-0")

    mock_done.assert_not_called()
