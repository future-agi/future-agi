"""How a row's trials become its one value: chosen at create, read in the results.

The experiment is created by the request the New experiment wizard sends, its
trials are recorded as the worker records them, and the table is read through the
results endpoint.
"""

import pytest

from model_hub.models.experiments import ExperimentsTable
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeRunBinding,
)
from model_hub.services.native_run_binding import RunWriteError, _settings
from model_hub.services.native_run_projection import project_run
from model_hub.services.native_run_recording import (
    finish_native_run,
    record_attempt,
    start_attempt,
)
from model_hub.tests import test_results_launch_reads as reads
from model_hub.tests.test_carry_over_create import (  # noqa: F401
    _create,
    _metric,
    _prompt,
    _runs,
    dataset,
    evaluator,
)
from model_hub.tests.test_carry_over_create import _settings as _body

pytestmark = pytest.mark.django_db

# Each row's three trials: a score, or None for a trial that failed.
TRIES = {0: (1, 1, 1), 1: (1, 0, 0), 2: (1, None, None)}


def _record(dataset, run, row_order, link):  # noqa: F811
    for number, value in enumerate(TRIES[row_order], start=1):
        attempt = {
            "dataset": dataset,
            "run_id": run.id,
            "snapshot_row_id": link.snapshot_row_id,
            "attempt_key": f"{run.id}-{link.id}-{number}",
            "trial_number": number,
        }
        start_attempt(**attempt)
        if value is None:
            record_attempt(**attempt, status="failed", error={"message": "no answer"})
            continue
        record_attempt(
            **attempt,
            status="completed",
            output=f"answer-{number}",
            latency_ms=5,
            score_refs=[
                {
                    "metric_id": pin["metric_id"],
                    "evaluator_version_id": pin["evaluator_version_id"],
                    "status": "assessed",
                    "value": value,
                }
                for pin in run.evaluator_versions
            ],
        )


def _finished(client, dataset, prompt_version, evaluator, **settings):  # noqa: F811
    response, _ = _create(
        client,
        _body(
            dataset,
            [_prompt(prompt_version)],
            [_metric(evaluator, dataset)],
            trials=3,
            **settings,
        ),
    )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    (run,) = _runs(experiment)
    links = NativeExampleBinding.objects.filter(
        snapshot=NativeRunBinding.objects.get(run=run).snapshot
    )
    for link in links:
        _record(dataset, run, link.row_order, link)
    finish_native_run(dataset=dataset, run_id=run.id)
    return experiment, run


def _summary(client, dataset, run):  # noqa: F811
    summary = reads.result(
        reads.read(client, dataset, runs=str(run.id), baseline="none")
    )["summary"]
    (metric,) = summary["metrics"]
    return summary, metric, summary["aggregates"][metric["key"]][str(run.id)]


@pytest.mark.parametrize(
    ("reducer", "key", "value"),
    [
        ({"kind": "median"}, "median", 1 / 3),
        ({"kind": "mode"}, "mode", 2 / 3),
        ({"kind": "max"}, "max", 1),
        ({"kind": "pass_at_k"}, "pass_at_k", 1),
        ({"kind": "pass_hat_k"}, "pass_hat_k", 1 / 3),
        ({"kind": "at_least", "n": 2}, "at_least:2", 1 / 3),
    ],
)
def test_the_chosen_rule_is_kept_by_the_run_and_read_in_the_results(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
    evaluator,  # noqa: F811
    reducer,
    key,
    value,
):
    experiment, run = _finished(
        auth_client, dataset, prompt_version, evaluator, trial_reducer=reducer
    )

    assert project_run(run, dataset=dataset)["trial_reducer"] == reducer
    summary, metric, entry = _summary(auth_client, dataset, run)
    assert summary["runs"][0]["trial_reducer"] == reducer
    assert metric["run_reducers"] == {str(run.id): reducer}
    assert entry["run_reducer"] == key
    assert entry["reducers"][key]["value"] == pytest.approx(value)
    assert entry["reducers"][key]["n"] == 3
    detail = auth_client.get(f"/model-hub/experiments/v2/{experiment.id}/")
    assert detail.status_code == 200, detail.data
    assert detail.data["result"]["trial_reducer"] == reducer


def test_without_a_choice_a_row_is_the_mean_of_its_trials(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
    evaluator,  # noqa: F811
):
    _, run = _finished(auth_client, dataset, prompt_version, evaluator)

    summary, metric, entry = _summary(auth_client, dataset, run)
    assert summary["runs"][0]["trial_reducer"] is None
    assert metric["run_reducers"] == {}
    assert entry["run_reducer"] is None
    assert entry["value"] == pytest.approx((1 + 1 / 3 + 1) / 3)


@pytest.mark.parametrize(
    ("trials", "reducer"),
    [
        (1, {"kind": "median"}),
        (3, {"kind": "at_least", "n": 4}),
        (3, {"kind": "at_least"}),
        (3, {"kind": "median", "n": 2}),
        (3, {"kind": "best"}),
        (3, {"kind": "max", "k": 3}),
    ],
)
def test_a_rule_the_runs_could_not_follow_is_refused_and_nothing_is_created(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
    evaluator,  # noqa: F811
    trials,
    reducer,
):
    response, start = _create(
        auth_client,
        _body(
            dataset,
            [_prompt(prompt_version)],
            [_metric(evaluator, dataset)],
            trials=trials,
            trial_reducer=reducer,
        ),
    )

    assert response.status_code == 400, response.data
    assert "trial_reducer" in str(response.data)
    start.assert_not_called()
    assert not ExperimentsTable.objects.exists()


def test_a_run_with_a_spend_cap_is_created(
    auth_client,
    dataset,  # noqa: F811
    prompt_version,
    evaluator,  # noqa: F811
):
    response, start = _create(
        auth_client,
        _body(
            dataset,
            [_prompt(prompt_version)],
            [_metric(evaluator, dataset)],
            limits={"max_cost_usd": 2.5},
        ),
    )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    settings = NativeRunBinding.objects.get().effective_settings
    assert settings["max_cost_usd"] == 2.5


def test_a_run_never_stores_a_rule_its_trials_cannot_follow():
    with pytest.raises(RunWriteError):
        _settings(None, {"trials": 2, "trial_reducer": {"kind": "at_least", "n": 3}})
