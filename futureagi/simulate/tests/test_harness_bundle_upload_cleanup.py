"""Bounded TTL cleanup for unused hosted harness bundle uploads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from minio.error import S3Error

from simulate.models import HostedHarnessJob
from simulate.services.harness_bundle_upload import (
    _index_key,
    cleanup_unused_uploaded_bundles,
)
from simulate.tasks.harness_bundle_upload import (
    cleanup_unused_uploaded_bundles as cleanup_task,
)


class _FakeStorageClient:
    def __init__(self, entries: list[tuple[str, datetime]], *, fail_keys=None):
        self.entries = dict(entries)
        self.removed: list[str] = []
        self.fail_keys = set(fail_keys or ())

    def list_objects(self, bucket_name, prefix="", recursive=True):
        return [
            SimpleNamespace(object_name=key, last_modified=ts)
            for key, ts in list(self.entries.items())
            if key.startswith(prefix)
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
        if object_name not in self.entries:
            raise S3Error(
                code="NoSuchKey",
                message="missing",
                resource=object_name,
                request_id="req",
                host_id="host",
                response=None,
            )
        del self.entries[object_name]
        self.removed.append(object_name)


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
        def list_objects(self, bucket_name, prefix="", recursive=True):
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


def test_task_wrapper_delegates_to_service():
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
