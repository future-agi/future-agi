"""Carry over unchanged rows, from the wizard's preview to the created run.

Every request has the shape the New experiment wizard sends, and every source
experiment is created through the same endpoint and finished by the recorder the
worker uses.
"""

import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiments import (
    ExperimentRun,
    ExperimentRunItem,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExampleBinding,
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.models.run_prompt import PromptVersion
from model_hub.services.experiment_run_writes import RunWriteError
from model_hub.services.native_run_recording import (
    finish_native_run,
    record_attempt,
    start_attempt,
)

pytestmark = pytest.mark.django_db

CREATE = "/model-hub/experiments/v2/"
PREVIEW = "/model-hub/experiments/v2/carry-over-preview/"
START = "tfc.temporal.experiments.start_experiment_v2_workflow"
START_CELLS = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"


def _add_row(dataset, order, **values):
    row = Row.objects.create(dataset=dataset, order=order)
    for column in Column.objects.filter(dataset=dataset, deleted=False):
        Cell.objects.create(
            dataset=dataset, column=column, row=row, value=values[column.name]
        )
    return row


@pytest.fixture
def dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Carry over",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    for name in ("input", "expected"):
        Column.objects.create(
            name=name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
    for order in range(3):
        _add_row(dataset, order, input=f"q-{order}", expected=f"a-{order}")
    return dataset


@pytest.fixture
def evaluator(organization, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"own-{uuid.uuid4().hex[:8]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        config={
            "eval_type_id": "IsJson",
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
        output_type_normalized="pass_fail",
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
        config_snapshot=template.config,
        output_type_normalized="pass_fail",
    )
    return template


def _column(dataset, name):
    return Column.objects.get(dataset=dataset, name=name, deleted=False)


def _prompt(prompt_version, **changes):
    return {
        "name": "Prompt A",
        "prompt_id": str(prompt_version.original_template_id),
        "prompt_version": str(prompt_version.id),
        "model": "gpt-4o",
        "model_params": {"temperature": 0.2},
        "configuration": {"toolChoice": "auto", "tools": []},
        "output_format": "string",
        **changes,
    }


def _metric(evaluator, dataset, column="expected", **changes):
    return {
        "template_id": str(evaluator.id),
        "name": "Is JSON",
        "config": {"mapping": {"text": str(_column(dataset, column).id)}},
        "model": "",
        **changes,
    }


def _settings(dataset, prompts, metrics, **changes):
    """What the wizard sends, apart from the name."""
    return {
        "dataset_id": str(dataset.id),
        "column_id": None,
        "experiment_type": "llm",
        "trials": 1,
        "max_concurrency": 10,
        "prompt_config": prompts,
        "user_eval_metrics": metrics,
        **changes,
    }


def _create(client, settings):
    with patch(START, return_value=f"wf-{uuid.uuid4().hex[:8]}") as start:
        response = client.post(
            CREATE, {"name": f"exp-{uuid.uuid4().hex[:8]}", **settings}, format="json"
        )
    return response, start


def _scores(run, status="assessed"):
    return [
        {
            "metric_id": pin["metric_id"],
            "evaluator_version_id": pin["evaluator_version_id"],
            "status": status,
            **({"value": 1} if status == "assessed" else {}),
        }
        for pin in run.evaluator_versions
    ]


def _finish(dataset, run, *, failed=(), unscored=(), cost=None):
    """Record a run's rows as its worker does; ``failed`` are dataset row orders."""
    snapshot = NativeRunBinding.objects.get(run=run).snapshot
    kept = ExperimentRunItem.no_workspace_objects.filter(run=run)
    wanted = {item["example_id"] for item in _plan(run)} - {
        str(example) for example in kept.values_list("example_id", flat=True)
    }
    for link in NativeExampleBinding.objects.select_related("version_item").filter(
        snapshot=snapshot
    ):
        if str(link.version_item.example_id) not in wanted:
            continue
        attempt = {
            "dataset": dataset,
            "run_id": run.id,
            "snapshot_row_id": link.snapshot_row_id,
            "attempt_key": f"{run.id}-{link.id}",
        }
        start_attempt(**attempt)
        if link.row_order in failed:
            record_attempt(**attempt, status="failed", error={"message": "no answer"})
            continue
        record_attempt(
            **attempt,
            status="completed",
            output=f"answer-{link.row_order}",
            latency_ms=5,
            cost=cost,
            score_refs=_scores(
                run, "error" if link.row_order in unscored else "assessed"
            ),
        )
        binding = NativeRunBinding.objects.get(run=run)
        Cell.objects.update_or_create(
            dataset_id=snapshot.snapshot_dataset_id,
            column=binding.output_column,
            row_id=link.snapshot_row_id,
            defaults={"value": f"answer-{link.row_order}", "status": "pass"},
        )
    finish_native_run(dataset=dataset, run_id=run.id)


def _plan(run):
    from model_hub.services.experiment_run_read import plan_identities

    return [
        {**item, "example_id": str(item["example_id"])} for item in plan_identities(run)
    ]


def _runs(experiment):
    return [
        binding.run
        for binding in NativeRunBinding.objects.select_related("run").filter(
            snapshot__experiment=experiment
        )
    ]


@pytest.fixture
def source(auth_client, dataset, prompt_version, evaluator):
    """A finished experiment on three rows, made as the wizard makes one."""
    response, start = _create(
        auth_client,
        _settings(dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]),
    )
    assert response.status_code == 200, response.data
    start.assert_called_once()
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    (run,) = _runs(experiment)
    _finish(dataset, run)
    experiment.status = StatusType.COMPLETED.value
    experiment.save(update_fields=["status"])
    return experiment


def _preview(client, source, settings):
    return client.post(
        PREVIEW,
        {**settings, "carry_over_from_experiment_id": str(source.id)},
        format="json",
    )


def _counts(response):
    assert response.status_code == 200, response.data
    carry = response.data["result"]["carry_over"]
    return [
        (v["order"], v["carried"], v["to_run"], v["reason"]) for v in carry["variants"]
    ]


def _carried_create(client, source, settings):
    return _create(
        client,
        {
            **settings,
            "start_from_experiment_id": str(source.id),
            "carry_over_from_experiment_id": str(source.id),
        },
    )


def test_a_new_row_runs_and_the_unchanged_rows_keep_their_results(
    auth_client, dataset, prompt_version, evaluator, source
):
    _add_row(dataset, 3, input="q-3", expected="a-3")
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    before = ExperimentsTable.no_workspace_objects.count()

    def locked(queries):
        """The models it locks rows of; Dataset only when it is the source, not
        the experiment's own copy."""
        locks = [q["sql"] for q in queries if " FOR UPDATE" in q["sql"]]
        return {
            model
            for model in (Dataset, Row, Column, ExperimentRun)
            for sql in locks
            if sql.split(' FROM "', 1)[1].startswith(f'{model._meta.db_table}"')
            and (model is not Dataset or dataset.id.hex in sql.replace("-", ""))
        }

    with CaptureQueriesContext(connection) as queries:
        preview = _preview(auth_client, source, settings)

    assert _counts(preview) == [(0, 3, 1, None)]
    assert ExperimentsTable.no_workspace_objects.count() == before
    assert locked(queries) == set()

    with CaptureQueriesContext(connection) as queries:
        created, start = _carried_create(auth_client, source, settings)

    assert created.status_code == 200, created.data
    carry = created.data["result"]["carry_over"]
    assert (carry["carried"], carry["to_run"]) == (3, 1)
    start.assert_called_once()
    # Unlike the count, the create keeps what it copies from changing meanwhile.
    assert locked(queries) == {Dataset, Row, Column, ExperimentRun}
    (context,) = start.call_args.kwargs["native_runs"].values()
    assert context["row_count"] == 1
    experiment = ExperimentsTable.objects.get(
        id=created.data["result"]["experiment_id"]
    )
    (run,) = _runs(experiment)
    items = list(ExperimentRunItem.no_workspace_objects.filter(run=run))
    assert sorted(item.output for item in items) == ["answer-0", "answer-1", "answer-2"]
    assert len(_plan(run)) == 4
    # The copied scores name this experiment's own evaluator, never the source's.
    metric = {pin["metric_id"] for pin in run.evaluator_versions}
    assert {ref["metric_id"] for item in items for ref in item.score_refs} == metric
    assert all(item.metadata["carried"] for item in items)
    # The results grid reads the copied cells.
    output = NativeRunBinding.objects.get(run=run).output_column
    assert sorted(
        Cell.objects.filter(column=output, status="pass").values_list(
            "value", flat=True
        )
    ) == ["answer-0", "answer-1", "answer-2"]


def test_a_changed_row_runs_again(
    auth_client, dataset, prompt_version, evaluator, source
):
    Cell.objects.filter(
        dataset=dataset, column=_column(dataset, "input"), row__order=1
    ).update(value="q-1 changed")
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )

    assert _counts(_preview(auth_client, source, settings)) == [(0, 2, 1, None)]


