"""Tests for public Observe trajectory refusals and recording READY-mode contract."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
)
from tracer.services.public_query.service import _content_map
from tracer.services.simulation_recordings import (
    TRAJECTORY_ATTRIBUTES_EXTRA_KEYS,
    assert_recording_attributes_not_promoted,
)
from tracer.views.public_query import PublicTraceListView


@pytest.mark.unit
def test_content_map_raises_permanent_trajectory_refusal_in_compacted_scope():
    builder = SimpleNamespace(project_id="proj-1")
    rows = [{"trace_id": "t1", "id": "s1", "public_start_us": 100}]

    with (
        patch(
            "tracer.services.clickhouse.v2.trajectory_sql.require_logical_reads_for",
            return_value=True,
        ),
        pytest.raises(TrajectoryHydrationUnavailable) as exc_info,
    ):
        _content_map(builder, rows, ("inputs",))

    assert exc_info.value.code == "logical_public_content_unsupported"
    assert exc_info.value.retryable is False


@pytest.mark.unit
def test_public_query_error_maps_permanent_and_retryable_trajectory_refusals():
    view = PublicTraceListView()

    perm_resp = view._error(
        TrajectoryHydrationUnavailable("logical_public_content_unsupported")
    )
    assert perm_resp.status_code == 503
    assert perm_resp.data["code"] == "trace_content_unsupported"
    assert "Retrying will not help" in perm_resp.data["result"]
    assert "Retry-After" not in perm_resp

    retry_resp = view._error(TrajectoryHydrationUnavailable("items_not_yet_visible"))
    assert retry_resp.status_code == 503
    assert retry_resp.data["code"] == "service_unavailable"
    assert "Please retry" in retry_resp.data["result"]
    assert retry_resp["Retry-After"] == "5"


@pytest.mark.unit
def test_simulation_recordings_attributes_extra_ready_mode_contract():
    assert TRAJECTORY_ATTRIBUTES_EXTRA_KEYS
    # Standard promoted LLM content keys are disjoint from recording metadata keys.
    assert_recording_attributes_not_promoted(
        ("input.value", "output.value", "llm.input_messages", "llm.output_messages")
    )

    overlapping_key = TRAJECTORY_ATTRIBUTES_EXTRA_KEYS[0]
    with pytest.raises(TrajectoryHydrationUnavailable) as exc_info:
        assert_recording_attributes_not_promoted((overlapping_key,))
    assert exc_info.value.code == "logical_recording_attributes_unsupported"
    assert exc_info.value.retryable is False
