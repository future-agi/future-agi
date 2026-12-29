"""Stop on one evaluation of an experiment: what the run does with its flag.

The flag names the evaluation, not the run. Every batch of the stopped run must
read it, so no batch clears it; the next run clears it right before it starts.
"""

import asyncio
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.experiment_utils import clear_eval_stop_flags
from tfc.temporal.experiments import admission, client
from tfc.temporal.experiments.activities import (
    _process_batch_template_eval_sync,
    _run_base_evaluation_sync,
)
from tfc.temporal.experiments.types import (
    RerunCellsV2WorkflowInput,
    RunExperimentInput,
)

STOPPED = "Evaluation stopped by user"
CLEAR = "model_hub.services.experiment_utils.clear_eval_stop_flags"


class FakeTracker:
    """The Stop flags of evaluation_tracker, without Redis."""

    def __init__(self):
        self.flags = set()
        self.cleared = []
        self.reachable = True

    def is_reachable(self):
        return self.reachable

    def request_cancel(self, eval_id, reason=""):
        self.flags.add(str(eval_id))
        return True

    def should_cancel(self, eval_id, run_token=None):
        return str(eval_id) in self.flags

    def clear_cancel_flag(self, eval_id):
        self.cleared.append(str(eval_id))
        self.flags.discard(str(eval_id))
        return True


class FakeRunner:
    """Writes the evaluation status where EvaluationRunner does, scores nothing."""

    built = 0
    sent = []
    on_build = None
    on_batch = None

    def __init__(self, user_eval_metric_id, **kwargs):
        cls = type(self)
        cls.built += 1
        self.metric_id = user_eval_metric_id
        if cls.on_build:
            cls.on_build()
        self._write_status(StatusType.RUNNING.value)

    def _write_status(self, status):
        UserEvalMetric.objects.filter(id=self.metric_id).update(status=status)

    def run_prompt(self, row_ids):
        cls = type(self)
        cls.sent.append([str(rid) for rid in row_ids])
        if cls.on_batch:
            cls.on_batch()
        # Every cell is settled after a Stop, so the real runner ends the
        # evaluation COMPLETED here.
        self._write_status(StatusType.COMPLETED.value)

    def load_user_eval_metric(self):
        pass

    def _get_column_config(self, dataset):
        return {}

    def _create_or_update_column(self, dataset, column_config, new_column=False):
        pass


@pytest.fixture
def tracker():
    fake = FakeTracker()
    with patch("tfc.utils.distributed_state.evaluation_tracker", fake):
        yield fake


@pytest.fixture
def runner():
    """A fresh FakeRunner class for each test, in place of EvaluationRunner."""

    class Runner(FakeRunner):
        built = 0
        sent = []
        on_build = None
        on_batch = None

    with (
        patch("model_hub.views.eval_runner.EvaluationRunner", Runner),
        # Closing the connection would end the transaction of the test.
        patch("tfc.temporal.experiments.activities.close_old_connections"),
    ):
        yield Runner


def _metric(experiment, name="Stop flag eval"):
    dataset = experiment.dataset
    template = EvalTemplate.objects.create(
        name=f"{name} template",
        organization=dataset.organization,
        workspace=dataset.workspace,
        criteria="Evaluate the following: {{output}}",
        model="gpt-4",
    )
    metric = UserEvalMetric.objects.create(
        name=name,
        organization=dataset.organization,
        workspace=dataset.workspace,
        template=template,
        dataset=dataset,
        source_id=str(experiment.id),
        status=StatusType.RUNNING.value,
    )
    experiment.user_eval_template_ids.add(metric)
    return metric


def _column(dataset, name, source, source_id):
    return Column.objects.create(
        name=name,
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=source.value,
        source_id=source_id,
    )


def _cell(column, row, status, value=""):
    return Cell.objects.create(
        dataset=column.dataset, column=column, row=row, status=status.value, value=value
    )


def _rows(dataset):
    return list(Row.objects.filter(dataset=dataset, deleted=False).order_by("order"))


