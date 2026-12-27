"""OAuth 2.0 Authorization Server Provider for MCP SDK integration.

Implements the OAuthAuthorizationServerProvider protocol using Django cache
(Redis-backed) for storage of clients, codes, and tokens.
"""

import base64
import hashlib
import json
import secrets
import threading
import time
from contextvars import ContextVar
from typing import Any, Literal, cast

import structlog
from asgiref.sync import sync_to_async
from django.core.cache import cache, caches
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, InterfaceError, close_old_connections
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import Field

from mcp_server.oauth_utils import (
    SCOPE_VERSION,
    is_allowed_redirect_uri,
    widen_pre_split_scopes,
)

logger = structlog.get_logger(__name__)
_DEFAULT_CACHE = cache
_COMMIT_EXCHANGE_LOCK = threading.Lock()

# Cache key prefixes
CLIENT_PREFIX = "mcp_oauth_client:"
CODE_PREFIX = "mcp_oauth_code:"
APPROVE_PREFIX = "mcp_oauth_approve:"
ACCESS_PREFIX = "mcp_oauth_access:"
REFRESH_PREFIX = "mcp_oauth_refresh:"
# Who registered a client and which account first used it.
CLIENT_META_PREFIX = "mcp_oauth_client_meta:"
# Separate key claimed with cache.add, whose backend operation is atomic.
CLIENT_OWNER_PREFIX = "mcp_oauth_client_owner:"
# Marks a revoked access token until it would have expired. Access tokens are
# encrypted and self-contained, so deleting the cached copy alone does not stop
# them from authenticating.
REVOKED_ACCESS_PREFIX = "mcp_oauth_revoked_access:"
# Tracks active cache-backed access tokens by hash so losing a revocation
# marker or flushing cache fails closed instead of resurrecting revoked tokens.
ACCESS_HASH_PREFIX = "mcp_oauth_access_hash:"
# Marks a refresh token revoked together with the access token issued with it.
# The access record holds only a hash of the refresh token, not the token.
REVOKED_REFRESH_PREFIX = "mcp_oauth_revoked_refresh:"
# Marks an entire OAuth grant family revoked across refresh rotations.
REVOKED_GRANT_PREFIX = "mcp_oauth_revoked_grant:"
# Records a refresh token consumed by rotation, keyed by its hash, so /revoke
# can still find an older token of a grant and end the whole family.
SPENT_REFRESH_PREFIX = "mcp_oauth_spent_refresh:"
# Per-principal grant indexes written at mint so deactivation/revocation deletes
# active refresh and access cache entries without scanning keys.
USER_GRANTS_INDEX_PREFIX = "mcp_oauth_user_grants:"
USER_ORG_GRANTS_INDEX_PREFIX = "mcp_oauth_user_org_grants:"
ORG_GRANTS_INDEX_PREFIX = "mcp_oauth_org_grants:"

# TTLs (seconds)
CLIENT_TTL = 30 * 24 * 3600  # 30 days
CODE_TTL = 10 * 60  # 10 minutes
ACCESS_TTL = 3600  # 1 hour
REFRESH_TTL = 30 * 24 * 3600  # 30 days
APPROVE_TTL = 10 * 60  # 10 minutes

# Set by the registration limit around a /register request: a short hash of the
# address the request came from, recorded with the client it creates.
registration_source: ContextVar[str | None] = ContextVar(
    "mcp_oauth_registration_source", default=None
)


def _principal_is_active(
    user_id, organization_id, session_hash: str | None = None
) -> bool:
    """Whether a token's user is still active, still a member of the token's
    organization, and still holds the session auth hash bound to the grant."""
    from django.core.exceptions import ValidationError

    from accounts.models.organization import Organization
    from accounts.models.user import User
    from mcp_server.oauth_utils import session_hash_matches

    try:
        user = User.objects.filter(id=user_id).first()
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError):
        return False
    if user is None or not user.is_active or organization is None:
        return False
    if not session_hash_matches(user, session_hash):
        return False
    return user.get_membership_level(organization) is not None


class AccountCheckUnavailable(Exception):
    """The account behind a refresh token could not be checked.

    Raised as a plain exception, not TokenError, so the token endpoint answers
    with a 5xx that clients retry, instead of a 4xx that some clients read as a
    lost grant and drop the refresh token."""


def _workspace_and_connection_is_active(
    user_id,
    organization_id,
    workspace_id=None,
    connection_id=None,
    connection_generation=None,
    api_key_id=None,
) -> bool:
    """Whether the token's workspace access and bound MCPConnection are still active."""
    from django.core.exceptions import ValidationError

    from accounts.models.organization import Organization
    from accounts.models.user import User
    from mcp_server.oauth_revocation import (
        connection_is_usable,
        resolve_accessible_workspace,
    )

    if not connection_id:
        return False
    try:
        user = User.objects.filter(id=user_id).first()
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError):
        return False
    if user is None or not user.is_active or organization is None:
        return False
    workspace, ok = resolve_accessible_workspace(user, organization, workspace_id)
    if not ok or workspace is None:
        return False
    return connection_is_usable(
        user,
        organization,
        workspace,
        connection_id=connection_id,
        require_row=True,
        expected_generation=connection_generation,
        require_generation=True,
        expected_api_key_id=api_key_id,
    )


def _grant_connection(
    user_id,
    organization_id,
    workspace_id=None,
    *,
    session_hash: str | None = None,
    connection_id=None,
    connection_generation=None,
    api_key_id=None,
    issued_at=None,
) -> tuple[str, str, str | None] | None:
    """Verify an authorization code's principal, session hash, workspace and
    connection, returning (connection_id, connection_generation, api_key_id) or None."""
    from django.core.exceptions import ValidationError

    from accounts.models.organization import Organization
    from accounts.models.user import User
    from mcp_server.oauth_revocation import (
        ensure_active_grant_connection,
        ensure_connection_generation,
        principal_revoked_since,
        resolve_accessible_workspace,
    )
    from mcp_server.oauth_utils import session_hash_matches

    if principal_revoked_since(
        user_id, organization_id, issued_at, fail_open_on_cache_error=True
    ):
        return None

    try:
        user = User.objects.filter(id=user_id).first()
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError):
        return None
    if user is None or not user.is_active or organization is None:
        return None
    if not session_hash_matches(user, session_hash):
        return None
    if user.get_membership_level(organization) is None:
        return None
    workspace, ok = resolve_accessible_workspace(user, organization, workspace_id)
    if not ok or workspace is None:
        return None
    connection = ensure_active_grant_connection(
        user,
        organization,
        workspace,
        connection_id=connection_id,
        expected_generation=connection_generation,
        expected_api_key_id=api_key_id,
        issued_at=issued_at,
    )
    if connection is None:
        return None
    generation = ensure_connection_generation(connection.pk, connection=connection)
    bound_api_key_id = (
        str(connection.api_key_id) if connection.api_key_id is not None else None
    )
    return str(connection.id), generation, bound_api_key_id


def _principal_is_active_on_fresh_connection(
    user_id,
    organization_id,
    workspace_id=None,
    connection_id=None,
    connection_generation=None,
    api_key_id=None,
    *,
    session_hash: str | None = None,
) -> bool:
    """Run the account, session hash, workspace and connection check with the
    connection handling Django's request cycle would give it. The OAuth app is
    served outside that cycle, so without this a connection the database has
    dropped is reused and fails."""
    close_old_connections()
    try:
        if not _principal_is_active(user_id, organization_id, session_hash):
            return False
        return _workspace_and_connection_is_active(
            user_id,
            organization_id,
            workspace_id,
            connection_id,
            connection_generation,
            api_key_id,
        )
    finally:
        close_old_connections()


