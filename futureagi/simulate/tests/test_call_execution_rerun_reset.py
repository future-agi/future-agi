"""Regression tests ensuring CallExecution rerun reset clears all stale result columns."""

from django.utils import timezone

from simulate.models.test_execution import CallExecution


def test_call_execution_reset_to_default_and_reset_fields_clear_stale_result_columns():
    stale_fields = {
        "error_message": "previous run failed",
        "logs_ingested_at": timezone.now(),
        "logs_summary": {"error": 2, "info": 5},
        "customer_logs_summary": {"error": 1},
        "customer_log_url": "https://logs.example.com/prior-run",
        "storage_cost_cents": 12.5,
        "customer_latency_metrics": {"p50_ms": 140, "p95_ms": 320},
        "recording_url": "https://recordings.example.com/prior.mp3",
        "stereo_recording_url": "https://recordings.example.com/prior-stereo.mp3",
        "recording_available": True,
        "transcript_available": True,
        "call_summary": "Prior call summary",
        "overall_score": 0.92,
        "eval_outputs": {"e1": {"score": 1.0}},
        "tool_outputs": {"t1": {"ok": True}},
        "status": CallExecution.CallStatus.COMPLETED,
    }

    call = CallExecution(**stale_fields)
    call.reset_to_default(save=False)

    # Every cleared result column must also be present in RESET_FIELDS so bulk
    # reruns using CallExecution.objects.bulk_update(..., [*RESET_FIELDS, ...])
    # persist the cleared values instead of leaving prior run columns intact.
    for field_name in (
        "error_message",
        "logs_ingested_at",
        "logs_summary",
        "customer_logs_summary",
        "customer_log_url",
        "storage_cost_cents",
        "customer_latency_metrics",
        "recording_url",
        "stereo_recording_url",
        "recording_available",
        "transcript_available",
        "call_summary",
        "overall_score",
        "eval_outputs",
        "tool_outputs",
        "status",
    ):
        assert field_name in CallExecution.RESET_FIELDS, (
            f"{field_name} missing from CallExecution.RESET_FIELDS"
        )

    assert call.error_message is None
    assert call.logs_ingested_at is None
    assert call.logs_summary is None
    assert call.customer_logs_summary is None
    assert call.customer_log_url is None
    assert call.storage_cost_cents is None
    assert call.customer_latency_metrics is None
    assert call.recording_url is None
    assert call.stereo_recording_url is None
    assert call.recording_available is False
    assert call.transcript_available is False
    assert call.call_summary is None
    assert call.overall_score is None
    assert call.eval_outputs == {}
    assert call.tool_outputs == {}
    assert call.status == CallExecution.CallStatus.PENDING
