"""A dataset made from the New dataset drawer keeps what kind it is.

The Task suite card posts ``kind`` and ``environment`` to the blank-grid
create route. The kind is stored with the dataset and both the dataset list
and the dataset names read it back; a dataset made without a kind reads
``rows``. Another workspace never sees it.
"""

import pytest
from rest_framework import status

from model_hub.models.develop_dataset import Dataset, Row
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401
from model_hub.tests.test_dataset_list_tenancy import tenants  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("no_external_lookups")]

CREATE = "/model-hub/develops/create-dataset-manually/"
LIST = "/model-hub/develops/get-datasets/"
NAMES = "/model-hub/develops/get-datasets-names/"
ENVIRONMENT = {
    "image": "registry.example/shop:1.0",
    "resources": {"cpu": 2, "memory_gb": 4, "timeout_s": 600},
    "mcp": None,
    "secrets": [],
}
TASK_COLUMNS = [
    {"name": "instruction", "type": "text"},
    {"name": "checks", "type": "text"},
]


def task_suite_payload(name):
    return {
        "dataset_name": name,
        "kind": "task_suite",
        "number_of_rows": 0,
        "number_of_columns": len(TASK_COLUMNS),
        "columns": TASK_COLUMNS,
        "environment": ENVIRONMENT,
    }


def listed(client, name):
    response = client.get(LIST, {"page": 0, "page_size": 50})
    assert response.status_code == status.HTTP_200_OK, response.content
    return [d for d in response.json()["result"]["datasets"] if d["name"] == name]


def named(client, name):
    response = client.get(NAMES)
    assert response.status_code == status.HTTP_200_OK, response.content
    return [d for d in response.json()["result"]["datasets"] if d["name"] == name]


def test_task_suite_kind_and_environment_are_stored(auth_client):
    response = auth_client.post(
        CREATE, task_suite_payload("Refund tasks"), format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    dataset = Dataset.no_workspace_objects.get(
        id=response.json()["result"]["dataset_id"]
    )
    assert dataset.metadata["kind"] == "task_suite"
    assert dataset.dataset_config["environment"] == ENVIRONMENT
    assert not Row.no_workspace_objects.filter(dataset=dataset).exists()


def test_list_and_names_read_the_stored_kind(auth_client):
    auth_client.post(CREATE, task_suite_payload("Shipping tasks"), format="json")

    (in_list,) = listed(auth_client, "Shipping tasks")
    (in_names,) = named(auth_client, "Shipping tasks")
    assert in_list["kind"] == "task_suite"
    assert in_names["kind"] == "task_suite"
    assert in_names["environment"] == ENVIRONMENT


def test_a_dataset_without_a_kind_reads_as_rows(auth_client):
    response = auth_client.post(
        CREATE,
        {"dataset_name": "Plain grid", "number_of_rows": 2, "number_of_columns": 1},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content

    (in_list,) = listed(auth_client, "Plain grid")
    (in_names,) = named(auth_client, "Plain grid")
    assert in_list["kind"] == "rows"
    assert in_names["kind"] == "rows"
    dataset = Dataset.no_workspace_objects.get(name="Plain grid")
    assert "environment" not in (dataset.dataset_config or {})


def test_an_unknown_kind_is_refused_and_nothing_is_saved(auth_client):
    payload = {**task_suite_payload("Odd kind"), "kind": "spaceship"}

    response = auth_client.post(CREATE, payload, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert not Dataset.no_workspace_objects.filter(name="Odd kind").exists()


def test_another_workspace_does_not_see_the_task_suite(tenants):  # noqa: F811
    a, b, clients = tenants
    created = clients["a"].post(CREATE, task_suite_payload("Only for A"), format="json")
    assert created.status_code == status.HTTP_200_OK, created.content

    assert listed(clients["a"], "Only for A")[0]["kind"] == "task_suite"
    assert listed(clients["b"], "Only for A") == []
    assert named(clients["b"], "Only for A") == []
