"""PostgreSQL records of the refresh grants issued by ``POST /token``.

``FutureAGIOAuthProvider`` serves ``/token`` and ``/revoke`` for MCP clients that
register themselves. Each of its grants is one ``MCPOAuthRefreshFamily`` with one
``MCPOAuthRefreshToken`` row per refresh token. These rows decide whether a
refresh token exists, was used, has expired or was revoked. The cache holds
copies, so a grant outlives the eviction of its cached entry.

Only token hashes reach this module.

A grant of an earlier release has an id that is not the id of its family. Its
cached markers are written under that id, so the family keeps it: as one entry of
its ``scope`` list, next to the tool groups. Read the list only through
``tool_groups`` and ``recorded_grant_id``, which take the two apart.

``refresh_tokens`` serves ``POST /mcp/oauth/token/`` from the same tables, but its
rules differ: there a new authorization replaces the client's earlier one, and a
renewal stores the tokens on the connection. Here two sessions that share a
registration both keep working, and the connection is not written.

Every function that writes limits how long it waits for a lock. A worker runs all
its OAuth requests on one thread, so one long wait would hold up every client.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4, uuid5

from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import QuerySet
from django.utils import timezone

from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_refresh_token import (
    MCPOAuthRefreshFamily,
    MCPOAuthRefreshToken,
)
from mcp_server.oauth_utils import refresh_token_ttl_seconds

CLIENT_REVOKED = "client_revoked"
LOCK_WAIT = "2s"

# Never change this value: it maps the grant ids of earlier releases, which are
# not UUIDs, to family ids, and every pod has to arrive at the same one.
_GRANT_NAMESPACE = UUID("e35ef4ad-a925-48f4-875a-939f114f4307")

# Starts the entry of a family's scope list that holds the grant id. No tool group
# is named like this, and a requested scope that is gets left out.
_GRANT_ID_ENTRY = "grant_id:"


class GrantUnavailableError(Exception):
    """The refresh token was used, was revoked or expired since it was loaded."""


@dataclass(frozen=True)
class StoredRefresh:
    """What the rows know about one refresh token. The user, organization and
    workspace are those of the connection the grant belongs to. ``grant_id`` is the
    id the grant's cached markers use."""

    family_id: str
    grant_id: str
    client_id: str
    connection_id: str
    user_id: str
    organization_id: str
    workspace_id: str | None
    scope: tuple[str, ...] | None
    expires_at: datetime
    used: bool
    revoked: bool


def family_id_for(grant_id: str | None) -> str:
    """The family a grant id names, the same on every pod. A token without a
    grant id starts a family of its own."""
    if not grant_id:
        return str(uuid4())
    try:
        return str(UUID(grant_id))
    except ValueError:
        return str(uuid5(_GRANT_NAMESPACE, grant_id))


def tool_groups(scope: Iterable[str]) -> list[str]:
    """``scope`` without the entry for a grant id. Every scope that was requested
    or read from a family passes through here before a token, a cached record or a
    response carries it."""
    return [group for group in scope if not group.startswith(_GRANT_ID_ENTRY)]


def recorded_grant_id(scope: Iterable[str] | None) -> str | None:
    """The grant id in a family's scope list. None if it is the family's own id."""
    for entry in scope or ():
        if entry.startswith(_GRANT_ID_ENTRY):
            return entry.removeprefix(_GRANT_ID_ENTRY)
    return None


def marker_grant_id(family_id: UUID, scope: Iterable[str] | None) -> str:
    """The id that the cached markers of a grant are written under: the one in its
    scope list, else that of its family. The two cannot be confused, because no grant
    id of an earlier release is a UUID."""
    return recorded_grant_id(scope) or str(family_id)


def scope_to_store(
    scope: Iterable[str], *, family_id: str, grant_id: str | None
) -> list[str]:
    """The scope list of a family, with the grant id if it is another one."""
    stored = tool_groups(scope)
    if grant_id and grant_id != family_id:
        stored.append(f"{_GRANT_ID_ENTRY}{grant_id}")
    return stored


def complete_scope(
    family: MCPOAuthRefreshFamily, *, scope: Iterable[str], grant_id: str | None
) -> None:
    """Add what an earlier release left out of a family: its scope list, or the grant
    id that its token names. The caller holds the lock on the family."""
    family_id = str(family.pk)
    if family.scope is not None:
        if (
            not grant_id
            or grant_id == family_id
            or recorded_grant_id(family.scope) is not None
        ):
            return
        scope = family.scope
    family.scope = scope_to_store(scope, family_id=family_id, grant_id=grant_id)
    family.save(update_fields=["scope"])


def _families() -> QuerySet[MCPOAuthRefreshFamily]:
    return MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS)


def _tokens() -> QuerySet[MCPOAuthRefreshToken]:
    return MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS)


def _bound_lock_wait() -> None:
    """Limit every lock wait of the open transaction, its COMMIT included."""
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [LOCK_WAIT])


def _connection_exists(connection_id: str | None) -> bool:
    try:
        pk = UUID(str(connection_id))
    except ValueError:
        return False
    # The base manager also sees a disabled or deleted connection.
    return MCPConnection._base_manager.using(DEFAULT_DB_ALIAS).filter(pk=pk).exists()


