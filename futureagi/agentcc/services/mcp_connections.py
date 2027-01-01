"""A member's own accounts on the organization's per-person MCP servers,
as the console's "Your accounts" panel reads them:
``GET /agentcc/mcp/connect/``.

One row per server where the caller may connect their own account, or still
holds one:

- every server in the organization's active config whose credential mode is
  ``per_user``, except one carrying catalogue provenance whose sign-in is not
  served;
- every server where the caller holds an OAuth connection that is not
  revoked or still has cleanup pending, including a changed or removed server.

A row carries only what is the caller's own: their connection's state and
times. Never another member's connection, the organization's shared account,
a token, a client secret, or the organization's OAuth app's client id. The
read makes no network call and stores nothing.
"""

from dataclasses import dataclass

from django.db.models import BooleanField, Case, Value, When
from django.utils import timezone

from accounts.models import Organization, User
from agentcc import mcp_features
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import has_catalog_ref_key
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import mcp_shared_oauth as shared_account
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services import microsoft_connect_gate as microsoft
from agentcc.services.mcp_connect_clients import OrgClientUnreadable
from agentcc.services.mcp_connection_cleanup import pending, revocation_outcome
from agentcc.services.mcp_credentials import SERVER_ID, origin_of
from agentcc.services.microsoft_client_identity import unproven_microsoft_grant

Kind = AgentccMCPCredential.Kind
Scope = AgentccMCPCredential.Scope
Status = AgentccMCPCredential.Status

READY = "ready"
NEEDS_ADMIN = "needs_admin"
UNKNOWN = "unknown"
UNAVAILABLE = "unavailable"

ORG_OAUTH_APP = "org_oauth_app"
PLATFORM_OAUTH_APP = "platform_oauth_app"
OAUTH_CLIENT_UNREADABLE = "oauth_client_unreadable"
CLIENT_NOT_CONFIRMED = "client_not_confirmed"
REGISTERS_BY_ITSELF = "registers_by_itself"
MCP_OFF = "mcp_off"
PER_USER_CHANNEL_OFF = "per_user_channel_off"
SERVER_CHANGED = "server_changed"
SIGN_IN_NOT_SERVED = "sign_in_not_served"
ORG_OAUTH_APP_REQUIRED = "org_oauth_app_required"

START_PATH = "/agentcc/mcp/connect/{}/start/"
DISCONNECT_PATH = "/agentcc/mcp/connect/{}/"


@dataclass(frozen=True)
class _Server:
    """What the panel needs of one config entry."""

    entry: dict | None
    per_user: bool
    url: str
    from_catalogue: bool


def own_connections(
    org: Organization, user: User, server_id: str | None = None
) -> list[dict]:
    """Return the caller's own per-user MCP connection rows, ordered by server_id.

    Raises ``ConnectRefused`` (``not_member``, 403) when ``user`` is not a member
    of ``org``.
    """
    if not connect.is_member(user, org):
        raise connect.ConnectRefused(
            "not_member", "not a member of this organization", 403
        )
    mcp = _active_mcp(org)
    raw_servers = mcp.get("servers")
    servers: dict = raw_servers if isinstance(raw_servers, dict) else {}
    rows = _own_rows(org, user, server_id)
    ids = {
        sid
        for sid, entry in servers.items()
        if _listed(sid, entry) and (server_id is None or sid == server_id)
    }
    ids.update(
        row.server_id for row in rows if row.status != Status.REVOKED or pending(row)
    )
    channel_on = connect.internal_secret() is not None
    mcp_on = mcp.get("enabled") is True
    result = []
    for sid in sorted(ids):
        if not mcp_features.server_visible(servers.get(sid)):
            continue
        server = _server(servers.get(sid))
        mine = [row for row in rows if row.server_id == sid]
        result.append(
            _row(org, sid, server, mine, mcp_on=mcp_on, channel_on=channel_on)
        )
    return result


