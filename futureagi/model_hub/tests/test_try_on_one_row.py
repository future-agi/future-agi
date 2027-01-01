"""Try on one row, from the wizard's request to the attempt it shows.

The reads are the ones the screen makes: the run by its id until it is over, then
the results of that run alone, first the grid and then its one row in full.
"""

from unittest.mock import patch

import pytest

from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.native_run_recording import (
    finish_native_run,
    record_attempt,
    start_attempt,
)
from model_hub.tests.test_carry_over_create import START, dataset  # noqa: F401

pytestmark = pytest.mark.django_db


def _try(client, dataset, prompt_version):  # noqa: F811
    row = dataset.row_set.filter(deleted=False).order_by("order")[1]
    with patch(START, return_value="wf-1") as start:
        response = client.post(
            f"/model-hub/datasets/{dataset.id}/quick-tests/",
            {
                "row_id": str(row.id),
                "trials": 1,
                "config": {
                    "kind": "prompt",
                    "prompt_version_id": str(prompt_version.id),
                    "model": {"id": "gpt-4o", "params": {"temperature": 0.2}},
                },
            },
            format="json",
        )
    assert response.status_code == 202, response.data
    start.assert_called_once()
    return response.data["result"]["run_id"]


def _record(dataset, run_id, **attempt):  # noqa: F811
    run = ExperimentRun.no_workspace_objects.get(id=run_id)
    snapshot = NativeRunBinding.objects.get(run=run).snapshot
    # Only the tried row was copied.
    (link,) = NativeExampleBinding.objects.filter(snapshot=snapshot)
    key = {
        "dataset": dataset,
        "run_id": run.id,
        "snapshot_row_id": link.snapshot_row_id,
        "attempt_key": f"{run.id}-1",
    }
    start_attempt(**key)
    record_attempt(**key, **attempt)
    finish_native_run(dataset=dataset, run_id=run.id)


def _run(client, run_id):
    response = client.get(f"/model-hub/experiment-runs/{run_id}/")
    assert response.status_code == 200, response.data
    return response.data["result"]


def _attempt(client, dataset, run_id):  # noqa: F811
    url = f"/model-hub/datasets/{dataset.id}/results/"
    base = {"runs": run_id, "baseline": "none"}
    grid = client.get(url, {**base, "page": 0, "page_size": 1})
    assert grid.status_code == 200, grid.content
    (row,) = grid.json()["result"]["rows"]
    full = client.get(url, {**base, "example_id": row["example_id"], "full": True})
    assert full.status_code == 200, full.content
    return full.json()["result"]["rows"][0]["results"][run_id]["trials_detail"][0]


def test_a_try_is_followed_by_its_run_and_shows_its_output(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
):
    run_id = _try(auth_client, dataset, prompt_version)
    waiting = _run(auth_client, run_id)
    assert waiting["status"] in ("draft", "queued", "running")

    _record(dataset, run_id, status="completed", output="hello", latency_ms=7)

    over = _run(auth_client, run_id)
    assert over["status"] == "completed"
    assert over["item_counts"]["completed"] == 1
    trial = _attempt(auth_client, dataset, run_id)
    assert trial["output"] == "hello"
    assert trial["status"] == "completed"
    assert trial["wall_ms"] == 7
    # A try is no experiment of the dataset: its list does not count it.
    listed = auth_client.get(f"/model-hub/datasets/{dataset.id}/runs/")
    assert listed.status_code == 200, listed.data
    assert run_id not in str(listed.data)


def test_a_failed_try_is_over_and_says_why(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
):
    run_id = _try(auth_client, dataset, prompt_version)
    _record(dataset, run_id, status="failed", error={"message": "no such model"})

    over = _run(auth_client, run_id)
    assert over["item_counts"]["failed"] == 1
    assert over["status"] not in ("draft", "queued", "running")
    trial = _attempt(auth_client, dataset, run_id)
    assert trial["output"] is None
    assert "no such model" in str(trial["error"])


def test_a_try_never_changes_the_dataset(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
):
    before = [
        (cell.id, cell.value, cell.updated_at)
        for cell in dataset.cell_set.order_by("id")
    ]
    columns = set(dataset.column_set.values_list("id", flat=True))

    run_id = _try(auth_client, dataset, prompt_version)
    _record(dataset, run_id, status="completed", output="hello")

    assert before == [
        (cell.id, cell.value, cell.updated_at)
        for cell in dataset.cell_set.order_by("id")
    ]
    assert columns == set(dataset.column_set.values_list("id", flat=True))
    host = ExperimentsTable.objects.get()
    assert host.run_metadata["kind"] == "quick_test"
