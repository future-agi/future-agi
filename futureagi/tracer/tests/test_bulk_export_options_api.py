# ruff: noqa: F811 -- pytest injects fixtures imported from a sibling test module
"""Full application tests: requires the normal Django test services."""

import csv
import gzip
import json
from datetime import timedelta
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest
from django.utils import timezone

from tracer.tests.test_bulk_export import export_project  # noqa: F401
from tracer.tests.test_export_schedule import credentials  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("file_format", ["csv", "parquet"])
@pytest.mark.parametrize("compression", ["none", "gzip"])
def test_job_options_reach_artifact(
    auth_client, user, export_project, tmp_path, file_format, compression
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_destination import FilesystemExportDestination

    with patch("tracer.views.bulk_export.process_bulk_export.delay"):
        response = auth_client.post(
            "/tracer/bulk-exports/",
            {
                "project_id": str(export_project.pk),
                "row_type": "traces",
                "format": file_format,
                "fields": ["trace_name", "trace_id"],
                "compression": compression,
            },
            format="json",
        )
    assert response.status_code == 202
    job = BulkExportJob.objects.get(pk=response.data["id"])
    assert job.fields == ["trace_name", "trace_id"]
    assert job.compression == compression
    run_export(
        job.pk,
        destination=FilesystemExportDestination(tmp_path),
        read_page=lambda *_: ExportPage(
            rows=[{"trace_id": "1", "trace_name": "first", "output": "omit"}],
            fields=["trace_id", "trace_name", "output"],
        ),
    )
    job.refresh_from_db()
    assert job.status == "completed"
    assert job.file_location.endswith(
        f".{file_format}" + (".gz" if compression == "gzip" else "")
    )
    path = tmp_path / job.file_location
    if compression == "gzip":
        unpacked = tmp_path / "unpacked"
        unpacked.write_bytes(gzip.decompress(path.read_bytes()))
        path = unpacked
    if file_format == "csv":
        with path.open() as stream:
            assert list(csv.reader(stream)) == [
                ["trace_name", "trace_id"],
                ["first", "1"],
            ]
    else:
        assert pq.read_table(path).column_names == ["trace_name", "trace_id"]


def test_unknown_field_is_plain_400(auth_client, export_project):
    response = auth_client.post(
        "/tracer/bulk-exports/",
        {
            "project_id": str(export_project.pk),
            "row_type": "traces",
            "fields": ["not_a_column"],
        },
        format="json",
    )
    assert response.status_code == 400
    assert "Unknown export field" in str(response.data)


def test_defaults_unchanged(auth_client, export_project):
    from tracer.models.bulk_export import BulkExportJob

    with patch("tracer.views.bulk_export.process_bulk_export.delay"):
        response = auth_client.post(
            "/tracer/bulk-exports/",
            {
                "project_id": str(export_project.pk),
                "row_type": "traces",
            },
            format="json",
        )
    assert response.status_code == 202
    job = BulkExportJob.objects.get(pk=response.data["id"])
    assert job.fields == []
    assert job.compression == "none"


def test_schedule_snapshots_options(user, export_project):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.models.export_schedule import ExportSchedule
    from tracer.services.export_schedule import dispatch_due_exports

    now = timezone.now()
    schedule = ExportSchedule.objects.create(
        project=export_project,
        created_by=user,
        row_type="traces",
        format="parquet",
        fields=["trace_name", "trace_id"],
        compression="gzip",
        interval="hourly",
        destination={},
        encrypted_credentials=b"test",
        last_run_at=now - timedelta(hours=2),
    )
    with patch("tracer.services.export_schedule._enqueue"):
        queued = dispatch_due_exports(now=now)
    job = BulkExportJob.objects.get(pk=queued[0])
    assert job.fields == schedule.fields
    assert job.compression == "gzip"
    schedule.fields = ["trace_id"]
    schedule.save()
    job.refresh_from_db()
    assert job.fields == ["trace_name", "trace_id"]


PROJECTED_SUBSETS = [
    (
        "traces",
        {"attribute_keys": ["customer_tier", "metadata.path,with-comma"]},
        ["metadata.path,with-comma", "trace_id", "customer_tier"],
        {"trace_id": "1", "customer_tier": "gold", "metadata.path,with-comma": "value"},
    ),
    (
        "traces",
        {
            "filters": [
                {
                    "column_id": "customer_tier",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gold",
                    },
                }
            ]
        },
        ["customer_tier", "trace_id"],
        {"trace_id": "1", "customer_tier": "gold"},
    ),
    (
        "sessions",
        {},
        ["project_id", "session_id"],
        {"project_id": "project", "session_id": "1"},
    ),
]


