"""Reruns, added evaluations and saves while a run of the experiment is going.

They are accepted. A rerun that shares the going run's pinned outputs waits and
starts when that run has ended; every other one starts beside it.
"""

import time
import uuid
from unittest.mock import patch

import pytest
from django.utils import timezone

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.native_experiment_runs import (
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services import experiment_waiting_rerun as waiting
from model_hub.services.dataset_snapshot import create_dataset_snapshot
from model_hub.views.experiment_runner import ExperimentRunner
from tfc.temporal.experiments.client import waiting_rerun_workflow_id

pytestmark = pytest.mark.django_db

START_MAIN = "tfc.temporal.experiments.start_experiment_v2_workflow"
START_RERUN = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"
START_WAITING = "tfc.temporal.experiments.start_wait_then_rerun_workflow"
IS_LIVE = "tfc.temporal.experiments.client.experiment_run_is_live"
WAS_STARTED = "tfc.temporal.experiments.client.rerun_was_started"
WAITS = "This experiment is still running. The rerun starts when it finishes."


@pytest.fixture
def template(db):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"has_text_{uuid.uuid4().hex[:8]}",
        owner="system",
        eval_type="code",
        config={
            "required_keys": ["text"],
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "config": {},
        },
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template, criteria="has text"
    )
    version.is_default = True
    version.save(update_fields=["is_default"])
    return template


