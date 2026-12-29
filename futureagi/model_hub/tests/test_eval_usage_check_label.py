"""Each usage check that runs before a dataset or experiment metric's cells is
made under the label its rows are logged under: the model the metric is
configured with, its stored run settings counted."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.views.eval_runner import EvaluationRunner

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

ORDINARY = {"run_config": {"model": "gpt-4o"}}


@pytest.fixture
def metric_for(organization, workspace):
    """A stored metric whose column names `model` and whose stored settings
    are `settings`, on a template that names no model of its own."""
    dataset = Dataset.objects.create(
        name="usage-check dataset", organization=organization, workspace=workspace
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="usage-check-judge",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "rule_prompt": "v1",
            "output": "Pass/Fail",
            "config": {},
        },
    )

    def _make(model, settings, template_type="single"):
        template.template_type = template_type
        template.save(update_fields=["template_type"])
        return UserEvalMetric.objects.create(
            name="usage-check metric",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=template,
            model=model,
            config={"mapping": {}, **settings},
            source_id="experiment-1",
        )

    return _make


@pytest.fixture
def checked():
    """The labels the usage check is called with. The check refuses, so each
    caller stops right after it."""
    seen = []

    def _check(_org_id, api_call_type, *_args, **_kwargs):
        seen.append(api_call_type)
        return SimpleNamespace(
            allowed=False,
            reason="usage check stop",
            error_code="USAGE_LIMIT",
            dimension="",
            current_usage=0,
            limit=0,
            upgrade_cta=None,
        )

    with (
        patch("ee.usage.services.metering.check_usage", side_effect=_check),
        patch("model_hub.tasks.user_evaluation._mark_cells_usage_limit_error"),
    ):
        yield seen


def _single(metric):
    from model_hub.tasks.user_evaluation import process_single_evaluation

    with (
        patch(
            "model_hub.tasks.user_evaluation.evaluation_tracker",
            Mock(is_running=Mock(return_value=False), instance_id="test"),
        ),
        patch(
            "model_hub.tasks.user_evaluation.get_mixpanel_properties", return_value={}
        ),
        patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
        pytest.raises(ValueError, match="usage check stop"),
    ):
        process_single_evaluation(metric)


def _experiment(metric):
    from model_hub.tasks.user_evaluation import process_experiment_evaluation

    with (
        patch(
            "model_hub.tasks.user_evaluation.evaluation_tracker",
            Mock(is_running=Mock(return_value=False), instance_id="test"),
        ),
        patch(
            "model_hub.tasks.user_evaluation.get_mixpanel_properties", return_value={}
        ),
        patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
        pytest.raises(ValueError, match="usage check stop"),
    ):
        process_experiment_evaluation(metric)


def _rerun(metric):
    from model_hub.views.develop_dataset import run_evaluation_task

    with (
        patch(
            "model_hub.views.develop_dataset.get_mixpanel_properties", return_value={}
        ),
        patch("model_hub.views.develop_dataset.track_mixpanel_event"),
    ):
        run_evaluation_task._original_func(
            {"metric_ids": [str(metric.id)], "row_ids": []}
        )


def _run_prompt(run):
    """run_prompt records the refusal and raises it again. Its clean-up closes
    every database connection, which inside a test's transaction would fail
    the reads after it, so that one step is left out."""
    with (
        patch("django.db.connections.all", return_value=[]),
        pytest.raises(ValueError, match="usage check stop"),
    ):
        run.run_prompt(row_ids=[])


def _runner(metric):
    _run_prompt(EvaluationRunner(user_eval_metric_id=metric.id))


SITES = [
    pytest.param(_single, id="dataset-metric"),
    pytest.param(_experiment, id="experiment-metric"),
    pytest.param(_rerun, id="dataset-rerun"),
    pytest.param(_runner, id="runner"),
]


@pytest.mark.parametrize("run", SITES)
def test_a_metric_is_checked_by_the_model_it_is_configured_with(
    run, metric_for, checked
):
    run(metric_for("jev-latest", ORDINARY))
    assert checked == ["turing_large_evaluator"]


@pytest.mark.parametrize("run", SITES)
@pytest.mark.parametrize(
    "model,settings,expected",
    [
        pytest.param("jev-latest", {}, "jev_evaluator", id="jev-column"),
        pytest.param(
            "jev-latest",
            {"run_config": {"model": "jev-1.13.0"}},
            "jev_evaluator",
            id="jev-column-jev-setting",
        ),
        # Not ruled on, and unchanged: an ordinary column with a Jev run
        # setting is checked by its column, as before.
        pytest.param(
            "turing_large",
            {"run_config": {"model": "jev-latest"}},
            "turing_large_evaluator",
            id="ordinary-column-jev-setting",
        ),
        pytest.param("turing_small", {}, "turing_small_evaluator", id="ordinary"),
    ],
)
def test_a_metric_keeps_its_check_label_when_its_settings_agree(
    run, model, settings, expected, metric_for, checked
):
    run(metric_for(model, settings))
    assert checked == [expected]


def _row_label(run):
    """The label the runner's row-writing call logs a cell under."""
    with (
        patch(
            "model_hub.views.eval_runner.read_evaluation_workspace", return_value=None
        ),
        patch.object(EvaluationRunner, "_get_input_token_count", return_value=1),
        patch.object(EvaluationRunner, "_prepare_mapping_data", return_value=([], {})),
        patch.object(EvaluationRunner, "map_fields", return_value={}),
        patch(
            "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request",
            return_value=SimpleNamespace(status="processing"),
        ) as logged,
    ):
        run._handle_api_call(SimpleNamespace(id="row-1"), {}, {})
    return logged.call_args.args[1]


@pytest.mark.parametrize(
    "model,settings",
    [
        pytest.param("jev-latest", ORDINARY, id="jev-column-ordinary-setting"),
        pytest.param("jev-latest", {}, id="jev-column"),
    ],
)
def test_the_check_and_the_row_use_one_label(model, settings, metric_for, checked):
    run = EvaluationRunner(user_eval_metric_id=metric_for(model, settings).id)
    _run_prompt(run)
    assert checked == [_row_label(run)]


@pytest.mark.parametrize(
    "model,settings,expected",
    [
        pytest.param(
            "jev-latest", ORDINARY, "jev_evaluator", id="jev-column-ordinary-setting"
        ),
        pytest.param("turing_small", {}, "turing_small_evaluator", id="ordinary"),
    ],
)
def test_a_composite_experiment_metric_is_checked_by_its_column(
    model, settings, expected, metric_for, checked
):
    """A composite's children choose their own models, so the experiment's
    check takes the label its column gives, as the parent's row does."""
    _experiment(metric_for(model, settings, template_type="composite"))
    assert checked == [expected]
