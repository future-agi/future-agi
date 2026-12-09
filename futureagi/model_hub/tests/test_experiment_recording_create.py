"""Native create persists recording choices and proven source identity."""

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811

from unittest.mock import patch

import pytest

from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.tests.test_experiment_create_admission import START, V2, payload
from model_hub.tests.test_experiment_v2_results_tenancy import tenants  # noqa: F401

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize("record", [False, True])
def test_create_snapshots_recording_and_source_without_reusing_results(
    tenants,
    record,
    settings,
):
    settings.EXPERIMENT_SCOPE_ENABLED = True
    actor = tenants["a"]
    source = actor["exp"]["experiment"]
    body = {
        **payload(actor),
        "record": record,
        "start_from_experiment_id": str(source.id),
    }
    source_runs = list(
        ExperimentRun.no_workspace_objects.filter(
            experiment=source,
        ).values()
    )
    with patch(START, return_value="accepted") as start:
        response = actor["client"].post(V2, body, format="json")
        assert response.status_code == 200, response.content
        start.assert_called_once()
    experiment = ExperimentsTable.no_workspace_objects.get(
        name=body["name"],
        dataset_id=body["dataset_id"],
    )
    assert experiment.run_policy == {}
    assert experiment.run_metadata["_futureagi_run_write"]["recording"] == {
        "record": record,
        "start_from_experiment_id": str(source.id),
    }
    binding = NativeRunBinding.objects.select_related("run").get(
        snapshot__experiment=experiment,
    )
    state = binding.run.metadata["_futureagi_run_write"]["recording"]
    assert state == {
        "recorded": record,
        "start_from_experiment_id": str(source.id),
    }
    detail = actor["client"].get(f"{V2}{experiment.id}/")
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["metadata"] == {}
    assert detail.json()["result"]["record"] is record
    assert detail.json()["result"]["start_from_experiment_id"] == str(source.id)
    row = detail.json()["result"]["runs"][0]
    assert row["run_id"] == str(binding.run_id)
    assert row["recorded"] is record
    before = ExperimentRun.no_workspace_objects.filter(pk=binding.run_id).values().get()
    with patch(START, side_effect=AssertionError("Must not execute")):
        recorded = actor["client"].post(
            f"{V2}{experiment.id}/runs/{binding.run_id}/record/",
            {},
            format="json",
        )
    assert recorded.status_code == 200, recorded.content
    assert recorded.json() == {
        "status": True,
        "result": {
            "run_id": str(binding.run_id),
            "label": row["label"],
            "recorded": True,
            "listed": True,
        },
    }
    before["metadata"]["_futureagi_run_write"]["recording"]["recorded"] = True
    assert (
        ExperimentRun.no_workspace_objects.filter(
            pk=binding.run_id,
        )
        .values()
        .get()
        == before
    )
    assert (
        list(
            ExperimentRun.no_workspace_objects.filter(
                experiment=source,
            ).values()
        )
        == source_runs
    )


def test_create_refuses_other_tenant_source_before_any_write(tenants):
    actor = tenants["a"]
    body = {
        **payload(actor),
        "record": False,
        "start_from_experiment_id": str(tenants["b"]["exp"]["experiment"].id),
    }
    before = ExperimentsTable.no_workspace_objects.count()
    with patch(START) as start:
        response = actor["client"].post(V2, body, format="json")
    assert response.status_code == 404, response.content
    assert response.json()["detail"] == "Source experiment not found"
    assert ExperimentsTable.no_workspace_objects.count() == before
    start.assert_not_called()
