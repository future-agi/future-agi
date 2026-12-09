"""Unexpected synchronous export failures must never expose backend data."""

from uuid import UUID

import pytest
from django.db import DatabaseError
from structlog.testing import capture_logs

from model_hub.models.develop_dataset import Dataset
from tracer.tests.test_dataset_bulk_postgresql import bulk_reader, make_destination  # noqa: F401


@pytest.mark.django_db
@pytest.mark.parametrize("destination", ["new", "existing"])
@pytest.mark.parametrize("failure", ["db_error", "reader_value_error", "missing"])
def test_bulk_failure_is_redacted(
    auth_client, organization, workspace, user, observe_project, bulk_reader, destination, failure
):
    sentinel = "private-test-span-do-not-log"
    payload = {
        "project": str(observe_project.pk), "bulk_sync": True, "span_ids": [sentinel],
        "mapping_config": [{"col_name": "input", "span_field": "input", "data_type": "text"}],
    }
    if destination == "new":
        payload["new_dataset_name"] = "Failed bulk destination"
    else:
        payload["dataset_id"] = str(make_destination(organization, workspace, user, legacy=False)[0].pk)
    if failure == "missing":
        bulk_reader.export_fields_by_ids.side_effect = None
        bulk_reader.export_fields_by_ids.return_value = {}
    else:
        error = DatabaseError if failure == "db_error" else ValueError
        bulk_reader.export_fields_by_ids.side_effect = error(sentinel)

    with capture_logs() as logs:
        response = auth_client.post(f"/tracer/dataset/add_to_{destination}_dataset/", payload, format="json")
    assert response.status_code == 500
    assert sentinel not in str(response.data)
    assert sentinel not in str(logs)
    failure_log, = [event for event in logs if event["event"] == "observe_bulk_import_failed"]
    assert failure_log["error_type"] == {"db_error": "DatabaseError", "reader_value_error": "ValueError", "missing": "SpansUnavailableForExport"}[failure]
    assert str(UUID(failure_log["error_id"])) in str(response.data)
    assert not failure_log.get("exc_info")
    if destination == "new":
        assert not Dataset.no_workspace_objects.filter(name=payload["new_dataset_name"]).exists()
