"""A replay call's comparison metrics measure what the session's do.

The session side uses the session's whole wall-clock length and all its
tokens, so the replay call reports its whole length (its recorded duration,
else its start-to-end span) and its total tokens, not its average reply
latency or its output tokens alone.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from simulate.utils import session_comparison

START = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
METRICS = {
    "avg_latency_ms": 2000,
    "output_tokens": 300,
    "total_tokens": 1000,
    "turn_count": 3,
}


def _call(duration_seconds=600, started_at=None, completed_at=None):
    return SimpleNamespace(
        duration_seconds=duration_seconds,
        started_at=started_at,
        completed_at=completed_at,
        conversation_metrics_data=dict(METRICS),
    )


def _compare(call):
    session_id = str(uuid4())
    with (
        patch("tracer.services.trajectdb.span_reader.get_reader") as get_reader,
        patch.object(
            session_comparison,
            "fetch_tool_calls",
            return_value={"no_of_tool_calls": 0, "tool_calls": []},
        ),
    ):
        reader = get_reader.return_value.__enter__.return_value
        reader.remap_groups.return_value = {}
        reader.aggregate_by_session_ids.return_value = {
            session_id: {
                "start_time": START,
                "end_time": START + timedelta(seconds=600),
                "tokens": 1000,
                "traces_count": 3,
            }
        }
        reader.count_with_filters.return_value = 0
        result = session_comparison.fetch_comparison_metrics(
            call, session_id, project_id=str(uuid4())
        )
    return {item["metric"]: item for item in result}


@pytest.mark.unit
def test_a_replay_as_long_as_its_session_shows_no_duration_or_token_change():
    metrics = _compare(_call(duration_seconds=600))

    assert metrics["duration"]["value"] == 600
    assert metrics["duration"]["percentage_change"] == 0
    assert metrics["tokens"]["value"] == 1000
    assert metrics["tokens"]["percentage_change"] == 0


@pytest.mark.unit
def test_without_a_recorded_duration_the_call_span_is_used():
    call = _call(
        duration_seconds=None,
        started_at=START,
        completed_at=START + timedelta(seconds=300),
    )

    metrics = _compare(call)

    assert metrics["duration"]["value"] == 300
    assert metrics["duration"]["percentage_change"] == pytest.approx(-50.0)


@pytest.mark.unit
def test_a_call_with_no_timing_reports_no_duration():
    metrics = _compare(_call(duration_seconds=None))

    assert metrics["duration"]["value"] == 0
