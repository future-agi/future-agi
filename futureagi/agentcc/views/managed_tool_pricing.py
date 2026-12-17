"""Internal feed serving verified managed MCP tool price cards to agentcc-gateway."""

from __future__ import annotations

import hmac
import os

from rest_framework import status
from rest_framework.exceptions import NotAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.services.managed_tool_pricing import get_managed_tool_price_cards_payload


def _is_authorized_gateway_or_staff(request) -> bool:
    user = getattr(request, "user", None)
    if (
        user is not None
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_staff", False)
    ):
        return True
    from agentcc.services.managed_connector_catalog import internal_mcp_secret

    mcp_secret = internal_mcp_secret()
    sent_internal = (request.headers.get("X-Agentcc-MCP-Internal") or "").strip()
    if (
        mcp_secret is not None
        and sent_internal
        and hmac.compare_digest(sent_internal, mcp_secret)
    ):
        return True
    expected = (os.environ.get("AGENTCC_ADMIN_TOKEN") or "").strip()
    if not expected:
        return False
    auth = (request.headers.get("Authorization") or "").strip()
    if not auth.startswith("Bearer "):
        return False
    token = auth[7:].strip()
    return hmac.compare_digest(token, expected)


class ManagedToolPriceCardsInternalView(APIView):
    """GET /agentcc/internal/mcp/tool-price-cards/"""

    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        if not _is_authorized_gateway_or_staff(request):
            raise NotAuthenticated("Authentication credentials were not provided.")
        return Response(
            get_managed_tool_price_cards_payload(), status=status.HTTP_200_OK
        )
