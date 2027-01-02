"""API keys and MCP grants made after a password was set through an invite link.

Whoever holds an invite link can set the account's password, and a link can be
shared before the person the address belongs to opens it. Once that person has
shown they read the address's mail (a completed password reset), they are
offered the API keys the account made since that password was set, and the MCP
access tokens of the older token endpoint stored on connection rows, each with
a way to revoke it. Connections made from MCP apps through the OAuth provider
are not listed or revoked here. Nothing is turned off on its own.

Revoking uses the paths that already exist: an API key is disabled the way the
keys page and the ``revoke_api_key`` tool disable one, and an MCP grant's access
token is revoked through the OAuth provider's ``revoke_token``.
"""

import datetime
from typing import Any

import structlog
from asgiref.sync import async_to_sync
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models.user import OrgApiKey, User

logger = structlog.get_logger(__name__)

# ``User.config`` keys holding ISO 8601 times. Kept in ``config`` so recording
# them needs no new column.
INVITE_PASSWORD_SET_AT = "invite_password_set_at"
PASSWORD_RESET_AT = "password_reset_at"

KIND_API_KEY = "api_key"
KIND_MCP_GRANT = "mcp_grant"
KINDS = (KIND_API_KEY, KIND_MCP_GRANT)

# The key types a person makes, each acting as them. ``can_switch_key`` names
# the same maker for each type.
_USER_KEY_TYPES = ("user", "mcp")
_MINTED_KEY_TYPES = ("coding_agent", "rl_trainer")

_KEY_LABELS = {
    "user": "API key",
    "mcp": "MCP key",
    "coding_agent": "Coding agent key",
    "rl_trainer": "RL trainer key",
}
# Tokens from the older MCP token endpoint, stored on the connection row. Named
# apart from connections made from MCP apps, which are not listed here.
MCP_GRANT_LABEL = "MCP access token (older connection)"


def stamp_config(config: dict | None, key: str) -> dict:
    """``config`` with ``key`` set to the current time. The caller saves it."""
    return {**(config or {}), key: timezone.now().isoformat()}


def _config_time(config: dict | None, key: str) -> datetime.datetime | None:
    value = (config or {}).get(key)
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return None
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, datetime.UTC)
    return parsed


def _stored_config(user: User) -> dict:
    """The account's ``config`` as stored now. A request's user object can be
    the one cached at sign-in, older than its row."""
    config = User.objects.filter(pk=user.pk).values_list("config", flat=True).first()
    return config if isinstance(config, dict) else {}


def invite_password_set_at(user: User) -> datetime.datetime | None:
    """When a password was set on this account through an invite link, or None
    if that was never recorded."""
    return _config_time(_stored_config(user), INVITE_PASSWORD_SET_AT)


def _api_keys(user: User, since: datetime.datetime) -> QuerySet:
    return OrgApiKey.no_workspace_objects.filter(
        Q(type__in=_USER_KEY_TYPES, user=user)
        | Q(type__in=_MINTED_KEY_TYPES, minted_by=user),
        created_at__gte=since,
    )


def _live_endpoint_families() -> QuerySet:
    """Refresh grants the older token endpoint can still renew. Its clients
    are listed in ``MCPOAuthClient``. App connections use other clients and are
    not listed or revoked here."""
    from mcp_server.models.oauth_client import MCPOAuthClient
    from mcp_server.models.oauth_refresh_token import MCPOAuthRefreshFamily

    return MCPOAuthRefreshFamily.objects.filter(
        revoked_at__isnull=True,
        client_id__in=MCPOAuthClient.objects.values("client_id"),
    )


def _mcp_grants(user: User, since: datetime.datetime) -> QuerySet:
    # Imported here: mcp_server depends on accounts.
    from mcp_server.models.connection import MCPConnection

    no_access = Q(oauth_token_encrypted__isnull=True) | Q(oauth_token_encrypted="")
    no_refresh = Q(oauth_refresh_token_encrypted__isnull=True) | Q(
        oauth_refresh_token_encrypted=""
    )
    return MCPConnection.no_workspace_objects.filter(
        user=user, created_at__gte=since
    ).filter(
        ~Q(no_access, no_refresh)
        | Exists(_live_endpoint_families().filter(connection=OuterRef("pk")))
    )


def list_credentials(user: User) -> dict[str, Any]:
    """What the account made since its invite-link password: names and times
    only, never a key or token. Empty when no such time is recorded."""
    config = _stored_config(user)
    since = _config_time(config, INVITE_PASSWORD_SET_AT)
    if since is None:
        return {"since": None, "mailbox_confirmed": False, "items": []}

    reset_at = _config_time(config, PASSWORD_RESET_AT)
    items: list[dict[str, Any]] = [
        {
            "id": key.id,
            "kind": KIND_API_KEY,
            "name": key.name,
            "label": _KEY_LABELS.get(key.type, "API key")
            + ("" if key.enabled else " (disabled)"),
            "created_at": key.created_at,
        }
        for key in _api_keys(user, since)
    ]
    items += [
        {
            "id": grant.id,
            "kind": KIND_MCP_GRANT,
            # The older token endpoint records no client name.
            "name": f"MCP access token, added {_display_time(grant.created_at)}"
            + (f", workspace {grant.workspace.name}" if grant.workspace else ""),
            "label": MCP_GRANT_LABEL,
            "created_at": grant.created_at,
        }
        for grant in _mcp_grants(user, since).select_related("workspace")
    ]
    items.sort(key=lambda item: item["created_at"])
    return {
        "since": since,
        "mailbox_confirmed": reset_at is not None and reset_at >= since,
        "items": items,
    }


