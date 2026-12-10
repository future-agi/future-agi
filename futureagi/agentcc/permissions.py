import hmac

from rest_framework.permissions import BasePermission

from agentcc.services.gateway_client import (
    AGENTCC_ADMIN_TOKEN,
    AGENTCC_ADMIN_TOKEN_PREVIOUS,
)


class IsAdminToken(BasePermission):
    """Authenticate requests using the gateway admin token."""

    def has_permission(self, request, view):
        auth = request.headers.get("Authorization", "")
        token = auth[7:].encode() if auth.startswith("Bearer ") else b""
        current_match = hmac.compare_digest(token, AGENTCC_ADMIN_TOKEN.encode())
        previous_match = hmac.compare_digest(
            token, AGENTCC_ADMIN_TOKEN_PREVIOUS.encode()
        )
        return bool(AGENTCC_ADMIN_TOKEN and token) and (current_match or previous_match)
