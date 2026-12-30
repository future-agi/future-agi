"""POST /model-hub/experiment-runs/ with a dataset and no version of it."""

import uuid

import pytest

from accounts.models.organization import Organization
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.models.experiments import ExperimentRun
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.tests.recorded_experiments import (
    add_row,
    make_dataset,
    make_experiment,
)

pytestmark = pytest.mark.django_db
URL = "/model-hub/experiment-runs/"


@pytest.fixture
def dataset(organization, workspace, user):
    return make_dataset(organization, workspace, user)


def row_ids(dataset):
    return list(
        Row.no_workspace_objects.filter(dataset=dataset)
        .order_by("order")
        .values_list("id", flat=True)
    )


def versions(dataset):
    return DatasetVersion.no_workspace_objects.filter(dataset=dataset)


def create(client, dataset, ids, **body):
    return client.post(
        URL,
        {
            "run_id": str(uuid.uuid4()),
            "dataset_id": str(dataset.id),
            "expected_items": [{"example_id": str(value)} for value in ids],
            **body,
        },
        format="json",
    )


def upload(client, run, ids):
    return client.post(
        f"{URL}{run['id']}/results/",
        {
            "items": [
                {
                    "example_id": str(value),
                    "receipt_key": f"{run['id']}:{value}",
                    "status": "completed",
                    "output": f"answer {index}",
                }
                for index, value in enumerate(ids)
            ]
        },
        format="json",
    )


def created(response):
    assert response.status_code == 200, response.data
    return response.data["result"]


@pytest.mark.parametrize(
    "omitted", [{}, {"dataset_version_id": None}, {"dataset_version_id": ""}]
)
def test_a_dataset_without_versions_takes_an_upload(auth_client, dataset, omitted):
    assert not versions(dataset).exists()
    ids = row_ids(dataset)

    run = created(create(auth_client, dataset, ids, **omitted))
    result = created(upload(auth_client, run, ids))

    assert result["run"]["status"] == "completed"
    version = versions(dataset).get()
    assert run["dataset_version_id"] == str(version.id)
    assert [
        (item.input, item.legacy_row_id)
        for item in version.items.order_by("legacy_row__order")
    ] == [
        ({"input": "q1", "expected": "a1"}, ids[0]),
        ({"input": "q2", "expected": "a2"}, ids[1]),
    ]
    # A capture, never the version people see as the dataset's latest saved one.
    assert version.metadata["capture"] == "external-runner-v1"
    assert version.metadata["column_order"] == ["input", "expected"]


def test_a_row_added_later_uploads_without_a_conflict(auth_client, dataset):
    first = created(create(auth_client, dataset, row_ids(dataset)))
    created(upload(auth_client, first, row_ids(dataset)))
    added = add_row(dataset, "q3", "a3")
    ids = row_ids(dataset)
    assert added.id in ids and len(ids) == 3

    second = created(create(auth_client, dataset, ids))
    result = created(upload(auth_client, second, ids))

    assert result["run"]["status"] == "completed"
    assert len(result["items"]) == 3
    assert second["dataset_version_id"] != first["dataset_version_id"]
    assert versions(dataset).count() == 2
    # The rows both snapshots hold are still the same examples.
    before, after = (
        set(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version_id=run["dataset_version_id"]
            ).values_list("example_id", flat=True)
        )
        for run in (first, second)
    )
    assert before < after and len(after) == 3


def test_an_unchanged_dataset_keeps_one_snapshot_for_every_upload(auth_client, dataset):
    first = created(create(auth_client, dataset, row_ids(dataset)))
    second = created(create(auth_client, dataset, row_ids(dataset)[:1]))

    assert second["dataset_version_id"] == first["dataset_version_id"]
    assert versions(dataset).count() == 1


