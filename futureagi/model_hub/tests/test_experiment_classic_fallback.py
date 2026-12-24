"""Whatever an experiment runs shows on its page.

Every run is recorded, with a built-in evaluator too. What no recorded run can
hold (a composite evaluation, more rows than a snapshot takes) runs on the
classic path, and the experiment then opens in the original results view.
"""

import uuid
from contextlib import contextmanager
from copy import deepcopy
from importlib import import_module
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import override_settings

from accounts.models.organization import Organization
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentRunItem, ExperimentsTable
from model_hub.models.native_experiment_runs import (
    NativeExperimentSnapshot,
    NativeRunBinding,
)
from model_hub.services.native_run_recording import (
    finish_native_run,
    record_attempt,
    start_attempt,
)

pytestmark = pytest.mark.django_db

CREATE = "/model-hub/experiments/v2/"
RERUN = "/model-hub/experiments/v2/re-run/"
START = "tfc.temporal.experiments.start_experiment_v2_workflow"
START_CELLS = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"
PROVIDER = "tfc.temporal.experiments.provider_policy.prompt_response"


@pytest.fixture
def dataset(organization, workspace, user):
    dataset = Dataset.objects.create(
        name="Classic fallback",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
    )
    column = Column.objects.create(
        name="input",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=column, row=row, value="hello")
    return dataset


def _built_in(**fields):
    """As seed_system_evals writes one: a system template, no version row."""
    template = EvalTemplate.no_workspace_objects.create(
        **{
            "name": f"built-in-{uuid.uuid4().hex[:8]}",
            "owner": "system",
            "config": {
                "eval_type_id": "IsJson",
                "required_keys": ["text"],
                "output": "Pass/Fail",
            },
            "output_type_normalized": "pass_fail",
            **fields,
        }
    )
    # Saving fills in the test's own organization and workspace.
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    return template


@pytest.fixture
def built_in_evaluator(workspace):
    template = _built_in()
    assert not EvalTemplateVersion.objects.filter(eval_template=template).exists()
    return template


@pytest.fixture
def labels_evaluator(workspace):
    """As the built-in Tone: it picks labels, which have no scores."""
    return _built_in(
        config={
            "eval_type_id": "AgentEvaluator",
            "required_keys": ["text"],
            "output": "choices",
        },
        output_type_normalized="deterministic",
        choices=["joy", "neutral"],
        multi_choice=True,
    )


@pytest.fixture
def saved_evaluator(organization, workspace):
    """A customer's evaluator with a saved version: only the rows decide the path."""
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


@pytest.fixture
def composite_evaluator(organization, workspace, saved_evaluator):
    """A composite evaluator with a saved version, as its editor writes one."""
    template = EvalTemplate.no_workspace_objects.create(
        name=f"composite-{uuid.uuid4().hex[:8]}",
        owner="user",
        organization=organization,
        workspace=workspace,
        template_type="composite",
        config={},
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        is_default=True,
        organization=organization,
        workspace=workspace,
    )
    return template


def _payload(dataset, prompt_version, evaluator=None, **settings):
    return {
        "name": f"exp-{uuid.uuid4().hex[:8]}",
        "dataset_id": str(dataset.id),
        "experiment_type": "llm",
        "prompt_config": [_prompt(prompt_version)],
        "user_eval_metrics": (
            [
                {
                    "template_id": str(evaluator.id),
                    "name": "Is JSON",
                    "config": {"mapping": {"text": "output"}},
                }
            ]
            if evaluator
            else []
        ),
        **settings,
    }


def _prompt(prompt_version, model="gpt-4o"):
    return {
        "prompt_id": str(prompt_version.original_template_id),
        "prompt_version": str(prompt_version.id),
        "model": model,
    }


def _finish(experiment):
    """End the going run: record what a worker would have for every row."""
    experiment.refresh_from_db()
    for binding in NativeRunBinding.objects.select_related("run").filter(
        snapshot__experiment=experiment, run__completed_at__isnull=True
    ):
        run, trials = binding.run, binding.effective_settings["trials"]
        for link in binding.snapshot.examples.all():
            for trial in range(1, trials + 1):
                attempt = {
                    "dataset": experiment.dataset,
                    "run_id": run.id,
                    "snapshot_row_id": link.snapshot_row_id,
                    "attempt_key": f"attempt-{run.id}-{link.id}-{trial}",
                    "trial_number": trial,
                }
                start_attempt(**attempt)
                record_attempt(
                    **attempt,
                    status="completed",
                    output="an output",
                    score_refs=[
                        {
                            "metric_id": pin["metric_id"],
                            "evaluator_version_id": pin["evaluator_version_id"],
                            "status": "assessed",
                            "value": 0,
                        }
                        for pin in run.evaluator_versions
                    ],
                )
        assert finish_native_run(dataset=experiment.dataset, run_id=run.id).completed_at
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )


def _create(auth_client, payload):
    """Create the experiment and end its first run."""
    with patch(START, return_value="wf-first") as start:
        response = auth_client.post(CREATE, payload, format="json")
    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert response.data["result"]["workflow_id"] == "wf-first"
    experiment = ExperimentsTable.objects.get(
        id=response.data["result"]["experiment_id"]
    )
    _finish(experiment)
    return experiment


def _runs(experiment):
    return [
        binding.run
        for binding in NativeRunBinding.objects.select_related("run")
        .filter(snapshot__experiment=experiment)
        .order_by("run__ordinal")
    ]


def _detail(auth_client, experiment):
    response = auth_client.get(f"{CREATE}{experiment.id}/")
    assert response.status_code == 200, response.data
    return response.data["result"]


def _listed(auth_client, experiment):
    response = auth_client.get(
        "/model-hub/experiments/v2/list/", {"dataset_id": str(experiment.dataset_id)}
    )
    assert response.status_code == 200, response.data
    (row,) = [r for r in response.data["results"] if r["id"] == str(experiment.id)]
    return row


