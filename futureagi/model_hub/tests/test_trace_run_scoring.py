"""Traces I already have, from the card's request to scores on the run's page.

Only the read of the spans, the evaluator call and the queue are stand-ins: the
queued job is handed to its worker as the queue would.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from evaluations.engine import instance
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelChoices,
    SourceChoices,
)
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.services import external_run_evaluations, trace_run_source
from model_hub.services.external_run_evaluations import StoredEvaluationRunner
from model_hub.tasks import user_evaluation
from model_hub.views import eval_runner
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

ROWS = 3
READ_SPANS = "model_hub.services.trace_run_source._default_read_spans"


@pytest.fixture
def dataset(organization, workspace, user):
    """question, expected and the answer that a prompt column generated."""
    dataset = Dataset.objects.create(
        name="Support questions",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    columns = [
        ("question", SourceChoices.OTHERS.value),
        ("expected", SourceChoices.OTHERS.value),
        ("answer", SourceChoices.RUN_PROMPT.value),
    ]
    for name, source in columns:
        Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=source,
        )
    for order in range(ROWS):
        row = Row.objects.create(dataset=dataset, order=order)
        for column in Column.objects.filter(dataset=dataset):
            # The last row's expected answer was never filled in.
            if column.name == "expected" and order == ROWS - 1:
                continue
            Cell.objects.create(
                dataset=dataset,
                column=column,
                row=row,
                value=f"{column.name}-{order}",
            )
    return dataset


@pytest.fixture
def project(organization, workspace):
    return Project.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="Support bot",
        model_type="GenerativeLLM",
        trace_type="observe",
    )


def _column(dataset, name):
    return str(Column.objects.get(dataset=dataset, name=name).id)


@pytest.fixture
def evaluator(dataset, organization, workspace, user):
    """evaluator(name, mapping, built_in=..., **config): an evaluation of the dataset.

    ``settings``: more of what the dataset's own copy of the evaluation holds.
    """

    def make(
        name, mapping, *, built_in=False, eval_type="llm", settings=None, **config
    ):
        owned = {"organization": organization, "workspace": workspace}
        config = {
            "eval_type_id": "CustomPromptEvaluator",
            "output": "score",
            "required_keys": list(mapping),
            "rule_prompt": " ".join(f"{{{{ {key} }}}}" for key in mapping),
            **config,
        }
        template = EvalTemplate.no_workspace_objects.create(
            name=f"own-{uuid.uuid4().hex[:8]}",
            owner="system" if built_in else "user",
            eval_type=eval_type,
            template_type="single",
            model=ModelChoices.TURING_LARGE.value,
            config=config,
            output_type_normalized="percentage",
            **({} if built_in else owned),
        )
        if built_in:
            # As they are seeded: shared by everybody, and without a version.
            EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
                organization=None, workspace=None
            )
            template.refresh_from_db()
        else:
            EvalTemplateVersion.objects.create_version(
                eval_template=template,
                config_snapshot=config,
                model=template.model,
                user=user,
                **owned,
            )
        return UserEvalMetric.no_workspace_objects.create(
            name=name,
            template=template,
            dataset=dataset,
            user=user,
            # As the app's picker saves it: with the judge's own prompt.
            config={
                "mapping": mapping,
                "config": {
                    "rule_prompt": config["rule_prompt"],
                    "messages": [{"role": "system", "content": config["rule_prompt"]}],
                    **(settings or {}),
                },
            },
            **owned,
        )

    return make


def _save_version(client, dataset):
    row = Row.objects.get(dataset=dataset, order=0)
    saved = client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {
            "base_version_id": None,
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(row.id),
                    "column_id": _column(dataset, "question"),
                    "value": "question-0, saved",
                }
            ],
        },
        format="json",
    )
    assert saved.status_code == 201, saved.data
    return str(saved.data["result"]["version"]["id"])


def _span(dataset, order, output, **changes):
    row = Row.objects.get(dataset=dataset, order=order)
    span_id = uuid.uuid4().hex[:16]
    return {
        "id": span_id,
        "trace_id": uuid.uuid4().hex,
        "start_time": f"2026-01-01T00:00:{order:02d}",
        "attrs_string": {
            "example_id": str(DatasetVersionItem.example_id_for_legacy_row(row.id))
        },
        "output": output,
        "status": "OK",
        "latency_ms": 12,
        "prompt_tokens": 3,
        **changes,
    }


@pytest.fixture
def send(
    auth_client, dataset, project, monkeypatch, django_capture_on_commit_callbacks
):
    """send(spans, metrics, version, preview=...): (answer, the queued jobs)."""
    publish = Mock()
    monkeypatch.setattr(
        user_evaluation.process_evaluation_single_task, "apply_async", publish
    )
    monkeypatch.setattr(user_evaluation, "close_old_connections", lambda: None)

    def send(spans, metrics, version, **changes):
        publish.reset_mock()
        with (
            patch(READ_SPANS, return_value=spans),
            django_capture_on_commit_callbacks(execute=True),
        ):
            answer = auth_client.post(
                f"/model-hub/datasets/{dataset.id}/trace-runs/",
                {
                    "dataset_version_id": version,
                    "project_id": str(project.id),
                    "match_key": "example_id",
                    "window": None,
                    "filters": [],
                    "evaluator_metric_ids": [str(metric.id) for metric in metrics],
                    "experiment_id": None,
                    "run_id": None,
                    "preview": False,
                    **changes,
                },
                format="json",
            )
        jobs = [call.kwargs["args"][0] for call in publish.call_args_list]
        return answer, jobs

    send.publish = publish
    return send


@pytest.fixture
def judge(monkeypatch):
    """The evaluator call, which answers 0.75 and remembers what it was given."""
    invoke = Mock(
        return_value=SimpleNamespace(
            eval_results=[
                {
                    "metrics": [{"id": "accuracy", "value": 0.75}],
                    "reason": "Close",
                    "metadata": {},
                }
            ]
        )
    )
    built = SimpleNamespace(run=invoke, cost={}, token_usage={})
    monkeypatch.setattr(
        instance, "create_eval_instance", Mock(return_value=(built, None))
    )
    monkeypatch.setattr(eval_runner, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(StoredEvaluationRunner, "_emit_cell_usage", Mock())
    return invoke


def _deliver(job):
    # A worker has no request, so no workspace is bound while it runs.
    clear_workspace_context()
    return user_evaluation.process_evaluation_single_task._original_func(job)


def _given(judge):
    return [
        (call.kwargs["output"], call.kwargs["expected"])
        for call in judge.call_args_list
    ]


@pytest.mark.parametrize("built_in", [False, True])
@pytest.mark.parametrize("rows_of", ["a saved version", "an experiment's copy"])
def test_a_trace_is_scored_against_the_cells_of_its_row(
    rows_of, built_in, auth_client, dataset, evaluator, send, judge, user
):
    metric = evaluator(
        "Correct",
        {
            "output": _column(dataset, "answer"),
            "expected": _column(dataset, "expected"),
        },
        built_in=built_in,
    )
    if rows_of == "a saved version":
        version = _save_version(auth_client, dataset)
    else:
        from model_hub.models.experiments import ExperimentsTable
        from model_hub.models.native_experiment_runs import NativeExperimentSnapshot
        from model_hub.services.dataset_snapshot import create_dataset_snapshot

        experiment = ExperimentsTable.objects.create(
            name="Copy", dataset=dataset, user=user
        )
        create_dataset_snapshot(dataset, experiment, native_identity=True)
        snapshot = NativeExperimentSnapshot.objects.get(experiment=experiment)
        version = str(snapshot.dataset_version_id)
    spans = [_span(dataset, order, f"trace says {order}") for order in range(ROWS)]

    answer, jobs = send(spans, [metric], version)

    assert answer.status_code == 200, answer.data
    result = answer.data["result"]
    assert (result["matched"], result["unmatched"]) == (ROWS, 0)
    ((entry),) = result["scoring"]
    assert entry["metric_id"] == str(metric.id)
    assert "error" not in entry
    (job,) = jobs
    assert job == {"type": "stored_run", "run_id": entry["run_id"]}
    assert _deliver(job) == {"run_id": entry["run_id"], "status": "completed"}
    # The row's own expected answer. A row without one is an error, as in the
    # dataset itself, and never a comparison of the answer with itself.
    assert dict(_given(judge)) == {
        "trace says 0": "expected-0",
        "trace says 1": "expected-1",
    }
    scored = {
        item.output: item.score_refs[0]["status"]
        for item in ExperimentRunItem.no_workspace_objects.filter(
            run_id=entry["run_id"]
        )
    }
    assert scored == {
        "trace says 0": "assessed",
        "trace says 1": "assessed",
        "trace says 2": "error",
    }

    # Both runs open, and the scoring run shows an answer and a score per trace.
    listed = auth_client.get(
        f"/model-hub/datasets/{dataset.id}/runs/", {"include": "metrics"}
    )
    assert listed.status_code == 200, listed.data
    runs = {run["run_id"]: run for run in listed.data["result"]["results"]}
    assert set(runs) == {str(result["run"]["id"]), entry["run_id"]}
    assert runs[entry["run_id"]]["metrics"][str(metric.id)]["value"] == 0.75
    page = {"runs": entry["run_id"], "baseline": "none"}
    url = f"/model-hub/datasets/{dataset.id}/results/"
    grid = auth_client.get(url, {**page, "page": 0, "page_size": 10})
    assert grid.status_code == 200, grid.data
    shown = {}
    for row in grid.json()["result"]["rows"]:
        full = auth_client.get(
            url, {**page, "example_id": row["example_id"], "full": True}
        ).json()["result"]["rows"][0]["results"][entry["run_id"]]["trials_detail"][0]
        shown[full["output"]] = full["scores"][str(metric.id)]["status"]
    assert shown == scored


@pytest.mark.parametrize("named", [None, "another run"])
def test_the_pages_of_both_runs_show_the_traces_and_their_scores(
    named, auth_client, dataset, evaluator, project, send, judge
):
    """What the card's run links read: the traces, the header and the results."""
    from model_hub.services.experiment_run_traces import store_trace_id
    from tracer.services.clickhouse.v2.trace_root_reads import TraceRoot

    metric = evaluator("Polite", {"output": _column(dataset, "answer")})
    version = _save_version(auth_client, dataset)
    spans = [_span(dataset, order, f"trace says {order}") for order in range(2)]
    # They were sent before the run was made: they name another run, or none.
    carried = {"fi.experiment.run_id": named} if named else {}
    for span in spans:
        span["attrs_string"].update(carried)
    answer, (job,) = send(spans, [metric], version)
    assert answer.status_code == 200, answer.data
    run_id = answer.data["result"]["run"]["id"]
    ((entry),) = answer.data["result"]["scoring"]

    def get(run, part=""):
        response = auth_client.get(f"/model-hub/experiment-runs/{run}/{part}")
        assert response.status_code == 200, response.data
        return response.json()["result"]

    def traces_in(project_id):
        stored = {
            store_trace_id(span["trace_id"]): TraceRoot(
                project_id=project_id,
                span_count=4,
                root={"name": "agent", "attrs_string": span["attrs_string"]},
            )
            for span in spans
        }
        with patch(
            "model_hub.services.experiment_run_traces._default_reader",
            return_value=lambda _wanted: stored,
        ):
            return get(run_id, "traces/")

    page = traces_in(str(project.id))
    assert page["not_joined"] == []
    assert {row["trace_id"] for row in page["traces"]} == {
        store_trace_id(span["trace_id"]) for span in spans
    }
    assert {row["trace_run_id"] for row in page["traces"]} == {named}
    # Only the project it was made from: a copy elsewhere is not what it scored.
    page = traces_in(str(uuid.uuid4()))
    assert page["traces"] == []
    assert {row["reason"] for row in page["not_joined"]} == {
        "other_run" if named else "no_run_id"
    }

    header = get(run_id)
    assert header["summary"]["scored"] is False
    assert header["metadata"]["trace_source"]["project_id"] == str(project.id)

    # The evaluation's own run names no trace; its results hold the scores.
    assert get(entry["run_id"])["summary"]["total"] == 0
    assert _deliver(job)["status"] == "completed"
    header = get(entry["run_id"])
    # 0.75 without a pass rule: 2 of 2 are completed, and none of them passed.
    assert (header["summary"]["total"], header["summary"]["scored"]) == (2, False)
    assert header["model_config"]["source"] == "traces"
    (binding,) = header["evaluator_bindings"]
    results = get(entry["run_id"], "items/")["items"]
    assert {item["output"] for item in results} == {"trace says 0", "trace says 1"}
    for item in results:
        ((score),) = item["score_refs"]
        assert (score["metric_id"], score["value"], score["explanation"]) == (
            binding["metric_id"],
            0.75,
            "Close",
        )


