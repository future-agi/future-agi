"""Gateway-only mcp-vendor-credential-v1 endpoint; no session or admin-token fallback."""

from __future__ import annotations

import hmac
import json

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from agentcc.services import managed_connector_catalog as managed_catalog
from agentcc.services import mcp_vendor_credentials as vendor
from agentcc.services.mcp_vendor_http import VendorUnavailable


def _json(payload: dict[str, object], *, status: int = 200) -> JsonResponse:
    response = JsonResponse(payload, status=status)
    response["Cache-Control"] = "no-store"
    return response


@csrf_exempt
def vendor_credential(request: HttpRequest) -> JsonResponse:
    """POST /agentcc/mcp/vendors/internal/credential/

    Authenticated strictly with ``X-Agentcc-MCP-Internal`` matching
    ``AGENTCC_MCP_DJANGO_SECRET`` (never a session cookie or admin token).
    """
    if request.method != "POST":
        return _json({"error": "method_not_allowed"}, status=405)

    secret = managed_catalog.internal_mcp_secret()
    sent = request.headers.get("X-Agentcc-MCP-Internal", "")
    if secret is None or not hmac.compare_digest(sent.encode(), secret.encode()):
        return _json({"error": "unauthorized"}, status=401)

    if len(request.body) > 4096:
        return _json({"error": "invalid_request"}, status=400)

    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeError):
        return _json({"error": "invalid_request"}, status=400)

    if not isinstance(body, dict):
        return _json({"error": "invalid_request"}, status=400)

    if body.get("vendor") == "futureagi_managed":
        payload, http_status = managed_catalog.resolve_gateway_managed_credential(body)
        return _json(payload, status=http_status)

    vendor_secret = vendor.internal_mcp_secret()
    if vendor_secret is None or not hmac.compare_digest(
        sent.encode(), vendor_secret.encode()
    ):
        return _json({"error": "unauthorized"}, status=401)

    if not vendor.enabled():
        return _json({"error": "not_found"}, status=404)

    if not vendor.valid_request(body):
        return _json({"error": "invalid_request"}, status=400)

    try:
        return _json(vendor.answer_request(body))
    except VendorUnavailable:
        return _json({"error": "vendor_unavailable"}, status=503)
