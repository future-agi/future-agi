"""Console run authorization and signing routes.

- ``POST /agentcc/console-run/authorizations/``: mints a run authorization for
  one Console chat in the signed-in person's interactive browser session.
- ``POST /agentcc/console-run/sign/``: mints a delegated gateway grant and
  per-call request envelope authenticated solely by an Ed25519 client assertion.
"""

from __future__ import annotations

import contextlib

from django.http import HttpRequest
from rest_framework import serializers
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.services.console_run_auth import ConsoleRunRefused, authorize_console_run
from agentcc.services.console_run_signer import SignRefused, sign_console_run
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

MAX_BODY_BYTES = 64 * 1024


SIGN_MAX_BODY_BYTES = 8 * 1024


def _content_length_exceeds(request: HttpRequest | Request, limit: int) -> bool:
    raw_len = request.META.get("CONTENT_LENGTH")
    if isinstance(raw_len, (int, str)) and raw_len != "":
        with contextlib.suppress(TypeError, ValueError):
            if int(raw_len) > limit:
                return True
    return False


def _body_exceeds_limit(request: Request, limit: int = MAX_BODY_BYTES) -> bool:
    if _content_length_exceeds(request, limit):
        return True
    return len(request.body) > limit


def _buffer_raw_body(request: HttpRequest, limit: int) -> None:
    """Populate HttpRequest._body before DRF parses request.data."""
    if not _content_length_exceeds(request, limit):
        _ = request.body


class ConsoleRunAuthorizationsThrottle(UserRateThrottle):
    scope = "agentcc_console_run_authorizations"
    rate = "60/min"


class ConsoleRunSignThrottle(AnonRateThrottle):
    scope = "agentcc_console_run_sign"
    rate = "600/min"


class ConsoleRunAuthorizationsRequestSerializer(serializers.Serializer):
    models = serializers.ListField(
        child=serializers.CharField(min_length=1),
        min_length=1,
        max_length=8,
        help_text="Models from the person's own Console model list.",
    )


class ConsoleRunAuthorizationsResultSerializer(serializers.Serializer):
    run_authorization = serializers.CharField()
    run_id = serializers.CharField()
    exp = serializers.IntegerField()


class ConsoleRunAuthorizationsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ConsoleRunAuthorizationsResultSerializer()


class ConsoleRunSignRequestSerializer(serializers.Serializer):
    run_authorization = serializers.CharField(
        help_text="Run authorization issued for this agent service deployment.",
    )
    route = serializers.ChoiceField(choices=["/-/delegated/v1/chat/completions"])
    method = serializers.ChoiceField(choices=["POST"])
    body_sha256 = serializers.RegexField(
        regex=r"^[0-9a-f]{64}$",
        min_length=64,
        max_length=64,
        help_text="Lowercase hexadecimal SHA-256 digest of the gateway request body.",
    )
    model = serializers.CharField(
        min_length=1,
        help_text="A model permitted by the run authorization.",
    )


class ConsoleRunSignResultSerializer(serializers.Serializer):
    grant = serializers.CharField()
    grant_exp = serializers.IntegerField()
    envelope = serializers.CharField()
    envelope_exp = serializers.IntegerField()


class ConsoleRunSignResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ConsoleRunSignResultSerializer()


class ConsoleRunAuthorizationsView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ConsoleRunAuthorizationsThrottle]
    _gm = GeneralMethods()

    def initialize_request(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> Request:
        _buffer_raw_body(request, MAX_BODY_BYTES)
        return super().initialize_request(request, *args, **kwargs)

    @validated_request(
        ConsoleRunAuthorizationsRequestSerializer,
        strict_request_validation=False,
        operation_description="Mint a run authorization for one Console chat.",
        responses={
            200: ConsoleRunAuthorizationsResponseSerializer,
            400: AgentccErrorResponseSerializer,
            403: AgentccErrorResponseSerializer,
            409: AgentccErrorResponseSerializer,
            413: AgentccErrorResponseSerializer,
            502: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        if _body_exceeds_limit(request):
            response: Response = self._gm.custom_error_response(
                413, "Request body too large.", code="payload_too_large"
            )
            response["Cache-Control"] = "no-store"
            return response
        if getattr(request, "organization", None) is None:
            response = self._gm.bad_request("No organization on the request")
        else:
            body = request.data if isinstance(request.data, dict) else {}
            try:
                result = authorize_console_run(request, body.get("models"))
                response = self._gm.success_response(result)
            except ConsoleRunRefused as refusal:
                response = self._gm.custom_error_response(
                    refusal.status, refusal.message, code=refusal.code
                )
        response["Cache-Control"] = "no-store"
        assert isinstance(response, Response)
        return response


class ConsoleRunSignView(APIView):
    # The client assertion is the sole credential; no session or API key applies.
    authentication_classes: list[type] = []
    permission_classes = [AllowAny]
    throttle_classes = [ConsoleRunSignThrottle]
    _gm = GeneralMethods()

    def initialize_request(
        self, request: HttpRequest, *args: object, **kwargs: object
    ) -> Request:
        _buffer_raw_body(request, SIGN_MAX_BODY_BYTES)
        return super().initialize_request(request, *args, **kwargs)

    @validated_request(
        ConsoleRunSignRequestSerializer,
        strict_request_validation=False,
        operation_description="Mint the delegated grant and envelope for one Console run call.",
        responses={
            200: ConsoleRunSignResponseSerializer,
            400: AgentccErrorResponseSerializer,
            401: AgentccErrorResponseSerializer,
            403: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        try:
            response = self._gm.success_response(sign_console_run(request))
        except SignRefused as refusal:
            response = self._gm.custom_error_response(
                refusal.status, refusal.message, code=refusal.code
            )
        response["Cache-Control"] = "no-store"
        assert isinstance(response, Response)
        return response
