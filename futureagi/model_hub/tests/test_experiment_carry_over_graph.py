"""Carrying unchanged rows of a graph (agent) variant over from an earlier experiment.

Real create, setup, graph recorder and evaluator runner; only the provider
call and the evaluator engine are stand-ins, as in the other graph tests.
A ran its graph on three rows; one row then changed. B, on the same graph
version and evaluator, names A as the source: the two unchanged rows keep A's
result and only the changed row is sent to a worker.
"""

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.experiments import (
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.experiment_submit import STATE_KEY
from model_hub.services.native_run_projection import project_run
from model_hub.tests.test_experiment_stop_graph_rows import (  # noqa: F401
    STEP_CALL,
    graph_world,
    node_cells,
    prepare,
    run_control_off,
    run_row,
    stored_run,
    transports,
)
from model_hub.tests.test_native_prompt_create_bridge import (  # noqa: F401
    native_eval_transport,
    native_fixture_evaluator,
    native_preflight,
)
from model_hub.tests.test_native_prompt_create_bridge import tenants as tenants
from tfc.temporal.experiments import activities

pytestmark = pytest.mark.django_db(transaction=True)

START = "tfc.temporal.experiments.start_experiment_v2_workflow"
V2 = "/model-hub/experiments/v2/"


def run_source(world):
    """Play the worker for every row, then seal the run."""
    answers = iter(range(1, 1000))
    stack, _, _ = transports()
    with (
        stack,
        patch(
            STEP_CALL,
            autospec=True,
            side_effect=lambda *a, **k: (f"answer {next(answers)}", {}),
        ),
    ):
        for row_id in world["rows"]:
            run_row(world, row_id, prepare(world, row_id))
    activities._check_experiment_dataset_status_sync(
        str(world["binding"].variant_id), native_context=world["context"]
    )
    run = stored_run(world)
    assert run.status == "completed", run.status
    return run


def create_target(world, change_row):
    """The dataset moves (one row changes); B carries from A."""
    dataset = world["experiment"].dataset
    column = Column.no_workspace_objects.get(dataset=dataset, name="query")
    if change_row is None:
        Row.no_workspace_objects.filter(dataset=dataset, order=2).update(deleted=True)
    else:
        Cell.no_workspace_objects.filter(
            dataset=dataset, column=column, row__order=1
        ).update(value=change_row)
    body = {
        **world["body"],
        "name": f"carry-graph-{uuid.uuid4().hex}",
        "carry_over_from_experiment_id": str(world["experiment"].id),
    }
    with patch(START, return_value="carry-graph") as start:
        response = world["actor"]["client"].post(
            V2, body, format="json", HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex
        )
    assert response.status_code == 200, response.content
    target = ExperimentsTable.no_workspace_objects.get(name=body["name"])
    return response, target, start


def test_unchanged_graph_row_is_carried_and_the_changed_row_runs(tenants):
    world = graph_world(tenants["a"], rows=3)
    source_run = run_source(world)
    response, target, start = create_target(world, "a different question")
    summary = response.json()["carry_over"]
    assert summary["carried"] == 2 and summary["to_run"] == 1
    assert summary["variants"][0]["reason"] is None
    binding = NativeRunBinding.objects.get(snapshot__experiment=target)
    items = list(
        ExperimentRunItem.no_workspace_objects.filter(run=binding.run, deleted=False)
    )
    assert len(items) == 2
    source_items = {
        str(i.example_id): i for i in source_run.items.filter(deleted=False)
    }
    for item in items:
        origin = source_items[str(item.example_id)]
        assert item.metadata["carried"] is True
        assert item.metadata["carried_from"]["item_id"] == str(origin.id)
        assert item.status == "completed" and item.output == origin.output
    # Its cells are the earlier answers, on this experiment's own columns.
    source_plan = world["binding"].run.metadata["native_identity"]["graph_plan"]
    plan = binding.run.metadata["native_identity"]["graph_plan"]
    assert set(plan["node_column_mapping"].values()).isdisjoint(
        source_plan["node_column_mapping"].values()
    )
    rows_of = {
        str(link.version_item.example_id): link.snapshot_row_id
        for link in binding.snapshot.examples.select_related("version_item")
    }
    source_rows = {
        str(link.version_item.example_id): link.snapshot_row_id
        for link in world["binding"].snapshot.examples.select_related("version_item")
    }
    for item in items:
        example = str(item.example_id)
        for node_id, column in plan["node_column_mapping"].items():
            mine = Cell.no_workspace_objects.get(
                column_id=column, row_id=rows_of[example], deleted=False
            )
            theirs = Cell.no_workspace_objects.get(
                column_id=source_plan["node_column_mapping"][node_id],
                row_id=source_rows[example],
                deleted=False,
            )
            assert mine.value == theirs.value and mine.value.startswith("answer")
        # Scores name this run's own evaluator pins and columns.
        pins = {str(p["metric_id"]) for p in binding.run.evaluator_versions}
        assert {r["metric_id"] for r in item.score_refs} == pins
        state = item.metadata["native_graph"]
        assert state["sealed"] is True
        assert all(
            key.split(":")[0] in plan["terminal_column_ids"]
            for key in state["evaluator_results"]
        )
        from model_hub.services.stored_graph_evaluations import graph_outputs

        assert set(graph_outputs(item)) == set(plan["terminal_column_ids"])
    # One row is left for the worker.
    state = target.snapshot_dataset.dataset_config[STATE_KEY]
    sent = next(iter(state["execution_plan"]["targets"].values()))
    assert len(sent["snapshot_row_ids"]) == 1
    assert project_run(binding.run, dataset=target.dataset)["counts"]["completed"] == 2


def test_graph_variant_with_every_row_unchanged_is_carried_and_sealed(tenants):
    world = graph_world(tenants["a"], rows=3)
    run_source(world)
    response, target, start = create_target(world, None)
    summary = response.json()["carry_over"]
    assert summary["carried"] == 2 and summary["to_run"] == 0
    assert summary["variants"][0]["reason"] is None
    binding = NativeRunBinding.objects.get(snapshot__experiment=target)
    assert binding.run.status == "completed" and binding.run.completed_at
    assert binding.run.items.filter(deleted=False).count() == 2
    sent = next(
        iter(
            target.snapshot_dataset.dataset_config[STATE_KEY]["execution_plan"][
                "targets"
            ].values()
        )
    )
    assert sent["snapshot_row_ids"] == []