def find(*, token_hash: str) -> StoredRefresh | None:
    """The recorded refresh token with this hash, or None."""
    row = (
        _tokens()
        .select_related("family__connection")
        .filter(token_hash=token_hash)
        .first()
    )
    if row is None:
        return None
    family = row.family
    connection = family.connection
    return StoredRefresh(
        family_id=str(family.pk),
        grant_id=marker_grant_id(family.pk, family.scope),
        client_id=family.client_id,
        connection_id=str(family.connection_id),
        user_id=str(connection.user_id),
        organization_id=str(connection.organization_id),
        workspace_id=(
            str(connection.workspace_id)
            if connection.workspace_id is not None
            else None
        ),
        scope=None if family.scope is None else tuple(tool_groups(family.scope)),
        expires_at=row.expires_at,
        used=row.used_at is not None,
        revoked=family.revoked_at is not None,
    )


def issue(
    *,
    family_id: str,
    connection_id: str,
    client_id: str,
    scope: Sequence[str],
    token_hash: str,
    expires_at: datetime,
) -> None:
    """Record a new grant and its first refresh token."""
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        _bound_lock_wait()
        family = _families().create(
            id=family_id,
            connection_id=connection_id,
            client_id=client_id,
            scope=tool_groups(scope),
        )
        _tokens().create(family=family, token_hash=token_hash, expires_at=expires_at)


def discard(*, family_id: str) -> None:
    """Remove a grant whose tokens never reached the client."""
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        _bound_lock_wait()
        _families().filter(pk=family_id).delete()


def rotate(
    *,
    family_id: str,
    grant_id: str,
    connection_id: str | None,
    client_id: str,
    scope: Sequence[str],
    token_hash: str,
    token_expires_at: datetime | None,
    recorded: bool,
    successor_hash: str,
    successor_expires_at: datetime,
    publish: Callable[[], None],
) -> None:
    """Use up one refresh token, record its successor and publish the new pair.

    ``recorded`` is False for a token that so far lived only in the cache. Its
    grant is recorded here first, together with ``grant_id``, and with
    ``token_expires_at`` as the token's expiry.

    ``publish`` runs last and inside the transaction. If it raises, the rows roll
    back and the presented token stays valid. Raises ``GrantUnavailableError``
    when the token can no longer be renewed.
    """
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        _bound_lock_wait()
        if not recorded:
            if connection_id is None:
                raise GrantUnavailableError
            _families().get_or_create(
                id=family_id,
                defaults={
                    "connection_id": connection_id,
                    "client_id": client_id,
                    "scope": scope_to_store(
                        scope, family_id=family_id, grant_id=grant_id
                    ),
                },
            )
        family = _families().select_for_update().filter(pk=family_id).first()
        if (
            family is None
            or family.revoked_at is not None
            or family.client_id != client_id
            or str(family.connection_id) != str(connection_id)
        ):
            raise GrantUnavailableError
        if not recorded:
            row, created = _tokens().get_or_create(
                token_hash=token_hash,
                defaults={"family": family, "expires_at": token_expires_at},
            )
            if created:
                # A grant is one chain. If a pod of an earlier release renewed it,
                # the token that was current here has been used. Only the request
                # that records the newer token may conclude that.
                _tokens().filter(family=family, used_at__isnull=True).exclude(
                    pk=row.pk
                ).update(used_at=timezone.now())
            # Wait for the connection row now. At COMMIT the cached entry, the only
            # copy of this token, would already be consumed.
            connections[DEFAULT_DB_ALIAS].check_constraints()
        # Read the clock only now, after every wait for a lock: a token that has
        # expired in the meantime is not renewed.
        now = timezone.now()
        claimed = (
            _tokens()
            .filter(
                family=family,
                token_hash=token_hash,
                used_at__isnull=True,
                expires_at__gt=now,
            )
            .update(used_at=now)
        )
        if claimed != 1:
            raise GrantUnavailableError
        complete_scope(family, scope=scope, grant_id=grant_id)
        _tokens().create(
            family=family,
            token_hash=successor_hash,
            expires_at=successor_expires_at,
        )
        _tokens().filter(
            family=family,
            used_at__lt=now - timedelta(seconds=refresh_token_ttl_seconds()),
        ).delete()
        publish()


def end(
    *,
    family_id: str,
    reason: str,
    grant_id: str | None = None,
    connection_id: str | None = None,
    client_id: str = "",
    scope: Sequence[str] = (),
) -> None:
    """End a grant. One that was never recorded gets an ended family, so that a
    cached entry which outlives its markers cannot be recorded later. The token that
    ends it may not name the grant id, so the marker is written from the row."""
    from mcp_server.refresh_tokens import mark_ended_grants

    now = timezone.now()
    with transaction.atomic(using=DEFAULT_DB_ALIAS):
        _bound_lock_wait()
        if _connection_exists(connection_id):
            _families().get_or_create(
                id=family_id,
                defaults={
                    "connection_id": connection_id,
                    "client_id": client_id,
                    "scope": scope_to_store(
                        scope, family_id=family_id, grant_id=grant_id
                    ),
                    "revoked_at": now,
                    "revoked_reason": reason,
                },
            )
        # Also ends a family another request recorded a moment ago.
        family = _families().filter(pk=family_id)
        family.filter(revoked_at__isnull=True).update(
            revoked_at=now, revoked_reason=reason
        )
        mark_ended_grants(family)