def _add_evaluation(auth_client, experiment, evaluator, name="Added"):
    """More > Add evaluations > Add and score, as the drawer sends it."""
    with patch(START) as whole, patch(START_CELLS, return_value="wf-added") as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            {
                "template_id": str(evaluator.id),
                "name": name,
                "config": {"mapping": {"text": "output"}},
                "run": True,
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    whole.assert_not_called()
    start.assert_called_once()
    return UserEvalMetric.objects.get(id=response.data["result"]["eval_id"]), start


# ── Recorded with a built-in evaluator ─────────────────────────────────────────


def test_rerun_with_a_built_in_evaluator_is_a_new_recorded_run(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )

    with patch(START, return_value="wf-again") as start:
        response = auth_client.post(
            RERUN, {"experiment_ids": [str(experiment.id)]}, format="json"
        )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert len(start.call_args.kwargs["native_runs"]) == 1
    first, second = _runs(experiment)
    metric = experiment.user_eval_template_ids.get()
    for run in (first, second):
        (pin,) = run.evaluator_versions
        assert pin["metric_id"] == str(metric.id)
        assert pin["definition_source"] == "template"
        assert pin["version_number"] is None
        assert pin["explicit_pin"] is False
    # The same definition ran both times, so the two runs compare.
    assert first.evaluator_versions == second.evaluator_versions
    # Every organization shares the evaluator: nothing is ever written to it.
    assert not EvalTemplateVersion.all_objects.filter(
        eval_template=built_in_evaluator
    ).exists()

    detail = _detail(auth_client, experiment)
    assert detail["opens_in_full_results"] is True
    assert {run["run_id"] for run in detail["runs"]} == {str(first.id), str(second.id)}
    assert all(run["eval_versions"][0]["retired"] is False for run in detail["runs"])


def test_edit_with_a_built_in_evaluator_records_the_changed_prompt(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )

    with patch(START, return_value="wf-edit") as start:
        saved = auth_client.put(
            f"{CREATE}{experiment.id}/",
            {"prompt_config": [_prompt(prompt_version, model="gpt-4o-mini")]},
            format="json",
        )
        assert saved.status_code == 200, saved.data
        start.assert_called_once()
        assert len(start.call_args.kwargs["rerun_prompt_config_ids"]) == 1
        assert len(start.call_args.kwargs["native_runs"]) == 1

        # That run is going now: one more edit waits for it.
        start.reset_mock()
        refused = auth_client.put(
            f"{CREATE}{experiment.id}/",
            {"prompt_config": [_prompt(prompt_version, model="gpt-4.1")]},
            format="json",
        )

    assert refused.status_code == 400, refused.data
    assert "Wait for" in str(refused.data)
    start.assert_not_called()
    _finish(experiment)
    detail = _detail(auth_client, experiment)
    assert detail["opens_in_full_results"] is True
    # The replaced variant's run goes with it; the changed one is on the page.
    assert "gpt-4o-mini" in str(detail["runs"][0]["config"])


def test_selected_run_with_a_built_in_evaluator_is_recorded_again(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )
    variant = experiment.experiment_datasets.get()

    with patch(START_CELLS, return_value="wf-cells") as start:
        response = auth_client.post(
            f"{CREATE}{experiment.id}/rerun-cells/",
            {"source_ids": [str(variant.id)]},
            format="json",
        )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert start.call_args.kwargs["prompt_config_ids"] == [
        str(variant.prompt_config.id)
    ]
    assert len(start.call_args.kwargs["native_runs"]) == 1
    assert len(_runs(experiment)) == 2


def test_repeat_trials_run_with_a_built_in_evaluator(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator, trials=3)
    )

    (run,) = _runs(experiment)
    trials = ExperimentRunItem.objects.filter(run=run)
    assert sorted(trials.values_list("trial_number", flat=True)) == [1, 2, 3]


def test_another_organizations_version_of_a_built_in_evaluator_is_not_used(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    """One organization's version row on a shared evaluator changes nothing for
    the others: neither what is recorded, nor whether their experiments run."""
    other = Organization.objects.create(name="Another organization")
    foreign = EvalTemplateVersion.objects.create(
        eval_template=built_in_evaluator,
        version_number=1,
        is_default=True,
        config_snapshot={"eval_type_id": "Contains"},
    )
    EvalTemplateVersion.all_objects.filter(pk=foreign.pk).update(
        organization=other, workspace=None
    )

    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )

    metric = experiment.user_eval_template_ids.get()
    assert EvalTemplateVersion.objects.resolve_for_metric(metric) is None
    (pin,) = _runs(experiment)[0].evaluator_versions
    assert pin["definition_source"] == "template"
    assert pin["evaluator_version_id"] != str(foreign.id)


# ── Add evaluations > Add and score ───────────────────────────────────────────


@pytest.mark.parametrize("which", ["built_in_evaluator", "saved_evaluator"])
def test_an_added_evaluation_is_scored_in_a_recorded_run(
    which, request, auth_client, dataset, prompt_version, saved_evaluator
):
    evaluator = request.getfixturevalue(which)
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )

    metric, start = _add_evaluation(auth_client, experiment, evaluator)

    assert start.call_args.kwargs["eval_only"] is True
    (context,) = start.call_args.kwargs["native_runs"].values()
    first, added = _runs(experiment)
    assert context["run_id"] == str(added.id)
    assert added.metadata["native_identity"]["execution_mode"] == "eval_only"
    assert [pin["metric_id"] for pin in added.evaluator_versions] == [str(metric.id)]
    # Only one of the two scorers has it: never the evaluation sweeper as well.
    metric.refresh_from_db()
    assert metric.status == StatusType.RUNNING.value

    _finish(experiment)
    detail = _detail(auth_client, experiment)
    assert detail["opens_in_full_results"] is True
    newest = detail["runs"][0]
    assert newest["run_id"] == str(added.id)
    assert [e["metric_id"] for e in newest["eval_versions"]] == [str(metric.id)]


def test_run_evaluations_and_the_dataset_door_record_their_scores_too(
    auth_client, organization, workspace, user, dataset, prompt_version, saved_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    waiting = UserEvalMetric.objects.create(
        name="Waiting",
        template=saved_evaluator,
        dataset=experiment.snapshot_dataset,
        source_id=str(experiment.id),
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"text": "output"}},
    )

    with patch(START) as whole, patch(START_CELLS, return_value="wf") as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/run-evaluations/",
            {"eval_template_ids": [str(waiting.id)]},
            format="json",
        )
    assert response.status_code == 200, response.data
    whole.assert_not_called()
    assert len(start.call_args.kwargs["native_runs"]) == 1
    _finish(experiment)

    with patch(START) as whole, patch(START_CELLS, return_value="wf") as start:
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "template_id": str(saved_evaluator.id),
                "name": "from-the-dataset",
                "config": {"mapping": {"text": "output"}},
                "experiment_id": str(experiment.id),
                "run": True,
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    whole.assert_not_called()
    assert len(start.call_args.kwargs["native_runs"]) == 1
    _finish(experiment)

    assert len(_runs(experiment)) == 3
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True