def test_an_edited_or_deleted_row_is_captured_again(auth_client, dataset):
    ids = row_ids(dataset)
    first = created(create(auth_client, dataset, ids))
    Cell.no_workspace_objects.filter(row_id=ids[0], value="q1").update(
        value="q1 edited"
    )
    edited = created(create(auth_client, dataset, ids))
    Row.no_workspace_objects.filter(id=ids[1]).update(deleted=True)
    shorter = created(create(auth_client, dataset, ids[:1]))

    assert len({run["dataset_version_id"] for run in (first, edited, shorter)}) == 3
    version = versions(dataset).get(id=edited["dataset_version_id"])
    assert version.items.get(legacy_row_id=ids[0]).input["input"] == "q1 edited"
    assert versions(dataset).get(id=shorter["dataset_version_id"]).items.count() == 1


def test_an_experiments_own_capture_is_reused_while_it_is_current(
    auth_client, dataset, user, prompt_version
):
    make_experiment(dataset, user, prompt_version)
    capture = versions(dataset).get()

    run = created(create(auth_client, dataset, row_ids(dataset)))

    assert run["dataset_version_id"] == str(capture.id)


def test_a_retry_keeps_the_first_requests_snapshot(auth_client, dataset):
    ids, run_id = row_ids(dataset), str(uuid.uuid4())
    first = created(create(auth_client, dataset, ids, run_id=run_id))
    add_row(dataset, "q3", "a3")

    again = created(create(auth_client, dataset, ids, run_id=run_id))

    assert again["id"] == first["id"]
    assert again["dataset_version_id"] == first["dataset_version_id"]
    assert versions(dataset).count() == 1


def test_rows_that_live_only_in_a_version_still_upload(auth_client, dataset, user):
    Row.no_workspace_objects.filter(dataset=dataset).update(deleted=True)
    version = create_dataset_version(
        dataset=dataset,
        items=[DatasetVersionItemInput(input={"input": "uploaded only"})],
        created_by=user,
    )
    example = version.items.get().example_id

    run = created(create(auth_client, dataset, [example]))

    assert run["dataset_version_id"] == str(version.id)


def test_a_row_of_another_dataset_is_refused_and_leaves_no_snapshot(
    auth_client, dataset, organization, workspace, user
):
    other = make_dataset(organization, workspace, user)

    response = create(auth_client, dataset, [*row_ids(dataset), row_ids(other)[0]])

    assert response.status_code == 409, response.data
    assert not versions(dataset).exists()
    assert not ExperimentRun.no_workspace_objects.exists()


def test_a_pinned_version_is_never_replaced(auth_client, dataset):
    first = created(create(auth_client, dataset, row_ids(dataset)))
    added = add_row(dataset, "q3", "a3")

    response = create(
        auth_client,
        dataset,
        [added.id],
        dataset_version_id=first["dataset_version_id"],
    )

    assert response.status_code == 409, response.data
    assert versions(dataset).count() == 1


def test_the_dataset_and_its_version_must_agree(
    auth_client, dataset, organization, workspace, user
):
    other = make_dataset(organization, workspace, user)
    run = created(create(auth_client, dataset, row_ids(dataset)))

    response = create(
        auth_client,
        other,
        row_ids(dataset),
        dataset_version_id=run["dataset_version_id"],
    )

    assert response.status_code == 404, response.data


def test_neither_a_dataset_nor_a_version_is_a_field_error(auth_client, dataset):
    response = auth_client.post(
        URL,
        {
            "run_id": str(uuid.uuid4()),
            "expected_items": [{"example_id": str(row_ids(dataset)[0])}],
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert "dataset_version_id" in str(response.data)


def test_another_organizations_dataset_is_not_found(auth_client):
    foreign = Dataset.no_workspace_objects.create(
        name="foreign", organization=Organization.objects.create(name="Other org")
    )
    row = Row.no_workspace_objects.create(dataset=foreign, order=0)

    response = create(auth_client, foreign, [row.id])

    assert response.status_code == 404, response.data
    assert not versions(foreign).exists()
