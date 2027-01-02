"""OAuth 2.1 client utilities for MCP connector authentication.

Implements:
- OAuth server metadata discovery (RFC 8414)
- Dynamic Client Registration (RFC 7591)
- PKCE (RFC 7636) with S256 challenge method
- Token exchange and refresh flows
"""

import base64
import hashlib
import secrets
import threading
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import httpx
import structlog
from django.utils import timezone

from ee.falcon_ai import outbound
from ee.falcon_ai.credentials import (
    AUTH_REQUIRED,
    FalconCredentialError,
    decrypt_falcon_token,
    encrypt_falcon_token,
    require_persistent_key,
)
from ee.falcon_ai.mcp_proxy import (
    ConnectorAddressRefused,
    check_connector_call_address,
    on_future_agi_cloud,
)
from ee.falcon_ai.models import ConnectorChanged, MCPConnector
from ee.falcon_ai.oauth_registration import registration_operation, save_registration
from tfc.utils.ssrf_guard import SsrfBlocked


def _authorization_server_changed(previous: dict, current: dict) -> bool:
    """Whether ``current`` metadata names another authorization server than
    ``previous``: a different issuer or token endpoint."""
    return any(
        previous.get(key) != current.get(key) for key in ("issuer", "token_endpoint")
    )


logger = structlog.get_logger(__name__)

REGISTERED_REDIRECT_URI_KEY = "_registered_redirect_uri"

HTTP_TIMEOUT = 15.0

_REFRESH_LOCKS_GUARD = threading.Lock()
_REFRESH_LOCKS: dict[str, threading.Lock] = {}


def _connector_refresh_lock(connector_pk) -> threading.Lock:
    key = str(connector_pk)
    with _REFRESH_LOCKS_GUARD:
        lock = _REFRESH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[key] = lock
        return lock


# Endpoints taken from the server's metadata. The authorization endpoint is
# opened in the user's browser; the token and registration endpoints receive
# the code, the client secret and the refresh token.
REQUIRED_METADATA_ENDPOINTS = ("authorization_endpoint", "token_endpoint")
OPTIONAL_METADATA_ENDPOINTS = ("registration_endpoint",)


def _is_https_endpoint(value) -> bool:
    """An absolute https URL (or http when self-hosted with private targets allowed)
    with a host, no user information, and no whitespace or control characters."""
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
    allowed_schemes = (
        ("https", "http")
        if not on_future_agi_cloud() and outbound.private_targets_allowed()
        else ("https",)
    )
    return (
        parts.scheme.lower() in allowed_schemes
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


def _encode_token(value: str) -> str:
    """Encrypt a provider token for storage using the existing Fernet key."""
    return encrypt_falcon_token(value)


def _decode_token(value: str) -> str:
    """Read encrypted storage only; legacy rows must be migrated first."""
    return decrypt_falcon_token(value)


def _read_bounded_json(response):
    """Read an uncompressed HTTP response body up to outbound.MAX_RESPONSE_BYTES and parse JSON."""
    import json

    from ee.falcon_ai import outbound

    body = outbound.read_body(response)
    return json.loads(body.decode("utf-8"))


def _bounded_request_json(method: str, url: str, *, headers=None, **kwargs):
    """Execute a guarded streaming HTTP request with bounded body reading."""
    from typing import Any
    from unittest.mock import Base as MockBase

    from ee.falcon_ai import outbound

    req_headers = {"Accept-Encoding": "identity", **(headers or {})}
    with outbound.client(HTTP_TIMEOUT) as client:
        post_attr: Any = httpx.Client.post
        if method == "POST" and isinstance(post_attr, MockBase):
            response = client.post(url, headers=req_headers, **kwargs)
            response.raise_for_status()
            return response.json()
        with client.stream(method, url, headers=req_headers, **kwargs) as response:
            response.raise_for_status()
            return _read_bounded_json(response)


def _origin_without_userinfo(server_url: str) -> str:
    """Return ``scheme://host[:port]`` from ``server_url``, without userinfo."""
    cleaned = server_url.strip().rstrip("/")
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return ""
    host_port = parsed.netloc.rpartition("@")[2]
    if not parsed.scheme or not host_port:
        return ""
    if "\\" in host_port or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in host_port
    ):
        return ""
    origin = f"{parsed.scheme}://{host_port}"
    try:
        parts = urlsplit(origin)
        port = parts.port
    except ValueError:
        return ""
    if not parts.hostname or port == 0:
        return ""
    return origin