def _variant(prompt_config):
    """One variant with an evaluation: its columns exist, its cells do not."""
    edt = prompt_config.experiment_dataset
    experiment = edt.experiment
    snapshot = experiment.snapshot_dataset
    metric = _metric(experiment)
    output = _column(snapshot, "Output", SourceChoices.EXPERIMENT, str(edt.id))
    score = _column(
        snapshot,
        "Score",
        SourceChoices.EXPERIMENT_EVALUATION,
        f"{edt.id}-{output.id}-sourceid-{metric.id}",
    )
    reason = _column(
        snapshot,
        "Reason",
        SourceChoices.EVALUATION_REASON,
        f"{score.id}-sourceid-{metric.id}",
    )
    return SimpleNamespace(
        experiment=experiment,
        snapshot=snapshot,
        metric=metric,
        output=output,
        score=score,
        reason=reason,
        rows=_rows(snapshot),
    )


def _base(experiment):
    """An evaluation of the base column whose cells a rerun has just reset."""
    snapshot = experiment.snapshot_dataset
    metric = _metric(experiment)
    column = _column(snapshot, "Base score", SourceChoices.EVALUATION, str(metric.id))
    rows = _rows(snapshot)
    for row in rows:
        _cell(column, row, CellStatus.RUNNING)
    ExperimentsTable.objects.filter(id=experiment.id).update(
        status=StatusType.RUNNING.value
    )
    return SimpleNamespace(
        experiment=experiment, metric=metric, column=column, rows=rows
    )


def _press_stop(tracker, metric):
    """What StopUserEvalView leaves behind: the flag and the ERROR status."""
    tracker.request_cancel(metric.id)
    UserEvalMetric.objects.filter(id=metric.id).update(status=StatusType.ERROR.value)


def _run_variant(variant, **kwargs):
    return _process_batch_template_eval_sync(
        [str(row.id) for row in variant.rows],
        str(variant.output.id),
        str(variant.snapshot.id),
        str(variant.experiment.id),
        str(variant.metric.id),
        **kwargs,
    )


def _run_base(base, **kwargs):
    return _run_base_evaluation_sync(
        str(base.experiment.id),
        str(base.metric.id),
        row_ids=[str(row.id) for row in base.rows],
        **kwargs,
    )


def _status(metric):
    metric.refresh_from_db()
    return metric.status


def _cells(column):
    """{row id: (status, value)} of a column."""
    return {
        cell.row_id: (cell.status, cell.value)
        for cell in Cell.objects.filter(column=column, deleted=False)
    }


STOPPED_CELL = (CellStatus.ERROR.value, STOPPED)


