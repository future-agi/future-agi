"""Try a prompt on one dataset row: POST datasets/{dataset_id}/quick-tests/.

A quick test is a one-row native run on a hidden host experiment. Only
workflow dispatch is replaced; routes, validation, tenant scope, snapshot
capture, native run creation and PostgreSQL persistence stay real.

Every refusal must write nothing and dispatch nothing. A quick test must never
show up in experiment lists or change the next suggested experiment name, but
its experiment detail and its run (with include=quick_tests) stay readable.
"""

from unittest.mock import patch
from uuid import uuid4

import pytest
from django.urls import resolve

from accounts.models.workspace import Workspace
from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.experiment_run_writes import _planned
from model_hub.tests import test_experiment_v2_results_tenancy as tenancy
from model_hub.tests.test_experiment_append_variant import prompt
from tfc.middleware.workspace_context import workspace_context

tenants = tenancy.tenants

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
START = "tfc.temporal.experiments.start_experiment_v2_workflow"
SUBSET_START = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"
V2 = "/model-hub/experiments/v2"


@pytest.fixture
def world(tenants):
    """Tenant A's dataset with two rows, a prompt version and an ordinary
    experiment on the same dataset (created today)."""
    actor = tenants["a"]
    with workspace_context(
        actor["workspace"], organization=actor["org"], user=actor["user"]
    ):
        _, version = prompt(actor, "Quick prompt")
        dataset = Dataset.no_workspace_objects.create(
            name="Quick source",
            organization=actor["org"],
            workspace=actor["workspace"],
            user=actor["user"],
            source=DatasetSourceChoices.BUILD.value,
            column_order=[],
            column_config={},
        )
        column = Column.objects.create(
            dataset=dataset,
            name="input",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(column.id)]
        dataset.save(update_fields=["column_order"])
        rows = [Row.objects.create(dataset=dataset, order=n) for n in (10, 20)]
        for n, row in enumerate(rows):
            Cell.objects.create(
                dataset=dataset, column=column, row=row, value=f"quick-input-{n}"
            )
        ordinary = ExperimentsTable.no_workspace_objects.create(
            name="Ordinary experiment",
            dataset=dataset,
            user=actor["user"],
            experiment_type="llm",
            prompt_config=[],
            status=StatusType.COMPLETED.value,
        )
    return {
        "actor": actor,
        "other": tenants["b"],
        "dataset": dataset,
        "column": column,
        "rows": rows,
        "version": version,
        "ordinary": ordinary,
    }


def quick_url(dataset_id):
    return f"/model-hub/datasets/{dataset_id}/quick-tests/"


def quick_test(world, **overrides):
    body = {
        "row_id": str(world["rows"][0].id),
        "trials": 1,
        "config": {
            "kind": "prompt",
            "prompt_version_id": str(world["version"].id),
            "model": {
                "id": "gpt-4o-mini",
                "params": {"temperature": 0, "max_tokens": 64},
            },
        },
    }
    body.update(overrides)
    return body


def post_quick_test(world, body, client=None, dataset_id=None, **headers):
    with (
        patch(START, return_value="quick-workflow") as full,
        patch(SUBSET_START, return_value="quick-subset") as subset,
    ):
        response = (client or world["actor"]["client"]).post(
            quick_url(dataset_id or world["dataset"].id),
            body,
            format="json",
            **headers,
        )
    return response, full, subset


def stored():
    return {
        "experiments": ExperimentsTable.all_objects.count(),
        "runs": ExperimentRun.all_objects.count(),
        "datasets": Dataset.all_objects.count(),
        "rows": Row.all_objects.count(),
        "bindings": NativeRunBinding.objects.count(),
    }


def assert_no_dispatch(full, subset):
    full.assert_not_called()
    subset.assert_not_called()


def assert_refused(world, body, status, client=None, dataset_id=None, **headers):
    before = stored()
    response, full, subset = post_quick_test(
        world, body, client=client, dataset_id=dataset_id, **headers
    )
    assert response.status_code == status, response.content
    # The view's own JSON refusal, not Django's HTML page for an unknown URL.
    assert response.get("Content-Type", "").startswith("application/json"), (
        response.content
    )
    assert response.json()["status"] is False
    assert_no_dispatch(full, subset)
    assert stored() == before
    return response


