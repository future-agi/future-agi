"""Tests ensuring running evaluation and experiment cells transition to ERROR
on unhandled task failures instead of remaining stuck in loading state."""

from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.django_db
class TestEvalStuckCellsRecovery:
    def _seed_dataset_eval(self, organization, workspace):
        from model_hub.models.choices import (
            CellStatus,
            DatasetSourceChoices,
            DataTypeChoices,
            OwnerChoices,
            SourceChoices,
            StatusType,
        )
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
        from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

        dataset = Dataset.objects.create(
            name="Stuck Cell Recovery Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        template = EvalTemplate.objects.create(
            name="stuck_recovery_template",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            config={"eval_type_id": "CustomLLM"},
        )
        uem = UserEvalMetric.objects.create(
            name="recovery_eval_col",
            dataset=dataset,
            template=template,
            organization=organization,
            workspace=workspace,
            status=StatusType.RUNNING.value,
            config={"mapping": {"input": "in"}},
        )
        eval_col = Column.objects.create(
            name=uem.name,
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(uem.id),
        )
        reason_col = Column.objects.create(
            name=f"{uem.name}-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{uem.id}",
        )
        rows = [Row.objects.create(dataset=dataset, order=i) for i in range(3)]
        return dataset, uem, eval_col, reason_col, rows, Cell, CellStatus, StatusType

    def test_single_eval_exception_marks_running_cells_error_and_metric_failed(
        self, organization, workspace
    ):
        from model_hub.tasks.user_evaluation import process_single_evaluation

        (
            _dataset,
            uem,
            eval_col,
            reason_col,
            rows,
            Cell,
            CellStatus,
            StatusType,
        ) = self._seed_dataset_eval(organization, workspace)

        c_running = Cell.objects.create(
            column=eval_col, row=rows[0], status=CellStatus.RUNNING.value
        )
        c_legacy = Cell.objects.create(
            column=reason_col, row=rows[1], status=CellStatus.RUNNING.value
        )
        Cell.objects.filter(pk=c_legacy.pk).update(status=StatusType.RUNNING.value)
        c_done = Cell.objects.create(
            column=eval_col,
            row=rows[2],
            status=CellStatus.PASS.value,
            value="true",
        )

        mock_runner = MagicMock()
        mock_runner._get_all_column_ids_being_used.return_value = []
        mock_runner.run_prompt.side_effect = RuntimeError("runner crashed")

        with (
            patch(
                "model_hub.tasks.user_evaluation.EvaluationRunner",
                return_value=mock_runner,
            ),
            patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
            patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
            patch("model_hub.tasks.user_evaluation.get_mixpanel_properties"),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=MagicMock(allowed=True),
            ),
        ):
            tracker.is_running.return_value = False
            with pytest.raises(RuntimeError, match="runner crashed"):
                process_single_evaluation(uem)

        c_running.refresh_from_db()
        c_legacy.refresh_from_db()
        c_done.refresh_from_db()
        uem.refresh_from_db()

        assert c_running.status == CellStatus.ERROR.value
        assert c_legacy.status == CellStatus.ERROR.value
        assert c_done.status == CellStatus.PASS.value
        assert c_done.value == "true"
        assert uem.status == StatusType.FAILED.value

    def test_experiment_eval_exception_marks_running_cells_error(
        self, organization, workspace
    ):
        from model_hub.models.choices import DataTypeChoices, SourceChoices
        from model_hub.models.develop_dataset import Column
        from model_hub.tasks.user_evaluation import process_experiment_evaluation

        (
            dataset,
            uem,
            _eval_col,
            _reason_col,
            rows,
            Cell,
            CellStatus,
            StatusType,
        ) = self._seed_dataset_eval(organization, workspace)

        exp_eval_col = Column.objects.create(
            name="exp-eval-col",
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"cfg-1-sourceid-{uem.id}",
        )
        c_running = Cell.objects.create(
            column=exp_eval_col, row=rows[0], status=CellStatus.RUNNING.value
        )

        mock_runner = MagicMock()
        mock_runner.run_additional_evaluations.side_effect = RuntimeError("exp crash")

        with (
            patch(
                "model_hub.tasks.user_evaluation.ExperimentRunner",
                return_value=mock_runner,
            ),
            patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
            patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
            patch("model_hub.tasks.user_evaluation.get_mixpanel_properties"),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=MagicMock(allowed=True),
            ),
        ):
            tracker.is_running.return_value = False
            with pytest.raises(RuntimeError, match="exp crash"):
                process_experiment_evaluation(uem)

        c_running.refresh_from_db()
        uem.refresh_from_db()
        assert c_running.status == CellStatus.ERROR.value
        assert uem.status == StatusType.FAILED.value

    def test_eval_batch_exception_marks_only_batch_running_cells_error(
        self, organization, workspace
    ):
        from model_hub.models.choices import DataTypeChoices, SourceChoices
        from model_hub.models.develop_dataset import Column
        from model_hub.models.experiments import (
            ExperimentDatasetTable,
            ExperimentsTable,
        )
        from model_hub.tasks.user_evaluation import process_eval_batch_async_task

        (
            dataset,
            uem,
            _eval_col,
            _reason_col,
            rows,
            Cell,
            CellStatus,
            StatusType,
        ) = self._seed_dataset_eval(organization, workspace)

        exp = ExperimentsTable.objects.create(
            name="Batch Eval Recovery Experiment",
            dataset=dataset,
        )
        exp_ds = ExperimentDatasetTable.objects.create(
            name="Batch Eval Recovery Exp Dataset",
            experiment=exp,
        )
        output_col = Column.objects.create(
            name="exp-model-output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
        )
        exp_eval_col = Column.objects.create(
            name="exp-eval-score",
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{exp_ds.id}-{output_col.id}-sourceid-{uem.id}",
        )
        exp_reason_col = Column.objects.create(
            name="exp-eval-score-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{exp_eval_col.id}-sourceid-{uem.id}",
        )

        # Output cell is RUNNING (e.g., experiment re-run); batch eval failure
        # must NEVER clobber the experiment output column.
        c_output_running = Cell.objects.create(
            column=output_col,
            row=rows[0],
            status=CellStatus.RUNNING.value,
            value="model output in progress",
        )
        c_batch_running = Cell.objects.create(
            column=exp_eval_col, row=rows[0], status=CellStatus.RUNNING.value
        )
        c_reason_running = Cell.objects.create(
            column=exp_reason_col, row=rows[0], status=CellStatus.RUNNING.value
        )
        c_batch_done = Cell.objects.create(
            column=exp_eval_col,
            row=rows[1],
            status=CellStatus.PASS.value,
            value="ok",
        )
        c_other_row_running = Cell.objects.create(
            column=exp_eval_col, row=rows[2], status=CellStatus.RUNNING.value
        )

        with (
            patch(
                "model_hub.tasks.user_evaluation.EvaluationRunner",
                side_effect=RuntimeError("batch boom"),
            ),
            patch("model_hub.tasks.user_evaluation.close_old_connections"),
        ):
            process_eval_batch_async_task.__wrapped__(
                str(output_col.id),
                [str(rows[0].id), str(rows[1].id)],
                {
                    "user_eval_metric_id": str(uem.id),
                    "experiment_dataset_id": str(exp_ds.id),
                },
            )

        c_output_running.refresh_from_db()
        c_batch_running.refresh_from_db()
        c_reason_running.refresh_from_db()
        c_batch_done.refresh_from_db()
        c_other_row_running.refresh_from_db()

        assert c_output_running.status == CellStatus.RUNNING.value
        assert c_output_running.value == "model output in progress"
        assert c_batch_running.status == CellStatus.ERROR.value
        assert c_reason_running.status == CellStatus.ERROR.value
        assert c_batch_done.status == CellStatus.PASS.value
        assert c_batch_done.value == "ok"
        assert c_other_row_running.status == CellStatus.RUNNING.value

    def test_experiment_cleanup_marks_both_running_cell_enums_error(
        self, organization, workspace
    ):
        from model_hub.models.choices import DataTypeChoices, SourceChoices
        from model_hub.models.develop_dataset import Column
        from model_hub.models.experiments import (
            ExperimentDatasetTable,
            ExperimentsTable,
        )
        from tfc.temporal.experiments.activities import _cleanup_running_cells_sync

        (
            dataset,
            _uem,
            _eval_col,
            _reason_col,
            rows,
            Cell,
            CellStatus,
            StatusType,
        ) = self._seed_dataset_eval(organization, workspace)

        exp = ExperimentsTable.objects.create(
            name="Cleanup Experiment",
            dataset=dataset,
        )
        exp_col = Column.objects.create(
            name="exp-output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
        )
        exp_ds = ExperimentDatasetTable.objects.create(
            name="Cleanup Experiment Dataset",
            experiment=exp,
        )
        exp_ds.columns.add(exp_col)
        assert exp_ds.id is not None

        c_lower = Cell.objects.create(
            column=exp_col, row=rows[0], status=CellStatus.RUNNING.value
        )
        c_title = Cell.objects.create(
            column=exp_col, row=rows[1], status=CellStatus.RUNNING.value
        )
        Cell.objects.filter(pk=c_title.pk).update(status=StatusType.RUNNING.value)
        c_done = Cell.objects.create(
            column=exp_col,
            row=rows[2],
            status=CellStatus.PASS.value,
            value="done",
        )

        result = _cleanup_running_cells_sync(str(exp.id), manage_connections=False)

        c_lower.refresh_from_db()
        c_title.refresh_from_db()
        c_done.refresh_from_db()

        assert result["status"] == "COMPLETED"
        assert result["cells_cleaned"] == 2
        assert c_lower.status == CellStatus.ERROR.value
        assert c_title.status == CellStatus.ERROR.value
        assert c_done.status == CellStatus.PASS.value