def test_a_refused_scoring_leaves_nothing_for_the_sweeper(
    auth_client, organization, workspace, user, dataset, prompt_version, saved_evaluator
):
    """An evaluation of the sent messages needs them recorded; these runs have
    none. Told that it did not run, nobody is charged for it afterwards."""
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    waiting = UserEvalMetric.objects.create(
        name="Reads the prompt",
        template=saved_evaluator,
        dataset=experiment.snapshot_dataset,
        source_id=str(experiment.id),
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"text": "prompt_chain"}},
    )

    with patch(START) as whole, patch(START_CELLS) as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/run-evaluations/",
            {"eval_template_ids": [str(waiting.id)]},
            format="json",
        )

    assert response.status_code == 400, response.data
    assert "re-run the experiment" in str(response.data)
    whole.assert_not_called()
    start.assert_not_called()
    waiting.refresh_from_db()
    assert waiting.status == StatusType.INACTIVE.value
    assert not Cell.objects.filter(
        dataset_id=experiment.snapshot_dataset_id,
        column__source_id__endswith=f"-sourceid-{waiting.id}",
        status=CellStatus.RUNNING.value,
    ).exists()
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True

    # One that has scores keeps them: they were paid for, and nothing new came.
    variant = experiment.experiment_datasets.get()
    output = variant.columns.get(source=SourceChoices.EXPERIMENT.value)
    earlier = Cell.objects.create(
        dataset=experiment.snapshot_dataset,
        column=Column.objects.create(
            name="Reads the prompt",
            dataset=experiment.snapshot_dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{variant.id}-{output.id}-sourceid-{waiting.id}",
        ),
        row=Row.objects.get(dataset_id=experiment.snapshot_dataset_id),
        value="Passed",
        value_infos='{"reason": "it asks politely"}',
        status=CellStatus.PASS.value,
    )
    UserEvalMetric.objects.filter(pk=waiting.pk).update(
        status=StatusType.COMPLETED.value
    )
    with patch(START), patch(START_CELLS) as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/run-evaluations/",
            {"eval_template_ids": [str(waiting.id)]},
            format="json",
        )
    assert response.status_code == 400, response.data
    start.assert_not_called()
    kept = Cell.objects.get(pk=earlier.pk)
    assert (kept.value, kept.value_infos, kept.status) == (
        "Passed",
        '{"reason": "it asks politely"}',
        CellStatus.PASS.value,
    )
    waiting.refresh_from_db()
    assert waiting.status == StatusType.COMPLETED.value


def test_update_and_re_score_is_recorded(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    """Update and re-score in the evaluation drawer. Left to the evaluation
    sweeper, its scores would be in the cells only and hide every run."""
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )
    metric = experiment.user_eval_template_ids.get()

    def update(column):
        with patch(START) as whole, patch(START_CELLS, return_value="wf") as start:
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
                {
                    "config": {"mapping": {"text": column}},
                    "experiment_id": str(experiment.id),
                    "run": True,
                },
                format="json",
            )
        whole.assert_not_called()
        return response, start

    question = str(
        Column.objects.get(dataset_id=experiment.snapshot_dataset_id, name="input").id
    )
    response, start = update(question)
    assert response.status_code == 200, response.data
    (context,) = start.call_args.kwargs["native_runs"].values()
    first, again = _runs(experiment)
    assert context["run_id"] == str(again.id)
    (old,), (new,) = first.evaluator_versions, again.evaluator_versions
    assert old["binding_config"] != new["binding_config"]
    metric.refresh_from_db()
    # Its run is staged, so the evaluation sweeper must not take it as well.
    assert metric.status == StatusType.RUNNING.value
    # Every organization shares the evaluator: an edit writes no version to it.
    assert not EvalTemplateVersion.all_objects.filter(
        eval_template=built_in_evaluator
    ).exists()

    # That run is going, and scores with the evaluation as it was saved.
    response, start = update("output")
    assert response.status_code == 400, response.data
    start.assert_not_called()
    metric.refresh_from_db()
    assert metric.config["mapping"] == {"text": question}

    _finish(experiment)
    detail = _detail(auth_client, experiment)
    assert detail["opens_in_full_results"] is True
    assert detail["runs_total"] == 2


def test_a_score_calculated_again_after_feedback_is_recorded(
    auth_client, organization, user, dataset, prompt_version, built_in_evaluator
):
    from model_hub.models.evals_metric import Feedback

    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )
    metric = experiment.user_eval_template_ids.get()
    score = Column.objects.get(
        dataset_id=experiment.snapshot_dataset_id,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id__endswith=f"-sourceid-{metric.id}",
    )
    row = Row.objects.get(dataset_id=experiment.snapshot_dataset_id)
    feedback = Feedback.objects.create(
        source="experiment",
        source_id=str(score.id),
        user_eval_metric=metric,
        row_id=str(row.id),
        value="Passed",
        organization=organization,
        user=user,
    )

    view = "model_hub.views.experiment_feedback_v2"
    with (
        patch(f"{view}.EmbeddingManager"),
        patch(f"{view}.EvaluationRunner") as runner,
        patch(START_CELLS, return_value="wf-feedback") as start,
    ):
        runner.return_value._get_required_fields_and_mappings.return_value = ([], {})
        response = auth_client.post(
            f"{CREATE}{experiment.id}/feedback/submit-feedback/",
            {
                "feedback_id": str(feedback.id),
                "user_eval_metric_id": str(metric.id),
                "action_type": "recalculate_row",
            },
            format="json",
        )

    assert response.status_code == 200, response.data
    assert response.data["result"]["workflow_id"] == "wf-feedback"
    assert len(start.call_args.kwargs["native_runs"]) == 1
    _finish(experiment)
    detail = _detail(auth_client, experiment)
    assert detail["opens_in_full_results"] is True
    assert detail["runs_total"] == 2


def test_adding_while_a_run_is_going_is_refused_before_anything_is_saved(
    auth_client, dataset, prompt_version, built_in_evaluator, saved_evaluator
):
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    with patch(START, return_value="wf-again"):
        auth_client.post(RERUN, {"experiment_ids": [str(experiment.id)]}, format="json")

    with patch(START_CELLS) as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            {
                "template_id": str(built_in_evaluator.id),
                "name": "Too early",
                "config": {"mapping": {"text": "output"}},
                "run": True,
            },
            format="json",
        )

    assert response.status_code == 400, response.data
    start.assert_not_called()
    assert not UserEvalMetric.objects.filter(name="Too early").exists()


# ── The worker, with only the provider call replaced ──────────────────────────


@contextmanager
def _provider(answer):
    """The model's answer to the sent messages, which a recorded run keeps."""

    @contextmanager
    def sent_messages():
        yield {"messages": [{"role": "user", "content": "Hello"}]}

    with (
        patch(PROVIDER, return_value=(answer, {"metadata": {}})),
        patch("model_hub.utils.model_endpoints.capture_llm_messages", sent_messages),
    ):
        yield


@pytest.fixture
def worker():
    """The activities end by dropping their thread's connection: here the test's."""
    names = [
        "tfc.temporal.experiments.activities.close_old_connections",
        "model_hub.views.experiment_runner.close_old_connections",
        "model_hub.views.eval_runner.close_old_connections",
    ]
    patches = [patch(name, create=True) for name in names]
    for each in patches:
        each.start()
    yield
    for each in patches:
        each.stop()


