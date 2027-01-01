"""'Re-score this eval' on the runs of HTTP endpoints, with the request the page sends.

Two endpoints of one experiment answer once; their stored answers are scored again
in new runs, and no endpoint is called.
"""

import copy
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from conftest import WorkspaceAwareAPIClient
from model_hub.models.choices import StatusType
from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.tests import test_experiment_classic_fallback as helpers
from model_hub.tests.test_annotation_queues_api import create_workspace_admin_user

pytestmark = pytest.mark.django_db

dataset = helpers.dataset
worker = helpers.worker
built_in_evaluator = helpers.built_in_evaluator
saved_evaluator = helpers.saved_evaluator
agent_version = helpers.agent_version


class _TwoEndpoints:
    """The request of helpers._Endpoint with a second endpoint."""

    def __init__(self, client):
        self.client = client

    def post(self, url, payload, **options):
        (first,) = payload["prompt_config"]
        names = ("Plain bot", "Polite bot")
        payload = {
            **payload,
            "prompt_config": [{**first, "name": name} for name in names],
        }
        return self.client.post(url, payload, **options)


class _One(helpers._Endpoint):
    """One endpoint of the experiment: helpers._Endpoint, for a given source."""

    def __init__(self, both, binding):
        self.__dict__.update(copy.copy(both.__dict__))
        self.run, self.source = binding.run, binding.variant

    def answer(self, *answers):
        with (
            patch.object(helpers, "_runs", return_value=[self.run]),
            patch.object(
                type(self.experiment.experiment_datasets),
                "get",
                return_value=self.source,
            ),
        ):
            super().answer(*answers)


@pytest.fixture
def endpoints(auth_client, dataset, built_in_evaluator, saved_evaluator, worker):
    """One finished experiment: the first endpoint passes, the second fails."""
    from model_hub.services import http_experiment_source as http

    both = helpers._Endpoint(
        _TwoEndpoints(auth_client),
        dataset,
        ("Short answer", built_in_evaluator, {}),
        ("Judge", saved_evaluator, {}),
    )
    bindings = NativeRunBinding.objects.select_related("run", "variant").filter(
        snapshot__experiment=both.experiment
    )
    ones = [_One(both, b) for b in bindings.order_by("run__ordinal")]
    for one, answer in zip(ones, ('{"a": 1}', "plain text"), strict=True):
        one.answer(answer)
        one.score()
        http.finish_http_source(*one.ids, one.admission)
    ExperimentsTable.objects.filter(pk=both.experiment.pk).update(
        status=StatusType.COMPLETED.value
    )
    both.runs = helpers._runs(both.experiment)
    assert [run.status for run in both.runs] == ["completed"] * 2
    return both


def _rescore(client, experiment, headers=None, **body):
    with patch(helpers.START_CELLS, return_value="wf-again") as start:
        response = client.post(
            f"{helpers.CREATE}{experiment.id}/rerun-cells/",
            body,
            format="json",
            **(headers or {}),
        )
    return response, start


def _work(experiment, start):
    from tfc.temporal.experiments.activities import _mark_experiment_running_sync

    with patch(
        "tfc.utils.outbound_destination.request",
        side_effect=AssertionError("the endpoint was called again"),
    ):
        _mark_experiment_running_sync(str(experiment.id))
        helpers._work(experiment, start)


def _values(run, metric):
    return [
        ref["value"]
        for item in ExperimentRunItem.objects.filter(run=run)
        for ref in item.score_refs
        if ref["metric_id"] == str(metric.id)
    ]


