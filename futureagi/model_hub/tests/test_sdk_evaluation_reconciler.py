"""Tests for the lost SDK evaluation reconciler."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from model_hub.tasks import sdk_evaluation_reconciler as reconciler
from tfc.temporal.evaluations.types import EVALUATION_ACTIVITY_TIMEOUT


@pytest.fixture(autouse=True)
def _keep_test_connection():
    """The activity closes old DB connections on entry and exit, as a worker
    must. Inside the test transaction that closes the test's own connection,
    so every later query fails with 'the connection is closed'."""
    with (
        patch("tfc.temporal.drop_in.decorator.close_old_connections"),
        patch.object(reconciler, "close_old_connections"),
    ):
        yield


@pytest.fixture
def eval_template(db):
    from model_hub.models.evals_metric import EvalTemplate

    return EvalTemplate.objects.create(
        name="Reconciler Eval Template",
        description="template for reconciler tests",
        eval_id=999002,
        eval_tags=["test"],
        config={"eval_type_id": "TestEval", "required_keys": ["input"]},
        owner="system",
        organization=None,
    )


def _make_evaluation(user, organization, eval_template, status, age):
    from model_hub.models.evaluation import Evaluation

    evaluation = Evaluation.objects.create(
        user=user,
        organization=organization,
        eval_template=eval_template,
        input_data={"input": "x"},
        status=status,
    )
    Evaluation.objects.filter(id=evaluation.id).update(created_at=timezone.now() - age)
    return evaluation


@pytest.mark.django_db
class TestReconcilePendingEvaluations:
    def test_old_pending_without_workflow_is_failed(
        self, user, organization, eval_template
    ):
        from model_hub.models.evaluation import StatusChoices

        old = _make_evaluation(
            user, organization, eval_template, StatusChoices.PENDING, timedelta(hours=1)
        )
        with patch.object(reconciler, "_workflow_state", return_value="absent"):
            reconciler.reconcile_pending_evaluations()

        old.refresh_from_db()
        assert old.status == StatusChoices.FAILED
        assert old.error_message == reconciler.RECONCILED_MESSAGE

    def test_fresh_pending_and_processing_rows_are_untouched(
        self, user, organization, eval_template
    ):
        from model_hub.models.evaluation import StatusChoices

        fresh = _make_evaluation(
            user,
            organization,
            eval_template,
            StatusChoices.PENDING,
            timedelta(minutes=1),
        )
        processing = _make_evaluation(
            user,
            organization,
            eval_template,
            StatusChoices.PROCESSING,
            timedelta(hours=2),
        )
        with patch.object(reconciler, "_workflow_state", return_value="absent"):
            reconciler.reconcile_pending_evaluations()

        fresh.refresh_from_db()
        processing.refresh_from_db()
        assert fresh.status == StatusChoices.PENDING
        assert processing.status == StatusChoices.PROCESSING

    @pytest.mark.parametrize("state", ["running", "unknown"])
    def test_old_pending_with_live_or_unknown_workflow_is_untouched(
        self, user, organization, eval_template, state
    ):
        from model_hub.models.evaluation import StatusChoices

        old = _make_evaluation(
            user, organization, eval_template, StatusChoices.PENDING, timedelta(hours=1)
        )
        with patch.object(reconciler, "_workflow_state", return_value=state):
            reconciler.reconcile_pending_evaluations()

        old.refresh_from_db()
        assert old.status == StatusChoices.PENDING
        assert not old.error_message

    def test_temporal_client_error_leaves_old_pending_row(
        self, user, organization, eval_template
    ):
        import asyncio

        from model_hub.models.evaluation import StatusChoices

        old = _make_evaluation(
            user, organization, eval_template, StatusChoices.PENDING, timedelta(hours=1)
        )
        with (
            patch(
                "tfc.temporal.common.client.get_client",
                side_effect=RuntimeError("temporal unreachable"),
            ),
            patch(
                "tfc.temporal.common.client._run_async_in_sync_context",
                side_effect=lambda fn: asyncio.run(fn()),
            ),
        ):
            reconciler.reconcile_pending_evaluations()

        old.refresh_from_db()
        assert old.status == StatusChoices.PENDING

    def test_row_in_other_workspace_is_failed_under_workspace_context(
        self, user, organization, eval_template
    ):
        from accounts.models.workspace import Workspace
        from model_hub.models.evaluation import Evaluation, StatusChoices

        row_ws = Workspace.objects.create(
            name="row-ws", organization=organization, is_default=False, created_by=user
        )
        other_ws = Workspace.objects.create(
            name="ctx-ws", organization=organization, is_default=False, created_by=user
        )
        old = _make_evaluation(
            user, organization, eval_template, StatusChoices.PENDING, timedelta(hours=1)
        )
        Evaluation.no_workspace_objects.filter(id=old.id).update(workspace=row_ws)

        with (
            patch.object(reconciler, "_workflow_state", return_value="absent"),
            patch("tfc.utils.base_model.get_current_workspace", return_value=other_ws),
        ):
            reconciler.reconcile_pending_evaluations()

        assert (
            Evaluation.no_workspace_objects.get(id=old.id).status
            == StatusChoices.FAILED
        )


STALE_CLAIM = reconciler.PROCESSING_EVALUATION_THRESHOLD + timedelta(minutes=1)


@pytest.mark.django_db
class TestReconcileProcessingEvaluations:
    @pytest.fixture
    def make_processing(self, user, organization, eval_template):
        from model_hub.models.evaluation import Evaluation, StatusChoices

        def make(claim_age, **fields):
            row = _make_evaluation(
                user,
                organization,
                eval_template,
                StatusChoices.PROCESSING,
                timedelta(days=3),
            )
            Evaluation.no_workspace_objects.filter(id=row.id).update(
                updated_at=timezone.now() - claim_age, **fields
            )
            return row

        return make

    def test_stale_processing_without_workflow_is_failed(self, make_processing):
        from model_hub.models.evaluation import StatusChoices

        row = make_processing(STALE_CLAIM)
        with patch.object(reconciler, "_workflow_state", return_value="absent"):
            result = reconciler.reconcile_pending_evaluations()

        assert result == {"candidates": 1, "marked_failed": 1}
        row.refresh_from_db()
        assert row.status == StatusChoices.FAILED
        assert row.error_message == reconciler.RECONCILED_PROCESSING_MESSAGE

    @pytest.mark.parametrize("state", ["running", "unknown"])
    def test_stale_processing_with_live_or_unknown_workflow_is_untouched(
        self, make_processing, state
    ):
        from model_hub.models.evaluation import StatusChoices

        row = make_processing(STALE_CLAIM)
        with patch.object(reconciler, "_workflow_state", return_value=state):
            reconciler.reconcile_pending_evaluations()

        row.refresh_from_db()
        assert row.status == StatusChoices.PROCESSING
        assert not row.error_message

    def test_a_claim_an_attempt_may_still_hold_is_untouched(self, make_processing):
        """A batched evaluation has no workflow of its own, so a lookup finds
        none while it runs."""
        from model_hub.models.evaluation import StatusChoices

        row = make_processing(EVALUATION_ACTIVITY_TIMEOUT)
        with patch.object(
            reconciler, "_workflow_state", return_value="absent"
        ) as lookup:
            reconciler.reconcile_pending_evaluations()

        lookup.assert_not_called()
        row.refresh_from_db()
        assert row.status == StatusChoices.PROCESSING

    def test_a_dataset_run_is_untouched(self, make_processing):
        from model_hub.models.evaluation import StatusChoices

        row = make_processing(STALE_CLAIM, data={"jury_dataset_run": True})
        with patch.object(reconciler, "_workflow_state", return_value="absent"):
            reconciler.reconcile_pending_evaluations()

        row.refresh_from_db()
        assert row.status == StatusChoices.PROCESSING

    @pytest.mark.parametrize("progress", ["completed", "claimed again"])
    def test_progress_during_the_lookup_is_kept(self, make_processing, progress):
        from model_hub.models.evaluation import Evaluation, StatusChoices

        row = make_processing(STALE_CLAIM)
        status = (
            StatusChoices.COMPLETED
            if progress == "completed"
            else StatusChoices.PROCESSING
        )

        def lookup(evaluation_id):
            Evaluation.no_workspace_objects.filter(id=evaluation_id).update(
                status=status, updated_at=timezone.now()
            )
            return "absent"

        with patch.object(reconciler, "_workflow_state", side_effect=lookup):
            result = reconciler.reconcile_pending_evaluations()

        assert result == {"candidates": 1, "marked_failed": 0}
        row.refresh_from_db()
        assert row.status == status
        assert not row.error_message


def test_reconciler_runs_every_five_minutes_as_a_registered_activity():
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS
    from tfc.temporal.schedules import ALL_SCHEDULES

    task = reconciler.reconcile_pending_evaluations
    (config,) = [
        schedule
        for schedule in ALL_SCHEDULES
        if schedule.schedule_id == "reconcile-pending-evaluations"
    ]
    assert config.activity_name == task._activity_name
    assert config.interval_seconds == 300
    assert config.queue == "default"
    assert task._metadata["queue"] == "default"
    modules = registry.TEMPORAL_ACTIVITY_MODULES
    assert "model_hub.tasks.sdk_evaluation_reconciler" in modules
    default_activities = registry.get_activities_for_queue("default")
    assert _ACTIVITY_WRAPPERS[task.name] in default_activities
