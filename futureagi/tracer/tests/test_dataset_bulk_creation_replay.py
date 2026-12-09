from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from django.db import connection, connections

from model_hub.models.develop_dataset import Dataset, Row
from tfc.middleware.workspace_context import clear_workspace_context, set_workspace_context
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.serializers.dataset import AddToNewDatasetObserveSerializer
from tracer.tests.test_dataset_bulk_postgresql import bulk_reader  # noqa: F401
from tracer.views import dataset as views


def _payload(project):
    return {
        "project": str(project.pk), "bulk_sync": True, "span_ids": ["a"], "new_dataset_name": "Destination A",
        "mapping_config": [{"col_name": "input", "span_field": "input", "data_type": "text"}],
    }


@pytest.mark.django_db
def test_a_renamed_destination_does_not_capture_a_fresh_create(auth_client, observe_project, bulk_reader):
    body = _payload(observe_project)
    route = "/tracer/dataset/add_to_new_dataset/"
    first = auth_client.post(route, body, format="json")
    assert first.status_code == 200, first.data
    first_id = first.data["result"]["dataset_id"]
    Dataset.no_workspace_objects.filter(pk=first_id).update(name="Renamed")
    second = auth_client.post(route, body, format="json")
    assert second.status_code == 200, second.data
    second_id = second.data["result"]["dataset_id"]
    assert first_id != second_id
    assert Dataset.no_workspace_objects.get(pk=second_id).name == body["new_dataset_name"]


@pytest.mark.django_db(transaction=True)
def test_concurrent_creation_replays_one_committed_import(
    organization, workspace, user, observe_project, bulk_reader, monkeypatch,
):
    at_create, second_reached_lock_or_create = Event(), Event()
    original_create = views.create_new_dataset
    def synchronized_create(*args, **kwargs):
        if not at_create.is_set():
            at_create.set()
            assert second_reached_lock_or_create.wait(10)
        else:
            second_reached_lock_or_create.set()
        return original_create(*args, **kwargs)
    monkeypatch.setattr(views, "create_new_dataset", synchronized_create)

    def add(second=False):
        def observe_sql(execute, sql, params, many, context):
            if second and "pg_advisory_xact_lock" in sql:
                second_reached_lock_or_create.set()
            return execute(sql, params, many, context)
        set_workspace_context(workspace=workspace, organization=organization, user=user)
        try:
            with connection.execute_wrapper(observe_sql):
                serializer = AddToNewDatasetObserveSerializer(data=_payload(observe_project))
                serializer.is_valid(raise_exception=True)
                request = SimpleNamespace(user=user, organization=organization, workspace=workspace)
                return views._add_bulk_dataset(request, serializer)
        finally:
            clear_workspace_context()
            connections.close_all()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(add)
        assert at_create.wait(10)
        second = pool.submit(add, True)
        result = first.result(timeout=20)
        assert second.result(timeout=20) == result
    assert Dataset.no_workspace_objects.filter(organization=organization, name=result["dataset_name"]).count() == 1
    assert Row.no_workspace_objects.filter(dataset_id=result["dataset_id"]).count() == 1
    assert DatasetImportReceipt.objects.filter(dataset_id=result["dataset_id"]).count() == 1
