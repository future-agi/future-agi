"""Which rows a base evaluation scores, and when it has nothing to do.

An empty row list means every row of the experiment that is not settled yet. A
row is settled once its score cell holds a result or an error.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.views.experiment_feedback_v2 import ExperimentFeedbackSubmitV2View
from model_hub.views.experiment_runner import check_and_update_experiment_status
from tfc.temporal.experiments.activities import _run_base_evaluation_sync

PASS = CellStatus.PASS.value
ERROR = CellStatus.ERROR.value
RUNNING = CellStatus.RUNNING.value


class NoStops:
    """evaluation_tracker with no Stop pressed, without Redis."""

    def should_cancel(self, eval_id, run_token=None):
        return False


class FakeRunner:
    """Settles the cells of the rows it is sent, as EvaluationRunner does."""

    built = 0
    sent = []
    lost_at_batch = None

    def __init__(self, user_eval_metric_id, **kwargs):
        type(self).built += 1
        self.metric_id = user_eval_metric_id
        self.dataset = None

    def load_user_eval_metric(self):
        pass

    def _get_column_config(self, dataset):
        return {
            "name": "Base score",
            "data_type": DataTypeChoices.TEXT.value,
            "source": SourceChoices.EVALUATION.value,
            "source_id": str(self.metric_id),
            "dataset": dataset,
        }

    def _create_or_update_column(self, dataset, column_config, new_column=False):
        self.column, _ = Column.objects.get_or_create(**column_config)

    def run_prompt(self, row_ids):
        cls = type(self)
        cls.sent.append(list(row_ids))
        if cls.lost_at_batch == len(cls.sent):
            # The batch marks its rows as running, then the worker is gone.
            self._write(row_ids, RUNNING, "")
            raise ConnectionError("worker lost")
        self._write(row_ids, PASS, "new score")

    def _write(self, row_ids, status, value):
        for row_id in row_ids:
            Cell.objects.update_or_create(
                dataset=self.dataset,
                column=self.column,
                row_id=row_id,
                defaults={"status": status, "value": value},
            )


@pytest.fixture
def runner():
    """A fresh FakeRunner class for each test, in place of EvaluationRunner."""

    class Runner(FakeRunner):
        built = 0
        sent = []
        lost_at_batch = None

    with (
        patch("model_hub.views.eval_runner.EvaluationRunner", Runner),
        patch("tfc.utils.distributed_state.evaluation_tracker", NoStops()),
        # Closing the connection would end the transaction of the test.
        patch("tfc.temporal.experiments.activities.close_old_connections"),
    ):
        yield Runner


@pytest.fixture
def base(tts_experiment):
    """An evaluation of the base column of an experiment, with no cells yet."""
    dataset = tts_experiment.dataset
    snapshot = tts_experiment.snapshot_dataset
    template = EvalTemplate.objects.create(
        name="Base rows template",
        organization=dataset.organization,
        workspace=dataset.workspace,
        criteria="Evaluate the following: {{output}}",
        model="gpt-4",
    )
    metric = UserEvalMetric.objects.create(
        name="Base score",
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        dataset=dataset,
        source_id=str(tts_experiment.id),
        status=StatusType.COMPLETED.value,
    )
    tts_experiment.user_eval_template_ids.add(metric)
    ExperimentsTable.objects.filter(id=tts_experiment.id).update(
        status=StatusType.RUNNING.value
    )
    column = _column(snapshot, "Base score", SourceChoices.EVALUATION, metric)
    rows = list(Row.objects.filter(dataset=snapshot, deleted=False).order_by("order"))
    return SimpleNamespace(
        experiment=tts_experiment,
        snapshot=snapshot,
        metric=metric,
        column=column,
        rows=rows,
        row_ids=[row.id for row in rows],
    )


def _column(dataset, name, source, metric):
    return Column.objects.create(
        name=name,
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=source.value,
        source_id=str(metric.id),
    )


def _fill(column, rows, cells):
    """Give each row its (status, value) cell; None leaves the row without one."""
    for row, cell in zip(rows, cells, strict=True):
        if cell is not None:
            status, value = cell
            Cell.objects.create(
                dataset=column.dataset,
                column=column,
                row=row,
                status=status,
                value=value,
            )


def _run(base, **kwargs):
    kwargs.setdefault("row_ids", [])
    return _run_base_evaluation_sync(
        str(base.experiment.id), str(base.metric.id), **kwargs
    )


def _cells(base):
    """(status, value) of the score cells, in row order."""
    cells = Cell.objects.filter(column=base.column, deleted=False)
    return list(cells.order_by("row__order").values_list("status", "value"))


@pytest.mark.django_db
class TestRecalculateDataset:
    def _reset(self, base):
        """The reset recalculate_dataset does when it starts the workflow."""
        ExperimentFeedbackSubmitV2View()._reset_state(
            [base.column.id], str(base.snapshot.id), [], base.experiment
        )

    def test_every_reset_row_is_scored_again(self, runner, base):
        _fill(base.column, base.rows, [(PASS, "0.9"), (ERROR, "failed"), (PASS, "1")])
        self._reset(base)
        assert _cells(base) == [(RUNNING, "")] * 3

        result = _run(base)

        assert result["status"] == "COMPLETED"
        assert runner.sent == [base.row_ids]
        assert _cells(base) == [(PASS, "new score")] * 3

    def test_the_experiment_completes(self, runner, base, tts_prompt_config):
        output = Column.objects.create(
            name="Output",
            dataset=base.snapshot,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(tts_prompt_config.experiment_dataset_id),
        )
        tts_prompt_config.experiment_dataset.columns.add(output)
        _fill(base.column, base.rows, [(PASS, "0.9")] * 3)
        self._reset(base)
        assert check_and_update_experiment_status(base.experiment.id) is False

        _run(base)

        assert check_and_update_experiment_status(base.experiment.id) is True
        base.experiment.refresh_from_db()
        assert base.experiment.status == StatusType.COMPLETED.value


@pytest.mark.django_db
class TestRetry:
    @pytest.mark.parametrize("row_ids", [[], None])
    @pytest.mark.parametrize("settled", [(PASS, "0.9"), (ERROR, "failed")])
    def test_only_unsettled_rows_are_scored(self, runner, base, settled, row_ids):
        """One row is settled, one is still running and one has no cell."""
        _fill(base.column, base.rows, [settled, (RUNNING, ""), None])

        result = _run(base, row_ids=row_ids)

        assert result["status"] == "COMPLETED"
        assert runner.sent == [base.row_ids[1:]]
        assert _cells(base) == [settled, (PASS, "new score"), (PASS, "new score")]

    def test_retry_continues_after_the_batch_that_was_lost(self, runner, base):
        runner.lost_at_batch = 2
        with pytest.raises(ConnectionError):
            _run(base, batch_size=1)
        assert _cells(base) == [(PASS, "new score"), (RUNNING, "")]

        result = _run(base, batch_size=1)

        first, second, third = base.row_ids
        assert result["status"] == "COMPLETED"
        assert runner.sent == [[first], [second], [second], [third]]
        assert _cells(base) == [(PASS, "new score")] * 3

    def test_deleted_cell_does_not_settle_its_row(self, runner, base):
        _fill(base.column, base.rows, [(PASS, "0.9")] * 3)
        Cell.objects.filter(column=base.column, row=base.rows[0]).update(deleted=True)

        _run(base)

        assert runner.sent == [base.row_ids[:1]]


@pytest.mark.django_db
class TestSettledColumn:
    @pytest.mark.parametrize("row_ids", [[], None])
    def test_nothing_runs_when_every_row_is_settled(self, runner, base, row_ids):
        cells = [(PASS, "0.9"), (ERROR, "failed"), (ERROR, "Experiment stopped")]
        _fill(base.column, base.rows, cells)

        result = _run(base, row_ids=row_ids)

        assert result["status"] == "SKIPPED"
        assert runner.built == 0
        assert _cells(base) == cells
        base.metric.refresh_from_db()
        assert base.metric.status == StatusType.COMPLETED.value

    def test_replay_of_a_finished_run_scores_nothing(self, runner, base):
        assert _run(base)["status"] == "COMPLETED"

        assert _run(base)["status"] == "SKIPPED"

        assert runner.sent == [base.row_ids]

    def test_running_cell_of_a_deleted_row_is_ignored(self, runner, base):
        _fill(base.column, base.rows, [(PASS, "0.9"), (PASS, "1"), (RUNNING, "")])
        Row.objects.filter(id=base.rows[2].id).update(deleted=True)

        assert _run(base)["status"] == "SKIPPED"
        assert runner.sent == []

    def test_tags_column_does_not_decide(self, runner, base):
        """It shares the source_id and has cells only for rows with tags."""
        _fill(base.column, base.rows, [(PASS, "0.9")] * 3)
        tags = _column(
            base.snapshot, "Tags", SourceChoices.EVALUATION_TAGS, base.metric
        )
        _fill(tags, base.rows, [(PASS, "[]"), None, None])

        assert _run(base)["status"] == "SKIPPED"
        assert runner.sent == []


@pytest.mark.django_db
class TestNamedRows:
    def test_named_rows_are_scored_even_when_settled(self, runner, base):
        _fill(base.column, base.rows, [(PASS, "0.9"), (PASS, "1"), (RUNNING, "")])

        result = _run(base, row_ids=[str(base.row_ids[0])])

        assert result["status"] == "COMPLETED"
        assert runner.sent == [base.row_ids[:1]]
        assert _cells(base) == [(PASS, "new score"), (PASS, "1"), (RUNNING, "")]