def test_an_unchanged_dataset_runs_nothing_again(
    auth_client, dataset, prompt_version, evaluator, source
):
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    assert _counts(_preview(auth_client, source, settings)) == [(0, 3, 0, None)]

    created, _ = _carried_create(auth_client, source, settings)

    assert created.status_code == 200, created.data
    (run,) = _runs(
        ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    )
    assert ExperimentRun.no_workspace_objects.get(pk=run.pk).status == "completed"


@pytest.mark.parametrize(
    "change",
    [
        "model",
        "model_params",
        "configuration",
        "prompt_version",
        "evaluator_input",
        "evaluator_settings",
        "evaluator_model",
        "error_policy",
        "limits",
        "trials",
        "column_renamed",
        "columns_swapped",
        "column_added",
    ],
)
def test_nothing_is_carried_when_a_setting_or_an_input_changed(
    change, auth_client, dataset, prompt_version, evaluator, source
):
    prompt, metric, extra = _prompt(prompt_version), _metric(evaluator, dataset), {}
    if change == "model":
        prompt = _prompt(prompt_version, model="gpt-4o-mini")
    elif change == "model_params":
        prompt = _prompt(prompt_version, model_params={"temperature": 0.7})
    elif change == "configuration":
        prompt = _prompt(prompt_version, configuration={"max_tokens": 20})
    elif change == "prompt_version":
        prompt = _prompt(
            PromptVersion.no_workspace_objects.create(
                original_template=prompt_version.original_template,
                template_version="v2",
                prompt_config_snapshot={
                    "messages": [{"role": "user", "content": "Another prompt"}],
                    "configuration": {},
                },
                variable_names={},
            )
        )
    elif change == "evaluator_input":
        metric = _metric(evaluator, dataset, column="input")
    elif change == "evaluator_settings":
        metric["config"] = {**metric["config"], "config": {"strict": True}}
    elif change == "evaluator_model":
        metric["model"] = "gpt-4o"
    elif change == "error_policy":
        extra = {"error_policy": "zero"}
    elif change == "limits":
        extra = {"limits": {"messages": 5}}
    elif change == "trials":
        extra = {"trials": 2}
    elif change == "column_renamed":
        Column.objects.filter(dataset=dataset, name="input").update(name="question")
    elif change == "columns_swapped":
        # A prompt reads {{input}} by name, and the row hash holds only ids.
        first, second = _column(dataset, "input"), _column(dataset, "expected")
        Column.objects.filter(pk=first.pk).update(name="swap")
        Column.objects.filter(pk=second.pk).update(name="input")
        Column.objects.filter(pk=first.pk).update(name="expected")
        metric["config"]["mapping"]["text"] = str(second.pk)
    elif change == "column_added":
        Column.objects.create(
            name="topic",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
    settings = _settings(dataset, [prompt], [metric], **extra)

    ((order, carried, to_run, reason),) = _counts(
        _preview(auth_client, source, settings)
    )

    assert (order, carried, to_run) == (0, 0, 3)
    assert reason


def test_rows_at_once_change_no_result(
    auth_client, dataset, prompt_version, evaluator, source
):
    settings = _settings(
        dataset,
        [_prompt(prompt_version)],
        [_metric(evaluator, dataset)],
        max_concurrency=3,
    )

    assert _counts(_preview(auth_client, source, settings)) == [(0, 3, 0, None)]


def test_an_experiment_made_without_run_settings_can_be_carried_from(
    auth_client, dataset, prompt_version, evaluator
):
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    bare = {k: v for k, v in settings.items() if k not in ("trials", "max_concurrency")}
    created, _ = _create(auth_client, bare)
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run)

    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 3, 0, None)]


