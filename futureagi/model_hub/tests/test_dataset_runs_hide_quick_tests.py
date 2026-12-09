"""The dataset's experiment runs list leaves out quick-test runs, and counts
only what it lists; a quick-test run is still read by its id."""

import pytest
from django.urls import reverse
from rest_framework import status

from model_hub.models.choices import StatusType
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.tests.test_dataset_runs import _create, _dataset, _list

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def _mark_run(run, metadata):
    row = ExperimentRun.no_workspace_objects.get(pk=run["id"])
    row.metadata = {**row.metadata, **metadata}
    row.save(update_fields=["metadata"])


def _host_of(run, dataset, user):
    host = ExperimentsTable.no_workspace_objects.create(
        name="Quick test host",
        dataset=dataset,
        user=user,
        experiment_type="llm",
        prompt_config=[],
        status=StatusType.COMPLETED.value,
        run_metadata={"kind": "quick_test"},
    )
    ExperimentRun.no_workspace_objects.filter(pk=run["id"]).update(experiment=host)


def _ids(response):
    assert response.status_code == status.HTTP_200_OK, response.json()
    return [r["id"] for r in response.json()["result"]["runs"]]


def test_run_marked_quick_test_is_not_listed_but_is_read_by_id(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user)
    ordinary = _create(auth_client, version, examples, {"name": "ordinary"})
    quick = _create(auth_client, version, examples, {"name": "quick"})
    _mark_run(quick, {"kind": "quick_test"})

    response = _list(auth_client, dataset)

    assert _ids(response) == [ordinary["id"]]
    assert response.json()["result"]["total"] == 1
    assert response.json()["result"]["has_more"] is False
    detail = auth_client.get(
        reverse("experiment-run-detail", kwargs={"run_id": quick["id"]})
    )
    assert detail.status_code == status.HTTP_200_OK
    assert detail.json()["result"]["id"] == quick["id"]


def test_run_on_a_quick_test_host_is_not_listed_but_is_read_by_id(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user)
    ordinary = _create(auth_client, version, examples, {"name": "ordinary"})
    hosted = _create(auth_client, version, examples, {"name": "hosted"})
    _host_of(hosted, dataset, user)

    response = _list(auth_client, dataset)

    assert _ids(response) == [ordinary["id"]]
    assert response.json()["result"]["total"] == 1
    detail = auth_client.get(
        reverse("experiment-run-detail", kwargs={"run_id": hosted["id"]})
    )
    assert detail.status_code == status.HTTP_200_OK


def test_runs_with_a_null_free_metadata_are_still_listed(
    auth_client, organization, workspace, user
):
    dataset, version, examples = _dataset(organization, workspace, user)
    named = _create(auth_client, version, examples, {"name": "named"})
    other = _create(auth_client, version, examples, {"kind": "regression"})

    assert sorted(_ids(_list(auth_client, dataset))) == sorted(
        [named["id"], other["id"]]
    )