def _grant_connection_on_fresh_connection(
    user_id,
    organization_id,
    workspace_id=None,
    *,
    session_hash: str | None = None,
    connection_id=None,
    connection_generation=None,
    api_key_id=None,
    issued_at=None,
) -> tuple[str, str, str | None] | None:
    """Run the authorization-code principal, session hash and connection check on
    a fresh DB connection."""
    close_old_connections()
    try:
        return _grant_connection(
            user_id,
            organization_id,
            workspace_id,
            session_hash=session_hash,
            connection_id=connection_id,
            connection_generation=connection_generation,
            api_key_id=api_key_id,
            issued_at=issued_at,
        )
    finally:
        close_old_connections()


def _org_is_gated_on_fresh_connection(organization_id) -> bool:
    """The launch waitlist gate, with the same connection handling as above."""
    from accounts.waitlist.gate import org_is_gated, waitlist_env_enabled

    if not waitlist_env_enabled():
        return False
    close_old_connections()
    try:
        return org_is_gated(organization_id)
    finally:
        close_old_connections()


def _access_token_hash(token: str) -> str:
    # Hash the decoded bytes, decoded the way Fernet decodes them: base64
    # decoding skips stray characters, so one token has many spellings that
    # all decrypt. Strings that are not base64 fall back to their own bytes.
    try:
        raw = base64.urlsafe_b64decode(token.encode())
    except ValueError:
        raw = token.encode()
    return hashlib.sha256(raw).hexdigest()


def _revoked_access_key(token: str) -> str:
    return f"{REVOKED_ACCESS_PREFIX}{_access_token_hash(token)}"


def _access_hash_key(token_hash: str) -> str:
    return f"{ACCESS_HASH_PREFIX}{token_hash}"


def access_token_is_revoked(token: str) -> bool:
    """Whether the access token was revoked or invalidated by a principal
    deactivation cutoff. A cache error propagates, so a request fails rather
    than authenticating unchecked."""
    if cache.get(_revoked_access_key(token)) is not None:
        return True
    from datetime import datetime

    from mcp_server.oauth_revocation import principal_revoked_since
    from mcp_server.oauth_utils import decrypt_oauth_token

    payload = decrypt_oauth_token(token)
    if not isinstance(payload, dict) or payload.get("type") != "mcp_oauth":
        return False
    user_id = payload.get("user_id")
    if not user_id:
        return False
    issued_at: Any = payload.get("issued_at")
    if issued_at is None and isinstance(payload.get("expires_at"), str):
        try:
            exp_dt = datetime.fromisoformat(payload["expires_at"])
            issued_at = exp_dt.timestamp() - ACCESS_TTL
        except ValueError:
            issued_at = None
    return principal_revoked_since(user_id, payload.get("org_id"), issued_at)


def access_token_is_active_in_cache(token: str) -> bool:
    """Whether a cache-backed access token still has its active allowlist key.
    A cache error propagates so callers fail closed."""
    return cache.get(_access_hash_key(_access_token_hash(token))) is not None


def _mark_access_hash_revoked(token_hash: str, expires_at: int | None) -> None:
    # Keep the marker for the rest of the token's life, at least one second.
    # The stored expiry is rounded down to whole seconds and the subtraction
    # below rounds down again, so add two seconds to outlast the real expiry.
    if expires_at:
        ttl = max(int(expires_at - time.time()) + 2, 1)
    else:
        ttl = ACCESS_TTL
    cache.set(f"{REVOKED_ACCESS_PREFIX}{token_hash}", True, ttl)


def _mark_access_token_revoked(token: str, expires_at: int | None) -> None:
    _mark_access_hash_revoked(_access_token_hash(token), expires_at)


def _refresh_token_hash(token: str) -> str:
    # Refresh tokens are looked up by their exact string, so hash that string.
    return hashlib.sha256(token.encode()).hexdigest()


def _revoked_refresh_key(token: str) -> str:
    return f"{REVOKED_REFRESH_PREFIX}{_refresh_token_hash(token)}"


def _refresh_token_is_revoked(token: str) -> bool:
    return cache.get(_revoked_refresh_key(token)) is not None


def _mark_refresh_hash_revoked(token_hash: str) -> None:
    # A refresh entry lives at most REFRESH_TTL from now, so the marker does too.
    cache.set(f"{REVOKED_REFRESH_PREFIX}{token_hash}", True, REFRESH_TTL)


def _spent_refresh_key(token: str) -> str:
    return f"{SPENT_REFRESH_PREFIX}{_refresh_token_hash(token)}"


def _revoked_grant_key(grant_id: str) -> str:
    return f"{REVOKED_GRANT_PREFIX}{grant_id}"


def grant_is_revoked(grant_id: str | None) -> bool:
    """Whether the grant family was revoked. A cache error propagates, so a
    request fails rather than authenticating unchecked."""
    if not grant_id:
        return False
    return cache.get(_revoked_grant_key(grant_id)) is not None


def _mark_grant_revoked(grant_id: str, expires_at: int | None = None) -> None:
    # Outlast every refresh token in the grant family as well as any still-live
    # access token (including one with a custom lifetime longer than REFRESH_TTL).
    ttl = max(REFRESH_TTL, ACCESS_TTL)
    if expires_at:
        ttl = max(ttl, int(expires_at - time.time()) + 2)
    cache.set(_revoked_grant_key(grant_id), True, ttl)


def _record_client_owner(client_id: str, user_id: str, organization_id: str) -> None:
    meta_key = f"{CLIENT_META_PREFIX}{client_id}"
    owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
    proposed_owner = {
        "owner_user_id": str(user_id),
        "owner_organization_id": str(organization_id),
    }

    # Preserve ownership metadata for existing clients. New claims use
    # cache.add, atomic in both production Redis and test LocMem backends.
    meta = cache.get(meta_key) or {}
    existing_user = meta.get("owner_user_id")
    if existing_user is not None:
        proposed_owner = {
            "owner_user_id": str(existing_user),
            "owner_organization_id": str(
                meta.get("owner_organization_id") or organization_id
            ),
        }

    while True:
        owner = cache.get(owner_key)
        if owner is not None:
            break
        if cache.add(owner_key, proposed_owner, CLIENT_TTL):
            owner = proposed_owner
            break
        # The claim expired between add() and get(); retry rather than
        # assigning ownership from a failed read.

    # Mirror only the atomically claimed owner into the existing client record.
    # Every concurrent exchange writes the same winner, never its own proposal.
    meta = cache.get(meta_key) or {}
    meta.update(owner)
    cache.set(meta_key, meta, CLIENT_TTL)

    if owner["owner_user_id"] != str(user_id):
        logger.warning(
            "oauth_client_used_by_another_account",
            client_id=client_id,
            owner_user_id=owner["owner_user_id"],
            user_id=str(user_id),
        )


class FutureAGIAuthorizationCode(AuthorizationCode):
    """Authorization code with Future AGI user context."""

    user_id: str
    organization_id: str
    workspace_id: str | None = None
    session_hash: str | None = None
    connection_id: str | None = None
    connection_generation: str | None = None
    api_key_id: str | None = None
    issued_at: float | None = Field(default_factory=time.time)


class FutureAGIAccessToken(AccessToken):
    """Access token with Future AGI user context."""

    user_id: str
    organization_id: str
    workspace_id: str | None = None
    connection_id: str | None = None
    connection_generation: str | None = None
    api_key_id: str | None = None
    cache_backed: bool = False
    # Hash of the refresh token issued with this one. None for tokens issued
    # before pairs were recorded and for tokens loaded from their own contents.
    refresh_token_hash: str | None = None
    # Shared identifier for the grant family across refresh rotations.
    grant_id: str | None = None


