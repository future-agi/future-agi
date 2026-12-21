"""Unit tests for the dedicated private object-storage facade and startup helpers."""

from __future__ import annotations

import gzip
import importlib
import io
import json
import sys
import tarfile
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from minio.error import S3Error

from tfc.utils import private_storage, storage_client


def _s3_error(code: str, resource: str = "key") -> S3Error:
    return S3Error(None, code, f"error: {code}", resource, "req-1", "host-1")


@pytest.fixture(autouse=True)
def _clean_private_storage_state(monkeypatch):
    private_storage.reset_private_storage_state()
    storage_client._checked_bucket_policies.clear()
    monkeypatch.delenv("PRIVATE_STORAGE_BUCKET", raising=False)
    monkeypatch.delenv("PRIVATE_STORAGE_LEGACY_FALLBACK", raising=False)
    monkeypatch.delenv("ALLOW_INSECURE_GCS_SINGLE_BUCKET", raising=False)
    yield
    private_storage.reset_private_storage_state()
    storage_client._checked_bucket_policies.clear()


class TestResolvePrivateBucket:
    def test_explicit_private_bucket_wins(self, settings, monkeypatch):
        settings.UPLOAD_BUCKET_NAME = "fi-content"
        settings.PRIVATE_STORAGE_BUCKET = "fi-content-private"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        assert private_storage.resolve_private_bucket() == "fi-content-private"

    def test_rejects_private_bucket_equal_to_upload_bucket_case_insensitive(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "Fi-Content"
        settings.PRIVATE_STORAGE_BUCKET = "fi-content"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        with pytest.raises(
            private_storage.PrivateStorageConfigurationError,
            match="must differ from UPLOAD_BUCKET_NAME",
        ):
            private_storage.resolve_private_bucket()

    def test_bundled_minio_defaults_to_futureagi_private(self, settings, monkeypatch):
        settings.UPLOAD_BUCKET_NAME = "futureagi"
        settings.PRIVATE_STORAGE_BUCKET = ""
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

        assert private_storage.resolve_private_bucket() == "futureagi-private"

    def test_bundled_minio_avoids_collision_if_upload_bucket_is_futureagi_private(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "futureagi-private"
        settings.PRIVATE_STORAGE_BUCKET = ""
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

        assert private_storage.resolve_private_bucket() == "futureagi-private-private"

    @pytest.mark.parametrize(
        ("backend", "bundled"),
        [("s3", False), ("s3", True), ("minio", False)],
        ids=["s3-unbundled", "s3-with-compose-storage-bundled", "minio-external"],
    )
    def test_external_s3_or_minio_unset_falls_back_with_one_error_log(
        self, settings, monkeypatch, backend, bundled
    ):
        settings.UPLOAD_BUCKET_NAME = "fi-content"
        settings.PRIVATE_STORAGE_BUCKET = ""
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", backend)
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", bundled)

        with patch.object(private_storage.logger, "error") as log_error:
            assert private_storage.resolve_private_bucket() == "fi-content"
            assert private_storage.resolve_private_bucket() == "fi-content"

        log_error.assert_called_once()
        assert log_error.call_args.args[0] == "private_storage_bucket_unset_deprecated"

    @pytest.mark.parametrize("bundled", [False, True], ids=["unbundled", "bundled"])
    def test_external_gcs_unset_falls_back_with_one_error_log(
        self, settings, monkeypatch, bundled
    ):
        settings.UPLOAD_BUCKET_NAME = "futureagi-eu-uploads"
        settings.PRIVATE_STORAGE_BUCKET = ""
        settings.ALLOW_INSECURE_GCS_SINGLE_BUCKET = False
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", bundled)

        with patch.object(private_storage.logger, "error") as log_error:
            assert private_storage.resolve_private_bucket() == "futureagi-eu-uploads"
            assert private_storage.resolve_private_bucket() == "futureagi-eu-uploads"

        log_error.assert_called_once()
        assert log_error.call_args.args[0] == "private_storage_bucket_unset_deprecated"
        assert log_error.call_args.kwargs["backend"] == "gcs"

    def test_external_gcs_unset_put_and_get_use_upload_bucket(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "futureagi-eu-uploads"
        settings.PRIVATE_STORAGE_BUCKET = ""
        settings.ALLOW_INSECURE_GCS_SINGLE_BUCKET = False
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)
        client = MagicMock()
        key = f"{storage_client.PRIVATE_PREFIXES[0]}org/doc.bin"

        bucket = private_storage.put_private_object(
            key, io.BytesIO(b"data"), 4, client=client
        )
        private_storage.get_private_object(key, client=client)

        assert bucket == "futureagi-eu-uploads"
        assert client.put_object.call_args.kwargs["bucket_name"] == bucket
        client.get_object.assert_called_once_with("futureagi-eu-uploads", key)
        client.bucket_exists.assert_not_called()

    def test_explicit_gcs_private_bucket_equal_to_upload_bucket_still_raises(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "futureagi-eu-uploads"
        settings.PRIVATE_STORAGE_BUCKET = "futureagi-eu-uploads"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        with pytest.raises(
            private_storage.PrivateStorageConfigurationError,
            match="must differ from UPLOAD_BUCKET_NAME",
        ):
            private_storage.resolve_private_bucket()

    def test_external_gcs_break_glass_allows_fallback_with_error_log(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "futureagi-eu-uploads"
        settings.PRIVATE_STORAGE_BUCKET = ""
        settings.ALLOW_INSECURE_GCS_SINGLE_BUCKET = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        with patch.object(private_storage.logger, "error") as log_error:
            assert private_storage.resolve_private_bucket() == "futureagi-eu-uploads"
            assert private_storage.resolve_private_bucket() == "futureagi-eu-uploads"

        log_error.assert_called_once()
        assert (
            log_error.call_args.args[0] == "private_storage_insecure_gcs_single_bucket"
        )


class TestEnsurePrivateBucket:
    def test_creates_bucket_without_anonymous_policy(self, monkeypatch):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        client = MagicMock()
        client.bucket_exists.return_value = False

        storage_client.ensure_private_bucket(
            client, "futureagi-private", upload_bucket="futureagi"
        )

        client.make_bucket.assert_called_once_with("futureagi-private")
        client.set_bucket_policy.assert_not_called()

    def test_strips_accidental_anonymous_allow_on_bundled_minio(self, monkeypatch):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        client = MagicMock()
        client.bucket_exists.return_value = True
        client.get_bucket_policy.return_value = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::futureagi-private/*"],
                    }
                ],
            }
        )

        storage_client.ensure_private_bucket(
            client, "futureagi-private", upload_bucket="futureagi"
        )

        client.delete_bucket_policy.assert_called_once_with("futureagi-private")

    def test_gcs_is_a_noop(self, monkeypatch):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        client = MagicMock()

        storage_client.ensure_private_bucket(
            client, "futureagi-eu-private", upload_bucket="futureagi-eu-uploads"
        )

        client.bucket_exists.assert_not_called()
        client.make_bucket.assert_not_called()

    def test_s3_access_denied_on_bucket_exists_does_not_fail(self, monkeypatch):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)
        client = MagicMock()
        client.bucket_exists.side_effect = _s3_error("AccessDenied")

        storage_client.ensure_private_bucket(
            client, "fi-content-private", upload_bucket="fi-content"
        )

        client.make_bucket.assert_not_called()
        assert "fi-content-private" in storage_client._ensured_private_buckets


class TestDualReadWriteDeleteList:
    def test_put_writes_to_private_bucket_and_rejects_public_prefix(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        client = MagicMock()
        client.bucket_exists.return_value = True

        bucket = private_storage.put_private_object(
            "agent-fix/org/run/bundle.tar.gz",
            io.BytesIO(b"abc"),
            3,
            content_type="application/gzip",
            client=client,
        )

        assert bucket == "uploads-private"
        assert client.put_object.call_args.kwargs["bucket_name"] == "uploads-private"
        assert (
            client.put_object.call_args.kwargs["object_name"]
            == "agent-fix/org/run/bundle.tar.gz"
        )

        with pytest.raises(ValueError, match="not under a private storage prefix"):
            private_storage.put_private_object(
                "tempcust/org/file.png", io.BytesIO(b"x"), 1, client=client
            )

    def test_put_external_s3_with_storage_bundled_true_and_unset_private_bucket_uses_upload_bucket_without_make_bucket(
        self, settings, monkeypatch
    ):
        """Compose sets STORAGE_BUNDLED=true; switching STORAGE_BACKEND=s3 without
        PRIVATE_STORAGE_BUCKET must fall back to UPLOAD_BUCKET_NAME and never call make_bucket.
        """
        settings.UPLOAD_BUCKET_NAME = "fi-content-dev"
        settings.PRIVATE_STORAGE_BUCKET = ""
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        client = MagicMock()
        client.bucket_exists.return_value = True

        bucket = private_storage.put_private_object(
            "harness-sources/org-1/src-1.tar.gz",
            io.BytesIO(b"abc"),
            3,
            content_type="application/gzip",
            client=client,
        )

        assert bucket == "fi-content-dev"
        assert client.put_object.call_args.kwargs["bucket_name"] == "fi-content-dev"
        client.make_bucket.assert_not_called()

    def test_get_stat_fget_fall_back_to_upload_bucket_and_emit_telemetry(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        key = "knowledge-base/kb-1/doc.pdf"
        client = MagicMock()
        legacy_obj = Mock(name="legacy-response")
        legacy_stat = SimpleNamespace(size=42)
        client.get_object.side_effect = [_s3_error("NoSuchKey", key), legacy_obj]
        client.stat_object.side_effect = [_s3_error("NoSuchKey", key), legacy_stat]
        client.fget_object.side_effect = [_s3_error("NoSuchKey", key), None]

        with patch.object(private_storage.logger, "warning") as log_warn:
            assert private_storage.get_private_object(key, client=client) is legacy_obj
            assert (
                private_storage.stat_private_object(key, client=client) is legacy_stat
            )
            private_storage.fget_private_object(key, "/tmp/doc.pdf", client=client)

        assert client.get_object.call_args_list[0].args == ("uploads-private", key)
        assert client.get_object.call_args_list[1].args == ("uploads", key)
        assert client.stat_object.call_args_list[0].args == ("uploads-private", key)
        assert client.stat_object.call_args_list[1].args == ("uploads", key)
        assert client.fget_object.call_args_list[0].args == (
            "uploads-private",
            key,
            "/tmp/doc.pdf",
        )
        assert client.fget_object.call_args_list[1].args == (
            "uploads",
            key,
            "/tmp/doc.pdf",
        )
        assert log_warn.call_count == 3
        for call in log_warn.call_args_list:
            assert call.args[0] == "private_storage_legacy_fallback"
            assert call.kwargs["prefix"] == "knowledge-base/"
            assert call.kwargs["bucket"] == "uploads"

    def test_genuine_misses_do_not_log_legacy_fallback(self, settings, monkeypatch):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        key = "knowledge-base/kb-1/missing.pdf"
        client = MagicMock()
        client.get_object.side_effect = _s3_error("NoSuchKey", key)
        client.stat_object.side_effect = _s3_error("NoSuchKey", key)
        client.fget_object.side_effect = _s3_error("NoSuchKey", key)
        presigner = MagicMock(return_value="https://signed.example/missing")

        with patch.object(private_storage.logger, "warning") as log_warn:
            with pytest.raises(S3Error):
                private_storage.get_private_object(key, client=client)
            with pytest.raises(S3Error):
                private_storage.stat_private_object(key, client=client)
            with pytest.raises(S3Error):
                private_storage.fget_private_object(
                    key, "/tmp/missing.pdf", client=client
                )
            url = private_storage.presign_private_object(
                key,
                expires=timedelta(hours=1),
                client=client,
                presigner=presigner,
            )

        assert url == "https://signed.example/missing"
        presigner.assert_called_once_with(
            "uploads-private", key, expires=timedelta(hours=1)
        )
        log_warn.assert_not_called()

    def test_get_does_not_fall_back_when_legacy_fallback_disabled(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = False
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        client = MagicMock()
        client.get_object.side_effect = _s3_error("NoSuchKey")

        with pytest.raises(S3Error):
            private_storage.get_private_object("agent-fix/o/r/a.tar.gz", client=client)

        assert client.get_object.call_count == 1
        assert client.get_object.call_args.args[0] == "uploads-private"

    def test_non_missing_error_does_not_fall_back(self, settings, monkeypatch):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        client = MagicMock()
        client.get_object.side_effect = _s3_error("AccessDenied")

        with pytest.raises(S3Error):
            private_storage.get_private_object("agent-fix/o/r/a.tar.gz", client=client)

        assert client.get_object.call_count == 1

    def test_remove_deletes_from_both_buckets_during_fallback(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        key = "code-archives/org/1.tar.gz"
        client = MagicMock()
        private_storage.remove_private_object(key, client=client)

        assert [c.args for c in client.remove_object.call_args_list] == [
            ("uploads-private", key),
            ("uploads", key),
        ]

    def test_list_unions_and_deduplicates_keys(self, settings, monkeypatch):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        client = MagicMock()
        client.list_objects.side_effect = [
            [
                SimpleNamespace(object_name="knowledge-base/kb/a.pdf"),
                SimpleNamespace(object_name="knowledge-base/kb/shared.pdf"),
            ],
            [
                SimpleNamespace(object_name="knowledge-base/kb/shared.pdf"),
                SimpleNamespace(object_name="knowledge-base/kb/legacy.pdf"),
            ],
        ]

        with patch.object(private_storage.logger, "warning") as log_warn:
            names = [
                obj.object_name
                for obj in private_storage.list_private_objects(
                    "knowledge-base/kb/", client=client
                )
            ]

        assert names == [
            "knowledge-base/kb/a.pdf",
            "knowledge-base/kb/shared.pdf",
            "knowledge-base/kb/legacy.pdf",
        ]
        log_warn.assert_called_once()
        assert log_warn.call_args.args[0] == "private_storage_legacy_fallback"
        assert log_warn.call_args.kwargs["op"] == "list_objects"


class TestBucketedPresignedUrls:
    def test_same_15_min_window_produces_identical_request_date_and_75_min_ttl(self):
        presigner = MagicMock(
            side_effect=lambda bucket, key, **kw: (
                f"https://storage.test/{bucket}/{key}"
                f"?date={kw['request_date'].isoformat()}&exp={int(kw['expires'].total_seconds())}"
            )
        )
        t1 = datetime(2026, 12, 15, 10, 16, 5, tzinfo=UTC)
        t2 = datetime(2026, 12, 15, 10, 29, 59, tzinfo=UTC)
        t3 = datetime(2026, 12, 15, 10, 30, 0, tzinfo=UTC)

        u1 = private_storage.get_bucketed_presigned_url(
            "uploads-private",
            "harness-trial-media/a/b.png",
            now=t1,
            presigner=presigner,
        )
        u2 = private_storage.get_bucketed_presigned_url(
            "uploads-private",
            "harness-trial-media/a/b.png",
            now=t2,
            presigner=presigner,
        )
        u3 = private_storage.get_bucketed_presigned_url(
            "uploads-private",
            "harness-trial-media/a/b.png",
            now=t3,
            presigner=presigner,
        )

        assert u1 == u2
        assert "date=2026-12-15T10:15:00+00:00" in u1
        assert "exp=4500" in u1
        assert u3 != u1
        assert "date=2026-12-15T10:30:00+00:00" in u3

    def test_presign_private_object_checks_private_bucket_then_falls_back(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = True
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        key = "knowledge-base/kb-1/doc.pdf"
        client = MagicMock()
        client.stat_object.side_effect = [
            _s3_error("NoSuchKey", key),
            SimpleNamespace(size=42),
        ]
        presigner = MagicMock(return_value="https://signed.example/doc")

        with patch.object(private_storage.logger, "warning") as log_warn:
            url = private_storage.presign_private_object(
                key,
                expires=timedelta(hours=1),
                client=client,
                presigner=presigner,
            )

        assert url == "https://signed.example/doc"
        assert [c.args for c in client.stat_object.call_args_list] == [
            ("uploads-private", key),
            ("uploads", key),
        ]
        presigner.assert_called_once_with("uploads", key, expires=timedelta(hours=1))
        log_warn.assert_called_once()
        assert log_warn.call_args.args[0] == "private_storage_legacy_fallback"


class TestAuditFixesAndOssBoundary:
    def test_startup_tighten_prefers_upload_bucket_name_over_s3_bucket(
        self, monkeypatch
    ):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        monkeypatch.setenv("UPLOAD_BUCKET_NAME", "custom-helm-uploads")
        monkeypatch.setenv("S3_BUCKET", "futureagi")

        client = MagicMock()
        client.bucket_exists.return_value = True
        client.get_bucket_policy.return_value = json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Principal": {"AWS": ["*"]},
                        "Action": ["s3:GetObject"],
                        "Resource": ["arn:aws:s3:::custom-helm-uploads/*"],
                    }
                ],
            }
        )
        monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)

        assert storage_client.tighten_bundled_bucket_policy_on_startup() is True
        client.bucket_exists.assert_called_once_with("custom-helm-uploads")
        client.set_bucket_policy.assert_called_once()

    def test_startup_ensure_bundled_private_bucket_creates_privately(self, monkeypatch):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        monkeypatch.setenv("UPLOAD_BUCKET_NAME", "futureagi")
        monkeypatch.setenv("PRIVATE_STORAGE_BUCKET", "futureagi-private")

        client = MagicMock()
        client.bucket_exists.return_value = False
        monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)

        assert storage_client.ensure_bundled_private_bucket_on_startup() is True
        client.make_bucket.assert_called_once_with("futureagi-private")
        client.set_bucket_policy.assert_not_called()

    def test_kb_helpers_passes_object_key_not_unsigned_url(self, settings, monkeypatch):
        from model_hub.utils.kb_helpers import ingest_kb_files_impl

        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        mock_client = MagicMock()
        mock_client.stat_object.return_value = MagicMock()
        with (
            patch(
                "model_hub.utils.kb_helpers.is_kb_deleted_or_cancelled",
                return_value=False,
            ),
            patch(
                "model_hub.utils.kb_helpers.get_storage_client",
                return_value=mock_client,
            ),
            patch("model_hub.tasks.develop_dataset.ingest_files_to_s3") as mock_ingest,
        ):
            ingest_kb_files_impl(
                {"file-1": {"name": "doc.pdf", "extension": "pdf"}}, "kb-1", "org-1"
            )

        mock_client.stat_object.assert_called_once_with(
            "uploads-private", "knowledge-base/kb-1/file-1.pdf"
        )
        passed_files = mock_ingest.delay.call_args.args[0]
        assert passed_files == {"file-1": "knowledge-base/kb-1/file-1.pdf"}
        assert not passed_files["file-1"].startswith("http")

    def test_backfill_kb_embeddings_returns_object_key_not_unsigned_url(
        self, settings, monkeypatch
    ):
        from model_hub.management.commands.backfill_missing_kb_embeddings import (
            _retained_source_files,
        )

        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")

        mock_client = MagicMock()
        mock_client.stat_object.return_value = MagicMock()
        kb = SimpleNamespace(
            id="kb-9",
            files=SimpleNamespace(
                filter=lambda **_: [SimpleNamespace(id="f-1", name="guide.pdf")]
            ),
        )
        with patch(
            "tfc.utils.storage_client.get_storage_client", return_value=mock_client
        ):
            retained = _retained_source_files(kb)

        assert retained == [("f-1", "knowledge-base/kb-9/f-1.pdf")]
        mock_client.stat_object.assert_called_once_with(
            "uploads-private", "knowledge-base/kb-9/f-1.pdf"
        )

    def test_run_export_scrubs_private_bucket_urls(self, settings, monkeypatch):
        from simulate.services.run_export import _is_private_storage_url

        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        assert _is_private_storage_url(
            "https://storage.googleapis.com/uploads-private/harness-trial-media/org/job/1.png"
        )

        # Bundled MinIO default bucket (futureagi-private) is scrubbed even when
        # PRIVATE_STORAGE_BUCKET is unset.
        settings.PRIVATE_STORAGE_BUCKET = ""
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        assert _is_private_storage_url(
            "http://localhost:9005/futureagi-private/harness-trial-media/org/job/1.png"
        )

    def test_harness_build_checkpoint_stores_under_private_prefix(
        self, settings, monkeypatch
    ):
        from simulate.services import harness_build_checkpoint
        from simulate.services.harness_versioning import archives

        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        client = MagicMock()
        client.bucket_exists.return_value = True
        monkeypatch.setattr(archives, "get_storage_client", lambda: client)

        job = SimpleNamespace(organization_id="org-1", id="job-1")
        result = harness_build_checkpoint._store_checkpoint(job, b"checkpoint-bytes")

        assert result is not None
        object_key, _digest = result
        assert object_key.startswith("harness-build-checkpoints/org-1/job-1/")
        assert client.put_object.call_args.kwargs["bucket_name"] == "uploads-private"
        assert client.put_object.call_args.kwargs["object_name"] == object_key

    def test_park_customization_stores_under_private_prefix(
        self, settings, monkeypatch
    ):
        from simulate.models import HostedHarnessConversation, HostedHarnessJob
        from simulate.services import harness_releases, harness_storage

        settings.UPLOAD_BUCKET_NAME = "uploads"
        settings.PRIVATE_STORAGE_BUCKET = "uploads-private"
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            info = tarfile.TarInfo("README.md")
            content = b"parked workspace\n"
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        checkpoint = gzip.compress(raw.getvalue(), mtime=0)

        client = MagicMock()
        client.bucket_exists.return_value = True
        monkeypatch.setattr(harness_releases, "get_storage_client", lambda: client)
        monkeypatch.setattr(harness_storage, "get_storage_client", lambda: client)
        monkeypatch.setattr(
            harness_releases,
            "transaction",
            SimpleNamespace(atomic=lambda: nullcontext()),
        )
        monkeypatch.setattr(
            harness_releases, "_settled_before_parking", lambda _job: False
        )

        saved_fields: list[list[str]] = []
        locked = SimpleNamespace(
            id="job-42",
            organization_id="org-7",
            payload={"metadata": {}},
            current_attempt_number=1,
            state=None,
            current_stage=None,
            failure="prior",
            content_updated_at=None,
            save=lambda *, update_fields: saved_fields.append(list(update_fields)),
        )
        manager = MagicMock()
        manager.select_for_update.return_value.get.return_value = locked
        monkeypatch.setattr(
            harness_releases,
            "HostedHarnessJob",
            SimpleNamespace(State=HostedHarnessJob.State, _base_manager=manager),
        )

        with patch.object(
            HostedHarnessConversation.no_workspace_objects,
            "filter",
            return_value=MagicMock(),
        ):
            parked = harness_releases.park_customization(locked, checkpoint)  # type: ignore[arg-type]

        assert parked is locked
        assert locked.state == HostedHarnessJob.State.PARKED
        object_key = locked.payload["metadata"]["customization_parked"]["object_key"]
        assert object_key.startswith("harness-customizations/org-7/job-42/")
        assert client.put_object.call_args.kwargs["bucket_name"] == "uploads-private"
        assert client.put_object.call_args.kwargs["object_name"] == object_key
        assert saved_fields

    def test_ensure_bucket_tolerates_access_denied_and_minimal_fakes(self, monkeypatch):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        restricted_client = MagicMock()
        restricted_client.bucket_exists.side_effect = _s3_error("AccessDenied")
        storage_client.ensure_bucket(restricted_client, "fi-content")
        restricted_client.make_bucket.assert_not_called()

        class _MinimalFake:
            pass

        # Must not raise AttributeError when a test double omits bucket_exists.
        storage_client.ensure_bucket(_MinimalFake(), "fi-content")  # type: ignore[arg-type]
        storage_client.ensure_private_bucket(
            _MinimalFake(),
            "fi-content-private",
            upload_bucket="fi-content",  # type: ignore[arg-type]
        )

    def test_django_settings_override_wins_over_ambient_env(
        self, settings, monkeypatch
    ):
        monkeypatch.setenv("PRIVATE_STORAGE_BUCKET", "env-private")
        monkeypatch.setenv("PRIVATE_STORAGE_LEGACY_FALLBACK", "true")
        settings.PRIVATE_STORAGE_BUCKET = ""
        settings.PRIVATE_STORAGE_LEGACY_FALLBACK = False

        assert private_storage.configured_private_bucket() == ""
        assert private_storage.legacy_fallback_enabled() is False

    def test_startup_ensure_bundled_private_bucket_avoids_upload_collision(
        self, monkeypatch
    ):
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
        monkeypatch.setenv("UPLOAD_BUCKET_NAME", "futureagi-private")
        monkeypatch.delenv("PRIVATE_STORAGE_BUCKET", raising=False)

        client = MagicMock()
        client.bucket_exists.return_value = False
        monkeypatch.setattr(storage_client, "build_storage_client", lambda http: client)

        assert storage_client.ensure_bundled_private_bucket_on_startup() is True
        client.make_bucket.assert_called_once_with("futureagi-private-private")

    def test_check_private_storage_on_startup_external_s3_with_storage_bundled_true_skips_storage_client(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "fi-content-dev"
        settings.PRIVATE_STORAGE_BUCKET = ""
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)

        with patch.object(storage_client, "build_storage_client") as build_client:
            private_storage.check_private_storage_on_startup()

        build_client.assert_not_called()

    def test_check_private_storage_on_startup_external_gcs_unset_does_not_raise(
        self, settings, monkeypatch
    ):
        settings.UPLOAD_BUCKET_NAME = "futureagi-eu-uploads"
        settings.PRIVATE_STORAGE_BUCKET = ""
        settings.ALLOW_INSECURE_GCS_SINGLE_BUCKET = False
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        with (
            patch.object(storage_client, "build_storage_client") as build_client,
            patch.object(private_storage.logger, "error") as log_error,
        ):
            private_storage.check_private_storage_on_startup()

        build_client.assert_not_called()
        log_error.assert_called_once()
        assert log_error.call_args.args[0] == "private_storage_bucket_unset_deprecated"

    def test_setup_checks_probes_upload_bucket_on_gcs_unset_and_private_bucket_when_set(
        self, settings, monkeypatch
    ):
        from tfc.views import setup_checks

        settings.UPLOAD_BUCKET_NAME = "futureagi-eu-uploads"
        monkeypatch.setattr(
            setup_checks.settings, "UPLOAD_BUCKET_NAME", "futureagi-eu-uploads"
        )
        settings.PRIVATE_STORAGE_BUCKET = ""
        settings.ALLOW_INSECURE_GCS_SINGLE_BUCKET = False
        monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
        monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", False)

        with patch("tfc.views.setup_checks.boto3.client") as factory:
            assert setup_checks._object_storage_up() is True
            assert [
                call.kwargs["Bucket"]
                for call in factory.return_value.head_bucket.call_args_list
            ] == ["futureagi-eu-uploads"]

        settings.PRIVATE_STORAGE_BUCKET = "futureagi-eu-private"
        with patch("tfc.views.setup_checks.boto3.client") as factory:
            assert setup_checks._object_storage_up() is True
            assert [
                call.kwargs["Bucket"]
                for call in factory.return_value.head_bucket.call_args_list
            ] == ["futureagi-eu-uploads", "futureagi-eu-private"]

    def test_private_storage_imports_cleanly_without_ee(self):
        class _BlockEE:
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "ee" or fullname.startswith("ee."):
                    raise ModuleNotFoundError("ee blocked for OSS test")
                return None

        blocker = _BlockEE()
        saved = sys.modules.pop("tfc.utils.private_storage", None)
        sys.meta_path.insert(0, blocker)
        try:
            mod = importlib.import_module("tfc.utils.private_storage")
            assert hasattr(mod, "resolve_private_bucket")
            assert hasattr(mod, "get_bucketed_presigned_url")
        finally:
            sys.meta_path.remove(blocker)
            if saved is not None:
                sys.modules["tfc.utils.private_storage"] = saved