def _work(experiment, start):
    """Run the admitted prompt or scoring work as the worker's activities do."""
    from model_hub.views.experiment_runner import _process_native_prompt_row
    from tfc.temporal.experiments.activities import (
        _check_experiment_dataset_status_sync,
        _setup_native_prompt,
    )

    ids = str(experiment.id), str(experiment.snapshot_dataset_id)
    for context in start.call_args.kwargs["native_runs"].values():
        setup = _setup_native_prompt(*ids, context["config_id"], context)
        for row in setup["row_ids"]:
            _process_native_prompt_row(row, setup["column_id"], ids[1], ids[0], context)
        _check_experiment_dataset_status_sync(setup["experiment_dataset_id"], context)
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )


def _scores(auth_client, experiment, metric):
    """The scores the results page reads for each run, newest run first."""
    run_ids = [str(run.id) for run in reversed(_runs(experiment))]
    scores = []
    for run_id in run_ids:
        response = auth_client.get(
            f"/model-hub/datasets/{experiment.dataset_id}/results/",
            {"runs": run_id, "baseline": "none"},
        )
        assert response.status_code == 200, response.data
        (row,) = response.data["result"]["rows"]
        score = row["results"][run_id]["scores"].get(str(metric.id))
        scores.append(score and (score["status"], score["value"]))
    return scores


def test_the_worker_scores_with_a_built_in_evaluator(
    auth_client, dataset, prompt_version, built_in_evaluator, worker
):
    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, built_in_evaluator), format="json"
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    metric = experiment.user_eval_template_ids.get()

    with _provider('{"a": 1}'):
        _work(experiment, start)

    (run,) = _runs(experiment)
    assert run.status == "completed"
    assert _scores(auth_client, experiment, metric) == [("assessed", 1)]
    # The original view reads the cell, and says the same.
    cell = Cell.objects.get(
        column__source=SourceChoices.EXPERIMENT_EVALUATION.value,
        column__source_id__endswith=f"-sourceid-{metric.id}",
    )
    assert (cell.status, cell.value) == (CellStatus.PASS.value, "Passed")


def test_the_worker_scores_an_evaluation_added_later(
    auth_client, dataset, prompt_version, built_in_evaluator, saved_evaluator, worker
):
    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, saved_evaluator), format="json"
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    with _provider("not json"):
        _work(experiment, start)

    metric, start = _add_evaluation(auth_client, experiment, built_in_evaluator)
    with patch(PROVIDER, side_effect=AssertionError("the prompt ran again")):
        _work(experiment, start)

    assert _scores(auth_client, experiment, metric) == [("assessed", 0), None]


def test_an_evaluation_group_is_scored_in_a_recorded_run(
    auth_client,
    organization,
    workspace,
    dataset,
    prompt_version,
    built_in_evaluator,
    saved_evaluator,
    worker,
):
    from model_hub.models.eval_groups import EvalGroup

    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, saved_evaluator), format="json"
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    group = EvalGroup.objects.create(
        name="Group", organization=organization, workspace=workspace
    )
    group.eval_templates.add(built_in_evaluator)

    def apply(reads="output"):
        with patch(START) as whole, patch(START_CELLS, return_value="wf") as start:
            response = auth_client.post(
                "/model-hub/eval-groups/apply-eval-group/",
                {
                    "eval_group_id": str(group.id),
                    "page_id": "EXPERIMENT",
                    "filters": {"experiment_id": str(experiment.id)},
                    "mapping": {"text": reads},
                },
                format="json",
            )
        whole.assert_not_called()
        return response, start

    # While the first run goes, nothing of the group is saved.
    refused, scoring = apply()
    assert refused.status_code == 400, refused.data
    scoring.assert_not_called()
    assert not UserEvalMetric.objects.filter(eval_group=group).exists()

    with _provider('{"a": 1}'):
        _work(experiment, start)

    # Refused by the scoring itself, nothing of it stays behind either.
    scope = "model_hub.services.native_run_binding.verified_prompt_evidence"
    with patch(scope, return_value=None):
        refused, scoring = apply("prompt_chain")
    assert refused.status_code == 400, refused.data
    scoring.assert_not_called()
    assert not UserEvalMetric.objects.filter(eval_group=group).exists()
    assert experiment.user_eval_template_ids.count() == 1

    response, scoring = apply()
    assert response.status_code == 200, response.data
    assert response.data["result"] is None
    metric = UserEvalMetric.objects.get(eval_group=group)
    # Its run is staged: the evaluation sweeper must not take it as well.
    assert metric.status == StatusType.RUNNING.value
    _work(experiment, scoring)

    assert _scores(auth_client, experiment, metric) == [("assessed", 1), None]
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True


def test_a_stopped_run_is_scored_on_the_rows_it_has(
    auth_client, dataset, prompt_version, built_in_evaluator, saved_evaluator, worker
):
    """Stop leaves rows that never ran. The others can still be scored."""
    from model_hub.services.native_run_recording import mark_native_run
    from model_hub.views.experiment_runner import _process_native_prompt_row
    from tfc.temporal.experiments.activities import _setup_native_prompt

    second = Row.objects.create(dataset=dataset, order=1)
    Cell.objects.create(
        dataset=dataset,
        column=Column.objects.get(dataset=dataset, name="input"),
        row=second,
        value="world",
    )
    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, saved_evaluator), format="json"
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    ids = str(experiment.id), str(experiment.snapshot_dataset_id)
    (context,) = start.call_args.kwargs["native_runs"].values()
    with _provider('{"a": 1}'):
        setup = _setup_native_prompt(*ids, context["config_id"], context)
        ran, never_ran = setup["row_ids"]
        _process_native_prompt_row(ran, setup["column_id"], ids[1], ids[0], context)
    mark_native_run(
        dataset=experiment.dataset, run_id=context["run_id"], status="cancelled"
    )
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.CANCELLED.value
    )

    metric, start = _add_evaluation(auth_client, experiment, built_in_evaluator)
    assert len(start.call_args.kwargs["native_runs"]) == 1
    with patch(PROVIDER, side_effect=AssertionError("the prompt ran again")):
        _work(experiment, start)
    _, scored = _runs(experiment)
    assert scored.metadata["native_identity"]["snapshot_row_ids"] == [ran]
    assert scored.status == "completed"
    (item,) = ExperimentRunItem.objects.filter(run=scored)
    (score,) = item.score_refs
    assert (score["metric_id"], score["value"]) == (str(metric.id), 1)
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True

    # Named by their score cells, as a whole column is after feedback.
    column = Column.objects.get(
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id__endswith=f"-sourceid-{metric.id}",
    )

    def again(*rows):
        with patch(START_CELLS, return_value="wf-again") as start:
            response = auth_client.post(
                f"{CREATE}{experiment.id}/rerun-cells/",
                {"cells": [{"column_id": str(column.id), "row_id": r} for r in rows]},
                format="json",
            )
        return response, start

    response, start = again(never_ran)
    assert response.status_code == 400, response.data
    assert "has an output to score" in str(response.data)
    start.assert_not_called()
    response, start = again(ran, never_ran)
    assert response.status_code == 200, response.data
    newest = _runs(experiment)[-1]
    assert newest.metadata["native_identity"]["snapshot_row_ids"] == [ran]