def test_a_preview_names_the_evaluations_that_can_not_score_a_trace(
    auth_client, dataset, evaluator, send
):
    question, answer_column = _column(dataset, "question"), _column(dataset, "answer")
    fine = evaluator("Polite", {"text": answer_column})
    agent = evaluator(
        "Investigates",
        {"output": answer_column},
        eval_type="agent",
        eval_type_id="AgentEvaluator",
    )
    blind = evaluator("Reads the question", {"text": question})
    keyword = evaluator(
        "Holds the keyword",
        {"text": answer_column},
        settings={"keyword": f"{{{{{question}}}}}"},
    )
    version = _save_version(auth_client, dataset)
    spans = [_span(dataset, 0, "hello")]

    preview, jobs = send(spans, [fine, agent, blind, keyword], version, preview=True)

    assert preview.status_code == 200, preview.data
    refused = {e["metric_id"]: e["error"] for e in preview.data["result"]["scoring"]}
    assert set(refused) == {str(agent.id), str(blind.id), str(keyword.id)}
    assert "agent evaluation" in refused[str(agent.id)]
    assert "None of its inputs reads an output" in refused[str(blind.id)]
    assert "settings read dataset columns" in refused[str(keyword.id)]
    assert not jobs
    assert not ExperimentRun.no_workspace_objects.exists()

    # Alone they start nothing, and the sentence names them.
    none, jobs = send(spans, [agent, blind], version)
    assert none.status_code == 409, none.data
    assert "Investigates: An agent evaluation" in str(none.data)
    assert not jobs
    assert not ExperimentRun.no_workspace_objects.exists()

    # Beside one that can, they are named and never queued.
    started, jobs = send(spans, [fine, agent], version)
    assert started.status_code == 200, started.data
    entries = {e["metric_id"]: e for e in started.data["result"]["scoring"]}
    assert "run_id" not in entries[str(agent.id)]
    assert [job["run_id"] for job in jobs] == [entries[str(fine.id)]["run_id"]]