def _copy_of(client, experiment, dataset):
    """The body Start from sends: built from the experiment's detail alone."""
    detail = client.get(f"{CREATE}{experiment.id}/").data["result"]
    source_ids = detail["source_column_ids"]
    prompts = [
        {
            "prompt_id": str(saved["prompt_id"]),
            "prompt_version": str(saved["prompt_version"]),
            "agent_id": None,
            "agent_version": None,
            "model": saved["model"],
            # The card's provider and logo travel beside the settings.
            "model_params": {
                "logoUrl": "https://example.com/logo.png",
                "providers": "openai",
                **(saved["model_params"] or {}),
            },
            "configuration": {
                "toolChoice": "auto",
                "tools": [],
                **(saved["configuration"] or {}),
            },
            "output_format": saved["output_format"],
        }
        for saved in detail["prompt_configs"]
    ]
    metrics = [
        {
            "template_id": saved["template_id"],
            "name": saved["name"],
            "config": {
                **saved["config"],
                "mapping": {
                    key: source_ids.get(value, value)
                    for key, value in saved["config"]["mapping"].items()
                },
            },
            **({"model": saved["model"]} if saved["model"] else {}),
            "error_localizer": saved["error_localizer"],
            "kb_id": saved["kb_id"],
        }
        for saved in detail["user_eval_metrics"]
    ]
    return _settings(dataset, prompts, metrics)


@pytest.mark.parametrize("made_by", ["the wizard", "the API"])
def test_a_copy_made_with_start_from_keeps_the_unchanged_rows(
    made_by, auth_client, dataset, prompt_version, evaluator
):
    prompt = _prompt(prompt_version)
    if made_by == "the API":
        prompt = {key: prompt[key] for key in ("prompt_id", "prompt_version", "model")}
    created, _ = _create(
        auth_client, _settings(dataset, [prompt], [_metric(evaluator, dataset)])
    )
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run)

    copy = _copy_of(auth_client, earlier, dataset)
    assert _counts(_preview(auth_client, earlier, copy)) == [(0, 3, 0, None)]

    # Another real setting still runs every row.
    copy["prompt_config"][0]["model_params"]["temperature"] = 0.9
    ((_, carried, to_run, _),) = _counts(_preview(auth_client, earlier, copy))
    assert (carried, to_run) == (0, 3)


def test_each_run_has_its_own_count_in_the_order_it_was_sent(
    auth_client, dataset, prompt_version, evaluator, source
):
    settings = _settings(
        dataset,
        [
            _prompt(prompt_version, name="Prompt B", model="gpt-4o-mini"),
            _prompt(prompt_version),
            {
                "target_type": "http",
                "name": "Endpoint",
                "http": {
                    "url": "https://example.com/reply",
                    "method": "POST",
                    "body_template": '{"message": "{{input}}"}',
                    "output_path": "$.reply",
                },
                "variable_mapping": {"input": str(_column(dataset, "input").id)},
            },
        ],
        [_metric(evaluator, dataset)],
    )

    counts = _counts(_preview(auth_client, source, settings))

    assert [(order, carried, to_run) for order, carried, to_run, _ in counts] == [
        (0, 0, 3),
        (1, 3, 0),
        (2, 0, 3),
    ]
    assert counts[1][3] is None
    assert counts[0][3] and counts[2][3]


