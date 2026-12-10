"""OAuth 2.1 client utilities for MCP connector authentication.

Implements:
- OAuth server metadata discovery (RFC 8414)
- Dynamic Client Registration (RFC 7591)
- PKCE (RFC 7636) with S256 challenge method
- Token exchange and refresh flows

Every reply from the OAuth endpoints is read through ``outbound``: unencoded,
and only up to ``outbound.MAX_RESPONSE_BYTES``.
"""

import base64
import hashlib
import os
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import structlog
from django.conf import settings
from django.utils import timezone

from ee.falcon_ai import outbound
from ee.falcon_ai.models import ConnectorChanged
from integrations.services.credentials import CredentialManager

logger = structlog.get_logger(__name__)

HTTP_TIMEOUT = 15.0

# Marks a stored token or client secret as encrypted with the integration
# credential key (INTEGRATION_ENCRYPTION_KEY), as other stored credentials are.
ENCRYPTED_PREFIX = "enc::"

# Endpoints taken from the server's metadata. The authorization endpoint is
# opened in the user's browser; the token and registration endpoints receive
# the code, the client secret and the refresh token.
REQUIRED_METADATA_ENDPOINTS = ("authorization_endpoint", "token_endpoint")
OPTIONAL_METADATA_ENDPOINTS = ("registration_endpoint",)


def _is_https_endpoint(value) -> bool:
    """An absolute https URL with a host, no user information, and no
    whitespace or control characters."""
    if not isinstance(value, str) or not value:
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    if "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme.lower() == "https"
        and bool(parts.hostname)
        and "@" not in parts.netloc
        and port != 0
    )


def _endpoint(metadata: dict, key: str) -> str:
    """The metadata's ``key`` endpoint, or RuntimeError if it is not https.

    The message names the field only, never the remote value."""
    value = (metadata or {}).get(key)
    if not value:
        raise RuntimeError(f"No {key} in OAuth metadata")
    if not _is_https_endpoint(value):
        raise RuntimeError(
            f"The OAuth server's {key} must be an https URL; refusing to use it."
        )
    return str(value)


def _check_metadata_endpoints(metadata: dict) -> None:
    for key in REQUIRED_METADATA_ENDPOINTS:
        _endpoint(metadata, key)
    for key in OPTIONAL_METADATA_ENDPOINTS:
        if metadata.get(key):
            _endpoint(metadata, key)


def _metadata_endpoints_allowed(metadata) -> bool:
    if not isinstance(metadata, dict):
        return False
    try:
        _check_metadata_endpoints(metadata)
    except RuntimeError:
        return False
    return True


def integration_key_is_configured() -> bool:
    """True when the integration key was set by the operator.

    Without it, settings make a random key for each process; a value encrypted
    with that key cannot be read after a restart or by another process."""
    if not os.environ.get("INTEGRATION_ENCRYPTION_KEY"):
        return False
    return bool(getattr(settings, "INTEGRATION_ENCRYPTION_KEY", ""))


def _encode_token(value: str) -> str:
    """Encrypt a token value for storage; the result starts with
    ``ENCRYPTED_PREFIX``. Without a configured key the value is stored as
    base64 text, as before."""
    if not value:
        return ""
    if not integration_key_is_configured():
        return base64.b64encode(value.encode("utf-8")).decode("utf-8")
    blob = CredentialManager.encrypt({"v": value})
    return ENCRYPTED_PREFIX + blob.decode("utf-8")


def _decode_token(value: str) -> str:
    """Return the plaintext of a stored token value.

    Values written before encryption (plain base64) are still read; they are
    encrypted the next time the token is stored. A stored value that cannot
    be decrypted reads as no token."""
    if not value:
        return ""
    if value.startswith(ENCRYPTED_PREFIX):
        try:
            blob = value[len(ENCRYPTED_PREFIX) :].encode("utf-8")
            plaintext = CredentialManager.decrypt(blob).get("v", "")
        except (ValueError, AttributeError):
            # A changed key, an unset key or a corrupt value: no token.
            return ""
        return plaintext if isinstance(plaintext, str) else ""
    try:
        return base64.b64decode(value.encode("utf-8")).decode("utf-8")
    except Exception:
        # If it's not base64-encoded, return as-is (backward compat)
        return value


