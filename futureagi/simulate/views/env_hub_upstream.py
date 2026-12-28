"""Thin DRF view for Environment Hub upstream pull-through preparation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from omega_hub.throttles import HubAnonReadThrottle
from simulate.serializers.env_hub_upstream import (
    UpstreamPrepareRequestSerializer,
    UpstreamPrepareResponseSerializer,
)
from simulate.services.env_hub.importers.materialize import (
    prepare_upstream_entry,
    public_api_enabled,
    upstream_import_enabled,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer

_NOT_FOUND_DETAIL = "Not found."


class EnvHubUpstreamPrepareView(APIView):
    """POST /simulate/api/hub/environments/{handle}/{name}/prepare/."""

    versioning_class = None
    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]
    throttle_classes = [HubAnonReadThrottle]
    renderer_classes = [JSONRenderer]
    http_method_names = ["post", "options"]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not (public_api_enabled() and upstream_import_enabled()):
            raise NotFound(detail=_NOT_FOUND_DETAIL)
        super().initial(request, *args, **kwargs)

    @validated_request(
        security=[],
        request_serializer=UpstreamPrepareRequestSerializer,
        request_methods=["POST"],
        strict_request_validation=False,
        responses={
            200: UpstreamPrepareResponseSerializer,
            202: UpstreamPrepareResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            410: ApiTextErrorResponseSerializer,
            501: ApiTextErrorResponseSerializer,
        },
    )
    def post(self, request: Request, handle: str, name: str) -> Response:
        raw_body = request.data if request.data is not None else {}
        if not isinstance(raw_body, Mapping):
            return Response(
                build_error_envelope(
                    "Request body must be a JSON object.",
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )

        merged_input: dict[str, Any] = dict(raw_body)
        if "handle" in merged_input and str(merged_input["handle"]).lstrip("@") != handle.lstrip("@"):
            return Response(
                build_error_envelope(
                    {"handle": "Body handle does not match URL path handle."},
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        if "name" in merged_input and str(merged_input["name"]) != name:
            return Response(
                build_error_envelope(
                    {"name": "Body name does not match URL path name."},
                    status_code=status.HTTP_400_BAD_REQUEST,
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        merged_input["handle"] = handle
        merged_input["name"] = name

        serializer = UpstreamPrepareRequestSerializer(data=merged_input)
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
            validated["handle"],
            validated["name"],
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
]
