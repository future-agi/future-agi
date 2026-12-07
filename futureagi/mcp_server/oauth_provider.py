"""OAuth 2.0 Authorization Server Provider for MCP SDK integration.

Implements the OAuthAuthorizationServerProvider protocol using Django cache
(Redis-backed) for storage of clients, codes, and tokens.
"""

import base64
import hashlib
import secrets
import time
from contextvars import ContextVar

import structlog
from asgiref.sync import sync_to_async
from django.core.cache import cache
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
# Records, by hash, an access token this provider issued and has not revoked.
# /mcp accepts a provider token only while its record exists.
ACCESS_LIVE_PREFIX = "mcp_oauth_access_live:"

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


def _grant_connection(
    user_id, organization_id, workspace_id, connection_id=None, *, create=False
) -> str | None:
    """The id of the MCP connection a grant is tied to, or None to refuse.

    Resolves the workspace the way requests to /mcp do: the code's workspace,
    or the organization's default workspace when the code names none. With
    ``create``, as the consent step calls it, creates the connection, enabled,
    when the user has none for that workspace, so a refresh before the first
    /mcp request works. Otherwise only the connection ``connection_id`` names
    is accepted, so a code cannot outlive the deletion of its connection. A
    connection the user turned off is not turned back on here: the grant is
    refused, and the user turns it on again in settings."""
    from django.core.exceptions import ValidationError

    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from mcp_server.models.connection import MCPConnection
    from mcp_server.usage_helpers import get_or_create_connection

    # A code outlives the account and its membership, so both are checked
    # again, as a refresh does.
    if not _principal_is_active(user_id, organization_id):
        return None
    try:
        user = User.objects.filter(id=user_id).first()
        organization = Organization.objects.filter(id=organization_id).first()
        if user is None or organization is None:
            return None
        workspaces = Workspace.objects.all().filter(
            organization=organization, is_active=True
        )
        if workspace_id:
            workspace = workspaces.filter(id=workspace_id).first()
            if workspace is None:
                return None
        else:
            workspace = workspaces.filter(is_default=True).first()
        if workspace is not None and not user.can_access_workspace(workspace):
            return None
        if create:
            connection = get_or_create_connection(user, organization, workspace)
        elif connection_id:
            connection = MCPConnection.no_workspace_objects.filter(
                id=connection_id, user=user, workspace=workspace, deleted=False
            ).first()
        else:
            connection = None
    except (ValueError, ValidationError):
        return None
    if connection is None or not connection.is_active:
        return None
    return str(connection.id)


def _grant_connection_on_fresh_connection(
    user_id, organization_id, workspace_id, connection_id
) -> str | None:
    """_grant_connection with the database connection handling described in
    _principal_is_active_on_fresh_connection."""
    close_old_connections()
    try:
        return _grant_connection(user_id, organization_id, workspace_id, connection_id)
    finally:
        close_old_connections()


def _connection_is_active(user_id, connection_id) -> bool:
    """Whether the MCP connection a refresh token is tied to still exists, is
    the user's, is enabled, and is for a workspace the user can still open.

    The token names the connection created or reused when it was first issued.
    A connection that was turned off, deleted, or replaced by a new one after
    a delete refuses the refresh, whichever way it was changed. A token that
    names no connection was issued before tokens were tied to one and is
    refused; the client asks the user to consent again."""
    from django.core.exceptions import ValidationError

    from mcp_server.models.connection import MCPConnection

    if not connection_id:
        return False
    try:
        connection = (
            MCPConnection.no_workspace_objects.select_related("user", "workspace")
            .filter(id=connection_id, user_id=user_id, is_active=True, deleted=False)
            .first()
        )
    except (ValueError, ValidationError):
        return False
    if connection is None:
        return False
    workspace = connection.workspace
    return workspace is None or (
        workspace.is_active and connection.user.can_access_workspace(workspace)
    )


def _principal_is_active_on_fresh_connection(
    user_id, organization_id, connection_id=None
) -> bool:
    """Run the account and MCP connection checks with the connection handling
    Django's request cycle would give them. The OAuth app is served outside
    that cycle, so without this a connection the database has dropped is
    reused and fails."""
    close_old_connections()
    try:
        if not _principal_is_active(user_id, organization_id):
            return False
        return _connection_is_active(user_id, connection_id)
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


def _record_access_token_live(
    token: str, expires_at: int | None, connection_id
) -> None:
    # Kept for the rest of the token's life, rounded up as the marker is. The
    # value is the connection the grant is bound to.
    if expires_at:
        ttl = max(int(expires_at - time.time()) + 2, 1)
    else:
        ttl = ACCESS_TTL
    key = f"{ACCESS_LIVE_PREFIX}{_access_token_hash(token)}"
    cache.set(key, str(connection_id or ""), ttl)