def test_a_definition_changed_during_a_run_stops_it(
    auth_client, dataset, prompt_version, built_in_evaluator, worker
):
    """The run names the definition it scores with, so it never uses another."""
    from model_hub.services.experiment_run_writes import RunWriteError

    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, built_in_evaluator), format="json"
        )
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    EvalTemplate.no_workspace_objects.filter(pk=built_in_evaluator.pk).update(
        criteria="Another definition"
    )

    with pytest.raises(RunWriteError, match="changed after admission"):
        _work(experiment, start)

    # A finished run stays readable after such an update.
    _finish(experiment)
    detail = _detail(auth_client, experiment)
    assert detail["runs_total"] == 1


# ── Agent graphs ──────────────────────────────────────────────────────────────


@pytest.fixture
def agent_version(organization, workspace, user):
    """A one-step agent that needs no model: it upper-cases the input column."""
    from agent_playground.models import Graph, GraphVersion, Node, NodeTemplate, Port

    module = import_module(
        "agent_playground.services.engine.runners.deterministic_text"
    )
    template = NodeTemplate.no_workspace_objects.filter(
        name="deterministic_text"
    ).first() or NodeTemplate.no_workspace_objects.create(
        name="deterministic_text", **deepcopy(module.TEMPLATE_DEFAULTS)
    )
    graph = Graph.no_workspace_objects.create(
        organization=organization, workspace=workspace, created_by=user, name="Agent"
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph, version_number=1, status="active"
    )
    node = Node.no_workspace_objects.create(
        graph_version=version,
        node_template=template,
        type="atomic",
        name="Upper",
        config={"input_key": "input", "prefix": "", "transform": "upper"},
    )
    for direction, name in (("input", "input"), ("output", "response")):
        Port.no_workspace_objects.create(
            node=node,
            key="custom",
            display_name=name,
            direction=direction,
            data_schema={"type": "string"},
        )
    return version


@override_settings(DSX_CONSOLE_AGENT_EXPERIMENTS_ENABLED=True)
def test_an_evaluation_added_to_an_agent_experiment_is_recorded(
    auth_client, dataset, agent_version, built_in_evaluator, saved_evaluator, worker
):
    from model_hub.views.experiment_runner import (
        _prepare_native_graph_row,
        _run_native_graph_row,
    )
    from tfc.temporal.experiments.activities import (
        _check_experiment_dataset_status_sync,
        _setup_native_graph,
    )

    payload = {
        "name": "Agent experiment",
        "dataset_id": str(dataset.id),
        "experiment_type": "llm",
        "prompt_config": [
            {
                "agent_id": str(agent_version.graph_id),
                "agent_version": str(agent_version.id),
            }
        ],
        "user_eval_metrics": [
            {
                "template_id": str(saved_evaluator.id),
                "name": "First",
                "config": {"mapping": {"text": "output"}},
            }
        ],
    }
    with patch(START, return_value="wf") as start:
        response = auth_client.post(CREATE, payload, format="json")
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    ids = str(experiment.id), str(experiment.snapshot_dataset_id)
    (context,) = start.call_args.kwargs["native_runs"].values()
    setup = _setup_native_graph(*ids, context["config_id"], context)
    for row in setup["row_ids"]:
        ready = _prepare_native_graph_row(*ids, context["config_id"], row, context)
        done = _run_native_graph_row(
            *ids,
            row,
            context,
            graph_execution_id=ready["graph_execution_id"],
            graph_version_id=setup["graph_version_id"],
            input_payload=ready["input_payload"],
        )
        assert done["status"] == "SUCCESS", done
    _check_experiment_dataset_status_sync(setup["experiment_dataset_id"], context)
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )

    metric, start = _add_evaluation(auth_client, experiment, built_in_evaluator)
    (scoring,) = start.call_args.kwargs["native_runs"].values()
    assert scoring["task_kind"] == "graph"
    _work(experiment, start)

    producer, scored = _runs(experiment)
    assert scored.metadata["native_identity"]["selected_parent_run_id"] == str(
        producer.id
    )
    assert _scores(auth_client, experiment, metric) == [("assessed", 0), None]
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True


# ── HTTP endpoints ────────────────────────────────────────────────────────────


def test_an_endpoints_answers_are_recorded_with_a_built_in_evaluator(
    auth_client, dataset, built_in_evaluator, labels_evaluator, worker
):
    from types import SimpleNamespace

    from model_hub.services import http_experiment_source as http
    from model_hub.services.http_evaluation_fence import http_evaluation_write
    from model_hub.services.http_run_recording import record_http_evaluation
    from model_hub.views.eval_runner import EvaluationRunner
    from model_hub.views.experiment_runner import ExperimentRunner

    question = Column.objects.get(dataset=dataset, name="input")
    payload = {
        "name": "Endpoint experiment",
        "dataset_id": str(dataset.id),
        "experiment_type": "llm",
        "prompt_config": [
            {
                "target_type": "http",
                "http": {
                    "url": "https://example.com/reply",
                    "method": "POST",
                    "headers": [],
                    "body_template": '{"message": "{{text}}"}',
                    "output_path": "$.reply",
                    "streaming": False,
                    "audio": "text",
                },
                "variable_mapping": {"text": str(question.id)},
            }
        ],
        "user_eval_metrics": [
            {
                "template_id": str(built_in_evaluator.id),
                "name": "Is JSON",
                "config": {"mapping": {"text": "output"}},
            }
        ],
    }
    with patch(START, return_value="wf"):
        response = auth_client.post(CREATE, payload, format="json")
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    metric = experiment.user_eval_template_ids.get()
    (run,) = _runs(experiment)
    assert run.task_kind == "external"
    assert run.evaluator_versions[0]["definition_source"] == "template"

    source = experiment.experiment_datasets.get()
    admission = run.metadata["native_identity"]["execution_id"]
    ids = str(experiment.id), str(source.id)
    runner = ExperimentRunner(experiment.id)
    runner.load_experiment()
    http.prepare_http_experiment(runner, admission)
    plan = http.setup_http_source(*ids, admission)
    answer = SimpleNamespace(
        status_code=200,
        headers={"Content-Type": "application/json"},
        text='{"reply": "plain text"}',
        json=lambda: {"reply": "plain text"},
    )
    (row_id,) = plan["row_ids"]
    with patch("tfc.utils.outbound_destination.request", return_value=answer):
        done = http.run_http_snapshot_row(*ids, row_id, admission)
    assert done["status"] == "COMPLETED", done

    context = {
        "experiment_id": ids[0],
        "source_id": ids[1],
        "admission_id": admission,
        "dataset_id": str(experiment.snapshot_dataset_id),
        "column_id": plan["column_id"],
    }
    scorer = EvaluationRunner(
        user_eval_metric_id=metric.id,
        experiment_dataset=source,
        source="experiment",
        source_id=str(metric.template_id),
        source_configs={"experiment_id": ids[0], "http_context": context},
        column=Column.objects.get(id=plan["column_id"]),
    )
    scorer.load_user_eval_metric()
    with http_evaluation_write(context):
        record_http_evaluation(
            scorer,
            Row.objects.get(id=row_id),
            {"reason": "not JSON", "failure": True},
            "Failed",
            CellStatus.PASS.value,
        )
    http.finish_http_source(*ids, admission)

    assert _scores(auth_client, experiment, metric) == [("assessed", 0)]
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True

    # Labels have no place in a recorded run, and stored answers are scored in one.
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.COMPLETED.value
    )
    with patch(START_CELLS) as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            {
                "template_id": str(labels_evaluator.id),
                "name": "Tone",
                "config": {"mapping": {"text": "output"}},
                "run": True,
            },
            format="json",
        )
    assert response.status_code == 400, response.data
    assert "calls an HTTP endpoint" in str(response.data)
    start.assert_not_called()
    assert not UserEvalMetric.objects.filter(name="Tone").exists()


