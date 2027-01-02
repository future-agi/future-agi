"""Tests for org-policy retention enforcement of eval results and simulation recordings."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from minio.error import S3Error

from ee.usage.services import data_retention_enforcement as dre
from tfc.temporal.common import registry
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules import data_retention as data_retention_sched


@pytest.fixture(autouse=True)
def _deletion_is_turned_on(settings):
    """These tests are about what goes then. Off: test_retention_counts_before_it_deletes."""
    settings.RETENTION_DELETES_DATA = True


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
            days_saved_at=now,
        ),
        SimpleNamespace(
            organization_id="org-matured",
            data_type="eval_results",
            retention_days=90,
            pending_days=30,
            pending_effective_at=now - timedelta(minutes=5),
            days_saved_at=now,
        ),
        SimpleNamespace(
            organization_id="org-pending",
            data_type="eval_results",
            retention_days=90,
            pending_days=30,
            pending_effective_at=now + timedelta(days=5),
            days_saved_at=now,
        ),
    ]
    fake_qs = MagicMock()
    fake_qs.only.return_value = rows
    with (
        patch.object(dre, "saved_retention_is_enforced", return_value=True),
        patch.object(dre, "plan_windows_enforced", return_value=False),
        patch.object(
            dre.OrganizationRetentionPolicy.objects, "filter", return_value=fake_qs
        ),
        patch.object(dre, "plan_entitlement_retention_days_by_org", return_value={}),
        patch.object(dre, "get_effective_retention_days", return_value=None),
    ):
        windows = dre.active_retention_days_by_org("eval_results", now=now)

    assert windows == {
        "org-active": 90,
        "org-matured": 30,
        "org-pending": 90,
    }


def test_active_retention_days_by_org_takes_the_shorter_window():
    """The enforced policy window and the PlanEntitlement one: the shorter counts.
    An organization whose saved row is not enforced has no window by it."""
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    rows = [
        SimpleNamespace(
            organization_id="org-policy",
            data_type="eval_results",
            retention_days=90,
            pending_days=None,
            pending_effective_at=None,
            days_saved_at=now,
        ),
        SimpleNamespace(
            organization_id="org-both",
            data_type="eval_results",
            retention_days=90,
            pending_days=None,
            pending_effective_at=None,
            days_saved_at=now,
        ),
        SimpleNamespace(
            organization_id="org-not-enforced",
            data_type="eval_results",
            retention_days=90,
            pending_days=None,
            pending_effective_at=None,
            days_saved_at=None,
        ),
    ]
    fake_qs = MagicMock()
    fake_qs.only.return_value = rows
    policy_days = {"org-policy": 90, "org-both": 90, "org-not-enforced": None}
    with (
        patch.object(dre, "saved_retention_is_enforced", return_value=True),
        patch.object(dre, "plan_windows_enforced", return_value=True),
        patch.object(
            dre,
            "_days_are_in_force",
            side_effect=lambda row: row.days_saved_at is not None,
        ),
        patch.object(
            dre.OrganizationRetentionPolicy.objects, "filter", return_value=fake_qs
        ),
        patch.object(
            dre,
            "plan_entitlement_retention_days_by_org",
            return_value={"org-both": 30, "org-plan": 180},
        ),
        patch.object(
            dre,
            "get_effective_retention_days",
            side_effect=lambda org_id, _data_type, **_: policy_days[org_id],
        ),
    ):
        windows = dre.active_retention_days_by_org("eval_results", now=now)

    assert windows == {"org-policy": 90, "org-both": 30, "org-plan": 180}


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

    mock_windows.assert_called_once_with("eval_results", now=now, failed=set())
    soft_delete_mock.assert_called_once_with(batch_qs)
    assert result == {"org-1": {"eval_results": 2}}


def test_purge_expired_simulation_recordings_scrubs_calls_and_snapshots():
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    deleted_urls: list[str] = []

    class _FakeRow:
        def __init__(self, row_id, rec, stereo=""):
            self.id = row_id
            self.created_at = now - timedelta(days=30)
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


def test_delete_managed_recording_object_refuses_foreign_and_unowned_bucket_keys():
    bucket = "fi-uploads"
    storage_client = MagicMock()

    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", bucket),
        patch(
            "tfc.utils.storage_client.get_storage_client", return_value=storage_client
        ),
    ):
        # Foreign non-recording bucket key (e.g. another org dataset asset)
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/datasets/org-b-0000/rows/abc/photo.png",
                org_id="org-a",
                call_id="call-1",
            )
            is False
        )
        # Another org ALK recording prefix
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/org-b-0000/call-b/combined/abc.wav",
                org_id="org-a",
                call_id="call-1",
            )
            is False
        )
        # Another org hosted-harness recording prefix
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/alk-harness/org-b-0000/job-b/deadbeef",
                org_id="org-a",
                call_id="call-1",
            )
            is False
        )
        # A recording kept for another call, whatever this call's record names
        other_call_key = "alk-sim/recordings/other-call/combined/abc.wav"
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/{other_call_key}",
                org_id="org-a",
                call_id="call-1",
                call_metadata={
                    "alk_recording_artifacts": {
                        "combined": {"object_key": other_call_key}
                    }
                },
            )
            is False
        )
        # Different call in the same org without artifact metadata match
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/org-a/other-call/combined/abc.wav",
                org_id="org-a",
                call_id="call-1",
            )
            is False
        )
        # Another call's rehosted provider recording, even under this org's id
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/call-recordings/org-a/vapi/other-call/recording.wav",
                org_id="org-a",
                call_id="call-1",
            )
            is False
        )
        # Path traversal attempt under s3://
        assert (
            dre.delete_managed_recording_object(
                f"s3://{bucket}/alk-sim/recordings/org-a/call-1/../../../datasets/org-b-0000/rows/abc/photo.png",
                org_id="org-a",
                call_id="call-1",
            )
            is False
        )
        # Missing ownership context fails closed
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/org-a/call-1/combined/abc.wav",
            )
            is False
        )
        storage_client.remove_object.assert_not_called()

        # Genuine owned ALK org/call prefix IS deleted
        owned_alk_key = "alk-sim/recordings/org-a/call-1/combined/sha256hex.wav"
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/{owned_alk_key}",
                org_id="org-a",
                call_id="call-1",
            )
            is True
        )
        # Genuine owned hosted-harness org prefix IS deleted
        owned_harness_key = "alk-harness/org-a/job-9/sha256hex"
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/{owned_harness_key}",
                org_id="org-a",
                call_id="call-1",
            )
            is True
        )
        # Genuine legacy ALK artifact recorded in server-owned alk_recording_artifacts IS deleted
        legacy_alk_key = "alk-sim/recordings/call-1/stereo/legacysha.wav"
        assert (
            dre.delete_managed_recording_object(
                f"https://storage.googleapis.com/{bucket}/{legacy_alk_key}",
                org_id="org-a",
                call_id="call-1",
                call_metadata={
                    "alk_recording_artifacts": {
                        "stereo": {"object_key": legacy_alk_key}
                    }
                },
            )
            is True
        )
        # This call's rehosted provider recording IS deleted, whichever project or
        # placeholder its second segment names
        rehosted_keys = [
            "call-recordings/project-1/vapi/call-1/vapi-id-recording.wav",
            "call-recordings/unknown-project/bland/call-1/recording.mp3",
        ]
        for rehosted_key in rehosted_keys:
            assert (
                dre.delete_managed_recording_object(
                    f"https://storage.googleapis.com/{bucket}/{rehosted_key}",
                    org_id="org-a",
                    call_id="call-1",
                )
                is True
            )

    assert [c.args for c in storage_client.remove_object.call_args_list] == [
        (bucket, owned_alk_key),
        (bucket, owned_harness_key),
        (bucket, legacy_alk_key),
        *((bucket, rehosted_key) for rehosted_key in rehosted_keys),
    ]


def test_scrub_expired_recording_urls_enforces_cross_org_key_ownership():
    bucket = "fi-uploads"
    storage_client = MagicMock()
    cutoff = datetime(2026, 12, 1, tzinfo=UTC)

    class _FakeCall:
        def __init__(self, row_id, rec, stereo="", metadata=None):
            self.id = row_id
            self.created_at = cutoff - timedelta(days=1)
            self.recording_url = rec
            self.stereo_recording_url = stereo
            self.call_metadata = metadata or {}
            self.saved_fields = []

        def save(self, update_fields=None):
            self.saved_fields.append(tuple(update_fields or ()))

    owned_key = "alk-sim/recordings/org-a/call-owned/combined/abc.wav"
    artifact_key = "alk-sim/recordings/call-owned/stereo/def.wav"
    foreign_urls = (
        f"https://storage.googleapis.com/{bucket}/datasets/org-b-0000/rows/abc/photo.png",
        f"https://storage.googleapis.com/{bucket}/alk-sim/recordings/org-b-0000/call-b/combined/x.wav",
    )
    foreign_row = _FakeCall("call-attacker", *foreign_urls)
    external_row = _FakeCall(
        "call-external", "https://provider.example/recordings/r1.wav"
    )
    owned_row = _FakeCall(
        "call-owned",
        f"https://storage.googleapis.com/{bucket}/{owned_key}",
        f"https://storage.googleapis.com/{bucket}/{artifact_key}",
        metadata={
            "alk_recording_artifacts": {
                "stereo": {"object_key": artifact_key},
            }
        },
    )

    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", bucket),
        patch(
            "tfc.utils.storage_client.get_storage_client", return_value=storage_client
        ),
    ):
        res = dre.scrub_expired_recording_urls(
            [foreign_row, owned_row, external_row],
            delete_object_fn=dre.delete_managed_recording_object,
            org_id="org-a",
            cutoff=cutoff,
        )

    # ONLY owned recording objects are deleted. A link into our bucket whose object
    # was refused stays; a link to somebody else's storage is cleared.
    assert res == {"scrubbed_rows": 2, "deleted_objects": 2, "kept_objects": 2}
    assert (
        foreign_row.recording_url,
        foreign_row.stereo_recording_url,
    ) == foreign_urls
    assert foreign_row.saved_fields == []
    assert external_row.recording_url == ""
    assert owned_row.recording_url == ""
    assert owned_row.stereo_recording_url == ""
    assert [c.args for c in storage_client.remove_object.call_args_list] == [
        (bucket, owned_key),
        (bucket, artifact_key),
    ]


@pytest.mark.parametrize(
    "url, ours",
    [
        ("s3://fi-uploads/sim/call.wav", True),
        ("gs://fi-uploads/sim/call.wav?x=1", True),
        ("s3://other-bucket/sim/call.wav", False),
        ("https://storage.googleapis.com/fi-uploads/sim/call.wav?X-Sig=1", True),
        ("https://fi-uploads.s3.us-east-1.amazonaws.com/sim/a%2Fb.wav", True),
        ("https://attacker.example/fi-uploads/sim/call.wav", False),
        ("https://provider.example/recordings/r1.wav", False),
    ],
)
def test_own_bucket_urls_are_recognised_even_when_no_key_is_read(url, ours):
    with patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", "fi-uploads"):
        assert dre.is_own_bucket_recording_url(url) is ours


@pytest.mark.parametrize(
    "code, cleared", [("NoSuchKey", True), ("NoSuchBucket", False)]
)
def test_link_is_cleared_for_a_missing_object_but_not_for_a_missing_bucket(
    code, cleared
):
    """An object that is gone leaves a dead link to clear. A missing bucket means a
    wrong storage setting, so nothing says the file is gone and the link stays."""
    bucket = "fi-uploads"
    url = f"https://storage.googleapis.com/{bucket}/alk-harness/org-a/job-9/sha256hex"
    cutoff = datetime(2026, 12, 1, tzinfo=UTC)
    row = SimpleNamespace(
        id="call-1",
        created_at=cutoff - timedelta(days=1),
        recording_url=url,
        save=MagicMock(),
    )
    storage_client = MagicMock()
    storage_client.remove_object.side_effect = S3Error(
        MagicMock(), code, "synthetic", "", "", ""
    )

    with (
        patch("tfc.settings.settings.UPLOAD_BUCKET_NAME", bucket),
        patch(
            "tfc.utils.storage_client.get_storage_client", return_value=storage_client
        ),
    ):
        res = dre.scrub_expired_recording_urls(
            [row],
            delete_object_fn=dre.delete_managed_recording_object,
            org_id="org-a",
            cutoff=cutoff,
        )

    assert row.recording_url == ("" if cleared else url)
    assert res.get("failed_objects", 0) == (0 if cleared else 1)
