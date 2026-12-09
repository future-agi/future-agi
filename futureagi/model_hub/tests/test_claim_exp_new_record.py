"""Claim proof: recording preferences never widen experiment tenancy.

Create/snapshot/idempotent record success is covered by test_experiment_recording
and test_experiment_recording_create. These requests exercise the distinct
recording-settings PUT branch with two authenticated organizations.
"""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.tests.test_experiment_create_admission import START, V2
from model_hub.tests.test_experiment_v2_results_tenancy import tenants  # noqa: F401

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


def stored(experiment):
    return ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).values().get()


@pytest.mark.parametrize("owner,outsider", [("a", "b"), ("b", "a")])
def test_foreign_actor_cannot_read_or_change_recording_preferences(
    tenants, owner, outsider
):
    experiment = tenants[owner]["exp"]["experiment"]
    url = f"{V2}{experiment.pk}/"
    before = stored(experiment)
    client = tenants[outsider]["client"]
    with patch(START) as start:
        read = client.get(url)
        changed = client.put(
            url,
            {"record": False, "start_from_experiment_id": None},
            format="json",
        )
    assert read.status_code == 404, read.content
    assert changed.status_code == 404, changed.content
    assert changed.json() == {"status": False, "result": "Experiment not found"}
    assert stored(experiment) == before
    start.assert_not_called()
    own = tenants[owner]["client"].get(url)
    assert own.status_code == 200, own.content
    assert own.json()["result"]["record"] is True
    assert own.json()["result"]["start_from_experiment_id"] is None


def test_foreign_start_from_is_refused_atomically_on_owned_experiment(tenants):
    experiment = tenants["a"]["exp"]["experiment"]
    source = tenants["b"]["exp"]["experiment"]
    before, source_before = stored(experiment), stored(source)
    with patch(START) as start:
        response = tenants["a"]["client"].put(
            f"{V2}{experiment.pk}/",
            {"record": False, "start_from_experiment_id": str(source.pk)},
            format="json",
        )
    assert response.status_code == 404, response.content
    assert response.json() == {"status": False, "result": "Source experiment not found"}
    assert stored(experiment) == before
    assert stored(source) == source_before
    start.assert_not_called()


def test_owned_source_preferences_round_trip_without_execution(tenants):
    actor = tenants["a"]
    experiment = actor["exp"]["experiment"]
    source = ExperimentsTable.no_workspace_objects.create(
        name="Recording claim source",
        dataset=experiment.dataset,
        user=actor["user"],
    )
    before, source_before = stored(experiment), stored(source)
    choices = {"record": False, "start_from_experiment_id": str(source.pk)}
    with patch(START) as start:
        response = actor["client"].put(f"{V2}{experiment.pk}/", choices, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["status"] is True
    read = actor["client"].get(f"{V2}{experiment.pk}/")
    assert read.status_code == 200, read.content
    for result in (response.json()["result"], read.json()["result"]):
        assert result["record"] is False
        assert result["start_from_experiment_id"] == str(source.pk)
        assert result["metadata"] == {}
    saved = stored(experiment)
    assert saved["run_metadata"]["_futureagi_run_write"]["recording"] == choices
    assert saved["run_policy"] == before["run_policy"]
    assert stored(source) == source_before
    start.assert_not_called()


def test_other_workspace_recording_preferences_are_not_found(tenants):
    actor = tenants["a"]
    experiment = actor["exp"]["experiment"]
    sibling = Workspace.no_workspace_objects.create(
        name="Recording claim sibling workspace",
        organization=actor["org"],
        created_by=actor["user"],
        is_default=False,
    )
    Dataset.no_workspace_objects.filter(pk=experiment.dataset_id).update(
        workspace=sibling,
    )
    before = stored(experiment)
    with patch(START) as start:
        response = actor["client"].put(
            f"{V2}{experiment.pk}/", {"record": False}, format="json"
        )
    assert response.status_code == 404, response.content
    assert response.json() == {"status": False, "result": "Experiment not found"}
    assert stored(experiment) == before
    start.assert_not_called()