# ── What only the cells can hold ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "output, template_scores, binding_scores, pinned_scores, in_cells",
    [
        # Tone: labels without scores.
        ("choices", None, None, None, True),
        ("reason", None, None, None, True),
        ("choices", {"joy": 1.0}, None, None, False),
        ("choices", None, {"joy": 1.0}, None, False),
        ("choices", None, None, {"joy": 1.0}, False),
        # A code evaluator is called deterministic too, and answers with a number.
        ("score", None, None, None, False),
        ("Pass/Fail", None, None, None, False),
    ],
)
def test_only_answers_without_a_score_stay_in_the_cells(
    output, template_scores, binding_scores, pinned_scores, in_cells
):
    from model_hub.services.recorded_evaluators import keeps_results_in_cells

    template = EvalTemplate(
        config={"output": output},
        output_type_normalized="deterministic",
        choice_scores=template_scores,
    )
    metric = UserEvalMetric(
        template=template,
        config={"run_config": {"choice_scores": binding_scores}},
        pinned_version=(
            EvalTemplateVersion(
                eval_template=template,
                version_number=1,
                config_snapshot={"output": output},
                choice_scores=pinned_scores,
            )
            if pinned_scores
            else None
        ),
    )

    assert keeps_results_in_cells(metric) is in_cells


def test_an_evaluation_that_answers_with_labels_opens_the_original_view(
    auth_client, dataset, prompt_version, saved_evaluator, labels_evaluator
):
    """Tone picks labels and has no score for them. A recorded run would show
    every row as not scored, although each call is charged."""
    alone = _create(auth_client, _payload(dataset, prompt_version, labels_evaluator))
    assert _runs(alone) == []
    assert _detail(auth_client, alone)["opens_in_full_results"] is False

    recorded = _create(auth_client, _payload(dataset, prompt_version, saved_evaluator))
    assert _detail(auth_client, recorded)["opens_in_full_results"] is True
    metric, start = _add_evaluation(auth_client, recorded, labels_evaluator)
    assert start.call_args.kwargs["eval_template_ids"] == [str(metric.id)]
    assert not start.call_args.kwargs.get("native_runs")
    assert _detail(auth_client, recorded)["opens_in_full_results"] is False

    # Scored again there, the earlier labels make room for the new ones at once.
    score = Column.objects.get(
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id__endswith=f"-sourceid-{metric.id}",
    )
    Cell.objects.create(
        dataset_id=recorded.snapshot_dataset_id,
        column=score,
        row=Row.objects.get(dataset_id=recorded.snapshot_dataset_id),
        value='["joy"]',
        status=CellStatus.PASS.value,
    )
    ExperimentsTable.objects.filter(pk=recorded.pk).update(
        status=StatusType.COMPLETED.value
    )
    with patch(START), patch(START_CELLS, return_value="wf") as start:
        response = auth_client.post(
            f"/model-hub/experiments/{recorded.id}/run-evaluations/",
            {"eval_template_ids": [str(metric.id)]},
            format="json",
        )
    assert response.status_code == 200, response.data
    start.assert_called_once()
    assert Cell.objects.get(column=score).status == CellStatus.RUNNING.value


def test_run_evaluations_leaves_nothing_for_the_sweeper(
    auth_client,
    organization,
    workspace,
    user,
    dataset,
    prompt_version,
    saved_evaluator,
    labels_evaluator,
):
    """The started workflow scores a new evaluation: a waiting one would be
    scored, and paid for, by the evaluation sweeper as well."""
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    waiting = UserEvalMetric.objects.create(
        name="Tone",
        template=labels_evaluator,
        dataset=experiment.snapshot_dataset,
        source_id=str(experiment.id),
        organization=organization,
        workspace=workspace,
        user=user,
        config={"mapping": {"text": "output"}},
    )

    with patch(START), patch(START_CELLS, return_value="wf") as start:
        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/run-evaluations/",
            {"eval_template_ids": [str(waiting.id)]},
            format="json",
        )

    assert response.status_code == 200, response.data
    start.assert_called_once()
    waiting.refresh_from_db()
    assert waiting.status == StatusType.RUNNING.value


def test_the_worker_scores_a_composite_evaluation(
    auth_client, dataset, prompt_version, saved_evaluator, composite_evaluator, worker
):
    """A composite has no evaluator class: the single runner raises on it and
    leaves an error in every cell."""
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import CompositeRunOutcome
    from tfc.temporal.experiments.activities import (
        _process_batch_template_eval_sync,
        _run_base_evaluation_sync,
    )

    CompositeEvalChild.objects.create(
        parent=composite_evaluator, child=saved_evaluator, order=0
    )
    expected = Column.objects.get(dataset=dataset, name="input")
    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE,
            _payload(
                dataset, prompt_version, saved_evaluator, column_id=str(expected.id)
            ),
            format="json",
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    with _provider("the answer"):
        _work(experiment, start)
    metric, start = _add_evaluation(auth_client, experiment, composite_evaluator)
    assert start.call_args.kwargs["eval_template_ids"] == [str(metric.id)]

    variant = experiment.experiment_datasets.get()
    output = variant.columns.get(source=SourceChoices.EXPERIMENT.value)
    row = Row.objects.get(dataset_id=experiment.snapshot_dataset_id)
    outcome = CompositeRunOutcome(
        child_results=[],
        aggregate_score=0.75,
        aggregate_pass=True,
        summary="three of four",
        error_localizer_results=None,
    )
    children = "model_hub.tasks.composite_runner.execute_composite_children_sync"
    with patch(children, return_value=outcome) as score:
        done = _process_batch_template_eval_sync(
            [str(row.id)],
            str(output.id),
            str(experiment.snapshot_dataset_id),
            str(experiment.id),
            str(metric.id),
            rows_per_batch=10,
        )
        assert done["status"] == "COMPLETED", done
        # Its children read the variant's answer.
        assert score.call_args.kwargs["mapping"] == {"text": "the answer"}

        done = _run_base_evaluation_sync(
            str(experiment.id), str(metric.id), [str(row.id)]
        )
        assert done["status"] == "COMPLETED", done
        # ... and, for the expected answers, the expected one.
        assert score.call_args.kwargs["mapping"] == {"text": "hello"}
    assert score.call_count == 2

    for source_id in (
        f"{variant.id}-{output.id}-sourceid-{metric.id}",
        str(metric.id),
    ):
        cell = Cell.objects.get(column__source_id=source_id)
        assert (cell.status, cell.value) == (CellStatus.PASS.value, "0.7500")
    metric.refresh_from_db()
    assert metric.status == StatusType.COMPLETED.value


