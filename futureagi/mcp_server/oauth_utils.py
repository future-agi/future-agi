"""OAuth token utilities using Fernet encryption."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ImproperlyConfigured

# Published/default SECRET_KEY literals that must never sign or verify MCP
# OAuth bearer or refresh tokens.
_PUBLISHED_DEFAULT_SECRET_KEYS = frozenset(
    {
        "local-dev-only-not-for-production-replace-me",
        "django-insecure-<default-SECRET_KEY-replace-in-production>",
    }
)
_MCP_OAUTH_KEY_DOMAIN = b"futureagi/mcp-oauth-token/v2"

# Private-use URI schemes (RFC 8252 section 7.1) that MCP clients register as
# OAuth redirect URIs. Any other non-http(s) scheme is refused. Compared in
# lower case.
ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES = frozenset(
    {
        "cursor",
        "vscode",
        "vscode-insiders",
        "claude",
        "windsurf",
    }
)

# Hosts for which a plain http redirect URI is accepted (RFC 8252 section 7.3,
# loopback interface redirection; any port). urlsplit() gives the IPv6 host
# without brackets.
LOOPBACK_REDIRECT_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _has_control_or_space(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _port_is_valid(parts) -> bool:
    # Reading .port raises ValueError for a malformed or out-of-range port.
    try:
        return bool(parts.port != 0)
    except ValueError:
        return False


def is_allowed_redirect_uri(uri) -> bool:
    """Whether ``uri`` may be used as an OAuth redirect URI.

    Allowed: https with a host; http with a loopback host; a private-use
    scheme from ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES. Refused: every other
    scheme, a missing scheme or host, user information, a fragment (RFC 6749
    section 3.1.2), backslashes, and whitespace or control characters.
    """
    if not isinstance(uri, str) or not uri:
        return False
    if _has_control_or_space(uri) or "\\" in uri or "#" in uri:
        return False
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if not scheme or "@" in parts.netloc or not _port_is_valid(parts):
        return False
    if scheme in ("https", "http"):
        host = parts.hostname
        if not host:
            return False
        return scheme == "https" or host in LOOPBACK_REDIRECT_HOSTS
    return scheme in ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES


def _get_fernet():
    """Get Fernet instance for MCP OAuth tokens.

    Prefers a dedicated ``MCP_OAUTH_TOKEN_SECRET`` when configured; otherwise
    derives a domain-separated key from ``SECRET_KEY`` (mixed with
    non-ephemeral ``INTEGRATION_ENCRYPTION_KEY`` when available). Refuses unset
    or known published default ``SECRET_KEY`` values unconditionally so offline
    token forging with published repository defaults can never succeed.
    """
    dedicated = (
        getattr(settings, "MCP_OAUTH_TOKEN_SECRET", None)
        or os.environ.get("MCP_OAUTH_TOKEN_SECRET", "")
        or ""
    )
    if isinstance(dedicated, bytes):
        dedicated_str = dedicated.decode("utf-8", errors="replace").strip()
        dedicated_bytes = dedicated.strip()
    else:
        dedicated_str = str(dedicated).strip()
        dedicated_bytes = dedicated_str.encode("utf-8")

    if dedicated_str:
        if dedicated_str in _PUBLISHED_DEFAULT_SECRET_KEYS:
            raise ImproperlyConfigured(
                "MCP_OAUTH_TOKEN_SECRET cannot be a published default secret."
            )
        derived = hmac.new(
            dedicated_bytes, _MCP_OAUTH_KEY_DOMAIN, hashlib.sha256
        ).digest()
        return Fernet(base64.urlsafe_b64encode(derived))

    secret_key = getattr(settings, "SECRET_KEY", "") or ""
    if isinstance(secret_key, bytes):
        secret_key_str = secret_key.decode("utf-8", errors="replace").strip()
        secret_key_bytes = secret_key
    else:
        secret_key_str = str(secret_key).strip()
        secret_key_bytes = secret_key_str.encode("utf-8")

    if not secret_key_str or secret_key_str in _PUBLISHED_DEFAULT_SECRET_KEYS:
        raise ImproperlyConfigured(
            "MCP OAuth refuses to sign or verify tokens with an unset or "
            "published default SECRET_KEY."
        )

    ikm = _MCP_OAUTH_KEY_DOMAIN
    integration_key = getattr(settings, "INTEGRATION_ENCRYPTION_KEY", "") or ""
    if integration_key and not getattr(
        settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", False
    ):
        ikm_bytes = (
            integration_key
            if isinstance(integration_key, bytes)
            else str(integration_key).encode("utf-8")
        )
        ikm = _MCP_OAUTH_KEY_DOMAIN + b"\x00" + ikm_bytes

    derived = hmac.new(secret_key_bytes, ikm, hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(derived))


def generate_authorization_code() -> str:
    """Generate a cryptographically secure authorization code."""
    return secrets.token_urlsafe(32)


def generate_oauth_token(
    user_id, org_id, workspace_id, client_id, scope, expires_in=3600
):
    """Generate encrypted OAuth access token. Returns (token_str, expires_at)."""
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    payload = {
        "type": "mcp_oauth",
        "user_id": str(user_id),
        "org_id": str(org_id),
        "workspace_id": str(workspace_id) if workspace_id else None,
        "client_id": client_id,
        "scope": scope,
        "expires_at": expires_at.isoformat(),
    }
    f = _get_fernet()
    encrypted = f.encrypt(json.dumps(payload, sort_keys=True).encode())
    return encrypted.decode(), expires_at


# Workers that accept "mcp_refresh" ignore the scope claim. A distinct wire
# type makes those workers reject a scoped grant during a rollout or rollback.
SCOPED_REFRESH_TOKEN_TYPE = "mcp_refresh_scoped"


def generate_refresh_token(user_id, org_id, client_id, scope):
    """Generate an encrypted refresh token bound to the original grant."""
    payload = {
        "type": SCOPED_REFRESH_TOKEN_TYPE,
        "user_id": str(user_id),
        "org_id": str(org_id),
        "client_id": client_id,
        "scope": scope,
        "issued_at": datetime.now(timezone.utc).isoformat(),
    }
    f = _get_fernet()
    encrypted = f.encrypt(json.dumps(payload, sort_keys=True).encode())
    return encrypted.decode()


def is_canonical_oauth_token(token: str) -> bool:
    """Require the exact URL-safe base64 text emitted by Fernet.

    This is a format check, not authentication. A single accepted spelling keeps
    bearer-text revocation digests authoritative, including existing tombstones.
    """
    if not isinstance(token, str) or not token:
        return False
    try:
        encoded = token.encode("ascii")
        decoded = base64.b64decode(encoded, altchars=b"-_", validate=True)
    except (UnicodeEncodeError, binascii.Error):
        return False
    return base64.urlsafe_b64encode(decoded) == encoded


def decrypt_oauth_token(token):
    """Decrypt and validate an OAuth token. Returns payload dict or None."""
    if not is_canonical_oauth_token(token):
        return None
    try:
        f = _get_fernet()
        decrypted = f.decrypt(token.encode())
        payload = json.loads(decrypted)

        if payload.get("type") not in ("mcp_oauth", SCOPED_REFRESH_TOKEN_TYPE):
            return None

        # Check expiry for access tokens
        if payload.get("type") == "mcp_oauth":
            expires_at = datetime.fromisoformat(payload["expires_at"])
            if datetime.now(timezone.utc) > expires_at:
                return None

        return payload
    except Exception:
        return None


_LEGACY_SHA256_HEX_LENGTH = 64  # bare unsalted SHA-256 hex digest (pre-salting format)


def hash_client_secret(secret):
    """Hash a client secret with Django's salted, work-factored password KDF.

    Client secrets are authentication credentials, not integrity digests, so
    they get the same treatment as passwords and recovery codes
    (accounts/services/recovery_service.py).
    """
    return make_password(secret)


def verify_client_secret(secret, stored_hash):
    """Verify a client secret against a stored hash (constant-time).

    Hashes stored before salting was introduced (bare unsalted SHA-256 hex)
    are still accepted so existing clients keep working; newly stored hashes
    always use the salted format.
    """
    if stored_hash and len(stored_hash) == _LEGACY_SHA256_HEX_LENGTH:
        return hmac.compare_digest(
            hashlib.sha256(secret.encode()).hexdigest(), stored_hash
        )
    return check_password(secret, stored_hash)
