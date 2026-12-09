"""Recording preferences do not change a bound stored-output execution."""

from copy import deepcopy

import pytest

from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.experiment_recording import recording_metadata
from model_hub.services.experiment_run_writes import _RUN_KEY, RunWriteError
from model_hub.services.http_run_recording import validate_http_binding
from model_hub.tests.test_http_stored_evaluations import (
    _assert_parent_unchanged,
    _evidence,
    _finish_stored,
    _run,
    _scoring_only,
    _start_stored,
    _synthetic_score,
    _terminal,
    _worker,
)
from model_hub.tests.test_http_stored_evaluations import tenants as tenants

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]


@pytest.fixture(autouse=True)
def recording_scope(settings):
    settings.EXPERIMENT_SCOPE_ENABLED = True


def _preferences(world, legacy):
    preferences = {
        "record": True,
        "start_from_experiment_id": str(world.actor["exp"]["experiment"].pk),
    }
    world.experiment.run_policy = {"error_policy": "zero"}
    if legacy:
        # Existing bindings can hash recording fields. Keep that policy intact.
        world.experiment.run_policy.update(preferences)
    else:
        world.experiment.run_metadata = recording_metadata(
            world.experiment.run_metadata,
            preferences,
        )
    world.experiment.save(update_fields=["run_policy", "run_metadata"])
    return preferences


def _change_preferences(world):
    response = world.actor["client"].put(
        f"/model-hub/experiments/v2/{world.experiment.pk}/",
        {"record": False, "start_from_experiment_id": None},
        format="json",
    )
    assert response.status_code == 200, response.content
    detail = response.json()["result"]
    assert detail["record"] is False
    assert detail["start_from_experiment_id"] is None
    assert detail["metadata"] == {}
    world.experiment.refresh_from_db()
    assert world.experiment.run_metadata[_RUN_KEY]["recording"] == {
        "record": False,
        "start_from_experiment_id": None,
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_active_stored_evaluation_keeps_its_binding_and_seals_receipts(tenants, legacy):
    world = _terminal(tenants)
    preferences = _preferences(world, legacy)
    parent = _evidence(world)
    policy = deepcopy(world.experiment.run_policy)
    with _scoring_only() as starts:
        context = _start_stored(world, starts)
        child = _run(world, context["execution_id"])
        identity = deepcopy(child.metadata["native_identity"])
        assert child.metadata[_RUN_KEY]["recording"] == {
            "recorded": True,
            "start_from_experiment_id": preferences["start_from_experiment_id"],
        }
        with _synthetic_score(world, context) as evaluate:
            first, *remaining = world.links
            assert _worker(world, context, first)["status"] == "COMPLETED"
            before_settings = _evidence(world)
            _change_preferences(world)
            assert world.experiment.run_policy == policy
            assert _evidence(world) == before_settings
            assert sum(start.call_count for start in starts) == 1
            for link in remaining:
                assert _worker(world, context, link)["status"] == "COMPLETED"
        assert evaluate.call_count == len(world.links)
        sealed = _finish_stored(world, context)
        assert sealed.metadata["native_identity"] == identity
        assert sealed.metadata[_RUN_KEY]["recording"] == {
            "recorded": True,
            "start_from_experiment_id": preferences["start_from_experiment_id"],
        }
        for link in world.links:
            item = sealed.items.get(example_id=link.version_item.example_id)
            source = identity["evaluation_sources"][str(link.snapshot_row_id)]
            parent_item = _run(world).items.get(pk=source["item_id"])
            assert item.output == parent_item.output
            assert item.status == "completed"
            assert len(item.score_refs) == 1
            assert item.score_refs[0]["value"] == 0.75
            assert item.score_refs[0]["explanation"] == "stored answer checked"
            assert item.metadata[_RUN_KEY]["result_receipt"]["payload_hash"]
        _assert_parent_unchanged(world, parent)
        after = _evidence(world)
        assert after["bindings"] == before_settings["bindings"]
        completed_before = [
            item for item in before_settings["items"] if item["status"] == "completed"
        ]
        completed_ids = {item["id"] for item in completed_before}
        assert [
            item for item in after["items"] if item["id"] in completed_ids
        ] == completed_before
        with _synthetic_score(world, context) as replay:
            for link in world.links:
                assert _worker(world, context, link)["status"] == "COMPLETED"
        replay.assert_not_called()
        assert _evidence(world) == after
        assert sum(start.call_count for start in starts) == 1


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        {"error_policy": "exclude"},
        {"limits": {"timeout_s": 10}},
    ],
)
def test_execution_policy_changes_still_invalidate_active_binding(
    tenants,
    legacy,
    change,
):
    world = _terminal(tenants)
    _preferences(world, legacy)
    with _scoring_only() as starts:
        context = _start_stored(world, starts)
        _change_preferences(world)
        before = _evidence(world)
        binding = NativeRunBinding.objects.select_related(
            "run__experiment",
            "snapshot",
            "variant",
            "output_column",
        ).get(run_id=context["run_id"])
        validate_http_binding(binding, binding.run, world.dataset)
        world.experiment.run_policy = {**world.experiment.run_policy, **change}
        world.experiment.save(update_fields=["run_policy"])
        binding.run.experiment.refresh_from_db()
        with pytest.raises(RunWriteError) as error:
            validate_http_binding(binding, binding.run, world.dataset)
        assert str(error.value) == (
            "HTTP stored evaluation identity is incomplete or stale"
        )
        assert _evidence(world) == before
        assert sum(start.call_count for start in starts) == 1
