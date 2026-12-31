"""Thin DRF view for Environment Hub upstream pull-through preparation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rest_framework import serializers, status
from rest_framework.exceptions import NotFound
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from omega_hub.throttles import HubUserReadThrottle
from simulate.serializers.env_hub_upstream import (
    UpstreamPrepareErrorResponseSerializer,
    UpstreamPrepareRequestSerializer,
    UpstreamPrepareResponseSerializer,
    normalize_and_validate_handle,
    validate_environment_name,
)
from simulate.services.env_hub.importers.materialize import (
    get_upstream_prepare_status,
    prepare_upstream_entry,
    public_api_enabled,
    upstream_import_enabled,
)
from simulate.views.env_hub import EnvHubPrivateAPIView
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer

_NOT_FOUND_DETAIL = "Not found."


class HubUpstreamPrepareThrottle(HubUserReadThrottle):
    """Per-account write throttle guarding pull-through E2B materialization."""

    scope = "env_hub_upstream_prepare"
    rate = "30/min"

    def allow_request(self, request: Request, view: Any) -> bool:
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return True
        return super().allow_request(request, view)


class EnvHubUpstreamPrepareView(EnvHubPrivateAPIView):
    """GET/POST /simulate/api/hub/environments/{handle}/{name}/prepare/."""

    throttle_classes = [HubUpstreamPrepareThrottle]
    http_method_names = ["get", "post", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not (public_api_enabled() and upstream_import_enabled()):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        APIView.initial(self, request, *args, **kwargs)

    @validated_request(
        responses={
            200: UpstreamPrepareResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            401: ApiTextErrorResponseSerializer,
            403: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: UpstreamPrepareErrorResponseSerializer,
            410: UpstreamPrepareErrorResponseSerializer,
        },
    )
    def get(self, request: Request, handle: str, name: str) -> Response:
        try:
            normalized_handle = normalize_and_validate_handle(handle)
        except serializers.ValidationError as exc:
            return Response(
                build_error_envelope(
                    {"handle": exc.detail},
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validated_name = validate_environment_name(name)
        except serializers.ValidationError as exc:
            return Response(
                build_error_envelope(
                    {"name": exc.detail},
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_version = request.query_params.get("version")
        query_payload = {"version": raw_version} if raw_version is not None else {}
        serializer = UpstreamPrepareRequestSerializer(data=query_payload)
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = get_upstream_prepare_status(
            normalized_handle,
            validated_name,
            requested_version=serializer.validated_data.get("version"),
        )
        if result.error_code is not None:
            return Response(
                build_error_envelope(
                    result.error_message or result.error_code,
                    status_code=result.http_status,
                    code=result.error_code,
                    extra=result.error_extra,
                ),
                status=result.http_status,
            )

        return Response(result.payload, status=result.http_status)

    @validated_request(
        request_serializer=UpstreamPrepareRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        responses={
            200: UpstreamPrepareResponseSerializer,
            202: UpstreamPrepareResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            401: ApiTextErrorResponseSerializer,
            403: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: UpstreamPrepareErrorResponseSerializer,
            410: UpstreamPrepareErrorResponseSerializer,
            413: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
            429: ApiTextErrorResponseSerializer,
            501: ApiTextErrorResponseSerializer,
            502: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request, handle: str, name: str) -> Response:
        try:
            normalized_handle = normalize_and_validate_handle(handle)
        except serializers.ValidationError as exc:
            return Response(
                build_error_envelope(
                    {"handle": exc.detail},
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validated_name = validate_environment_name(name)
        except serializers.ValidationError as exc:
            return Response(
                build_error_envelope(
                    {"name": exc.detail},
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_body = request.data if request.data is not None else {}
        if not isinstance(raw_body, Mapping):
            return Response(
                build_error_envelope(
                    "Request body must be a JSON object.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = UpstreamPrepareRequestSerializer(data=dict(raw_body))
        if not serializer.is_valid():
            return Response(
                build_error_envelope(
                    serializer.errors,
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated = serializer.validated_data
        result = prepare_upstream_entry(
            normalized_handle,
            validated_name,
            requested_version=validated.get("version"),
        )
        if result.error_code is not None:
            return Response(
                build_error_envelope(
                    result.error_message or result.error_code,
                    status_code=result.http_status,
                    code=result.error_code,
                    extra=result.error_extra,
                ),
                status=result.http_status,
            )

        return Response(result.payload, status=result.http_status)


__all__ = [
    "EnvHubUpstreamPrepareView",
    "HubUpstreamPrepareThrottle",
]
