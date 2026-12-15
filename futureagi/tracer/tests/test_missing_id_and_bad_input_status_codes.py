"""Tests that missing, foreign, and malformed IDs return 404/400 without server error logs."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.http import Http404
from rest_framework.exceptions import NotFound

from accounts.views.keys import SecretKeyAPIViewSet
from model_hub.views.develop_dataset import (
    AddEmptyRowsView,
    AddStaticColumnView,
    DeleteRowView,
    EditDatasetBehaviorView,
    UpdateCellValueView,
    UpdateColumnNameView,
)
from model_hub.views.prompt_template import PromptTemplateViewSet
from tracer.views.monitor import UserAlertMonitorView
from tracer.views.project import ProjectView


def test_monitor_update_missing_returns_404_without_traceback():
    """Updating a missing or foreign alert returns 404 without logging a traceback."""
    view = UserAlertMonitorView()
    request = SimpleNamespace(data={}, user=SimpleNamespace(id=uuid4()))
    with (
        patch.object(view, "get_object", side_effect=Http404("Not found")),
        patch("tracer.views.monitor.traceback.print_exc") as mock_tb,
        patch("tracer.views.monitor.transaction.atomic"),
    ):
        response = view._update_monitor(request, partial=True)

    assert response.status_code == 404
    mock_tb.assert_not_called()


def test_monitor_details_and_bulk_delete_malformed_id_return_400():
    """Malformed alert IDs in details and bulk delete return 400 instead of 500."""
    view = UserAlertMonitorView()
    qs = MagicMock()
    qs.get.side_effect = DjangoValidationError("not a valid UUID")
    qs.filter.side_effect = DjangoValidationError("not a valid UUID")

    request = SimpleNamespace(
        query_params={},
        data={"ids": ["not-a-uuid"]},
        user=SimpleNamespace(id=uuid4()),
    )
    with (
        patch.object(view, "_base_monitor_queryset", return_value=qs),
        patch("tracer.views.monitor.logger.error") as mock_log_err,
    ):
        details_resp = view.monitor_details(request, pk="not-a-uuid")
        delete_resp = view.delete(request)

    assert details_resp.status_code == 400
    assert delete_resp.status_code == 400
    mock_log_err.assert_not_called()


def test_project_duplicate_create_and_rename_missing_status_and_logs():
    """Duplicate project create logs no exception; rename of missing project returns 404."""
    view = ProjectView()
    org = SimpleNamespace(id=uuid4())
    request = SimpleNamespace(
        method="POST",
        data={"project_id": str(uuid4()), "name": "renamed"},
        user=SimpleNamespace(id=uuid4(), organization=org),
        organization=org,
        workspace=None,
    )
    view.request = request

    serializer = MagicMock()
    serializer.is_valid.return_value = True
    serializer.validated_data = {"name": "dup-project", "trace_type": "observe"}
    serializer.save.side_effect = IntegrityError("duplicate key")

    with (
        patch.object(view, "get_serializer", return_value=serializer),
        patch("tracer.views.project.logger.exception") as mock_exc,
    ):
        create_resp = view.create(request)

    assert create_resp.status_code == 400
    mock_exc.assert_not_called()

    with patch.object(view, "_get_project_in_scope", return_value=None):
        rename_resp = view.update_project_name(request)

    assert rename_resp.status_code == 404


def test_secret_keys_invalid_pagination_returns_400_without_traceback():
    """Non-numeric or non-positive page_size on get_secret_keys returns 400 with no traceback."""
    view = SecretKeyAPIViewSet()
    org = SimpleNamespace(id=uuid4())
    for query_params in (
        {"page_size": "0"},
        {"page_size": "-5"},
        {"page_size": "abc"},
        {"page_number": "-1"},
    ):
        request = SimpleNamespace(
            query_params=query_params,
            user=SimpleNamespace(id=uuid4(), organization=org),
            organization=org,
        )
        view.request = request
        with patch("accounts.views.keys.traceback.print_exc") as mock_tb:
            response = view.get_secret_keys(request)
        assert response.status_code == 400
        mock_tb.assert_not_called()


@pytest.mark.parametrize(
    ("view_cls", "http_method", "method_name", "payload"),
    [
        (
            AddStaticColumnView,
            "POST",
            "post",
            {"new_column_name": "col", "column_type": "text"},
        ),
        (
            DeleteRowView,
            "DELETE",
            "delete",
            {"row_ids": [str(uuid4())]},
        ),
        (
            AddEmptyRowsView,
            "POST",
            "post",
            {"num_rows": 1},
        ),
        (
            UpdateColumnNameView,
            "PUT",
            "put",
            {"new_column_name": "col"},
        ),
        (
            EditDatasetBehaviorView,
            "PUT",
            "put",
            {"dataset_name": "ds"},
        ),
        (
            UpdateCellValueView,
            "POST",
            "post",
            {"row_id": str(uuid4()), "column_id": str(uuid4()), "new_value": "val"},
        ),
    ],
)
def test_dataset_views_propagate_http404_instead_of_500(
    view_cls, http_method, method_name, payload
):
    """Dataset write endpoints return or propagate 404 instead of 500."""
    view = view_cls()
    org = SimpleNamespace(id=uuid4())
    request = SimpleNamespace(
        method=http_method,
        data=payload,
        user=SimpleNamespace(id=uuid4(), organization=org, is_authenticated=False),
        organization=org,
        workspace=None,
    )
    with (
        patch("model_hub.views.develop_dataset.transaction.atomic"),
        patch(
            "model_hub.views.develop_dataset.get_object_or_404",
            side_effect=Http404("Dataset not found"),
        ),
        patch(
            "model_hub.views.develop_dataset.Cell.objects.get",
            side_effect=Http404("Cell not found"),
        ),
        patch(
            "model_hub.views.develop_dataset._request_dataset_queryset",
            return_value=MagicMock(
                **{
                    "filter.return_value.values_list.return_value.first.return_value": None,
                }
            ),
        ),
        patch("model_hub.views.develop_dataset.logger.exception") as mock_exc,
    ):
        if view_cls is UpdateCellValueView:
            resp = getattr(view, method_name)(
                request, dataset_id=uuid4(), column_id=uuid4()
            )
            assert resp.status_code == 404
        else:
            with pytest.raises(Http404):
                getattr(view, method_name)(
                    request, dataset_id=uuid4(), column_id=uuid4()
                )
    mock_exc.assert_not_called()


def test_prompt_template_actions_propagate_404_and_handle_malformed_bulk_delete():
    """Prompt template detail/list actions propagate 404/NotFound; malformed bulk_delete returns 400."""
    view = PromptTemplateViewSet()
    org = SimpleNamespace(id=uuid4())
    get_request = SimpleNamespace(
        method="GET",
        data={},
        query_params={},
        GET={},
        headers={},
        user=SimpleNamespace(id=uuid4(), organization=org),
        organization=org,
    )
    post_request = SimpleNamespace(
        method="POST",
        data={"ids": ["not-a-uuid"], "prompt_folder_id": str(uuid4())},
        query_params={},
        GET={},
        headers={},
        user=SimpleNamespace(id=uuid4(), organization=org),
        organization=org,
    )
    view.request = get_request

    with (
        patch.object(view, "get_object", side_effect=Http404("Not found")),
        patch("model_hub.views.prompt_template.logger.exception") as mock_exc,
    ):
        with pytest.raises(Http404):
            view.versions(get_request, pk=str(uuid4()))
        with pytest.raises(Http404):
            view.save_prompt_folder(post_request, pk=str(uuid4()))
    mock_exc.assert_not_called()

    with (
        patch.object(view, "get_queryset", return_value=MagicMock()),
        patch.object(view, "filter_queryset", return_value=MagicMock()),
        patch.object(view, "paginate_queryset", side_effect=NotFound("Invalid page.")),
        patch("model_hub.views.prompt_template.logger.exception") as mock_exc,
    ):
        with pytest.raises(NotFound):
            view.list(get_request)
    mock_exc.assert_not_called()

    view.request = post_request
    with (
        patch(
            "model_hub.views.prompt_template.PromptTemplate.objects.filter",
            side_effect=DjangoValidationError("not a valid UUID"),
        ),
        patch("model_hub.views.prompt_template.logger.exception") as mock_exc,
    ):
        resp = view.bulk_delete(post_request)
    assert resp.status_code == 400
    mock_exc.assert_not_called()