def test_only_the_picked_rows_are_counted(
    auth_client, dataset, prompt_version, evaluator, source
):
    rows = list(Row.objects.filter(dataset=dataset).order_by("order"))
    settings = _settings(
        dataset,
        [_prompt(prompt_version)],
        [_metric(evaluator, dataset)],
        row_ids=[str(rows[0].id), str(rows[2].id)],
    )

    assert _counts(_preview(auth_client, source, settings)) == [(0, 2, 0, None)]


def test_a_failed_row_or_a_failed_score_runs_again(
    auth_client, dataset, prompt_version, evaluator
):
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    created, _ = _create(auth_client, settings)
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run, failed=(0,), unscored=(1,))

    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 1, 2, None)]


def _retry(client, experiment, row_order):
    """Run one row of a finished experiment again; returns the new run."""
    (first,) = _runs(experiment)
    binding = NativeRunBinding.objects.get(run=first)
    row = NativeExampleBinding.objects.get(
        snapshot=binding.snapshot, row_order=row_order
    )
    with patch(START_CELLS, return_value="wf-cells"):
        again = client.post(
            f"{CREATE}{experiment.id}/rerun-cells/",
            {
                "cells": [
                    {
                        "column_id": str(binding.output_column_id),
                        "row_id": str(row.snapshot_row_id),
                    }
                ]
            },
            format="json",
        )
    assert again.status_code == 200, again.data
    (retry,) = [run for run in _runs(experiment) if run.pk != first.pk]
    return retry


def test_a_retry_that_failed_never_brings_the_older_answer_back(
    auth_client, dataset, prompt_version, evaluator, source
):
    """The failed retry replaced the row's cells, and its run ended as failed."""
    retry = _retry(auth_client, source, 1)
    _finish(dataset, retry, failed=(1,))
    assert ExperimentRun.objects.get(pk=retry.pk).status == "failed"
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )

    assert _counts(_preview(auth_client, source, settings)) == [(0, 2, 1, None)]
    created, _ = _carried_create(auth_client, source, settings)

    assert created.status_code == 200, created.data
    (run,) = _runs(
        ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    )
    items = ExperimentRunItem.no_workspace_objects.filter(run=run)
    assert sorted(item.output for item in items) == ["answer-0", "answer-2"]


def test_results_that_an_edit_replaced_are_not_carried_with_the_old_settings(
    auth_client, dataset, prompt_version, evaluator, source
):
    detail = auth_client.get(f"{CREATE}{source.id}/").data["result"]
    (saved,) = detail["prompt_configs"]
    with patch(START, return_value="wf-edit"):
        edited = auth_client.put(
            f"{CREATE}{source.id}/",
            {
                "prompt_config": [
                    {
                        **_prompt(prompt_version, model_params={"temperature": 0.9}),
                        "id": str(saved["id"]),
                    }
                ]
            },
            format="json",
        )
    assert edited.status_code == 200, edited.data
    (first, second) = sorted(_runs(source), key=lambda run: run.created_at)
    _finish(dataset, second)

    def count(temperature):
        prompt = _prompt(prompt_version, model_params={"temperature": temperature})
        settings = _settings(dataset, [prompt], [_metric(evaluator, dataset)])
        ((_, carried, to_run, reason),) = _counts(
            _preview(auth_client, source, settings)
        )
        return carried, to_run, reason

    assert ExperimentRun.objects.get(pk=first.pk).status == "completed"
    assert count(0.9) == (3, 0, None)
    # The cells hold the answers of the later run, whatever the first one recorded.
    assert count(0.2) == (
        0,
        3,
        "the newest results of the earlier experiment failed or came from other "
        "settings",
    )


@pytest.mark.parametrize("named", ["tool", "response schema"])
def test_an_edited_tool_or_schema_runs_every_row_again(
    named, auth_client, dataset, prompt_version, evaluator, organization, workspace
):
    """A run stores only their ids and reads them when it calls the model."""
    from model_hub.models.openai_tools import Tools
    from model_hub.models.run_prompt import UserResponseSchema

    tenant = {"organization": organization, "workspace": workspace}
    if named == "tool":
        saved = Tools.no_workspace_objects.create(
            name="lookup",
            description="Finds an order",
            config={"type": "object", "properties": {}},
            **tenant,
        )
        configuration = {"tools": [str(saved.id)], "tool_choice": "auto"}
    else:
        saved = UserResponseSchema.no_workspace_objects.create(
            name="order", schema={"type": "object"}, **tenant
        )
        configuration = {"response_format": str(saved.id)}
    settings = _settings(
        dataset,
        [_prompt(prompt_version, configuration=configuration)],
        [_metric(evaluator, dataset)],
    )
    created, _ = _create(auth_client, settings)
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run)

    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 3, 0, None)]
    saved.description = "Finds an order by its number"
    saved.save()
    assert _counts(_preview(auth_client, earlier, settings)) == [
        (0, 0, 3, "the prompt or model settings changed")
    ]