class FutureAGIRefreshToken(RefreshToken):
    """Refresh token with Future AGI user context."""

    user_id: str
    organization_id: str
    workspace_id: str | None = None
    connection_id: str | None = None
    connection_generation: str | None = None
    api_key_id: str | None = None
    # Hash and expiry of the access token issued with this one. None for
    # tokens issued before pairs were recorded.
    access_token_hash: str | None = None
    access_expires_at: int | None = None
    session_hash: str | None = None
    # Shared identifier for the grant family across refresh rotations.
    grant_id: str | None = None
    # oauth_utils.SCOPE_VERSION at the sign-in, passed on by every refresh. None
    # for a sign-in made before the online evaluation writes had a group.
    scope_version: int | None = None
    # Set when loaded from a spent-token record: the token was already
    # consumed by rotation, so /revoke can end its grant but /token refuses it.
    spent: bool = Field(default=False, exclude=True)


def _refresh_is_revoked(refresh_token: FutureAGIRefreshToken) -> bool:
    if _refresh_token_is_revoked(refresh_token.token):
        return True
    return grant_is_revoked(refresh_token.grant_id)


_COMMIT_EXCHANGE_LUA = """
-- Atomically verify grant & client registration, renew/backfill client
-- attribution keys together on Redis's single clock, consume the grant, and
-- publish the new refresh/access token pair.
if redis.call('EXISTS', KEYS[1]) == 0 then
    return 'grant_missing'
end
if ARGV[8] == '1' and redis.call('EXISTS', KEYS[7]) == 1 then
    return 'grant_missing'
end
if redis.call('EXISTS', KEYS[2]) == 0 then
    return 'client_expired'
end
local reg_ttl = tonumber(ARGV[1])
local owner_exists = redis.call('EXISTS', KEYS[4])
local meta_exists = redis.call('EXISTS', KEYS[3])
if owner_exists == 1 and ARGV[9] == '0' and meta_exists == 0 then
    return 'retry'
end
redis.call('EXPIRE', KEYS[2], reg_ttl)
if owner_exists == 1 then
    redis.call('EXPIRE', KEYS[4], reg_ttl)
    if meta_exists == 1 then
        redis.call('EXPIRE', KEYS[3], reg_ttl)
    else
        redis.call('SET', KEYS[3], ARGV[5], 'EX', reg_ttl)
    end
else
    redis.call('SET', KEYS[4], ARGV[4], 'EX', reg_ttl, 'NX')
    redis.call('SET', KEYS[3], ARGV[5], 'EX', reg_ttl)
end
redis.call('DEL', KEYS[1])
if tonumber(ARGV[2]) > 0 then
    redis.call('SET', KEYS[5], ARGV[6], 'EX', tonumber(ARGV[2]))
end
redis.call('SET', KEYS[6], ARGV[7], 'EX', tonumber(ARGV[3]))
return 'ok'
"""


def _legacy_or_grant_owner(
    existing_meta: Any, user_id: str, organization_id: str
) -> dict[str, str]:
    """Resolve first-account attribution when ``CLIENT_OWNER_PREFIX`` is absent.

    Legacy registrations stored before ``CLIENT_OWNER_PREFIX`` existed may hold
    ``owner_user_id`` inside ``CLIENT_META_PREFIX``; preserve that original
    owner. Otherwise attribute the registration to the refreshing grant.
    """
    if isinstance(existing_meta, dict) and existing_meta.get("owner_user_id"):
        return {
            "owner_user_id": str(existing_meta["owner_user_id"]),
            "owner_organization_id": str(
                existing_meta.get("owner_organization_id") or organization_id
            ),
        }
    return {
        "owner_user_id": str(user_id),
        "owner_organization_id": str(organization_id),
    }


def _resolve_locmem_backend() -> LocMemCache | None:
    try:
        default_backend = caches["default"]
    except (ImproperlyConfigured, KeyError):
        return None
    return default_backend if isinstance(default_backend, LocMemCache) else None


def _locmem_now() -> float:
    from django.core.cache.backends import locmem as locmem_backend

    clock = getattr(locmem_backend, "time", time)
    return float(clock.time())


def _locmem_alive(backend: LocMemCache, made_key: str, now: float) -> bool:
    raw_cache = cast(Any, backend)._cache
    expire_info = cast(Any, backend)._expire_info
    if made_key not in raw_cache:
        return False
    exp = expire_info.get(made_key, -1)
    return exp is None or bool(exp > now)


def _try_redis_commit_token_exchange(
    *,
    grant_key: str,
    grant_kind: Literal["code", "refresh"],
    revoked_refresh_key: str,
    access: FutureAGIAccessToken,
    refresh: FutureAGIRefreshToken | None,
    reg_ttl: int,
) -> str | None:
    """Run atomic Lua consume+renew+publish when using unpatched django-redis."""
    if cache is not _DEFAULT_CACHE:
        return None
    try:
        from django.core.cache.backends.base import InvalidCacheBackendError
        from django_redis import get_redis_connection
        from django_redis.cache import RedisCache
    except ImportError:
        return None
    try:
        default_backend = caches["default"]
        if not isinstance(default_backend, RedisCache):
            return None
        redis_client = getattr(default_backend, "client", None)
        if (
            redis_client is None
            or not hasattr(redis_client, "encode")
            or not hasattr(redis_client, "decode")
        ):
            return None
        redis_conn = get_redis_connection("default")
    except (InvalidCacheBackendError, NotImplementedError, AttributeError):
        return None

    client_id = refresh.client_id if refresh is not None else access.client_id
    client_key = f"{CLIENT_PREFIX}{client_id}"
    meta_key = f"{CLIENT_META_PREFIX}{client_id}"
    owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
    new_refresh_key = (
        f"{REFRESH_PREFIX}{refresh.token}"
        if refresh is not None
        else f"{REFRESH_PREFIX}unused"
    )
    new_access_key = f"{ACCESS_PREFIX}{access.token}"
    script = redis_conn.register_script(_COMMIT_EXCHANGE_LUA)
    raw_keys = [
        default_backend.make_key(key)
        for key in (
            grant_key,
            client_key,
            meta_key,
            owner_key,
            new_refresh_key,
            new_access_key,
            revoked_refresh_key,
        )
    ]
    made_meta_key = raw_keys[2]
    made_owner_key = raw_keys[3]
    encoded_refresh = (
        redis_client.encode(refresh.model_dump(mode="json"))
        if refresh is not None
        else b""
    )
    encoded_access = redis_client.encode(access.model_dump(mode="json"))
    check_revoked = "1" if grant_kind == "refresh" else "0"

    for _ in range(3):
        raw_owner = redis_conn.get(made_owner_key)
        existing_owner = (
            redis_client.decode(raw_owner) if raw_owner is not None else None
        )
        raw_meta = redis_conn.get(made_meta_key)
        existing_meta = redis_client.decode(raw_meta) if raw_meta is not None else None
        if isinstance(existing_owner, dict):
            owner_payload: dict[str, Any] = existing_owner
            had_owner = "1"
        else:
            owner_payload = _legacy_or_grant_owner(
                existing_meta, access.user_id, access.organization_id
            )
            had_owner = "0"
        merged_meta = {
            **(existing_meta if isinstance(existing_meta, dict) else {}),
            **owner_payload,
        }
        raw_result = script(
            keys=raw_keys,
            args=[
                str(reg_ttl),
                str(REFRESH_TTL) if refresh is not None else "0",
                str(ACCESS_TTL),
                redis_client.encode(owner_payload),
                redis_client.encode(merged_meta),
                encoded_refresh,
                encoded_access,
                check_revoked,
                had_owner,
            ],
        )
        outcome = (
            raw_result.decode("utf-8")
            if isinstance(raw_result, bytes)
            else str(raw_result)
        )
        if outcome == "ok":
            access_ttl = (
                max(int(access.expires_at - time.time()) + 2, 1)
                if access.expires_at
                else ACCESS_TTL
            )
            redis_conn.set(
                default_backend.make_key(
                    _access_hash_key(_access_token_hash(access.token))
                ),
                redis_client.encode(True),
                ex=access_ttl,
            )
            entry = _grant_index_entry(access, refresh)
            index_ttl = max(REFRESH_TTL, ACCESS_TTL)
            pipe = redis_conn.pipeline()
            for idx_key in (
                f"{USER_GRANTS_INDEX_PREFIX}{access.user_id}",
                f"{USER_ORG_GRANTS_INDEX_PREFIX}{access.user_id}:{access.organization_id}",
                f"{ORG_GRANTS_INDEX_PREFIX}{access.organization_id}",
            ):
                rk = default_backend.make_key(idx_key)
                pipe.sadd(rk, entry)
                pipe.expire(rk, index_ttl)
            pipe.execute()
            return outcome
        if outcome != "retry":
            return outcome
    return "retry"