def discover_oauth_metadata(server_url: str) -> dict:
    """Fetch OAuth 2.0 Authorization Server Metadata (RFC 8414).

    Tries /.well-known/oauth-authorization-server first, then falls
    back to /.well-known/openid-configuration. Redirects are followed
    without reading their bodies (``outbound.get_json``).

    Returns the metadata dict or raises an exception.
    """
    # Normalize the base URL
    base_url = server_url.rstrip("/")
    # Strip any path beyond the origin for well-known discovery
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    well_known_paths = [
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
    ]

    last_error = None
    for path in well_known_paths:
        url = origin + path
        try:
            metadata = outbound.get_json(url, timeout=HTTP_TIMEOUT)
        except Exception as e:
            last_error = e
            logger.debug("oauth_metadata_attempt_failed", url=url, error=str(e))
            continue
        if metadata is None:
            continue
        if not isinstance(metadata, dict):
            last_error = ValueError("OAuth metadata is not a JSON object")
            continue
        # Outside the try: metadata naming an endpoint that is not https
        # refuses discovery rather than falling through to the next path.
        _check_metadata_endpoints(metadata)
        logger.info(
            "oauth_metadata_discovered",
            url=url,
            issuer=metadata.get("issuer"),
        )
        return metadata

    raise RuntimeError(
        f"Could not discover OAuth metadata from {origin}: "
        f"{outbound.failure_message(last_error) if last_error else 'not found'}"
    )


def register_client(metadata: dict, redirect_uri: str) -> dict:
    """Dynamic Client Registration (RFC 7591).

    Registers this application as an OAuth client with the authorization
    server. Returns the registration response containing client_id and
    optionally client_secret.
    """
    if not metadata.get("registration_endpoint"):
        raise RuntimeError(
            "OAuth server does not support Dynamic Client Registration "
            "(no registration_endpoint in metadata)"
        )
    registration_endpoint = _endpoint(metadata, "registration_endpoint")

    registration_payload = {
        "client_name": "Future AGI Falcon AI",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "client_secret_post",
    }

    result = outbound.post_json(
        registration_endpoint, timeout=HTTP_TIMEOUT, json=registration_payload
    )

    logger.info(
        "oauth_client_registered",
        client_id=result.get("client_id"),
        endpoint=registration_endpoint,
    )
    return result


def generate_pkce() -> dict:
    """Generate PKCE code_verifier and code_challenge (S256).

    Returns:
        {"code_verifier": str, "code_challenge": str}
    """
    # code_verifier: 43-128 chars of unreserved URI characters
    code_verifier = secrets.token_urlsafe(64)[:96]

    # code_challenge: BASE64URL(SHA256(code_verifier))
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    return {
        "code_verifier": code_verifier,
        "code_challenge": code_challenge,
    }


def _authorization_server_changed(previous: dict, current: dict) -> bool:
    """Whether ``current`` metadata names another authorization server than
    ``previous``: a different issuer or token endpoint."""
    return any(
        previous.get(key) != current.get(key) for key in ("issuer", "token_endpoint")
    )