def start_quick_test(world):
    response, full, subset = post_quick_test(world, quick_test(world))
    assert response.status_code == 202, response.content
    assert full.call_count + subset.call_count == 1
    return response.json()["result"]


def listed_ids(response):
    assert response.status_code == 200, response.content
    return tenancy._ids(response)


def lists(world):
    client = world["actor"]["client"]
    dataset_id = str(world["dataset"].id)
    return {
        "v2-list": listed_ids(client.get(f"{V2}/list/", {"dataset_id": dataset_id})),
        "experiment-detail": listed_ids(
            client.get(
                "/model-hub/experiment-detail/",
                {"dataset_id": dataset_id, "page": 1},
            )
        ),
        "experiments-data": listed_ids(
            client.get("/model-hub/experiments/data/", {"dataset_id": dataset_id})
        ),
    }


def suggested_name(world):
    response = world["actor"]["client"].get(f"{V2}/suggest-name/{world['dataset'].id}/")
    assert response.status_code == 200, response.content
    return response.json()["result"]["suggested_name"]


def catalog(world, **params):
    response = world["actor"]["client"].get(
        f"/model-hub/datasets/{world['dataset'].id}/runs/", params
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]["results"]


def test_quick_test_route_is_registered(world):
    assert resolve(quick_url(world["dataset"].id)).url_name == "dataset-quick-tests"


def _with_config(**changes):
    def change(body):
        body["config"].update(changes)

    return change


def _with_model(**changes):
    def change(body):
        body["config"]["model"].update(changes)

    return change


def _without(key):
    def change(body):
        body.pop(key)

    return change


def _with(**changes):
    def change(body):
        body.update(changes)

    return change


@pytest.mark.parametrize(
    "change",
    [
        _with(unexpected=True),
        _with_config(unexpected=True),
        _with_model(unexpected=True),
        _with(trials=0),
        _with(trials=2),
        _with(trials=3),
        _with(trials=4),
        _without("row_id"),
        _with_config(kind="agent"),
        _with_config(prompt_version_id="not-a-uuid"),
        _with_model(id=""),
        _with_model(id="   "),
    ],
    ids=[
        "unknown-key",
        "unknown-config-key",
        "unknown-model-key",
        "zero-trials",
        "two-trials",
        "three-trials",
        "four-trials",
        "missing-row",
        "agent-kind",
        "invalid-prompt-version",
        "empty-model",
        "blank-model",
    ],
)
def test_invalid_request_is_rejected_before_any_write(world, change):
    body = quick_test(world)
    change(body)
    assert_refused(world, body, 400)


def test_idempotency_key_is_rejected_before_any_write(world):
    assert_refused(world, quick_test(world), 400, HTTP_IDEMPOTENCY_KEY="retry-1")


def test_draft_prompt_version_is_rejected_before_any_write(world):
    actor = world["actor"]
    with workspace_context(
        actor["workspace"], organization=actor["org"], user=actor["user"]
    ):
        _, draft = prompt(actor, "Draft prompt", draft=True)
    body = quick_test(world)
    body["config"]["prompt_version_id"] = str(draft.id)
    assert_refused(world, body, 400)


@pytest.mark.parametrize("boundary", ["organization", "workspace"])
def test_other_scope_cannot_start_a_quick_test(world, boundary):
    actor = world["actor"]
    other = world["other"]["client"]
    if boundary == "workspace":
        sibling = Workspace.no_workspace_objects.create(
            organization=actor["org"],
            created_by=actor["user"],
            name="Sibling workspace",
            is_default=False,
            is_active=True,
        )
        other = WorkspaceAwareAPIClient()
        other.force_authenticate(user=actor["user"])
        other.set_workspace(sibling)
    try:
        response = assert_refused(world, quick_test(world), 404, client=other)
        assert b"quick-input-" not in response.content
    finally:
        if boundary == "workspace":
            other.stop_workspace_injection()


def test_prompt_version_of_another_tenant_is_not_found(world):
    other = world["other"]
    with workspace_context(
        other["workspace"], organization=other["org"], user=other["user"]
    ):
        _, foreign = prompt(other, "Foreign prompt")
    body = quick_test(world)
    body["config"]["prompt_version_id"] = str(foreign.id)
    assert_refused(world, body, 404)