def access_token_connection_id(token: str) -> str | None:
    """The connection of an access token this provider issued and has not
    revoked, or None. A record without one counts as no record. A cache error
    propagates, as for access_token_is_revoked."""
    value = cache.get(f"{ACCESS_LIVE_PREFIX}{_access_token_hash(token)}")
    return value if isinstance(value, str) and value else None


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
    # The MCP connection consent created or reused. The exchange accepts only
    # that connection and never creates one; a code without it is refused.
    connection_id: str | None = None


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
    # The MCP connection the grant is tied to. A refresh is refused unless
    # that same connection still exists and is enabled. None for tokens
    # issued before grants were tied to a connection.
    connection_id: str | None = None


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
                    "and must not contain a fragment or user information."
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

        # Claim and mirror the owner before consuming the code or writing tokens.
        # If cache.add or the metadata write fails, the client can retry the code
        # without a consumed grant or orphan token records.
        await sync_to_async(_record_client_owner)(
            authorization_code.client_id,
            authorization_code.user_id,
            authorization_code.organization_id,
        )

        # Tie the grant to the MCP connection consent bound the code to; none is
        # created here. Done before the code is consumed, so a database outage
        # leaves the code usable for a retry.
        try:
            connection_id = await sync_to_async(_grant_connection_on_fresh_connection)(
                authorization_code.user_id,
                authorization_code.organization_id,
                authorization_code.workspace_id,
                authorization_code.connection_id,
            )
        except (DatabaseError, InterfaceError) as e:
            logger.error(
                "oauth_code_connection_check_unavailable",
                user_id=authorization_code.user_id,
                error_type=type(e).__name__,
            )
            raise AccountCheckUnavailable("the account could not be checked") from e
        if connection_id is None:
            # The connection is turned off or deleted, the code names none, or
            # the code's workspace is gone. The code is spent, nothing issued.
            await sync_to_async(cache.delete)(code_key)
            logger.warning(
                "oauth_code_connection_inactive",
                client_id=authorization_code.client_id,
                user_id=authorization_code.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code expired or already used",
            )

        # Parallel submissions of the same code can all reach the owner claim,
        # but they carry the same principal. The atomic delete below still allows
        # only one submission to exchange the code; a losing replay cannot
        # change the owner's identity.
        consumed = await sync_to_async(cache.delete)(code_key)
        if not consumed:
            logger.warning(
                "oauth_code_replay_rejected",
                client_id=authorization_code.client_id,
                user_id=authorization_code.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code already used",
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
        await sync_to_async(cache.set)(
            f"{ACCESS_PREFIX}{access_token_str}",
            access_data.model_dump(mode="json"),
            ACCESS_TTL,
        )
        await sync_to_async(_record_access_token_live)(
            access_token_str, access_data.expires_at, connection_id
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
            connection_id=connection_id,
        )
        await sync_to_async(cache.set)(
            f"{REFRESH_PREFIX}{refresh_token_str}",
            refresh_data.model_dump(mode="json"),
            REFRESH_TTL,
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

        # Check the account and the MCP connection before the old token is
        # deleted, so a refusal or a database outage leaves it in place.
        try:
            active = await sync_to_async(_principal_is_active_on_fresh_connection)(
                refresh_token.user_id,
                refresh_token.organization_id,
                refresh_token.connection_id,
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

        # Consume the old refresh token. The delete is atomic, so of two
        # exchanges of one token only one mints, and a /revoke of this refresh
        # token that deleted it first leaves nothing to consume.
        consumed = await sync_to_async(cache.delete)(
            f"{REFRESH_PREFIX}{refresh_token.token}"
        )
        if not consumed:
            logger.warning(
                "oauth_refresh_replay_rejected",
                client_id=refresh_token.client_id,
                user_id=refresh_token.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )
        # A /revoke of the paired access token cannot delete that entry, as it
        # holds only the refresh token's hash; it marks the hash first. So
        # re-check the marker after the delete, before anything is minted. A
        # revoke that lands after this check is not stopped.
        if await sync_to_async(_refresh_token_is_revoked)(refresh_token.token):
            logger.warning(
                "oauth_refresh_revoked_rejected",
                client_id=refresh_token.client_id,
                user_id=refresh_token.user_id,
            )
            raise TokenError(
                error="invalid_grant",
                error_description="refresh token is no longer valid",
            )
        # Retire the access token issued with the old refresh token, as its
        # /revoke would, so only the newest pair of the grant works.
        if refresh_token.access_token_hash:
            await sync_to_async(cache.delete)(
                f"{ACCESS_LIVE_PREFIX}{refresh_token.access_token_hash}"
            )
            await sync_to_async(_mark_access_hash_revoked)(
                refresh_token.access_token_hash, refresh_token.access_expires_at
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
        await sync_to_async(cache.set)(
            f"{ACCESS_PREFIX}{access_token_str}",
            access_data.model_dump(mode="json"),
            ACCESS_TTL,
        )
        await sync_to_async(_record_access_token_live)(
            access_token_str, access_data.expires_at, refresh_token.connection_id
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
            connection_id=refresh_token.connection_id,
        )
        await sync_to_async(cache.set)(
            f"{REFRESH_PREFIX}{new_refresh_str}",
            new_refresh_data.model_dump(mode="json"),
            REFRESH_TTL,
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
            await sync_to_async(cache.delete)(
                f"{ACCESS_LIVE_PREFIX}{_access_token_hash(token.token)}"
            )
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
                await sync_to_async(cache.delete)(
                    f"{ACCESS_LIVE_PREFIX}{token.access_token_hash}"
                )
                await sync_to_async(_mark_access_hash_revoked)(
                    token.access_token_hash, token.access_expires_at
                )
            await sync_to_async(cache.delete)(f"{REFRESH_PREFIX}{token.token}")
        logger.info("oauth_token_revoked", client_id=token.client_id)
