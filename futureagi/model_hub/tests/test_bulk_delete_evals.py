import uuid
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.models.choices import StatusType
from model_hub.views.bulk_delete_evals import BulkDeleteEvalsView
from model_hub.views.prompt_template import PromptTemplateViewSet


def _make_user(org_id=None):
    org = SimpleNamespace(id=org_id or uuid.uuid4())
    return SimpleNamespace(
        id=uuid.uuid4(),
        is_authenticated=True,
        organization=org,
    ), org


class TestBulkDeleteEvalsView:
    """Unit tests for BulkDeleteEvalsView (single-request batched delete)."""

    def test_bulk_delete_multiple_evals_in_one_request(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)
        eval_b = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {"eval_ids": [str(eval_a.id), str(eval_b.id)], "delete_column": True},
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a, eval_b]
        mock_update = MagicMock(return_value=2)

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.bulk_delete_evals.Column.objects.filter",
                return_value=[],
            ),
            patch(
                "model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter"
            ) as mock_uem_filter,
        ):
            mock_uem_filter.return_value.update = mock_update
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["deleted_ids"] == [str(eval_a.id), str(eval_b.id)]
        assert result["failed"] == []
        mock_uem_filter.assert_called_once_with(id__in=[eval_a.id, eval_b.id])
        mock_update.assert_called_once()
        assert mock_update.call_args.kwargs["deleted"] is True

    def test_bulk_delete_partial_failure_reports_missing_ids(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)
        missing_id = uuid.uuid4()

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {
                "eval_ids": [str(eval_a.id), str(missing_id)],
                "delete_column": True,
            },
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.bulk_delete_evals.Column.objects.filter",
                return_value=[],
            ),
            patch(
                "model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter"
            ) as mock_uem_filter,
        ):
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["deleted_ids"] == [str(eval_a.id)]
        assert result["failed"] == [{"id": str(missing_id), "error": "Eval not found"}]
        mock_uem_filter.assert_called_once_with(id__in=[eval_a.id])

    def test_bulk_delete_hide_from_sidebar_when_delete_column_false(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {"eval_ids": [str(eval_a.id)], "delete_column": False},
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]
        mock_update = MagicMock(return_value=1)

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter"
            ) as mock_uem_filter,
        ):
            mock_uem_filter.return_value.update = mock_update
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_200_OK
        mock_update.assert_called_once_with(show_in_sidebar=False)

    def test_bulk_delete_experiment_rejects_deleting_last_eval(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        experiment_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {
                "eval_ids": [str(eval_a.id)],
                "delete_column": True,
                "experiment_id": str(experiment_id),
            },
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]
        mock_exp = MagicMock()
        mock_exp.user_eval_template_ids.filter.return_value.count.side_effect = [1, 1]

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.bulk_delete_evals.ExperimentsTable.objects.filter"
            ) as mock_exp_filter,
        ):
            locked_qs = mock_exp_filter.return_value.select_for_update.return_value
            locked_qs.first.return_value = mock_exp
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "last evaluation" in str(response.data["result"]).lower()
        mock_exp_filter.return_value.select_for_update.assert_called_once_with(
            of=("self",)
        )

    def test_bulk_delete_empty_eval_ids_rejected(self):
        factory = APIRequestFactory()
        user, _ = _make_user()
        dataset_id = uuid.uuid4()

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {"eval_ids": []},
            format="json",
        )
        force_authenticate(request, user=user)

        response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_bulk_delete_running_eval_cancels_runner(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.RUNNING.value)

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {"eval_ids": [str(eval_a.id)], "delete_column": True},
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]
        events = []
        on_commit_callbacks = []

        depth = 0

        @contextmanager
        def fake_atomic():
            nonlocal depth
            is_outer = depth == 0
            depth += 1
            events.append("atomic_enter" if is_outer else "savepoint_enter")
            try:
                yield
            except Exception:
                events.append("atomic_rollback" if is_outer else "savepoint_rollback")
                raise
            finally:
                depth -= 1
            events.append("atomic_exit" if is_outer else "savepoint_exit")
            if is_outer:
                for callback in on_commit_callbacks:
                    callback()

        def record_mark_stopped(*args, **kwargs):
            events.append("mark_stopped")

        def record_cancel(*args, **kwargs):
            events.append("request_cancel")

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                side_effect=fake_atomic,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.on_commit",
                side_effect=on_commit_callbacks.append,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.Column.objects.filter",
                return_value=[],
            ),
            patch("model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter"),
            patch("tfc.utils.distributed_state.evaluation_tracker") as mock_tracker,
            patch(
                "model_hub.utils.eval_cell_status.mark_eval_cells_stopped",
                side_effect=record_mark_stopped,
            ) as mock_mark_stopped,
        ):
            mock_tracker.request_cancel.side_effect = record_cancel
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_200_OK
        mock_tracker.request_cancel.assert_called_once_with(
            eval_a.id, reason="eval_deleted"
        )
        mock_mark_stopped.assert_called_once()
        assert events == [
            "atomic_enter",
            "savepoint_enter",
            "mark_stopped",
            "savepoint_exit",
            "atomic_exit",
            "request_cancel",
        ]

    def test_bulk_delete_rollback_skips_deferred_runner_cancel(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.RUNNING.value)

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {"eval_ids": [str(eval_a.id)], "delete_column": True},
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]
        events = []
        on_commit_callbacks = []

        depth = 0

        @contextmanager
        def fake_atomic():
            nonlocal depth
            is_outer = depth == 0
            depth += 1
            events.append("atomic_enter" if is_outer else "savepoint_enter")
            try:
                yield
            except Exception:
                events.append("atomic_rollback" if is_outer else "savepoint_rollback")
                raise
            finally:
                depth -= 1
            events.append("atomic_exit" if is_outer else "savepoint_exit")
            if is_outer:
                for callback in on_commit_callbacks:
                    callback()

        def record_mark_stopped(*args, **kwargs):
            events.append("mark_stopped")

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                side_effect=fake_atomic,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.on_commit",
                side_effect=on_commit_callbacks.append,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.Column.objects.filter",
                return_value=[],
            ),
            patch(
                "model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter",
                side_effect=RuntimeError("db write failed"),
            ),
            patch("tfc.utils.distributed_state.evaluation_tracker") as mock_tracker,
            patch(
                "model_hub.utils.eval_cell_status.mark_eval_cells_stopped",
                side_effect=record_mark_stopped,
            ) as mock_mark_stopped,
        ):
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_mark_stopped.assert_called_once()
        mock_tracker.request_cancel.assert_not_called()
        assert on_commit_callbacks == []
        assert events == [
            "atomic_enter",
            "savepoint_enter",
            "mark_stopped",
            "savepoint_exit",
            "atomic_rollback",
        ]

    def test_bulk_delete_experiment_columns_enforces_org_and_workspace_scope(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        workspace_id = uuid.uuid4()
        experiment_id = uuid.uuid4()
        dataset = SimpleNamespace(
            id=dataset_id, organization=org, workspace_id=workspace_id
        )
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {
                "eval_ids": [str(eval_a.id)],
                "delete_column": True,
                "experiment_id": str(experiment_id),
            },
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]
        mock_exp = MagicMock()
        mock_exp.user_eval_template_ids.filter.return_value.count.side_effect = [2, 1]
        mock_col_qs = MagicMock()
        mock_col_qs.filter.return_value = []

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.ExperimentsTable.objects.filter"
            ) as mock_exp_filter,
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.bulk_delete_evals.Column.objects.select_related",
                return_value=mock_col_qs,
            ),
            patch("model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter"),
        ):
            locked_qs = mock_exp_filter.return_value.select_for_update.return_value
            locked_qs.first.return_value = mock_exp
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_200_OK
        mock_exp_filter.assert_called_once_with(
            Q(dataset_id=dataset_id) | Q(snapshot_dataset_id=dataset_id),
            id=experiment_id,
        )
        mock_exp_filter.return_value.select_for_update.assert_called_once_with(
            of=("self",)
        )
        _, filter_kwargs = mock_col_qs.filter.call_args
        assert filter_kwargs["deleted"] is False
        assert filter_kwargs["dataset__organization"] is org
        assert filter_kwargs["dataset__workspace_id"] == workspace_id

    def test_bulk_delete_experiment_locks_row_and_counts_matched_experiment_evals(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        dataset_id = uuid.uuid4()
        experiment_id = uuid.uuid4()
        dataset = SimpleNamespace(id=dataset_id, organization=org)
        eval_in_exp = SimpleNamespace(
            id=uuid.uuid4(), status=StatusType.COMPLETED.value
        )
        eval_outside_exp = SimpleNamespace(
            id=uuid.uuid4(), status=StatusType.COMPLETED.value
        )

        request = factory.post(
            f"/model-hub/develops/{dataset_id}/bulk_delete_user_evals/",
            {
                "eval_ids": [str(eval_in_exp.id), str(eval_outside_exp.id)],
                "delete_column": True,
                "experiment_id": str(experiment_id),
            },
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_in_exp, eval_outside_exp]
        mock_exp = MagicMock()
        mock_exp.user_eval_template_ids.filter.return_value.count.side_effect = [2, 1]
        mock_col_qs = MagicMock()
        mock_col_qs.filter.return_value = []
        events = []

        @contextmanager
        def fake_atomic():
            events.append("atomic_enter")
            yield
            events.append("atomic_exit")

        def lock_self(*, of):
            events.append(("select_for_update", of))
            locked_qs = MagicMock()
            locked_qs.first.return_value = mock_exp
            return locked_qs

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                side_effect=fake_atomic,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.ExperimentsTable.objects.filter"
            ) as mock_exp_filter,
            patch(
                "model_hub.views.bulk_delete_evals.Column.objects.select_related",
                return_value=mock_col_qs,
            ),
            patch("model_hub.views.bulk_delete_evals.UserEvalMetric.objects.filter"),
        ):
            mock_exp_filter.return_value.select_for_update.side_effect = lock_self
            response = BulkDeleteEvalsView.as_view()(request, dataset_id=dataset_id)

        assert response.status_code == status.HTTP_200_OK
        assert events == [
            "atomic_enter",
            ("select_for_update", ("self",)),
            "atomic_exit",
        ]
        assert mock_exp.user_eval_template_ids.filter.call_count == 2
        first_call, second_call = mock_exp.user_eval_template_ids.filter.call_args_list
        assert first_call.kwargs == {"deleted": False}
        assert second_call.kwargs == {
            "deleted": False,
            "id__in": [eval_in_exp.id, eval_outside_exp.id],
        }

    def test_bulk_delete_experiment_snapshot_dataset_enforces_last_eval_guard(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        snapshot_dataset_id = uuid.uuid4()
        experiment_id = uuid.uuid4()
        snapshot_dataset = SimpleNamespace(id=snapshot_dataset_id, organization=org)
        eval_a = SimpleNamespace(id=uuid.uuid4(), status=StatusType.COMPLETED.value)

        request = factory.post(
            f"/model-hub/develops/{snapshot_dataset_id}/bulk_delete_user_evals/",
            {
                "eval_ids": [str(eval_a.id)],
                "delete_column": True,
                "experiment_id": str(experiment_id),
            },
            format="json",
        )
        force_authenticate(request, user=user)

        ds_qs = MagicMock()
        ds_qs.filter.return_value.first.return_value = snapshot_dataset
        eval_qs = MagicMock()
        eval_qs.filter.return_value = [eval_a]
        mock_exp = MagicMock()
        mock_exp.user_eval_template_ids.filter.return_value.count.side_effect = [1, 1]

        with (
            patch(
                "model_hub.views.bulk_delete_evals._request_organization",
                return_value=org,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_dataset_queryset",
                return_value=ds_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals._request_scoped_user_eval_metric_queryset",
                return_value=eval_qs,
            ),
            patch(
                "model_hub.views.bulk_delete_evals.transaction.atomic",
                return_value=nullcontext(),
            ),
            patch(
                "model_hub.views.bulk_delete_evals.ExperimentsTable.objects.filter"
            ) as mock_exp_filter,
        ):
            locked_qs = mock_exp_filter.return_value.select_for_update.return_value
            locked_qs.first.return_value = mock_exp
            response = BulkDeleteEvalsView.as_view()(
                request, dataset_id=snapshot_dataset_id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "last evaluation" in str(response.data["result"]).lower()
        mock_exp_filter.assert_called_once_with(
            Q(dataset_id=snapshot_dataset_id)
            | Q(snapshot_dataset_id=snapshot_dataset_id),
            id=experiment_id,
        )
        mock_exp_filter.return_value.select_for_update.assert_called_once_with(
            of=("self",)
        )

    @pytest.mark.django_db
    def test_bulk_delete_scoped_to_own_org_and_workspace_db(
        self, auth_client, organization, workspace, user
    ):
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from model_hub.models.develop_dataset import Dataset
        from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

        other_ws = Workspace.objects.create(
            name="bulk-delete-other-ws",
            organization=organization,
            created_by=user,
            is_default=False,
        )
        other_org = Organization.objects.create(name="bulk-delete-other-org")
        other_org_ws = Workspace.objects.create(
            name="bulk-delete-other-org-ws",
            organization=other_org,
            created_by=user,
            is_default=True,
        )

        own_ds = Dataset.no_workspace_objects.create(
            name="bulk-delete-own-ds",
            organization=organization,
            workspace=workspace,
        )
        other_ws_ds = Dataset.no_workspace_objects.create(
            name="bulk-delete-other-ws-ds",
            organization=organization,
            workspace=other_ws,
        )
        other_org_ds = Dataset.no_workspace_objects.create(
            name="bulk-delete-other-org-ds",
            organization=other_org,
            workspace=other_org_ws,
        )

        own_tpl = EvalTemplate.no_workspace_objects.create(
            name="bulk-delete-own-tpl",
            organization=organization,
            workspace=workspace,
            config={"required_keys": ["output"]},
            eval_type="llm",
        )
        other_ws_tpl = EvalTemplate.no_workspace_objects.create(
            name="bulk-delete-other-ws-tpl",
            organization=organization,
            workspace=other_ws,
            config={"required_keys": ["output"]},
            eval_type="llm",
        )
        other_org_tpl = EvalTemplate.no_workspace_objects.create(
            name="bulk-delete-other-org-tpl",
            organization=other_org,
            workspace=other_org_ws,
            config={"required_keys": ["output"]},
            eval_type="llm",
        )

        own_eval = UserEvalMetric.no_workspace_objects.create(
            name="bulk-delete-own-eval",
            dataset=own_ds,
            organization=organization,
            workspace=workspace,
            template=own_tpl,
            status=StatusType.COMPLETED.value,
            config={},
        )
        other_ws_eval = UserEvalMetric.no_workspace_objects.create(
            name="bulk-delete-other-ws-eval",
            dataset=other_ws_ds,
            organization=organization,
            workspace=other_ws,
            template=other_ws_tpl,
            status=StatusType.COMPLETED.value,
            config={},
        )
        other_org_eval = UserEvalMetric.no_workspace_objects.create(
            name="bulk-delete-other-org-eval",
            dataset=other_org_ds,
            organization=other_org,
            workspace=other_org_ws,
            template=other_org_tpl,
            status=StatusType.COMPLETED.value,
            config={},
        )

        res = auth_client.post(
            f"/model-hub/develops/{own_ds.id}/bulk_delete_user_evals/",
            {
                "eval_ids": [
                    str(own_eval.id),
                    str(other_ws_eval.id),
                    str(other_org_eval.id),
                ],
                "delete_column": True,
            },
            format="json",
        )
        assert res.status_code == status.HTTP_200_OK
        result = res.data["result"]
        assert result["deleted_ids"] == [str(own_eval.id)]
        assert result["failed"] == [
            {"id": str(other_ws_eval.id), "error": "Eval not found"},
            {"id": str(other_org_eval.id), "error": "Eval not found"},
        ]

        own_eval.refresh_from_db()
        other_ws_eval.refresh_from_db()
        other_org_eval.refresh_from_db()
        assert own_eval.deleted is True
        assert other_ws_eval.deleted is False
        assert other_org_eval.deleted is False

        cross_ws_res = auth_client.post(
            f"/model-hub/develops/{other_ws_ds.id}/bulk_delete_user_evals/",
            {"eval_ids": [str(other_ws_eval.id)], "delete_column": True},
            format="json",
        )
        assert cross_ws_res.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.django_db
    def test_bulk_delete_completes_when_mark_eval_cells_stopped_hits_database_error_db(
        self, auth_client, organization, workspace
    ):
        from django.db import DatabaseError, connection

        from model_hub.models.choices import (
            CellStatus,
            DataTypeChoices,
            SourceChoices,
        )
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
        from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

        ds = Dataset.no_workspace_objects.create(
            name="bulk-delete-savepoint-ds",
            organization=organization,
            workspace=workspace,
        )
        tpl = EvalTemplate.no_workspace_objects.create(
            name="bulk-delete-savepoint-tpl",
            organization=organization,
            workspace=workspace,
            config={"required_keys": ["output"]},
            eval_type="llm",
        )
        running_eval = UserEvalMetric.no_workspace_objects.create(
            name="bulk-delete-savepoint-eval",
            dataset=ds,
            organization=organization,
            workspace=workspace,
            template=tpl,
            status=StatusType.RUNNING.value,
            config={},
        )
        col = Column.objects.create(
            name="eval-col",
            data_type=DataTypeChoices.TEXT.value,
            dataset=ds,
            source=SourceChoices.EVALUATION.value,
            source_id=str(running_eval.id),
        )
        row = Row.objects.create(dataset=ds, order=0)
        Cell.objects.create(
            dataset=ds,
            column=col,
            row=row,
            status=CellStatus.RUNNING.value,
        )

        def fail_cell_write(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
            raise DatabaseError("simulated cell write error")

        with (
            patch(
                "model_hub.utils.eval_cell_status.Cell.objects.bulk_update",
                side_effect=fail_cell_write,
            ) as mock_bulk_update,
            patch("tfc.utils.distributed_state.evaluation_tracker"),
        ):
            res = auth_client.post(
                f"/model-hub/develops/{ds.id}/bulk_delete_user_evals/",
                {"eval_ids": [str(running_eval.id)], "delete_column": True},
                format="json",
            )

        assert res.status_code == status.HTTP_200_OK
        assert res.data["result"]["deleted_ids"] == [str(running_eval.id)]
        assert res.data["result"]["failed"] == []
        mock_bulk_update.assert_called_once()
        running_eval.refresh_from_db()
        col.refresh_from_db()
        assert running_eval.deleted is True
        assert col.deleted is True


class TestBulkDeletePromptEvalConfigs:
    """Unit tests for PromptTemplateViewSet.bulk_delete_evaluation_configs."""

    def test_bulk_delete_prompt_eval_configs_and_partial_failure(self):
        factory = APIRequestFactory()
        user, org = _make_user()
        template_id = uuid.uuid4()
        template = SimpleNamespace(id=template_id, organization=org)
        cfg_a = uuid.uuid4()
        cfg_b = uuid.uuid4()
        missing_id = uuid.uuid4()

        request = factory.post(
            f"/model-hub/prompt-templates/{template_id}/bulk-delete-evaluation-configs/",
            {"eval_ids": [str(cfg_a), str(cfg_b), str(missing_id)]},
            format="json",
        )
        force_authenticate(request, user=user)

        view = PromptTemplateViewSet.as_view({"post": "bulk_delete_evaluation_configs"})

        mock_update = MagicMock(return_value=2)
        mock_qs = MagicMock()
        mock_qs.filter.return_value.first.return_value = template
        with (
            patch.object(PromptTemplateViewSet, "get_queryset", return_value=mock_qs),
            patch(
                "model_hub.views.prompt_template.PromptEvalConfig.objects.filter"
            ) as mock_cfg_filter,
            patch(
                "model_hub.views.prompt_template.transaction.atomic",
                return_value=nullcontext(),
            ),
        ):
            mock_cfg_filter.return_value.values_list.return_value = [cfg_a, cfg_b]
            mock_cfg_filter.return_value.update = mock_update
            response = view(request, pk=template_id)

        assert response.status_code == status.HTTP_200_OK
        result = response.data["result"]
        assert result["deleted_ids"] == [str(cfg_a), str(cfg_b)]
        assert result["failed"] == [
            {"id": str(missing_id), "error": "Evaluation configuration not found"}
        ]
        mock_update.assert_called_once()
        assert mock_update.call_args.kwargs["deleted"] is True

    def test_bulk_delete_prompt_eval_configs_uses_workspace_scoped_queryset(self):
        factory = APIRequestFactory()
        user, _ = _make_user()
        template_id = uuid.uuid4()
        request = factory.post(
            f"/model-hub/prompt-templates/{template_id}/bulk-delete-evaluation-configs/",
            {"eval_ids": [str(uuid.uuid4())]},
            format="json",
        )
        force_authenticate(request, user=user)

        view = PromptTemplateViewSet.as_view({"post": "bulk_delete_evaluation_configs"})
        mock_qs = MagicMock()
        mock_qs.filter.return_value.first.return_value = None
        with patch.object(PromptTemplateViewSet, "get_queryset", return_value=mock_qs):
            response = view(request, pk=template_id)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_qs.filter.assert_called_once_with(id=template_id)

    def test_bulk_delete_prompt_eval_configs_unexpected_error_returns_500_generic(
        self,
    ):
        factory = APIRequestFactory()
        user, org = _make_user()
        template_id = uuid.uuid4()
        template = SimpleNamespace(id=template_id, organization=org)
        request = factory.post(
            f"/model-hub/prompt-templates/{template_id}/bulk-delete-evaluation-configs/",
            {"eval_ids": [str(uuid.uuid4())]},
            format="json",
        )
        force_authenticate(request, user=user)

        view = PromptTemplateViewSet.as_view({"post": "bulk_delete_evaluation_configs"})
        mock_qs = MagicMock()
        mock_qs.filter.return_value.first.return_value = template
        with (
            patch.object(PromptTemplateViewSet, "get_queryset", return_value=mock_qs),
            patch(
                "model_hub.views.prompt_template.PromptEvalConfig.objects.filter",
                side_effect=RuntimeError("internal-db-detail-xyz"),
            ),
        ):
            response = view(request, pk=template_id)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "internal-db-detail-xyz" not in str(response.data)

    @pytest.mark.parametrize(
        "exc",
        [
            DjangoValidationError("invalid uuid"),
            ValueError("badly formed hexadecimal UUID string"),
        ],
    )
    def test_bulk_delete_prompt_eval_configs_invalid_pk_returns_404(self, exc):
        factory = APIRequestFactory()
        user, _ = _make_user()
        bad_pk = "not-a-uuid"
        request = factory.post(
            f"/model-hub/prompt-templates/{bad_pk}/bulk-delete-evaluation-configs/",
            {"eval_ids": [str(uuid.uuid4())]},
            format="json",
        )
        force_authenticate(request, user=user)

        view = PromptTemplateViewSet.as_view({"post": "bulk_delete_evaluation_configs"})
        mock_qs = MagicMock()
        mock_qs.filter.side_effect = exc
        with patch.object(PromptTemplateViewSet, "get_queryset", return_value=mock_qs):
            response = view(request, pk=bad_pk)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_qs.filter.assert_called_once_with(id=bad_pk)