@pytest.mark.django_db
class TestVariantBatches:
    @pytest.mark.parametrize("rows_per_batch", [None, 10])
    @pytest.mark.parametrize(
        "prompt_config",
        ["tts_prompt_config", "stt_prompt_config", "image_prompt_config"],
    )
    def test_batch_after_stop_scores_nothing(
        self, request, tracker, runner, prompt_config, rows_per_batch
    ):
        variant = _variant(request.getfixturevalue(prompt_config))
        scored, running, missing = variant.rows
        _cell(variant.score, scored, CellStatus.PASS, "0.9")
        _cell(variant.score, running, CellStatus.RUNNING)
        _press_stop(tracker, variant.metric)

        result = _run_variant(variant, rows_per_batch=rows_per_batch)

        assert result["status"] == "CANCELLED"
        assert runner.built == 0
        assert _status(variant.metric) == StatusType.ERROR.value
        assert _cells(variant.score) == {
            scored.id: (CellStatus.PASS.value, "0.9"),
            running.id: STOPPED_CELL,
            missing.id: STOPPED_CELL,
        }
        assert _cells(variant.reason) == {row.id: STOPPED_CELL for row in variant.rows}
        # The other batches and variants of this run still have to see it.
        assert tracker.should_cancel(variant.metric.id)
        assert tracker.cleared == []

    def test_stopped_cells_hold_the_reason(self, tracker, runner, tts_prompt_config):
        variant = _variant(tts_prompt_config)
        _press_stop(tracker, variant.metric)

        _run_variant(variant)

        cells = Cell.objects.filter(column__in=[variant.score, variant.reason])
        reasons = [json.loads(cell.value_infos)["reason"] for cell in cells]
        assert reasons == [STOPPED] * (2 * len(variant.rows))

    def test_stop_between_inner_batches_sends_no_other_batch(
        self, tracker, runner, tts_prompt_config
    ):
        variant = _variant(tts_prompt_config)
        runner.on_batch = lambda: _press_stop(tracker, variant.metric)

        result = _run_variant(variant, rows_per_batch=1)

        assert result["status"] == "CANCELLED"
        assert runner.sent == [[str(variant.rows[0].id)]]
        assert _status(variant.metric) == StatusType.ERROR.value

    @pytest.mark.parametrize("rows_per_batch", [None, 10])
    def test_stop_during_the_last_batch_keeps_error_and_saved_scores(
        self, tracker, runner, tts_prompt_config, rows_per_batch
    ):
        variant = _variant(tts_prompt_config)
        saved = variant.rows[0]

        def save_one_score_then_stop():
            _cell(variant.score, saved, CellStatus.PASS, "0.7")
            _press_stop(tracker, variant.metric)

        runner.on_batch = save_one_score_then_stop

        result = _run_variant(variant, rows_per_batch=rows_per_batch)

        assert result["status"] == "CANCELLED"
        assert len(runner.sent) == 1
        assert _status(variant.metric) == StatusType.ERROR.value
        assert _cells(variant.score)[saved.id] == (CellStatus.PASS.value, "0.7")

    @pytest.mark.parametrize("rows_per_batch", [None, 10])
    def test_stop_while_the_runner_is_built_sends_nothing(
        self, tracker, runner, tts_prompt_config, rows_per_batch
    ):
        variant = _variant(tts_prompt_config)
        runner.on_build = lambda: _press_stop(tracker, variant.metric)

        result = _run_variant(variant, rows_per_batch=rows_per_batch)

        assert result["status"] == "CANCELLED"
        assert runner.built == 1
        assert runner.sent == []
        assert _status(variant.metric) == StatusType.ERROR.value

    @pytest.mark.parametrize("rows_per_batch", [None, 10])
    def test_batch_after_a_crashed_batch_still_runs(
        self, tracker, runner, tts_prompt_config, rows_per_batch
    ):
        """A crash writes the same ERROR status as Stop, but no flag."""
        variant = _variant(tts_prompt_config)
        UserEvalMetric.objects.filter(id=variant.metric.id).update(
            status=StatusType.ERROR.value
        )

        result = _run_variant(variant, rows_per_batch=rows_per_batch)

        assert result["status"] == "COMPLETED"
        assert runner.sent == [[str(row.id) for row in variant.rows]]

    def test_http_source_batch_settles_inside_the_fence_and_reports_completed(
        self, tracker, runner, tts_prompt_config
    ):
        """Any other status fails the source with its other evaluations."""
        variant = _variant(tts_prompt_config)
        _press_stop(tracker, variant.metric)
        http_context = {"admission_id": "admission"}
        fenced = []

        @contextmanager
        def fence(context):
            fenced.append(context)
            yield

        with patch(
            "tfc.temporal.experiments.activities._load_http_evaluation_fence",
            return_value=(fence, lambda *args: None),
        ):
            result = _run_variant(variant, http_context=http_context)

        assert result["status"] == "COMPLETED"
        assert fenced == [http_context]
        assert runner.built == 0
        assert _status(variant.metric) == StatusType.ERROR.value
        assert _cells(variant.score) == {row.id: STOPPED_CELL for row in variant.rows}


