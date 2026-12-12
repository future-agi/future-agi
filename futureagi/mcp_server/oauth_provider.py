"""OAuth 2.0 Authorization Server Provider for MCP SDK integration.

Implements the OAuthAuthorizationServerProvider protocol using Django cache
(Redis-backed) for storage of clients, codes, and tokens.
"""

import base64
import hashlib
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
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from mcp_server.oauth_utils import is_allowed_redirect_uri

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
# Marks a refresh token revoked together with the access token issued with it.
# The access record holds only a hash of the refresh token, not the token.
REVOKED_REFRESH_PREFIX = "mcp_oauth_revoked_refresh:"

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


def _principal_is_active(user_id, organization_id) -> bool:
    """Whether a token's user is still active and still a member of the
    token's organization. Tokens outlive both, so a refresh checks."""
    from django.core.exceptions import ValidationError

    from accounts.models.organization import Organization
    from accounts.models.user import User

    try:
        user = User.objects.filter(id=user_id).first()
        organization = Organization.objects.filter(id=organization_id).first()
    except (ValueError, ValidationError):
        return False
    if user is None or not user.is_active or organization is None:
        return False
    return user.get_membership_level(organization) is not None


class AccountCheckUnavailable(Exception):
    """The account behind a refresh token could not be checked.

    Raised as a plain exception, not TokenError, so the token endpoint answers
    with a 5xx that clients retry, instead of a 4xx that some clients read as a
    lost grant and drop the refresh token."""


def _principal_is_active_on_fresh_connection(user_id, organization_id) -> bool:
    """Run the account check with the connection handling Django's request
    cycle would give it. The OAuth app is served outside that cycle, so
    without this a connection the database has dropped is reused and fails."""
    close_old_connections()
    try:
        return _principal_is_active(user_id, organization_id)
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


def access_token_is_revoked(token: str) -> bool:
    """Whether the access token was revoked. A cache error propagates, so a
    request fails rather than authenticating unchecked."""
    return cache.get(_revoked_access_key(token)) is not None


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


def _refresh_token_is_revoked(token: str) -> bool:
    key = f"{REVOKED_REFRESH_PREFIX}{_refresh_token_hash(token)}"
    return cache.get(key) is not None


def _mark_refresh_hash_revoked(token_hash: str) -> None:
    # A refresh entry lives at most REFRESH_TTL from now, so the marker does too.
    cache.set(f"{REVOKED_REFRESH_PREFIX}{token_hash}", True, REFRESH_TTL)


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


class FutureAGIAccessToken(AccessToken):
    """Access token with Future AGI user context."""

    user_id: str
    organization_id: str
    workspace_id: str | None = None
    # Hash of the refresh token issued with this one. None for tokens issued
    # before pairs were recorded and for tokens loaded from their own contents.
    refresh_token_hash: str | None = None


class FutureAGIRefreshToken(RefreshToken):
    """Refresh token with Future AGI user context."""

    user_id: str
    organization_id: str
    workspace_id: str | None = None
    # Hash and expiry of the access token issued with this one. None for
    # tokens issued before pairs were recorded.
    access_token_hash: str | None = None
    access_expires_at: int | None = None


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
redis.call('SET', KEYS[5], ARGV[6], 'EX', tonumber(ARGV[2]))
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
    refresh: FutureAGIRefreshToken,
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

    client_key = f"{CLIENT_PREFIX}{refresh.client_id}"
    meta_key = f"{CLIENT_META_PREFIX}{refresh.client_id}"
    owner_key = f"{CLIENT_OWNER_PREFIX}{refresh.client_id}"
    new_refresh_key = f"{REFRESH_PREFIX}{refresh.token}"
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
    encoded_refresh = redis_client.encode(refresh.model_dump(mode="json"))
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
                existing_meta, refresh.user_id, refresh.organization_id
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
                str(REFRESH_TTL),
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
        if outcome != "retry":
            return outcome
    return "retry"