def test_the_newest_runs_of_two_endpoints_are_scored_again(auth_client, endpoints):
    experiment, metric = endpoints.experiment, endpoints.metrics["Short answer"]
    body = {
        "user_eval_metric_ids": [str(metric.id)],
        "source_ids": [str(run.id) for run in endpoints.runs],
    }

    # First the estimate: one score per stored answer, and nothing starts.
    planned, start = _rescore(auth_client, experiment, **body, dry_run=True)
    assert planned.status_code == 200, planned.data
    plan = planned.data["result"]["plan"]
    assert plan["cells"] == 2
    assert {run["run_id"] for run in plan["runs"]} == set(body["source_ids"])
    start.assert_not_called()

    response, start = _rescore(auth_client, experiment, **body)
    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert set(start.call_args.kwargs["native_runs"]) == set(body["source_ids"])

    # One admission at a time, as before.
    again, start_again = _rescore(
        auth_client, experiment, **{**body, "source_ids": body["source_ids"][:1]}
    )
    assert again.status_code in (400, 409), again.data
    start_again.assert_not_called()

    _work(experiment, start)
    first, second, *children = helpers._runs(experiment)
    assert [run.status for run in children] == ["completed"] * 2
    assert [_values(run, metric) for run in children] == [[1], [0]]
    # The runs they start from keep their scores, of both evaluations.
    judge = endpoints.metrics["Judge"]
    assert [_values(run, metric) for run in (first, second)] == [[1], [0]]
    assert [len(_values(run, judge)) for run in (first, second, *children)] == [
        1,
        1,
        0,
        0,
    ]