@pytest.mark.django_db
class TestBaseEvaluation:
    def test_stop_before_the_start_settles_the_reset_cells(
        self, tracker, runner, tts_experiment
    ):
        base = _base(tts_experiment)
        _press_stop(tracker, base.metric)

        result = _run_base(base)

        assert result["status"] == "CANCELLED"
        assert runner.built == 0
        assert _cells(base.column) == {row.id: STOPPED_CELL for row in base.rows}
        assert _status(base.metric) == StatusType.ERROR.value
        base.experiment.refresh_from_db()
        assert base.experiment.status == StatusType.COMPLETED.value

    def test_base_column_leaves_the_flag_for_the_variants(
        self, tracker, runner, tts_prompt_config
    ):
        variant = _variant(tts_prompt_config)
        _press_stop(tracker, variant.metric)

        base_result = _run_base_evaluation_sync(
            str(variant.experiment.id), str(variant.metric.id)
        )
        variant_result = _run_variant(variant)

        assert base_result["status"] == "CANCELLED"
        assert variant_result["status"] == "CANCELLED"
        assert runner.built == 0
        assert tracker.cleared == []

    def test_stop_between_base_batches_leaves_the_flag_and_error(
        self, tracker, runner, tts_experiment
    ):
        base = _base(tts_experiment)
        runner.on_batch = lambda: _press_stop(tracker, base.metric)

        result = _run_base(base, batch_size=1)

        assert result["status"] == "CANCELLED"
        assert runner.sent == [[str(base.rows[0].id)]]
        assert _status(base.metric) == StatusType.ERROR.value
        assert set(_cells(base.column).values()) == {STOPPED_CELL}
        assert tracker.should_cancel(base.metric.id)
        assert tracker.cleared == []

    def test_rerun_after_stop_scores_the_base_column(
        self, tracker, runner, tts_experiment
    ):
        base = _base(tts_experiment)
        _press_stop(tracker, base.metric)

        with _started_workflows([]):
            client.start_rerun_cells_v2_workflow(
                experiment_id=str(base.experiment.id),
                dataset_id=str(base.experiment.snapshot_dataset_id),
                eval_template_ids=[str(base.metric.id)],
                eval_only=True,
                base_eval_only=True,
            )
        result = _run_base(base)

        assert result["status"] == "COMPLETED"
        assert runner.sent == [[str(row.id) for row in base.rows]]

    def test_stop_pressed_after_the_rerun_started_still_stops_it(
        self, tracker, runner, tts_experiment
    ):
        base = _base(tts_experiment)

        with _started_workflows([]):
            client.start_rerun_cells_v2_workflow(
                experiment_id=str(base.experiment.id),
                dataset_id=str(base.experiment.snapshot_dataset_id),
                eval_template_ids=[str(base.metric.id)],
            )
        _press_stop(tracker, base.metric)
        result = _run_base(base)

        assert result["status"] == "CANCELLED"
        assert runner.sent == []


@pytest.mark.django_db
class TestClearEvalStopFlags:
    def test_clears_every_evaluation_of_this_experiment_only(
        self, tracker, tts_experiment, stt_experiment
    ):
        first = _metric(tts_experiment, "First")
        second = _metric(tts_experiment, "Second")
        other = _metric(stt_experiment, "Other")
        for metric in (first, second, other):
            tracker.request_cancel(metric.id)

        clear_eval_stop_flags(str(tts_experiment.id))

        assert tracker.flags == {str(other.id)}

    def test_clears_only_the_evaluations_the_run_scores(self, tracker, tts_experiment):
        first = _metric(tts_experiment, "First")
        second = _metric(tts_experiment, "Second")
        for metric in (first, second):
            tracker.request_cancel(metric.id)

        clear_eval_stop_flags(str(tts_experiment.id), [str(first.id)])
        assert tracker.flags == {str(second.id)}

        clear_eval_stop_flags(str(tts_experiment.id), [])
        assert tracker.flags == {str(second.id)}


class TestClearEvalStopFlagsWithoutRedis:
    def test_does_nothing_while_redis_is_away(self, tracker):
        tracker.reachable = False

        clear_eval_stop_flags(str(uuid.uuid4()), ["eval-1"])

        assert tracker.cleared == []

    def test_a_failure_never_reaches_the_caller(self, tracker):
        with patch.object(tracker, "clear_cancel_flag", side_effect=OSError("down")):
            clear_eval_stop_flags(str(uuid.uuid4()), ["eval-1"])


@contextmanager
def _started_workflows(events):
    """Accept every start, and append "start" to ``events`` for each one."""

    def start_sync(**kwargs):
        events.append("start")
        return SimpleNamespace(id=kwargs["workflow_id"])

    async def start_async(**kwargs):
        return start_sync(**kwargs)

    with (
        patch.object(client, "start_workflow_sync", start_sync),
        patch.object(client, "start_workflow_async", start_async),
        patch.object(client, "_ensure_v2_run_admitted", lambda *args: None),
        patch(
            "model_hub.services.experiment_target_admission"
            ".ensure_agent_configs_admitted",
            lambda *args, **kwargs: None,
        ),
    ):
        yield


@contextmanager
def _recorded_clears(events):
    """Append ("clear", experiment id, evaluation ids) in place of clearing."""

    def clear(experiment_id, eval_template_ids=None):
        events.append(("clear", experiment_id, eval_template_ids))

    with patch(CLEAR, clear), patch.object(admission, "close_old_connections"):
        yield


