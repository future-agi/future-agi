"""Tests for org-policy retention enforcement of eval results and simulation recordings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from ee.usage.services import data_retention_enforcement as dre
from tfc.temporal.common import registry
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules import data_retention as data_retention_sched


def test_storage_target_from_recording_url_matches_only_managed_bucket():
    assert dre.storage_target_from_recording_url(
        "s3://fi-uploads/sim/org-1/call.wav", upload_bucket="fi-uploads"
    ) == ("fi-uploads", "sim/org-1/call.wav")
    assert dre.storage_target_from_recording_url(
        "gs://fi-uploads/sim/org-1/call.wav", upload_bucket="fi-uploads"
    ) == ("fi-uploads", "sim/org-1/call.wav")
    assert dre.storage_target_from_recording_url(
        "https://storage.googleapis.com/fi-uploads/sim/org-1/call.wav",
        upload_bucket="fi-uploads",
    ) == ("fi-uploads", "sim/org-1/call.wav")
    assert dre.storage_target_from_recording_url(
        "https://fi-uploads.s3.amazonaws.com/sim/org-1/call.wav",
        upload_bucket="fi-uploads",
    ) == ("fi-uploads", "sim/org-1/call.wav")
    assert dre.storage_target_from_recording_url(
        "https://fi-uploads.s3.us-east-1.amazonaws.com/sim/org-1/call.wav",
        upload_bucket="fi-uploads",
    ) == ("fi-uploads", "sim/org-1/call.wav")
    assert dre.storage_target_from_recording_url(
        "http://localhost:9005/fi-uploads/sim/org-1/call.wav",
        upload_bucket="fi-uploads",
    ) == ("fi-uploads", "sim/org-1/call.wav")
    # External URLs, mismatched hosts, or different buckets are never touched.
    assert (
        dre.storage_target_from_recording_url(
            "https://other-provider.example/recordings/r1.wav",
            upload_bucket="fi-uploads",
        )
        is None
    )
    assert (
        dre.storage_target_from_recording_url(
            "https://attacker.example/fi-uploads/sim/org-1/call.wav",
            upload_bucket="fi-uploads",
        )
        is None
    )
    assert (
        dre.storage_target_from_recording_url(
            "https://fi-uploads.attacker.example/sim/org-1/call.wav",
            upload_bucket="fi-uploads",
        )
        is None
    )
    assert (
        dre.storage_target_from_recording_url(
            "https://storage.googleapis.com.attacker.example/fi-uploads/sim/org-1/call.wav",
            upload_bucket="fi-uploads",
        )
        is None
    )
    assert (
        dre.storage_target_from_recording_url(
            "http://attacker.example:9005/fi-uploads/sim/org-1/call.wav",
            upload_bucket="fi-uploads",
        )
        is None
    )
    assert (
        dre.storage_target_from_recording_url(
            "s3://other-bucket/sim/call.wav", upload_bucket="fi-uploads"
        )
        is None
    )


def test_active_retention_days_by_org_respects_pending_shortenings():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    rows = [
        SimpleNamespace(
            organization_id="org-active",
            data_type="eval_results",
            retention_days=90,
            pending_days=None,
            pending_effective_at=None,
        ),
        SimpleNamespace(
            organization_id="org-matured",
            data_type="eval_results",
            retention_days=90,
            pending_days=30,
            pending_effective_at=now - timedelta(minutes=5),
        ),
        SimpleNamespace(
            organization_id="org-pending",
            data_type="eval_results",
            retention_days=90,
            pending_days=30,
            pending_effective_at=now + timedelta(days=5),
        ),
    ]
    fake_qs = MagicMock()
    fake_qs.only.return_value = rows
    with (
        patch.object(
            dre.OrganizationRetentionPolicy.objects, "filter", return_value=fake_qs
        ),
        patch.object(dre, "get_effective_retention_days", return_value=None),
    ):
        windows = dre.active_retention_days_by_org("eval_results", now=now)

    assert windows == {
        "org-active": 90,
        "org-matured": 30,
        "org-pending": 90,
    }


def test_purge_expired_eval_results_soft_deletes_per_org_window():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    expired_qs = MagicMock()
    ordered_qs = MagicMock()
    ordered_qs.values_list.return_value = ["eval-1", "eval-2"]
    expired_qs.order_by.return_value = ordered_qs

    batch_qs = MagicMock()
    manager = MagicMock()
    manager.filter.side_effect = [expired_qs, batch_qs]

    soft_delete_mock = MagicMock(return_value=2)
    fake_eval_model = SimpleNamespace(no_workspace_objects=manager)

    with (
        patch.object(
            dre, "active_retention_days_by_org", return_value={"org-1": 30}
        ) as mock_windows,
        patch.dict(
            "sys.modules",
            {
                "tracer.models.observation_span": SimpleNamespace(
                    EvalLogger=fake_eval_model
                ),
                "tracer.services.eval_tasks.entries": SimpleNamespace(
                    soft_delete_eval_results=soft_delete_mock
                ),
            },
        ),
    ):
        result = dre.purge_expired_eval_results(now=now, batch_size=100)

    mock_windows.assert_called_once_with("eval_results", now=now)
    soft_delete_mock.assert_called_once_with(batch_qs)
    assert result == {"org-1": {"eval_results": 2}}


def test_purge_expired_simulation_recordings_scrubs_calls_and_snapshots():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    deleted_urls: list[str] = []

    class _FakeRow:
        def __init__(self, row_id, rec, stereo=""):
            self.id = row_id
            self.recording_url = rec
            self.stereo_recording_url = stereo
            self.saved_fields = []

        def save(self, update_fields=None):
            self.saved_fields.append(tuple(update_fields or ()))

    call_row = _FakeRow(
        "call-1", "s3://fi-uploads/sim/c1.wav", "s3://fi-uploads/sim/c1-s.wav"
    )
    snap_row = _FakeRow("snap-1", "s3://fi-uploads/sim/s1.wav", "")

    call_qs = MagicMock()
    call_qs.order_by.return_value = [call_row]
    update_qs = MagicMock()
    call_manager = MagicMock()
    call_manager.filter.side_effect = [call_qs, update_qs]

    snap_qs = MagicMock()
    snap_qs.order_by.return_value = [snap_row]
    snap_manager = MagicMock()
    snap_manager.filter.return_value = snap_qs

    fake_models = SimpleNamespace(
        CallExecution=SimpleNamespace(no_workspace_objects=call_manager),
        CallExecutionSnapshot=SimpleNamespace(no_workspace_objects=snap_manager),
    )

    with (
        patch.object(dre, "active_retention_days_by_org", return_value={"org-1": 14}),
        patch.dict("sys.modules", {"simulate.models.test_execution": fake_models}),
    ):
        result = dre.purge_expired_simulation_recordings(
            now=now, batch_size=100, delete_object_fn=deleted_urls.append
        )

    assert result == {"org-1": {"scrubbed_rows": 2, "deleted_objects": 3}}
    assert deleted_urls == [
        "s3://fi-uploads/sim/c1.wav",
        "s3://fi-uploads/sim/c1-s.wav",
        "s3://fi-uploads/sim/s1.wav",
    ]
    assert call_row.recording_url == ""
    assert call_row.stereo_recording_url == ""
    assert snap_row.recording_url == ""
    update_qs.update.assert_called_once_with(recording_available=False)


def test_retention_schedules_registered_and_activity_callable():
    schedule_ids = [s.schedule_id for s in ALL_SCHEDULES]
    assert "agentcc-log-retention" in schedule_ids
    assert "org-data-retention-enforcement" in schedule_ids
    assert (
        "tfc.temporal.schedules.agentcc_retention" in registry.TEMPORAL_ACTIVITY_MODULES
    )
    assert "tfc.temporal.schedules.data_retention" in registry.TEMPORAL_ACTIVITY_MODULES

    expected = {
        "eval_results": {"org-1": {"eval_results": 4}},
        "simulation_recordings": {"org-1": {"scrubbed_rows": 2, "deleted_objects": 2}},
    }
    with patch.object(dre, "enforce_org_data_retention", return_value=expected):
        out = data_retention_sched.enforce_org_data_retention_activity._original_func()
    assert out == expected
