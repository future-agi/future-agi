"""Regression tests for typed 500 internal error responses in separate_evals views."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status

from model_hub.views import separate_evals
from tfc.utils.error_codes import get_error_message

PRIVATE_ERROR = "Code: 159. DB::Exception: private query and stack"


class _FakeDoesNotExist(Exception):
    pass


def _raise_private_error(*_args, **_kwargs):
    raise RuntimeError(PRIVATE_ERROR)


def _assert_typed_500(response, expected_message: str) -> None:
    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.data["status"] is False
    assert response.data["type"] == "server_error"
    assert response.data["code"] == "server_error"
    assert response.data["detail"] == expected_message
    assert response.data["message"] == expected_message
    assert response.data["error"] == expected_message
    assert response.data["result"] == expected_message
    assert PRIVATE_ERROR not in response.content.decode()


@pytest.mark.django_db
def test_eval_log_row_get_internal_error_returns_typed_500(auth_client, monkeypatch):
    monkeypatch.setattr(
        separate_evals,
        "APICallLog",
        SimpleNamespace(
            DoesNotExist=_FakeDoesNotExist,
            objects=SimpleNamespace(get=_raise_private_error),
        ),
    )

    response = auth_client.get(
        "/model-hub/get-eval-logs",
        {"log_id": str(uuid.uuid4())},
    )

    _assert_typed_500(response, get_error_message("LOG_ROW_FETCHING_FAILED"))


@pytest.mark.django_db
def test_eval_log_column_config_patch_internal_error_returns_typed_500(
    auth_client, monkeypatch
):
    monkeypatch.setattr(
        separate_evals,
        "_get_accessible_eval_template_for_request",
        _raise_private_error,
    )

    response = auth_client.patch(
        "/model-hub/get-eval-logs",
        {
            "eval_id": str(uuid.uuid4()),
            "source": "eval_playground",
            "column_config": [
                {
                    "id": "column1",
                    "name": "Evaluation ID",
                    "is_visible": True,
                }
            ],
        },
        format="json",
    )

    _assert_typed_500(response, get_error_message("COLUMN_CONFIG_NOT_UPDATED"))


@pytest.mark.django_db
def test_eval_log_delete_internal_error_returns_typed_500(auth_client, monkeypatch):
    monkeypatch.setattr(
        separate_evals,
        "APICallLog",
        SimpleNamespace(
            objects=SimpleNamespace(filter=_raise_private_error),
        ),
    )

    response = auth_client.delete(
        "/model-hub/get-eval-logs",
        {"log_ids": [str(uuid.uuid4())]},
        format="json",
    )

    _assert_typed_500(response, get_error_message("ERROR_DELETING_LOG"))


@pytest.mark.django_db
def test_eval_template_list_internal_error_returns_typed_500(auth_client, monkeypatch):
    monkeypatch.setattr(
        "model_hub.utils.eval_list.build_eval_list_queryset",
        _raise_private_error,
    )

    response = auth_client.post(
        "/model-hub/eval-templates/list/",
        {},
        format="json",
    )

    _assert_typed_500(response, "Evaluations could not be loaded")


@pytest.mark.django_db
def test_eval_template_list_charts_internal_error_returns_typed_500(
    auth_client, monkeypatch
):
    monkeypatch.setattr(
        separate_evals,
        "read_eval_list_charts",
        _raise_private_error,
    )

    response = auth_client.post(
        "/model-hub/eval-templates/list-charts/",
        {"template_ids": []},
        format="json",
    )

    _assert_typed_500(response, "Evaluation charts could not be loaded")
