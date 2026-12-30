"""Regression tests for the canonical Instant eval row-lock order.

Canonical order:
    InstantEvalRun -> EvalTask -> EvalLogger -> InstantEvalAnswer
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

from tracer.services import instant_eval_answers as answers_service
from tracer.views import eval_task as eval_task_views


def test_forget_answers_locks_retained_run_before_deleting_answers():
    """forget_answers must lock InstantEvalRun before mutating InstantEvalAnswer."""
    events: list[str] = []
    task_id = uuid.uuid4()
    entry_id = uuid.uuid4()

    mock_cur = MagicMock()
    mock_cur.rowcount = 1

    def _record_execute(sql, _params):
        assert "DELETE FROM tracer_instant_eval_answer" in sql
        events.append("delete_answers")

    mock_cur.execute.side_effect = _record_execute
    mock_ctx = MagicMock()
    mock_ctx.__enter__.return_value = mock_cur
    mock_ctx.__exit__.return_value = False

    def _record_lock(locked_task_id):
        assert locked_task_id == task_id
        events.append("lock_retained_run")
        return True

    with (
        patch.object(answers_service.transaction, "atomic"),
        patch.object(answers_service.connection, "cursor", return_value=mock_ctx),
        patch.object(answers_service, "_lock_retained_run", side_effect=_record_lock),
    ):
        removed = answers_service.forget_answers(task_id, [entry_id])

    assert removed == 1
    assert events == ["lock_retained_run", "delete_answers"]


def test_forget_answers_skips_delete_when_run_not_retained():
    """forget_answers must not mutate answers if _lock_retained_run returns False."""
    task_id = uuid.uuid4()
    entry_id = uuid.uuid4()

    mock_cur = MagicMock()
    mock_ctx = MagicMock()
    mock_ctx.__enter__.return_value = mock_cur
    mock_ctx.__exit__.return_value = False

    with (
        patch.object(answers_service.transaction, "atomic"),
        patch.object(answers_service.connection, "cursor", return_value=mock_ctx),
        patch.object(answers_service, "_lock_retained_run", return_value=False),
    ):
        removed = answers_service.forget_answers(task_id, [entry_id])

    assert removed == 0
    mock_cur.execute.assert_not_called()


def test_eval_task_perform_destroy_follows_canonical_lock_order():
    """perform_destroy must lock InstantEvalRun -> EvalTask -> EvalLogger."""
    events: list[str] = []
    instance = MagicMock()
    instance.id = uuid.uuid4()
    instance.delete.side_effect = lambda: events.append("delete_eval_task")

    view = eval_task_views.EvalTaskView()

    with (
        patch.object(eval_task_views.transaction, "atomic"),
        patch.object(
            eval_task_views,
            "end_instant_runs",
            side_effect=lambda _ids: events.append("end_instant_runs"),
        ),
        patch.object(
            eval_task_views.EvalTaskLogger.objects,
            "filter",
            return_value=MagicMock(),
        ),
        patch.object(
            eval_task_views.EvalLogger.objects,
            "filter",
            return_value=MagicMock(),
        ),
        patch.object(
            eval_task_views,
            "soft_delete_eval_results",
            side_effect=lambda _qs: events.append("soft_delete_eval_results"),
        ),
    ):
        eval_task_views.EvalTaskView.perform_destroy.__wrapped__(view, instance)

    assert events == [
        "end_instant_runs",
        "delete_eval_task",
        "soft_delete_eval_results",
    ]
