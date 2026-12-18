"""Gateway-only internal feed for DB-backed managed MCP tool price rates:
``GET /agentcc/internal/mcp/tool-price-rates/``.

Authenticated exclusively by ``X-Agentcc-MCP-Internal`` compared in constant
time against ``settings.AGENTCC_MCP_DJANGO_SECRET``. Preserves the existing
``/agentcc/internal/mcp/tool-price-cards/`` endpoint untouched.
"""

from __future__ import annotations

import hmac

from django.conf import settings as django_settings
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.services.managed_tool_price_rates import build_tool_price_cards_payload
from tfc.utils.api_errors import ApiErrorCode, build_error_envelope

SECRET_HEADER = "X-Agentcc-MCP-Internal"


class ToolPriceRateCardSerializer(serializers.Serializer):
    app_id = serializers.CharField()
    tool_name = serializers.CharField(allow_blank=True)
    unit = serializers.CharField()
    upstream_micros = serializers.IntegerField()
    billed_micros = serializers.IntegerField()
    markup_micros = serializers.IntegerField()
    markup_bps = serializers.IntegerField()
    free_on_failure = serializers.BooleanField()
    max_micros_per_call = serializers.IntegerField(allow_null=True)
    vendor_pricing_url = serializers.CharField(allow_blank=True)
    last_verified_at = serializers.CharField(allow_null=True)
    price_effective_until = serializers.CharField(allow_null=True)


class ToolPriceRatesFeedResponseSerializer(serializers.Serializer):
    schema = serializers.CharField()
    generated_at = serializers.CharField()
    count = serializers.IntegerField()
    cards = ToolPriceRateCardSerializer(many=True)


def _internal_secret() -> str | None:
    raw = getattr(django_settings, "AGENTCC_MCP_DJANGO_SECRET", "") or ""
    cleaned = str(raw).strip()
    return cleaned or None


class ManagedToolPriceRatesInternalView(APIView):
    """GET /agentcc/internal/mcp/tool-price-rates/."""

    authentication_classes: list[type] = []
    permission_classes: list[type] = []
    http_method_names = ["get", "head", "options"]

    @swagger_auto_schema(
        operation_id="agentcc_internal_mcp_tool_price_rates_list",
        responses={200: ToolPriceRatesFeedResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        secret = _internal_secret()
        sent = str(request.headers.get(SECRET_HEADER, ""))
        if secret is None or not hmac.compare_digest(sent.encode(), secret.encode()):
            return Response(
                build_error_envelope(
                    "Unauthorized.",
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    code=ApiErrorCode.NOT_AUTHENTICATED,
                ),
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return Response(build_tool_price_cards_payload(), status=status.HTTP_200_OK)