def _commit_token_exchange(
    *,
    grant_key: str,
    grant_kind: Literal["code", "refresh"],
    grant_token: str,
    access: FutureAGIAccessToken,
    refresh: FutureAGIRefreshToken | None,
) -> None:
    """Atomically consume the grant, renew registration keys, and publish tokens.

    If registration renewal or token publication fails (including on expiry or
    transient cache errors), the grant is not consumed and any partial writes
    are rolled back so the caller's grant remains usable.
    """
    ttl = max(CLIENT_TTL, REFRESH_TTL)
    revoked_refresh_key = (
        f"{REVOKED_REFRESH_PREFIX}{_refresh_token_hash(grant_token)}"
        if grant_kind == "refresh"
        else f"{REVOKED_REFRESH_PREFIX}unused"
    )
    redis_outcome = _try_redis_commit_token_exchange(
        grant_key=grant_key,
        grant_kind=grant_kind,
        revoked_refresh_key=revoked_refresh_key,
        access=access,
        refresh=refresh,
        reg_ttl=ttl,
    )
    if redis_outcome is not None:
        if redis_outcome == "ok":
            return
        if redis_outcome == "client_expired":
            raise TokenError(error="invalid_grant", error_description="Client expired")
        if redis_outcome == "retry":
            raise RuntimeError(
                "OAuth client metadata changed concurrently during renewal"
            )
        if grant_kind == "code":
            logger.warning(
                "oauth_code_replay_rejected",
                client_id=access.client_id,
                user_id=access.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code already used",
            )
        raise TokenError(
            error="invalid_grant",
            error_description="refresh token is no longer valid",
        )

    client_id = refresh.client_id if refresh is not None else access.client_id
    client_key = f"{CLIENT_PREFIX}{client_id}"
    meta_key = f"{CLIENT_META_PREFIX}{client_id}"
    owner_key = f"{CLIENT_OWNER_PREFIX}{client_id}"
    new_refresh_key = (
        f"{REFRESH_PREFIX}{refresh.token}" if refresh is not None else None
    )
    new_access_key = f"{ACCESS_PREFIX}{access.token}"

    backend = _resolve_locmem_backend()
    tracked_keys = tuple(
        k
        for k in (
            grant_key,
            client_key,
            meta_key,
            owner_key,
            new_refresh_key,
            new_access_key,
        )
        if k is not None
    )

    with _COMMIT_EXCHANGE_LOCK:
        made_keys: dict[str, str] = {}
        snapshot: dict[str, tuple[bool, Any, Any]] = {}
        if backend is not None:
            # Never hold LocMemCache's non-reentrant _lock across cache.* calls;
            # acquire it only for brief in-memory snapshots and deadline updates.
            with cast(Any, backend)._lock:
                now = _locmem_now()
                deadline = now + ttl
                raw_cache = cast(Any, backend)._cache
                expire_info = cast(Any, backend)._expire_info
                for key in tracked_keys:
                    made = backend.make_key(key)
                    made_keys[key] = made
                    if made in raw_cache:
                        snapshot[made] = (True, raw_cache[made], expire_info.get(made))
                    else:
                        snapshot[made] = (False, None, None)

                client_alive = _locmem_alive(backend, made_keys[client_key], now)
                owner_alive = _locmem_alive(backend, made_keys[owner_key], now)
                meta_alive = _locmem_alive(backend, made_keys[meta_key], now)
                grant_alive = _locmem_alive(backend, made_keys[grant_key], now)
        else:
            now = time.time()
            deadline = now + ttl
            client_alive = cache.get(client_key) is not None
            owner_alive = cache.get(owner_key) is not None
            meta_alive = cache.get(meta_key) is not None
            grant_alive = cache.get(grant_key) is not None

        if not client_alive:
            raise TokenError(error="invalid_grant", error_description="Client expired")
        if grant_kind == "refresh" and _refresh_token_is_revoked(grant_token):
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )

        prior_grant_val = None if backend is not None else cache.get(grant_key)

        try:
            if backend is not None:
                with cast(Any, backend)._lock:
                    expire_info = cast(Any, backend)._expire_info
                    if grant_alive:
                        expire_info[made_keys[grant_key]] = None
                    if client_alive:
                        expire_info[made_keys[client_key]] = None
                    if owner_alive:
                        expire_info[made_keys[owner_key]] = None
                    if meta_alive:
                        expire_info[made_keys[meta_key]] = None

            existing_owner = cache.get(owner_key) if owner_alive else None
            existing_meta = cache.get(meta_key) if meta_alive else None

            consumed = cache.delete(grant_key)
            if not grant_alive or not consumed:
                if grant_kind == "code":
                    logger.warning(
                        "oauth_code_replay_rejected",
                        client_id=access.client_id,
                        user_id=access.user_id,
                    )
                    raise TokenError(
                        error="invalid_grant",
                        error_description="authorization code already used",
                    )
                raise TokenError(
                    error="invalid_grant",
                    error_description="refresh token is no longer valid",
                )

            # Renew the registration credentials, owner claim, and metadata
            # together to the same deadline so first-account attribution cannot
            # expire independently of the credentials.
            if not cache.touch(client_key, ttl):
                raise TokenError(
                    error="invalid_grant", error_description="Client expired"
                )
            if isinstance(existing_owner, dict):
                cache.touch(owner_key, ttl)
                if meta_alive:
                    cache.touch(meta_key, ttl)
                else:
                    cache.set(meta_key, dict(existing_owner), ttl)
            else:
                legacy_owner = _legacy_or_grant_owner(
                    existing_meta, access.user_id, access.organization_id
                )
                cache.add(owner_key, legacy_owner, ttl)
                merged_meta = {
                    **(existing_meta if isinstance(existing_meta, dict) else {}),
                    **legacy_owner,
                }
                cache.set(meta_key, merged_meta, ttl)

            if refresh is not None and new_refresh_key is not None:
                cache.set(new_refresh_key, refresh.model_dump(mode="json"), REFRESH_TTL)
            cache.set(new_access_key, access.model_dump(mode="json"), ACCESS_TTL)

            if backend is not None:
                with cast(Any, backend)._lock:
                    expire_info = cast(Any, backend)._expire_info
                    expire_info[made_keys[client_key]] = deadline
                    expire_info[made_keys[owner_key]] = deadline
                    expire_info[made_keys[meta_key]] = deadline
                    if new_refresh_key is not None:
                        expire_info[made_keys[new_refresh_key]] = now + REFRESH_TTL
                    expire_info[made_keys[new_access_key]] = now + ACCESS_TTL
        except BaseException:
            if backend is not None:
                with cast(Any, backend)._lock:
                    raw_cache = cast(Any, backend)._cache
                    expire_info = cast(Any, backend)._expire_info
                    for made, (was_present, raw_val, raw_exp) in snapshot.items():
                        if was_present:
                            raw_cache[made] = raw_val
                            expire_info[made] = raw_exp
                        else:
                            raw_cache.pop(made, None)
                            expire_info.pop(made, None)
            elif prior_grant_val is not None:
                restore_ttl = CODE_TTL if grant_kind == "code" else REFRESH_TTL
                try:
                    cache.delete(new_access_key)
                    if new_refresh_key is not None:
                        cache.delete(new_refresh_key)
                    cache.set(grant_key, prior_grant_val, restore_ttl)
                except Exception:
                    logger.exception("oauth_grant_rollback_failed")
            raise

    _record_committed_access_and_index(access, refresh)


