"""What the Matrix, Paths, Leaderboards and remote scorers read, from real records:
the dataset's own row ids, evaluator names, row labels, run kinds, versions."""

import uuid

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import NotFound

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.evals_metric import UserEvalMetric
from model_hub.models.experiments import ExperimentRun
from model_hub.tests import test_native_run_binding as native_helpers
from model_hub.tests import test_run_paths_recorded_trace_fallback as paths_helpers
from model_hub.tests.test_dataset_row_runs import metric as external_metric
from model_hub.tests.test_results_launch_reads import (
    pinned_run,
    read,
    record,
    result,
    run_for,
    score_record,
    seed,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

native_world = native_helpers.native_world


def test_matrix_rows_carry_the_datasets_own_row_id(auth_client, native_world):
    w = native_world
    run = native_helpers.bind(w)
    query = {"runs": str(run.id), "baseline": "none"}
    rows = result(read(auth_client, w["dataset"], **query, shape="matrix"))["rows"]
    # The example id is made from the row id and never equals it.
    assert {r["legacy_row_id"] for r in rows} == {str(r.id) for r in w["source_rows"]}
    assert not {r["row_id"] for r in rows} & {r["legacy_row_id"] for r in rows}


def test_matrix_row_of_an_uploaded_example_has_no_dataset_row(
    auth_client, organization, workspace, user
):
    dataset, version, examples = seed(organization, workspace, user, 1)
    run = run_for(version, examples)
    rows = result(read(auth_client, dataset, runs=str(run.id), shape="matrix"))["rows"]
    assert [r["legacy_row_id"] for r in rows] == [None]


def test_matrix_takes_only_a_row_id_from_an_uploads_metadata(
    auth_client, organization, workspace, user
):
    dataset, version, examples = seed(organization, workspace, user, 3)
    row_id = str(uuid.uuid4())
    stored = [{"row_id": "42"}, {"row_id": row_id}, {"legacy_row_id": row_id}]
    for example, metadata in zip(examples, stored, strict=True):
        DatasetVersionItem.no_workspace_objects.filter(pk=example.pk).update(
            metadata=metadata
        )
    run = run_for(version, examples)
    rows = result(read(auth_client, dataset, runs=str(run.id), shape="matrix"))["rows"]
    sent = {r["row_id"]: r["legacy_row_id"] for r in rows}
    assert [sent[str(e.example_id)] for e in examples] == [None, row_id, row_id]


@pytest.mark.parametrize("shape", ["grid", "matrix"])
def test_results_read_does_not_query_once_per_example(
    auth_client, organization, workspace, user, shape
):
    def queries(count):
        dataset, version, examples = seed(organization, workspace, user, count)
        run = run_for(version, examples)
        with CaptureQueriesContext(connection) as captured:
            rows = result(read(auth_client, dataset, runs=str(run.id), shape=shape))
        assert len(rows["rows"]) == count
        return len(captured)

    queries(1)  # What the first read of a process caches is not counted.
    assert queries(12) == queries(2)


def test_matrix_names_a_failed_evaluator_by_the_runs_own_metric_id(
    auth_client, organization, workspace, user
):
    # The page resolves it through summary.metrics[].local_metric_ids.
    dataset, version, examples = seed(organization, workspace, user, 1)
    run, binding = pinned_run(version, examples, user)
    score_record(run, examples[0], binding, 0)
    data = result(read(auth_client, dataset, runs=str(run.id), shape="matrix"))
    failed = data["rows"][0]["cells"][str(run.id)]["failed_evals"]
    assert failed == [[str(binding.metric.id)]]
    metric = data["summary"]["metrics"][0]
    assert metric["local_metric_ids"] == {str(run.id): str(binding.metric.id)}
    assert metric["name"] == binding.metric.name


@override_settings(OTEL_ENABLED=False)
def test_paths_name_the_failing_evaluator_and_the_example_rows(
    auth_client, organization, workspace, user
):
    dataset, version, examples = paths_helpers._create_dataset_and_examples(
        organization, workspace, user, name="run-paths-names"
    )
    DatasetVersionItem.no_workspace_objects.filter(pk=examples[0].pk).update(
        external_id="ticket-7"
    )
    first = external_metric(dataset, user)
    # Another experiment's copy of the same evaluator, removed since.
    second = UserEvalMetric.no_workspace_objects.create(
        name=first.metric.name,
        template=first.metric.template,
        dataset=dataset,
        user=user,
        organization=organization,
        workspace=workspace,
        deleted=True,
    )
    pins = [
        {
            **paths_helpers._binding(),
            "metric_id": str(metric.id),
            "evaluator_version_id": str(first.version.id),
            "template_id": str(first.metric.template_id),
        }
        for metric in (first.metric, second)
    ]
    run, other = (
        paths_helpers._create_run(version, examples, pin, ordinal=n)
        for n, pin in enumerate(pins, 1)
    )
    paths_helpers._create_recorded_items(run, examples, pins[0])
    for item in paths_helpers._create_recorded_items(other, examples, pins[1]):
        # A score of the whole answer names no step, so it counts on End.
        item.score_refs = [
            {k: v for k, v in ref.items() if k not in {"trace_id", "span_id"}}
            for ref in item.score_refs
        ]
        item.save(update_fields=["score_refs"])

    response = auth_client.get(
        paths_helpers._paths_url(run.id), {"compare": str(other.id)}
    )
    data = result(response)
    path = data["paths"][0]
    assert path["steps"][0]["failing_checks"] == {first.metric.name: 1}
    nodes = {n["type"]: n["failing_checks"] for n in data["graph"]["nodes"]}
    assert nodes == {"start": {}, "llm": {first.metric.name: 1}, "end": {}}
    nodes = {n["type"]: n["failing_checks"] for n in data["compare"]["graph"]["nodes"]}
    assert nodes == {"start": {}, "llm": {}, "end": {first.metric.name: 1}}

    grid = result(read(auth_client, dataset, runs=str(run.id), baseline="none"))
    labels = {r["example_id"]: r["row_label"] for r in grid["rows"]}
    assert "ticket-7" in labels.values()
    assert dict(zip(path["example_rows"], path["example_labels"], strict=True)) == (
        labels
    )


@override_settings(OTEL_ENABLED=False)
def test_paths_without_a_readable_plan_name_no_row(
    auth_client, organization, workspace, user
):
    _, version, examples = paths_helpers._create_dataset_and_examples(
        organization, workspace, user, name="run-paths-no-plan"
    )
    pin = paths_helpers._binding()
    run = paths_helpers._create_run(version, examples, pin)
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(metadata={})
    paths_helpers._create_recorded_items(run, examples, pin)
    path = result(auth_client.get(paths_helpers._paths_url(run.id)))["paths"][0]
    assert path["example_labels"] == [None, None]


def test_leaderboard_conditions_match_the_stored_version_and_kind(
    auth_client, organization, workspace, user
):
    from model_hub.tests.test_leaderboards import create

    dataset, version, examples = seed(organization, workspace, user, 1)
    later = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    item = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=later, input={"question": "later"}
    )
    pinned_run(version, examples, user)
    second, _ = pinned_run(later, [item], user)
    record(second, item, cost=1)

    def board(run_filter):
        return create(
            auth_client,
            (dataset,),
            columns=[{"key": "ops:cost"}],
            run_filter=run_filter,
        )

    found = board("dataset_version = 2 and kind = external")
    assert found["matched"] == 1
    assert [r["run_id"] for r in found["rows"]] == [str(second.id)]
    assert board("dataset_version = 1")["matched"] == 1
    assert board("dataset_version = 3")["matched"] == 0


def test_leaderboard_kind_uses_the_words_the_editor_offers(native_world):
    from model_hub.services.leaderboard_fields import filter_fields
    from model_hub.services.results_catalog import project_run

    run = project_run(native_helpers.bind(native_world))
    assert (run["task_kind"], run["source"]) == ("prompt", "native")
    assert filter_fields(run, {})["kind"] == "prompt"
    stored = {
        "agent": {"task_kind": ExperimentRun.TaskKind.GRAPH, "source": "native"},
        "http": {"task_kind": ExperimentRun.TaskKind.EXTERNAL, "source": "http"},
        "external": {"task_kind": ExperimentRun.TaskKind.EXTERNAL},
    }
    for kind, sent in stored.items():
        assert filter_fields({**run, **{"source": None}, **sent}, {})["kind"] == kind


def test_a_platform_run_is_not_offered_to_a_remote_scorer(native_world):
    from model_hub.services.remote_eval_runs import options, selected_run

    w = native_world
    run = native_helpers.bind(w)
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(status="completed")
    record(run, run.dataset_version.items.order_by("example_id").first())
    scope = (w["dataset"].organization_id, w["dataset"].workspace_id)
    assert options(*scope) == []
    with pytest.raises(NotFound):
        selected_run(*scope, run.id)
