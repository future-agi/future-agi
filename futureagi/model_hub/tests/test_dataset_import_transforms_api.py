"""Upload admission/worker and tenant assertions; requires the real Django rig.

Do not run with an invented settings module. The pure sibling unit suite is not
proof of these endpoint, persistence, queue, or isolation checks.
"""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

import json

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.tests.test_upload_previewed_json_admission import (
    _cells,
    _post,
    switch,  # noqa: F401
    upload_route,  # noqa: F401
    worker,  # noqa: F401
)

OPTIONS_KEY = "file_import_options"
OPTIONS = {"flatten": True, "parse_json": True}
CONTENT = '[{"id":"007","payload":"{\\"score\\":3,\\"ok\\":true}","tags":["one"]}]'


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "filename,content",
    [
        ("records.json", CONTENT),
        ("records.jsonl", CONTENT[1:-1]),
        (
            "records.csv",
            'id,payload,tags\n007,"{""score"":3,""ok"":true}","[""one""]"\n',
        ),
    ],
)
def test_admission_and_worker_keep_the_previewed_values(
    auth_client, switch, upload_route, worker, filename, content
):
    switch(True)
    response = _post(
        auth_client,
        "Transformed records",
        filename,
        content,
        {"import_options": json.dumps(OPTIONS)},
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert (result["estimated_rows"], result["estimated_columns"]) == (1, 4)
    dataset = Dataset.no_workspace_objects.get(id=result["dataset_id"])
    assert dataset.dataset_config[OPTIONS_KEY] == OPTIONS
    assert len(upload_route) == 1
    worker.run(dataset, filename, content)
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert dataset.dataset_config[OPTIONS_KEY] == OPTIONS
    columns = {
        str(column.id): column.name for column in Column.objects.filter(dataset=dataset)
    }
    assert [columns[column_id] for column_id in dataset.column_order] == [
        "id",
        "payload.score",
        "payload.ok",
        "tags",
    ]
    assert _cells(dataset) == [["007", "3", "true", '["one"]']]
    worker.run(dataset, filename, content)
    assert _cells(dataset) == [["007", "3", "true", '["one"]']]
    assert Cell.objects.filter(dataset=dataset).count() == 4


@pytest.mark.django_db
@pytest.mark.parametrize(
    "options",
    [None, [], True, {"flatten": "true"}, {"parse_json": 1}, {"unknown": False}],
)
def test_invalid_options_refuse_before_upload_or_queue(
    auth_client, switch, upload_route, options
):
    switch(True)
    before = Dataset.no_workspace_objects.count()
    response = _post(
        auth_client,
        "Invalid transform",
        "records.json",
        CONTENT,
        {"import_options": json.dumps(options)},
    )
    assert response.status_code == 400
    assert Dataset.no_workspace_objects.count() == before
    assert upload_route == []


@pytest.mark.django_db(transaction=True)
def test_worker_rejects_invalid_persisted_options_before_download(
    auth_client, switch, upload_route, worker
):
    switch(True)
    response = _post(
        auth_client,
        "Corrupt transform",
        "records.json",
        CONTENT,
        {"import_options": json.dumps(OPTIONS)},
    )
    assert response.status_code == 200, response.content
    dataset = Dataset.no_workspace_objects.get(
        id=response.json()["result"]["dataset_id"]
    )
    dataset.dataset_config[OPTIONS_KEY] = {"flatten": "true"}
    dataset.save(update_fields=["dataset_config"])
    worker.run(dataset, "records.json", CONTENT)
    assert dataset.dataset_config["file_processing_status"] == "failed"
    assert worker.downloads == []
    assert Cell.objects.filter(dataset=dataset).count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_another_tenant_cannot_read_or_append_to_transformed_dataset(
    auth_client, organization, user, switch, upload_route, scope
):
    switch(True)
    response = _post(
        auth_client,
        "Private transformed records",
        "records.json",
        CONTENT,
        {"import_options": json.dumps(OPTIONS)},
    )
    assert response.status_code == 200, response.content
    dataset_id = response.json()["result"]["dataset_id"]
    if scope == "organization":
        organization = Organization.objects.create(name="Other import organization")
    workspace = Workspace.no_workspace_objects.create(
        name="Other import workspace",
        organization=organization,
        created_by=user,
        is_default=False,
    )
    Dataset.no_workspace_objects.filter(id=dataset_id).update(
        organization=organization, workspace=workspace
    )
    response = auth_client.get(
        f"/model-hub/develops/dataset-creation-progress/{dataset_id}/"
    )
    assert response.status_code == 404
    response = auth_client.post(
        f"/model-hub/develops/{dataset_id}/add_empty_rows/",
        {"num_rows": 1},
        format="json",
    )
    assert response.status_code == 404
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    assert dataset.dataset_config[OPTIONS_KEY] == OPTIONS
    assert Cell.no_workspace_objects.filter(dataset=dataset).count() == 0
