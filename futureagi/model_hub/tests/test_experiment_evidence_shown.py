"""What an experiment keeps, as its pages read it: the trace of a prompt run, the
answers of its review queues, and who started its runs."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.annotation_queues import ReviewResultItem
from model_hub.models.develop_dataset import Column
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.tests import test_experiment_classic_fallback as prompt_runs
from model_hub.tests import test_experiment_run_sources as endpoint_runs
from model_hub.tests.test_annotation_queues_api import create_workspace_admin_user
from model_hub.tests.test_experiment_review_items import _label, _runs, _start
from tracer.models.trace import Trace
from tracer.serializers.trace import TraceDetailResponseSerializer

# Shared fixtures, bound by name so pytest finds them in this module.
dataset = prompt_runs.dataset
built_in_evaluator = prompt_runs.built_in_evaluator
worker = prompt_runs.worker
evaluator = endpoint_runs.evaluator

pytestmark = pytest.mark.django_db

QUEUES = "/model-hub/annotation-queues/"
STORED_TRACE = (
    "tracer.services.clickhouse.v2.query_builders.trace_detail."
    "TraceDetailHandlerV2.fetch"
)
MESSAGES = [{"role": "user", "content": "What is the capital of France?"}]


# --- the trace of a prompt run ----------------------------------------------


def _answered(answer, metadata):
    """The provider's reply to the messages it was sent, as the runner reads both."""

    @contextmanager
    def sent_messages():
        yield {"messages": MESSAGES}

    return (
        patch(prompt_runs.PROVIDER, return_value=(answer, {"metadata": metadata})),
        patch("model_hub.utils.model_endpoints.capture_llm_messages", sent_messages),
    )


def _prompt_experiment(client, dataset, prompt_version, evaluator, metadata):
    with patch(prompt_runs.START, return_value="wf") as start:
        created = client.post(
            prompt_runs.CREATE,
            prompt_runs._payload(dataset, prompt_version, evaluator),
            format="json",
        )
    assert created.status_code == 200, created.data
    experiment = ExperimentsTable.objects.get(id=created.data["result"]["id"])
    provider, messages = _answered("Paris", metadata)
    with provider, messages:
        prompt_runs._work(experiment, start)
    return experiment


def _opened(client, trace_id):
    """GET a trace that no project of the organization has."""
    with patch(STORED_TRACE, side_effect=Trace.DoesNotExist("scope_searched")):
        response = client.get(f"/tracer/trace/{trace_id}/")
    assert response.status_code == 200, response.data
    assert TraceDetailResponseSerializer(data=response.json()).is_valid()
    return response.json()["result"]


@override_settings(OTEL_ENABLED=False)
def test_the_trace_of_a_prompt_run_opens_like_any_other(
    auth_client, dataset, prompt_version, built_in_evaluator, worker
):
    experiment = _prompt_experiment(
        auth_client,
        dataset,
        prompt_version,
        built_in_evaluator,
        {
            "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
            "cost": {"total_cost": 0.000087, "pricing_source": "available_models"},
        },
    )
    item = ExperimentRunItem.objects.filter(run__experiment=experiment).first()

    result = _opened(auth_client, item.trace_id)

    (whole,) = result["observation_spans"]
    (call,) = whole["children"]
    root, model = whole["observation_span"], call["observation_span"]
    assert (root["name"], root["observation_type"]) == ("native.prompt.trial", "chain")
    assert (model["name"], model["model"]) == ("gpt-4o", "gpt-4o")
    assert model["observation_type"] == "llm"
    assert model["parent_span_id"] == root["id"] == item.root_span_id
    for span in (root, model):
        assert span["trace"] == str(item.trace_id)
        assert span["latency_ms"] is not None
        assert span["end_time"] >= span["start_time"]
        assert (span["output"], span["status"]) == ("Paris", "OK")
    # The row by its column names, and what the model was really sent.
    names = set(
        Column.objects.filter(dataset=dataset, deleted=False).values_list(
            "name", flat=True
        )
    )
    assert root["input"] and set(root["input"]) <= names
    assert model["input"] == MESSAGES
    assert (result["trace"]["input"], result["trace"]["output"]) == (
        root["input"],
        "Paris",
    )
    # The tokens and the cost are the model call's, counted once.
    assert (root["total_tokens"], root["cost"]) == (None, None)
    assert (model["prompt_tokens"], model["completion_tokens"]) == (7, 5)
    assert model["cost"] == pytest.approx(0.000087)
    summary = result["summary"]
    assert (summary["total_spans"], summary["total_tokens"]) == (2, 12)
    assert summary["total_cost"] == pytest.approx(0.000087)
    assert summary["span_type_counts"] == {"chain": 1, "llm": 1}
    assert result["graph"]["edges"] == [{"from": root["id"], "to": model["id"]}]