def test_stop_ends_a_composite_evaluation_at_the_next_row(
    auth_client, dataset, prompt_version, saved_evaluator, composite_evaluator, worker
):
    """Every row left would still be scored, and paid for, and the next batch
    would set the stopped evaluation running again."""
    from model_hub.models.evals_metric import CompositeEvalChild
    from model_hub.utils.composite_execution import CompositeRunOutcome
    from tfc.temporal.experiments.activities import _process_batch_template_eval_sync

    CompositeEvalChild.objects.create(
        parent=composite_evaluator, child=saved_evaluator, order=0
    )
    column = Column.objects.get(dataset=dataset, name="input")
    for order in range(1, 12):
        row = Row.objects.create(dataset=dataset, order=order)
        Cell.objects.create(dataset=dataset, column=column, row=row, value="hello")
    with patch(START, return_value="wf") as start:
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, saved_evaluator), format="json"
        )
    assert response.status_code == 200, response.data
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    with _provider("the answer"):
        _work(experiment, start)
    metric, _ = _add_evaluation(auth_client, experiment, composite_evaluator)

    def stopped_while_scoring(**_):
        stopped = auth_client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{metric.id}/",
            {"experiment_id": str(experiment.id)},
            format="json",
        )
        assert stopped.status_code == 200, stopped.data
        return CompositeRunOutcome(
            child_results=[],
            aggregate_score=0.75,
            aggregate_pass=True,
            summary="three of four",
            error_localizer_results=None,
        )

    variant = experiment.experiment_datasets.get()
    output = variant.columns.get(source=SourceChoices.EXPERIMENT.value)
    rows = Row.objects.filter(dataset_id=experiment.snapshot_dataset_id)
    with patch(
        "model_hub.tasks.composite_runner.execute_composite_children_sync",
        side_effect=stopped_while_scoring,
    ) as score:
        done = _process_batch_template_eval_sync(
            [str(row.id) for row in rows.order_by("order")],
            str(output.id),
            str(experiment.snapshot_dataset_id),
            str(experiment.id),
            str(metric.id),
            rows_per_batch=10,
        )

    assert score.call_count == 1
    assert done["status"] == "CANCELLED", done
    metric.refresh_from_db()
    assert metric.status == StatusType.ERROR.value
    cells = Cell.objects.filter(column__source_id__endswith=f"-sourceid-{metric.id}")
    assert set(cells.values_list("status", flat=True)) == {CellStatus.ERROR.value}


def test_a_composite_that_cannot_be_loaded_does_not_keep_its_experiment_running(
    auth_client, dataset, prompt_version, saved_evaluator, composite_evaluator, worker
):
    """It fails before its first row (here it has no children any more), and its
    waiting cells would keep every Rerun and Add and score refused."""
    from tfc.temporal.experiments.activities import (
        _check_experiment_status_sync,
        _process_batch_template_eval_sync,
    )

    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    metric, _ = _add_evaluation(auth_client, experiment, composite_evaluator)
    score = Column.objects.get(
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id__endswith=f"-sourceid-{metric.id}",
    )
    row = Row.objects.get(dataset_id=experiment.snapshot_dataset_id)
    waiting = Cell.objects.create(
        dataset_id=experiment.snapshot_dataset_id,
        column=score,
        row=row,
        value="",
        status=CellStatus.RUNNING.value,
    )
    variant = experiment.experiment_datasets.get()
    output = variant.columns.get(source=SourceChoices.EXPERIMENT.value)
    # The output of the run that _create ended.
    Cell.objects.filter(column=output).update(status=CellStatus.PASS.value)

    done = _process_batch_template_eval_sync(
        [str(row.id)],
        str(output.id),
        str(experiment.snapshot_dataset_id),
        str(experiment.id),
        str(metric.id),
        rows_per_batch=10,
    )

    assert done["status"] == "FAILED", done
    waiting.refresh_from_db()
    assert waiting.status == CellStatus.ERROR.value
    metric.refresh_from_db()
    assert metric.status == StatusType.ERROR.value
    assert _check_experiment_status_sync(str(experiment.id))["is_complete"]