@pytest.fixture
def dataset_score(dataset):
    """A column that the dataset's own evaluation fills, with no value in row 2."""
    column = Column.objects.create(
        name="Tone score",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
    )
    for row in Row.objects.filter(dataset=dataset, order__lt=2):
        Cell.objects.create(dataset=dataset, column=column, row=row, value="calm")
    return column


def _save_version(client, dataset):
    saved = client.post(
        f"/model-hub/datasets/{dataset.id}/versions/",
        {
            "base_version_id": None,
            "description": "saved",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(Row.objects.get(dataset=dataset, order=0).id),
                    "column_id": str(_column(dataset, "input").id),
                    "value": "q-0 saved",
                }
            ],
        },
        format="json",
    )
    assert saved.status_code == 201, saved.data
    return str(saved.data["result"]["version"]["id"])


def test_a_saved_versions_rows_are_kept_when_the_current_rows_are_the_same(
    auth_client, dataset, prompt_version, evaluator, dataset_score
):
    """What Start from advises after a run on a saved version: choose Current rows."""
    Cell.objects.filter(
        dataset=dataset, column=_column(dataset, "expected"), row__order=1
    ).delete()
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    version = _save_version(auth_client, dataset)
    created, _ = _create(auth_client, {**settings, "dataset_version_id": version})
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run)

    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 3, 0, None)]
    Cell.objects.filter(
        dataset=dataset, column=_column(dataset, "input"), row__order=2
    ).update(value="another question")
    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 2, 1, None)]


@pytest.mark.parametrize(
    ("reader", "carried"),
    [("nobody", 3), ("the prompt", 1), ("an evaluator", 1), ("the whole row", 1)],
)
def test_a_new_dataset_score_changes_a_row_only_for_a_run_that_reads_it(
    reader, carried, auth_client, dataset, prompt_version, evaluator, dataset_score
):
    prompt, metric = _prompt(prompt_version), _metric(evaluator, dataset)
    if reader == "the prompt":
        prompt["prompt_version"] = str(
            PromptVersion.no_workspace_objects.create(
                original_template=prompt_version.original_template,
                template_version="v9",
                prompt_config_snapshot={
                    "messages": [
                        {"role": "user", "content": "{{input}} was {{ Tone score }}"}
                    ],
                    "configuration": {},
                },
                variable_names={},
            ).id
        )
    elif reader == "an evaluator":
        metric["config"]["mapping"]["text"] = str(dataset_score.id)
    elif reader == "the whole row":
        metric["config"]["run_config"] = {"data_injection": {"full_row": True}}
    settings = _settings(dataset, [prompt], [metric])
    created, _ = _create(auth_client, settings)
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run)

    # The dataset scores its rows again: two scores change, no row does.
    Cell.objects.filter(dataset=dataset, column=dataset_score).update(value="angry")

    assert _counts(_preview(auth_client, earlier, settings)) == [
        (0, carried, 3 - carried, None)
    ]


def test_what_carried_rows_cost_is_not_spent_again(
    auth_client, dataset, prompt_version, evaluator
):
    settings = _settings(
        dataset,
        [_prompt(prompt_version)],
        [_metric(evaluator, dataset)],
        limits={"max_cost_usd": 5},
    )
    created, _ = _create(auth_client, settings)
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run, cost=1.6)
    for order in (3, 4):
        _add_row(dataset, order, input=f"q-{order}", expected=f"a-{order}")
    copied, _ = _carried_create(auth_client, earlier, settings)
    assert copied.status_code == 200, copied.data
    assert copied.data["result"]["carry_over"]["carried"] == 3
    (new,) = _runs(
        ExperimentsTable.objects.get(id=copied.data["result"]["experiment_id"])
    )

    # 4.80 came with the carried rows: this run has its own 5 dollars.
    _finish(dataset, new, cost=1.6)

    new.refresh_from_db()
    assert new.status == "completed"
    assert new.items.count() == 5


def test_a_run_with_carried_rows_still_stops_at_its_own_cap(
    auth_client, dataset, prompt_version, evaluator
):
    settings = _settings(
        dataset,
        [_prompt(prompt_version)],
        [_metric(evaluator, dataset)],
        limits={"max_cost_usd": 5},
    )
    created, _ = _create(auth_client, settings)
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run, cost=0.1)
    for order in (3, 4):
        _add_row(dataset, order, input=f"q-{order}", expected=f"a-{order}")
    copied, _ = _carried_create(auth_client, earlier, settings)
    (new,) = _runs(
        ExperimentsTable.objects.get(id=copied.data["result"]["experiment_id"])
    )

    with pytest.raises(RunWriteError, match="spend cap of \\$5 reached"):
        _finish(dataset, new, cost=5)


