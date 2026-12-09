"""A frozen public link re-checks its stored copy on every read.

A frozen link stores its projection when it is made. One made before the
public-results checks may hold a capture version's rows, outputs of a legacy
experiment not bound to the version, or a quick test; reading it never shows
them, while what was public stays as it was frozen.
"""

import uuid

import pytest
from django.apps import apps

from model_hub.models.dataset_share import DatasetPublicLink
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)

pytestmark = pytest.mark.django_db

QUICK = {"kind": "quick_test"}


@pytest.fixture
def dataset(organization, workspace, user):
    return Dataset.no_workspace_objects.create(
        name="Frozen examples",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )


def frozen_link(auth_client, dataset, workspace, experiments=True):
    response = auth_client.put(
        f"/model-hub/workspaces/{workspace.pk}/sharing-policy/",
        {"public_links": True},
        format="json",
    )
    assert response.status_code == 200, response.content
    created = auth_client.post(
        "/tracer/shared-links/",
        {
            "resource_type": "dataset",
            "resource_id": str(dataset.pk),
            "access_type": "public",
            "expires_in_days": 7,
            "version": "frozen",
            "include": {"rows": True, "experiments": experiments, "feedback": False},
        },
        format="json",
    )
    assert created.status_code == 201, created.content
    return created.json()["result"]


def saved_version(auth_client, dataset, row):
    response = auth_client.post(
        f"/model-hub/datasets/{dataset.pk}/versions/",
        {"items": [{"input": {"question": "Frozen"}, "legacy_row_id": str(row.pk)}]},
        format="json",
    )
    assert response.status_code == 201
    version_id = response.json()["result"]["id"]
    item = apps.get_model("model_hub", "DatasetVersionItem").objects.get(
        dataset_version_id=version_id
    )
    return version_id, item


def test_a_frozen_link_made_before_the_checks_drops_unbound_and_quick_outputs(
    auth_client, api_client, dataset, workspace, user
):
    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    version_id, item = saved_version(auth_client, dataset, row)
    kept = ExperimentRun.no_workspace_objects.create(
        dataset_version_id=version_id, task_kind="external", status="completed"
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=kept, example_id=item.example_id, output="Kept answer", status="completed"
    )
    link = frozen_link(auth_client, dataset, workspace)
    # What a link made before the checks could have stored next to it.
    unbound = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Unbound legacy"
    )
    variant = ExperimentDatasetTable.no_workspace_objects.create(
        experiment=unbound, name="Variant"
    )
    host = ExperimentsTable.no_workspace_objects.create(
        dataset=dataset, user=user, name="Quick test 1a2b", run_metadata=QUICK
    )
    quick = ExperimentRun.no_workspace_objects.create(
        dataset_version_id=version_id,
        experiment=host,
        task_kind="external",
        status="completed",
        metadata=QUICK,
    )
    record = DatasetPublicLink.objects.get(link_id=link["id"])
    stored = record.payload["snapshot"]["experiments"]
    example = str(item.example_id)
    for run_id, name, output in (
        (f"legacy:{variant.pk}:{uuid.uuid4()}", "Unbound legacy · Variant", "Unbound"),
        (str(quick.pk), "Quick test 1a2b", "Quick answer"),
    ):
        stored["runs"].append(
            {
                "run_id": run_id,
                "label": "Run",
                "name": name,
                "total": 1,
                "scored": 0,
                "metrics": [],
            }
        )
        stored["results"].setdefault(example, []).append(
            {"run_id": run_id, "output": output, "evals": []}
        )
    record.save(update_fields=["payload"])
    data = api_client.get(f"/tracer/shared/{link['token']}/").json()["data"]
    assert [run["run_id"] for run in data["experiments"]["runs"]] == [str(kept.pk)]
    assert data["experiments"]["results"] == {
        example: [{"run_id": str(kept.pk), "output": "Kept answer", "evals": []}]
    }


def test_a_frozen_link_to_a_capture_version_is_turned_off(
    auth_client, api_client, dataset, workspace
):
    row = Row.no_workspace_objects.create(dataset=dataset, order=1)
    version_id, _ = saved_version(auth_client, dataset, row)
    link = frozen_link(auth_client, dataset, workspace, experiments=False)
    url = f"/tracer/shared/{link['token']}/"
    assert api_client.get(url).status_code == 200
    # A link made before the checks could have frozen an experiment's capture.
    apps.get_model("model_hub", "DatasetVersion").objects.filter(pk=version_id).update(
        metadata={"capture": "native-snapshot-v1"}
    )
    assert api_client.get(url).status_code == 404
