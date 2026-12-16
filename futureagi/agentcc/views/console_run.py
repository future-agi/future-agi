"""The Console run routes.

- POST /agentcc/console-run/authorizations/: a run authorization for one
  Console chat, for the signed-in person's own browser session only.
- POST /agentcc/console-run/sign/: the agent service's grant and envelope for
  one gateway call, authenticated only by its Ed25519 client assertion (no
  session, no API key).
"""

from rest_framework import serializers
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from agentcc.services.console_run_auth import ConsoleRunRefused, authorize_console_run
from agentcc.services.console_run_signer import SignRefused, sign_console_run
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

MAX_BODY_BYTES = 64 * 1024


def _body_exceeds_limit(request, limit: int = MAX_BODY_BYTES) -> bool:
    raw_len = request.META.get("CONTENT_LENGTH")
    if raw_len not in (None, ""):
        try:
            if int(raw_len) > limit:
                return True
        except (TypeError, ValueError):
            pass
    return len(request.body) > limit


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


class ConsoleRunAuthorizationsView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ConsoleRunAuthorizationsThrottle]
    _gm = GeneralMethods()

    @validated_request(
        ConsoleRunAuthorizationsRequestSerializer,
        strict_request_validation=False,
        operation_description="A run authorization for one Console chat.",
    )
    def post(self, request):
        if _body_exceeds_limit(request):
            response = self._gm.custom_error_response(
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
        return response


class ConsoleRunSignView(APIView):
    # The client assertion is the only credential: no session or API key
    # authentication runs here, and so no CSRF or cookie applies.
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ConsoleRunSignThrottle]
    _gm = GeneralMethods()

    @validated_request(
        ConsoleRunSignRequestSerializer,
        strict_request_validation=False,
        operation_description="The grant and envelope for one Console run call.",
    )
    def post(self, request):
        try:
            response = self._gm.success_response(sign_console_run(request))
        except SignRefused as refusal:
            response = self._gm.custom_error_response(
                refusal.status, refusal.message, code=refusal.code
            )
        response["Cache-Control"] = "no-store"
        return response
