"""Traces already sent to Observe are scored as an experiment run on a dataset."""

import uuid
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.urls import reverse

from accounts.models.workspace import Workspace
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services.experiment_run_read import plan_identities
from model_hub.tests.test_experiment_run_api import _dataset_fixture
from tracer.models.project import Project

pytestmark = pytest.mark.usefixtures("urlconf_loaded_without_workspace_context")

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _span(span_id, key_value, *, minutes=0, output="answer", **extra):
    return {
        "trace_id": f"trace-{span_id}",
        "id": span_id,
        "start_time": T0 + timedelta(minutes=minutes),
        "name": "root",
        "status": "OK",
        "status_message": "",
        "latency_ms": 250,
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
        "input": "question",
        "output": output,
        "attrs_string": {"example_id": key_value} if key_value is not None else {},
        "attrs_number": {},
        "attrs_bool": {},
        "span_attributes": {},
        **extra,
    }


def _project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"observe-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def world(organization, workspace, user, monkeypatch):
    from model_hub.services import trace_run_source
    from model_hub.tasks.user_evaluation import process_evaluation_single_task

    monkeypatch.setattr(process_evaluation_single_task, "apply_async", Mock())
    dataset, version, examples = _dataset_fixture(organization, workspace, user)
    examples[1].external_id = "row-two"
    examples[1].save(update_fields=["external_id"])
    template = EvalTemplate.no_workspace_objects.create(
        name="trace-output-check",
        organization=organization,
        workspace=workspace,
        owner="user",
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["answer"],
            "output": "score",
        },
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=deepcopy(template.config),
        criteria="Check the answer",
        model="turing_large",
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="trace-output-binding",
        organization=organization,
        workspace=workspace,
        user=user,
        dataset=dataset,
        template=template,
        config={"config": {}, "reason_column": True},
    )
    reader = Mock(return_value=[])
    monkeypatch.setattr(trace_run_source, "_default_read_spans", reader)
    return SimpleNamespace(
        dataset=dataset,
        version=version,
        examples=examples,
        metric=metric,
        reader=reader,
        project=_project(organization, workspace),
        organization=organization,
        workspace=workspace,
        user=user,
    )


def _post(client, world, **overrides):
    body = {
        "dataset_version_id": str(world.version.id),
        "project_id": str(world.project.id),
        "evaluator_metric_ids": [str(world.metric.id)],
        **overrides,
    }
    return client.post(
        reverse("dataset-trace-runs", kwargs={"dataset_id": world.dataset.id}),
        body,
        format="json",
    )


@pytest.mark.django_db
def test_matched_spans_become_recorded_rows_scored_by_the_evaluators(
    auth_client, world
):
    first, second = world.examples
    world.reader.return_value = [
        _span("s1", str(first.example_id), minutes=1, output='{"answer": "yes"}'),
        _span("s2", "row-two", minutes=2, output="plain text"),
    ]

    response = _post(auth_client, world)

    assert response.status_code == 200, response.json()
    result = response.json()["result"]
    assert (result["matched"], result["unmatched"], result["duplicates"]) == (2, 0, 0)
    assert result["spans_read"] == 2
    assert result["run"]["task_kind"] == "external"
    assert result["run"]["status"] == "completed"
    run = ExperimentRun.objects.get(id=result["run"]["id"])
    items = {
        item.example_id: item
        for item in ExperimentRunItem.no_workspace_objects.filter(run=run)
    }
    one, two = items[first.example_id], items[second.example_id]
    assert one.output == {"answer": "yes"}
    assert two.output == "plain text"
    assert (one.trace_id, one.root_span_id) == ("trace-s1", "s1")
    assert one.latency_ms == 250
    assert one.token_usage == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }
    assert one.trial_number == 1
    # the run's evaluator scores the recorded rows in its own child run
    assert [entry["metric_id"] for entry in result["scoring"]] == [str(world.metric.id)]
    child = ExperimentRun.objects.get(id=result["scoring"][0]["run_id"])
    assert child.status == "queued"
    assert child.dataset_version_id == world.version.id
    assert [b["metric_id"] for b in child.evaluator_versions] == [str(world.metric.id)]
    assert {i["example_id"] for i in plan_identities(child)} == {
        str(first.example_id),
        str(second.example_id),
    }