def test_all_traces_of_one_evaluation_are_one_run_that_outlives_its_job(
    auth_client, dataset, evaluator, send, judge, monkeypatch
):
    metric = evaluator("Polite", {"output": _column(dataset, "answer")})
    version = _save_version(auth_client, dataset)
    # More than one request's 100 results, as trials of one row.
    spans = [
        _span(dataset, 0, f"answer {n}", start_time=f"2026-01-01T00:{n:04d}")
        for n in range(103)
    ]

    answer, jobs = send(spans, [metric], version)

    assert answer.status_code == 200, answer.data
    (entry,) = answer.data["result"]["scoring"]
    (job,) = jobs
    with patch.object(external_run_evaluations, "STORED_RUN_SECONDS", -1):
        assert _deliver(job) == {"run_id": entry["run_id"], "status": "running"}
    judge.assert_not_called()
    # The rest was handed to another job, under a name of its own.
    (_, again) = send.publish.call_args_list
    assert again.kwargs["args"] == (job,)
    assert again.kwargs["task_id"].startswith(f"stored-run-evaluation-{job['run_id']}")
    assert again.kwargs["task_id"] != send.publish.call_args_list[0].kwargs["task_id"]
    assert _deliver(job)["status"] == "completed"
    assert judge.call_count == 103
    assert (
        ExperimentRunItem.no_workspace_objects.filter(run_id=entry["run_id"]).count()
        == 103
    )