@pytest.mark.parametrize("scheduled", [False, True])
@pytest.mark.parametrize("row_type, filters, fields, row", PROJECTED_SUBSETS)
def test_projected_subset_reaches_artifact(
    auth_client,
    export_project,
    credentials,
    tmp_path,
    scheduled,
    row_type,
    filters,
    fields,
    row,
):
    from tracer.models.bulk_export import BulkExportJob
    from tracer.models.export_schedule import ExportSchedule
    from tracer.services.bulk_export import ExportPage, run_export
    from tracer.services.export_destination import FilesystemExportDestination
    from tracer.services.export_schedule import dispatch_due_exports

    payload = {
        "project_id": str(export_project.pk),
        "row_type": row_type,
        "filters": filters,
        "fields": fields,
    }
    if scheduled:
        payload.update(
            interval="hourly",
            credentials=credentials,
            destination={"bucket": "export-test", "region": "us-east-1"},
        )
    url = "/tracer/export-schedules/" if scheduled else "/tracer/bulk-exports/"
    with patch("tracer.views.bulk_export.process_bulk_export.delay"):
        response = auth_client.post(url, payload, format="json")
    assert response.status_code == (201 if scheduled else 202), response.data
    if scheduled:
        schedule = ExportSchedule.objects.get(pk=response.data["id"])
        assert schedule.fields == fields
        # A partial edit must validate the saved attribute selection as well.
        response = auth_client.patch(
            f"{url}{schedule.pk}/", {"compression": "gzip"}, format="json"
        )
        assert response.status_code == 200, response.data
        with patch("tracer.services.export_schedule._enqueue"):
            job_ids = dispatch_due_exports(now=timezone.now() + timedelta(hours=2))
        job = BulkExportJob.objects.get(pk=job_ids[0])
    else:
        job = BulkExportJob.objects.get(pk=response.data["id"])
    assert job.fields == fields
    assert job.filters.get("attribute_keys") == filters.get("attribute_keys")
    run_export(
        job.pk,
        destination=FilesystemExportDestination(tmp_path),
        read_page=lambda *_: ExportPage(
            rows=[{**row, "output": "omit"}],
            fields=[*row, "output"],
        ),
    )
    job.refresh_from_db()
    assert job.status == "completed"
    path = tmp_path / job.file_location
    opener = gzip.open if scheduled else open
    with opener(path, "rt") as stream:
        assert list(csv.reader(stream)) == [fields, [row[field] for field in fields]]


@pytest.mark.parametrize("row_type, filters, fields, row", PROJECTED_SUBSETS)
def test_picker_contains_projected_subset(
    auth_client, export_project, row_type, filters, fields, row
):
    response = auth_client.get(
        "/tracer/bulk-exports/",
        {
            "project_id": str(export_project.pk),
            "row_type": row_type,
            "filters": json.dumps(filters),
        },
    )
    assert response.status_code == 200, response.data
    ids = [column["id"] for column in response.data["fields"]]
    assert set(fields) <= set(ids)
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("scheduled", [False, True])
def test_unknown_field_still_rejected_with_custom_attributes(
    auth_client, export_project, credentials, scheduled
):
    payload = {
        "project_id": str(export_project.pk),
        "row_type": "traces",
        "filters": {"attribute_keys": ["customer_tier"]},
        "fields": ["customer_tier", "not_a_column"],
    }
    if scheduled:
        payload.update(
            interval="hourly",
            credentials=credentials,
            destination={"bucket": "export-test", "region": "us-east-1"},
        )
    response = auth_client.post(
        "/tracer/export-schedules/" if scheduled else "/tracer/bulk-exports/",
        payload,
        format="json",
    )
    assert response.status_code == 400
    assert "Unknown export field: not_a_column" in str(response.data)


@pytest.mark.parametrize(
    "options", [{"attribute_keys": ["x" * 513]}, {"project_id": "other-project"}]
)
def test_picker_validates_export_options(auth_client, export_project, options):
    response = auth_client.get(
        "/tracer/bulk-exports/",
        {
            "project_id": str(export_project.pk),
            "row_type": "traces",
            "filters": json.dumps(options),
        },
    )
    assert response.status_code == 400