def _disable_api_key(key_id) -> bool:
    """Disable the key the way ``revoke_api_key`` does. Writing ``expires_at``
    (unchanged under the lock) keeps the model's post-commit eviction of the
    key from collector caches, for a key already disabled too."""
    with transaction.atomic():
        key = (
            OrgApiKey.no_workspace_objects.select_for_update().filter(pk=key_id).first()
        )
        if key is None:
            return False
        key.enabled = False
        key.save(update_fields=["enabled", "expires_at", "updated_at"])
    return True


def _revoke_access_token(token: str, expires_at, user_id, org_id) -> None:
    """Revoke an MCP access token through the OAuth provider's revoke path."""
    from mcp_server.oauth_provider import FutureAGIAccessToken, FutureAGIOAuthProvider
    from mcp_server.oauth_utils import decrypt_oauth_token

    payload = decrypt_oauth_token(token) or {}
    access = FutureAGIAccessToken(
        token=token,
        client_id=str(payload.get("client_id") or ""),
        scopes=[],
        expires_at=int(expires_at.timestamp()) if expires_at else None,
        user_id=str(user_id),
        organization_id=str(org_id),
    )
    async_to_sync(FutureAGIOAuthProvider().revoke_token)(access)


def _revoke_mcp_grant(connection_id) -> bool:
    """Revoke the grant's access token and active endpoint refresh families,
    then clear the tokens the connection stores. App connections are not listed
    or revoked here."""
    from mcp_server.models.connection import MCPConnection
    from mcp_server.models.oauth_refresh_token import MCPOAuthRefreshFamily
    from mcp_server.refresh_tokens import CONNECTION_REVOKED, mark_ended_grants

    with transaction.atomic():
        grant = (
            MCPConnection.no_workspace_objects.select_for_update()
            .filter(pk=connection_id)
            .first()
        )
        if grant is None:
            return False
        now = timezone.now()
        ended = (
            _live_endpoint_families()
            .filter(connection_id=grant.pk)
            .update(revoked_at=now, revoked_reason=CONNECTION_REVOKED)
        )
        if ended:
            mark_ended_grants(
                MCPOAuthRefreshFamily.objects.using(DEFAULT_DB_ALIAS).filter(
                    connection_id=grant.pk, revoked_at=now
                )
            )
        if not (
            ended or grant.oauth_token_encrypted or grant.oauth_refresh_token_encrypted
        ):
            return False
        if grant.oauth_token_encrypted:
            _revoke_access_token(
                grant.oauth_token_encrypted,
                grant.oauth_token_expires_at,
                grant.user_id,
                grant.organization_id,
            )
        grant.oauth_token_encrypted = None
        grant.oauth_refresh_token_encrypted = None
        grant.oauth_token_expires_at = None
        grant.save(
            update_fields=[
                "oauth_token_encrypted",
                "oauth_refresh_token_encrypted",
                "oauth_token_expires_at",
            ]
        )
    return True


def revoke_credential(user: User, kind: str, credential_id) -> bool:
    """Revoke one listed item of ``user``. False when it is not one of theirs
    made since the invite-link password, or is an MCP grant already revoked."""
    since = invite_password_set_at(user)
    if since is None:
        return False
    if kind == KIND_API_KEY:
        if not _api_keys(user, since).filter(pk=credential_id).exists():
            return False
        revoked = _disable_api_key(credential_id)
    elif kind == KIND_MCP_GRANT:
        if not _mcp_grants(user, since).filter(pk=credential_id).exists():
            return False
        revoked = _revoke_mcp_grant(credential_id)
    else:
        return False
    if revoked:
        logger.info(
            "credential_since_invite_revoked",
            user_id=str(user.id),
            kind=kind,
            credential_id=str(credential_id),
        )
    return revoked


def revoke_all_credentials(user: User) -> int:
    """Revoke every listed item of ``user``; returns how many were revoked."""
    since = invite_password_set_at(user)
    if since is None:
        return 0
    revoked = 0
    for key_id in list(_api_keys(user, since).values_list("pk", flat=True)):
        revoked += revoke_credential(user, KIND_API_KEY, key_id)
    for grant_id in list(_mcp_grants(user, since).values_list("pk", flat=True)):
        revoked += revoke_credential(user, KIND_MCP_GRANT, grant_id)
    return revoked


def _display_time(value: datetime.datetime) -> str:
    return value.astimezone(datetime.UTC).strftime("%d %b %Y, %H:%M UTC")


def send_password_changed_notice(user: User) -> None:
    """After a completed reset, mail the account the list it can review, with a
    link to the page that revokes them. Sent only when an invite-link password
    time is recorded and something was made since; never names a secret.
    Best effort: a failure here never undoes the reset."""
    # Imported here so tests can replace them on tfc.utils.email.
    from tfc.utils import email as email_utils

    try:
        if not email_utils.email_delivery_configured():
            return
        listing = list_credentials(user)
        if not listing["items"]:
            return
        email_utils.email_helper(
            "Your Future AGI password was changed",
            "credentials_since_invite.html",
            {
                "since": _display_time(listing["since"]),
                "items": [
                    {
                        "name": item["name"],
                        "label": item["label"],
                        "created_at": _display_time(item["created_at"]),
                    }
                    for item in listing["items"]
                ],
            },
            [user.email],
        )
    except Exception:
        logger.exception("password_changed_notice_failed", user_id=str(user.id))
