"""Admission limits remain honest and immutable native plans stay verifiable."""

from uuid import uuid4

import pytest

from model_hub.models.experiments import ExperimentRun
from model_hub.services.experiment_run_writes import _planned
from model_hub.tests import test_experiment_iterate_dock as contracts
from model_hub.tests.test_experiment_iterate_dock import (
    assert_no_dispatch,
    iteration,
    post_iteration,
    session_url,
    stored_runs,
)

tenants = contracts.tenants
world = contracts.world

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.mark.parametrize(
    "extra",
    [
        {"trials": 2},
        {"trials": 3},
        {"carry_over": True, "scope": {"type": "rows", "row_ids": [str(uuid4())]}},
    ],
)
def test_unsupported_execution_settings_refuse_before_writes(world, extra):
    before = stored_runs(world)
    response, full, subset = post_iteration(world, iteration(world, **extra))
    assert response.status_code == 400
    assert_no_dispatch(full, subset)
    assert stored_runs(world) == before


def test_selected_example_has_a_verifiable_native_plan(world):
    example = world["parent"].dataset_version.items.first().example_id
    response, full, subset = post_iteration(
        world, iteration(world, scope={"type": "rows", "row_ids": [str(example)]})
    )
    assert response.status_code == 200, response.content
    run = ExperimentRun.no_workspace_objects.get(pk=response.json()["result"]["run_id"])
    assert _planned(run) == {(str(example), 1)}
    full.assert_not_called()
    subset.assert_called_once()


def test_unknown_example_is_not_disclosed_or_staged(world):
    before = stored_runs(world)
    response, full, subset = post_iteration(
        world, iteration(world, scope={"type": "rows", "row_ids": [str(uuid4())]})
    )
    assert response.status_code == 404
    assert_no_dispatch(full, subset)
    assert stored_runs(world) == before
    response = world["actor"]["client"].post(
        session_url(world), {"draft": {"rows": [str(uuid4())]}}, format="json"
    )
    assert response.status_code == 404
    assert stored_runs(world) == before


def test_active_parent_still_blocks_new_admission(world):
    ExperimentRun.no_workspace_objects.filter(pk=world["parent"].pk).update(
        status="running"
    )
    before = stored_runs(world)
    response, full, subset = post_iteration(world, iteration(world))
    assert response.status_code == 400
    assert_no_dispatch(full, subset)
    assert stored_runs(world) == before