@pytest.mark.django_db
def test_spans_with_no_matching_row_are_listed_and_never_guessed(auth_client, world):
    world.reader.return_value = [
        _span("s1", str(world.examples[0].example_id)),
        _span("s2", str(uuid.uuid4())),
        _span("s3", None),
        _span("s4", "not-a-row"),
    ]

    response = _post(auth_client, world)

    result = response.json()["result"]
    assert (result["matched"], result["unmatched"]) == (1, 3)
    assert result["unmatched_span_ids"] == ["s2", "s3", "s4"]
    assert result["spans_read"] == 4
    run = ExperimentRun.objects.get(id=result["run"]["id"])
    assert ExperimentRunItem.no_workspace_objects.filter(run=run).count() == 1


@pytest.mark.django_db
def test_a_project_of_another_workspace_is_not_found(
    auth_client, world, organization, user
):
    other = Workspace.objects.create(
        name="Other Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    foreign = _project(organization, other)
    world.reader.return_value = [_span("s1", str(world.examples[0].example_id))]
    before = ExperimentRun.objects.count()

    response = _post(auth_client, world, project_id=str(foreign.id))

    assert response.status_code == 404
    world.reader.assert_not_called()
    assert ExperimentRun.objects.count() == before


@pytest.mark.django_db
def test_two_spans_for_one_row_become_trials_in_start_order(auth_client, world):
    key = str(world.examples[0].example_id)
    world.reader.return_value = [
        _span("late", key, minutes=9, output="second"),
        _span("early", key, minutes=1, output="first"),
    ]

    response = _post(auth_client, world)

    result = response.json()["result"]
    assert (result["matched"], result["duplicates"]) == (2, 1)
    items = ExperimentRunItem.no_workspace_objects.filter(
        run_id=result["run"]["id"]
    ).order_by("trial_number")
    assert [(i.trial_number, i.root_span_id, i.output) for i in items] == [
        (1, "early", "first"),
        (2, "late", "second"),
    ]


@pytest.mark.django_db
def test_more_than_the_span_cap_is_refused_with_the_cap_named(auth_client, world):
    key = str(world.examples[0].example_id)
    world.reader.return_value = [_span(f"s{n}", key) for n in range(5001)]
    before = ExperimentRun.objects.count()

    response = _post(auth_client, world)

    assert response.status_code == 400
    assert "5000" in str(response.json())
    assert ExperimentRun.objects.count() == before


@pytest.mark.django_db
def test_preview_reports_the_match_and_creates_nothing(auth_client, world):
    world.reader.return_value = [
        _span("s1", str(world.examples[0].example_id)),
        _span("s2", "unknown"),
    ]
    runs, items = ExperimentRun.objects.count(), ExperimentRunItem.objects.count()

    response = _post(auth_client, world, preview=True)

    assert response.status_code == 200
    result = response.json()["result"]
    assert result == {
        "matched": 1,
        "unmatched": 1,
        "unmatched_span_ids": ["s2"],
        "spans_read": 2,
        "duplicates": 0,
    }
    assert ExperimentRun.objects.count() == runs
    assert ExperimentRunItem.objects.count() == items


@pytest.mark.django_db
def test_read_is_scoped_to_the_project_window_and_filters(auth_client, world):
    world.reader.return_value = []

    response = _post(
        auth_client,
        world,
        preview=True,
        match_key="row_key",
        window={"start": "2026-01-01T00:00:00Z", "end": None},
        filters=[{"column": "env", "op": "eq", "value": "prod"}],
    )

    assert response.status_code == 200
    kwargs = world.reader.call_args.kwargs
    assert kwargs["project_id"] == str(world.project.id)
    assert kwargs["start"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert kwargs["end"] is None
    assert [(f.column, f.value) for f in kwargs["filters"]] == [("env", "prod")]


@pytest.mark.django_db
def test_a_custom_match_key_reads_that_span_attribute(auth_client, world):
    span = _span("s1", None)
    span["attrs_string"] = {"row_key": "row-two"}
    world.reader.return_value = [span]

    response = _post(auth_client, world, preview=True, match_key="row_key")

    assert response.json()["result"]["matched"] == 1


@pytest.mark.django_db
def test_unknown_fields_and_foreign_bindings_are_refused(auth_client, world):
    world.reader.return_value = [_span("s1", str(world.examples[0].example_id))]

    assert _post(auth_client, world, workspace_id=str(uuid.uuid4())).status_code == 400
    assert (
        _post(auth_client, world, evaluator_metric_ids=[str(uuid.uuid4())]).status_code
        == 404
    )
    assert (
        _post(auth_client, world, dataset_version_id=str(uuid.uuid4())).status_code
        == 404
    )


@pytest.mark.django_db
def test_a_read_with_no_match_creates_no_run(auth_client, world):
    world.reader.return_value = [_span("s1", "unknown")]
    before = ExperimentRun.objects.count()

    response = _post(auth_client, world)

    assert response.status_code == 400
    assert ExperimentRun.objects.count() == before
