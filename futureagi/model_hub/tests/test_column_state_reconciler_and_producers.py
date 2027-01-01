"""Unit tests for Track A: stuck-column reconciler, copy sanitization, and producer lifecycle fixes.

All tests in this module are pure / mocked unit tests requiring no database or Docker.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from model_hub.apps import (
    OPERATOR_STARTUP_MUTATION_COMMANDS,
    guarded_management_command,
)
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DatasetStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.services.column_state_reconciler import (
    ACTIVE_COLUMN_STATUSES,
    COMPLETE_OTHERS_GRACE,
    INTERRUPTED_CELL_REASON,
    STALE_DYNAMIC_THRESHOLD,
    STALE_OTHERS_THRESHOLD,
    SYNTHETIC_ACTIVE_MAX_AGE,
    _decide_column_transition,
    _is_synthetic_generation_active,
    _value_infos_with_reason,
    reconcile_stuck_eval_metrics,
    sanitize_copied_cell_status,
    sanitize_copied_column_status,
    sanitize_copied_dataset_config,
)
from model_hub.services.file_import_state import ACTIVE_FILE_IMPORT_STATUSES
from model_hub.views.develop_dataset import (
    _ACTIVE_FILE_PROCESSING_STATUSES,
    GetDatasetTableView,
    perform_conversion,
)
from model_hub.views.utils.hugginface import _resolve_owned_status_column_ids
from tfc.temporal.common.registry import TEMPORAL_ACTIVITY_MODULES
from tfc.temporal.drop_in.marks_failed import (
    MARKS_FAILED_QUEUES,
    MarksFailedTaskWorkflow,
    marker_activity,
)
from tfc.temporal.schedules.model_hub import MODEL_HUB_SCHEDULES


def _col(
    *,
    source: str = SourceChoices.OTHERS.value,
    data_type: str = DataTypeChoices.TEXT.value,
    status: str = StatusType.RUNNING.value,
    updated_at=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        source=source,
        data_type=data_type,
        status=status,
        updated_at=updated_at,
    )


class TestCopySanitizationHelpers:
    @pytest.mark.parametrize(
        "active_status",
        [
            StatusType.RUNNING.value,
            StatusType.UPLOADING.value,
            StatusType.PROCESSING.value,
            StatusType.QUEUED.value,
            StatusType.NOT_STARTED.value,
            StatusType.EDITING.value,
            StatusType.PARTIAL_RUN.value,
            StatusType.EXPERIMENT_EVALUATION.value,
            StatusType.OPTIMIZATION_EVALUATION.value,
            StatusType.DELETING.value,
            None,
            "",
        ],
    )
    def test_sanitize_copied_column_status_maps_active_to_completed(
        self, active_status
    ):
        assert (
            sanitize_copied_column_status(active_status) == StatusType.COMPLETED.value
        )

    @pytest.mark.parametrize(
        "terminal_status",
        [
            StatusType.COMPLETED.value,
            StatusType.FAILED.value,
            StatusType.PARTIAL_COMPLETED.value,
            StatusType.PARTIAL_EXTRACTED.value,
            StatusType.CANCELLED.value,
            StatusType.INACTIVE.value,
            StatusType.ERROR.value,
        ],
    )
    def test_sanitize_copied_column_status_preserves_terminal(self, terminal_status):
        assert sanitize_copied_column_status(terminal_status) == terminal_status

    def test_sanitize_copied_cell_status_preserves_error_and_clears_running(self):
        assert (
            sanitize_copied_cell_status(CellStatus.ERROR.value)
            == CellStatus.ERROR.value
        )
        assert (
            sanitize_copied_cell_status(CellStatus.RUNNING.value)
            == CellStatus.PASS.value
        )
        assert (
            sanitize_copied_cell_status(CellStatus.PASS.value) == CellStatus.PASS.value
        )
        assert sanitize_copied_cell_status(None) == CellStatus.PASS.value

    def test_sanitize_copied_dataset_config_strips_transient_keys_and_guards_none(self):
        assert sanitize_copied_dataset_config(None) == {}
        assert sanitize_copied_dataset_config("bad") == {}

        source_cfg = {
            "file_processing_status": "processing",
            "file_processing_workflow_id": "wf-1",
            "file_media_dispatch_status": "pending",
            "file_media_dispatch_attempts": 2,
            "synthetic_generation_status": "failed",
            "synthetic_generation_error": "boom",
            "dataset_source_local": True,
            "environment_labels": ["prod"],
            "agent_ids": ["a1"],
            "eval_recommendations": ["Deterministic Evals"],
            "schema": {"declared": {"q": "text"}},
        }
        cleaned = sanitize_copied_dataset_config(source_cfg)
        assert cleaned == {
            "eval_recommendations": ["Deterministic Evals"],
            "schema": {"declared": {"q": "text"}},
        }
        # Deep copy: mutating cleaned does not mutate source_cfg.
        cleaned["eval_recommendations"].append("Other")
        assert source_cfg["eval_recommendations"] == ["Deterministic Evals"]


class TestReconcilerDecisionRules:
    def test_pdfs_already_complete_others_column_heals_after_5m(self):
        now = timezone.now()
        col = _col(
            source=SourceChoices.OTHERS.value,
            data_type=DataTypeChoices.TEXT.value,
            status=StatusType.RUNNING.value,
            updated_at=now - COMPLETE_OTHERS_GRACE - timedelta(seconds=1),
        )
        stats = {
            "total_cells": 10,
            "running_cells": 0,
            "pass_cells": 10,
            "error_cells": 0,
            "latest_cell_updated_at": now - timedelta(minutes=10),
        }
        target_col, target_cell, cutoff = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=10,
            stats=stats,
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert (target_col, target_cell, cutoff) == (
            StatusType.COMPLETED.value,
            None,
            None,
        )

    @pytest.mark.parametrize(
        "data_type,initial_status,pass_cells,error_cells,expected",
        [
            (
                DataTypeChoices.DOCUMENT.value,
                StatusType.RUNNING.value,
                5,
                0,
                StatusType.COMPLETED.value,
            ),
            (
                DataTypeChoices.IMAGE.value,
                StatusType.UPLOADING.value,
                5,
                0,
                StatusType.COMPLETED.value,
            ),
            (
                DataTypeChoices.IMAGE.value,
                StatusType.UPLOADING.value,
                3,
                2,
                StatusType.PARTIAL_COMPLETED.value,
            ),
            (
                DataTypeChoices.DOCUMENT.value,
                StatusType.RUNNING.value,
                0,
                5,
                StatusType.FAILED.value,
            ),
        ],
    )
    def test_settled_media_columns_heal_without_touching_cells(
        self, data_type, initial_status, pass_cells, error_cells, expected
    ):
        now = timezone.now()
        col = _col(
            source=SourceChoices.OTHERS.value,
            data_type=data_type,
            status=initial_status,
            updated_at=now - timedelta(minutes=15),
        )
        stats = {
            "total_cells": pass_cells + error_cells,
            "running_cells": 0,
            "pass_cells": pass_cells,
            "error_cells": error_cells,
            "latest_cell_updated_at": now - timedelta(minutes=15),
        }
        target_col, target_cell, _ = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=pass_cells + error_cells,
            stats=stats,
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert target_col == expected
        assert target_cell is None

    def test_complaints_stale_running_cells_settle_to_error_and_failed_or_partial(self):
        now = timezone.now()
        col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - STALE_OTHERS_THRESHOLD - timedelta(minutes=5),
        )
        # All 20 cells stuck running -> FAILED + cell_target=ERROR
        target_col, target_cell, cutoff = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=20,
            stats={
                "total_cells": 20,
                "running_cells": 20,
                "pass_cells": 0,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(hours=3),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert target_col == StatusType.FAILED.value
        assert target_cell == CellStatus.ERROR.value
        assert cutoff == now - STALE_OTHERS_THRESHOLD

        # 5 pass + 15 stuck running -> PARTIAL_COMPLETED + cell_target=ERROR
        target_col, target_cell, _ = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=20,
            stats={
                "total_cells": 20,
                "running_cells": 15,
                "pass_cells": 5,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(hours=3),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert target_col == StatusType.PARTIAL_COMPLETED.value
        assert target_cell == CellStatus.ERROR.value

    def test_markov_zero_cell_others_columns_heal_after_2h(self):
        now = timezone.now()
        col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=4),
        )
        empty_stats = {
            "total_cells": 0,
            "running_cells": 0,
            "pass_cells": 0,
            "error_cells": 0,
            "latest_cell_updated_at": None,
        }
        # 0 rows -> Completed
        target_col, target_cell, _ = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=0,
            stats=empty_stats,
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert (target_col, target_cell) == (StatusType.COMPLETED.value, None)

        # >0 rows, 0 cells -> Failed
        target_col, target_cell, _ = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=50,
            stats=empty_stats,
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert (target_col, target_cell) == (StatusType.FAILED.value, None)

    def test_snapshot_others_column_heals_immediately_even_if_recent(self):
        now = timezone.now()
        col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(seconds=2),
        )
        target_col, target_cell, cutoff = _decide_column_transition(
            dataset_source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
            column=col,
            total_rows=5,
            stats={
                "total_cells": 5,
                "running_cells": 2,
                "pass_cells": 3,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(seconds=1),
            },
            now=now,
            file_import_active=True,
            synthetic_active=True,
            media_dispatch_pending=True,
        )
        assert (target_col, target_cell, cutoff) == (
            StatusType.COMPLETED.value,
            CellStatus.PASS.value,
            None,
        )

    def test_active_jobs_and_fresh_writes_are_protected(self):
        now = timezone.now()
        old_col = _col(
            source=SourceChoices.OTHERS.value,
            data_type=DataTypeChoices.IMAGE.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=5),
        )
        stale_stats = {
            "total_cells": 10,
            "running_cells": 10,
            "pass_cells": 0,
            "error_cells": 0,
            "latest_cell_updated_at": now - timedelta(hours=5),
        }
        # Protected when file import is active
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=old_col,
            total_rows=10,
            stats=stale_stats,
            now=now,
            file_import_active=True,
            synthetic_active=False,
            media_dispatch_pending=False,
        ) == (None, None, None)

        # Protected when synthetic generation is active
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=old_col,
            total_rows=10,
            stats=stale_stats,
            now=now,
            file_import_active=False,
            synthetic_active=True,
            media_dispatch_pending=False,
        ) == (None, None, None)

        # Protected when media dispatch is still pending
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=old_col,
            total_rows=10,
            stats=stale_stats,
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=True,
        ) == (None, None, None)

        # Protected when a cell was written recently (live slow HF/media job)
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=old_col,
            total_rows=10,
            stats={
                **stale_stats,
                "latest_cell_updated_at": now - timedelta(minutes=10),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        ) == (None, None, None)

    def test_dynamic_and_annotation_columns_require_6h_quiet_window(self):
        now = timezone.now()
        col_recent = _col(
            source=SourceChoices.PYTHON_CODE.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=3),
        )
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col_recent,
            total_rows=10,
            stats={
                "total_cells": 10,
                "running_cells": 5,
                "pass_cells": 5,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(hours=3),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        ) == (None, None, None)

        col_stale = _col(
            source=SourceChoices.ANNOTATION_LABEL.value,
            status=StatusType.RUNNING.value,
            updated_at=now - STALE_DYNAMIC_THRESHOLD - timedelta(minutes=1),
        )
        target_col, target_cell, _ = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col_stale,
            total_rows=10,
            stats={
                "total_cells": 10,
                "running_cells": 4,
                "pass_cells": 6,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(hours=7),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert (target_col, target_cell) == (
            StatusType.PARTIAL_COMPLETED.value,
            CellStatus.ERROR.value,
        )

    def test_synthetic_activity_guard_respects_status_progress_and_13h_bound(self):
        now = timezone.now()
        ds = SimpleNamespace(
            id=uuid.uuid4(),
            synthetic_dataset_config={"num_rows": 10},
            updated_at=now - timedelta(hours=1),
        )
        with patch(
            "model_hub.services.column_state_reconciler.SyntheticTaskManager"
        ) as mgr_cls:
            mgr = mgr_cls.return_value
            mgr.get_task_info.return_value = {
                "status": "running",
                "progress": 45.0,
                "started_at": str(int((now - timedelta(hours=1)).timestamp())),
            }
            assert _is_synthetic_generation_active(ds, now) is True

            mgr.get_task_info.return_value = {
                "status": "running",
                "progress": 100.0,
                "started_at": str(int(now.timestamp())),
            }
            assert _is_synthetic_generation_active(ds, now) is False

            mgr.get_task_info.return_value = {
                "status": "failed",
                "progress": 45.0,
                "started_at": str(int(now.timestamp())),
            }
            assert _is_synthetic_generation_active(ds, now) is False

            mgr.get_task_info.return_value = {
                "status": "running",
                "progress": 20.0,
                "started_at": str(
                    int(
                        (
                            now - SYNTHETIC_ACTIVE_MAX_AGE - timedelta(minutes=5)
                        ).timestamp()
                    )
                ),
            }
            assert _is_synthetic_generation_active(ds, now) is False

    def test_reconcile_stuck_eval_metrics_skips_when_redis_unreachable(self):
        with patch(
            "tfc.utils.distributed_state.evaluation_tracker.is_reachable",
            return_value=False,
        ):
            result = reconcile_stuck_eval_metrics(dry_run=False)
        assert result == {
            "evals_scanned": 0,
            "evals_reconciled": 0,
            "eval_cells_updated": 0,
        }

    def test_value_infos_with_reason_preserves_metadata_and_removes_note(self):
        raw = json.dumps({"note": "processing", "document_name": "report.pdf"})
        merged = _value_infos_with_reason(raw, INTERRUPTED_CELL_REASON)
        assert merged == {
            "document_name": "report.pdf",
            "reason": INTERRUPTED_CELL_REASON,
        }


class TestCommandAndTemporalWiring:
    def test_management_command_startup_guards(self):
        assert "reconcile_stuck_columns" in OPERATOR_STARTUP_MUTATION_COMMANDS
        assert (
            guarded_management_command(
                ["manage.py", "reconcile_stuck_columns", "--dry-run"]
            )
            is None
        )
        assert (
            guarded_management_command(
                [
                    "manage.py",
                    "reconcile_stuck_columns",
                    "--dry-run",
                    "--batch-size",
                    "50",
                    "--skip-evals",
                    "--dataset-id",
                    str(uuid.uuid4()),
                ]
            )
            is None
        )
        assert (
            guarded_management_command(
                ["manage.py", "reconcile_stuck_columns", "--apply"]
            )
            == "reconcile_stuck_columns"
        )
        assert (
            guarded_management_command(["manage.py", "reconcile_stuck_columns", "--ap"])
            == "reconcile_stuck_columns"
        )

    def test_management_command_validation_and_dry_run_default(self):
        with pytest.raises(CommandError, match="not both"):
            call_command("reconcile_stuck_columns", "--dry-run", "--apply")

        with pytest.raises(CommandError, match="valid UUID"):
            call_command("reconcile_stuck_columns", "--dataset-id", "not-a-uuid")

        with patch(
            "model_hub.management.commands.reconcile_stuck_columns.reconcile_stuck_columns_batch",
            return_value={
                "datasets_scanned": 1,
                "columns_scanned": 1,
                "columns_reconciled": 1,
                "cells_updated": 0,
                "evals_scanned": 0,
                "evals_reconciled": 0,
                "eval_cells_updated": 0,
            },
        ) as mock_batch:
            out = StringIO()
            call_command("reconcile_stuck_columns", "--dry-run", stdout=out)
            mock_batch.assert_called_once_with(
                batch_size=200,
                apply=False,
                include_evals=True,
                dataset_id=None,
            )
            payload = json.loads(out.getvalue())
            assert payload["mode"] == "dry_run"
            assert payload["columns_reconciled"] == 1

    def test_temporal_schedule_and_marks_failed_registration(self):
        assert "tasks_l" in MARKS_FAILED_QUEUES
        assert "tasks_xl" in MARKS_FAILED_QUEUES
        assert "model_hub.services.column_state_reconciler" in TEMPORAL_ACTIVITY_MODULES

        schedule_ids = {s.schedule_id: s for s in MODEL_HUB_SCHEDULES}
        assert "recover-stuck-dataset-columns" in schedule_ids
        sched = schedule_ids["recover-stuck-dataset-columns"]
        assert sched.activity_name == "recover_stuck_dataset_columns"
        assert sched.interval_seconds == 300
        assert sched.queue == "default"

        # Import modules to ensure decorators register all markers and workflow classes.
        import model_hub.tasks.develop_dataset  # noqa: F401
        import model_hub.views.datasets.create.file_upload  # noqa: F401
        import model_hub.views.develop_dataset  # noqa: F401
        import tfc.temporal.background_tasks.activities  # noqa: F401
        from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

        expected_marked_jobs = {
            "perform_conversion": "tasks_l",
            "process_media_uploads": "tasks_l",
            "process_media_batch": "tasks_l",
            "process_huggingface_dataset_activity": "tasks_l",
            "create_synthetic_dataset": "tasks_xl",
            "generate_new_rows": "tasks_xl",
            "generate_new_columns": "tasks_xl",
        }
        for job_name, expected_queue in expected_marked_jobs.items():
            info = _ACTIVITY_REGISTRY[job_name]
            assert info["queue"] == expected_queue, job_name
            assert info["workflow_class"] is MarksFailedTaskWorkflow, job_name
            assert marker_activity(job_name) is not None, job_name


class TestProducerFixContracts:
    def test_active_file_processing_statuses_includes_retrying(self):
        assert _ACTIVE_FILE_PROCESSING_STATUSES == ACTIVE_FILE_IMPORT_STATUSES
        assert "retrying" in _ACTIVE_FILE_PROCESSING_STATUSES
        assert StatusType.RUNNING.value in ACTIVE_COLUMN_STATUSES
        assert StatusType.UPLOADING.value in ACTIVE_COLUMN_STATUSES

    def test_resolve_owned_status_column_ids_handles_str_uuids(self):
        col1_id = uuid.uuid4()
        col2_id = uuid.uuid4()
        cols = [
            SimpleNamespace(id=col1_id, name="a", status=StatusType.RUNNING.value),
            SimpleNamespace(id=col2_id, name="b", status=StatusType.COMPLETED.value),
        ]
        # Temporal JSON serializes UUIDs as strings.
        resolved = _resolve_owned_status_column_ids(cols, [str(col1_id)], set())
        assert resolved == [col1_id]

    def test_get_dataset_status_zero_cells_distinguishes_completed_running_failed(self):
        view = GetDatasetTableView()
        healthy_ds = SimpleNamespace(
            dataset_config={},
            synthetic_dataset_config=None,
            status=StatusType.COMPLETED.value,
        )
        assert view._get_dataset_status(healthy_ds, all_cells=[]) == {
            "dataset_status": DatasetStatus.COMPLETED.value
        }

        importing_ds = SimpleNamespace(
            dataset_config={"file_processing_status": "retrying"},
            synthetic_dataset_config=None,
            status=StatusType.COMPLETED.value,
        )
        assert view._get_dataset_status(importing_ds, all_cells=[]) == {
            "dataset_status": DatasetStatus.RUNNING.value
        }

        failed_ds = SimpleNamespace(
            dataset_config={"file_processing_status": "failed"},
            synthetic_dataset_config=None,
            status=StatusType.COMPLETED.value,
        )
        assert view._get_dataset_status(failed_ds, all_cells=[]) == {
            "dataset_status": DatasetStatus.FAILED.value
        }

    def test_perform_conversion_guards_none_dataset_config_and_settles_on_error(self):
        col_id = uuid.uuid4()
        fake_dataset = SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            dataset_config=None,
        )
        fake_col = SimpleNamespace(
            id=col_id,
            dataset=fake_dataset,
            dataset_id=fake_dataset.id,
            data_type=DataTypeChoices.TEXT.value,
            status=StatusType.RUNNING.value,
            metadata={},
            save=MagicMock(),
        )
        with (
            patch(
                "model_hub.views.develop_dataset.get_object_or_404",
                return_value=fake_col,
            ),
            patch(
                "model_hub.views.develop_dataset.Cell.objects.filter",
                return_value=[],
            ),
            patch(
                "model_hub.views.develop_dataset.DatatypeConverter.convert",
                side_effect=RuntimeError("conversion boom"),
            ),
            patch(
                "model_hub.views.develop_dataset._settle_failed_column_conversion"
            ) as mock_settle,
        ):
            with pytest.raises(RuntimeError, match="conversion boom"):
                perform_conversion._original_func(col_id, DataTypeChoices.INTEGER.value)

        mock_settle.assert_called_once_with(col_id, "conversion boom")
        assert not hasattr(fake_col, "error_message")