def shared_starts(org: Organization, user: User | None, server_ids) -> dict[str, dict]:
    """The sign-ins of the organization's one account that ``user`` can start
    now, by server id: ``start`` and ``start_url`` as in a member's own row.
    Empty for anyone but an Owner or Admin; a server that is not ready is left
    out."""
    if not server_ids or not shared_account.is_admin(user, org):
        return {}
    mcp = _active_mcp(org)
    raw_servers = mcp.get("servers")
    servers: dict = raw_servers if isinstance(raw_servers, dict) else {}
    channel_on = connect.internal_secret() is not None
    mcp_on = mcp.get("enabled") is True
    starts = {}
    for server_id in server_ids:
        entry = servers.get(server_id)
        if not mcp_features.server_visible(entry):
            continue
        state, reason = _readiness(
            org, server_id, _server(entry), mcp_on, channel_on, shared=True
        )
        if state == READY:
            starts[server_id] = {
                "start": {"state": state, "reason": reason},
                "start_url": START_PATH.format(server_id),
            }
    return starts


def _active_mcp(org: Organization) -> dict:
    mcp = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        )
        .values_list("mcp", flat=True)
        .first()
    )
    return mcp if isinstance(mcp, dict) else {}


def _own_rows(org, user, server_id) -> list[AgentccMCPCredential]:
    rows = (
        AgentccMCPCredential.objects.filter(
            organization=org,
            scope=Scope.USER,
            user=user,
            kind=Kind.OAUTH,
        )
        .defer("encrypted_secret")
        .annotate(
            has_refresh=Case(
                When(encrypted_refresh__gt="", then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .defer("encrypted_refresh")
    )
    if server_id is not None:
        rows = rows.filter(server_id=server_id)
    return list(rows.order_by("server_id", "-created_at"))


def _listed(server_id: object, entry: object) -> bool:
    if not (isinstance(server_id, str) and SERVER_ID.fullmatch(server_id)):
        return False
    if not isinstance(entry, dict):
        return False
    credential = entry.get("credential")
    return (
        isinstance(credential, dict)
        and credential.get("mode") == "per_user"
        and (not has_catalog_ref_key(entry) or _signs_in(entry))
    )


def _signs_in(entry: dict) -> bool:
    """Whether a catalogue app connects each person's account by a sign-in
    that is served: one set up through its OAuth app, or FutureAGI's own
    provider of an app that the gateway admits."""
    # Lazy to avoid the connect/catalogue import cycle.
    from agentcc.services.connector_mcp_oauth_app import is_catalog_oauth

    return is_catalog_oauth(entry) or _served_pilot(entry)


def _served_pilot(entry: dict) -> bool:
    """Whether ``connector_k2`` signs people in to this server: FutureAGI's own
    provider of an app, and the gateway admits its calls."""
    from agentcc.services import connector_k2

    return connector_k2.gateway_serves(entry) and connector_k2.pilot(entry) is not None


def _server(entry: object) -> _Server:
    if not isinstance(entry, dict):
        return _Server(entry=None, per_user=False, url="", from_catalogue=False)
    credential = entry.get("credential")
    per_user = isinstance(credential, dict) and credential.get("mode") == "per_user"
    raw_url = entry.get("url")
    url = raw_url if isinstance(raw_url, str) else ""
    return _Server(
        entry=entry,
        per_user=per_user,
        url=url,
        from_catalogue=has_catalog_ref_key(entry),
    )


def _row(
    org: Organization,
    server_id: str,
    server: _Server,
    mine: list[AgentccMCPCredential],
    *,
    mcp_on: bool,
    channel_on: bool,
) -> dict:
    active = next((row for row in mine if row.status == Status.ACTIVE), None)
    current = active or (mine[0] if mine else None)
    held = active is not None or any(pending(row) for row in mine)
    cleanup_pending = any(pending(row) for row in mine)
    issuer = current.oauth_issuer if current is not None else None
    state, reason, _registered = _start(
        org, server_id, server, mcp_on, channel_on, issuer=issuer
    )
    status = _projected_status(current, server)
    if reason == microsoft.CODE and status == Status.ACTIVE:
        status = Status.NEEDS_REAUTH.value
    if reason != microsoft.CODE and any(row.gateway_purge_pending for row in mine):
        state, reason = UNAVAILABLE, "cleanup_pending"
    return {
        "server_id": server_id,
        "connected": bool(
            status == Status.ACTIVE
            and reason != microsoft.CODE
            and server.per_user
            and mcp_on
            and channel_on
            and server.entry is not None
            and server.entry.get("enabled", True) is True
            and not cleanup_pending
        ),
        "cleanup_pending": cleanup_pending,
        "upstream_revocation": revocation_outcome(current),
        "status": status,
        "connected_at": current.created_at if current is not None else None,
        "rotated_at": current.rotated_at if current is not None else None,
        "start": {"state": state, "reason": reason},
        "start_url": START_PATH.format(server_id) if state == READY else None,
        "disconnect_url": DISCONNECT_PATH.format(server_id) if held else None,
    }


def _projected_status(
    current: AgentccMCPCredential | None, server: _Server
) -> str | None:
    if current is None:
        return None
    if current.status != Status.ACTIVE:
        return current.status
    if (
        server.per_user
        and server.url
        and (not current.origin or origin_of(server.url) != current.origin)
    ):
        return Status.NEEDS_REAUTH.value
    has_refresh = bool(getattr(current, "has_refresh", False))
    if (
        current.token_expires_at is not None
        and current.token_expires_at <= timezone.now()
        and not has_refresh
    ):
        return Status.EXPIRED.value
    if unproven_microsoft_grant(
        current.oauth_client_id, (current.origin, current.oauth_issuer)
    ):
        return Status.NEEDS_REAUTH.value
    return current.status


def _start(
    org: Organization,
    server_id: str,
    server: _Server,
    mcp_on: bool,
    channel_on: bool,
    *,
    issuer: str | None = None,
) -> tuple[str, str, str | None]:
    state, reason = _readiness(
        org, server_id, server, mcp_on, channel_on, issuer=issuer
    )
    return state, reason, None


def _readiness(
    org: Organization,
    server_id: str,
    server: _Server,
    mcp_on: bool,
    channel_on: bool,
    *,
    issuer: str | None = None,
    shared: bool = False,
) -> tuple[str, str]:
    """Whether a sign-in can start now, and why: of a person's own account, or
    with ``shared`` of the organization's one."""
    if microsoft.blocked(server.entry, server_id=server_id, issuer=issuer):
        return UNAVAILABLE, microsoft.CODE
    if server.from_catalogue:
        # Lazy to avoid the connect/catalogue import cycle.
        from agentcc.services.connector_k2 import held_back

        if held_back(server.entry):
            return UNAVAILABLE, SIGN_IN_NOT_SERVED
    signs_in = (
        shared_account.is_shared_oauth(server.entry) if shared else server.per_user
    )
    if not signs_in or server.entry is None:
        return UNAVAILABLE, SERVER_CHANGED
    if not mcp_on:
        return UNAVAILABLE, MCP_OFF
    if server.entry.get("enabled", True) is not True:
        return UNAVAILABLE, "server_disabled"
    if not channel_on:
        return UNAVAILABLE, PER_USER_CHANNEL_OFF
    try:
        client = connect_clients.resolve(org, server_id, server.entry)
    except OrgClientUnreadable:
        return NEEDS_ADMIN, OAUTH_CLIENT_UNREADABLE
    if server.from_catalogue and _served_pilot(server.entry):
        # Its start registers nothing, and takes the platform's client only
        # where the record admits it.
        from agentcc.services.connector_k2 import admits_platform

        if client is None or (
            client.source == connect_clients.PLATFORM
            and not admits_platform(server.entry)
        ):
            return NEEDS_ADMIN, ORG_OAUTH_APP_REQUIRED
    if client is None:
        if connect.confirmed_host(org, server_id):
            if server.from_catalogue and not mcp_features.app_registration_enabled():
                return NEEDS_ADMIN, ORG_OAUTH_APP_REQUIRED
            return READY, REGISTERS_BY_ITSELF
        return UNKNOWN, CLIENT_NOT_CONFIRMED
    if client.source == connect_clients.PLATFORM:
        return READY, PLATFORM_OAUTH_APP
    return READY, ORG_OAUTH_APP
