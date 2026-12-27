"""Bounded TTL cleanup for unused hosted harness bundle uploads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.utils import timezone
from minio.error import S3Error

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.services.harness_bundle_upload import (
    _BUNDLE_CLEANUP_CURSOR_CACHE_KEY,
    _BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY,
    _index_key,
    cleanup_unused_uploaded_bundles,
)
from simulate.tasks.harness_bundle_upload import (
    cleanup_unused_uploaded_bundles as cleanup_task,
)


@pytest.fixture(autouse=True)
def _reset_bundle_cleanup_state():
    """No saved cursor, and a clean-up that has been running since long before every
    upload in these tests."""
    cache.delete(_BUNDLE_CLEANUP_CURSOR_CACHE_KEY)
    cache.set(
        _BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY,
        datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
        timeout=None,
    )
    yield
    cache.delete(_BUNDLE_CLEANUP_CURSOR_CACHE_KEY)
    cache.delete(_BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY)


UPLOAD_BUCKET = "fi-uploads"
PRIVATE_BUCKET = "fi-uploads-private"


@pytest.fixture(autouse=True)
def _two_buckets(settings):
    """A private bucket separate from the upload bucket, as on a bundled install."""
    settings.UPLOAD_BUCKET_NAME = UPLOAD_BUCKET
    settings.PRIVATE_STORAGE_BUCKET = PRIVATE_BUCKET


class _FakeStorageClient:
    """``entries`` are in the private bucket, where index objects are written now;
    ``legacy_entries`` are in the upload bucket, written before it existed."""

    def __init__(
        self,
        entries: list[tuple[str, datetime]],
        *,
        fail_keys=None,
        legacy_entries: list[tuple[str, datetime]] | None = None,
    ):
        self.buckets: dict[str, dict[str, datetime]] = {
            PRIVATE_BUCKET: dict(entries),
            UPLOAD_BUCKET: dict(legacy_entries or ()),
        }
        self.removed: list[str] = []
        self.removed_from: list[tuple[str, str]] = []
        self.fail_keys = set(fail_keys or ())

    @property
    def entries(self) -> dict[str, datetime]:
        merged: dict[str, datetime] = {}
        for bucket_entries in self.buckets.values():
            merged.update(bucket_entries)
        return merged

    def list_objects(self, bucket_name, prefix="", recursive=True, start_after=None):
        return [
            SimpleNamespace(object_name=key, last_modified=ts)
            for key, ts in sorted(self.buckets.get(bucket_name, {}).items())
            if key.startswith(prefix) and (start_after is None or key > start_after)
        ]

    def remove_object(self, bucket_name, object_name):
        if object_name in self.fail_keys:
            raise S3Error(
                code="InternalError",
                message="boom",
                resource=object_name,
                request_id="req",
                host_id="host",
                response=None,
            )
        bucket_entries = self.buckets.get(bucket_name, {})
        if object_name not in bucket_entries:
            raise S3Error(
                code="NoSuchKey",
                message="missing",
                resource=object_name,
                request_id="req",
                host_id="host",
                response=None,
            )
        del bucket_entries[object_name]
        self.removed.append(object_name)
        self.removed_from.append((bucket_name, object_name))


@pytest.mark.django_db
class TestCleanupUnusedUploadedBundles:
    def test_deletes_expired_unused_and_keeps_fresh_and_referenced(
        self, organization, workspace
    ):
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        expired_unused_id = str(uuid4())
        expired_referenced_id = str(uuid4())
        fresh_unused_id = str(uuid4())

        HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid4(),
            idempotency_key=f"bundle-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}",
            schema_version="1",
            payload={
                "source": {
                    "kind": "bundle",
                    "bundle_artifact_id": expired_referenced_id,
                }
            },
            seed=1,
            scenario_count=1,
            artifact_level="minimal",
            max_artifact_bytes=1024,
            deadline_at=timezone.now(),
        )

        expired_unused_key = _index_key(
            organization.id, workspace.id, expired_unused_id
        )
        expired_referenced_key = _index_key(
            organization.id, workspace.id, expired_referenced_id
        )
        fresh_unused_key = _index_key(organization.id, workspace.id, fresh_unused_id)
        fake = _FakeStorageClient(
            [
                (expired_unused_key, now - timedelta(hours=48)),
                (expired_referenced_key, now - timedelta(hours=48)),
                (fresh_unused_key, now - timedelta(hours=1)),
            ]
        )

        with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
            stats = cleanup_unused_uploaded_bundles(ttl_seconds=24 * 60 * 60, now=now)

        assert stats == {
            "scanned": 3,
            "expired": 2,
            "kept_referenced": 1,
            "deleted": 1,
            "errors": 0,
        }
        assert fake.removed == [expired_unused_key]
        assert set(fake.entries) == {expired_referenced_key, fresh_unused_key}

    def test_respects_max_scanned_and_max_deleted_bounds(self, organization, workspace):
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        keys = [
            _index_key(organization.id, workspace.id, str(uuid4())) for _ in range(5)
        ]
        fake = _FakeStorageClient([(k, now - timedelta(days=3)) for k in keys])

        with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
            stats = cleanup_unused_uploaded_bundles(
                ttl_seconds=3600, max_scanned=4, max_deleted=2, now=now
            )

        assert stats == {
            "scanned": 4,
            "expired": 4,
            "kept_referenced": 0,
            "deleted": 2,
            "errors": 0,
        }
        assert len(fake.removed) == 2
        assert len(fake.entries) == 3

    def test_handles_delete_error_and_continues(self, organization, workspace):
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        failing_key = _index_key(organization.id, workspace.id, str(uuid4()))
        ok_key = _index_key(organization.id, workspace.id, str(uuid4()))
        fake = _FakeStorageClient(
            [
                (failing_key, now - timedelta(days=2)),
                (ok_key, now - timedelta(days=2)),
            ],
            fail_keys={failing_key},
        )

        with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
            stats = cleanup_unused_uploaded_bundles(ttl_seconds=3600, now=now)

        assert stats == {
            "scanned": 2,
            "expired": 2,
            "kept_referenced": 0,
            "deleted": 1,
            "errors": 1,
        }
        assert fake.removed == [ok_key]
        assert set(fake.entries) == {failing_key}

    def test_preserves_version_referenced_and_soft_deleted_job_bundles(
        self, organization, workspace
    ):
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        version_ref_id = str(uuid4())
        soft_deleted_job_ref_id = str(uuid4())
        unused_id = str(uuid4())

        agent_def = AgentDefinition.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_name="Bundle Cleanup Agent",
            inbound=False,
            description="Test agent for bundle cleanup",
        )
        agent_ver = AgentVersion.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_definition=agent_def,
            version_number=1,
            description="v1",
            commit_message="",
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_definition=agent_def,
            agent_version=agent_ver,
            hash=f"sha256:{'a' * 64}",
            source_kind=HarnessAgentVersionRuntime.SourceKind.BUNDLE,
            source={"kind": "bundle", "bundle_artifact_id": version_ref_id},
            trigger=HarnessAgentVersionRuntime.Trigger.UPLOAD,
        )
        HostedHarnessJob.all_objects.create(
            organization=organization,
            workspace=workspace,
            deleted=True,
            run_id=uuid4(),
            idempotency_key=f"bundle-del-{uuid4().hex}",
            request_digest=f"sha256:{uuid4().hex}",
            schema_version="1",
            payload={
                "source": {
                    "kind": "bundle",
                    "bundle_artifact_id": soft_deleted_job_ref_id,
                }
            },
            seed=1,
            scenario_count=1,
            artifact_level="minimal",
            max_artifact_bytes=1024,
            deadline_at=timezone.now(),
        )

        old = now - timedelta(hours=72)
        version_key = _index_key(organization.id, workspace.id, version_ref_id)
        soft_deleted_key = _index_key(
            organization.id, workspace.id, soft_deleted_job_ref_id
        )
        unused_key = _index_key(organization.id, workspace.id, unused_id)
        fake = _FakeStorageClient(
            [
                (version_key, old),
                (soft_deleted_key, old),
                (unused_key, old),
            ]
        )

        with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
            stats = cleanup_unused_uploaded_bundles(ttl_seconds=24 * 60 * 60, now=now)

        assert stats == {
            "scanned": 3,
            "expired": 3,
            "kept_referenced": 2,
            "deleted": 1,
            "errors": 0,
        }
        assert fake.removed == [unused_key]
        assert set(fake.entries) == {version_key, soft_deleted_key}

    def test_cursor_advances_and_wraps_past_leading_unremovable_keys(
        self, organization, workspace
    ):
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old = now - timedelta(hours=72)
        # Leading malformed keys ('!' < '0') always sort before valid UUID keys.
        leading_1 = "harness-bundle-uploads/!malformed-1.tar.gz"
        leading_2 = "harness-bundle-uploads/!malformed-2.tar.gz"
        tail_key = _index_key(organization.id, workspace.id, str(uuid4()))
        fake = _FakeStorageClient(
            [
                (leading_1, old),
                (leading_2, old),
                (tail_key, old),
            ]
        )

        with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
            # Run 1 scans only the 2 leading malformed keys and persists cursor.
            first = cleanup_unused_uploaded_bundles(
                ttl_seconds=3600, max_scanned=2, max_deleted=10, now=now
            )
            # Run 2 resumes past the leading keys, deletes tail_key, and wraps around.
            second = cleanup_unused_uploaded_bundles(
                ttl_seconds=3600, max_scanned=2, max_deleted=10, now=now
            )

        assert first == {
            "scanned": 2,
            "expired": 0,
            "kept_referenced": 0,
            "deleted": 0,
            "errors": 0,
        }
        assert second == {
            "scanned": 2,
            "expired": 1,
            "kept_referenced": 0,
            "deleted": 1,
            "errors": 0,
        }
        assert fake.removed == [tail_key]
        assert set(fake.entries) == {leading_1, leading_2}


@pytest.mark.django_db
def test_cleans_index_objects_in_both_buckets_as_one_listing(organization, workspace):
    """New index objects are in the private bucket and older ones in the upload
    bucket; both are found, counted once each, and removed where they are."""
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    old = now - timedelta(days=3)
    new_key = _index_key(organization.id, workspace.id, str(uuid4()))
    legacy_key = _index_key(organization.id, workspace.id, str(uuid4()))
    both_key = _index_key(organization.id, workspace.id, str(uuid4()))
    fresh_copy_key = _index_key(organization.id, workspace.id, str(uuid4()))
    fake = _FakeStorageClient(
        [(new_key, old), (both_key, old), (fresh_copy_key, now)],
        legacy_entries=[
            (legacy_key, old),
            (both_key, old),
            (fresh_copy_key, old),
        ],
    )

    with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
        stats = cleanup_unused_uploaded_bundles(ttl_seconds=3600, now=now)

    assert stats == {
        "scanned": 4,
        "expired": 3,
        "kept_referenced": 0,
        "deleted": 3,
        "errors": 0,
    }
    assert sorted(fake.removed_from) == sorted(
        [
            (PRIVATE_BUCKET, new_key),
            (UPLOAD_BUCKET, legacy_key),
            (PRIVATE_BUCKET, both_key),
            (UPLOAD_BUCKET, both_key),
        ]
    )
    # A key whose newest copy is fresh is kept in both buckets.
    assert fake.buckets[PRIVATE_BUCKET] == {fresh_copy_key: now}
    assert fake.buckets[UPLOAD_BUCKET] == {fresh_copy_key: old}


@pytest.mark.django_db
def test_unused_upload_is_kept_for_thirty_days_by_default(organization, workspace):
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    recent_key = _index_key(organization.id, workspace.id, str(uuid4()))
    expired_key = _index_key(organization.id, workspace.id, str(uuid4()))
    fake = _FakeStorageClient(
        [
            (recent_key, now - timedelta(days=29)),
            (expired_key, now - timedelta(days=31)),
        ]
    )

    with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
        cleanup_unused_uploaded_bundles(now=now)

    assert fake.removed == [expired_key]
    assert set(fake.entries) == {recent_key}


@pytest.mark.django_db
@pytest.mark.parametrize("stored", [None, "not a date"])
def test_uploads_made_before_the_first_run_are_never_removed(
    organization, workspace, stored
):
    """An install that upgrades has unused uploads older than any limit. Neither the
    first run nor a later one removes them; later uploads expire as usual."""
    cache.delete(_BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY)
    if stored is not None:
        cache.set(_BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY, stored, timeout=None)
    first_run = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    before_key = _index_key(organization.id, workspace.id, str(uuid4()))
    after_key = _index_key(organization.id, workspace.id, str(uuid4()))
    fake = _FakeStorageClient(
        [(before_key, first_run - timedelta(days=90))],
    )

    with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
        first = cleanup_unused_uploaded_bundles(now=first_run)
        assert first["deleted"] == 0
        assert set(fake.entries) == {before_key}

        fake.buckets[PRIVATE_BUCKET][after_key] = first_run + timedelta(hours=1)
        cleanup_unused_uploaded_bundles(now=first_run + timedelta(days=40))

    assert fake.removed == [after_key]
    assert set(fake.entries) == {before_key}


def test_ignores_malformed_keys_and_handles_missing_bucket():
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    old = now - timedelta(days=2)
    fake = _FakeStorageClient(
        [
            ("harness-bundle-uploads/not-a-uuid/none/bad.tar.gz", old),
            ("harness-bundle-uploads/too-short.tar.gz", old),
        ]
    )
    with patch("tfc.utils.storage_client.get_storage_client", return_value=fake):
        stats = cleanup_unused_uploaded_bundles(ttl_seconds=3600, now=now)
    assert stats == {
        "scanned": 2,
        "expired": 0,
        "kept_referenced": 0,
        "deleted": 0,
        "errors": 0,
    }

    class _MissingBucketClient:
        def list_objects(
            self, bucket_name, prefix="", recursive=True, start_after=None
        ):
            raise S3Error(
                code="NoSuchBucket",
                message="missing",
                resource=prefix,
                request_id="req",
                host_id="host",
                response=None,
            )

    with patch(
        "tfc.utils.storage_client.get_storage_client",
        return_value=_MissingBucketClient(),
    ):
        missing_stats = cleanup_unused_uploaded_bundles(ttl_seconds=3600, now=now)
    assert missing_stats == {
        "scanned": 0,
        "expired": 0,
        "kept_referenced": 0,
        "deleted": 0,
        "errors": 0,
    }


def test_negative_ttl_raises_value_error():
    with pytest.raises(ValueError, match="non-negative"):
        cleanup_unused_uploaded_bundles(ttl_seconds=-1)


def test_task_wrapper_delegates_to_service(monkeypatch):
    # The activity wrapper recycles DB connections; after a DB test in the same
    # worker that would touch the blocked test connection.
    monkeypatch.setattr(
        "tfc.temporal.drop_in.decorator.close_old_connections", lambda: None
    )
    expected = {
        "scanned": 1,
        "expired": 1,
        "kept_referenced": 0,
        "deleted": 1,
        "errors": 0,
    }
    with patch(
        "simulate.services.harness_bundle_upload.cleanup_unused_uploaded_bundles",
        return_value=expected,
    ) as mocked:
        result = cleanup_task()
    assert result == expected
    mocked.assert_called_once_with()


def test_cleanup_unused_uploaded_bundles_registered_and_scheduled():
    import simulate.tasks as simulate_tasks
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    assert hasattr(simulate_tasks, "cleanup_unused_uploaded_bundles")
    assert "simulate.tasks.harness_bundle_upload" in registry.TEMPORAL_ACTIVITY_MODULES

    default_activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS["cleanup_unused_uploaded_bundles"] in default_activities

    matching = [
        cfg
        for cfg in SIMULATE_SCHEDULES
        if cfg.schedule_id == "cleanup-unused-uploaded-bundles"
    ]
    assert len(matching) == 1
    cfg = matching[0]
    assert cfg.activity_name == "cleanup_unused_uploaded_bundles"
    assert cfg.queue == "default"
    assert cfg.interval_seconds == 3600
    assert any(item.schedule_id == cfg.schedule_id for item in ALL_SCHEDULES)
