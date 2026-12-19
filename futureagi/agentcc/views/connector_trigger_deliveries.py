"""Internal connector-trigger delivery receiver endpoint.

``POST /agentcc/internal/connector-triggers/deliveries/<org_id>/<agent_id>``
verifies gateway ``signed-webhook-v1`` HMAC signatures derived from
``AGENTCC_MCP_DJANGO_SECRET`` and persists accepted deliveries idempotently.
"""

from __future__ import annotations

import structlog
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from agentcc.services import connector_trigger_deliveries as deliveries

logger = structlog.get_logger(__name__)


def _json(body: dict[str, object], *, status: int) -> JsonResponse:
    response = JsonResponse(body, status=status)
    response["Cache-Control"] = "no-store"
    response["Pragma"] = "no-cache"
    return response


@csrf_exempt
@require_POST
def connector_trigger_delivery(
    request: HttpRequest,
    org_id: str,
    agent_id: str,
) -> JsonResponse:
    """Receive a signed connector-trigger event delivery from the gateway."""
    outcome = deliveries.verify_and_accept_delivery(
        org_id=org_id,
        agent_id=agent_id,
        headers=request.headers,
        raw_body=request.body,
    )
    if outcome.status == 202 and outcome.delivery is not None:
        logger.info(
            "connector_trigger_delivery_accepted",
            org_id=org_id,
            agent_id=agent_id,
            connector_id=outcome.delivery.connector_id,
            trigger_event=outcome.delivery.event,
            delivery_id=outcome.delivery.delivery_id,
            run_id=outcome.body.get("runId"),
            duplicate=outcome.duplicate,
        )
    else:
        logger.warning(
            "connector_trigger_delivery_rejected",
            org_id=org_id,
            agent_id=agent_id,
            status=outcome.status,
            error=outcome.body.get("error"),
        )
    return _json(outcome.body, status=outcome.status)
