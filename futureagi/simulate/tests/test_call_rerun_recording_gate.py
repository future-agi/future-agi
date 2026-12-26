"""Call reruns omit recording links when the run's environment keeps none.

A call-and-eval rerun snapshots the closing attempt before resetting the row,
and an eval-only rerun snapshots provider and evaluation payloads. Where the
run's environment keeps no recordings, neither the snapshot nor the rerun's
carried metadata retains recording links, while runs that keep recordings and
runs no environment owns keep their fields unchanged.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

from model_hub.tests.test_eval_playground_call_recording_gate import (
    KEPT_METADATA,
    NO_RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    _provider_call_data,
)
from simulate.models import HostedHarnessJob
from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from simulate.services import call_rerun
from simulate.services.call_rerun import (
    call_snapshot,
    clear_call_for_rerun,
    eval_snapshot,
)
from simulate.tests.test_call_recording_read_paths import (
    KEPT_LEVELS,
    _assert_no_recording,
    _harness_job_queries,
    _own,
    _voice_run,
)
from simulate.views.run_test import TestExecutionRerunView

pytestmark = pytest.mark.django_db


def _populate_recording_fields(call: CallExecution) -> CallExecution:
    call.recording_available = True
    call.monitor_call_data = {
        "recording_url": RECORDING_URL,
        "listenUrl": "https://monitor.example.test/live",
    }
    call.analysis_data = {"summary": "done", "recording_url": RECORDING_URL}
    call.evaluation_data = {"passed": True, "stereo_recording_url": STEREO_URL}
    call.eval_outputs = {"tone": {"score": 0.9, "recording_url": RECORDING_URL}}
    call.tool_outputs = {"lookup": {"ok": True, "recording_url": STEREO_URL}}
    call.call_metadata = {
        **(call.call_metadata or {}),
        "row_id": "row-1",
        "custom_ref": RECORDING_URL,
    }
    call.save()
    return call


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_call_snapshot_omits_recording_links_for_no_recording_runs(
    organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)
    _own(run_test, level, organization, workspace)

    snapshot = call_snapshot(call)

    assert snapshot.recording_url is None
    assert snapshot.stereo_recording_url is None
    assert snapshot.recording_available is False
    for payload in (
        snapshot.provider_call_data,
        snapshot.monitor_call_data,
        snapshot.analysis_data,
        snapshot.evaluation_data,
        snapshot.eval_outputs,
        snapshot.tool_outputs,
    ):
        _assert_no_recording(payload)
    assert snapshot.provider_call_data["vapi"]["endedReason"] == "customer-ended-call"
    assert (
        snapshot.provider_call_data["vapi"]["webCallUrl"]
        == "https://provider.example.test/web-call"
    )
    assert snapshot.duration_seconds == 42
    assert snapshot.eval_outputs["tone"]["score"] == 0.9
    assert snapshot.tool_outputs["lookup"]["ok"] is True


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_call_snapshot_keeps_recording_links_when_run_keeps_recordings(
    organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)
    _own(run_test, level, organization, workspace)

    snapshot = call_snapshot(call)

    assert snapshot.recording_url == RECORDING_URL
    assert snapshot.stereo_recording_url == STEREO_URL
    assert snapshot.recording_available is True
    assert snapshot.provider_call_data == _provider_call_data()


@pytest.mark.parametrize("clear_metadata", [True, False])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_clear_call_for_rerun_omits_recording_links_from_snapshot_and_metadata(
    organization, workspace, level, clear_metadata
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)
    _own(run_test, level, organization, workspace)

    clear_call_for_rerun(call, clear_metadata=clear_metadata)
    call.refresh_from_db()
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)

    assert snapshot.recording_url is None
    assert snapshot.stereo_recording_url is None
    assert snapshot.recording_available is False
    _assert_no_recording(snapshot.provider_call_data)
    assert call.recording_url is None
    assert call.stereo_recording_url is None
    assert call.recording_available is False
    _assert_no_recording(call.call_metadata)
    assert call.call_metadata["row_id"] == "row-1"
    if not clear_metadata:
        assert "alk_recording_artifacts" not in call.call_metadata
        assert "custom_ref" not in call.call_metadata
        assert (
            call.call_metadata["agent_description"]
            == KEPT_METADATA["agent_description"]
        )


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_clear_call_for_rerun_keeps_recordings_for_recording_runs(
    organization, workspace, level
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)
    _own(run_test, level, organization, workspace)

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)

    assert snapshot.recording_url == RECORDING_URL
    assert snapshot.stereo_recording_url == STEREO_URL
    assert snapshot.recording_available is True
    assert "alk_recording_artifacts" in call.call_metadata


def test_deleted_no_recording_harness_job_still_omits_rerun_recording_links(
    organization, workspace
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)
    _own(run_test, "metadata-only", organization, workspace)
    HostedHarnessJob._base_manager.filter(run_test_id=run_test.id).update(deleted=True)

    clear_call_for_rerun(call, clear_metadata=False)
    call.refresh_from_db()
    snapshot = CallExecutionSnapshot.objects.get(call_execution=call)

    assert snapshot.recording_url is None
    assert snapshot.stereo_recording_url is None
    assert snapshot.recording_available is False
    _assert_no_recording(snapshot.provider_call_data)
    _assert_no_recording(call.call_metadata)


def test_eval_snapshot_omits_recording_links_for_no_recording_runs(
    organization, workspace
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)
    call.provider_call_data = {
        **(call.provider_call_data or {}),
        "custom_audio": RECORDING_URL,
    }
    call.save(update_fields=["provider_call_data"])
    _own(run_test, "metadata-only", organization, workspace)

    snapshot = eval_snapshot(call)

    _assert_no_recording(snapshot.provider_call_data)
    _assert_no_recording(snapshot.eval_outputs)
    _assert_no_recording(snapshot.tool_outputs)
    assert snapshot.provider_call_data["vapi"]["endedReason"] == "customer-ended-call"
    assert snapshot.eval_outputs["tone"]["score"] == 0.9
    assert snapshot.tool_outputs["lookup"]["ok"] is True


def test_eval_snapshot_keeps_recording_links_for_native_runs(organization, workspace):
    _, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)

    snapshot = eval_snapshot(call)

    assert snapshot.provider_call_data == _provider_call_data()


def test_bulk_rerun_omits_recording_links_from_snapshots_and_metadata(
    organization, workspace
):
    run_test, _, calls = _voice_run(organization, workspace, calls=2)
    for call in calls:
        _populate_recording_fields(call)
    _own(run_test, "metadata-only", organization, workspace)

    view = TestExecutionRerunView()
    queryset = CallExecution.objects.filter(id__in=[call.id for call in calls])
    with patch("simulate.views.run_test._create_rerun_call_execution"):
        successful, failed = view._prepare_call_executions_for_rerun_bulk(
            queryset, "call_and_eval"
        )

    assert len(successful) == 2
    assert failed == []
    for call in calls:
        call.refresh_from_db()
        snapshot = CallExecutionSnapshot.objects.get(call_execution=call)
        assert snapshot.recording_url is None
        assert snapshot.stereo_recording_url is None
        assert snapshot.recording_available is False
        _assert_no_recording(snapshot.provider_call_data)
        assert call.recording_url is None
        assert call.stereo_recording_url is None
        assert call.recording_available is False
        _assert_no_recording(call.call_metadata)
        assert call.call_metadata["row_id"] == "row-1"
        assert "alk_recording_artifacts" not in call.call_metadata
        assert (
            call.call_metadata["agent_description"]
            == KEPT_METADATA["agent_description"]
        )


def test_call_snapshot_skips_artifact_lookup_when_call_has_no_recordings(
    organization, workspace
):
    _, _, (call,) = _voice_run(organization, workspace)
    call.recording_url = None
    call.stereo_recording_url = None
    call.recording_available = False
    call.provider_call_data = {"vapi": {"endedReason": "customer-ended-call"}}
    call.call_metadata = {"row_id": "row-1"}
    call.save()

    with CaptureQueriesContext(connection) as captured:
        snapshot = call_snapshot(call)

    assert snapshot.recording_url is None
    assert _harness_job_queries(captured) == []


def test_call_snapshot_fails_closed_when_recording_lookup_fails(
    organization, workspace, monkeypatch
):
    _, _, (call,) = _voice_run(organization, workspace)
    _populate_recording_fields(call)

    def _unavailable(*args, **kwargs):
        raise DatabaseError("recording lookup failed")

    monkeypatch.setattr(call_rerun, "call_recordings_kept", _unavailable)

    with pytest.raises(DatabaseError):
        call_snapshot(call)