@override_settings(OTEL_ENABLED=False)
def test_a_cost_nobody_knows_is_not_shown_as_free(
    auth_client, dataset, prompt_version, built_in_evaluator, worker
):
    experiment = _prompt_experiment(
        auth_client, dataset, prompt_version, built_in_evaluator, {}
    )
    item = ExperimentRunItem.objects.filter(run__experiment=experiment).first()

    result = _opened(auth_client, item.trace_id)

    (whole,) = result["observation_spans"]
    assert whole["children"][0]["observation_span"]["cost"] is None
    assert result["summary"]["total_cost"] is None


# --- the answers of a review queue ------------------------------------------


def _reviewed_pair(client, workspace, user, answers):
    """An experiment of two runs, and a blind review of it with these answers."""
    dataset, items, runs = _runs(
        workspace, ["four", "five"], examples=len(answers), input={"question": "2 + 2"}
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Two bots", dataset=dataset, user=user
    )
    ExperimentRun.no_workspace_objects.filter(pk__in=[run.pk for run in runs]).update(
        experiment=experiment
    )
    label = _label(workspace, pairwise=True)
    rows = [str(item.example_id) for item in items]
    created = _start(client, dataset, rows, runs, label)
    for item_id, answer in zip(created["item_ids"], answers, strict=True):
        saved = client.post(
            f"{QUEUES}{created['queue_id']}/items/{item_id}/annotations/submit/",
            {
                "annotations": [
                    {"label_id": str(label.pk), "value": {"selected": [answer]}}
                ]
            },
            format="json",
        )
        assert saved.status_code == 200, saved.data
    return experiment, [str(run.pk) for run in runs], rows


def _votes(client, experiment, run_a, run_b):
    response = client.get(
        f"/model-hub/experiments/v2/{experiment.pk}/pairwise/summary/",
        {"run_a": run_a, "run_b": run_b},
    )
    assert response.status_code == 200, response.data
    return response.json()


def test_the_answers_of_a_review_queue_count_beside_the_results(
    auth_client, workspace, user
):
    experiment, (first, second), rows = _reviewed_pair(
        auth_client, workspace, user, ["A", "B", "Tie", "A"]
    )
    # Which answer stood on the left changes nothing: the stored letter is a run.
    assert ReviewResultItem.objects.count() == 4

    assert _votes(auth_client, experiment, first, second) == {
        "a_wins": 2,
        "b_wins": 1,
        "ties": 1,
        "rows_reviewed": 4,
        "rows_total": 4,
        "mine": dict(zip(rows, ["a", "b", "tie", "a"], strict=True)),
    }
    # Asked for the other way round, the letters go with the runs.
    turned = _votes(auth_client, experiment, second, first)
    assert (turned["a_wins"], turned["b_wins"], turned["ties"]) == (1, 2, 1)

    # A vote beside the results is one more for a new row, and the last word on
    # a row the same person answered in the queue.
    voted = auth_client.post(
        f"/model-hub/experiments/v2/{experiment.pk}/pairwise/",
        {"run_a": first, "run_b": second, "row_id": rows[0], "winner": "b"},
        format="json",
    )
    assert voted.status_code == 204, voted.data
    after = _votes(auth_client, experiment, first, second)
    assert (after["a_wins"], after["b_wins"], after["rows_reviewed"]) == (1, 2, 4)
    assert after["mine"][rows[0]] == "b"