def test_two_output_columns_are_never_one_trace_compared_with_itself(
    auth_client, dataset, evaluator, send
):
    reference = Column.objects.create(
        name="reference answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
    )
    answer_column = _column(dataset, "answer")
    same = evaluator("Same", {"output": answer_column, "expected": str(reference.id)})
    # Two parts of one answer are what the trace itself holds.
    parts = evaluator(
        "Consistent", {"text": f"{answer_column}.a", "other": f"{answer_column}.b"}
    )
    version = _save_version(auth_client, dataset)
    spans = [_span(dataset, 0, '{"a": "yes", "b": "no"}')]

    refused, jobs = send(spans, [same], version)

    assert refused.status_code == 409, refused.data
    assert "more than one output column" in str(refused.data)
    assert not jobs
    assert not ExperimentRun.no_workspace_objects.exists()

    started, jobs = send(spans, [parts], version)
    assert started.status_code == 200, started.data
    assert len(jobs) == 1


def test_an_answer_is_scored_as_the_text_that_the_trace_holds(
    auth_client, dataset, evaluator, send, judge
):
    metric = evaluator("Same", {"output": _column(dataset, "answer")})
    version = _save_version(auth_client, dataset)
    answers = ['{"intent": "refund"}', "true", "12.50"]
    spans = [_span(dataset, order, text) for order, text in enumerate(answers)]

    _, (job,) = send(spans, [metric], version)

    assert _deliver(job)["status"] == "completed"
    given = [call.kwargs["output"] for call in judge.call_args_list]
    assert sorted(given) == sorted(answers)