def build_authorization_url(connector, redirect_uri: str) -> str:
    """Build the full OAuth authorization URL with PKCE.

    Discovers metadata if needed, registers client if needed, generates
    PKCE parameters, and saves state to the connector.

    Returns the authorization URL to redirect the user to. Raises
    ``ConnectorChanged``, saving nothing, if the connector was pointed at
    another server while this ran.
    """
    loaded_target = (connector.server_url, connector.transport)
    fields = [
        "oauth_server_metadata",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_code_verifier",
        "oauth_state",
    ]

    # Step 1: Discover metadata if not cached. Metadata cached before its
    # endpoints were checked is discovered again, and checked.
    metadata = connector.oauth_server_metadata
    if not _metadata_endpoints_allowed(metadata):
        previous = metadata if isinstance(metadata, dict) else {}
        metadata = discover_oauth_metadata(connector.server_url)
        connector.oauth_server_metadata = metadata
        if _authorization_server_changed(previous, metadata):
            # A different authorization server: the client registration and
            # any grant came from the previous one, so start both again.
            connector.oauth_client_id = ""
            connector.oauth_client_secret = ""
            connector.oauth_access_token = ""
            connector.oauth_refresh_token = ""
            connector.oauth_token_expires_at = None
            fields += [
                "oauth_access_token",
                "oauth_refresh_token",
                "oauth_token_expires_at",
            ]

    # A stored secret that no longer reads (the key changed) cannot be sent:
    # drop the registration so it runs again.
    if connector.oauth_client_secret and not _decode_token(
        connector.oauth_client_secret
    ):
        connector.oauth_client_id = ""
        connector.oauth_client_secret = ""

    # Step 2: Register client if no client_id
    if not connector.oauth_client_id:
        reg_result = register_client(metadata, redirect_uri)
        connector.oauth_client_id = reg_result.get("client_id", "")
        if reg_result.get("client_secret"):
            connector.oauth_client_secret = _encode_token(reg_result["client_secret"])

    # Step 3: Generate PKCE
    pkce = generate_pkce()
    connector.oauth_code_verifier = pkce["code_verifier"]

    # Step 4: Generate state
    state = secrets.token_urlsafe(32)
    connector.oauth_state = state

    # Step 5: Save connector, unless it was pointed elsewhere meanwhile
    if not connector.save_if_target_unchanged(loaded_target, fields):
        raise ConnectorChanged()

    # Step 6: Build the URL
    authorization_endpoint = _endpoint(metadata, "authorization_endpoint")
    scopes = metadata.get("scopes_supported", [])
    scope_str = " ".join(scopes) if scopes else ""

    params = {
        "response_type": "code",
        "client_id": connector.oauth_client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce["code_challenge"],
        "code_challenge_method": "S256",
    }
    if scope_str:
        params["scope"] = scope_str

    url = f"{authorization_endpoint}?{urlencode(params)}"
    logger.info("oauth_authorization_url_built", connector=connector.name)
    return url