def _record_committed_access_and_index(
    access: FutureAGIAccessToken, refresh: FutureAGIRefreshToken | None
) -> None:
    access_ttl = (
        max(int(access.expires_at - time.time()) + 2, 1)
        if access.expires_at
        else ACCESS_TTL
    )
    cache.set(
        _access_hash_key(_access_token_hash(access.token)),
        True,
        access_ttl,
    )
    _index_token_pair(access, refresh)


def _raw_redis_client():
    client = getattr(cache, "client", None)
    if client is None or not hasattr(client, "get_client"):
        return None
    try:
        return client.get_client()
    except (
        AttributeError,
        NotImplementedError,
        RuntimeError,
        ConnectionError,
        OSError,
    ):
        return None


def _grant_index_add(key: str, member: str, ttl: int) -> None:
    redis_client = _raw_redis_client()
    if redis_client is not None and hasattr(cache, "make_key"):
        redis_key = cache.make_key(key)
        pipe = redis_client.pipeline()
        pipe.sadd(redis_key, member)
        pipe.expire(redis_key, ttl)
        pipe.execute()
        return
    existing = cache.get(key)
    members = set(existing) if isinstance(existing, (list, set, tuple)) else set()
    members.add(member)
    cache.set(key, list(members), ttl)


def _grant_index_pop_all(key: str) -> list[str]:
    redis_client = _raw_redis_client()
    if redis_client is not None and hasattr(cache, "make_key"):
        redis_key = cache.make_key(key)
        pipe = redis_client.pipeline()
        pipe.smembers(redis_key)
        pipe.delete(redis_key)
        raw_members, _ = pipe.execute()
        return [
            m.decode("utf-8") if isinstance(m, bytes) else str(m)
            for m in (raw_members or ())
        ]
    existing = cache.get(key)
    cache.delete(key)
    if isinstance(existing, (list, set, tuple)):
        return [str(m) for m in existing]
    return []


def _grant_index_entry(
    access: FutureAGIAccessToken, refresh: FutureAGIRefreshToken | None
) -> str:
    return json.dumps(
        {
            "grant_id": access.grant_id or (refresh.grant_id if refresh else None),
            "access_key": f"{ACCESS_PREFIX}{access.token}",
            "access_hash": _access_token_hash(access.token),
            "access_expires_at": access.expires_at,
            "refresh_key": (
                f"{REFRESH_PREFIX}{refresh.token}" if refresh is not None else None
            ),
            "refresh_hash": (
                _refresh_token_hash(refresh.token) if refresh is not None else None
            ),
            "user_id": str(access.user_id),
            "organization_id": str(access.organization_id),
        },
        sort_keys=True,
    )


def _index_token_pair(
    access: FutureAGIAccessToken, refresh: FutureAGIRefreshToken | None
) -> None:
    entry = _grant_index_entry(access, refresh)
    index_ttl = max(REFRESH_TTL, ACCESS_TTL)
    _grant_index_add(f"{USER_GRANTS_INDEX_PREFIX}{access.user_id}", entry, index_ttl)
    _grant_index_add(
        f"{USER_ORG_GRANTS_INDEX_PREFIX}{access.user_id}:{access.organization_id}",
        entry,
        index_ttl,
    )
    _grant_index_add(
        f"{ORG_GRANTS_INDEX_PREFIX}{access.organization_id}", entry, index_ttl
    )


def purge_indexed_oauth_grants(
    *, user_id: object | None = None, organization_id: object | None = None
) -> int:
    """Delete and revoke all indexed SDK OAuth grants for a user and/or org."""
    if user_id is not None and organization_id is not None:
        index_key = f"{USER_ORG_GRANTS_INDEX_PREFIX}{user_id}:{organization_id}"
    elif user_id is not None:
        index_key = f"{USER_GRANTS_INDEX_PREFIX}{user_id}"
    elif organization_id is not None:
        index_key = f"{ORG_GRANTS_INDEX_PREFIX}{organization_id}"
    else:
        return 0

    raw_entries = _grant_index_pop_all(index_key)
    revoked = 0
    for raw in raw_entries:
        try:
            item = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning("mcp_oauth_grant_index_corrupt_entry", index_key=index_key)
            continue
        grant_id = item.get("grant_id")
        access_key = item.get("access_key")
        access_hash = item.get("access_hash")
        access_expires_at = item.get("access_expires_at")
        refresh_key = item.get("refresh_key")
        refresh_hash = item.get("refresh_hash")

        if refresh_key:
            cache.delete(refresh_key)
        if refresh_hash:
            _mark_refresh_hash_revoked(refresh_hash)
        if access_key:
            cache.delete(access_key)
        if access_hash:
            cache.delete(_access_hash_key(access_hash))
            _mark_access_hash_revoked(access_hash, access_expires_at)
        if grant_id:
            _mark_grant_revoked(grant_id, access_expires_at)
        revoked += 1
    return revoked


def _without_disallowed_redirect_uris(
    client: OAuthClientInformationFull,
) -> OAuthClientInformationFull:
    """The client with redirect URIs of a form no longer allowed left out.

    Clients registered before registration checked the form may hold such a
    URI. Leaving it out of the loaded client makes the SDK's /authorize refuse
    it as unregistered, with a JSON error rather than a redirect to it."""
    registered = client.redirect_uris
    if not registered:
        return client
    kept = [uri for uri in registered if is_allowed_redirect_uri(str(uri))]
    if len(kept) == len(registered):
        return client
    logger.warning(
        "oauth_client_redirect_uris_dropped",
        client_id=client.client_id,
        dropped=len(registered) - len(kept),
    )
    return client.model_copy(update={"redirect_uris": kept})


def _with_split_scopes(
    client: OAuthClientInformationFull,
) -> OAuthClientInformationFull:
    """The client, allowed to ask for the online evaluation writes as well when
    it registered for ``observability``.

    That group was part of ``observability`` until it got its own name, so a
    client registered before then does not list it. This only lets the client
    ask: the person still chooses the group on the consent page."""
    scopes = (client.scope or "").split()
    if "observability" not in scopes or "observability_eval_writes" in scopes:
        return client
    return client.model_copy(
        update={"scope": " ".join([*scopes, "observability_eval_writes"])}
    )


