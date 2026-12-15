"""Contract tests verifying AddColumnApiCall edit payloads pass RerunOperationRequestSerializer."""

from __future__ import annotations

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


def test_rerun_operation_request_rejects_unknown_scope():
    valid_resp = _DummyRerunView().post(
        _drf_post(
            {
                "operation_type": "api_call",
                "config": {"url": "https://example.com", "method": "GET"},
                "scope": "all",
            }
        )
    )
    assert valid_resp.status_code == status.HTTP_200_OK
    assert valid_resp.data["validated"]["scope"] == "all"

    resp = _DummyRerunView().post(
        _drf_post(
            {
                "operation_type": "api_call",
                "config": {"url": "https://example.com", "method": "GET"},
                "scope": "unknown_scope",
            }
        )
    )
    assert resp.status_code == status.HTTP_400_BAD_REQUEST


def test_approved_huggingface_embedding_models_non_empty():
    assert len(APPROVED_HUGGINGFACE_EMBEDDING_MODELS) == 4
    assert "all-MiniLM-L6-v2" in APPROVED_HUGGINGFACE_EMBEDDING_MODELS
