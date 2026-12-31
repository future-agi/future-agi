import pytest
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import models
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from rest_framework import serializers, status
from rest_framework.exceptions import (
    AuthenticationFailed,
    ErrorDetail,
    ParseError,
    PermissionDenied,
)

from accounts.authentication import custom_exception_handler


def test_drf_validation_errors_use_management_api_envelope():
    response = custom_exception_handler(
        serializers.ValidationError({"name": ["This field is required."]}),
        context={},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["status"] is False
    assert response.data["type"] == "validation_error"
    assert response.data["code"] == "invalid"
    assert response.data["detail"] == "name: This field is required."
    assert response.data["result"] == "name: This field is required."
    assert response.data["message"] == response.data["result"]
    assert response.data["attr"] == "name"
    assert response.data["details"] == {"name": ["This field is required."]}


def test_drf_list_validation_errors_use_indexed_details():
    response = custom_exception_handler(
        serializers.ValidationError(
            [{"name": [ErrorDetail("This field is required.", code="required")]}]
        ),
        context={},
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["status"] is False
    assert response.data["type"] == "validation_error"
    assert response.data["code"] == "required"
    assert response.data["detail"] == "name: This field is required."
    assert response.data["result"] == "name: This field is required."
    assert response.data["message"] == response.data["result"]
    assert response.data["attr"] == "0.name"
    assert response.data["details"] == {"0.name": ["This field is required."]}


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_code", "expected_message"),
    [
        (
            AuthenticationFailed("Invalid token"),
            status.HTTP_401_UNAUTHORIZED,
            "authentication_failed",
            "Invalid token",
        ),
        (
            PermissionDenied("Access denied to this workspace"),
            status.HTTP_403_FORBIDDEN,
            "permission_denied",
            "Access denied to this workspace",
        ),
    ],
)
def test_drf_auth_errors_use_management_api_envelope(
    exc, expected_status, expected_code, expected_message
):
    response = custom_exception_handler(exc, context={})

    assert response.status_code == expected_status
    assert response.data["status"] is False
    assert response.data["code"] == expected_code
    assert response.data["detail"] == expected_message
    assert response.data["result"] == expected_message
    assert response.data["message"] == expected_message
    assert response.data["details"] == {"detail": [expected_message]}


def test_pydantic_validation_errors_use_management_api_envelope():
    class Payload(BaseModel):
        count: int

    with pytest.raises(PydanticValidationError) as exc_info:
        Payload(count="not-a-number")

    response = custom_exception_handler(exc_info.value, context={})

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["status"] is False
    assert response.data["type"] == "validation_error"
    assert response.data["code"] == "int_parsing"
    assert response.data["detail"].startswith("count:")
    assert response.data["result"].startswith("count:")
    assert response.data["message"] == response.data["result"]
    assert response.data["attr"] == "count"
    assert "count" in response.data["details"]


def test_django_uuid_validation_error_uses_management_api_envelope():
    with pytest.raises(DjangoValidationError) as exc_info:
        models.UUIDField().to_python("not-a-uuid")

    response = custom_exception_handler(exc_info.value, context={})

    assert response is not None
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["status"] is False
    assert response.data["type"] == "validation_error"
    assert response.data["code"] == "invalid"
    assert "not-a-uuid" in response.data["message"]
    assert response.data["detail"] == response.data["message"]
    assert response.data["result"] == response.data["message"]
    assert "non_field_errors" in response.data["details"]


def test_django_field_dict_validation_error_preserves_attr_and_code():
    exc = DjangoValidationError(
        {"name": [DjangoValidationError("Invalid name.", code="invalid_name")]}
    )

    response = custom_exception_handler(exc, context={})

    assert response is not None
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["status"] is False
    assert response.data["type"] == "validation_error"
    assert response.data["code"] == "invalid_name"
    assert response.data["attr"] == "name"
    assert response.data["details"] == {"name": ["Invalid name."]}


def test_django_non_field_dict_validation_error_maps_all_key():
    exc = DjangoValidationError(
        {
            NON_FIELD_ERRORS: [
                DjangoValidationError("Invalid combination.", code="bad_combo")
            ]
        }
    )

    response = custom_exception_handler(exc, context={})

    assert response is not None
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["code"] == "bad_combo"
    assert "attr" not in response.data
    assert response.data["details"] == {"non_field_errors": ["Invalid combination."]}


def test_drf_parse_error_uses_management_api_envelope():
    response = custom_exception_handler(
        ParseError("JSON parse error - Expecting property name"),
        context={},
    )

    assert response is not None
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["status"] is False
    assert response.data["type"] == "validation_error"
    assert response.data["code"] == "parse_error"
    assert "JSON parse error" in response.data["message"]
