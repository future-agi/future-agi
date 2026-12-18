import structlog
from celery import shared_task

from agentcc.approval_tasks import reconcile_mcp_approvals as reconcile_mcp_approvals
from agentcc.services.webhook_delivery import deliver_webhook_events

logger = structlog.get_logger(__name__)


@shared_task(name="agentcc.check_gateway_health")
def check_gateway_health():
    from agentcc.services.gateway_client import GatewayClientError, get_gateway_client

    try:
        client = get_gateway_client()
        health = client.health_check()
        provider_health = client.provider_health()
        logger.info(
            "gateway_health_check_ok",
            status="connected",
            providers=len(provider_health.get("providers", [])),
        )
        return {"status": "connected", "health": health}
    except GatewayClientError as e:
        logger.warning("gateway_health_check_failed", error=str(e))
        return {"status": "unreachable", "error": str(e)}
    except Exception as e:
        logger.exception("gateway_health_check_unexpected_error", error=str(e))
        return {"status": "error", "error": str(e)}


@shared_task(name="agentcc.process_webhook_events")
def process_webhook_events():
    return deliver_webhook_events(limit=100)


@shared_task(name="agentcc.purge_expired_request_logs")
def purge_expired_request_logs_task() -> dict[str, dict[str, int]]:
    """Delete gateway request logs past each org's effective retention window."""
    from agentcc.services.retention import purge_expired_request_logs

    return purge_expired_request_logs()
