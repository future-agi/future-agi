"""Unit tests verifying parameterized CALL_MARK_KEY and REPORTED_COST_KEYS in run_traces_v3."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services import run_traces_v3


@pytest.mark.unit
def test_run_traces_sql_and_usage_sql_bind_call_mark_and_cost_keys_as_params() -> None:
    traces_sql = run_traces_v3.run_traces_sql()
    usage_sql = run_traces_v3.run_usage_sql()

    assert run_traces_v3.CALL_MARK_KEY not in traces_sql
    assert run_traces_v3.CALL_MARK_KEY not in usage_sql
    assert "%(call_mark_key)s" in traces_sql
    assert "%(call_mark_key)s" in usage_sql

    for cost_key in run_traces_v3.REPORTED_COST_KEYS:
        assert f"'{cost_key}'" not in usage_sql
    assert "has(%(reported_cost_keys)s, key)" in usage_sql


@pytest.mark.unit
def test_run_traces_params_and_run_usage_bind_call_mark_and_reported_cost_keys() -> (
    None
):
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    source = run_traces_v3.RunTracesSource(
        job=SimpleNamespace(
            id=uuid.uuid4(),
            created_at=now,
            terminal_at=now + timedelta(minutes=5),
        ),
        project_id=42,
    )
    params = run_traces_v3.run_traces_params(source, "call-1")
    assert params["call_mark_key"] == run_traces_v3.CALL_MARK_KEY

    captured_calls: list[tuple[str, dict]] = []
    fake_client = MagicMock()

    def _fake_read(sql, query_params, **_kw):
        captured_calls.append((sql, dict(query_params)))
        return ([], [], 1.0)

    fake_client.execute_read.side_effect = _fake_read
    execution = SimpleNamespace(id=uuid.uuid4())
    with (
        patch.object(run_traces_v3, "run_traces_source", return_value=source),
        patch.object(
            run_traces_v3,
            "_run_usage_timeout_ms",
            return_value=run_traces_v3.READ_TIMEOUT_MS,
        ),
        patch.object(run_traces_v3, "call_resets", return_value={}),
        patch.object(run_traces_v3, "get_clickhouse_client", return_value=fake_client),
    ):
        run_traces_v3.run_usage(execution)

    assert len(captured_calls) == 1
    _sql, usage_params = captured_calls[0]
    assert usage_params["call_mark_key"] == run_traces_v3.CALL_MARK_KEY
    assert usage_params["reported_cost_keys"] == list(run_traces_v3.REPORTED_COST_KEYS)
