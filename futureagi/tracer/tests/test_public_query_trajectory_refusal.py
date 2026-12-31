"""Public query refuses unavailable TrajectDB content with a typed 503."""

from __future__ import annotations

import pytest

from tracer.services import simulation_recordings
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbUnavailableError,
)
from tracer.views.public_query import PublicTraceListView


@pytest.mark.unit
def test_public_query_maps_native_read_refusal_to_retryable_503():
    view = PublicTraceListView()
    response = view._error(TrajectDbUnavailableError("storage is busy"))
    assert response.status_code == 503
    assert response.data["code"] == "service_unavailable"
    assert "Please retry" in response.data["result"]


@pytest.mark.unit
def test_public_query_preserves_retry_after_for_transient_native_refusal():
    view = PublicTraceListView()
    response = view._error(
        TrajectDbConnectionError("upstream", transient=True, retry_after_seconds=5)
    )
    assert response.status_code == 503
    assert response.data["code"] == "service_unavailable"
    assert response["Retry-After"] == "5"


@pytest.mark.unit
def test_simulation_recordings_native_contract_keeps_provenance_separate():
    # TrajectDB stores simulation provenance in its dedicated mirror table.
    assert simulation_recordings.PROVENANCE_TABLE == "simulation_recording_provenance"
    row = simulation_recordings.provenance_row(
        {"project_id": "p", "trace_id": "t", "span_id": "s"},
        {"span_attributes": {"fi.simulator.call_execution_id": "00000000-0000-4000-8000-000000000001"}},
    )
    assert row is not None
    assert row["trace_id"] == "t"
