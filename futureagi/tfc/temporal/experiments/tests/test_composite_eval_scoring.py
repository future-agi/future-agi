"""An experiment scores a composite evaluation, with the binding's own weights.

The run's activities build the runner for each evaluation. A composite template
has no evaluator class of its own: its children are scored and aggregated by
CompositeEvaluationRunner, on the weights the experiment's evaluation holds.
"""

from unittest.mock import patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from tfc.temporal.experiments.activities import (
    _process_batch_template_eval_sync,
    _run_base_evaluation_sync,
)

# Child scores, and what they aggregate to at the template's weights (1 and 3)
# and at the swapped weights a person sets on the experiment's evaluation.
SCORES = {"weights-child-a": 0.2, "weights-child-b": 0.8}
TEMPLATE_SCORE = 0.65
SWAPPED_SCORE = 0.35


def _score_child(_config, _mapping, template, *_args, **_kwargs):
    return {
        "output": SCORES[template.name],
        "reason": f"{template.name} reason",
        "output_type": "score",
        "model": "turing_large",
        "metadata": {},
        "log_id": None,
    }


@pytest.fixture(autouse=True)
def run_boundaries():
    """Child judges answer from SCORES; the test's transaction stays open."""
    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func", side_effect=_score_child
        ) as judge,
        patch(
            "tfc.utils.distributed_state.evaluation_tracker.should_cancel",
            return_value=False,
        ),
        patch("tfc.temporal.experiments.activities.close_old_connections"),
        patch("model_hub.views.eval_runner.close_old_connections"),
        patch("django.db.backends.base.base.BaseDatabaseWrapper.close"),
    ):
        yield judge


@pytest.fixture
def composite(db, organization, workspace):
    def template(name, **fields):
        return EvalTemplate.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            **fields,
        )

    parent = template(
        "weights-composite",
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    for order, (name, weight) in enumerate(zip(SCORES, (1.0, 3.0), strict=True)):
        child = template(
            name,
            config={"output": "score", "eval_type_id": "DeterministicEvaluator"},
            output_type_normalized="percentage",
            pass_threshold=0.5,
        )
        CompositeEvalChild.objects.create(
            parent=parent, child=child, order=order, weight=weight
        )
    return parent


@pytest.fixture
def swapped(composite):
    first, second = CompositeEvalChild.objects.filter(parent=composite).order_by(
        "order"
    )
    return {str(first.child_id): 3.0, str(second.child_id): 1.0}


def _metric(experiment, composite, *, weights=None, config=None):
    snapshot = experiment.snapshot_dataset
    metric = UserEvalMetric.objects.create(
        name="Weighted",
        organization=snapshot.organization,
        workspace=snapshot.workspace,
        template=composite,
        dataset=snapshot,
        source_id=str(experiment.id),
        user=experiment.user,
        status=StatusType.EXPERIMENT_EVALUATION.value,
        config={"mapping": {"output": "output"}, **(config or {})},
        composite_weight_overrides=weights,
    )
    experiment.user_eval_template_ids.add(metric)
    return metric


def _output_column(prompt_config):
    edt = prompt_config.experiment_dataset
    snapshot = edt.experiment.snapshot_dataset
    column = Column.objects.create(
        name="Answer",
        dataset=snapshot,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
        source_id=str(edt.id),
    )
    edt.columns.add(column)
    rows = list(Row.objects.filter(dataset=snapshot, deleted=False).order_by("order"))
    for row in rows:
        Cell.objects.create(
            dataset=snapshot,
            column=column,
            row=row,
            value="answer",
            status=CellStatus.PASS.value,
        )
    return column, rows


def _scores(source, source_id):
    cells = Cell.objects.filter(
        column__source=source.value, column__source_id=source_id, deleted=False
    )
    return [(cell.status, cell.value) for cell in cells]


def _variant_scores(prompt_config, output, metric):
    return _scores(
        SourceChoices.EXPERIMENT_EVALUATION,
        f"{prompt_config.experiment_dataset_id}-{output.id}-sourceid-{metric.id}",
    )


def _assert_scored(cells, count, expected):
    assert len(cells) == count
    for status, value in cells:
        assert status == CellStatus.PASS.value, value
        assert float(value) == pytest.approx(expected, abs=1e-6)


@pytest.mark.django_db
@pytest.mark.parametrize("rows_per_batch", [None, 1])
@pytest.mark.parametrize("with_weights", [False, True])
def test_variant_batch_scores_a_composite_on_its_weights(
    run_boundaries,
    experiment_prompt_config,
    composite,
    swapped,
    with_weights,
    rows_per_batch,
):
    experiment = experiment_prompt_config.experiment_dataset.experiment
    metric = _metric(experiment, composite, weights=swapped if with_weights else None)
    output, rows = _output_column(experiment_prompt_config)

    result = _process_batch_template_eval_sync(
        [str(row.id) for row in rows],
        str(output.id),
        str(experiment.snapshot_dataset_id),
        str(experiment.id),
        str(metric.id),
        rows_per_batch=rows_per_batch,
    )

    assert result["status"] == "COMPLETED", result
    _assert_scored(
        _variant_scores(experiment_prompt_config, output, metric),
        len(rows),
        SWAPPED_SCORE if with_weights else TEMPLATE_SCORE,
    )
    # The children read the variant's answer, not an empty input.
    assert [call.args[1] for call in run_boundaries.call_args_list] == [
        {"output": "answer"}
    ] * (2 * len(rows))


@pytest.mark.django_db
def test_weights_an_older_wizard_left_in_config_are_scored_with(
    experiment_prompt_config, composite, swapped
):
    experiment = experiment_prompt_config.experiment_dataset.experiment
    metric = _metric(
        experiment, composite, config={"composite_weight_overrides": swapped}
    )
    output, rows = _output_column(experiment_prompt_config)

    _process_batch_template_eval_sync(
        [str(row.id) for row in rows],
        str(output.id),
        str(experiment.snapshot_dataset_id),
        str(experiment.id),
        str(metric.id),
    )

    _assert_scored(
        _variant_scores(experiment_prompt_config, output, metric),
        len(rows),
        SWAPPED_SCORE,
    )


@pytest.mark.django_db
def test_base_column_scores_a_composite_on_its_weights(
    run_boundaries, experiment, composite, swapped
):
    metric = _metric(experiment, composite, weights=swapped)
    base = Column.objects.filter(dataset=experiment.snapshot_dataset).first()
    experiment.column = base
    experiment.save(update_fields=["column"])
    rows = list(Row.objects.filter(dataset=experiment.snapshot_dataset, deleted=False))

    result = _run_base_evaluation_sync(str(experiment.id), str(metric.id))

    assert result["status"] == "COMPLETED", result
    _assert_scored(
        _scores(SourceChoices.EVALUATION, str(metric.id)), len(rows), SWAPPED_SCORE
    )
    answers = set(
        Cell.objects.filter(column=base, deleted=False).values_list("value", flat=True)
    )
    assert {call.args[1]["output"] for call in run_boundaries.call_args_list} == answers