def exchange_code_for_tokens(connector, code: str, redirect_uri: str) -> dict:
    """Exchange an authorization code for access and refresh tokens.

    Posts to the token endpoint with the code and PKCE verifier.
    Saves the tokens to the connector and returns the token response.
    Raises ``ConnectorChanged``, saving nothing, if the connector was pointed
    at another server, or a newer sign-in replaced this one's state, while
    the request ran.
    """
    loaded_target = (connector.server_url, connector.transport)
    loaded_state = connector.oauth_state
    token_endpoint = _endpoint(connector.oauth_server_metadata, "token_endpoint")

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": connector.oauth_client_id,
        "code_verifier": connector.oauth_code_verifier,
    }

    # Include client_secret if we have one
    client_secret = _decode_token(connector.oauth_client_secret)
    if client_secret:
        payload["client_secret"] = client_secret

    token_data = outbound.post_json(
        token_endpoint,
        timeout=HTTP_TIMEOUT,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    # Save tokens
    connector.oauth_access_token = _encode_token(token_data.get("access_token", ""))
    connector.oauth_refresh_token = _encode_token(token_data.get("refresh_token", ""))

    expires_in = token_data.get("expires_in")
    if expires_in:
        connector.oauth_token_expires_at = timezone.now() + timedelta(
            seconds=int(expires_in)
        )
    else:
        connector.oauth_token_expires_at = None

    # Clear PKCE and state (single-use)
    connector.oauth_code_verifier = ""
    connector.oauth_state = ""
    connector.is_verified = True
    connector.last_error = ""

    saved = connector.save_if_target_unchanged(
        loaded_target,
        [
            "oauth_access_token",
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "oauth_code_verifier",
            "oauth_state",
            "is_verified",
            "last_error",
        ],
        expected={"oauth_state": loaded_state},
    )
    if not saved:
        raise ConnectorChanged()

    logger.info(
        "oauth_tokens_exchanged",
        connector=connector.name,
        has_refresh=bool(token_data.get("refresh_token")),
    )
    return token_data


def refresh_access_token(connector) -> dict:
    """Refresh an expired access token using the refresh token.

    Returns the new token response dict. Raises ``ConnectorChanged``, saving
    nothing, if the connector was pointed at another server, or its sign-in
    or refresh token was replaced, while the request ran.
    """
    loaded_target = (connector.server_url, connector.transport)
    # The sign-in this refresh belongs to: a new authorization server (a new
    # registration) or a repoint and back clears these, so tokens from the
    # old one are never stored next to the new one. The refresh token is
    # compared as stored (the stored text, not the plaintext), so a newer
    # sign-in, or another refresh that rotated it, is not overwritten.
    loaded_sign_in = {
        "oauth_client_id": connector.oauth_client_id,
        "oauth_server_metadata": connector.oauth_server_metadata,
        "oauth_refresh_token": connector.oauth_refresh_token,
    }
    token_endpoint = _endpoint(connector.oauth_server_metadata, "token_endpoint")

    refresh_token = _decode_token(connector.oauth_refresh_token)
    if not refresh_token:
        raise RuntimeError("No refresh token available; re-authorization required")

    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": connector.oauth_client_id,
    }

    client_secret = _decode_token(connector.oauth_client_secret)
    if client_secret:
        payload["client_secret"] = client_secret

    token_data = outbound.post_json(
        token_endpoint,
        timeout=HTTP_TIMEOUT,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    # Update stored tokens
    connector.oauth_access_token = _encode_token(token_data.get("access_token", ""))

    # Some servers rotate refresh tokens
    if token_data.get("refresh_token"):
        connector.oauth_refresh_token = _encode_token(token_data["refresh_token"])

    expires_in = token_data.get("expires_in")
    if expires_in:
        connector.oauth_token_expires_at = timezone.now() + timedelta(
            seconds=int(expires_in)
        )
    else:
        connector.oauth_token_expires_at = None

    connector.last_error = ""
    saved = connector.save_if_target_unchanged(
        loaded_target,
        [
            "oauth_access_token",
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "last_error",
        ],
        expected=loaded_sign_in,
    )
    if not saved:
        raise ConnectorChanged()

    logger.info("oauth_token_refreshed", connector=connector.name)
    return token_data


def get_valid_access_token(connector) -> str:
    """Get a valid access token, refreshing if expired.

    Returns the plaintext access token string.
    Raises RuntimeError if no token is available and refresh fails. Raises
    ``ConnectorChanged`` as it is if the refresh lost to another change (a
    newer sign-in, a repoint): no token is returned then, and the caller
    answers that the connector changed without saving anything.
    """
    access_token = _decode_token(connector.oauth_access_token)

    if not access_token:
        raise RuntimeError("No OAuth access token; connector requires authorization")

    # Check expiration (with 60-second buffer)
    if connector.oauth_token_expires_at:
        if timezone.now() >= connector.oauth_token_expires_at - timedelta(seconds=60):
            logger.info("oauth_token_expired_refreshing", connector=connector.name)
            try:
                refresh_access_token(connector)
                access_token = _decode_token(connector.oauth_access_token)
            except ConnectorChanged:
                raise
            except Exception as e:
                logger.error(
                    "oauth_refresh_failed",
                    connector=connector.name,
                    error=str(e),
                )
                raise RuntimeError(
                    f"OAuth token expired and refresh failed: {e}"
                ) from e

    return access_token
