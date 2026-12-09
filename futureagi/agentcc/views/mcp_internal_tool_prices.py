"""Gateway-only internal feed for live managed MCP tool price cards:
``GET /agentcc/internal/mcp/tool-price-cards/``.

Authenticated exclusively by ``X-Agentcc-MCP-Internal`` compared in constant
time against ``AGENTCC_MCP_DJANGO_SECRET`` (same boundary as
``vendor-credential/`` and ``upstream-token/``).
"""

from __future__ import annotations

import hmac

from django.views.decorators.csrf import csrf_exempt

from agentcc.services import managed_tool_pricing
from agentcc.services.mcp_upstream_oauth import internal_secret
from agentcc.views.mcp_internal_tokens import SECRET_HEADER, _json


@csrf_exempt
def tool_price_cards(request):
    if request.method != "GET":
        return _json({"error": "method_not_allowed"}, status=405)
    secret = internal_secret()
    sent = request.headers.get(SECRET_HEADER, "")
    if secret is None or not hmac.compare_digest(sent.encode(), secret.encode()):
        return _json({"error": "unauthorized"}, status=401)
    return _json(managed_tool_pricing.build_tool_price_cards_payload(), status=200)
