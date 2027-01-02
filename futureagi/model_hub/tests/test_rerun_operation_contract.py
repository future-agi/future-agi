"""Contract tests verifying AddColumnApiCall edit payloads pass RerunOperationRequestSerializer."""

from __future__ import annotations

import pytest
from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from model_hub.serializers.contracts import (
    APPROVED_HUGGINGFACE_EMBEDDING_MODELS,
    RerunOperationRequestSerializer,
    RerunOperationResponseSerializer,
)
from tfc.utils.api_contracts import validated_request


class _DummyRerunView:
    @validated_request(
        request_serializer=RerunOperationRequestSerializer,
        responses={200: RerunOperationResponseSerializer},
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        return Response(
            {"status": True, "validated": request.validated_data},
            status=status.HTTP_200_OK,
        )


def _drf_post(payload: dict) -> Request:
    factory = APIRequestFactory()
    django_req = factory.post("/rerun/", payload, format="json")
    return Request(django_req, parsers=[JSONParser()])


def test_rerun_operation_request_accepts_api_call_edit_body_without_scope():
    resp = _DummyRerunView().post(
        _drf_post(
            {
                "operation_type": "api_call",
                "config": {"url": "https://example.com", "method": "GET"},
            }
        )
    )
    assert resp.status_code == status.HTTP_200_OK
    assert resp.data["validated"]["operation_type"] == "api_call"


def test_rerun_operation_request_accepts_supported_scopes():
    for scope in ("all", "failed", "failed_only"):
        resp = _DummyRerunView().post(
            _drf_post(
                {
                    "operation_type": "api_call",
                    "config": {"url": "https://example.com", "method": "GET"},
                    "scope": scope,
                }
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["validated"]["scope"] == scope


def test_rerun_operation_request_rejects_unknown_scope():
    for invalid_scope in ("changed", "unknown_scope"):
        resp = _DummyRerunView().post(
            _drf_post(
                {
                    "operation_type": "api_call",
                    "config": {"url": "https://example.com", "method": "GET"},
                    "scope": invalid_scope,
                }
            )
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST


# The view clears the cells and queues the job in one transaction.
@pytest.mark.django_db
def test_rerun_operation_view_failed_scope_only_resets_errored_cells():
    from unittest.mock import MagicMock, patch

    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.views.dynamic_columns import RerunOperationView

    column = MagicMock()
    column.id = "col-1"
    column.source = SourceChoices.EXTRACTED_JSON.value
    column.dataset.id = "ds-1"
    column.metadata = {
        "column_id": "src-1",
        "json_key": "answer",
        "concurrency": 5,
    }

    req = _drf_post({"operation_type": "extract_json", "scope": "failed"})
    view = RerunOperationView()

    error_cells_qs = MagicMock()
    error_cells_qs.values_list.return_value = ["row-err-1", "row-err-2"]
    reset_cells_qs = MagicMock()

    def filter_side_effect(*args, **kwargs):
        if kwargs.get("status") == CellStatus.ERROR.value:
            return error_cells_qs
        if kwargs.get("row_id__in") == ["row-err-1", "row-err-2"]:
            return reset_cells_qs
        raise AssertionError(f"Unexpected Cell.objects.filter call: {kwargs}")

    with (
        patch(
            "model_hub.views.dynamic_columns._request_column_queryset"
        ) as mock_col_qs,
        patch(
            "model_hub.views.dynamic_columns._dataset_column",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.views.dynamic_columns.Cell.objects.filter"
        ) as mock_cell_filter,
        patch("model_hub.views.dynamic_columns.extract_json_async.delay") as mock_delay,
    ):
        mock_col_qs.return_value.filter.return_value.first.return_value = column
        mock_cell_filter.side_effect = filter_side_effect

        resp = view.post(req, column_id="col-1")

    assert resp.status_code == status.HTTP_200_OK
    reset_cells_qs.update.assert_called_once()
    assert column.status == StatusType.RUNNING.value
    mock_delay.assert_called_once_with(
        "src-1",
        "answer",
        5,
        "ds-1",
        "col-1",
        True,
        row_ids=["row-err-1", "row-err-2"],
    )


@pytest.mark.django_db
def test_rerun_operation_view_failed_scope_short_circuits_when_no_errored_cells():
    from unittest.mock import MagicMock, patch

    from model_hub.models.choices import CellStatus, SourceChoices, StatusType
    from model_hub.views.dynamic_columns import RerunOperationView

    column = MagicMock()
    column.id = "col-2"
    column.source = SourceChoices.EXTRACTED_JSON.value
    column.dataset.id = "ds-2"
    column.metadata = {
        "column_id": "src-2",
        "json_key": "answer",
        "concurrency": 5,
    }

    req = _drf_post({"operation_type": "extract_json", "scope": "failed_only"})
    view = RerunOperationView()

    error_cells_qs = MagicMock()
    error_cells_qs.values_list.return_value = []

    with (
        patch(
            "model_hub.views.dynamic_columns._request_column_queryset"
        ) as mock_col_qs,
        patch(
            "model_hub.views.dynamic_columns._dataset_column",
            return_value=MagicMock(),
        ),
        patch(
            "model_hub.views.dynamic_columns.Cell.objects.filter",
            return_value=error_cells_qs,
        ) as mock_cell_filter,
        patch("model_hub.views.dynamic_columns.extract_json_async.delay") as mock_delay,
    ):
        mock_col_qs.return_value.filter.return_value.first.return_value = column

        resp = view.post(req, column_id="col-2")

    assert resp.status_code == status.HTTP_200_OK
    mock_cell_filter.assert_called_once_with(
        column_id="col-2",
        deleted=False,
        row__deleted=False,
        status=CellStatus.ERROR.value,
    )
    assert column.status == StatusType.COMPLETED.value
    mock_delay.assert_not_called()


def test_approved_huggingface_embedding_models_non_empty():
    assert len(APPROVED_HUGGINGFACE_EMBEDDING_MODELS) == 4
    assert "all-MiniLM-L6-v2" in APPROVED_HUGGINGFACE_EMBEDDING_MODELS