def test_nothing_is_copied_when_no_row_can_be_kept(
    auth_client, dataset, prompt_version, evaluator, source, user
):
    """The form asks again at every change, and a dataset can have any size."""
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    older = ExperimentsTable.objects.create(
        name="From v1.68", dataset=dataset, user=user
    )
    with patch("model_hub.views.experiments.create_dataset_snapshot") as copy:
        unrecorded = _preview(auth_client, older, settings)
        with patch("model_hub.services.experiment_run_scope.NATIVE_SNAPSHOT_ROWS", 2):
            too_many = _preview(auth_client, source, settings)

    assert unrecorded.status_code == too_many.status_code == 400
    assert "did not record its results per row" in str(unrecorded.data)
    assert "more than 10,000 rows" in str(too_many.data)
    copy.assert_not_called()


def test_carried_rows_are_written_at_once(
    auth_client, dataset, prompt_version, evaluator, source
):
    """A run can keep thousands of rows inside the request that creates it."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    with CaptureQueriesContext(connection) as queries:
        created, _ = _carried_create(auth_client, source, settings)

    assert created.status_code == 200, created.data
    assert created.data["result"]["carry_over"]["carried"] == 3
    table = ExperimentRunItem._meta.db_table
    writes = [
        query["sql"][:60]
        for query in queries
        if query["sql"].startswith((f'INSERT INTO "{table}"', f'UPDATE "{table}"'))
    ]
    assert len(writes) == 1, writes


def test_a_retried_row_is_carried_from_its_retry_and_the_others_from_the_first_run(
    auth_client, dataset, prompt_version, evaluator
):
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    created, _ = _create(auth_client, settings)
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (first,) = _runs(earlier)
    _finish(dataset, first, failed=(1,))
    earlier.status = StatusType.COMPLETED.value
    earlier.save(update_fields=["status"])
    retry = _retry(auth_client, earlier, 1)
    _finish(dataset, retry)

    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 3, 0, None)]
    copied, _ = _carried_create(auth_client, earlier, settings)
    assert copied.status_code == 200, copied.data
    (run,) = _runs(
        ExperimentsTable.objects.get(id=copied.data["result"]["experiment_id"])
    )
    assert {
        item.metadata["carried_from"]["run_id"]
        for item in ExperimentRunItem.no_workspace_objects.filter(run=run)
    } == {str(first.pk), str(retry.pk)}


def test_an_experiment_from_before_per_row_results_says_why_every_row_runs(
    auth_client, dataset, prompt_version, evaluator, user
):
    """As v1.68.0 stored one: a snapshot dataset and no per-row identity."""
    earlier = ExperimentsTable.objects.create(
        name="From v1.68", dataset=dataset, user=user
    )
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )

    preview = _preview(auth_client, earlier, settings)
    created, start = _carried_create(auth_client, earlier, settings)

    assert preview.status_code == created.status_code == 400
    assert "did not record its results per row" in str(preview.data)
    start.assert_not_called()


def test_a_create_that_would_run_every_row_is_refused_when_carrying_was_asked(
    auth_client, dataset, prompt_version, source, organization, workspace
):
    """A composite evaluation is not recorded per row, so nothing is kept."""
    composite = EvalTemplate.no_workspace_objects.create(
        name=f"composite-{uuid.uuid4().hex[:8]}",
        owner="user",
        template_type="composite",
        organization=organization,
        workspace=workspace,
        config={"required_keys": ["text"], "output": "score"},
    )
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(composite, dataset)]
    )
    before = ExperimentsTable.objects.count()

    preview = _preview(auth_client, source, settings)
    created, start = _carried_create(auth_client, source, settings)

    assert preview.status_code == created.status_code == 400
    assert "every row runs" in str(preview.data)
    start.assert_not_called()
    assert ExperimentsTable.objects.count() == before


@pytest.fixture
def agent(organization, workspace, user):
    """An active Agent Playground graph with one text node."""
    from agent_playground.models import Graph, GraphVersion, Node, NodeTemplate
    from agent_playground.models.choices import (
        GraphVersionStatus,
        NodeType,
        PortMode,
    )

    graph = Graph.no_workspace_objects.create(
        name="Support agent",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    template = NodeTemplate.no_workspace_objects.filter(
        name="deterministic_text"
    ).first() or NodeTemplate.no_workspace_objects.create(
        name="deterministic_text",
        display_name="Text",
        description="Text",
        categories=[],
        input_definition=[],
        output_definition=[{"key": "output", "data_schema": {"type": "string"}}],
        input_mode=PortMode.STRICT,
        output_mode=PortMode.STRICT,
        config_schema={"type": "object"},
    )
    node = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=template,
        type=NodeType.ATOMIC,
        name="Reply",
        config={"input_key": "input"},
        position={"x": 0, "y": 0},
    )
    return {"graph": graph, "version": version, "node": node}


def test_an_agent_graph_carries_until_what_it_runs_changes(
    auth_client, dataset, evaluator, agent
):
    settings = _settings(
        dataset,
        [
            {
                "name": "Support agent",
                "agent_id": str(agent["graph"].id),
                "agent_version": str(agent["version"].id),
            }
        ],
        [_metric(evaluator, dataset)],
    )
    created, _ = _create(auth_client, settings)
    assert created.status_code == 200, created.data
    earlier = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(earlier)
    _finish(dataset, run)
    # As the graph worker seals a row once every node of it has finished.
    for item in ExperimentRunItem.no_workspace_objects.filter(run=run):
        item.metadata = {**item.metadata, "native_graph": {"sealed": True}}
        item.save(update_fields=["metadata"])
    _add_row(dataset, 3, input="q-3", expected="a-3")

    assert _counts(_preview(auth_client, earlier, settings)) == [(0, 3, 1, None)]
    copied, _ = _carried_create(auth_client, earlier, settings)
    assert copied.status_code == 200, copied.data
    assert copied.data["result"]["carry_over"]["carried"] == 3

    type(agent["node"]).no_workspace_objects.filter(pk=agent["node"].pk).update(
        config={"input_key": "input", "transform": "upper"}
    )
    ((_, carried, to_run, reason),) = _counts(_preview(auth_client, earlier, settings))
    assert (carried, to_run) == (0, 4)
    assert reason == "the agent graph changed"


def test_the_preview_leaves_no_snapshot_behind(
    auth_client, dataset, prompt_version, evaluator, source
):
    settings = _settings(
        dataset, [_prompt(prompt_version)], [_metric(evaluator, dataset)]
    )
    before = (
        NativeExperimentSnapshot.objects.count(),
        Dataset.no_workspace_objects.count(),
        ExperimentRun.no_workspace_objects.count(),
    )

    with patch(START) as start:
        assert _preview(auth_client, source, settings).status_code == 200

    start.assert_not_called()
    assert before == (
        NativeExperimentSnapshot.objects.count(),
        Dataset.no_workspace_objects.count(),
        ExperimentRun.no_workspace_objects.count(),
    )


@pytest.mark.parametrize(
    ("template_name", "node_config"),
    [
        ("http_request", {"method": "GET", "url": "https://postman-echo.com/get"}),
        (
            "code_execution",
            {"language": "python", "code": "def main(inputs):\n    return 'ok'\n"},
        ),
    ],
)
def test_api_and_code_node_agent_graphs_create_experiments(
    auth_client,
    organization,
    workspace,
    user,
    dataset,
    evaluator,
    template_name,
    node_config,
):
    from agent_playground.models import Graph, GraphVersion, Node, NodeTemplate
    from agent_playground.models.choices import (
        GraphVersionStatus,
        NodeType,
        PortMode,
    )

    graph = Graph.no_workspace_objects.create(
        name=f"Agent {template_name}",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    template = NodeTemplate.no_workspace_objects.filter(
        name=template_name
    ).first() or NodeTemplate.no_workspace_objects.create(
        name=template_name,
        display_name=template_name,
        description=template_name,
        categories=[],
        input_definition=[],
        output_definition=[{"key": "output", "data_schema": {"type": "string"}}],
        input_mode=PortMode.STRICT,
        output_mode=PortMode.STRICT,
        config_schema={"type": "object"},
    )
    Node.no_workspace_objects.create(
        graph_version=version,
        node_template=template,
        type=NodeType.ATOMIC,
        name="Step",
        config=node_config,
        position={"x": 0, "y": 0},
    )
    settings = _settings(
        dataset,
        [
            {
                "name": f"Agent {template_name}",
                "agent_id": str(graph.id),
                "agent_version": str(version.id),
            }
        ],
        [_metric(evaluator, dataset)],
    )
    with patch(
        "agent_playground.templates.code_execution.code_node_enabled",
        return_value=True,
    ):
        created, _ = _create(auth_client, settings)
    assert created.status_code == 200, created.data
    exp = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(exp)
    graph_plan = run.metadata["native_identity"]["graph_plan"]
    assert len(graph_plan["node_column_mapping"]) == 1
    assert len(graph_plan["terminal_column_ids"]) == 1


def test_mixed_graph_keeps_legacy_emitting_membership_for_backward_compat(
    auth_client, organization, workspace, user, dataset, evaluator, agent
):
    from agent_playground.models import Node, NodeTemplate
    from agent_playground.models.choices import NodeType, PortMode

    http_template = NodeTemplate.no_workspace_objects.filter(
        name="http_request"
    ).first() or NodeTemplate.no_workspace_objects.create(
        name="http_request",
        display_name="API Node",
        description="API Node",
        categories=[],
        input_definition=[],
        output_definition=[{"key": "response", "data_schema": {}}],
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.STRICT,
        config_schema={"type": "object"},
    )
    Node.no_workspace_objects.create(
        graph_version=agent["version"],
        node_template=http_template,
        type=NodeType.ATOMIC,
        name="Fetch",
        config={"method": "GET", "url": "https://postman-echo.com/get"},
        position={"x": 0, "y": 0},
    )
    settings = _settings(
        dataset,
        [
            {
                "name": "Mixed agent",
                "agent_id": str(agent["graph"].id),
                "agent_version": str(agent["version"].id),
            }
        ],
        [_metric(evaluator, dataset)],
    )
    created, _ = _create(auth_client, settings)
    assert created.status_code == 200, created.data
    exp = ExperimentsTable.objects.get(id=created.data["result"]["experiment_id"])
    (run,) = _runs(exp)
    graph_plan = run.metadata["native_identity"]["graph_plan"]
    assert set(graph_plan["node_column_mapping"]) == {str(agent["node"].id)}


def test_invalid_http_request_node_rejected_before_snapshot_creation(
    auth_client, organization, workspace, user, dataset, evaluator
):
    from agent_playground.models import Graph, GraphVersion, Node, NodeTemplate
    from agent_playground.models.choices import (
        GraphVersionStatus,
        NodeType,
        PortMode,
    )

    graph = Graph.no_workspace_objects.create(
        name="Bad HTTP agent",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    template = NodeTemplate.no_workspace_objects.filter(
        name="http_request"
    ).first() or NodeTemplate.no_workspace_objects.create(
        name="http_request",
        display_name="API Node",
        description="API Node",
        categories=[],
        input_definition=[],
        output_definition=[{"key": "response", "data_schema": {}}],
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.STRICT,
        config_schema={"type": "object"},
    )
    node = Node(
        graph_version=version,
        node_template=template,
        type=NodeType.ATOMIC,
        name="BrokenAPI",
        config={"method": "GET"},
        position={"x": 0, "y": 0},
    )
    Node.no_workspace_objects.bulk_create([node])
    before_snapshots = NativeExperimentSnapshot.objects.count()
    settings = _settings(
        dataset,
        [
            {
                "name": "Bad HTTP agent",
                "agent_id": str(graph.id),
                "agent_version": str(version.id),
            }
        ],
        [_metric(evaluator, dataset)],
    )
    created, _ = _create(auth_client, settings)
    assert created.status_code == 400
    assert NativeExperimentSnapshot.objects.count() == before_snapshots


def test_invalid_http_request_in_referenced_subgraph_rejected_before_snapshot(
    auth_client, organization, workspace, user, dataset, evaluator
):
    from agent_playground.models import Graph, GraphVersion, Node, NodeTemplate
    from agent_playground.models.choices import (
        GraphVersionStatus,
        NodeType,
        PortMode,
    )

    child_graph = Graph.no_workspace_objects.create(
        name="Broken Child Subgraph",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    child_version = GraphVersion.no_workspace_objects.create(
        graph=child_graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    template = NodeTemplate.no_workspace_objects.filter(
        name="http_request"
    ).first() or NodeTemplate.no_workspace_objects.create(
        name="http_request",
        display_name="API Node",
        description="API Node",
        categories=[],
        input_definition=[],
        output_definition=[{"key": "response", "data_schema": {}}],
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.STRICT,
        config_schema={"type": "object"},
    )
    Node.no_workspace_objects.bulk_create(
        [
            Node(
                graph_version=child_version,
                node_template=template,
                type=NodeType.ATOMIC,
                name="BrokenChildAPI",
                config={"method": "GET"},
                position={"x": 0, "y": 0},
            )
        ]
    )
    parent_graph = Graph.no_workspace_objects.create(
        name="Parent Graph",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    parent_version = GraphVersion.no_workspace_objects.create(
        graph=parent_graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    Node.no_workspace_objects.create(
        graph_version=parent_version,
        ref_graph_version=child_version,
        type=NodeType.SUBGRAPH,
        name="CallChild",
        config={},
        position={"x": 0, "y": 0},
    )
    before_snapshots = NativeExperimentSnapshot.objects.count()
    settings = _settings(
        dataset,
        [
            {
                "name": "Parent Graph",
                "agent_id": str(parent_graph.id),
                "agent_version": str(parent_version.id),
            }
        ],
        [_metric(evaluator, dataset)],
    )
    created, _ = _create(auth_client, settings)
    assert created.status_code == 400
    assert NativeExperimentSnapshot.objects.count() == before_snapshots


def test_put_rejects_invalid_http_request_agent_before_write(
    auth_client, organization, workspace, user, dataset, source
):
    from agent_playground.models import Graph, GraphVersion, Node, NodeTemplate
    from agent_playground.models.choices import (
        GraphVersionStatus,
        NodeType,
        PortMode,
    )

    bad_graph = Graph.no_workspace_objects.create(
        name="Bad HTTP Put Agent",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    bad_version = GraphVersion.no_workspace_objects.create(
        graph=bad_graph, version_number=1, status=GraphVersionStatus.ACTIVE
    )
    template = NodeTemplate.no_workspace_objects.filter(
        name="http_request"
    ).first() or NodeTemplate.no_workspace_objects.create(
        name="http_request",
        display_name="API Node",
        description="API Node",
        categories=[],
        input_definition=[],
        output_definition=[{"key": "response", "data_schema": {}}],
        input_mode=PortMode.DYNAMIC,
        output_mode=PortMode.STRICT,
        config_schema={"type": "object"},
    )
    Node.no_workspace_objects.bulk_create(
        [
            Node(
                graph_version=bad_version,
                node_template=template,
                type=NodeType.ATOMIC,
                name="BrokenPutAPI",
                config={"method": "GET"},
                position={"x": 0, "y": 0},
            )
        ]
    )
    before_runs = ExperimentRun.no_workspace_objects.count()
    edited = auth_client.put(
        f"{CREATE}{source.id}/",
        {
            "prompt_config": [
                {
                    "name": "Bad HTTP Put Agent",
                    "agent_id": str(bad_graph.id),
                    "agent_version": str(bad_version.id),
                }
            ]
        },
        format="json",
    )
    assert edited.status_code == 400
    assert ExperimentRun.no_workspace_objects.count() == before_runs
