"""One-shot exports on Google Cloud Storage.

The file goes to the installation's private bucket, after an empty object has
proven that the bucket refuses unsigned reads, and is read only through a signed
link that stops after 15 minutes.
"""

from __future__ import annotations

import gzip
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from minio import Minio
from minio.error import S3Error
from requests import ConnectionError as RequestsConnectionError

from tfc.utils import storage_client
from tracer.models.bulk_export import BulkExportJob
from tracer.services.bulk_export import (
    EXPORT_CANCELLED_MESSAGE,
    ExportPage,
    fail_export,
    run_export,
)
from tracer.services.export_destination import (
    PRIVATE_EXPORT_PREFIX,
    ExportConfigurationError,
    StorageExportDestination,
)
from tracer.services.export_storage import get_export_destination
from tracer.services.gcs_export_destination import GcsExportDestination
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)

pytestmark = pytest.mark.django_db

BUCKET = "content-private"
PROBE = "model_hub.services.annotation_export_storage.requests.get"
NOT_PRIVATE = "Could not confirm that the export storage is private"


class FakeGcs:
    """Only the calls GCS takes with HMAC keys: a bucket or policy call fails."""

    def __init__(self):
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.uploads: list[tuple[str, str]] = []
        self.refuse_removal = False
        self._signer = Minio(
            "storage.googleapis.com",
            access_key="GOOGTESTACCESSKEY",
            secret_key="test-secret",
            region="auto",
            secure=True,
        )

    def put_object(
        self,
        *,
        bucket_name,
        object_name,
        data,
        length,
        part_size=0,
        content_type="application/octet-stream",
    ):
        assert length >= 0 or part_size >= 5 * 1024 * 1024
        self.uploads.append((bucket_name, object_name))
        self.objects[(bucket_name, object_name)] = (data.read(), content_type)

    def remove_object(self, bucket_name, object_name):
        if self.refuse_removal:
            raise S3Error(MagicMock(), "AccessDenied", "denied", "", "", "")
        self.objects.pop((bucket_name, object_name))

    def presigned_get_object(self, *args, **kwargs):
        return self._signer.presigned_get_object(*args, **kwargs)


@pytest.fixture
def gcs(settings, monkeypatch):
    """GCS with a private bucket; ``gcs.probe`` answers its unsigned reads."""
    settings.STORAGE_BACKEND = "gcs"
    settings.UPLOAD_BUCKET_NAME = "content"
    settings.PRIVATE_STORAGE_BUCKET = BUCKET
    client = FakeGcs()
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "gcs")
    monkeypatch.setattr(storage_client, "get_storage_client", lambda: client)
    with patch(PROBE, return_value=MagicMock(status_code=403)) as probe:
        client.probe = probe
        yield client


@pytest.fixture
def job(observe_project, user):
    return BulkExportJob.objects.create(
        project=observe_project, created_by=user, row_type="traces", filters={}
    )


def _run(job):
    page = ExportPage(rows=[{"trace_id": "t-1"}], fields=["trace_id"])
    run_export(str(job.pk), read_page=lambda *_args: page)
    job.refresh_from_db()
    return job


def _assert_signed_for_15_minutes(url, location):
    link = urlsplit(url)
    query = parse_qs(link.query)
    assert (link.scheme, link.netloc) == ("https", "storage.googleapis.com")
    assert link.path == f"/{BUCKET}/{location}"
    assert query["X-Amz-Expires"] == ["900"]
    assert query["X-Amz-Signature"][0]


def test_a_job_stores_its_file_in_the_private_bucket(gcs, job):
    _run(job)

    assert (job.status, job.error, job.row_count) == ("completed", "", 1)
    location = (
        f"{PRIVATE_EXPORT_PREFIX}{job.project.organization_id}/{job.project_id}"
        f"/{job.id}.csv"
    )
    assert job.file_location == location
    # The empty check object is gone; nothing is left but the file.
    assert gcs.objects == {(BUCKET, location): (b"trace_id\r\nt-1\r\n", "text/csv")}


def test_the_bucket_is_checked_before_a_row_is_uploaded(gcs, job):
    seen = []

    def unsigned_read(url, **_kwargs):
        seen.append((url, [content for content, _type in gcs.objects.values()]))
        return MagicMock(status_code=403)

    gcs.probe.side_effect = unsigned_read
    _run(job)

    [(url, contents)] = seen
    assert contents == [b""]
    # Beside the export's own path, so a grant on the prefix is found as well.
    assert url == (
        f"https://storage.googleapis.com/{BUCKET}/{job.file_location}.access-check"
    )
    assert gcs.uploads == [
        (BUCKET, f"{job.file_location}.access-check"),
        (BUCKET, job.file_location),
    ]


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"return_value": MagicMock(status_code=200)}, id="public"),
        pytest.param({"return_value": MagicMock(status_code=503)}, id="unclear"),
        pytest.param({"side_effect": RequestsConnectionError()}, id="no-answer"),
    ],
)
def test_no_row_is_uploaded_to_a_bucket_not_known_to_be_private(gcs, job, answer):
    gcs.probe.configure_mock(**answer)

    _run(job)

    assert job.status == "failed"
    assert job.error.startswith(NOT_PRIVATE)
    assert job.file_location == ""
    assert len(gcs.uploads) == 1
    assert gcs.objects == {}


