"""Durable Postgres-backed refresh-token families for ``POST /mcp/oauth/token/``.

Refresh tokens issued by ``POST /mcp/oauth/token/`` are recorded (as SHA-256
hashes) in families: one family per authorization. Every refresh rotates the
token: the presented token is marked used and a new one with a fresh lifetime
is issued in the same family. Presenting a token that was already used revokes
the whole family because either the client or an attacker is replaying it
(RFC 9700 section 4.14.2). Refreshes within one family are serialized with row
locks (always locking ``MCPConnection`` before ``MCPOAuthRefreshFamily`` to
prevent AB/BA deadlocks), so two concurrent refreshes with the same token
cannot both succeed and all state survives Redis flushes.

Access tokens name the family they were issued with (``refresh_family_id``).
When a family is revoked for any reason other than being superseded by a new
authorization, its access tokens stop working on ``/mcp`` immediately (read
from ``DEFAULT_DB_ALIAS`` so replica lag never re-admits a revoked family).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import UUID

import structlog
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_refresh_token import (
    MCPOAuthRefreshFamily,
    MCPOAuthRefreshToken,
)
from mcp_server.oauth_revocation import (
    connection_api_key_is_usable,
    connection_generation_matches,
    ensure_connection_generation,
    resolve_accessible_workspace,
    sync_grant_revocation_cache,
)
from mcp_server.oauth_utils import (
    generate_oauth_token,
    generate_refresh_token,
    hash_refresh_token,
    refresh_token_expiry,
    session_hash_matches,
)
from mcp_server.provider_refresh_grants import (
    complete_scope,
    family_id_for,
    marker_grant_id,
    scope_to_store,
    tool_groups,
)

logger = structlog.get_logger(__name__)

# A new authorization of the same client replaces its previous family. That is
# routine reconnection, not a compromise, so the previous family's access
# tokens keep their remaining lifetime unless a rotated refresh token of that
# family is later replayed (which escalates the reason to REUSE).
SUPERSEDED = "superseded"
REUSE = "refresh_token_reuse"
CONNECTION_REVOKED = "connection_revoked"


def family_revocation_ends_access_tokens(revoked_reason: str) -> bool:
    """Whether a family revoked for ``revoked_reason`` also ends the access
    tokens issued from it."""
    return revoked_reason != SUPERSEDED


def refresh_family_revocation_reason(payload: dict[str, Any]) -> str | None:
    """Why the access token's DB-backed refresh family is no longer valid, or None.

    Reads from ``DEFAULT_DB_ALIAS`` (primary) so replica lag cannot re-admit
    an access token whose family was just revoked on replay. Tokens minted
    without ``refresh_family_id`` (those of earlier releases, and SDK grants
    without a refresh token) return None.
    """
    family_id = payload.get("refresh_family_id")
    if not family_id:
        return None
    try:
        family = (
            MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS)
            .filter(pk=family_id)
            .values("revoked_at", "revoked_reason")
            .first()
        )
    except (ValueError, ValidationError):
        family = None
    if family is None:
        return "refresh_family_unknown"
    if family["revoked_at"] is not None and family_revocation_ends_access_tokens(
        family["revoked_reason"]
    ):
        return "refresh_family_revoked"
    return None


@dataclass(frozen=True)
class IssuedRefreshToken:
    token: str
    family_id: str


@dataclass(frozen=True)
class RefreshRotation:
    connection: MCPConnection | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    family_id: str | None = None
    consented_scope: tuple[str, ...] = ()
    error_reason: str | None = None
    error_description: str | None = None
    count_invalid_attempt: bool = True

    @property
    def ok(self) -> bool:
        return self.error_reason is None


def _normalize_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _mint(
    family: MCPOAuthRefreshFamily,
    *,
    user_id: Any,
    org_id: Any,
    client_id: str,
    scope: list[str],
    session_hash: str | None = None,
    connection_id: Any = None,
    connection_generation: Any = None,
    api_key_id: Any = None,
    now: datetime | None = None,
    mint_token: Callable[..., str] | None = None,
) -> str:
    expires_at = refresh_token_expiry(now)
    minter = mint_token or generate_refresh_token
    token = minter(
        user_id=user_id,
        org_id=org_id,
        client_id=client_id,
        scope=scope,
        session_hash=session_hash,
        connection_id=connection_id,
        connection_generation=connection_generation,
        api_key_id=api_key_id,
        expires_at=expires_at,
    )
    MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS).create(
        family=family,
        token_hash=hash_refresh_token(token),
        expires_at=expires_at,
    )
    return token


def revoke_family(
    family: MCPOAuthRefreshFamily | UUID | str,
    reason: str,
    now: datetime | None = None,
) -> None:
    family_id: UUID | str = (
        family.pk if isinstance(family, MCPOAuthRefreshFamily) else family
    )
    families = MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS).filter(
        pk=family_id
    )
    ended = families.filter(revoked_at__isnull=True).update(
        revoked_at=now or timezone.now(), revoked_reason=reason
    )
    if ended:
        mark_ended_grants(families)


def mark_ended_grants(families: QuerySet[MCPOAuthRefreshFamily]) -> None:
    """Write the cached markers of the grants that ended with ``families``.

    At ``/token``, pods of an earlier release renew a grant from its cached entry and
    never read the rows, so they learn only from the marker that it ended. The access
    tokens they issued there name no family and need it too. The marker is written
    after the commit, so a change that is rolled back ends nothing. It also ends
    access tokens, so a superseded family gets none.
    """
    grant_ids = [
        marker_grant_id(family_id, scope)
        for family_id, scope, reason in families.values_list(
            "pk", "scope", "revoked_reason"
        )
        if family_revocation_ends_access_tokens(reason)
    ]
    if grant_ids:
        transaction.on_commit(
            partial(sync_grant_revocation_cache, grant_ids), using=DEFAULT_DB_ALIAS
        )


def revoke_connection_refresh_families(
    connection_ids: Iterable[Any],
    *,
    reason: str = CONNECTION_REVOKED,
    now: datetime | None = None,
) -> int:
    """Revoke every active refresh-token family attached to ``connection_ids``."""
    ids = [cid for cid in connection_ids if cid is not None]
    if not ids:
        return 0
    now = now or timezone.now()
    families = MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS).filter(
        connection_id__in=ids
    )
    ended = families.filter(revoked_at__isnull=True).update(
        revoked_at=now, revoked_reason=reason
    )
    if ended:
        mark_ended_grants(families.filter(revoked_at=now))
    return ended


def issue_refresh_token(
    connection: MCPConnection,
    *,
    client_id: str,
    user_id: Any,
    org_id: Any,
    scope: list[str],
    session_hash: str | None = None,
    connection_generation: Any = None,
    api_key_id: Any = None,
    mint_token: Callable[..., str] | None = None,
) -> IssuedRefreshToken:
    """Start a new family for a fresh authorization of ``client_id``.

    Earlier active families of ``client_id`` on ``connection`` are marked
    ``SUPERSEDED`` so their refresh tokens stop working while their existing
    access tokens retain their remaining lifetime unless a rotated token is
    replayed.
    """
    now = timezone.now()
    scope = tool_groups(scope)
    with transaction.atomic():
        MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS).filter(
            connection=connection, client_id=client_id, revoked_at__isnull=True
        ).update(revoked_at=now, revoked_reason=SUPERSEDED)
        family = MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS).create(
            connection=connection, client_id=client_id, scope=list(scope)
        )
        token = _mint(
            family,
            user_id=user_id,
            org_id=org_id,
            client_id=client_id,
            scope=list(scope),
            session_hash=session_hash,
            connection_id=connection.pk,
            connection_generation=connection_generation,
            api_key_id=api_key_id,
            now=now,
            mint_token=mint_token,
        )
    return IssuedRefreshToken(token=token, family_id=str(family.pk))


def _adopt_legacy_token(
    token: str,
    token_hash: str,
    *,
    client_id: str,
    user_id: Any,
    org_id: Any,
    scope: list[str],
    expires_at: datetime | None = None,
    grant_id: str | None = None,
) -> MCPOAuthRefreshToken | None:
    """Give a refresh token issued before families existed a durable record.

    Only the active connection's currently stored refresh token qualifies. If
    another concurrent request already adopted and rotated it, return that
    existing record so the caller treats this duplicate presentation as reuse.

    A token that belongs to a grant of ``/token`` is recorded in the family that
    ``provider_refresh_grants`` would use, together with the grant id. Tokens of
    an earlier release do not name it, only their cached entry does.
    """
    from mcp_server.oauth_provider import cached_grant_id

    record_expiry = _normalize_utc(expires_at) or refresh_token_expiry()
    grant_id = grant_id or cached_grant_id(token)
    family_id = family_id_for(grant_id)
    try:
        with transaction.atomic():
            connection = (
                MCPConnection.no_workspace_objects.using(DEFAULT_DB_ALIAS)
                .select_for_update(of=("self",))
                .filter(
                    user_id=user_id,
                    organization_id=org_id,
                    oauth_refresh_token_encrypted=token,
                    is_active=True,
                    deleted=False,
                )
                .first()
            )
            if connection is None:
                return (
                    MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS)
                    .select_related("family")
                    .filter(token_hash=token_hash)
                    .first()
                )
            families = MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS)
            family, _ = families.get_or_create(
                id=family_id,
                defaults={
                    "connection": connection,
                    "client_id": client_id,
                    "scope": scope_to_store(
                        scope, family_id=family_id, grant_id=grant_id
                    ),
                },
            )
            MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS).create(
                family=family,
                token_hash=token_hash,
                expires_at=record_expiry,
            )
    except IntegrityError:
        # A concurrent request adopted it first.
        pass
    return (
        MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS)
        .select_related("family")
        .filter(token_hash=token_hash)
        .first()
    )


def rotate_refresh_token(
    token: str,
    *,
    client_id: str,
    user_id: Any,
    org_id: Any,
    scope: list[str],
    session_hash: str | None = None,
    expected_connection_id: Any = None,
    expected_generation: Any = None,
    expected_api_key_id: Any = None,
    token_expires_at: datetime | None = None,
    grant_id: str | None = None,
    mint_access_token: Callable[..., tuple[str, datetime]] | None = None,
    mint_refresh_token: Callable[..., str] | None = None,
) -> RefreshRotation:
    """Serialize, validate, and rotate ``token`` within its DB-backed family."""
    scope = tool_groups(scope)
    token_hash = hash_refresh_token(token)
    record = (
        MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS)
        .select_related("family")
        .filter(token_hash=token_hash)
        .first()
    )
    if record is None:
        record = _adopt_legacy_token(
            token,
            token_hash,
            client_id=client_id,
            user_id=user_id,
            org_id=org_id,
            scope=scope,
            expires_at=token_expires_at,
            grant_id=grant_id,
        )
        if record is None:
            return RefreshRotation(error_reason="refresh_connection_not_found")

    now = timezone.now()
    normalized_token_expiry = _normalize_utc(token_expires_at)
    access_minter = mint_access_token or generate_oauth_token

    # Mint the successor access token outside the MCPConnection row lock so a
    # concurrent connection revocation can commit while minting is in flight,
    # and the locked re-check below aborts cleanly instead of deadlocking.
    pre_access_token: str | None = None
    pre_access_expires_at: datetime | None = None
    preflight_family = record.family
    if (
        preflight_family.client_id == client_id
        and preflight_family.revoked_at is None
        and record.used_at is None
        and record.expires_at > now
        and (normalized_token_expiry is None or normalized_token_expiry > now)
    ):
        preflight_conn = (
            MCPConnection.no_workspace_objects.using(DEFAULT_DB_ALIAS)
            .select_related("user", "organization")
            .filter(
                pk=preflight_family.connection_id,
                user_id=user_id,
                organization_id=org_id,
                is_active=True,
                deleted=False,
            )
            .first()
        )
        if (
            preflight_conn is not None
            and preflight_conn.workspace_id is not None
            and preflight_conn.user.is_active
            and session_hash_matches(preflight_conn.user, session_hash)
        ):
            pre_ws, pre_ws_ok = resolve_accessible_workspace(
                preflight_conn.user,
                preflight_conn.organization,
                preflight_conn.workspace_id,
            )
            if (
                preflight_conn.user.get_membership_level(preflight_conn.organization)
                is not None
                and pre_ws_ok
                and pre_ws is not None
                and (
                    expected_connection_id is None
                    or str(preflight_conn.pk) == str(expected_connection_id)
                )
                and (
                    expected_generation is None
                    or connection_generation_matches(
                        preflight_conn.pk,
                        expected_generation,
                        connection=preflight_conn,
                    )
                )
                and connection_api_key_is_usable(
                    preflight_conn, expected_api_key_id=expected_api_key_id
                )
            ):
                pre_scope = (
                    tool_groups(preflight_family.scope)
                    if preflight_family.scope is not None
                    else list(scope)
                )
                pre_gen = (
                    str(expected_generation)
                    if expected_generation is not None
                    else ensure_connection_generation(
                        preflight_conn.pk, connection=preflight_conn
                    )
                )
                if expected_api_key_id is not None:
                    pre_api_key_id: str | None = str(expected_api_key_id)
                elif preflight_conn.api_key_id is not None:
                    pre_api_key_id = str(preflight_conn.api_key_id)
                else:
                    pre_api_key_id = None
                pre_access_token, pre_access_expires_at = access_minter(
                    user_id=user_id,
                    org_id=org_id,
                    workspace_id=str(pre_ws.id),
                    client_id=client_id,
                    scope=pre_scope,
                    session_hash=preflight_conn.user.get_session_auth_hash(),
                    connection_id=preflight_conn.pk,
                    connection_generation=pre_gen,
                    api_key_id=pre_api_key_id,
                    db_backed=True,
                    refresh_family_id=str(preflight_family.pk),
                )

    now = timezone.now()
    with transaction.atomic():
        # Always lock MCPConnection before MCPOAuthRefreshFamily (matching
        # authorization-code exchange) to prevent AB/BA deadlocks.
        locked = (
            MCPConnection.no_workspace_objects.using(DEFAULT_DB_ALIAS)
            .select_for_update(of=("self",))
            .select_related("user", "organization")
            .filter(pk=record.family.connection_id)
            .first()
        )
        try:
            family = (
                MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS)
                .select_for_update()
                .get(pk=record.family_id)
            )
            record = MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS).get(
                pk=record.pk
            )
        except (MCPOAuthRefreshFamily.DoesNotExist, MCPOAuthRefreshToken.DoesNotExist):
            return RefreshRotation(error_reason="refresh_connection_not_found")

        if family.client_id != client_id:
            return RefreshRotation(error_reason="refresh_token_client_mismatch")

        if family.revoked_at is not None:
            if record.used_at is not None and family.revoked_reason == SUPERSEDED:
                # A rotated token of a superseded family is still a replay:
                # someone else rotated it. Escalate so the family's access
                # tokens end immediately as well.
                ended = MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS).filter(
                    pk=family.pk
                )
                ended.update(revoked_reason=REUSE)
                mark_ended_grants(ended)
                logger.warning(
                    "oauth_refresh_token_reuse_detected",
                    client_id=client_id,
                    user_id=str(user_id),
                    family_id=str(family.pk),
                )
            return RefreshRotation(
                error_reason="refresh_token_revoked",
                count_invalid_attempt=family.revoked_reason
                not in (CONNECTION_REVOKED, "api_key_revoked", "principal_revoked"),
            )

        if record.used_at is not None:
            revoke_family(family, REUSE, now)
            logger.warning(
                "oauth_refresh_token_reuse_detected",
                client_id=client_id,
                user_id=str(user_id),
                family_id=str(family.pk),
            )
            return RefreshRotation(error_reason="refresh_token_reuse")

        if record.expires_at <= now or (
            normalized_token_expiry is not None and normalized_token_expiry <= now
        ):
            return RefreshRotation(error_reason="refresh_token_expired")

        if (
            locked is None
            or str(locked.user_id) != str(user_id)
            or str(locked.organization_id) != str(org_id)
            or not locked.is_active
            or locked.deleted
        ):
            return RefreshRotation(error_reason="refresh_connection_not_found")

        if not locked.user.is_active or not session_hash_matches(
            locked.user, session_hash
        ):
            return RefreshRotation(
                error_reason="refresh_session_invalidated",
                error_description="Authorize again to renew this grant",
            )

        if locked.workspace_id is None:
            return RefreshRotation(
                error_reason="connection_missing_workspace",
                error_description="Authorize again to renew this grant",
                count_invalid_attempt=False,
            )

        workspace, workspace_ok = resolve_accessible_workspace(
            locked.user,
            locked.organization,
            locked.workspace_id,
        )
        if (
            locked.user.get_membership_level(locked.organization) is None
            or not workspace_ok
            or workspace is None
            or (
                expected_connection_id is not None
                and str(locked.pk) != str(expected_connection_id)
            )
            or (
                expected_generation is not None
                and not connection_generation_matches(
                    locked.pk, expected_generation, connection=locked
                )
            )
            or not connection_api_key_is_usable(
                locked, expected_api_key_id=expected_api_key_id
            )
        ):
            return RefreshRotation(
                error_reason="grant_no_longer_active",
                error_description="Authorize again to renew this grant",
                count_invalid_attempt=False,
            )

        complete_scope(family, scope=scope, grant_id=grant_id)
        consented_scope = (
            tool_groups(family.scope) if family.scope is not None else list(scope)
        )

        active_generation = (
            str(expected_generation)
            if expected_generation is not None
            else ensure_connection_generation(locked.pk, connection=locked)
        )
        if expected_api_key_id is not None:
            active_api_key_id: str | None = str(expected_api_key_id)
        elif locked.api_key_id is not None:
            active_api_key_id = str(locked.api_key_id)
        else:
            active_api_key_id = None

        user_session_hash = locked.user.get_session_auth_hash()

        MCPOAuthRefreshToken.objects.using(DEFAULT_DB_ALIAS).filter(
            pk=record.pk
        ).update(used_at=now)

        new_refresh_token = _mint(
            family,
            user_id=user_id,
            org_id=org_id,
            client_id=client_id,
            scope=consented_scope,
            session_hash=user_session_hash,
            connection_id=locked.pk,
            connection_generation=active_generation,
            api_key_id=active_api_key_id,
            now=now,
            mint_token=mint_refresh_token,
        )
        if pre_access_token is not None and pre_access_expires_at is not None:
            access_token = pre_access_token
            access_expires_at = pre_access_expires_at
        else:
            access_token, access_expires_at = access_minter(
                user_id=user_id,
                org_id=org_id,
                workspace_id=str(workspace.id),
                client_id=client_id,
                scope=consented_scope,
                session_hash=user_session_hash,
                connection_id=locked.pk,
                connection_generation=active_generation,
                api_key_id=active_api_key_id,
                db_backed=True,
                refresh_family_id=str(family.pk),
            )

        updated = (
            MCPConnection.no_workspace_objects.using(DEFAULT_DB_ALIAS)
            .filter(
                pk=locked.pk,
                user_id=user_id,
                organization_id=org_id,
                workspace_id=locked.workspace_id,
                is_active=True,
                deleted=False,
            )
            .update(
                oauth_token_encrypted=access_token,
                oauth_token_expires_at=access_expires_at,
                oauth_refresh_token_encrypted=new_refresh_token,
                updated_at=now,
            )
        )
        if not updated:
            transaction.set_rollback(True)
            return RefreshRotation(
                error_reason="connection_revoked_during_update",
                error_description="Authorize again to renew this grant",
                count_invalid_attempt=False,
            )

    return RefreshRotation(
        connection=locked,
        access_token=access_token,
        refresh_token=new_refresh_token,
        family_id=str(family.pk),
        consented_scope=tuple(consented_scope),
    )
