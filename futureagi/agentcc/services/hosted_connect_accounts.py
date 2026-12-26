"""Hosted connect, slice 4: an organization lists and revokes the connections
its end users made (agentcc/docs/HOSTED-CONNECT-END-USERS.md, section 5).

Everything is scoped to one organization and to credentials of scope
``end_user``; a person's credential, the org's shared one, and another org's
rows are never read. Rows are returned value-free. A revoke runs the same
durable steps as a person's Disconnect (``mcp_connection_cleanup``): the row is
revoked and the obligations are persisted first, then the vendor is told and
the gateway is purged under the end user's slot, and a step that failed stays
owed and is retried by the next revoke of the same connection.
"""

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from agentcc.models.hosted_connect import AgentccEndUserConnectLink
from agentcc.models.mcp_credential import AgentccMCPCredential as Credential
from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
from agentcc.services import mcp_connection_cleanup as cleanup
from agentcc.services.org_config_writer import lock_org

SCOPE = "end_user"
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 25


@dataclass(frozen=True)
class Revoked:
    revoked: int
    gateway_synced: bool
    cleanup_pending: bool


def _rows(org):
    return Credential.objects.filter(organization=org, scope=SCOPE).select_related(
        "end_user"
    )


def list_connections(
    org, *, server_id=None, external_user_id=None, page=1, page_size=DEFAULT_PAGE_SIZE
):
    """``(rows, count)``: one page of the org's end-user connections, newest
    first. Each row is value-free: no token, header or issuer is selected."""
    queryset = _rows(org)
    if server_id:
        queryset = queryset.filter(server_id=server_id)
    if external_user_id:
        queryset = queryset.filter(end_user__external_user_id=external_user_id)
    queryset = queryset.order_by("-created_at", "pk")
    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    start = (max(1, int(page)) - 1) * page_size
    count = queryset.count()
    rows = [
        {
            "id": str(row.pk),
            "external_user_id": row.end_user.external_user_id,
            "server_id": row.server_id,
            "status": row.status,
            "connected_at": row.created_at,
        }
        for row in queryset[start : start + page_size]
    ]
    return rows, count


def revoke_one(org, credential_id):
    """Revoke one connection; ``None`` when the org has no such end-user
    connection. Revoking again retries only what is still owed."""
    row = _rows(org).filter(pk=credential_id).first()
    if row is None:
        return None
    return _revoke(org, [row])


def revoke_end_user(org, external_user_id, server_id=None):
    """Revoke every connection of one end user (or one server's)."""
    queryset = _rows(org).filter(end_user__external_user_id=external_user_id)
    if server_id:
        queryset = queryset.filter(server_id=server_id)
    rows = list(queryset)
    if not rows:
        # No connection yet: a connect the end user already started still ends.
        with transaction.atomic():
            lock_org(org.pk)
            _end_pending_connects(org, external_user_id, server_id)
    return _revoke(org, rows)


def _end_pending_connects(org, external_user_id, server_id=None):
    """Delete the connects in flight for one end user (and one server), so a
    callback for a connect started before the revoke answers ``invalid_state``
    and stores nothing, and end the end user's links that have not completed
    (opened or not, confirmed or not): their Continue and confirm refuse, so a
    link that has no connect state yet cannot recreate what was just revoked.
    Links already spent stay spent. Call under the org lock."""
    pending = AgentccMCPConnectState.objects.filter(
        organization=org,
        end_user__organization=org,
        end_user__external_user_id=external_user_id,
        mode=AgentccMCPConnectState.Mode.END_USER,
    )
    open_links = AgentccEndUserConnectLink.objects.filter(
        organization=org,
        end_user__organization=org,
        end_user__external_user_id=external_user_id,
        completed_at__isnull=True,
    )
    if server_id:
        pending = pending.filter(server_id=server_id)
        open_links = open_links.filter(server_id=server_id)
    pending.delete()
    open_links.update(completed_at=timezone.now())


def _revoke(org, rows) -> Revoked:
    if not rows:
        return Revoked(0, True, False)
    synced, pending = True, False
    groups = {}  # type: ignore[var-annotated]
    for row in rows:
        groups.setdefault((row.end_user.external_user_id, row.server_id), []).append(
            row
        )
    for (external_user_id, server_id), group in groups.items():
        with transaction.atomic():
            lock_org(org.pk)
            _end_pending_connects(org, external_user_id, server_id)
            locked = list(
                Credential.objects.select_for_update()
                .filter(pk__in=[r.pk for r in group], scope=SCOPE, organization=org)
                .filter(cleanup.UNFINISHED)
            )
            for row in locked:
                if row.kind == Credential.Kind.OAUTH:
                    cleanup.mark_revoked(row)
                else:
                    row.status = "revoked"
                    row.gateway_purge_pending = True
                    row.save(update_fields=["status", "gateway_purge_pending"])
        if not locked:
            continue
        _found, ok, owed = cleanup.finish(
            org, locked, None, end_user_id=external_user_id
        )
        synced = synced and ok
        pending = pending or owed
    return Revoked(len(rows), synced, pending)
