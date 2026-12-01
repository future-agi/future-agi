import hashlib
import logging
from datetime import datetime, timezone
from typing import Any, Optional

import requests

from integrations.services.base import BaseIntegrationService, register_service

logger = logging.getLogger(__name__)


class PagerDutyService(BaseIntegrationService):
    """PagerDuty Events API v2 client for routing Agentcc alerts.

    Credentials dict shape:
        routing_key (str): PagerDuty Events API v2 integration/routing key (required)
    """

    TIMEOUT = 15
    # Events API v2 rejects longer summaries.
    MAX_SUMMARY_LENGTH = 1024
    EVENTS_URL = "https://events.pagerduty.com/v2/enqueue"
    CHANGE_URL = "https://events.pagerduty.com/v2/change/enqueue"

    def validate_credentials(
        self,
        host_url: str,
        credentials: dict,
        ca_certificate: Optional[str] = None,
    ) -> dict:
        try:
            routing_key = credentials.get("routing_key", "")
            if not routing_key:
                return {"valid": False, "error": "Routing key is required."}

            # Send a change event as a lightweight validation
            payload = {
                "routing_key": routing_key,
                "payload": {
                    "summary": "Agentcc connection test",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "source": "agentcc-gateway",
                },
            }

            resp = requests.post(
                self.CHANGE_URL,
                json=payload,
                timeout=self.TIMEOUT,
            )

            if resp.status_code == 202:
                return {
                    "valid": True,
                    "projects": [],
                    "total_traces": 0,
                }

            if resp.status_code in (400, 429):
                body = (
                    resp.json()
                    if resp.headers.get("content-type", "").startswith(
                        "application/json"
                    )
                    else {}
                )
                msg = body.get("message", "Invalid routing key or rate limited.")
                return {"valid": False, "error": msg}

            return {
                "valid": False,
                "error": f"Unexpected response from PagerDuty (HTTP {resp.status_code}).",
            }

        except requests.exceptions.ConnectionError:
            return {
                "valid": False,
                "error": "Could not reach PagerDuty API. Check your network.",
            }
        except requests.exceptions.Timeout:
            return {
                "valid": False,
                "error": "Connection to PagerDuty timed out. Please try again.",
            }
        except Exception as e:
            logger.exception("Unexpected error validating PagerDuty credentials")
            return {"valid": False, "error": f"Validation failed: {str(e)}"}

    def fetch_traces(
        self,
        host_url: str,
        credentials: dict,
        from_timestamp: Optional[str] = None,
        to_timestamp: Optional[str] = None,
        page: int = 1,
        limit: int = 100,
        ca_certificate: Optional[str] = None,
    ) -> dict:
        """Not used — PagerDuty is an alert target, not a trace source."""
        return {"traces": [], "has_more": False, "next_page": 1, "total_items": 0}

    def fetch_trace_detail(
        self,
        host_url: str,
        credentials: dict,
        trace_id: str,
        ca_certificate: Optional[str] = None,
    ) -> dict[str, Any]:
        """Not used — PagerDuty is an alert target, not a trace source."""
        return {}

    # --- Alert methods (called by sync tasks / webhook handlers) ---

    def trigger_alert(
        self,
        credentials: dict,
        alert_type: str,
        summary: str,
        severity: str = "warning",
        details: dict | None = None,
        org_id: str = "",
        *,
        dedup_key: str | None = None,
        source: str | None = None,
    ) -> dict:
        """Trigger a PagerDuty alert via Events API v2.

        Args:
            credentials: PagerDuty credentials with routing_key.
            alert_type: Type of alert (e.g. "error_rate_spike", "cost_threshold").
            summary: Human-readable alert summary.
            severity: One of "critical", "error", "warning", "info".
            details: Custom details dict.
            org_id: Organization ID for dedup key generation.
            dedup_key: Caller-owned incident key. When omitted, the key is
                derived from alert_type and org_id.
            source: Affected system shown in PagerDuty.

        Returns:
            dict with status and dedup_key.
        """
        routing_key = credentials.get("routing_key", "")
        dedup_key = dedup_key or self._default_dedup_key(alert_type, org_id)

        payload = {
            "routing_key": routing_key,
            "event_action": "trigger",
            "dedup_key": dedup_key,
            "payload": {
                "summary": summary[: self.MAX_SUMMARY_LENGTH],
                "source": source or "agentcc-gateway",
                "severity": severity,
                "custom_details": details or {},
            },
        }

        resp = requests.post(self.EVENTS_URL, json=payload, timeout=self.TIMEOUT)
        resp.raise_for_status()
        return {"dedup_key": dedup_key, "status": "triggered"}

    def resolve_alert(
        self,
        credentials: dict,
        alert_type: str = "",
        org_id: str = "",
        *,
        dedup_key: str | None = None,
    ) -> dict:
        """Resolve a previously triggered PagerDuty alert.

        Args:
            credentials: PagerDuty credentials with routing_key.
            alert_type: Same alert_type used to trigger.
            org_id: Same org_id used to trigger.
            dedup_key: Same caller-owned key used to trigger, if one was given.

        Returns:
            dict with status.
        """
        routing_key = credentials.get("routing_key", "")
        dedup_key = dedup_key or self._default_dedup_key(alert_type, org_id)

        payload = {
            "routing_key": routing_key,
            "event_action": "resolve",
            "dedup_key": dedup_key,
        }

        resp = requests.post(self.EVENTS_URL, json=payload, timeout=self.TIMEOUT)
        resp.raise_for_status()
        return {"dedup_key": dedup_key, "status": "resolved"}

    @staticmethod
    def _default_dedup_key(alert_type: str, org_id: str) -> str:
        return hashlib.sha256(f"{alert_type}:{org_id}".encode()).hexdigest()[:32]


def load_alert_credentials(
    connection_id, *, organization_id, workspace_id
) -> dict | None:
    """Decrypted credentials of a live PagerDuty connection in this scope.

    Status is not checked: the connection is a sync-category integration, and
    the sync job moves it through syncing, error and paused (a connection with
    no mapped project is paused) for reasons unrelated to the routing key.
    """
    from integrations.models import IntegrationConnection, IntegrationPlatform
    from integrations.services.credentials import CredentialManager

    # Every connection has a workspace, so a caller without one gets nothing.
    if not connection_id or workspace_id is None:
        return None
    connection = IntegrationConnection.no_workspace_objects.filter(
        pk=connection_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        platform=IntegrationPlatform.PAGERDUTY,
        deleted=False,
    ).first()
    if connection is None:
        return None
    return CredentialManager.decrypt(bytes(connection.encrypted_credentials))


# Self-register on module import
_pagerduty_service = PagerDutyService()
register_service("pagerduty", _pagerduty_service)