EXPERIMENT_ID = "11111111-1111-1111-1111-111111111111"
EVAL_ID = "22222222-2222-2222-2222-222222222222"
ALL_EVALS = ("clear", EXPERIMENT_ID, None)
RERUN_EVALS = ("clear", EXPERIMENT_ID, [EVAL_ID])


class TestNewRunsClearBeforeTheyStart:
    @pytest.mark.parametrize(
        "starter, kwargs, cleared",
        [
            ("start_experiment_workflow", {}, ALL_EVALS),
            ("start_experiment_v2_workflow", {}, ALL_EVALS),
            # A selective run also scores the evaluations that depend on the
            # outputs it produces again.
            (
                "start_experiment_v2_workflow",
                {"rerun_eval_template_ids": [EVAL_ID]},
                ALL_EVALS,
            ),
            (
                "start_rerun_cells_v2_workflow",
                {"dataset_id": "dataset", "eval_template_ids": [EVAL_ID]},
                RERUN_EVALS,
            ),
        ],
    )
    @pytest.mark.parametrize("is_async", [False, True])
    def test_clears_then_starts(self, starter, kwargs, cleared, is_async):
        events = []

        with _started_workflows(events), _recorded_clears(events):
            if is_async:
                start = getattr(client, f"{starter}_async")
                asyncio.run(start(experiment_id=EXPERIMENT_ID, **kwargs))
            else:
                getattr(client, starter)(experiment_id=EXPERIMENT_ID, **kwargs)

        assert events == [cleared, "start"]


class FakeTemporal:
    """A Temporal client that knows at most one workflow, by its memo."""

    def __init__(self, events, memo=None):
        self.events = events
        self.known_memo = memo

    def get_workflow_handle(self, workflow_id):
        return self

    async def describe(self):
        if self.known_memo is None:
            raise RPCError("missing", RPCStatusCode.NOT_FOUND, b"")
        return SimpleNamespace(
            status=WorkflowExecutionStatus.RUNNING,
            memo=AsyncMock(return_value=self.known_memo),
        )

    async def start_workflow(self, run, workflow_input, *, id, memo, **kwargs):
        self.events.append("start")
        self.known_memo = memo
        return SimpleNamespace(id=id)


class TestAdmittedRunsClearOnlyForANewStart:
    def _admit_run(self, events, memo):
        temporal = FakeTemporal(events, memo)
        with (
            _recorded_clears(events),
            patch.object(admission, "get_client", AsyncMock(return_value=temporal)),
            patch.object(admission, "_ensure_targets_admitted", AsyncMock()),
        ):
            return asyncio.run(
                admission.admit_v2_workflow(
                    RunExperimentInput(experiment_id=EXPERIMENT_ID),
                    "admission",
                    "tasks_l",
                )
            )

    def _admit_rerun(self, events, memo):
        temporal = FakeTemporal(events, memo)
        context = {"plan_id": "admission", "plan_hash": "hash"}
        with (
            _recorded_clears(events),
            patch.object(client, "get_client", AsyncMock(return_value=temporal)),
        ):
            return asyncio.run(
                client._admit_subset_workflow_async(
                    RerunCellsV2WorkflowInput(
                        experiment_id=EXPERIMENT_ID,
                        dataset_id="dataset",
                        eval_template_ids=[EVAL_ID],
                        native_runs={"variant": context},
                    ),
                    "admission",
                    "tasks_l",
                )
            )

    def test_new_run_clears_then_starts(self):
        events = []

        assert self._admit_run(events, None) == f"experiment-{EXPERIMENT_ID}"

        assert events == [ALL_EVALS, "start"]

    def test_run_that_already_started_keeps_its_stop(self):
        events = []
        memo = {"experiment_submission_id": "admission"}

        assert self._admit_run(events, memo) == f"experiment-{EXPERIMENT_ID}"

        assert events == []

    def test_new_rerun_clears_then_starts(self):
        events = []

        self._admit_rerun(events, None)

        assert events == [RERUN_EVALS, "start"]

    def test_rerun_that_already_started_keeps_its_stop(self):
        events = []
        memo = {"experiment_submission_id": "admission", "execution_plan_hash": "hash"}

        self._admit_rerun(events, memo)

        assert events == []