@override_settings(DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED=True)
def test_an_agents_run_is_scored_again_by_the_same_request(
    auth_client, dataset, agent_version, saved_evaluator, worker
):
    from model_hub.views.experiment_runner import (
        _prepare_native_graph_row,
        _run_native_graph_row,
    )
    from tfc.temporal.experiments.activities import (
        _check_experiment_dataset_status_sync,
        _setup_native_graph,
    )

    agent = {
        "agent_id": str(agent_version.graph_id),
        "agent_version": str(agent_version.id),
    }
    evaluation = {
        "template_id": str(saved_evaluator.id),
        "name": "Judge",
        "config": {"mapping": {"text": "output"}},
    }
    with patch(helpers.START, return_value="wf") as start:
        response = auth_client.post(
            helpers.CREATE,
            {
                "name": "Agent experiment",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "prompt_config": [agent],
                "user_eval_metrics": [evaluation],
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    ids = str(experiment.id), str(experiment.snapshot_dataset_id)
    (context,) = start.call_args.kwargs["native_runs"].values()
    setup = _setup_native_graph(*ids, context["config_id"], context)
    for row in setup["row_ids"]:
        ready = _prepare_native_graph_row(*ids, context["config_id"], row, context)
        _run_native_graph_row(
            *ids,
            row,
            context,
            graph_execution_id=ready["graph_execution_id"],
            graph_version_id=setup["graph_version_id"],
            input_payload=ready["input_payload"],
        )
    _check_experiment_dataset_status_sync(setup["experiment_dataset_id"], context)
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )
    (producer,) = helpers._runs(experiment)
    metric = experiment.user_eval_template_ids.get()

    response, start = _rescore(
        auth_client,
        experiment,
        user_eval_metric_ids=[str(metric.id)],
        source_ids=[str(producer.id)],
    )

    assert response.status_code == 200, response.data
    helpers._work(experiment, start)
    _, child = helpers._runs(experiment)
    assert (child.task_kind, child.status) == ("graph", "completed")
    assert _values(child, metric) == [0]


def test_picked_rows_of_a_run_that_was_scored_again(auth_client, endpoints):
    """'Score with…' on a selection, and a re-score of a re-score."""
    experiment, metric = endpoints.experiment, endpoints.metrics["Judge"]
    _, start = _rescore(
        auth_client,
        experiment,
        user_eval_metric_ids=[str(metric.id)],
        source_ids=[str(endpoints.runs[1].id)],
    )
    _work(experiment, start)
    child = helpers._runs(experiment)[-1]
    item = ExperimentRunItem.objects.get(run=child)
    cell = {
        "column_id": str(child.native_binding.output_column_id),
        "run_id": str(child.id),
        "example_id": str(item.example_id),
    }

    response, start = _rescore(
        auth_client, experiment, user_eval_metric_ids=[str(metric.id)], cells=[cell]
    )
    assert response.status_code == 200, response.data
    assert list(start.call_args.kwargs["native_runs"]) == [str(child.id)]
    _work(experiment, start)
    newest = helpers._runs(experiment)[-1]
    assert newest.pk != child.pk
    assert (newest.status, _values(newest, metric)) == ("completed", [0])

    # Another run's output column is not this run's cell.
    other = endpoints.runs[0].native_binding.output_column_id
    refused, start = _rescore(
        auth_client,
        experiment,
        user_eval_metric_ids=[str(metric.id)],
        cells=[{**cell, "column_id": str(other)}],
    )
    assert refused.status_code == 400, refused.data
    start.assert_not_called()


def test_an_endpoints_run_is_scored_with_a_picked_version(auth_client, endpoints):
    """'Re-score #N on vN': the version the request names, not today's."""
    experiment, metric = endpoints.experiment, endpoints.metrics["Judge"]
    version = EvalTemplateVersion.objects.get(eval_template=metric.template)
    body = {
        "user_eval_metric_ids": [str(metric.id)],
        "source_ids": [str(endpoints.runs[0].id)],
        "evaluator_version_ids": {str(metric.id): str(version.id)},
    }
    key = {"HTTP_IDEMPOTENCY_KEY": "rescore-on-v1"}

    response, start = _rescore(auth_client, experiment, key, **body)
    assert response.status_code == 200, response.data
    # The same key again is the same request: nothing is scored twice.
    again, _ = _rescore(auth_client, experiment, key, **body)
    assert again.status_code == 200, again.data
    _work(experiment, start)

    *_, child = runs = helpers._runs(experiment)
    assert len(runs) == 3
    (pin,) = child.evaluator_versions
    assert pin["evaluator_version_id"] == str(version.id)
    assert (child.status, _values(child, metric)) == ("completed", [1])


@pytest.mark.parametrize("named", [True, False])
def test_a_colleagues_rescore_names_the_colleague(
    auth_client, endpoints, workspace, user, named
):
    """In the experiment's audit log, with picked runs and without."""
    experiment = endpoints.experiment
    colleague = create_workspace_admin_user(workspace.organization, workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=colleague)
    client.set_workspace(workspace)
    body = {"user_eval_metric_ids": [str(endpoints.metrics["Short answer"].id)]}
    if named:
        body["source_ids"] = [str(run.id) for run in endpoints.runs]

    response, _ = _rescore(client, experiment, **body)
    assert response.status_code == 200, response.data

    ExperimentRun.no_workspace_objects.filter(
        experiment=experiment, started_at__isnull=True
    ).update(started_at=timezone.now())
    log = auth_client.get(
        "/model-hub/audit/", {"scope": f"experiment:{experiment.pk}"}
    ).json()
    assert {
        entry["target"]["label"]: (entry["actor"] or {}).get("name")
        for entry in log["entries"]
    } == {
        "#1": user.name,
        "#2": user.name,
        "#3": colleague.name,
        "#4": colleague.name,
    }


def test_what_cannot_be_scored_again_says_why(
    auth_client, endpoints, dataset, built_in_evaluator
):
    experiment, metric = endpoints.experiment, endpoints.metrics["Judge"]
    ids = [str(metric.id)]
    one, two = (str(run.id) for run in endpoints.runs)
    _, start = _rescore(
        auth_client, experiment, user_eval_metric_ids=ids, source_ids=[one]
    )
    _work(experiment, start)
    newest = str(helpers._runs(experiment)[-1].id)
    ExperimentsTable.objects.filter(pk=experiment.pk).update(name="The first one")
    elsewhere = helpers._Endpoint(auth_client, dataset, ("Own", built_in_evaluator, {}))
    foreign_run = str(helpers._runs(elsewhere.experiment)[0].id)
    foreign_metric = str(elsewhere.metrics["Own"].id)

    for body, said in (
        # An older and a newer run of one endpoint.
        ({"user_eval_metric_ids": ids, "source_ids": [one, newest]}, "one run of each"),
        ({"user_eval_metric_ids": ids, "source_ids": [two, foreign_run]}, "not found"),
        ({"user_eval_metric_ids": [foreign_metric], "source_ids": [two]}, "outside"),
    ):
        refused, start = _rescore(auth_client, experiment, **body)
        assert refused.status_code == 400, refused.data
        assert said in str(refused.data)
        start.assert_not_called()
    assert len(helpers._runs(experiment)) == 3