def test_a_part_of_the_answer_is_read_as_a_dataset_run_reads_it(
    auth_client, dataset, evaluator, send, judge
):
    answer = _column(dataset, "answer")
    metric = evaluator("Same", {"output": f"{answer}.label", "text": f"{answer}.ok"})
    version = _save_version(auth_client, dataset)
    spans = [_span(dataset, 0, '{"label": "refund", "ok": true}')]

    _, (job,) = send(spans, [metric], version)

    assert _deliver(job)["status"] == "completed"
    (call,) = judge.call_args_list
    assert (call.kwargs["output"], call.kwargs["text"]) == ("refund", "true")


def test_a_value_that_one_trace_lacks_stops_only_that_trace(
    auth_client, dataset, evaluator, send, judge
):
    metric = evaluator(
        "Correct",
        {"text": f"{_column(dataset, 'answer')}.reply.text"},
    )
    version = _save_version(auth_client, dataset)
    spans = [
        _span(dataset, 0, '{"reply": {"text": "yes"}}'),
        _span(dataset, 1, "no json"),
        _span(dataset, 2, None, status="ERROR", status_message="timed out"),
    ]

    answer, (job,) = send(spans, [metric], version)

    (entry,) = answer.data["result"]["scoring"]
    assert entry["error"].startswith("1 of 2 traces don't hold a value")
    assert _deliver(job)["status"] == "completed"
    assert [call.kwargs["text"] for call in judge.call_args_list] == ["yes"]


def test_the_same_request_again_starts_nothing_twice(
    auth_client, dataset, evaluator, send
):
    """The card repeats a request whose answer was lost."""
    metric = evaluator("Polite", {"output": _column(dataset, "answer")})
    version = _save_version(auth_client, dataset)
    spans = [_span(dataset, 0, "hello")]
    run_id = str(uuid.uuid4())

    first, _ = send(spans, [metric], version, run_id=run_id)
    second, jobs = send(spans, [metric], version, run_id=run_id)

    assert first.status_code == second.status_code == 200, second.data
    assert first.data["result"]["scoring"] == second.data["result"]["scoring"]
    assert not jobs
    assert ExperimentRun.no_workspace_objects.count() == 2


def test_an_upload_can_name_a_built_in_evaluation(auth_client, dataset, evaluator):
    """The upload card sends the dataset's evaluations that the wizard preselects."""
    metric = evaluator("Correct", {"output": _column(dataset, "answer")}, built_in=True)
    version = _save_version(auth_client, dataset)
    example = str(
        DatasetVersionItem.objects.filter(dataset_version_id=version)
        .values_list("example_id", flat=True)
        .first()
    )
    run_id = str(uuid.uuid4())

    created = auth_client.post(
        "/model-hub/experiment-runs/",
        {
            "run_id": run_id,
            "dataset_version_id": version,
            "experiment_id": None,
            "expected_items": [{"example_id": example, "trial_number": 1}],
            "evaluator_metric_ids": [str(metric.id)],
            "model_config": {"source": "upload"},
            "metadata": {},
        },
        format="json",
    )

    assert created.status_code == 200, created.data
    (binding,) = created.data["result"]["evaluator_bindings"]
    assert binding["metric_id"] == str(metric.id)
    assert binding["version_number"] is None
    listed = auth_client.get(f"/model-hub/datasets/{dataset.id}/runs/")
    assert listed.status_code == 200, listed.data
    assert [run["run_id"] for run in listed.data["result"]["results"]] == [run_id]


def test_a_rows_example_id_follows_the_rule_the_app_uses():
    """frontend/src/api/develop/upload-rows.js exampleIdOfRow finds rows with it."""
    row_id = uuid.UUID("a0000000-0000-4000-8000-000000000001")
    assert str(DatasetVersionItem.example_id_for_legacy_row(row_id)) == (
        "edf4010e-27b2-5407-9553-ac5324a71461"
    )


def test_batches_stay_within_what_the_ingestion_accepts():
    from model_hub.services.experiment_run_ingestion import ExternalRunResultInput

    def results(count, size):
        return [
            ExternalRunResultInput(
                example_id=uuid.uuid4(),
                trial_number=1,
                receipt_key=str(n),
                status="completed",
                output="x" * size,
            )
            for n in range(count)
        ]

    assert [len(b) for b in trace_run_source._batches(results(250, 10))] == [
        100,
        100,
        50,
    ]
    assert [len(b) for b in trace_run_source._batches(results(5, 400_000))] == [
        2,
        2,
        1,
    ]
