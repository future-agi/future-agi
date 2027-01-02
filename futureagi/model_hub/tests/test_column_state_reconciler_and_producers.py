"""Unit tests for Track A: stuck-column reconciler, copy sanitization, and producer lifecycle fixes.

All tests in this module are pure / mocked unit tests requiring no database or Docker.
"""

from __future__ import annotations

import json
import uuid
from contextlib import nullcontext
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
    _eval_columns_for_metric,
    _is_synthetic_generation_active,
    _probe_column_workflow_state,
    _settle_running_cells,
    _settle_stuck_eval_cells,
    _tracked_workflow_id,
    _value_infos_with_reason,
    reconcile_dataset_columns,
    reconcile_stuck_columns_batch,
    reconcile_stuck_eval_metrics,
    sanitize_copied_cell_status,
    sanitize_copied_column_status,
    sanitize_copied_dataset_config,
)
from model_hub.services.file_import_state import ACTIVE_FILE_IMPORT_STATUSES
from model_hub.services.file_media_dispatch import (
    MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY,
    MEDIA_BATCH_COUNT_KEY,
    MEDIA_BATCH_WORKFLOW_IDS_KEY,
    MEDIA_DISPATCHED_CELL_IDS_KEY,
    _settle_expired_media_columns,
    dispatch_import_media,
    refresh_media_dispatch,
)
from model_hub.utils.synthetic_task_manager import SyntheticTaskManager
from model_hub.views.datasets.create.file_upload import (
    _fail_running_media_cells,
    _media_activity_will_retry,
    mark_media_uploads_failed,
    process_media_batch,
    process_media_uploads,
)
from model_hub.views.develop_dataset import (
    _ACTIVE_FILE_PROCESSING_STATUSES,
    GetDatasetTableView,
    _settle_failed_column_conversion,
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
    metadata=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        source=source,
        data_type=data_type,
        status=status,
        updated_at=updated_at,
        metadata=metadata if metadata is not None else {},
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
            MEDIA_BATCH_WORKFLOW_IDS_KEY: ["wf-batch-1"],
            MEDIA_BATCH_COUNT_KEY: 1,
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
        # 3h old without verified terminal workflow ID is protected (< 13h queue ceiling).
        queued_col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=3),
        )
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=queued_col,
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
        ) == (None, None, None)

        col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - STALE_OTHERS_THRESHOLD - timedelta(minutes=5),
        )
        # All 20 cells stuck running past 13h -> FAILED + cell_target=ERROR
        target_col, target_cell, cutoff = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=20,
            stats={
                "total_cells": 20,
                "running_cells": 20,
                "pass_cells": 0,
                "error_cells": 0,
                "latest_cell_updated_at": now
                - STALE_OTHERS_THRESHOLD
                - timedelta(hours=1),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert target_col == StatusType.FAILED.value
        assert target_cell == CellStatus.ERROR.value
        assert cutoff == now - STALE_OTHERS_THRESHOLD

        # 5 pass + 15 stuck running past 13h -> PARTIAL_COMPLETED + cell_target=ERROR
        target_col, target_cell, _ = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=col,
            total_rows=20,
            stats={
                "total_cells": 20,
                "running_cells": 15,
                "pass_cells": 5,
                "error_cells": 0,
                "latest_cell_updated_at": now
                - STALE_OTHERS_THRESHOLD
                - timedelta(hours=1),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        )
        assert target_col == StatusType.PARTIAL_COMPLETED.value
        assert target_cell == CellStatus.ERROR.value

    def test_markov_zero_cell_others_columns_heal_after_stale_threshold(self):
        now = timezone.now()
        empty_stats = {
            "total_cells": 0,
            "running_cells": 0,
            "pass_cells": 0,
            "error_cells": 0,
            "latest_cell_updated_at": None,
        }
        # 4h old without terminal workflow verification is protected (< 13h).
        recent_col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=4),
        )
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=recent_col,
            total_rows=50,
            stats=empty_stats,
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
        ) == (None, None, None)

        col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - STALE_OTHERS_THRESHOLD - timedelta(hours=1),
        )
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

    def test_dynamic_and_annotation_columns_require_13h_quiet_window(self):
        now = timezone.now()
        col_recent = _col(
            source=SourceChoices.PYTHON_CODE.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=12),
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
                "latest_cell_updated_at": now - timedelta(hours=12),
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
                "latest_cell_updated_at": now
                - STALE_DYNAMIC_THRESHOLD
                - timedelta(hours=1),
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

    def test_workflow_state_protects_live_long_jobs_and_accelerates_terminal_jobs(self):
        now = timezone.now()
        # Live Temporal workflow is NEVER reconciled even after 20 hours.
        very_old_col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(hours=20),
        )
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=very_old_col,
            total_rows=10,
            stats={
                "total_cells": 10,
                "running_cells": 10,
                "pass_cells": 0,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(hours=20),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
            workflow_state="running",
        ) == (None, None, None)

        # Confirmed terminal Temporal workflow heals after 5m grace instead of 13h.
        recent_col = _col(
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            updated_at=now - timedelta(minutes=10),
        )
        target_col, target_cell, cutoff = _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=recent_col,
            total_rows=10,
            stats={
                "total_cells": 10,
                "running_cells": 10,
                "pass_cells": 0,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(minutes=10),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
            workflow_state="terminal",
        )
        assert target_col == StatusType.FAILED.value
        assert target_cell == CellStatus.ERROR.value
        assert cutoff == now - COMPLETE_OTHERS_GRACE

        # Unknown workflow state (e.g. Temporal outage) falls back to 13h ceiling.
        assert _decide_column_transition(
            dataset_source=DatasetSourceChoices.BUILD.value,
            column=recent_col,
            total_rows=10,
            stats={
                "total_cells": 10,
                "running_cells": 10,
                "pass_cells": 0,
                "error_cells": 0,
                "latest_cell_updated_at": now - timedelta(minutes=10),
            },
            now=now,
            file_import_active=False,
            synthetic_active=False,
            media_dispatch_pending=False,
            workflow_state="unknown",
        ) == (None, None, None)

    def test_probe_column_workflow_state_handles_recorded_workflow_ids(self):
        now = timezone.now()
        conv_col = _col(
            updated_at=now - timedelta(minutes=10),
            metadata={"conversion_workflow_id": "wf-conv-1"},
        )
        hf_col = _col(
            updated_at=now - timedelta(minutes=10),
            metadata={"active_workflow_id": "wf-hf-1"},
        )
        media_col = _col(
            data_type=DataTypeChoices.IMAGE.value,
            updated_at=now - timedelta(minutes=10),
        )
        ds = SimpleNamespace(
            dataset_config={"file_media_dispatch_workflow_id": "wf-media-1"}
        )
        assert _tracked_workflow_id(conv_col, ds) == "wf-conv-1"
        assert _tracked_workflow_id(hf_col, ds) == "wf-hf-1"
        assert _tracked_workflow_id(media_col, ds) == "wf-media-1"

        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="running",
        ):
            assert _probe_column_workflow_state(conv_col, ds, now) == "running"

        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="failed",
        ):
            assert _probe_column_workflow_state(conv_col, ds, now) == "terminal"

        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value=None,
        ):
            assert _probe_column_workflow_state(conv_col, ds, now) == "unknown"

        fresh_col = _col(
            updated_at=now - timedelta(seconds=30),
            metadata={"conversion_workflow_id": "wf-conv-fresh"},
        )
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="not_found",
        ):
            assert _probe_column_workflow_state(fresh_col, ds, now) == "running"
            assert _probe_column_workflow_state(conv_col, ds, now) == "terminal"

    def test_probe_media_workflow_never_treats_coordinator_completion_alone_as_terminal(
        self,
    ):
        now = timezone.now()
        media_col = _col(
            data_type=DataTypeChoices.IMAGE.value,
            updated_at=now - timedelta(minutes=10),
        )

        # 1. Coordinator completed, but child batch workflow IDs are missing -> "unknown" (13h fallback).
        ds_coord_only = SimpleNamespace(
            dataset_config={"file_media_dispatch_workflow_id": "wf-coord-1"}
        )
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="completed",
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_coord_only, now) == "unknown"
            )

        # 2. Coordinator completed, 2 batches expected, only 1 ID recorded -> "unknown".
        ds_partial_ids = SimpleNamespace(
            dataset_config={
                "file_media_dispatch_workflow_id": "wf-coord-1",
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                MEDIA_BATCH_WORKFLOW_IDS_KEY: ["wf-b1"],
                MEDIA_BATCH_COUNT_KEY: 2,
            }
        )
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="completed",
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_partial_ids, now)
                == "unknown"
            )

        # 3. Coordinator completed, batch 1 completed, batch 2 still queued/running -> "running".
        ds_two_batches = SimpleNamespace(
            dataset_config={
                "file_media_dispatch_workflow_id": "wf-coord-1",
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                MEDIA_BATCH_WORKFLOW_IDS_KEY: ["wf-b1", "wf-b2"],
                MEDIA_BATCH_COUNT_KEY: 2,
            }
        )
        status_map = {
            "wf-coord-1": "completed",
            "wf-b1": "completed",
            "wf-b2": "running",
        }
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            side_effect=lambda wf_id: status_map[wf_id],
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_two_batches, now)
                == "running"
            )

        # 4. Coordinator completed, batch 1 failed, batch 2 Temporal unavailable (None) -> "unknown".
        status_map_err = {
            "wf-coord-1": "completed",
            "wf-b1": "failed",
            "wf-b2": None,
        }
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            side_effect=lambda wf_id: status_map_err[wf_id],
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_two_batches, now)
                == "unknown"
            )

        # 5. Coordinator completed AND ALL child batches terminal -> "terminal".
        status_map_done = {
            "wf-coord-1": "completed",
            "wf-b1": "completed",
            "wf-b2": "failed",
        }
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            side_effect=lambda wf_id: status_map_done[wf_id],
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_two_batches, now)
                == "terminal"
            )

        # 6. Child batch returning "not_found" (even past 2m grace) -> "unknown" (never 5m fast-fail).
        status_map_not_found = {
            "wf-coord-1": "completed",
            "wf-b1": "completed",
            "wf-b2": "not_found",
        }
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            side_effect=lambda wf_id: status_map_not_found[wf_id],
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_two_batches, now)
                == "unknown"
            )

        # 7. Coordinator failed with unknown (None), missing owner, or positive batch_count -> "unknown".
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="failed",
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_coord_only, now) == "unknown"
            )
            ds_failed_positive_count = SimpleNamespace(
                dataset_config={
                    "file_media_dispatch_workflow_id": "wf-coord-1",
                    MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                    MEDIA_BATCH_COUNT_KEY: 2,
                }
            )
            assert (
                _probe_column_workflow_state(media_col, ds_failed_positive_count, now)
                == "unknown"
            )
            # Missing coordinator ownership key MUST return "unknown" even with count == 0.
            ds_failed_zero_without_owner = SimpleNamespace(
                dataset_config={
                    "file_media_dispatch_workflow_id": "wf-coord-1",
                    MEDIA_BATCH_COUNT_KEY: 0,
                    MEDIA_BATCH_WORKFLOW_IDS_KEY: [],
                }
            )
            assert (
                _probe_column_workflow_state(
                    media_col, ds_failed_zero_without_owner, now
                )
                == "unknown"
            )
            # Only explicitly confirmed matching coordinator + expected_batch_count == 0 -> "terminal".
            ds_failed_zero_batches = SimpleNamespace(
                dataset_config={
                    "file_media_dispatch_workflow_id": "wf-coord-1",
                    MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                    MEDIA_BATCH_COUNT_KEY: 0,
                    MEDIA_BATCH_WORKFLOW_IDS_KEY: [],
                }
            )
            assert (
                _probe_column_workflow_state(media_col, ds_failed_zero_batches, now)
                == "terminal"
            )

        # 8. Stale batch metadata from an older coordinator workflow or missing dispatch ID -> "unknown".
        ds_mismatched_coord = SimpleNamespace(
            dataset_config={
                "file_media_dispatch_workflow_id": "wf-coord-new",
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-old",
                MEDIA_BATCH_WORKFLOW_IDS_KEY: ["wf-b1"],
                MEDIA_BATCH_COUNT_KEY: 1,
            }
        )
        ds_missing_dispatch_id = SimpleNamespace(
            dataset_config={
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                MEDIA_BATCH_COUNT_KEY: 0,
                MEDIA_BATCH_WORKFLOW_IDS_KEY: [],
            }
        )
        with patch(
            "model_hub.services.column_state_reconciler._describe_import_workflow_status",
            return_value="completed",
        ):
            assert (
                _probe_column_workflow_state(media_col, ds_mismatched_coord, now)
                == "unknown"
            )
            assert (
                _probe_column_workflow_state(media_col, ds_missing_dispatch_id, now)
                == "unknown"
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

    def test_synthetic_activity_guard_fails_closed_on_cache_error_even_for_old_dataset(
        self,
    ):
        now = timezone.now()
        ancient_ds = SimpleNamespace(
            id=uuid.uuid4(),
            synthetic_dataset_config={"num_rows": 10},
            updated_at=now - timedelta(days=30),
        )
        with patch(
            "model_hub.services.column_state_reconciler.SyntheticTaskManager"
        ) as mgr_cls:
            mgr_cls.return_value.get_task_info.side_effect = ConnectionError(
                "redis down"
            )
            assert _is_synthetic_generation_active(ancient_ds, now) is True
            mgr_cls.return_value.get_task_info.assert_called_once_with(
                str(ancient_ds.id), raise_on_error=True
            )

        with patch(
            "model_hub.utils.synthetic_task_manager.cache.get",
            side_effect=RuntimeError("cache unreachable"),
        ):
            assert SyntheticTaskManager().get_task_info("ds-1") is None
            with pytest.raises(RuntimeError, match="cache unreachable"):
                SyntheticTaskManager().get_task_info("ds-1", raise_on_error=True)

    def test_reconcile_stuck_eval_metrics_skips_when_redis_unreachable(self):
        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=False,
            ),
            patch(
                "tfc.utils.distributed_state.evaluation_tracker.is_reachable",
                return_value=False,
            ),
        ):
            result = reconcile_stuck_eval_metrics(dry_run=False)
        assert result == {
            "evals_scanned": 0,
            "evals_reconciled": 0,
            "eval_cells_updated": 0,
        }

    def test_reconcile_stuck_eval_metrics_fails_closed_on_strict_redis_error(self):
        metric = SimpleNamespace(
            id=uuid.uuid4(),
            pk=uuid.uuid4(),
            dataset_id=uuid.uuid4(),
            source_id=None,
            organization_id=uuid.uuid4(),
            status=StatusType.RUNNING.value,
        )
        qs = MagicMock()
        qs.filter.return_value = qs
        qs.order_by.return_value = qs
        qs.__getitem__.return_value = [metric]

        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=False,
            ),
            patch(
                "tfc.utils.distributed_state.evaluation_tracker.is_reachable",
                return_value=True,
            ),
            patch(
                "tfc.utils.distributed_state.evaluation_tracker.get_running_info",
                side_effect=RuntimeError("redis timeout"),
            ) as mock_strict_info,
            patch(
                "model_hub.services.column_state_reconciler.UserEvalMetric.no_workspace_objects.using",
                return_value=qs,
            ),
            patch(
                "model_hub.tasks.user_evaluation._fail_running_eval_cells"
            ) as mock_fail_cells,
        ):
            result = reconcile_stuck_eval_metrics(dry_run=False)

        assert result == {
            "evals_scanned": 1,
            "evals_reconciled": 0,
            "eval_cells_updated": 0,
        }
        mock_strict_info.assert_called_once_with(metric.id, strict=True)
        mock_fail_cells.assert_not_called()

    def test_eval_columns_for_metric_includes_linked_snapshot_dataset(self):
        ds_id = uuid.uuid4()
        snap_id = uuid.uuid4()
        exp_id = uuid.uuid4()
        metric = SimpleNamespace(
            id=uuid.uuid4(),
            dataset_id=ds_id,
            source_id=str(exp_id),
            organization_id=uuid.uuid4(),
        )
        exp_qs = MagicMock()
        exp_qs.filter.return_value = exp_qs
        exp_qs.values_list.return_value = [(exp_id, snap_id)]

        col_qs = MagicMock()
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.values_list.return_value = [uuid.uuid4()]

        with (
            patch(
                "model_hub.services.column_state_reconciler.ExperimentsTable.no_workspace_objects.using",
                return_value=exp_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
        ):
            col_ids = _eval_columns_for_metric(metric)

        assert len(col_ids) == 1
        filter_kwargs = col_qs.filter.call_args.kwargs
        assert filter_kwargs["dataset_id__in"] == {ds_id, snap_id}

    def test_reconcilers_skip_writes_on_read_only_transaction(self):
        ds = SimpleNamespace(
            id=uuid.uuid4(),
            source=DatasetSourceChoices.BUILD.value,
            dataset_config={},
            synthetic_dataset_config=None,
        )
        col = _col(status=StatusType.RUNNING.value)
        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=True,
            ),
            patch(
                "model_hub.services.column_state_reconciler._reconcile_single_column"
            ) as mock_single,
        ):
            res_ds = reconcile_dataset_columns(ds, columns=[col], dry_run=False)
            res_eval = reconcile_stuck_eval_metrics(dry_run=False)
            res_batch = reconcile_stuck_columns_batch(apply=True)

        assert res_ds["columns_reconciled"] == 0
        assert res_eval["evals_reconciled"] == 0
        assert res_batch["datasets_scanned"] == 0
        mock_single.assert_not_called()

    def test_settle_running_cells_skips_concurrently_completed_or_fresh_cells(self):
        now = timezone.now()
        cutoff = now - timedelta(hours=13)
        stale_cell = SimpleNamespace(
            id=uuid.uuid4(),
            status=CellStatus.RUNNING.value,
            value_infos=json.dumps({"note": "processing", "document_name": "a.pdf"}),
            updated_at=now - timedelta(hours=14),
        )
        concurrent_pass_cell = SimpleNamespace(
            id=uuid.uuid4(),
            status=CellStatus.PASS.value,
            value_infos={},
            updated_at=now - timedelta(hours=14),
        )
        fresh_running_cell = SimpleNamespace(
            id=uuid.uuid4(),
            status=CellStatus.RUNNING.value,
            value_infos={},
            updated_at=now - timedelta(minutes=2),
        )
        batch_qs = MagicMock()
        batch_qs.select_for_update.return_value = batch_qs
        batch_qs.filter.return_value = batch_qs
        batch_qs.order_by.return_value = batch_qs
        only_qs = MagicMock()
        only_qs.__getitem__.side_effect = [
            [stale_cell, concurrent_pass_cell, fresh_running_cell],
            [],
        ]
        batch_qs.only.return_value = only_qs

        with patch(
            "model_hub.services.column_state_reconciler.Cell.no_workspace_objects.using",
            return_value=batch_qs,
        ):
            updated = _settle_running_cells(
                uuid.uuid4(),
                target_status=CellStatus.ERROR.value,
                now=now,
                updated_before=cutoff,
                reason=INTERRUPTED_CELL_REASON,
            )

        assert updated == 1
        batch_qs.bulk_update.assert_called_once()
        updated_cells = batch_qs.bulk_update.call_args.args[0]
        assert updated_cells == [stale_cell]
        assert stale_cell.status == CellStatus.ERROR.value
        assert stale_cell.value_infos == {
            "document_name": "a.pdf",
            "reason": INTERRUPTED_CELL_REASON,
        }
        assert concurrent_pass_cell.status == CellStatus.PASS.value
        assert fresh_running_cell.status == CellStatus.RUNNING.value

    def test_reconcile_stuck_columns_batch_orders_by_dataset_id_before_distinct(self):
        col_qs = MagicMock()
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.values_list.return_value = col_qs
        distinct_qs = MagicMock()
        distinct_qs.__getitem__.return_value = []
        col_qs.distinct.return_value = distinct_qs

        ds_qs = MagicMock()
        ds_qs.filter.return_value = ds_qs
        ds_qs.order_by.return_value = []

        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=False,
            ),
            patch(
                "model_hub.services.column_state_reconciler._read_batch_cursor",
                return_value=None,
            ),
            patch("model_hub.services.column_state_reconciler._write_batch_cursor"),
            patch(
                "model_hub.services.column_state_reconciler.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
        ):
            reconcile_stuck_columns_batch(apply=True, include_evals=False)

        col_qs.order_by.assert_called_once_with("dataset_id")
        col_qs.values_list.assert_called_once_with("dataset_id", flat=True)
        col_qs.distinct.assert_called_once_with()

    def test_reconcile_stuck_columns_batch_advances_cursor_and_wraps_without_starvation(
        self,
    ):
        ds1, ds2, ds3 = sorted([uuid.uuid4(), uuid.uuid4(), uuid.uuid4()], key=str)

        # Pass 1: batch_size=2 returns [ds1, ds2] and persists cursor=str(ds2).
        col_qs_1 = MagicMock()
        col_qs_1.filter.return_value = col_qs_1
        col_qs_1.order_by.return_value = col_qs_1
        col_qs_1.values_list.return_value = col_qs_1
        dist_1 = MagicMock()
        dist_1.__getitem__.return_value = [ds1, ds2]
        col_qs_1.distinct.return_value = dist_1

        ds_qs = MagicMock()
        ds_qs.filter.return_value = ds_qs
        ds_qs.order_by.return_value = []

        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=False,
            ),
            patch(
                "model_hub.services.column_state_reconciler._read_batch_cursor",
                return_value=None,
            ),
            patch(
                "model_hub.services.column_state_reconciler._write_batch_cursor"
            ) as mock_write_1,
            patch(
                "model_hub.services.column_state_reconciler.Column.no_workspace_objects.using",
                return_value=col_qs_1,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
        ):
            reconcile_stuck_columns_batch(batch_size=2, apply=True, include_evals=False)

        mock_write_1.assert_called_once_with(str(ds2))

        # Pass 2: reads cursor=str(ds2), queries dataset_id__gt=str(ds2) -> [ds3],
        # wraps around with dataset_id__lte=str(ds2) -> [ds1], persists cursor=str(ds1).
        gt_qs = MagicMock()
        gt_qs.order_by.return_value = gt_qs
        gt_qs.values_list.return_value = gt_qs
        gt_dist = MagicMock()
        gt_dist.__getitem__.return_value = [ds3]
        gt_qs.distinct.return_value = gt_dist

        lte_qs = MagicMock()
        lte_qs.order_by.return_value = lte_qs
        lte_qs.values_list.return_value = lte_qs
        lte_dist = MagicMock()
        lte_dist.__getitem__.return_value = [ds1]
        lte_qs.distinct.return_value = lte_dist

        base_qs = MagicMock()
        base_qs.filter.side_effect = [gt_qs, lte_qs]
        using_qs = MagicMock()
        using_qs.filter.return_value = base_qs

        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=False,
            ),
            patch(
                "model_hub.services.column_state_reconciler._read_batch_cursor",
                return_value=str(ds2),
            ),
            patch(
                "model_hub.services.column_state_reconciler._write_batch_cursor"
            ) as mock_write_2,
            patch(
                "model_hub.services.column_state_reconciler.Column.no_workspace_objects.using",
                return_value=using_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
        ):
            reconcile_stuck_columns_batch(batch_size=2, apply=True, include_evals=False)

        assert base_qs.filter.call_args_list[0].kwargs == {"dataset_id__gt": str(ds2)}
        assert base_qs.filter.call_args_list[1].kwargs == {"dataset_id__lte": str(ds2)}
        mock_write_2.assert_called_once_with(str(ds1))

    def test_settle_stuck_eval_cells_locks_rechecks_status_freshness_and_preserves_score(
        self,
    ):
        now = timezone.now()
        cutoff = now - timedelta(hours=2)
        eval_col_id = uuid.uuid4()
        reason_col_id = uuid.uuid4()

        stale_eval = SimpleNamespace(
            id=uuid.uuid4(),
            column_id=eval_col_id,
            status=CellStatus.RUNNING.value,
            value="0.85",
            value_infos=json.dumps({"prior_score": "0.85"}),
            updated_at=now - timedelta(hours=3),
        )
        stale_reason = SimpleNamespace(
            id=uuid.uuid4(),
            column_id=reason_col_id,
            status=CellStatus.RUNNING.value,
            value="",
            value_infos={},
            updated_at=now - timedelta(hours=3),
        )
        concurrent_pass = SimpleNamespace(
            id=uuid.uuid4(),
            column_id=eval_col_id,
            status=CellStatus.PASS.value,
            value="1.0",
            value_infos={},
            updated_at=now - timedelta(hours=3),
        )
        fresh_running = SimpleNamespace(
            id=uuid.uuid4(),
            column_id=eval_col_id,
            status=CellStatus.RUNNING.value,
            value=None,
            value_infos={},
            updated_at=now - timedelta(minutes=5),
        )

        batch_qs = MagicMock()
        batch_qs.select_for_update.return_value = batch_qs
        batch_qs.filter.return_value = batch_qs
        batch_qs.order_by.return_value = batch_qs
        only_qs = MagicMock()
        only_qs.__getitem__.side_effect = [
            [stale_eval, stale_reason, concurrent_pass, fresh_running],
            [],
        ]
        batch_qs.only.return_value = only_qs

        with patch(
            "model_hub.services.column_state_reconciler.Cell.no_workspace_objects.using",
            return_value=batch_qs,
        ):
            updated = _settle_stuck_eval_cells(
                [eval_col_id],
                [reason_col_id],
                now=now,
                cutoff=cutoff,
                message=INTERRUPTED_CELL_REASON,
            )

        assert updated == 2
        updated_cells = batch_qs.bulk_update.call_args.args[0]
        assert updated_cells == [stale_eval, stale_reason]
        assert stale_eval.status == CellStatus.ERROR.value
        assert stale_reason.status == CellStatus.ERROR.value
        assert stale_reason.value == INTERRUPTED_CELL_REASON
        assert concurrent_pass.status == CellStatus.PASS.value
        assert fresh_running.status == CellStatus.RUNNING.value

    def test_reconcile_stuck_eval_metrics_skips_terminalizing_if_running_cells_remain(
        self,
    ):
        now = timezone.now()
        ds_id = uuid.uuid4()
        col_id = uuid.uuid4()
        metric = SimpleNamespace(
            id=uuid.uuid4(),
            pk=uuid.uuid4(),
            dataset_id=ds_id,
            source_id=None,
            organization_id=uuid.uuid4(),
            status=StatusType.RUNNING.value,
        )
        metric_qs = MagicMock()
        metric_qs.filter.return_value = metric_qs
        metric_qs.order_by.return_value = metric_qs
        metric_qs.select_for_update.return_value = metric_qs
        metric_qs.__getitem__.return_value = [metric]
        metric_qs.first.return_value = metric

        ds_qs = MagicMock()
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.filter.return_value = ds_qs
        ds_qs.order_by.return_value = ds_qs
        ds_qs.values_list.return_value = [ds_id]

        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.only.return_value = [
            SimpleNamespace(
                id=col_id,
                source=SourceChoices.EVALUATION.value,
                status=StatusType.RUNNING.value,
            )
        ]

        # Exists checks: 1) pre-lock freshness -> False, 2) locked freshness -> False,
        # 3) post-settle remaining RUNNING check -> True (fresh cell still RUNNING!).
        cell_qs = MagicMock()
        cell_qs.filter.return_value = cell_qs
        cell_qs.exists.side_effect = [False, False, True]

        with (
            patch(
                "model_hub.services.column_state_reconciler._is_read_only_transaction",
                return_value=False,
            ),
            patch(
                "model_hub.services.column_state_reconciler.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "tfc.utils.distributed_state.evaluation_tracker.is_reachable",
                return_value=True,
            ),
            patch(
                "tfc.utils.distributed_state.evaluation_tracker.get_running_info",
                return_value=None,
            ),
            patch(
                "model_hub.services.column_state_reconciler._eval_columns_for_metric",
                return_value=[col_id],
            ),
            patch(
                "model_hub.services.column_state_reconciler._eval_target_dataset_ids",
                return_value=[ds_id],
            ),
            patch(
                "model_hub.services.column_state_reconciler.UserEvalMetric.no_workspace_objects.using",
                return_value=metric_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler.Cell.no_workspace_objects.using",
                return_value=cell_qs,
            ),
            patch(
                "model_hub.services.column_state_reconciler._settle_stuck_eval_cells",
                return_value=2,
            ),
        ):
            res = reconcile_stuck_eval_metrics(dry_run=False, now=now)

        assert res == {
            "evals_scanned": 1,
            "evals_reconciled": 0,
            "eval_cells_updated": 2,
        }
        metric_qs.update.assert_not_called()
        col_qs.update.assert_not_called()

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
        conv_id = "conv-123"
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
            metadata={"conversion_id": conv_id},
            save=MagicMock(),
        )
        ds_qs = MagicMock()
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.filter.return_value = ds_qs
        ds_qs.first.return_value = fake_dataset

        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.first.return_value = fake_col

        cell_lock_qs = MagicMock()
        cell_lock_qs.select_for_update.return_value = cell_lock_qs
        cell_lock_qs.filter.return_value = cell_lock_qs
        cell_lock_qs.order_by.return_value = cell_lock_qs
        cell_lock_qs.values_list.return_value = []

        cell_read_qs = MagicMock()
        cell_read_qs.filter.return_value = cell_read_qs
        cell_read_qs.order_by.return_value = []

        with (
            patch(
                "model_hub.views.develop_dataset.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.get_object_or_404",
                return_value=fake_col,
            ),
            patch(
                "model_hub.views.develop_dataset.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Cell.no_workspace_objects.using",
                return_value=cell_lock_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Cell.objects.using",
                return_value=cell_read_qs,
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
                perform_conversion._original_func(
                    col_id, DataTypeChoices.INTEGER.value, conv_id
                )

        mock_settle.assert_called_once_with(
            col_id, "conversion boom", conversion_id=conv_id
        )
        assert not hasattr(fake_col, "error_message")

    def test_perform_conversion_fences_on_mismatched_conversion_id(self):
        col_id = uuid.uuid4()
        fake_dataset = SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            dataset_config={},
        )
        fake_col = SimpleNamespace(
            id=col_id,
            dataset=fake_dataset,
            dataset_id=fake_dataset.id,
            data_type=DataTypeChoices.TEXT.value,
            status=StatusType.RUNNING.value,
            metadata={"conversion_id": "newer-conv"},
            save=MagicMock(),
        )
        ds_qs = MagicMock()
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.filter.return_value = ds_qs
        ds_qs.first.return_value = fake_dataset

        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.first.return_value = fake_col

        with (
            patch(
                "model_hub.views.develop_dataset.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.get_object_or_404",
                return_value=fake_col,
            ),
            patch(
                "model_hub.views.develop_dataset.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.DatatypeConverter.convert"
            ) as mock_convert,
            patch(
                "model_hub.views.develop_dataset._settle_failed_column_conversion"
            ) as mock_settle,
        ):
            perform_conversion._original_func(
                col_id, DataTypeChoices.INTEGER.value, "stale-conv"
            )

        mock_convert.assert_not_called()
        fake_col.save.assert_not_called()
        mock_settle.assert_not_called()

    def test_settle_failed_column_conversion_fences_on_conversion_id_and_status(self):
        col_id = uuid.uuid4()
        ds_id = uuid.uuid4()
        for locked_col in (
            SimpleNamespace(
                id=col_id,
                status=StatusType.RUNNING.value,
                metadata={"conversion_id": "newer-conv"},
            ),
            SimpleNamespace(
                id=col_id,
                status=StatusType.COMPLETED.value,
                metadata={"conversion_id": "stale-conv"},
            ),
        ):
            col_qs = MagicMock()
            col_qs.filter.return_value = col_qs
            col_qs.values_list.return_value = col_qs
            col_qs.select_for_update.return_value = col_qs
            col_qs.order_by.return_value = col_qs
            col_qs.first.side_effect = [ds_id, locked_col]

            ds_qs = MagicMock()
            ds_qs.select_for_update.return_value = ds_qs
            ds_qs.filter.return_value = ds_qs
            ds_qs.first.return_value = SimpleNamespace(id=ds_id)

            cell_qs = MagicMock()
            with (
                patch(
                    "model_hub.views.develop_dataset.force_primary",
                    return_value=nullcontext(),
                ),
                patch(
                    "model_hub.views.develop_dataset.transaction.atomic",
                    return_value=nullcontext(),
                ),
                patch(
                    "model_hub.views.develop_dataset.Column.no_workspace_objects.using",
                    return_value=col_qs,
                ),
                patch(
                    "model_hub.views.develop_dataset.Dataset.no_workspace_objects.using",
                    return_value=ds_qs,
                ),
                patch(
                    "model_hub.views.develop_dataset.Cell.no_workspace_objects.using",
                    return_value=cell_qs,
                ),
            ):
                _settle_failed_column_conversion(
                    col_id, "boom", conversion_id="stale-conv"
                )

            col_qs.update.assert_not_called()
            cell_qs.select_for_update.assert_not_called()

    def test_media_activity_will_retry_matches_four_total_attempts(self):
        with (
            patch("temporalio.activity.in_activity", return_value=False),
        ):
            assert _media_activity_will_retry(max_retries=3) is False

        for attempt, expected in ((1, True), (2, True), (3, True), (4, False)):
            with (
                patch("temporalio.activity.in_activity", return_value=True),
                patch(
                    "temporalio.activity.info",
                    return_value=SimpleNamespace(attempt=attempt),
                ),
            ):
                assert _media_activity_will_retry(max_retries=3) is expected

    def test_conversion_fencing_rejects_none_token_when_v2_conversion_is_active(self):
        col_id = uuid.uuid4()
        ds_id = uuid.uuid4()
        fake_dataset = SimpleNamespace(
            id=ds_id,
            organization_id=uuid.uuid4(),
            dataset_config={},
        )
        active_v2_col = SimpleNamespace(
            id=col_id,
            dataset=fake_dataset,
            dataset_id=ds_id,
            data_type=DataTypeChoices.TEXT.value,
            status=StatusType.RUNNING.value,
            metadata={"conversion_id": "v2-active-token"},
            save=MagicMock(),
        )
        ds_qs = MagicMock()
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.filter.return_value = ds_qs
        ds_qs.first.return_value = fake_dataset

        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.first.return_value = active_v2_col

        with (
            patch(
                "model_hub.views.develop_dataset.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.get_object_or_404",
                return_value=active_v2_col,
            ),
            patch(
                "model_hub.views.develop_dataset.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.DatatypeConverter.convert"
            ) as mock_convert,
        ):
            # Legacy 2-arg (conversion_id=None) must NOT run over an active v2 conversion.
            perform_conversion._original_func(
                col_id, DataTypeChoices.INTEGER.value, None
            )

        mock_convert.assert_not_called()
        active_v2_col.save.assert_not_called()

        # And _settle_failed_column_conversion with conversion_id=None must NOT clobber v2.
        settle_col_qs = MagicMock()
        settle_col_qs.filter.return_value = settle_col_qs
        settle_col_qs.values_list.return_value = settle_col_qs
        settle_col_qs.select_for_update.return_value = settle_col_qs
        settle_col_qs.order_by.return_value = settle_col_qs
        settle_col_qs.first.side_effect = [ds_id, active_v2_col]
        cell_qs = MagicMock()
        with (
            patch(
                "model_hub.views.develop_dataset.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.develop_dataset.Column.no_workspace_objects.using",
                return_value=settle_col_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.develop_dataset.Cell.no_workspace_objects.using",
                return_value=cell_qs,
            ),
        ):
            _settle_failed_column_conversion(col_id, "stale err", conversion_id=None)

        settle_col_qs.update.assert_not_called()
        cell_qs.select_for_update.assert_not_called()

    def test_refresh_media_dispatch_skips_locking_on_read_only_transaction(self):
        ds = SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=uuid.uuid4(),
            dataset_config={"file_media_dispatch_status": "pending"},
        )
        with (
            patch(
                "model_hub.services.file_media_dispatch._is_read_only_transaction",
                return_value=True,
            ),
            patch("model_hub.services.file_media_dispatch._locked") as mock_locked,
        ):
            result = refresh_media_dispatch(ds)

        assert result == {"file_media_dispatch_status": "pending"}
        mock_locked.assert_not_called()

    def test_settle_expired_media_columns_protects_fresh_running_cells(self):
        now = timezone.now()
        cutoff = now - timedelta(minutes=5)
        col = SimpleNamespace(
            id=uuid.uuid4(),
            status=StatusType.RUNNING.value,
            data_type=DataTypeChoices.IMAGE.value,
        )
        stale_cell = SimpleNamespace(
            id=uuid.uuid4(),
            status=CellStatus.RUNNING.value,
            value_infos=json.dumps({"note": "queued"}),
            updated_at=now - timedelta(hours=25),
        )
        fresh_cell = SimpleNamespace(
            id=uuid.uuid4(),
            status=CellStatus.RUNNING.value,
            value_infos=json.dumps({"note": "fresh"}),
            updated_at=now - timedelta(seconds=10),
        )
        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = [col]

        cell_qs = MagicMock()
        cell_qs.select_for_update.return_value = cell_qs
        cell_qs.filter.return_value = cell_qs
        cell_qs.order_by.return_value = cell_qs
        cell_qs.only.return_value = [stale_cell, fresh_cell]
        # Remaining RUNNING cell check returns True -> column must NOT be terminalized.
        cell_qs.exists.return_value = True

        ds = SimpleNamespace(id=uuid.uuid4())
        with (
            patch(
                "model_hub.services.file_media_dispatch.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.services.file_media_dispatch.Cell.no_workspace_objects.using",
                return_value=cell_qs,
            ),
        ):
            _settle_expired_media_columns(ds, updated_before=cutoff)

        updated_cells = cell_qs.bulk_update.call_args.args[0]
        assert updated_cells == [stale_cell]
        assert stale_cell.status == CellStatus.ERROR.value
        assert fresh_cell.status == CellStatus.RUNNING.value
        col_qs.update.assert_not_called()

    def test_process_media_uploads_uses_keyset_pagination_and_persists_batch_ids_on_error(
        self,
    ):
        ds_id = uuid.uuid4()
        cell_ids = sorted([uuid.uuid4() for _ in range(45)], key=str)

        first_chunk_vl = MagicMock()
        first_chunk_vl.__getitem__.return_value = cell_ids[:40]
        second_chunk_vl = MagicMock()
        second_chunk_vl.__getitem__.return_value = cell_ids[40:]
        third_chunk_vl = MagicMock()
        third_chunk_vl.__getitem__.return_value = []

        second_chunk_qs = MagicMock()
        second_chunk_qs.values_list.return_value = second_chunk_vl
        third_chunk_qs = MagicMock()
        third_chunk_qs.values_list.return_value = third_chunk_vl

        cells_qs = MagicMock()
        cells_qs.filter.return_value = cells_qs
        base_ordered_qs = MagicMock()
        base_ordered_qs.count.return_value = len(cell_ids)
        base_ordered_qs.values_list.return_value = first_chunk_vl
        base_ordered_qs.filter.side_effect = [second_chunk_qs, third_chunk_qs]
        cells_qs.order_by.return_value = base_ordered_qs

        locked_ds = SimpleNamespace(
            id=ds_id,
            dataset_config={"file_media_dispatch_workflow_id": "wf-coord"},
            save=MagicMock(),
        )
        ds_qs = MagicMock()
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.filter.return_value = ds_qs
        ds_qs.first.return_value = locked_ds

        with (
            patch("model_hub.views.datasets.create.file_upload.close_old_connections"),
            patch(
                "model_hub.views.datasets.create.file_upload.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload._current_temporal_workflow_id",
                return_value="wf-coord",
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Cell.no_workspace_objects.using",
                return_value=cells_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.process_media_batch.delay",
                side_effect=[
                    SimpleNamespace(id="wf-batch-1"),
                    RuntimeError("dispatch failed on batch 2"),
                ],
            ),
        ):
            with pytest.raises(RuntimeError, match="dispatch failed on batch 2"):
                process_media_uploads._original_func(str(ds_id))

        base_ordered_qs.filter.assert_called_once_with(id__gt=cell_ids[39])
        # Pre-dispatch tracking recorded batch 1 AND batch 2 BEFORE .delay(), so even
        # when batch 2's .delay() fails/times out, batch 2's cells stay protected and
        # expected_batch_count (2) exceeds returned batch_workflow_ids (1).
        assert locked_ds.dataset_config[MEDIA_BATCH_WORKFLOW_IDS_KEY] == ["wf-batch-1"]
        assert locked_ds.dataset_config[MEDIA_BATCH_COUNT_KEY] == 2
        assert (
            locked_ds.dataset_config[MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY]
            == "wf-coord"
        )
        assert locked_ds.dataset_config[MEDIA_DISPATCHED_CELL_IDS_KEY] == [
            str(cid) for cid in cell_ids
        ]
        assert locked_ds.save.call_count == 3

    def test_dispatch_import_media_clears_stale_batch_tracking_before_schedule_and_preserves_fast_coordinator(
        self,
    ):
        ds_id = uuid.uuid4()
        org_id = uuid.uuid4()
        ds = SimpleNamespace(
            id=ds_id,
            organization_id=org_id,
            created_at=timezone.now(),
            dataset_config={
                "file_media_dispatch_status": "pending",
                "file_media_dispatch_retrigger_count": 1,
                "file_media_dispatch_workflow_id": "wf-old-coord",
                MEDIA_BATCH_WORKFLOW_IDS_KEY: ["wf-old-b1"],
                MEDIA_BATCH_COUNT_KEY: 1,
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-old-coord",
            },
            save=MagicMock(),
        )
        seen_before_schedule: dict = {}

        def fast_schedule(_dataset_id: str):
            seen_before_schedule.update(ds.dataset_config)
            ds.dataset_config[MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY] = "wf-new-coord"
            ds.dataset_config[MEDIA_BATCH_WORKFLOW_IDS_KEY] = ["wf-new-b1", "wf-new-b2"]
            ds.dataset_config[MEDIA_BATCH_COUNT_KEY] = 2
            return SimpleNamespace(id="wf-new-coord")

        with (
            patch(
                "model_hub.services.file_media_dispatch.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.services.file_media_dispatch._locked",
                return_value=ds,
            ),
        ):
            dispatch_import_media(ds_id, org_id, fast_schedule)

        assert MEDIA_BATCH_WORKFLOW_IDS_KEY not in seen_before_schedule
        assert MEDIA_BATCH_COUNT_KEY not in seen_before_schedule
        assert "file_media_dispatch_workflow_id" not in seen_before_schedule
        assert ds.dataset_config["file_media_dispatch_status"] == "dispatched"
        assert ds.dataset_config["file_media_dispatch_workflow_id"] == "wf-new-coord"
        assert ds.dataset_config[MEDIA_BATCH_WORKFLOW_IDS_KEY] == [
            "wf-new-b1",
            "wf-new-b2",
        ]
        assert ds.dataset_config[MEDIA_BATCH_COUNT_KEY] == 2

    def test_mark_media_uploads_failed_reads_tracking_under_lock_and_fails_closed(self):
        ds_id = uuid.uuid4()
        col_id = uuid.uuid4()
        dispatched = [str(uuid.uuid4()), str(uuid.uuid4())]
        now = timezone.now()
        t_old = now - timedelta(minutes=10)

        with patch(
            "model_hub.views.datasets.create.file_upload._fail_running_media_cells"
        ) as mock_fail:
            mark_media_uploads_failed(str(ds_id))
        mock_fail.assert_called_once_with(
            str(ds_id),
            coordinator_failure_marker=True,
            reason="Media processing failed",
        )

        # 1. Ambiguous/missing coordinator ownership under lock (missing batch owner OR
        # missing dispatch workflow ID even when batch_count == 0) -> fails closed (zero updates).
        for ambiguous_cfg in (
            {
                "file_media_dispatch_workflow_id": "wf-coord-1",
                MEDIA_BATCH_COUNT_KEY: 0,
                # Missing MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY -> ambiguous!
            },
            {
                # Missing file_media_dispatch_workflow_id -> ambiguous even with batch_count=0!
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                MEDIA_BATCH_COUNT_KEY: 0,
            },
        ):
            ds_qs_ambiguous = MagicMock()
            ds_qs_ambiguous.select_for_update.return_value = ds_qs_ambiguous
            ds_qs_ambiguous.filter.return_value = ds_qs_ambiguous
            ds_qs_ambiguous.first.return_value = SimpleNamespace(
                id=ds_id,
                dataset_config=ambiguous_cfg,
            )
            col_qs_ambiguous = MagicMock()
            with (
                patch(
                    "model_hub.views.datasets.create.file_upload.force_primary",
                    return_value=nullcontext(),
                ),
                patch(
                    "model_hub.views.datasets.create.file_upload.transaction.atomic",
                    return_value=nullcontext(),
                ),
                patch(
                    "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                    return_value=ds_qs_ambiguous,
                ),
                patch(
                    "model_hub.views.datasets.create.file_upload.Column.no_workspace_objects.using",
                    return_value=col_qs_ambiguous,
                ),
                patch(
                    "model_hub.views.datasets.create.file_upload._finalize_media_columns"
                ) as mock_fin,
            ):
                _fail_running_media_cells(str(ds_id), coordinator_failure_marker=True)

            col_qs_ambiguous.select_for_update.assert_not_called()
            mock_fin.assert_not_called()

        # 2. Valid matching coordinator ownership excludes dispatched cells inside lock.
        ds_qs_valid = MagicMock()
        ds_qs_valid.select_for_update.return_value = ds_qs_valid
        ds_qs_valid.filter.return_value = ds_qs_valid
        ds_qs_valid.first.return_value = SimpleNamespace(
            id=ds_id,
            dataset_config={
                "file_media_dispatch_workflow_id": "wf-coord-1",
                MEDIA_BATCH_COORDINATOR_WORKFLOW_ID_KEY: "wf-coord-1",
                MEDIA_BATCH_COUNT_KEY: 1,
                MEDIA_DISPATCHED_CELL_IDS_KEY: dispatched,
            },
        )
        col_qs_valid = MagicMock()
        col_qs_valid.select_for_update.return_value = col_qs_valid
        col_qs_valid.filter.return_value = col_qs_valid
        col_qs_valid.order_by.return_value = col_qs_valid
        col_qs_valid.values_list.return_value = [col_id]

        unbatched_cell = SimpleNamespace(
            id=uuid.uuid4(),
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://example.com/unbatched.png",
            value_infos="{}",
            updated_at=t_old,
        )
        cell_qs_valid = MagicMock()
        cell_qs_valid.select_for_update.return_value = cell_qs_valid
        cell_qs_valid.filter.return_value = cell_qs_valid
        cell_qs_valid.exclude.return_value = cell_qs_valid
        cell_qs_valid.order_by.return_value = cell_qs_valid
        cell_qs_valid.only.return_value = [unbatched_cell]

        with (
            patch(
                "model_hub.views.datasets.create.file_upload.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                return_value=ds_qs_valid,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Column.no_workspace_objects.using",
                return_value=col_qs_valid,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Cell.no_workspace_objects.using",
                return_value=cell_qs_valid,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload._finalize_media_columns"
            ),
        ):
            _fail_running_media_cells(str(ds_id), coordinator_failure_marker=True)

        cell_qs_valid.exclude.assert_called_once_with(id__in=dispatched)
        assert cell_qs_valid.bulk_update.call_args.args[0] == [unbatched_cell]
        assert unbatched_cell.status == CellStatus.ERROR.value

    def test_fail_running_media_cells_enforces_snapshot_and_anchor_freshness(self):
        ds_id = uuid.uuid4()
        col_id = uuid.uuid4()
        now = timezone.now()
        t_old = now - timedelta(minutes=10)
        anchor = now - timedelta(minutes=5)
        c_stale_id = uuid.uuid4()
        c_edited_id = uuid.uuid4()

        stale_cell = SimpleNamespace(
            id=c_stale_id,
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://example.com/1.png",
            value_infos="{}",
            updated_at=t_old,
        )
        edited_cell = SimpleNamespace(
            id=c_edited_id,
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://user-edited.com/new.png",
            value_infos="{}",
            updated_at=now,
        )
        ds_qs = MagicMock()
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.filter.return_value = ds_qs
        ds_qs.first.return_value = SimpleNamespace(
            id=ds_id,
            dataset_config={"file_processing_completed_at": anchor.isoformat()},
        )
        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.values_list.return_value = [col_id]

        cell_qs = MagicMock()
        cell_qs.select_for_update.return_value = cell_qs
        cell_qs.filter.return_value = cell_qs
        cell_qs.order_by.return_value = cell_qs
        cell_qs.only.return_value = [stale_cell, edited_cell]

        with (
            patch(
                "model_hub.views.datasets.create.file_upload.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Cell.no_workspace_objects.using",
                return_value=cell_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload._finalize_media_columns"
            ),
        ):
            _fail_running_media_cells(
                str(ds_id),
                cell_ids=[c_stale_id, c_edited_id],
                expected_cell_state={
                    str(c_stale_id): ("https://example.com/1.png", t_old),
                    str(c_edited_id): ("https://example.com/2.png", t_old),
                },
            )

        assert cell_qs.bulk_update.call_args.args[0] == [stale_cell]
        assert stale_cell.status == CellStatus.ERROR.value
        assert edited_cell.status == CellStatus.RUNNING.value

        stale_cell_2 = SimpleNamespace(
            id=c_stale_id,
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://example.com/1.png",
            value_infos="{}",
            updated_at=t_old,
        )
        fresh_cell_2 = SimpleNamespace(
            id=c_edited_id,
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://newer-upload.com/2.png",
            value_infos="{}",
            updated_at=now,
        )
        cell_qs_2 = MagicMock()
        cell_qs_2.select_for_update.return_value = cell_qs_2
        cell_qs_2.filter.return_value = cell_qs_2
        cell_qs_2.order_by.return_value = cell_qs_2
        cell_qs_2.only.return_value = [stale_cell_2, fresh_cell_2]

        with (
            patch(
                "model_hub.views.datasets.create.file_upload.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Cell.no_workspace_objects.using",
                return_value=cell_qs_2,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload._finalize_media_columns"
            ),
        ):
            _fail_running_media_cells(
                str(ds_id),
                cell_ids=[c_stale_id, c_edited_id],
                expected_cell_state=None,
            )

        assert cell_qs_2.bulk_update.call_args.args[0] == [stale_cell_2]
        assert stale_cell_2.status == CellStatus.ERROR.value
        assert fresh_cell_2.status == CellStatus.RUNNING.value

        # 3. Missing timestamp anchor in dataset_config STILL enforces 5m freshness fallback.
        ds_qs_no_anchor = MagicMock()
        ds_qs_no_anchor.select_for_update.return_value = ds_qs_no_anchor
        ds_qs_no_anchor.filter.return_value = ds_qs_no_anchor
        ds_qs_no_anchor.first.return_value = SimpleNamespace(
            id=ds_id,
            dataset_config={},
        )
        stale_cell_3 = SimpleNamespace(
            id=c_stale_id,
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://example.com/1.png",
            value_infos="{}",
            updated_at=t_old,
        )
        fresh_cell_3 = SimpleNamespace(
            id=c_edited_id,
            column_id=col_id,
            status=CellStatus.RUNNING.value,
            value="https://fresh.com/2.png",
            value_infos="{}",
            updated_at=now,
        )
        cell_qs_3 = MagicMock()
        cell_qs_3.select_for_update.return_value = cell_qs_3
        cell_qs_3.filter.return_value = cell_qs_3
        cell_qs_3.order_by.return_value = cell_qs_3
        cell_qs_3.only.return_value = [stale_cell_3, fresh_cell_3]

        with (
            patch(
                "model_hub.views.datasets.create.file_upload.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                return_value=ds_qs_no_anchor,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Cell.no_workspace_objects.using",
                return_value=cell_qs_3,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload._finalize_media_columns"
            ),
        ):
            _fail_running_media_cells(
                str(ds_id),
                cell_ids=[c_stale_id, c_edited_id],
                expected_cell_state=None,
            )

        assert cell_qs_3.bulk_update.call_args.args[0] == [stale_cell_3]
        assert stale_cell_3.status == CellStatus.ERROR.value
        assert fresh_cell_3.status == CellStatus.RUNNING.value

    def test_process_media_batch_skips_concurrently_edited_cells_under_lock(self):
        ds_id = uuid.uuid4()
        col_id = uuid.uuid4()
        now = timezone.now()
        t_initial = now - timedelta(minutes=2)
        c_ok_id = uuid.uuid4()
        c_edited_id = uuid.uuid4()

        initial_batch = [
            SimpleNamespace(
                id=c_ok_id,
                column_id=col_id,
                column=SimpleNamespace(data_type=DataTypeChoices.IMAGE.value),
                value="https://example.com/1.png",
                value_infos="{}",
                status=CellStatus.RUNNING.value,
                updated_at=t_initial,
            ),
            SimpleNamespace(
                id=c_edited_id,
                column_id=col_id,
                column=SimpleNamespace(data_type=DataTypeChoices.IMAGE.value),
                value="https://example.com/2.png",
                value_infos="{}",
                status=CellStatus.RUNNING.value,
                updated_at=t_initial,
            ),
        ]
        locked_ok = SimpleNamespace(
            id=c_ok_id,
            column_id=col_id,
            value="https://example.com/1.png",
            value_infos="{}",
            column_metadata={},
            status=CellStatus.RUNNING.value,
            updated_at=t_initial,
        )
        # Simulates a user editing cell 2 while S3 upload was in flight.
        locked_edited = SimpleNamespace(
            id=c_edited_id,
            column_id=col_id,
            value="https://user-replacement.com/new.png",
            value_infos="{}",
            column_metadata={},
            status=CellStatus.RUNNING.value,
            updated_at=now,
        )

        read_cell_qs = MagicMock()
        read_cell_qs.filter.return_value = read_cell_qs
        read_cell_qs.select_related.return_value = read_cell_qs
        read_cell_qs.order_by.return_value = initial_batch

        lock_cell_qs = MagicMock()
        lock_cell_qs.select_for_update.return_value = lock_cell_qs
        lock_cell_qs.filter.return_value = lock_cell_qs
        lock_cell_qs.order_by.return_value = [locked_ok, locked_edited]

        bulk_cell_qs = MagicMock()

        ds_qs = MagicMock()
        ds_qs.filter.return_value = ds_qs
        ds_qs.values_list.return_value = ds_qs
        ds_qs.select_for_update.return_value = ds_qs
        ds_qs.first.side_effect = [uuid.uuid4(), SimpleNamespace(id=ds_id)]

        col_qs = MagicMock()
        col_qs.select_for_update.return_value = col_qs
        col_qs.filter.return_value = col_qs
        col_qs.order_by.return_value = col_qs
        col_qs.values_list.return_value = [col_id]

        def fake_upload(cell_data, *_args, **_kwargs):
            return {
                "cell_id": cell_data["cell_id"],
                "success": True,
                "status": CellStatus.PASS.value,
                "value": f"s3://bucket/{cell_data['cell_id']}.png",
                "value_infos": {},
                "column_metadata": {},
            }

        with (
            patch("model_hub.views.datasets.create.file_upload.close_old_connections"),
            patch(
                "model_hub.views.datasets.create.file_upload.force_primary",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.scheduled_activity",
                return_value=None,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.upload_cell_media",
                side_effect=fake_upload,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Dataset.no_workspace_objects.using",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Column.no_workspace_objects.using",
                return_value=col_qs,
            ),
            patch(
                "model_hub.views.datasets.create.file_upload.Cell.no_workspace_objects.using",
                side_effect=[read_cell_qs, lock_cell_qs, bulk_cell_qs],
            ),
            patch(
                "model_hub.views.datasets.create.file_upload._finalize_media_columns"
            ) as mock_finalize,
        ):
            process_media_batch._original_func(str(ds_id), [c_ok_id, c_edited_id])

        bulk_cell_qs.bulk_update.assert_called_once()
        updated_cells = bulk_cell_qs.bulk_update.call_args.args[0]
        assert updated_cells == [locked_ok]
        assert locked_ok.status == CellStatus.PASS.value
        assert locked_ok.value == f"s3://bucket/{c_ok_id}.png"
        assert locked_edited.value == "https://user-replacement.com/new.png"
        mock_finalize.assert_called_once_with(str(ds_id), column_ids={col_id})
