"""The "Your code" runner's snapshot never becomes the dataset's latest version.

``fixtures/your_code_runner_snapshot_request.json`` records the snapshot POST
the generated ``run_and_upload.py`` sends when a picked row is missing from the
dataset's latest version: one row, parented on that version. This replays it
through the real API-key authentication against a real dataset whose full
version a person saved, swapping the fixture's fake ids for real ones. The
snapshot is created, but ``versions/resolve?as_of`` and a public "latest" share
link keep answering with the person's version.

``YOUR_CODE_RUNNER_SNAPSHOT_FIXTURE`` points the replay at another recording.
"""

import copy
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import pytest

from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.test_your_code_runner_upload import api_client, swap

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

FIXTURE = Path(__file__).parent / "fixtures" / "your_code_runner_snapshot_request.json"
VALUES = ("What is 2+2?", "Capital of France?")


def load_fixture():
    path = Path(os.environ.get("YOUR_CODE_RUNNER_SNAPSHOT_FIXTURE") or FIXTURE)
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture
def saved_dataset(organization, workspace, user, auth_client):
    """Two rows, and a version of both that a person saved."""
    dataset = Dataset.no_workspace_objects.create(
        name="your-code-runner-snapshot",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    column = Column.no_workspace_objects.create(
        dataset=dataset, name="question", data_type="text", source="OTHERS"
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    rows = [
        Row.no_workspace_objects.create(dataset=dataset, order=n)
        for n in range(len(VALUES))
    ]
    for row, value in zip(rows, VALUES, strict=True):
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=column, value=value
        )
    saved = auth_client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {
            "items": [
                {"input": {"question": value}, "legacy_row_id": str(row.id)}
                for row, value in zip(rows, VALUES, strict=True)
            ],
            "description": "saved by a person",
        },
        format="json",
    )
    assert saved.status_code == 201, saved.content
    return {
        "dataset": dataset,
        "rows": rows,
        "version_id": saved.json()["result"]["id"],
        "runner": api_client(organization, workspace, user),
    }


def resolve_now(client, dataset):
    as_of = urlencode({"as_of": datetime.now(UTC).isoformat()})
    return client.get(f"/model-hub/datasets/{dataset.id}/versions/resolve/?{as_of}")


def latest_link(client, dataset):
    created = client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
            "access_type": "public",
            "expires_in_days": 7,
            "version": "latest",
            "include": {"rows": True, "experiments": False, "feedback": False},
        },
        format="json",
    )
    assert created.status_code == 201, created.content
    return created.json()["result"]


def test_runner_snapshot_of_one_row_is_not_the_latest_version(
    saved_dataset, auth_client, api_client, workspace
):
    dataset, rows = saved_dataset["dataset"], saved_dataset["rows"]
    saved_id, runner = saved_dataset["version_id"], saved_dataset["runner"]
    turned_on = auth_client.put(
        f"/model-hub/workspaces/{workspace.pk}/sharing-policy/",
        {"public_links": True},
        format="json",
    )
    assert turned_on.status_code == 200, turned_on.content
    link = latest_link(auth_client, dataset)
    assert link["version_id"] == saved_id

    fixture = load_fixture()
    ids = fixture["ids"]
    real = {ids["dataset_id"]: str(dataset.id), ids["version_id"]: saved_id}
    for fake_row, row in zip(ids["rows"], rows, strict=True):
        real[fake_row] = str(row.id)
    request = fixture["request"]
    assert request["method"] == "POST"
    assert request["path"].endswith("/versions/")
    body = swap(copy.deepcopy(request["json"]), real)
    assert len(body["items"]) == 1, "the recording should be a one-row snapshot"

    created = runner.post(swap(request["path"], real), body, format="json")
    assert 200 <= created.status_code < 300, created.content
    snapshot_id = created.json()["result"]["id"]
    snapshot = DatasetVersion.no_workspace_objects.get(pk=snapshot_id)
    assert snapshot.dataset_id == dataset.id
    assert str(snapshot.parent_version_id) == saved_id
    assert snapshot.items.filter(deleted=False).count() == 1

    resolved = resolve_now(runner, dataset)
    assert resolved.status_code == 200, resolved.content
    assert resolved.json()["result"]["version"]["id"] == saved_id

    shared = api_client.get(f"/tracer/shared/{link['token']}/")
    assert shared.status_code == 200, shared.content
    data = shared.json()["data"]
    assert data["version"]["id"] == saved_id
    assert [row["values"]["question"] for row in data["rows"]["items"]] == list(VALUES)

    later = latest_link(auth_client, dataset)
    assert later["version_id"] == saved_id
    assert snapshot.metadata.get("capture") == "external-runner-v1"