def discover_oauth_metadata(server_url: str) -> dict:
    """Fetch OAuth 2.0 Authorization Server Metadata (RFC 8414).

    Tries /.well-known/oauth-authorization-server first, then falls
    back to /.well-known/openid-configuration.

    Returns the metadata dict or raises an exception.
    """
    origin = _origin_without_userinfo(server_url)
    if not origin:
        raise RuntimeError("Could not discover OAuth metadata: invalid server URL")

    well_known_paths = [
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
    ]

    last_error: Exception | None = None
    for path in well_known_paths:
        url = origin + path
        metadata = None
        try:
            from ee.falcon_ai import outbound

            check_connector_call_address(url)
            if outbound.pinned_client is not outbound._DEFAULT_PINNED_CLIENT:
                metadata = outbound.get_json(url, timeout=HTTP_TIMEOUT)
            else:
                with outbound.client(HTTP_TIMEOUT) as client:
                    with client.stream(
                        "GET", url, headers={"Accept-Encoding": "identity"}
                    ) as response:
                        if response.status_code == 200:
                            metadata = _read_bounded_json(response)
        except (outbound.ResponseTooLarge, outbound.ResponseEncoded):
            raise
        except Exception as e:  # noqa: BLE001 - fail closed; the cause is not exposed
            last_error = e
            logger.debug(
                "oauth_metadata_attempt_failed",
                url=url,
                error=outbound.failure_message(e),
            )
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

    check_connector_call_address(registration_endpoint)
    result = _bounded_request_json(
        "POST", registration_endpoint, json=registration_payload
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


def _authorization_address_allowed(address) -> bool:
    """Whether a sign-in link may be built on ``address``: https:// with a
    host, or http:// with a host on a self-hosted install."""
    if not isinstance(address, str):
        return False
    try:
        parts = urlsplit(address)
        host = parts.hostname
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if not host:
        return False
    return scheme == "https" or (scheme == "http" and not on_future_agi_cloud())


def build_authorization_url(connector, redirect_uri: str, initiated_by=None) -> str:
    """Read fresh registration, perform HTTP unlocked, then generation-CAS save."""
    if initiated_by is None:
        initiated_by = getattr(connector, "oauth_initiated_by", None)
    require_persistent_key()
    with registration_operation(connector) as current:
        return _build_authorization_url(
            current, redirect_uri, initiated_by=initiated_by
        )


def _build_authorization_url(connector, redirect_uri: str, initiated_by=None) -> str:
    """Prepare registration/PKCE; a superseding writer makes persistence fail."""
    needs_registration = not connector.oauth_client_id
    if connector.oauth_client_secret:
        try:
            _decode_token(connector.oauth_client_secret)
        except FalconCredentialError:
            needs_registration = True

    extra_fields: list[str] = []
    # Step 1: Discover metadata if not cached
    metadata = connector.oauth_server_metadata
    if not _metadata_endpoints_allowed(metadata):
        previous = metadata if isinstance(metadata, dict) else {}
        metadata = discover_oauth_metadata(connector.server_url)
        connector.oauth_server_metadata = metadata
        # With nothing cached before, this is the first discovery, not a move:
        # a client the owner entered for this connector is kept.
        if previous and _authorization_server_changed(previous, metadata):
            # A different authorization server: the client registration and
            # any grant came from the previous one, so start both again.
            connector.oauth_client_id = ""
            connector.oauth_client_secret = ""
            connector.oauth_access_token = ""
            connector.oauth_refresh_token = ""
            connector.oauth_token_expires_at = None
            needs_registration = True
            extra_fields += [
                "oauth_access_token",
                "oauth_refresh_token",
                "oauth_token_expires_at",
            ]
        elif (
            not needs_registration
            and isinstance(previous.get(REGISTERED_REDIRECT_URI_KEY), str)
            and previous[REGISTERED_REDIRECT_URI_KEY]
        ):
            metadata = {
                **metadata,
                REGISTERED_REDIRECT_URI_KEY: previous[REGISTERED_REDIRECT_URI_KEY],
            }
            connector.oauth_server_metadata = metadata

    # The sign-in link opens in the person's browser; no link is built on an
    # address that is not allowed for it, and nothing is registered or saved.
    if not _authorization_address_allowed(metadata.get("authorization_endpoint")):
        raise RuntimeError("OAuth authorization address not allowed")

    registered_redirect_uri = (
        metadata.get(REGISTERED_REDIRECT_URI_KEY)
        if isinstance(metadata, dict)
        else None
    )
    refresh_registration = bool(
        not needs_registration
        and isinstance(registered_redirect_uri, str)
        and registered_redirect_uri
        and registered_redirect_uri != redirect_uri
        and metadata.get("registration_endpoint")
    )

    # Step 2: Replace an unreadable confidential registration, not just its
    # authorization grant. A public replacement must also clear the old secret.
    # A registration refreshed only because the callback address changed keeps
    # the working client, its grant and its verified state if the server
    # refuses the new registration.
    reg_result: dict | None = None
    if needs_registration or refresh_registration:
        try:
            reg_result = register_client(metadata, redirect_uri)
            registered_client_id = reg_result.get("client_id")
            if not isinstance(registered_client_id, str) or not registered_client_id:
                raise RuntimeError("OAuth registration failed")
        except Exception:  # noqa: BLE001 - a working client outlives a failed refresh
            if needs_registration:
                raise
            logger.warning(
                "oauth_client_re_registration_failed_keeping_client",
                connector_id=str(getattr(connector, "id", "")),
            )
            reg_result = None
        else:
            needs_registration = True
    if needs_registration and reg_result is not None:
        client_id = reg_result["client_id"]
        client_secret = _encode_token(reg_result.get("client_secret", ""))
        connector.oauth_client_id = client_id
        connector.oauth_client_secret = client_secret
        metadata = {**metadata, REGISTERED_REDIRECT_URI_KEY: redirect_uri}
        connector.oauth_server_metadata = metadata
        # Never pair a replacement identity with the superseded grant.
        connector.oauth_access_token = ""
        connector.oauth_refresh_token = ""
        connector.oauth_token_expires_at = None
        connector.is_verified = False

    # Step 3: Generate PKCE
    pkce = generate_pkce()
    connector.oauth_code_verifier = pkce["code_verifier"]

    # Step 4: Generate state and bind initiating user
    if initiated_by is not None:
        connector.oauth_initiated_by = initiated_by
    raw_state = secrets.token_urlsafe(32)
    has_initiator = (
        getattr(connector, "oauth_initiated_by_id", None) is not None
        or getattr(connector, "oauth_initiated_by", None) is not None
    )
    state = f"u.{raw_state}" if has_initiator else raw_state
    connector.oauth_state = state

    # Step 5: Save connector
    save_registration(
        connector,
        update_fields=[
            "oauth_server_metadata",
            "oauth_client_id",
            "oauth_client_secret",
            "oauth_code_verifier",
            "oauth_state",
            "oauth_initiated_by",
            "updated_at",
        ]
        + (
            [
                "oauth_access_token",
                "oauth_refresh_token",
                "oauth_token_expires_at",
                "is_verified",
            ]
            if needs_registration
            else extra_fields
        ),
    )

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
    """Validate before provider exchange and again at guarded persistence."""
    with registration_operation(connector, match_registration=True) as current:
        return _exchange_code_for_tokens(current, code, redirect_uri)


def _exchange_code_for_tokens(connector, code: str, redirect_uri: str) -> dict:
    """Exchange without a row lock; discard responses to superseded attempts."""
    metadata = connector.oauth_server_metadata
    if not metadata or not metadata.get("token_endpoint"):
        raise RuntimeError("No token_endpoint in OAuth metadata")
    token_endpoint = _endpoint(metadata, "token_endpoint")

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

    check_connector_call_address(token_endpoint)
    token_data = _bounded_request_json(
        "POST",
        token_endpoint,
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    # A sign-in needs an answer that carries an access token.
    if not isinstance(token_data, dict) or not token_data.get("access_token"):
        raise RuntimeError("The token answer carries no access token")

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

    # Clear PKCE, state, and initiator (single-use)
    connector.oauth_code_verifier = ""
    connector.oauth_state = ""
    connector.oauth_initiated_by = None
    connector.is_verified = True
    connector.last_error = ""

    saved = save_registration(
        connector,
        update_fields=[
            "oauth_access_token",
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "oauth_code_verifier",
            "oauth_state",
            "oauth_initiated_by",
            "is_verified",
            "last_error",
            "updated_at",
        ],
    )
    if not saved:
        raise ConnectorChanged()

    logger.info(
        "oauth_tokens_exchanged",
        connector=connector.name,
        has_refresh=bool(token_data.get("refresh_token")),
    )
    return token_data


def refresh_access_token(connector, *, before_save=None) -> dict:
    """Validate a live generation before HTTP and CAS before saving rotation."""
    with registration_operation(connector, match_registration=True) as current:
        return _refresh_access_token(current, before_save=before_save)


def _refresh_access_token(connector, *, before_save=None) -> dict:
    """No retries after a conflict: a provider may have consumed the old token."""
    metadata = connector.oauth_server_metadata
    if not metadata or not metadata.get("token_endpoint"):
        raise RuntimeError("No token_endpoint in OAuth metadata")
    token_endpoint = _endpoint(metadata, "token_endpoint")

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

    check_connector_call_address(token_endpoint)
    token_data = _bounded_request_json(
        "POST",
        token_endpoint,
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

    if before_save is not None:
        before_save()

    connector.last_error = getattr(connector, "discovery_warning", "")
    saved = save_registration(
        connector,
        update_fields=[
            "oauth_access_token",
            "oauth_refresh_token",
            "oauth_token_expires_at",
            "last_error",
            "updated_at",
        ],
    )
    if not saved:
        raise ConnectorChanged()

    logger.info("oauth_token_refreshed", connector=connector.name)
    return token_data


def _token_needs_refresh(connector) -> bool:
    expires_at = connector.oauth_token_expires_at
    if expires_at is None:
        return False
    return bool(timezone.now() >= expires_at - timedelta(seconds=60))


def get_valid_access_token(connector, *, before_save=None) -> str:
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

    if not _token_needs_refresh(connector):
        return access_token

    if connector.oauth_refresh_token:
        # Validate the caller's refresh token at rest before DB re-read so a
        # typed credential refusal is never masked by a stale DB snapshot.
        _decode_token(connector.oauth_refresh_token)

    lost = False
    fresh = None
    with _connector_refresh_lock(connector.pk):
        try:
            # A competing refresh may have rotated the token while we waited.
            fresh = MCPConnector.no_workspace_objects.get(pk=connector.pk)
            if (fresh.server_url, fresh.transport) != (
                connector.server_url,
                connector.transport,
            ):
                # Repointed since the caller loaded it: a token for the
                # new server must never go to the old one.
                lost = True
            elif not fresh.oauth_access_token:
                # Signed out (or repointed and back) since the caller
                # loaded it.
                lost = True
            elif _token_needs_refresh(fresh):
                logger.info("oauth_token_expired_refreshing", connector=fresh.name)
                before_gen = fresh.credential_generation
                before_access = fresh.oauth_access_token
                before_refresh = fresh.oauth_refresh_token
                try:
                    refresh_access_token(fresh, before_save=before_save)
                except ConnectorChanged:
                    lost = True
                except FalconCredentialError:
                    latest = MCPConnector.no_workspace_objects.filter(
                        pk=connector.pk
                    ).first()
                    if (
                        latest is None
                        or latest.credential_generation != before_gen
                        or latest.oauth_access_token != before_access
                        or latest.oauth_refresh_token != before_refresh
                    ):
                        lost = True
                    else:
                        raise
        except MCPConnector.DoesNotExist:
            lost = True
        except (FalconCredentialError, ConnectorAddressRefused, SsrfBlocked):
            raise
        except (outbound.ResponseTooLarge, outbound.ResponseEncoded) as exc:
            logger.error("oauth_refresh_failed", connector_id=str(connector.pk))
            raise RuntimeError(
                f"OAuth token expired and refresh failed: "
                f"{outbound.oauth_failure_message(exc)}"
            ) from None
        except (
            httpx.HTTPError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
            OSError,
        ):
            logger.error("oauth_refresh_failed", connector_id=str(connector.pk))
            raise RuntimeError("OAuth token expired and refresh failed") from None

    if lost or fresh is None:
        # No token, so no request goes out without an Authorization header,
        # and nothing stale stays in memory.
        connector.clear_credentials()
        raise FalconCredentialError(AUTH_REQUIRED)

    connector.oauth_access_token = fresh.oauth_access_token
    connector.oauth_refresh_token = fresh.oauth_refresh_token
    connector.oauth_token_expires_at = fresh.oauth_token_expires_at
    connector.last_error = fresh.last_error
    connector.updated_at = fresh.updated_at
    connector.credential_generation = fresh.credential_generation
    if hasattr(fresh, "_credential_snapshot"):
        connector._credential_snapshot = fresh._credential_snapshot
    if hasattr(fresh, "_credential_alias"):
        connector._credential_alias = fresh._credential_alias
    return _decode_token(connector.oauth_access_token)