def _commit_token_exchange(
    *,
    grant_key: str,
    grant_kind: Literal["code", "refresh"],
    grant_token: str,
    access: FutureAGIAccessToken,
    refresh: FutureAGIRefreshToken,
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
                client_id=refresh.client_id,
                user_id=refresh.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code already used",
            )
        raise TokenError(
            error="invalid_grant",
            error_description="refresh token is no longer valid",
        )

    client_key = f"{CLIENT_PREFIX}{refresh.client_id}"
    meta_key = f"{CLIENT_META_PREFIX}{refresh.client_id}"
    owner_key = f"{CLIENT_OWNER_PREFIX}{refresh.client_id}"
    new_refresh_key = f"{REFRESH_PREFIX}{refresh.token}"
    new_access_key = f"{ACCESS_PREFIX}{access.token}"

    backend = _resolve_locmem_backend()
    tracked_keys = (
        grant_key,
        client_key,
        meta_key,
        owner_key,
        new_refresh_key,
        new_access_key,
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
                        client_id=refresh.client_id,
                        user_id=refresh.user_id,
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
                    existing_meta, refresh.user_id, refresh.organization_id
                )
                cache.add(owner_key, legacy_owner, ttl)
                merged_meta = {
                    **(existing_meta if isinstance(existing_meta, dict) else {}),
                    **legacy_owner,
                }
                cache.set(meta_key, merged_meta, ttl)

            cache.set(new_refresh_key, refresh.model_dump(mode="json"), REFRESH_TTL)
            cache.set(new_access_key, access.model_dump(mode="json"), ACCESS_TTL)

            if backend is not None:
                with cast(Any, backend)._lock:
                    expire_info = cast(Any, backend)._expire_info
                    expire_info[made_keys[client_key]] = deadline
                    expire_info[made_keys[owner_key]] = deadline
                    expire_info[made_keys[meta_key]] = deadline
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
                    cache.delete(new_refresh_key)
                    cache.set(grant_key, prior_grant_val, restore_ttl)
                except Exception:
                    logger.exception("oauth_grant_rollback_failed")
            raise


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
        return _without_disallowed_redirect_uris(client)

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

    async def _auto_approve(
        self,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
    ) -> str:
        """DEBUG mode: auto-approve using first active user."""
        from accounts.models.user import User
        from accounts.models.workspace import Workspace

        user = await sync_to_async(
            lambda: (
                User.objects.all()
                .select_related("organization")
                .order_by("created_at")
                .first()
            )
        )()

        if not user:
            raise ValueError("No users found for auto-approve")

        org = user.organization
        workspace = await sync_to_async(
            lambda: (
                Workspace.objects.all()
                .filter(organization=org, is_default=True, is_active=True)
                .first()
            )
        )()

        # Generate authorization code
        code_value = secrets.token_urlsafe(32)
        scopes = params.scopes or []

        auth_code = FutureAGIAuthorizationCode(
            code=code_value,
            scopes=scopes,
            expires_at=time.time() + CODE_TTL,
            client_id=client.client_id or "",
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            user_id=str(user.id),
            organization_id=str(org.id),
            workspace_id=str(workspace.id) if workspace else None,
        )

        await sync_to_async(cache.set)(
            f"{CODE_PREFIX}{code_value}",
            auth_code.model_dump(mode="json"),
            CODE_TTL,
        )

        logger.info(
            "oauth_auto_approved",
            user_id=str(user.id),
            client_id=client.client_id,
        )

        redirect_url = construct_redirect_uri(
            str(params.redirect_uri),
            code=code_value,
            state=params.state,
        )
        return redirect_url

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

        client_key = f"{CLIENT_PREFIX}{authorization_code.client_id}"
        if await sync_to_async(cache.get)(client_key) is None:
            raise TokenError(error="invalid_grant", error_description="Client expired")

        # Claim and mirror the owner before consuming the code or writing tokens.
        # If cache.add or the metadata write fails, the client can retry the code
        # without a consumed grant or orphan token records.
        await sync_to_async(_record_client_owner)(
            authorization_code.client_id,
            authorization_code.user_id,
            authorization_code.organization_id,
        )

        # Generate access token
        access_token_str, expires_at = await sync_to_async(generate_oauth_token)(
            user_id=authorization_code.user_id,
            org_id=authorization_code.organization_id,
            workspace_id=authorization_code.workspace_id,
            client_id=authorization_code.client_id,
            scope=authorization_code.scopes,
        )

        # Generate refresh token
        refresh_token_str = await sync_to_async(generate_refresh_token)(
            user_id=authorization_code.user_id,
            org_id=authorization_code.organization_id,
            client_id=authorization_code.client_id,
            scope=authorization_code.scopes,
        )

        # Store access token metadata in cache. Each record names the other
        # token of the pair by hash, so revoking either one revokes both.
        access_data = FutureAGIAccessToken(
            token=access_token_str,
            client_id=authorization_code.client_id,
            scopes=authorization_code.scopes,
            expires_at=int(expires_at.timestamp()),
            resource=authorization_code.resource,
            user_id=authorization_code.user_id,
            organization_id=authorization_code.organization_id,
            workspace_id=authorization_code.workspace_id,
            refresh_token_hash=_refresh_token_hash(refresh_token_str),
        )

        # Store refresh token metadata in cache
        refresh_data = FutureAGIRefreshToken(
            token=refresh_token_str,
            client_id=authorization_code.client_id,
            scopes=authorization_code.scopes,
            user_id=authorization_code.user_id,
            organization_id=authorization_code.organization_id,
            workspace_id=authorization_code.workspace_id,
            access_token_hash=_access_token_hash(access_token_str),
            access_expires_at=access_data.expires_at,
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
        # No account check here: /revoke loads tokens through this method, and a
        # token that loads is a token it can delete. Requests to /mcp check the
        # account and revocation in mcp_app._authenticate_via_oauth.
        # A revoked token stays revoked even though it would still decrypt.
        if await sync_to_async(access_token_is_revoked)(token):
            return None
        # Try cache first
        data = await sync_to_async(cache.get)(f"{ACCESS_PREFIX}{token}")
        if data is not None:
            try:
                access = FutureAGIAccessToken.model_validate(data)
                if access.expires_at and access.expires_at < time.time():
                    await sync_to_async(cache.delete)(f"{ACCESS_PREFIX}{token}")
                    return None
                return access
            except Exception:
                logger.exception("oauth_load_access_failed")

        # Fall back to decrypting the token directly (survives cache restart)
        from mcp_server.oauth_utils import decrypt_oauth_token

        payload = await sync_to_async(decrypt_oauth_token)(token)
        if not payload or payload.get("type") != "mcp_oauth":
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
        )

    # ── Refresh Token ────────────────────────────────────────────────

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> FutureAGIRefreshToken | None:
        data = await sync_to_async(cache.get)(f"{REFRESH_PREFIX}{refresh_token}")
        if data is None:
            return None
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
        # The account is checked in exchange_refresh_token, not here, so that
        # /revoke can still load and delete the token of an inactive account.
        return rt

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: FutureAGIRefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        from mcp_server.oauth_utils import generate_oauth_token, generate_refresh_token

        # Check the account before the old token is deleted, so a refusal or a
        # database outage leaves it in place.
        try:
            active = await sync_to_async(_principal_is_active_on_fresh_connection)(
                refresh_token.user_id, refresh_token.organization_id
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

        effective_scopes = scopes if scopes else refresh_token.scopes

        # Generate new access token
        access_token_str, expires_at = await sync_to_async(generate_oauth_token)(
            user_id=refresh_token.user_id,
            org_id=refresh_token.organization_id,
            workspace_id=refresh_token.workspace_id,
            client_id=refresh_token.client_id,
            scope=effective_scopes,
        )

        # Generate new refresh token (rotation)
        new_refresh_str = await sync_to_async(generate_refresh_token)(
            user_id=refresh_token.user_id,
            org_id=refresh_token.organization_id,
            client_id=refresh_token.client_id,
            scope=effective_scopes,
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
            refresh_token_hash=_refresh_token_hash(new_refresh_str),
        )

        # Store new refresh token
        new_refresh_data = FutureAGIRefreshToken(
            token=new_refresh_str,
            client_id=refresh_token.client_id,
            scopes=effective_scopes,
            user_id=refresh_token.user_id,
            organization_id=refresh_token.organization_id,
            workspace_id=refresh_token.workspace_id,
            access_token_hash=_access_token_hash(access_token_str),
            access_expires_at=access_data.expires_at,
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
            # The refresh token issued with it is revoked too. Tokens issued
            # before pairs were recorded, or loaded from their own contents
            # after the cached record is gone, name no refresh token. This
            # marker goes first: once the access marker is set the access
            # token no longer loads, so a retry could not reach this step.
            if token.refresh_token_hash:
                await sync_to_async(_mark_refresh_hash_revoked)(
                    token.refresh_token_hash
                )
            # Mark before deleting: the token decrypts on its own, so without
            # the marker it would keep authenticating after its cached copy
            # is deleted.
            await sync_to_async(_mark_access_token_revoked)(
                token.token, token.expires_at
            )
            await sync_to_async(cache.delete)(f"{ACCESS_PREFIX}{token.token}")
        elif isinstance(token, FutureAGIRefreshToken):
            # Mark the access token issued with it before deleting the entry
            # that names it. Refresh tokens issued before pairs were recorded
            # name no access token; that one lasts until it expires.
            if token.access_token_hash:
                await sync_to_async(_mark_access_hash_revoked)(
                    token.access_token_hash, token.access_expires_at
                )
            await sync_to_async(cache.delete)(f"{REFRESH_PREFIX}{token.token}")
        logger.info("oauth_token_revoked", client_id=token.client_id)