def test_results_are_not_carried_over_from_older_runs(
    auth_client, dataset, prompt_version, saved_evaluator, composite_evaluator
):
    """The newest results of the source are in its cells: a new experiment must
    not show its older recorded ones as its results."""
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator)
    )
    _add_evaluation(auth_client, experiment, composite_evaluator)

    response = auth_client.post(
        f"{CREATE}carry-over-preview/",
        {
            **_payload(dataset, prompt_version, saved_evaluator),
            "carry_over_from_experiment_id": str(experiment.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.data
    assert "newest results of that experiment" in str(response.data)


def test_a_composite_evaluation_opens_the_original_view_until_it_is_gone(
    auth_client,
    dataset,
    prompt_version,
    built_in_evaluator,
    composite_evaluator,
    worker,
):
    """No recorded run holds a composite score, so nothing here may keep showing
    the older runs: not after the evaluation, nor after a rerun beside it."""
    experiment = _create(
        auth_client, _payload(dataset, prompt_version, built_in_evaluator)
    )
    assert _detail(auth_client, experiment)["opens_in_full_results"] is True

    composite, start = _add_evaluation(auth_client, experiment, composite_evaluator)
    assert start.call_args.kwargs["eval_template_ids"] == [str(composite.id)]
    assert not start.call_args.kwargs.get("native_runs")
    _finish(experiment)

    def answers():
        return (
            _detail(auth_client, experiment)["opens_in_full_results"],
            _listed(auth_client, experiment)["opens_in_full_results"],
        )

    assert answers() == (False, False)

    with patch(START, return_value="wf-again") as start:
        auth_client.post(RERUN, {"experiment_ids": [str(experiment.id)]}, format="json")
    assert not start.call_args.kwargs.get("native_runs")
    _finish(experiment)
    assert answers() == (False, False)

    # Without it a part is still kept beside the newest results, in the cells ...
    UserEvalMetric.objects.filter(pk=composite.pk).update(deleted=True)
    variant = experiment.experiment_datasets.get()
    with patch(START_CELLS, return_value="wf-cells") as start:
        response = auth_client.post(
            f"{CREATE}{experiment.id}/rerun-cells/",
            {"source_ids": [str(variant.id)]},
            format="json",
        )
    assert response.status_code == 200, response.data
    assert not start.call_args.kwargs.get("native_runs")
    _finish(experiment)
    assert answers() == (False, False)

    # ... and a whole rerun replaces them all with a recorded run: not while it
    # goes, and not when it is stopped on the way.
    from model_hub.services.native_run_recording import mark_native_run
    from tfc.temporal.experiments.activities import _check_experiment_status_sync

    def rerun_whole():
        with patch(START, return_value="wf-whole") as start:
            auth_client.post(
                RERUN, {"experiment_ids": [str(experiment.id)]}, format="json"
            )
        (context,) = start.call_args.kwargs["native_runs"].values()
        return context["run_id"]

    stopped = rerun_whole()
    assert answers() == (False, False)
    mark_native_run(dataset=experiment.dataset, run_id=stopped, status="cancelled")
    ExperimentsTable.objects.filter(pk=experiment.pk).update(
        status=StatusType.CANCELLED.value
    )
    _check_experiment_status_sync(str(experiment.id))
    assert answers() == (False, False)

    rerun_whole()
    _finish(experiment)
    # The workflow's last step.
    _check_experiment_status_sync(str(experiment.id))
    assert answers() == (True, True)


def test_repeat_trials_with_a_composite_evaluation_are_refused(
    auth_client, dataset, prompt_version, composite_evaluator
):
    payload = _payload(dataset, prompt_version, composite_evaluator, trials=3)

    with patch(START, return_value="wf-first") as start:
        response = auth_client.post(CREATE, payload, format="json")

    assert response.status_code == 400, response.data
    assert "Trials must be 1" in str(response.data)
    start.assert_not_called()
    assert not ExperimentsTable.objects.filter(name=payload["name"]).exists()


def test_the_sweeper_leaves_an_evaluation_to_its_recorded_run(
    auth_client, dataset, prompt_version, built_in_evaluator
):
    """New evaluations also wait for the evaluation sweeper. Taken between the
    save of a run and its start, one would be scored, and paid for, twice."""
    from model_hub.tasks.user_evaluation import process_experiment_evaluation

    with patch(START, return_value="wf"):
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, built_in_evaluator), format="json"
        )
    experiment = ExperimentsTable.objects.get(id=response.data["result"]["id"])
    metric = experiment.user_eval_template_ids.get()

    runner = "model_hub.tasks.user_evaluation.ExperimentRunner"
    with patch(f"{runner}.run_additional_evaluations") as score:
        process_experiment_evaluation(metric)
        score.assert_not_called()
        assert _detail(auth_client, experiment)["opens_in_full_results"] is True

        # With no run to score it, the sweeper does, and only the cells have it.
        _finish(experiment)
        process_experiment_evaluation(metric)
        score.assert_called_once()
    assert _detail(auth_client, experiment)["opens_in_full_results"] is False


@pytest.mark.parametrize("sampled", [False, True])
def test_more_rows_than_a_native_snapshot_holds_still_run(
    sampled, auth_client, dataset, prompt_version, saved_evaluator
):
    Row.objects.bulk_create(
        [Row(dataset=dataset, order=n) for n in range(1, 10_002)], batch_size=2000
    )
    settings = {"sample": {"size": 10_001, "seed": 7}} if sampled else {}

    experiment = _create(
        auth_client, _payload(dataset, prompt_version, saved_evaluator, **settings)
    )

    rows = Row.objects.filter(dataset_id=experiment.snapshot_dataset_id)
    assert rows.count() == (10_001 if sampled else 10_002)
    assert not NativeExperimentSnapshot.objects.filter(experiment=experiment).exists()

    detail = _detail(auth_client, experiment)
    assert detail["opens_in_full_results"] is False
    assert detail["runs"] == []

    with patch(START, return_value="wf-again") as start:
        response = auth_client.post(
            RERUN, {"experiment_ids": [str(experiment.id)]}, format="json"
        )
    assert response.status_code == 200, response.data
    start.assert_called_once()


def test_repeat_trials_over_too_many_rows_are_refused(
    auth_client, dataset, prompt_version, saved_evaluator
):
    Row.objects.bulk_create(
        [Row(dataset=dataset, order=n) for n in range(1, 10_002)], batch_size=2000
    )
    payload = _payload(dataset, prompt_version, saved_evaluator, trials=2)

    with patch(START, return_value="wf-first") as start:
        response = auth_client.post(CREATE, payload, format="json")

    assert response.status_code == 400, response.data
    assert "Trials must be 1" in str(response.data)
    start.assert_not_called()


# ── The start comes after the save ────────────────────────────────────────────


@pytest.fixture
def without_recorded_runs():
    """An experiment that no snapshot can hold, without its ten thousand rows."""
    with patch(
        "model_hub.services.experiment_run_scope.fits_native_snapshot",
        return_value=False,
    ):
        yield


def test_create_and_edit_start_only_after_the_save(
    auth_client, dataset, prompt_version, saved_evaluator, without_recorded_runs
):
    outside = len(connection.savepoint_ids)
    open_transactions = []

    def started(**_):
        open_transactions.append(len(connection.savepoint_ids) - outside)
        return "wf-first"

    with patch(START, side_effect=started):
        created = auth_client.post(
            CREATE, _payload(dataset, prompt_version, saved_evaluator), format="json"
        )
        assert created.status_code == 200, created.data
        assert created.data["result"]["workflow_id"] == "wf-first"
        experiment_id = created.data["result"]["id"]
        edited = auth_client.put(
            f"{CREATE}{experiment_id}/",
            {"prompt_config": [_prompt(prompt_version, model="gpt-4o-mini")]},
            format="json",
        )
        assert edited.status_code == 200, edited.data

    # The worker reads another connection: it sees only what is committed.
    assert open_transactions == [0, 0]


def test_a_start_that_fails_is_not_answered_as_started(
    auth_client, dataset, prompt_version, saved_evaluator, without_recorded_runs
):
    with patch(START, side_effect=RuntimeError("no worker")):
        response = auth_client.post(
            CREATE, _payload(dataset, prompt_version, saved_evaluator), format="json"
        )

    assert response.status_code == 200, response.data
    result = response.data["result"]
    assert result["workflow_id"] is None
    assert "did not start" in result["message"]
    # It is saved, and can be run again from the list.
    experiment = ExperimentsTable.objects.get(id=result["id"])
    assert experiment.status == StatusType.NOT_STARTED.value
