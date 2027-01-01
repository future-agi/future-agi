"""Setting up the webhooks of a connected app: who may, and what they are shown.

A webhook belongs to a connection. The organization's own is set up by an Owner
or Admin and may be looked at by every member; a member's own account is set up
by that member alone, and nobody else sees it. The gateway decides again, from
the settings it runs with.
"""

import os
from dataclasses import dataclass

import structlog

from accounts.models import Organization, User
from agentcc.models.mcp_credential import AgentccMCPCredential as Credential
from agentcc.services import gateway_client
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.gateway_admin import connector_webhooks as gateway
from agentcc.services.gateway_admin import mcp_credentials
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.mcp_credentials import SERVER_ID

logger = structlog.get_logger(__name__)

NOT_FOUND = "server_not_found"
NOT_CONNECTED = "connector_not_connected"
NOT_ADMIN = "not_admin"
INDIVIDUAL_REQUIRED = "individual_required"
UNAVAILABLE = "webhook_setup_unavailable"

# The gateway's own refusals, in words for the person who set the webhook up.
_REFUSALS = {
    NOT_CONNECTED: (409, "Connect this app before you set up its webhooks."),
    "trigger_not_found": (409, "Connect this app before you set up its webhooks."),
    "event_unknown": (400, "This app has no such webhook event."),
    "webhook_secret_vendor_issued": (
        409,
        "This event uses the vendor's own signing secret. Clear it first.",
    ),
    "webhook_secret_invalid": (
        400,
        "Enter the signing secret as the vendor shows it: 8 to 512 characters, "
        "with no spaces around it.",
    ),
}


class WebhookSetupRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class Connection:
    org_id: str
    server_id: str
    personal: bool
    can_manage: bool
    actor: str | None  # who a personal connection belongs to


def connection(
    org: Organization,
    server_id: str,
    *,
    person: User | None,
    admin: bool,
) -> Connection:
    """The connection as the caller may use it. ``person`` is the caller when
    they act as an individual member, ``admin`` whether they are an Owner or
    Admin. Raises ``WebhookSetupRefused``."""
    entry = (
        connect.server_entry(org.pk, server_id)
        if SERVER_ID.fullmatch(server_id)
        else None
    )
    if entry is None:
        raise WebhookSetupRefused(404, NOT_FOUND, "No such connection.")
    credential = entry.get("credential")
    mode = credential.get("mode") if isinstance(credential, dict) else None
    if mode != connect.PER_USER:
        return Connection(str(org.pk), server_id, False, admin, None)
    if person is None:
        raise WebhookSetupRefused(
            403, INDIVIDUAL_REQUIRED, "Sign in as an individual to manage an account."
        )
    if not Credential.objects.filter(
        organization=org,
        server_id=server_id,
        scope=Credential.Scope.USER,
        user=person,
        status=Credential.Status.ACTIVE,
        gateway_purge_pending=False,
    ).exists():
        raise WebhookSetupRefused(
            409, NOT_CONNECTED, "Connect your account before you set up its webhooks."
        )
    secret = connect.internal_secret()
    if secret is None:
        raise WebhookSetupRefused(
            503, UNAVAILABLE, "Webhooks can't be set up on this deployment yet."
        )
    return Connection(
        str(org.pk),
        server_id,
        True,
        True,
        gateway.actor_token(secret, str(org.pk), str(person.pk)),
    )


def read(target: Connection) -> dict:
    return _setup(target, _call(target, "GET"))


def reveal(target: Connection, event: str) -> dict:
    return _shown(_call(target, "POST", "/reveal", {"event": event}))


def rotate(target: Connection, event: str) -> dict:
    return _shown(_call(target, "POST", "/rotate", {"event": event}))


def set_vendor_secret(target: Connection, event: str, secret: str) -> dict:
    body = {"event": event, "secret": secret}
    return _setup(target, _call(target, "PUT", "/vendor-secret", body))


def clear_vendor_secret(target: Connection, event: str) -> dict:
    return _setup(
        target, _call(target, "POST", "/vendor-secret/clear", {"event": event})
    )


def end_member_webhooks(org_id, user_id) -> None:
    """After a member left the organization: the gateway takes no more webhooks
    for the accounts they connected in it. It does not see who is a member."""
    servers = (
        Credential.objects.filter(
            organization_id=org_id, user_id=user_id, scope=Credential.Scope.USER
        )
        .order_by("server_id")
        .values_list("server_id", flat=True)
        .distinct()
    )
    for server_id in list(servers):
        mcp_credentials.purge(str(org_id), server_id, str(user_id), disconnected=True)


def _call(target: Connection, method: str, path: str = "", body=None) -> dict:
    # Also here, for every caller: the views are not the only door to a service.
    if method != "GET" and not target.can_manage:
        raise WebhookSetupRefused(
            403,
            NOT_ADMIN,
            "Only an Owner or Admin sets up the organization's webhooks.",
        )
    try:
        return gateway.call(
            method, target.org_id, target.server_id, path, body, actor=target.actor
        )
    except GatewayClientError as error:
        logger.warning(
            "connector_webhook_setup_failed",
            org_id=target.org_id,
            server_id=target.server_id,
            action=path or "read",
            status_code=error.status_code,
            code=error.error_code,
        )
        status, message = _REFUSALS.get(
            error.error_code,
            (503, "Webhook setup isn't available right now. Try again."),
        )
        code = error.error_code if error.error_code in _REFUSALS else UNAVAILABLE
        if code == "trigger_not_found":
            code = NOT_CONNECTED
        raise WebhookSetupRefused(status, code, message) from None


def _shown(answer: dict) -> dict:
    return {"event": answer["event"], "secret": answer["secret"]}


def _setup(target: Connection, answer: dict) -> dict:
    return {
        "server_id": target.server_id,
        "personal": target.personal,
        "can_manage": target.can_manage,
        "events": [_event(row) for row in answer.get("events") or []],
    }


def _event(row: dict) -> dict:
    health = row.get("health") or {}
    return {
        "event": row["event"],
        "description": row.get("description") or "",
        "webhook_url": _address(row),
        "secret_mode": row["secretMode"],
        "has_vendor_secret": bool(row.get("hasVendorSecret")),
        "vendor_secret_set_at": row.get("vendorSecretSetAt"),
        "vendor_issued": bool(row.get("vendorIssued")),
        "health": {
            "triggers": health.get("triggers") or 0,
            "last_received_at": health.get("lastReceivedAt"),
            "last_fired_at": health.get("lastFiredAt"),
            "last_status": health.get("lastStatus") or None,
        },
    }


def _address(row: dict) -> str | None:
    """Where the vendor sends the event. A gateway that was not told its public
    address is called at the one the dashboard shows, except by a vendor that
    signs the address: the gateway could not verify that signature."""
    if row.get("webhookUrl"):
        return str(row["webhookUrl"])
    if row.get("signsUrl"):
        return None
    base = (
        os.environ.get("AGENTCC_GATEWAY_PUBLIC_URL")
        or gateway_client.AGENTCC_GATEWAY_URL
    )
    return f"{base.rstrip('/')}{row['webhookPath']}"