def test_unknown_prompt_version_is_not_found(world):
    body = quick_test(world)
    body["config"]["prompt_version_id"] = str(uuid4())
    assert_refused(world, body, 404)


def test_row_of_another_dataset_is_not_found(world):
    foreign_row = world["actor"]["exp"]["row"]
    assert foreign_row.dataset_id != world["dataset"].id
    assert_refused(world, quick_test(world, row_id=str(foreign_row.id)), 404)


def test_deleted_row_is_not_found(world):
    row = world["rows"][0]
    Row.all_objects.filter(pk=row.pk).update(deleted=True)
    assert_refused(world, quick_test(world, row_id=str(row.id)), 404)


def test_unknown_row_is_not_found(world):
    assert_refused(world, quick_test(world, row_id=str(uuid4())), 404)


def test_experiment_snapshot_dataset_is_not_found(world):
    exp = world["actor"]["exp"]
    snapshot = exp["experiment"].snapshot_dataset
    assert snapshot.source == DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value
    assert_refused(
        world,
        quick_test(world, row_id=str(exp["snapshot_row"].id)),
        404,
        dataset_id=snapshot.id,
    )


def test_quick_test_runs_the_chosen_row_once_on_a_hidden_host(world):
    row = world["rows"][1]
    before = set(ExperimentsTable.all_objects.values_list("id", flat=True))
    response, full, subset = post_quick_test(
        world, quick_test(world, row_id=str(row.id))
    )
    assert response.status_code == 202, response.content
    payload = response.json()
    assert payload["status"] is True
    assert set(payload["result"]) == {"run_id", "experiment_id"}
    assert full.call_count + subset.call_count == 1

    created = ExperimentsTable.all_objects.exclude(id__in=before)
    assert created.count() == 1
    host = created.get()
    assert str(host.id) == payload["result"]["experiment_id"]
    assert host.dataset_id == world["dataset"].id
    assert host.run_metadata.get("kind") == "quick_test"

    snapshot_rows = Row.no_workspace_objects.filter(dataset=host.snapshot_dataset)
    assert snapshot_rows.count() == 1
    values = Cell.no_workspace_objects.filter(
        row=snapshot_rows.get(), column__source_id=str(world["column"].id)
    ).values_list("value", flat=True)
    assert list(values) == ["quick-input-1"]

    runs = ExperimentRun.no_workspace_objects.filter(experiment=host)
    assert runs.count() == 1
    run = runs.get()
    assert str(run.id) == payload["result"]["run_id"]
    assert run.metadata.get("kind") == "quick_test"
    assert run.status == "queued"
    assert NativeRunBinding.objects.filter(run=run).count() == 1

    example = NativeExampleBinding.objects.select_related("version_item").get(
        snapshot__experiment=host
    )
    assert example.source_row_id == row.id
    assert _planned(run) == {(str(example.version_item.example_id), 1)}


def test_quick_test_stays_out_of_experiment_lists(world):
    ordinary = str(world["ordinary"].id)
    for name, ids in lists(world).items():
        assert ordinary in ids, name
    result = start_quick_test(world)
    for name, ids in lists(world).items():
        assert result["experiment_id"] not in ids, name
        assert ordinary in ids, name


def test_quick_test_does_not_change_the_suggested_name(world):
    before = suggested_name(world)
    start_quick_test(world)
    assert suggested_name(world) == before


def test_quick_test_experiment_detail_is_readable(world):
    result = start_quick_test(world)
    response = world["actor"]["client"].get(f"{V2}/{result['experiment_id']}/")
    assert response.status_code == 200, response.content


def test_quick_test_run_is_listed_only_with_include(world):
    result = start_quick_test(world)
    assert result["run_id"] not in {run["run_id"] for run in catalog(world)}
    included = {run["run_id"]: run for run in catalog(world, include="quick_tests")}
    assert result["run_id"] in included
    run = included[result["run_id"]]
    assert (run["kind"], run["listed"], run["recorded"]) == (
        "quick_test",
        False,
        False,
    )