@pytest.fixture
def source(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Rerun source",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="question",
        dataset=dataset,
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(column.id)]
    dataset.save(update_fields=["column_order"])
    for order in (1, 2):
        row = Row.objects.create(dataset=dataset, order=order)
        Cell.objects.create(dataset=dataset, row=row, column=column, value="hello")
    prompt = PromptTemplate.objects.create(
        name="Rerun prompt",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    version = PromptVersion.objects.create(
        original_template=prompt,
        template_version="v1",
        prompt_config_snapshot=[
            {
                "messages": [{"role": "user", "content": "Say hello"}],
                "configuration": {"model": "gpt-4o-mini"},
            }
        ],
    )
    return dataset, column, prompt, version


@pytest.fixture
def earlier_experiment(source, template, organization, workspace, user):
    """A finished experiment without bound runs: two outputs, two evaluations."""
    dataset, _, prompt, version = source
    experiment = ExperimentsTable.objects.create(
        name="Earlier", dataset=dataset, user=user, experiment_type="llm"
    )
    snapshot, _, _ = create_dataset_snapshot(dataset, experiment)
    experiment.refresh_from_db()
    text = Column.objects.get(dataset=snapshot, name="question")
    for name in ("A", "B"):
        variant = ExperimentDatasetTable.objects.create(
            name=name, experiment=experiment
        )
        ExperimentPromptConfig.objects.create(
            experiment_dataset=variant,
            prompt_template=prompt,
            prompt_version=version,
            name=name,
            model="gpt-4o-mini",
        )
        output = Column.objects.create(
            dataset=snapshot,
            name=name,
            data_type="text",
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(variant.id),
        )
        variant.columns.add(output)
        for row in Row.objects.filter(dataset=snapshot):
            Cell.objects.create(
                dataset=snapshot,
                row=row,
                column=output,
                value="hi",
                status=CellStatus.PASS.value,
            )
    for name in ("Eval 1", "Eval 2"):
        experiment.user_eval_template_ids.add(
            UserEvalMetric.objects.create(
                name=name,
                organization=organization,
                workspace=workspace,
                dataset=snapshot,
                template=template,
                config={"mapping": {"text": str(text.id)}},
                source_id=str(experiment.id),
            )
        )
    runner = ExperimentRunner(experiment_id=experiment.id)
    runner.load_experiment()
    runner.empty_or_create_evals_column()
    for column in Column.objects.filter(
        dataset=snapshot, source=SourceChoices.EXPERIMENT_EVALUATION.value
    ):
        for row in Row.objects.filter(dataset=snapshot):
            Cell.objects.update_or_create(
                dataset=snapshot,
                row=row,
                column=column,
                defaults={"value": "Passed", "status": CellStatus.PASS.value},
            )
    ExperimentsTable.objects.filter(id=experiment.id).update(
        status=StatusType.COMPLETED.value
    )
    experiment.refresh_from_db()
    assert not NativeExperimentSnapshot.objects.filter(experiment=experiment).exists()
    return experiment


@pytest.fixture
def new_experiment(auth_client, source, template):
    """An experiment just created: its bound first run is going."""
    dataset, column, prompt, version = source
    entry = {
        "prompt_id": str(prompt.id),
        "prompt_version": str(version.id),
    }
    with patch(START_MAIN, return_value="wf-main"):
        response = auth_client.post(
            "/model-hub/experiments/v2/",
            {
                "name": "New",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "prompt_config": [
                    {**entry, "name": "A", "model": "gpt-4o-mini"},
                    {**entry, "name": "B", "model": "gpt-4o"},
                ],
                "user_eval_metrics": [
                    {
                        "template_id": str(template.id),
                        "name": "Eval 1",
                        "config": {"mapping": {"text": str(column.id)}},
                    }
                ],
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    assert NativeRunBinding.objects.filter(snapshot__experiment=experiment).count() == 2
    return experiment


def _finish(experiment, status=StatusType.COMPLETED.value):
    ExperimentRun.objects.filter(
        id__in=NativeRunBinding.objects.filter(
            snapshot__experiment=experiment
        ).values_list("run_id", flat=True)
    ).update(status="completed", completed_at=timezone.now())
    ExperimentsTable.objects.filter(id=experiment.id).update(status=status)


def _rerun(client, experiment, body, **headers):
    return client.post(
        f"/model-hub/experiments/v2/{experiment.id}/rerun-cells/",
        body,
        format="json",
        **headers,
    )


def _variant_ids(experiment):
    return [
        str(pk)
        for pk in ExperimentDatasetTable.objects.filter(experiment=experiment)
        .order_by("name")
        .values_list("id", flat=True)
    ]


def _metric_ids(experiment):
    return [
        str(pk)
        for pk in experiment.user_eval_template_ids.order_by("name").values_list(
            "id", flat=True
        )
    ]


def _entries(experiment):
    """The evaluations as the edit form sends them back."""
    return [
        {
            "id": str(metric.id),
            "template_id": str(metric.template_id),
            "name": metric.name,
            "model": metric.model,
            "error_localizer": metric.error_localizer,
            "kb_id": None,
            "config": {
                "mapping": metric.config["mapping"],
                "config": metric.config.get("config", {}),
            },
        }
        for metric in experiment.user_eval_template_ids.order_by("name")
    ]


# ---- Reruns beside a going run -------------------------------------------


def test_evaluations_rerun_one_after_the_other(auth_client, earlier_experiment):
    first, second = _metric_ids(earlier_experiment)
    with patch(START_RERUN, side_effect=["wf-1", "wf-2"]) as start:
        for metric_id, workflow_id in ((first, "wf-1"), (second, "wf-2")):
            response = _rerun(
                auth_client, earlier_experiment, {"user_eval_metric_ids": [metric_id]}
            )
            assert response.status_code == 200, response.data
            assert response.data["result"]["workflow_id"] == workflow_id
            earlier_experiment.refresh_from_db()
            assert earlier_experiment.status == StatusType.RUNNING.value

    assert [call.kwargs["eval_template_ids"] for call in start.call_args_list] == [
        [first],
        [second],
    ]


# ---- Reruns that wait for the going run ----------------------------------


def test_evaluation_rerun_waits_for_the_first_run(auth_client, new_experiment):
    metric_ids = _metric_ids(new_experiment)
    before = list(
        Cell.objects.filter(dataset=new_experiment.snapshot_dataset)
        .order_by("id")
        .values_list("id", "status", "value", "updated_at")
    )
    with (
        patch(START_WAITING, return_value="wf-waiting") as queued,
        patch(START_RERUN) as started,
    ):
        response = _rerun(
            auth_client, new_experiment, {"user_eval_metric_ids": metric_ids}
        )

    assert response.status_code == 200, response.data
    assert response.data["result"] == {"message": WAITS, "workflow_id": "wf-waiting"}
    assert queued.call_args.kwargs["request"]["user_eval_metric_ids"] == metric_ids
    started.assert_not_called()
    assert before == list(
        Cell.objects.filter(dataset=new_experiment.snapshot_dataset)
        .order_by("id")
        .values_list("id", "status", "value", "updated_at")
    )


def test_column_and_cell_reruns_wait_for_the_going_run(auth_client, new_experiment):
    variant_id = _variant_ids(new_experiment)[1]
    output = Column.objects.get(
        source_id=variant_id, source=SourceChoices.EXPERIMENT.value
    )
    row = Row.objects.filter(dataset=new_experiment.snapshot_dataset).first()
    cell = {"column_id": str(output.id), "row_id": str(row.id)}
    with (
        patch(START_WAITING, return_value="wf-waiting") as queued,
        patch(START_RERUN) as started,
    ):
        column = _rerun(auth_client, new_experiment, {"source_ids": [variant_id]})
        cells = _rerun(auth_client, new_experiment, {"cells": [cell]})

    assert (column.status_code, cells.status_code) == (200, 200), (
        column.data,
        cells.data,
    )
    requests = [call.kwargs["request"] for call in queued.call_args_list]
    assert requests[0]["source_ids"] == [variant_id]
    assert requests[1]["cells"] == [cell]
    digests = {call.kwargs["request_digest"] for call in queued.call_args_list}
    assert len(digests) == 2
    started.assert_not_called()


def test_a_waiting_request_is_checked_before_it_is_accepted(
    auth_client, new_experiment
):
    output = Column.objects.filter(
        source_id=_variant_ids(new_experiment)[0],
        source=SourceChoices.EXPERIMENT.value,
    ).get()
    with patch(START_WAITING) as queued:
        unknown_row = _rerun(
            auth_client,
            new_experiment,
            {"cells": [{"column_id": str(output.id), "row_id": str(uuid.uuid4())}]},
        )
        unknown_metric = _rerun(
            auth_client, new_experiment, {"user_eval_metric_ids": [str(uuid.uuid4())]}
        )

    assert unknown_row.status_code == 400, unknown_row.data
    assert unknown_metric.status_code == 400, unknown_metric.data
    queued.assert_not_called()


def test_a_keyed_request_is_answered_for_the_state_it_names(
    auth_client, new_experiment
):
    with patch(START_WAITING) as queued:
        response = _rerun(
            auth_client,
            new_experiment,
            {"source_ids": _variant_ids(new_experiment)[:1]},
            HTTP_IDEMPOTENCY_KEY="retry-1",
        )

    assert response.status_code == 409, response.data
    queued.assert_not_called()


def test_a_rerun_that_cannot_be_queued_is_not_accepted(auth_client, new_experiment):
    with patch(START_WAITING, side_effect=RuntimeError("no service")):
        response = _rerun(
            auth_client,
            new_experiment,
            {"source_ids": _variant_ids(new_experiment)[:1]},
        )

    assert response.status_code == 500, response.data
    assert "Try again" in str(response.data)


# ---- Added evaluations and saves -----------------------------------------


@pytest.mark.parametrize("which", ["earlier_experiment", "new_experiment"])
def test_an_evaluation_added_with_run_is_saved_and_scored_afterwards(
    which, request, auth_client, template
):
    experiment = request.getfixturevalue(which)
    ExperimentsTable.objects.filter(id=experiment.id).update(
        status=StatusType.RUNNING.value
    )
    text = Column.objects.get(dataset=experiment.snapshot_dataset, name="question")
    with (
        patch(START_WAITING, return_value="wf-waiting") as queued,
        patch(START_MAIN) as main,
    ):
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            {
                "name": "Added",
                "template_id": str(template.id),
                "run": True,
                "config": {"mapping": {"text": str(text.id)}},
            },
            format="json",
        )

    assert response.status_code == 200, response.data
    added = experiment.user_eval_template_ids.get(name="Added")
    assert response.data["result"]["eval_id"] == str(added.id)
    assert queued.call_args.kwargs["request"] == {
        "user_eval_metric_ids": [str(added.id)]
    }
    assert queued.call_args.kwargs["new_metric_ids"] == [str(added.id)]
    main.assert_not_called()
    experiment.refresh_from_db()
    assert experiment.status == StatusType.RUNNING.value


def _put(client, experiment, body):
    return client.put(
        f"/model-hub/experiments/v2/{experiment.id}/", body, format="json"
    )


def test_saving_what_is_stored_during_a_run_changes_nothing(
    auth_client, new_experiment
):
    status = new_experiment.status
    with patch(START_WAITING) as queued, patch(START_MAIN) as main:
        response = _put(
            auth_client,
            new_experiment,
            {
                "column_id": None,
                "user_eval_metrics": _entries(new_experiment),
            },
        )

    assert response.status_code == 200, response.data
    queued.assert_not_called()
    main.assert_not_called()
    new_experiment.refresh_from_db()
    assert new_experiment.status == status


@pytest.mark.parametrize("which", ["earlier_experiment", "new_experiment"])
def test_an_evaluation_added_by_a_save_is_scored_afterwards(
    which, request, auth_client, template
):
    experiment = request.getfixturevalue(which)
    ExperimentsTable.objects.filter(id=experiment.id).update(
        status=StatusType.RUNNING.value
    )
    text = Column.objects.get(dataset=experiment.snapshot_dataset, name="question")
    entries = _entries(experiment)
    added = {
        "template_id": str(template.id),
        "name": "Added",
        "config": {"mapping": {"text": str(text.id)}},
    }
    with (
        patch(START_WAITING, return_value="wf-waiting") as queued,
        patch(START_MAIN) as main,
    ):
        response = _put(
            auth_client, experiment, {"user_eval_metrics": [*entries, added]}
        )

    assert response.status_code == 200, response.data
    metric = experiment.user_eval_template_ids.get(name="Added")
    assert queued.call_args.kwargs["request"] == {
        "user_eval_metric_ids": [str(metric.id)]
    }
    main.assert_not_called()
    # Its columns are set up when it is scored, not under the going run.
    assert not Column.objects.filter(source_id__endswith=str(metric.id)).exists()


def test_a_save_that_changes_a_bound_run_is_refused_and_rolled_back(
    auth_client, new_experiment
):
    entries = _entries(new_experiment)
    with patch(START_WAITING) as queued, patch(START_MAIN) as main:
        renamed = _put(
            auth_client,
            new_experiment,
            {"user_eval_metrics": [{**entries[0], "name": "Renamed"}]},
        )
        removed = _put(auth_client, new_experiment, {"user_eval_metrics": []})

    assert (renamed.status_code, removed.status_code) == (400, 400)
    queued.assert_not_called()
    main.assert_not_called()
    assert new_experiment.user_eval_template_ids.get().name == "Eval 1"


# ---- The status while a rerun waits --------------------------------------


def _statuses(client, experiment):
    """Every status the API answers for this experiment."""
    detail = client.get(f"/model-hub/experiments/v2/{experiment.id}/")
    rows = client.get(f"/model-hub/experiments/v2/{experiment.id}/rows/")
    columns = client.get(
        f"/model-hub/experiments/v2/{experiment.id}/rows/",
        {"column_config_only": "true"},
    )
    assert detail.status_code == rows.status_code == columns.status_code == 200
    answers = {
        detail.data["result"]["status"],
        rows.data["result"]["status"],
        columns.data["result"]["status"],
    }
    for path in LISTS:
        answers |= {
            entry["status"]
            for entry in _listed(client, path)
            if entry["id"] == str(experiment.id)
        }
    return answers


LISTS = ("experiments/v2/list/", "experiments/data/")


def _listed(client, path, **query):
    response = client.get(f"/model-hub/{path}", query)
    assert response.status_code == 200, response.data
    return response.data["results"]


def _wait_with(client, experiment, body):
    """The rerun's request is accepted; its waiting workflow's name."""
    with patch(START_WAITING, return_value="wf-waiting") as queued:
        response = _rerun(client, experiment, body)
    assert response.status_code == 200, response.data
    digest = queued.call_args.kwargs["request_digest"]
    return waiting_rerun_workflow_id(str(experiment.id), digest)


def _note(experiment):
    config = Dataset.objects.get(id=experiment.snapshot_dataset_id).dataset_config
    return (config or {}).get(waiting.MARK_KEY)


def test_an_experiment_is_running_until_the_waiting_rerun_has_ended(
    auth_client, new_experiment, user, workspace
):
    body = {"source_ids": _variant_ids(new_experiment)[:1]}
    workflow_id = _wait_with(auth_client, new_experiment, body)

    # The first run has ended, the accepted rerun has not started.
    _finish(new_experiment)
    assert _statuses(auth_client, new_experiment) == {"Running"}
    new_experiment.refresh_from_db()
    assert new_experiment.status == StatusType.COMPLETED.value

    with patch(START_RERUN, return_value="wf-rerun"):
        answer = _look(
            new_experiment,
            body,
            user,
            workspace,
            execution_key=f"{workflow_id}:run-1",
        )
    assert answer == waiting.DONE
    assert _note(new_experiment) is None
    assert _statuses(auth_client, new_experiment) == {"Queued"}

    _finish(new_experiment)
    assert _statuses(auth_client, new_experiment) == {"Completed"}


def test_an_experiment_is_running_until_the_last_waiting_rerun_has_ended(
    auth_client, new_experiment, user, workspace
):
    bodies = [{"source_ids": [variant]} for variant in _variant_ids(new_experiment)]
    names = [_wait_with(auth_client, new_experiment, body) for body in bodies]
    for body, workflow_id in zip(bodies, names, strict=True):
        _finish(new_experiment)
        assert _statuses(auth_client, new_experiment) == {"Running"}
        with patch(START_RERUN, return_value="wf-rerun"):
            assert (
                _look(
                    new_experiment,
                    body,
                    user,
                    workspace,
                    execution_key=f"{workflow_id}:run-1",
                )
                == waiting.DONE
            )
    _finish(new_experiment)
    assert _statuses(auth_client, new_experiment) == {"Completed"}


@pytest.mark.parametrize("path", LISTS)
def test_the_lists_filter_by_the_status_they_show(auth_client, new_experiment, path):
    def found(**query):
        return [entry["id"] for entry in _listed(auth_client, path, **query)]

    _wait_with(
        auth_client, new_experiment, {"source_ids": _variant_ids(new_experiment)[:1]}
    )
    _finish(new_experiment)
    mine = [str(new_experiment.id)]
    assert found(status="Running") == mine
    assert found(status="Completed") == []
    assert found(filter='eq(status, "Running")') == mine
    assert found(filter='in(status, ["Completed", "Failed"])') == []
    waiting.end_waiting(new_experiment.id)
    assert found(status="Running") == []
    assert found(status="Completed") == mine
    assert found(filter='eq(status, "Completed")') == mine


def test_an_experiment_can_be_edited_while_only_a_rerun_waits(
    auth_client, new_experiment
):
    _wait_with(
        auth_client, new_experiment, {"source_ids": _variant_ids(new_experiment)[:1]}
    )
    _finish(new_experiment)
    with patch(START_RERUN), patch(START_MAIN):
        response = _put(auth_client, new_experiment, {"user_eval_metrics": []})
    assert response.status_code == 200, response.data
    assert response.data["result"]["status"] == "Running"


def test_a_stop_ends_what_waits_between_two_runs(
    auth_client, new_experiment, user, workspace
):
    body = {"source_ids": _variant_ids(new_experiment)[:1]}
    workflow_id = _wait_with(auth_client, new_experiment, body)
    _finish(new_experiment)
    cancelled = {
        "main_cancelled": False,
        "main_confirmed": True,
        "rerun_cancelled": 1,
        "reruns_confirmed": True,
    }
    with patch(
        "tfc.temporal.experiments.cancel_all_experiment_workflows",
        return_value=cancelled,
    ) as cancel:
        response = auth_client.post(
            f"/model-hub/experiments/v2/{new_experiment.id}/stop/", {}, format="json"
        )
    assert response.status_code == 200, response.data
    cancel.assert_called_once()
    assert _statuses(auth_client, new_experiment) == {"Cancelled"}
    assert _note(new_experiment) is None
    # What the first run has done stays done.
    assert set(
        NativeRunBinding.objects.filter(
            snapshot__experiment=new_experiment
        ).values_list("run__status", flat=True)
    ) == {"completed"}

    # A look that was under way does not bring the note back.
    waiting._mark_waiting(new_experiment.id, workflow_id)
    assert _note(new_experiment) is None
    _finish(new_experiment)
    assert _statuses(auth_client, new_experiment) == {"Completed"}


def test_a_waiting_rerun_that_starts_nothing_leaves_the_experiment_completed(
    auth_client, new_experiment, user, workspace
):
    body = {"user_eval_metric_ids": _metric_ids(new_experiment)}
    workflow_id = _wait_with(auth_client, new_experiment, body)
    _finish(new_experiment)
    new_experiment.user_eval_template_ids.clear()
    with patch(START_RERUN) as started:
        assert (
            _look(
                new_experiment,
                body,
                user,
                workspace,
                execution_key=f"{workflow_id}:run-1",
            )
            == waiting.DONE
        )
    started.assert_not_called()
    assert _statuses(auth_client, new_experiment) == {"Completed"}


def test_a_rerun_that_was_not_accepted_does_not_count(auth_client, new_experiment):
    body = {"source_ids": _variant_ids(new_experiment)[:1]}
    with patch(START_WAITING, side_effect=RuntimeError("no service")):
        assert _rerun(auth_client, new_experiment, body).status_code == 500
    assert _note(new_experiment) is None

    # Sent again while it waits: the one that waits still counts.
    _wait_with(auth_client, new_experiment, body)
    with patch(START_WAITING, side_effect=RuntimeError("no service")):
        assert _rerun(auth_client, new_experiment, body).status_code == 500
    assert _note(new_experiment) is not None


def test_a_waiting_rerun_that_is_lost_counts_only_for_a_while(
    auth_client, new_experiment, user, workspace
):
    body = {"source_ids": _variant_ids(new_experiment)[:1]}
    workflow_id = _wait_with(auth_client, new_experiment, body)
    now = time.time()

    # Every look keeps the note, also when something else has removed it.
    with patch.object(waiting.time, "time", return_value=now + waiting.MARK_SECONDS):
        with patch(IS_LIVE, return_value=True):
            answer = _look(
                new_experiment,
                body,
                user,
                workspace,
                execution_key=f"{workflow_id}:run-1",
            )
    assert answer == waiting.WAIT
    assert _note(new_experiment)["workflow_ids"] == [workflow_id]
    assert _note(new_experiment)["until"] >= now + 2 * waiting.MARK_SECONDS

    _finish(new_experiment)
    assert _statuses(auth_client, new_experiment) == {"Running"}
    with patch.object(
        waiting.time, "time", return_value=now + 3 * waiting.MARK_SECONDS
    ):
        assert _statuses(auth_client, new_experiment) == {"Completed"}


# ---- A full rerun ---------------------------------------------------------


def _full_rerun(client, *experiments, **headers):
    return client.post(
        "/model-hub/experiments/v2/re-run/",
        {"experiment_ids": [str(experiment.id) for experiment in experiments]},
        format="json",
        **headers,
    )


def _start_column_rerun(client, experiment):
    _finish(experiment)
    with patch(START_RERUN, return_value="wf-rerun"):
        response = _rerun(
            client, experiment, {"source_ids": _variant_ids(experiment)[:1]}
        )
    assert response.status_code == 200, response.data
    experiment.refresh_from_db()
    assert experiment.status == StatusType.QUEUED.value


def test_a_full_rerun_waits_for_a_column_rerun(
    auth_client, new_experiment, user, workspace
):
    _start_column_rerun(auth_client, new_experiment)
    with (
        patch(START_WAITING, return_value="wf-waiting") as queued,
        patch(START_MAIN) as main,
    ):
        response = _full_rerun(auth_client, new_experiment)

    assert response.status_code == 200, response.data
    assert response.data["result"] == {
        "experiment_id": str(new_experiment.id),
        "run_id": "wf-waiting",
        "experiment_ids": [str(new_experiment.id)],
        "run_ids": ["wf-waiting"],
        "status": "Queued",
        "message": WAITS,
    }
    main.assert_not_called()
    request = queued.call_args.kwargs["request"]
    with patch(IS_LIVE, return_value=True), patch(START_MAIN) as main:
        assert _look(new_experiment, request, user, workspace) == waiting.WAIT
    main.assert_not_called()

    _finish(new_experiment)
    with patch(START_MAIN, return_value="wf-main") as main:
        for _ in range(2):  # The same look again, after its answer was lost.
            assert _look(new_experiment, request, user, workspace) == waiting.DONE
    main.assert_called_once()
    assert len(main.call_args.kwargs["native_runs"]) == 2
    new_experiment.refresh_from_db()
    assert new_experiment.status == StatusType.QUEUED.value
    # Sent again while it runs, the request is answered with that run.
    with patch(START_WAITING) as queued, patch(START_MAIN) as main:
        assert _full_rerun(auth_client, new_experiment).status_code == 200
    queued.assert_not_called()
    main.assert_not_called()


def test_a_full_rerun_of_several_experiments_starts_each_of_them(
    auth_client, new_experiment, earlier_experiment, user, workspace
):
    """One has a column rerun going, the other nothing: both wait and start."""
    _start_column_rerun(auth_client, new_experiment)
    with (
        patch(START_WAITING, side_effect=["wf-1", "wf-2"]) as queued,
        patch(START_MAIN) as main,
    ):
        response = _full_rerun(auth_client, new_experiment, earlier_experiment)
    assert response.status_code == 200, response.data
    assert response.data["result"]["run_ids"] == ["wf-1", "wf-2"]
    main.assert_not_called()
    asked = {
        call.kwargs["experiment_id"]: call.kwargs["request"]
        for call in queued.call_args_list
    }
    assert set(asked) == {str(new_experiment.id), str(earlier_experiment.id)}

    _finish(new_experiment)
    for experiment in (new_experiment, earlier_experiment):
        with patch(START_MAIN, return_value="wf-main") as main:
            answer = _look(experiment, asked[str(experiment.id)], user, workspace)
        assert answer == waiting.DONE
        main.assert_called_once()
        assert main.call_args.kwargs["experiment_id"] == str(experiment.id)


def test_a_full_rerun_does_not_repeat_a_full_run_that_is_going(
    auth_client, new_experiment
):
    with patch(START_WAITING) as queued, patch(START_MAIN) as main:
        response = _full_rerun(auth_client, new_experiment)
    assert response.status_code == 400, response.data
    queued.assert_not_called()
    main.assert_not_called()


def test_a_keyed_full_rerun_does_not_wait(auth_client, new_experiment):
    _start_column_rerun(auth_client, new_experiment)
    with patch(START_WAITING) as queued, patch(START_MAIN) as main:
        response = _full_rerun(
            auth_client, new_experiment, HTTP_IDEMPOTENCY_KEY="full-1"
        )
    assert response.status_code == 400, response.data
    queued.assert_not_called()
    main.assert_not_called()


# ---- What the waiting workflow does --------------------------------------


def _look(experiment, request, user, workspace, **changes):
    return waiting.start_waiting_rerun(
        **{
            "experiment_id": str(experiment.id),
            "request": request,
            "workspace_id": str(workspace.id),
            "user_id": str(user.id),
            "could_write": True,
            "new_metric_ids": [],
            "execution_key": "waiting-workflow:run-1",
            **changes,
        }
    )


@pytest.mark.parametrize(
    "live,answer", [(True, waiting.WAIT), (None, waiting.WAIT), (False, waiting.QUIET)]
)
def test_nothing_starts_while_the_run_is_going(
    new_experiment, user, workspace, live, answer
):
    request = {"source_ids": _variant_ids(new_experiment)[:1]}
    with patch(IS_LIVE, return_value=live), patch(START_RERUN) as started:
        assert _look(new_experiment, request, user, workspace) == answer
    started.assert_not_called()


def test_a_column_rerun_starts_once_when_the_run_has_ended(
    new_experiment, user, workspace
):
    variant_id = _variant_ids(new_experiment)[0]
    _finish(new_experiment)
    with patch(START_RERUN, return_value="wf-rerun") as started:
        assert (
            _look(new_experiment, {"source_ids": [variant_id]}, user, workspace)
            == waiting.DONE
        )
        new_experiment.refresh_from_db()
        assert new_experiment.status == StatusType.QUEUED.value
        # The same look again, after its answer was lost.
        assert (
            _look(new_experiment, {"source_ids": [variant_id]}, user, workspace)
            == waiting.DONE
        )

    started.assert_called_once()
    assert started.call_args.kwargs["native_runs"]
    assert len(started.call_args.kwargs["prompt_config_ids"]) == 1


@pytest.mark.parametrize("which", ["earlier_experiment", "new_experiment"])
def test_an_added_evaluation_is_scored_when_the_run_has_ended(
    which, request, user, workspace, organization, template
):
    experiment = request.getfixturevalue(which)
    _finish(experiment)
    text = Column.objects.get(dataset=experiment.snapshot_dataset, name="question")
    metric = UserEvalMetric.objects.create(
        name="Added",
        organization=organization,
        workspace=workspace,
        dataset=experiment.snapshot_dataset,
        template=template,
        config={"mapping": {"text": str(text.id)}},
        source_id=str(experiment.id),
    )
    experiment.user_eval_template_ids.add(metric)
    body = {"user_eval_metric_ids": [str(metric.id)]}
    with (
        patch(START_RERUN, return_value="wf-rerun") as started,
        patch(WAS_STARTED, return_value=False),
    ):
        answer = _look(
            experiment, body, user, workspace, new_metric_ids=[str(metric.id)]
        )

    assert answer == waiting.DONE
    started.assert_called_once()
    assert started.call_args.kwargs["eval_template_ids"] == [str(metric.id)]
    assert started.call_args.kwargs["eval_only"] is True
    columns = Column.objects.filter(source_id__endswith=f"-sourceid-{metric.id}")
    assert columns.count() >= 2
    experiment.snapshot_dataset.refresh_from_db()
    assert {str(column.id) for column in columns} <= set(
        experiment.snapshot_dataset.column_order
    )


def test_an_added_evaluation_a_run_has_scored_is_not_scored_again(
    earlier_experiment, user, workspace
):
    metric_id = _metric_ids(earlier_experiment)[0]
    with patch(START_RERUN) as started:
        answer = _look(
            earlier_experiment,
            {"user_eval_metric_ids": [metric_id]},
            user,
            workspace,
            new_metric_ids=[metric_id],
        )
    assert answer == waiting.DONE
    started.assert_not_called()


def test_an_added_evaluation_scored_on_one_output_is_scored_on_all(
    earlier_experiment, user, workspace
):
    """A column rerun that ended first scored it for its own output only."""
    metric_id = _metric_ids(earlier_experiment)[0]
    other = _variant_ids(earlier_experiment)[1]
    Column.objects.filter(
        source_id__startswith=f"{other}-", source_id__endswith=metric_id
    ).delete()
    with (
        patch(START_RERUN, return_value="wf-rerun") as started,
        patch(WAS_STARTED, return_value=False),
    ):
        answer = _look(
            earlier_experiment,
            {"user_eval_metric_ids": [metric_id]},
            user,
            workspace,
            new_metric_ids=[metric_id],
        )
    assert answer == waiting.DONE
    assert started.call_args.kwargs["eval_template_ids"] == [metric_id]
    assert Column.objects.filter(
        source_id__startswith=f"{other}-", source_id__endswith=metric_id, deleted=False
    ).exists()


def test_a_classic_rerun_that_was_started_is_not_started_again(
    earlier_experiment, user, workspace
):
    body = {"user_eval_metric_ids": _metric_ids(earlier_experiment)[:1]}
    with patch(START_RERUN) as started:
        with patch(WAS_STARTED, return_value=True):
            assert _look(earlier_experiment, body, user, workspace) == waiting.DONE
        with patch(WAS_STARTED, return_value=None):
            with pytest.raises(waiting.WaitingRerunNotStarted):
                _look(earlier_experiment, body, user, workspace)
    started.assert_not_called()


def test_nothing_starts_after_a_stop(new_experiment, user, workspace):
    _finish(new_experiment, status=StatusType.CANCELLED.value)
    request = {"source_ids": _variant_ids(new_experiment)[:1]}
    with patch(START_RERUN) as started:
        assert _look(new_experiment, request, user, workspace) == waiting.DONE
    started.assert_not_called()


def test_nothing_starts_for_a_person_who_lost_write_access(
    new_experiment, user, workspace
):
    _finish(new_experiment)
    request = {"source_ids": _variant_ids(new_experiment)[:1]}
    type(user).objects.filter(id=user.id).update(is_active=False)
    with patch(START_RERUN) as started:
        assert _look(new_experiment, request, user, workspace) == waiting.DONE
    started.assert_not_called()


@pytest.mark.parametrize("which", ["earlier_experiment", "new_experiment"])
def test_a_run_without_a_workflow_is_ended_first(which, request, user, workspace):
    """Marked as running, but the service has no workflow of it."""
    experiment = request.getfixturevalue(which)
    if which == "new_experiment":
        body = {"source_ids": _variant_ids(experiment)[:1]}
    else:
        body = {"user_eval_metric_ids": _metric_ids(experiment)[:1]}
        ExperimentsTable.objects.filter(id=experiment.id).update(
            status=StatusType.RUNNING.value
        )
    with (
        patch(IS_LIVE, return_value=False),
        patch(WAS_STARTED, return_value=False),
        patch(START_RERUN, return_value="wf-rerun") as started,
    ):
        assert _look(experiment, body, user, workspace) == waiting.QUIET
        started.assert_not_called()
        assert _look(experiment, body, user, workspace, take_over=True) == waiting.DONE
    started.assert_called_once()
