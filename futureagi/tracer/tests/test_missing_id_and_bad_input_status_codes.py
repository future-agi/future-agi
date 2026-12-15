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
        rename_fn = getattr(
            view.update_project_name, "__wrapped__", view.update_project_name
        )
        rename_resp = (
            rename_fn(view, request)
            if rename_fn is not view.update_project_name
            else view.update_project_name(request)
        )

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
    ("view_cls", "method_name"),
    [
        (AddStaticColumnView, "post"),
        (DeleteRowView, "delete"),
        (AddEmptyRowsView, "post"),
        (UpdateColumnNameView, "put"),
        (EditDatasetBehaviorView, "put"),
    ],
)
def test_dataset_views_propagate_http404_instead_of_500(view_cls, method_name):
    """Dataset write endpoints let Http404 propagate instead of converting it to 500."""
    view = view_cls()
    payload = {
        "column_name": "col",
        "new_column_name": "col",
        "column_type": "text",
        "source": "static",
        "num_rows": 1,
        "row_ids": [str(uuid4())],
    }
    request = SimpleNamespace(
        data=payload,
        validated_data=payload,
        user=SimpleNamespace(id=uuid4(), organization=SimpleNamespace(id=uuid4())),
        organization=SimpleNamespace(id=uuid4()),
    )
    bound_method = getattr(view, method_name)
    raw_method = getattr(bound_method, "__wrapped__", None)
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
        patch("model_hub.views.develop_dataset.logger.exception") as mock_exc,
    ):
        with pytest.raises(Http404):
            if raw_method is not None:
                raw_method(view, request, dataset_id=uuid4(), column_id=uuid4())
            else:
                bound_method(request, dataset_id=uuid4(), column_id=uuid4())
    mock_exc.assert_not_called()


def test_update_cell_value_missing_dataset_returns_404_without_500():
    """UpdateCellValueView returns 404 when the dataset is missing."""
    view = UpdateCellValueView()
    payload = {
        "row_id": str(uuid4()),
        "column_id": str(uuid4()),
        "new_value": "v",
    }
    request = SimpleNamespace(
        data=payload,
        validated_data=payload,
        user=SimpleNamespace(id=uuid4(), organization=SimpleNamespace(id=uuid4())),
        organization=SimpleNamespace(id=uuid4()),
    )
    qs = MagicMock()
    qs.filter.return_value.values_list.return_value.first.return_value = None
    raw_post = getattr(view.post, "__wrapped__", None)
    with (
        patch(
            "model_hub.views.develop_dataset._request_dataset_queryset",
            return_value=qs,
        ),
        patch("model_hub.views.develop_dataset.logger.exception") as mock_exc,
    ):
        resp = (
            raw_post(view, request, dataset_id=uuid4())
            if raw_post is not None
            else view.post(request, dataset_id=uuid4())
        )
    assert resp.status_code == 404
    mock_exc.assert_not_called()


def test_prompt_template_actions_propagate_404_and_handle_malformed_bulk_delete():
    """Prompt template detail/list actions propagate 404/NotFound; malformed bulk_delete returns 400."""
    view = PromptTemplateViewSet()
    org = SimpleNamespace(id=uuid4())
    request = SimpleNamespace(
        data={"ids": ["not-a-uuid"], "prompt_folder_id": str(uuid4())},
        query_params={},
        GET={},
        headers={},
        user=SimpleNamespace(id=uuid4(), organization=org),
        organization=org,
    )
    view.request = request

    versions_raw = getattr(view.versions, "__wrapped__", None)
    save_folder_raw = getattr(view.save_prompt_folder, "__wrapped__", None)
    with (
        patch.object(view, "get_object", side_effect=Http404("Not found")),
        patch("model_hub.views.prompt_template.logger.exception") as mock_exc,
    ):
        with pytest.raises(Http404):
            if versions_raw is not None:
                versions_raw(view, request, pk=str(uuid4()))
            else:
                view.versions(request, pk=str(uuid4()))
        with pytest.raises(Http404):
            if save_folder_raw is not None:
                save_folder_raw(view, request, pk=str(uuid4()))
            else:
                view.save_prompt_folder(request, pk=str(uuid4()))
    mock_exc.assert_not_called()

    list_raw = getattr(view.list, "__wrapped__", None)
    with (
        patch.object(view, "get_queryset", return_value=MagicMock()),
        patch.object(view, "filter_queryset", return_value=MagicMock()),
        patch.object(view, "paginate_queryset", side_effect=NotFound("Invalid page.")),
        patch("model_hub.views.prompt_template.logger.exception") as mock_exc,
    ):
        with pytest.raises(NotFound):
            if list_raw is not None:
                list_raw(view, request)
            else:
                view.list(request)
    mock_exc.assert_not_called()

    bulk_raw = getattr(view.bulk_delete, "__wrapped__", None)
    with (
        patch(
            "model_hub.views.prompt_template.PromptTemplate.objects.filter",
            side_effect=DjangoValidationError("not a valid UUID"),
        ),
        patch("model_hub.views.prompt_template.logger.exception") as mock_exc,
    ):
        resp = (
            bulk_raw(view, request)
            if bulk_raw is not None
            else view.bulk_delete(request)
        )
    assert resp.status_code == 400
    mock_exc.assert_not_called()