def test_a_bucket_that_takes_no_upload_fails_the_job_with_the_reason(gcs, job):
    denied = S3Error(MagicMock(), "AccessDenied", f"denied on {BUCKET}", "", "", "")
    with patch.object(gcs, "put_object", side_effect=denied):
        _run(job)

    assert job.status == "failed"
    assert job.error.startswith(NOT_PRIVATE)
    assert BUCKET not in job.error


def test_a_check_object_that_cannot_be_removed_does_not_fail_the_job(gcs, job):
    gcs.refuse_removal = True

    _run(job)

    assert job.status == "completed"
    assert gcs.objects[(BUCKET, f"{job.file_location}.access-check")][0] == b""


def test_a_job_that_ends_during_its_upload_keeps_no_file(gcs, job):
    store = gcs.put_object

    def end_after_the_file(**upload):
        store(**upload)
        if not upload["object_name"].endswith(".access-check"):
            fail_export(job.pk, EXPORT_CANCELLED_MESSAGE)

    with patch.object(gcs, "put_object", side_effect=end_after_the_file):
        _run(job)

    assert (job.status, job.error) == ("failed", EXPORT_CANCELLED_MESSAGE)
    assert len(gcs.uploads) == 2
    assert gcs.objects == {}


def test_a_large_file_is_uploaded_from_its_stream(gcs):
    stream = io.BytesIO(b"x" * 64)

    GcsExportDestination().write(f"{PRIVATE_EXPORT_PREFIX}job.parquet", stream)

    content, content_type = gcs.objects[(BUCKET, f"{PRIVATE_EXPORT_PREFIX}job.parquet")]
    assert content == b"x" * 64
    assert content_type == "application/vnd.apache.parquet"
    # The job closes its own file.
    assert not stream.closed


def test_a_compressed_csv_is_stored_as_gzip(gcs, job):
    BulkExportJob.objects.filter(pk=job.pk).update(compression="gzip")

    _run(job)

    [(content, content_type)] = gcs.objects.values()
    assert gzip.decompress(content) == b"trace_id\r\nt-1\r\n"
    assert content_type == "application/gzip"


def test_the_app_and_the_public_api_give_a_15_minute_link(gcs, auth_client, job):
    _run(job)

    response = auth_client.get(f"/tracer/bulk-exports/{job.id}/")

    assert response.status_code == 200, response.content
    assert response.json()["error"] == ""
    _assert_signed_for_15_minutes(response.json()["download_url"], job.file_location)

    org, ws, user, project = _make_tenant("gcs-export")
    mine = _run(
        BulkExportJob.objects.create(
            project=project, created_by=user, row_type="traces", filters={}
        )
    )
    client = _api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws))
    url = f"/tracer/public/v1/projects/{project.id}/exports/{mine.id}/"
    response = client.get(url)

    assert response.status_code == 200, response.content
    assert response.json()["error"] is None
    _assert_signed_for_15_minutes(response.json()["download_url"], mine.file_location)


def test_only_export_files_are_written_or_signed(gcs, auth_client, job):
    """The private bucket also holds agent code and knowledge base files."""
    outside = "agent-fix/run/source.zip"
    destination = GcsExportDestination()
    with pytest.raises(ExportConfigurationError, match="new private export"):
        destination.url(outside)
    with pytest.raises(ExportConfigurationError, match="new private export"):
        destination.write(outside, b"a")
    assert gcs.uploads == []

    BulkExportJob.objects.filter(pk=job.pk).update(
        status="completed", file_location="observe-exports/old.csv"
    )
    body = auth_client.get(f"/tracer/bulk-exports/{job.id}/").json()
    assert body["download_url"] is None
    assert body["error"] == "Create a new private export to download this job."


def test_a_job_for_the_customers_bucket_never_uses_the_installations(gcs):
    job = SimpleNamespace(
        destination={"bucket": "theirs", "region": "eu-west-1"},
        encrypted_credentials=b"encrypted",
    )
    with (
        patch(
            "integrations.services.credentials.CredentialManager.decrypt",
            return_value={"aws_access_key_id": "a", "aws_secret_access_key": "b"},
        ),
        patch("tracer.services.export_destination.build_destination") as build,
    ):
        assert get_export_destination(job) is build.return_value

    assert build.call_args.args[0] == job.destination


@pytest.mark.parametrize("backend", ["s3", "minio"])
def test_other_storage_keeps_its_own_destination(settings, backend):
    settings.STORAGE_BACKEND = backend

    assert type(get_export_destination()) is StorageExportDestination