def test_a_colleague_s_review_counts_but_is_not_yours(auth_client, workspace, user):
    experiment, (first, second), _ = _reviewed_pair(
        auth_client, workspace, user, ["A", "B"]
    )
    colleague = create_workspace_admin_user(workspace.organization, workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=colleague)
    client.set_workspace(workspace)

    seen = _votes(client, experiment, first, second)

    assert (seen["a_wins"], seen["b_wins"], seen["mine"]) == (1, 1, {})


# --- who started a run ------------------------------------------------------


def _starts(client, experiment):
    """The audit log's run starts, newest first: the run and the person named."""
    ExperimentRun.no_workspace_objects.filter(
        experiment=experiment, started_at__isnull=True
    ).update(started_at=timezone.now())
    response = client.get("/model-hub/audit/", {"scope": f"experiment:{experiment.pk}"})
    assert response.status_code == 200, response.content
    body = response.json()
    return body, [
        (entry["target"]["label"], (entry["actor"] or {}).get("name"))
        for entry in body["entries"]
    ]


def test_the_audit_log_names_who_started_a_run(
    auth_client, dataset, prompt_version, built_in_evaluator, user
):
    with patch(prompt_runs.START, return_value="wf"):
        created = auth_client.post(
            prompt_runs.CREATE,
            prompt_runs._payload(dataset, prompt_version, built_in_evaluator),
            format="json",
        )
    assert created.status_code == 200, created.data
    experiment = ExperimentsTable.objects.get(id=created.data["result"]["id"])

    body, starts = _starts(auth_client, experiment)

    assert starts == [("#1", user.name)]
    assert body["entries"][0]["actor"]["id"] == str(user.pk)
    assert body["actors"] == [{"id": str(user.pk), "name": user.name}]
    only = auth_client.get(
        "/model-hub/audit/",
        {"scope": f"experiment:{experiment.pk}", "actor": str(user.pk)},
    )
    assert only.json()["total"] == 1


def test_a_re_run_of_an_endpoint_names_the_person_who_asked(
    auth_client, dataset, evaluator, workspace, user
):
    created = endpoint_runs._create(
        auth_client,
        dataset,
        evaluator,
        {
            "target_type": "http",
            "http": {
                "url": "https://example.com/reply",
                "method": "POST",
                "headers": [],
                "body_template": '{"message": "{{customer}}"}',
                "output_path": "$.reply",
                "streaming": False,
                "audio": "text",
            },
            "variable_mapping": {
                "customer": str(Column.objects.filter(dataset=dataset).first().id)
            },
        },
    )
    experiment, _, _ = endpoint_runs._run(
        created, lambda call: endpoint_runs._reply({"reply": "hello"})
    )
    ExperimentRun.no_workspace_objects.filter(experiment=experiment).update(
        status="completed", completed_at=timezone.now()
    )
    ExperimentsTable.no_workspace_objects.filter(pk=experiment.pk).update(
        status="Completed"
    )
    colleague = create_workspace_admin_user(workspace.organization, workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=colleague)
    client.set_workspace(workspace)
    with patch(prompt_runs.START, return_value="wf"):
        again = client.post(
            prompt_runs.RERUN,
            {"experiment_ids": [str(experiment.id)]},
            format="json",
        )
    assert again.status_code == 200, again.data

    _, starts = _starts(auth_client, experiment)
    assert starts == [("#2", colleague.name), ("#1", user.name)]

    # Somebody who left the organization is not named.
    OrganizationMembership.no_workspace_objects.filter(user=colleague).update(
        is_active=False
    )
    _, starts = _starts(auth_client, experiment)
    assert starts == [("#2", None), ("#1", user.name)]