def _frontend_base_url() -> str:
    """The UI the consent page lives on: settings.FRONTEND_BASE_URL
    (FRONTEND_URL, else APP_BASE_URL), or the dev UI when neither is set."""
    from django.conf import settings

    return settings.FRONTEND_BASE_URL or "http://localhost:3031"


class FutureAGIOAuthProvider:
    """OAuth 2.0 provider backed by Django cache (Redis).

    Implements the OAuthAuthorizationServerProvider protocol from the MCP SDK.
    In DEBUG mode, authorization is auto-approved using the first active user.
    In production, users are redirected to a frontend consent page.
    """

    def __init__(self, frontend_url: str | None = None):
        # Normalize to avoid double-slash redirect paths when the URL ends with "/".
        # Example: "https://dev.futureagi.com/" -> "https://dev.futureagi.com"
        self.frontend_url = (frontend_url or _frontend_base_url()).rstrip("/")

    # ── Client Registration ──────────────────────────────────────────

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = await sync_to_async(cache.get)(f"{CLIENT_PREFIX}{client_id}")
        if data is None:
            return None
        try:
            client = OAuthClientInformationFull.model_validate(data)
        except Exception:
            logger.exception("oauth_get_client_failed", client_id=client_id)
            return None
        return _with_split_scopes(_without_disallowed_redirect_uris(client))

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        client_id = client_info.client_id
        if not client_id:
            raise ValueError("client_id is required")
        # RFC 7591 section 3.2.2: one unacceptable redirect URI refuses the
        # whole registration.
        if not all(
            is_allowed_redirect_uri(str(uri)) for uri in client_info.redirect_uris or []
        ):
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    "Redirect URIs must use https, http on a loopback host "
                    "(localhost, 127.0.0.1 or [::1]), or a supported app scheme, "
                    "and must not contain a fragment, user information, or "
                    "reserved OAuth response query parameters."
                ),
            )
        await sync_to_async(cache.set)(
            f"{CLIENT_PREFIX}{client_id}",
            client_info.model_dump(mode="json"),
            CLIENT_TTL,
        )
        source = registration_source.get()
        await sync_to_async(cache.set)(
            f"{CLIENT_META_PREFIX}{client_id}",
            {"registered_at": int(time.time()), "source": source},
            CLIENT_TTL,
        )
        logger.info("oauth_client_registered", client_id=client_id, source=source)

    # ── Authorization ────────────────────────────────────────────────

    async def authorize(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        # get_client already drops such URIs, so the SDK refuses them before
        # this point; checked again in case a client reaches here another way.
        if not is_allowed_redirect_uri(str(params.redirect_uri)):
            logger.warning("oauth_redirect_uri_not_allowed", client_id=client.client_id)
            raise AuthorizeError(
                error="invalid_request",
                error_description="redirect_uri is not allowed",
            )
        return await self._redirect_to_consent(client, params)

    async def _redirect_to_consent(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        """Production mode: redirect to frontend consent page."""
        request_id = secrets.token_urlsafe(32)

        approve_data = {
            "client_id": client.client_id,
            "client_name": client.client_name or client.client_id,
            "scopes": params.scopes or [],
            "code_challenge": params.code_challenge,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": params.resource,
            "state": params.state,
        }

        await sync_to_async(cache.set)(
            f"{APPROVE_PREFIX}{request_id}",
            approve_data,
            APPROVE_TTL,
        )

        return f"{self.frontend_url}/mcp/authorize?request_id={request_id}"

    # ── Authorization Code ───────────────────────────────────────────

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> FutureAGIAuthorizationCode | None:
        data = await sync_to_async(cache.get)(f"{CODE_PREFIX}{authorization_code}")
        if data is None:
            return None
        try:
            code = FutureAGIAuthorizationCode.model_validate(data)
            if code.client_id != client.client_id:
                return None
            if code.expires_at < time.time():
                return None
            return code
        except Exception:
            logger.exception("oauth_load_code_failed", code=authorization_code[:8])
            return None

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: FutureAGIAuthorizationCode,
    ) -> OAuthToken:
        from mcp_server.oauth_utils import generate_oauth_token, generate_refresh_token

        code_key = f"{CODE_PREFIX}{authorization_code.code}"
        if (
            authorization_code.expires_at < time.time()
            or await sync_to_async(cache.get)(code_key) is None
        ):
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code expired or already used",
            )
        # Refused before the owner claim, so a refusal consumes nothing.
        if await sync_to_async(_org_is_gated_on_fresh_connection)(
            authorization_code.organization_id
        ):
            logger.warning(
                "oauth_code_org_waitlisted", user_id=authorization_code.user_id
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code is no longer valid",
            )

        client_key = f"{CLIENT_PREFIX}{authorization_code.client_id}"
        if await sync_to_async(cache.get)(client_key) is None:
            raise TokenError(error="invalid_grant", error_description="Client expired")

        # Verify principal, workspace access, and connection state before
        # claiming client ownership or consuming the code. A database outage
        # raises AccountCheckUnavailable so the client can retry; a confirmed
        # revocation consumes the code and refuses the exchange.
        try:
            grant_binding = await sync_to_async(_grant_connection_on_fresh_connection)(
                authorization_code.user_id,
                authorization_code.organization_id,
                authorization_code.workspace_id,
                session_hash=authorization_code.session_hash,
                connection_id=authorization_code.connection_id,
                connection_generation=authorization_code.connection_generation,
                api_key_id=authorization_code.api_key_id,
                issued_at=authorization_code.issued_at,
            )
        except (DatabaseError, InterfaceError) as e:
            logger.error(
                "oauth_code_principal_check_unavailable",
                user_id=authorization_code.user_id,
                error_type=type(e).__name__,
            )
            raise AccountCheckUnavailable("the account could not be checked") from e
        if grant_binding is None:
            await sync_to_async(cache.delete)(code_key)
            logger.warning(
                "oauth_code_exchange_revoked",
                client_id=authorization_code.client_id,
                user_id=authorization_code.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code is no longer valid",
            )
        connection_id, connection_generation, api_key_id = grant_binding

        # Claim and mirror the owner before consuming the code or writing tokens.
        # If cache.add or the metadata write fails, the client can retry the code
        # without a consumed grant or orphan token records.
        await sync_to_async(_record_client_owner)(
            authorization_code.client_id,
            authorization_code.user_id,
            authorization_code.organization_id,
        )

        session_hash = authorization_code.session_hash
        grant_id = secrets.token_urlsafe(32)
        # Generate access token
        access_token_str, expires_at = await sync_to_async(generate_oauth_token)(
            user_id=authorization_code.user_id,
            org_id=authorization_code.organization_id,
            workspace_id=authorization_code.workspace_id,
            client_id=authorization_code.client_id,
            scope=authorization_code.scopes,
            session_hash=session_hash,
            grant_id=grant_id,
            connection_id=connection_id,
            connection_generation=connection_generation,
            api_key_id=api_key_id,
            cache_backed=True,
        )

        # Generate refresh token only when the client registered for it.
        issue_refresh = "refresh_token" in (client.grant_types or ())
        refresh_token_str: str | None = None
        if issue_refresh:
            refresh_token_str = await sync_to_async(generate_refresh_token)(
                user_id=authorization_code.user_id,
                org_id=authorization_code.organization_id,
                client_id=authorization_code.client_id,
                scope=authorization_code.scopes,
                session_hash=session_hash,
                connection_id=connection_id,
                connection_generation=connection_generation,
                api_key_id=api_key_id,
            )

        # Store access token metadata in cache. Each record carries the shared
        # grant id and names the paired token by hash.
        access_data = FutureAGIAccessToken(
            token=access_token_str,
            client_id=authorization_code.client_id,
            scopes=authorization_code.scopes,
            expires_at=int(expires_at.timestamp()),
            resource=authorization_code.resource,
            user_id=authorization_code.user_id,
            organization_id=authorization_code.organization_id,
            workspace_id=authorization_code.workspace_id,
            connection_id=connection_id,
            connection_generation=connection_generation,
            api_key_id=api_key_id,
            cache_backed=True,
            refresh_token_hash=(
                _refresh_token_hash(refresh_token_str)
                if refresh_token_str is not None
                else None
            ),
            grant_id=grant_id,
        )

        # Store refresh token metadata in cache when issued
        refresh_data: FutureAGIRefreshToken | None = None
        if refresh_token_str is not None:
            refresh_data = FutureAGIRefreshToken(
                token=refresh_token_str,
                client_id=authorization_code.client_id,
                scopes=authorization_code.scopes,
                user_id=authorization_code.user_id,
                organization_id=authorization_code.organization_id,
                workspace_id=authorization_code.workspace_id,
                connection_id=connection_id,
                connection_generation=connection_generation,
                api_key_id=api_key_id,
                access_token_hash=_access_token_hash(access_token_str),
                access_expires_at=access_data.expires_at,
                session_hash=session_hash,
                grant_id=grant_id,
                scope_version=SCOPE_VERSION,
            )
        # Parallel submissions of the same code can all reach the owner claim,
        # but they carry the same principal. Commit consumes the code, renews
        # the registration, and publishes the token pair together so a failure
        # never consumes the code without issuing tokens.
        await sync_to_async(_commit_token_exchange)(
            grant_key=code_key,
            grant_kind="code",
            grant_token=authorization_code.code,
            access=access_data,
            refresh=refresh_data,
        )

        logger.info(
            "oauth_code_exchanged",
            client_id=authorization_code.client_id,
            user_id=authorization_code.user_id,
        )

        return OAuthToken(
            access_token=access_token_str,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=(
                " ".join(authorization_code.scopes)
                if authorization_code.scopes
                else None
            ),
            refresh_token=refresh_token_str,
        )

    # ── Access Token ─────────────────────────────────────────────────

    async def load_access_token(self, token: str) -> FutureAGIAccessToken | None:
        from mcp_server.models.oauth_revocation import MCPOAuthAccessRevocation
        from mcp_server.oauth_utils import is_canonical_oauth_token

        # Cached metadata must not admit text the decrypt path would reject.
        if not is_canonical_oauth_token(token):
            return None

        # Revocation is authoritative even when metadata survives in cache.
        if await sync_to_async(MCPOAuthAccessRevocation.is_revoked)(token):
            return None

        # No account check here: /revoke loads tokens through this method, and a
        # token that loads is a token it can delete. Requests to /mcp check the
        # account and revocation in mcp_app._authenticate_via_oauth.
        # A revoked token stays revoked even though it would still decrypt.
        if await sync_to_async(access_token_is_revoked)(token):
            return None
        # Try cache first
        data = await sync_to_async(cache.get)(f"{ACCESS_PREFIX}{token}")
        if data is not None:
            access: FutureAGIAccessToken | None = None
            try:
                access = FutureAGIAccessToken.model_validate(data)
            except Exception:
                logger.exception("oauth_load_access_failed")
            if access is not None:
                if access.expires_at and access.expires_at < time.time():
                    await sync_to_async(cache.delete)(f"{ACCESS_PREFIX}{token}")
                    return None
                if await sync_to_async(grant_is_revoked)(access.grant_id):
                    await sync_to_async(cache.delete)(f"{ACCESS_PREFIX}{token}")
                    return None
                if access.cache_backed:
                    ok = await sync_to_async(access_token_is_active_in_cache)(token)
                    if not ok:
                        await sync_to_async(cache.delete)(f"{ACCESS_PREFIX}{token}")
                        return None
                return access

        # Fall back to decrypting the token directly only when the token is not
        # cache-backed. Cache-backed tokens require their active allowlist key
        # so losing a revocation marker never resurrects a revoked bearer token.
        from mcp_server.oauth_utils import decrypt_oauth_token

        payload = await sync_to_async(decrypt_oauth_token)(token)
        if not payload or payload.get("type") != "mcp_oauth":
            return None
        grant_id = payload.get("grant_id")
        if await sync_to_async(grant_is_revoked)(grant_id):
            return None
        if payload.get("cache_backed"):
            if not await sync_to_async(access_token_is_active_in_cache)(token):
                return None

        return FutureAGIAccessToken(
            token=token,
            client_id=payload.get("client_id", ""),
            scopes=payload.get("scope", []),
            expires_at=(
                int(
                    __import__("datetime")
                    .datetime.fromisoformat(payload["expires_at"])
                    .timestamp()
                )
                if payload.get("expires_at")
                else None
            ),
            user_id=payload["user_id"],
            organization_id=payload["org_id"],
            workspace_id=payload.get("workspace_id"),
            grant_id=grant_id,
            connection_id=payload.get("connection_id"),
            connection_generation=payload.get("connection_generation"),
            api_key_id=payload.get("api_key_id"),
            cache_backed=bool(payload.get("cache_backed", False)),
        )

    # ── Refresh Token ────────────────────────────────────────────────

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> FutureAGIRefreshToken | None:
        data = await sync_to_async(cache.get)(f"{REFRESH_PREFIX}{refresh_token}")
        if data is None:
            # An older token already rotated out of the grant: load it from
            # its spent record so /revoke can still end the grant family.
            spent = await sync_to_async(cache.get)(_spent_refresh_key(refresh_token))
            if spent is None:
                return None
            data = {**spent, "token": refresh_token, "spent": True}
        # Revoked together with the access token issued with it.
        if await sync_to_async(_refresh_token_is_revoked)(refresh_token):
            return None
        try:
            rt = FutureAGIRefreshToken.model_validate(data)
        except Exception:
            logger.exception("oauth_load_refresh_failed")
            return None
        if rt.client_id != client.client_id:
            return None
        if await sync_to_async(grant_is_revoked)(rt.grant_id):
            return None
        # The account is checked in exchange_refresh_token, not here, so that
        # /revoke can still load and delete the token of an inactive account.
        # The client may ask for its groups by the old or by the new list.
        if rt.scope_version is None:
            return rt.model_copy(update={"scopes": widen_pre_split_scopes(rt.scopes)})
        return rt

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: FutureAGIRefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        from mcp_server.oauth_utils import (
            decrypt_oauth_token,
            generate_oauth_token,
            generate_refresh_token,
        )

        token_session_hash = refresh_token.session_hash
        if token_session_hash is None:
            rt_payload = await sync_to_async(decrypt_oauth_token)(refresh_token.token)
            if isinstance(rt_payload, dict):
                token_session_hash = rt_payload.get("session_hash")

        if refresh_token.spent:
            logger.warning(
                "oauth_refresh_replay_rejected",
                client_id=refresh_token.client_id,
                user_id=refresh_token.user_id,
                grant_id=refresh_token.grant_id,
            )
            # Replay of a rotated refresh token signals compromise: revoke the
            # entire grant family so live descendant tokens stop working too.
            await self.revoke_token(refresh_token)
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token already used or revoked",
            )

        # Re-check revocation markers in case /revoke ran after
        # load_refresh_token or this method received a previously loaded record.
        if await sync_to_async(_refresh_is_revoked)(refresh_token):
            logger.warning(
                "oauth_refresh_token_revoked",
                client_id=refresh_token.client_id,
                user_id=refresh_token.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )

        # Check the account, workspace access and MCPConnection before the old
        # token is deleted, so a refusal or a database outage leaves it in place.
        try:
            active = await sync_to_async(_principal_is_active_on_fresh_connection)(
                refresh_token.user_id,
                refresh_token.organization_id,
                refresh_token.workspace_id,
                refresh_token.connection_id,
                refresh_token.connection_generation,
                refresh_token.api_key_id,
                session_hash=token_session_hash,
            )
            gated = active and await sync_to_async(_org_is_gated_on_fresh_connection)(
                refresh_token.organization_id
            )
        except (DatabaseError, InterfaceError) as e:
            logger.error(
                "oauth_refresh_principal_check_unavailable",
                user_id=refresh_token.user_id,
                error_type=type(e).__name__,
            )
            raise AccountCheckUnavailable("the account could not be checked") from e
        if not active:
            logger.warning(
                "oauth_refresh_token_principal_inactive", user_id=refresh_token.user_id
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )
        if gated:
            logger.warning(
                "oauth_refresh_token_org_waitlisted", user_id=refresh_token.user_id
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )

        # Re-check after the DB round-trip before consuming the refresh token.
        if await sync_to_async(_refresh_is_revoked)(refresh_token):
            logger.warning(
                "oauth_refresh_token_revoked",
                client_id=refresh_token.client_id,
                user_id=refresh_token.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )
        effective_scopes = scopes if scopes else refresh_token.scopes
        # A sign-in without a version holds the evaluation writes by that alone.
        # The reply and the new tokens name the groups it was approved for: a
        # client refuses a reply that names a group it did not ask for.
        if refresh_token.scope_version is None and "observability" in effective_scopes:
            effective_scopes = [
                scope
                for scope in effective_scopes
                if scope != "observability_eval_writes"
            ]
        grant_id = refresh_token.grant_id or secrets.token_urlsafe(32)

        # Remember the consumed token and its grant so revoking it later still
        # ends the grant family (tokens without a grant id join the new one).
        spent_record = refresh_token.model_dump(mode="json", exclude={"token"})
        spent_record["grant_id"] = grant_id
        await sync_to_async(cache.set)(
            _spent_refresh_key(refresh_token.token), spent_record, REFRESH_TTL
        )

        # Generate new access token
        access_token_str, expires_at = await sync_to_async(generate_oauth_token)(
            user_id=refresh_token.user_id,
            org_id=refresh_token.organization_id,
            workspace_id=refresh_token.workspace_id,
            client_id=refresh_token.client_id,
            scope=effective_scopes,
            session_hash=token_session_hash,
            grant_id=grant_id,
            connection_id=refresh_token.connection_id,
            connection_generation=refresh_token.connection_generation,
            api_key_id=refresh_token.api_key_id,
            cache_backed=True,
            scope_version=refresh_token.scope_version,
        )

        # Generate new refresh token (rotation)
        new_refresh_str = await sync_to_async(generate_refresh_token)(
            user_id=refresh_token.user_id,
            org_id=refresh_token.organization_id,
            client_id=refresh_token.client_id,
            scope=effective_scopes,
            session_hash=token_session_hash,
            connection_id=refresh_token.connection_id,
            connection_generation=refresh_token.connection_generation,
            api_key_id=refresh_token.api_key_id,
            scope_version=refresh_token.scope_version,
        )

        # Store new access token, paired with the new refresh token
        access_data = FutureAGIAccessToken(
            token=access_token_str,
            client_id=refresh_token.client_id,
            scopes=effective_scopes,
            expires_at=int(expires_at.timestamp()),
            user_id=refresh_token.user_id,
            organization_id=refresh_token.organization_id,
            workspace_id=refresh_token.workspace_id,
            connection_id=refresh_token.connection_id,
            connection_generation=refresh_token.connection_generation,
            api_key_id=refresh_token.api_key_id,
            cache_backed=True,
            refresh_token_hash=_refresh_token_hash(new_refresh_str),
            grant_id=grant_id,
        )

        # Store new refresh token
        new_refresh_data = FutureAGIRefreshToken(
            token=new_refresh_str,
            client_id=refresh_token.client_id,
            scopes=effective_scopes,
            user_id=refresh_token.user_id,
            organization_id=refresh_token.organization_id,
            workspace_id=refresh_token.workspace_id,
            connection_id=refresh_token.connection_id,
            connection_generation=refresh_token.connection_generation,
            api_key_id=refresh_token.api_key_id,
            access_token_hash=_access_token_hash(access_token_str),
            access_expires_at=access_data.expires_at,
            session_hash=token_session_hash,
            grant_id=grant_id,
            scope_version=refresh_token.scope_version,
        )
        # Re-check grant revocation before committing the rotated pair in case an
        # older token of the grant was revoked while minting.
        if await sync_to_async(grant_is_revoked)(refresh_token.grant_id):
            logger.warning(
                "oauth_refresh_grant_revoked_during_rotation",
                client_id=refresh_token.client_id,
                user_id=refresh_token.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )
        await sync_to_async(_commit_token_exchange)(
            grant_key=f"{REFRESH_PREFIX}{refresh_token.token}",
            grant_kind="refresh",
            grant_token=refresh_token.token,
            access=access_data,
            refresh=new_refresh_data,
        )

        logger.info(
            "oauth_refresh_exchanged",
            client_id=refresh_token.client_id,
            user_id=refresh_token.user_id,
        )

        return OAuthToken(
            access_token=access_token_str,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=" ".join(effective_scopes) if effective_scopes else None,
            refresh_token=new_refresh_str,
        )

    # ── Revocation ───────────────────────────────────────────────────

    async def revoke_token(
        self,
        token: FutureAGIAccessToken | FutureAGIRefreshToken,
    ) -> None:
        if isinstance(token, FutureAGIAccessToken):
            # Mark the paired refresh token first, then the grant family, then
            # this access token: if the refresh or grant write fails, this
            # access token still loads so a retry can finish the whole grant.
            if token.refresh_token_hash:
                await sync_to_async(_mark_refresh_hash_revoked)(
                    token.refresh_token_hash
                )
            if token.grant_id:
                await sync_to_async(_mark_grant_revoked)(
                    token.grant_id, token.expires_at
                )
            from mcp_server.models.oauth_revocation import MCPOAuthAccessRevocation

            # Persist durable DB revocation before deleting cache entries so a
            # cache flush or worker restart cannot re-admit this bearer.
            await sync_to_async(MCPOAuthAccessRevocation.revoke)(token.token)
            # Mark before deleting: the token decrypts on its own, so without
            # the marker it would keep authenticating after its cached copy
            # is deleted.
            await sync_to_async(_mark_access_token_revoked)(
                token.token, token.expires_at
            )
            await sync_to_async(cache.delete)(
                _access_hash_key(_access_token_hash(token.token))
            )
            await sync_to_async(cache.delete)(f"{ACCESS_PREFIX}{token.token}")
        elif isinstance(token, FutureAGIRefreshToken):
            # Mark the paired access token and the grant family before deleting
            # the refresh entry that names them so a retry after a cache error
            # can still finish revoking the whole grant.
            if token.access_token_hash:
                await sync_to_async(_mark_access_hash_revoked)(
                    token.access_token_hash, token.access_expires_at
                )
                await sync_to_async(cache.delete)(
                    _access_hash_key(token.access_token_hash)
                )
            if token.grant_id:
                await sync_to_async(_mark_grant_revoked)(
                    token.grant_id, token.access_expires_at
                )
            await sync_to_async(cache.delete)(f"{REFRESH_PREFIX}{token.token}")
        logger.info("oauth_token_revoked", client_id=token.client_id)
