"""OAuth token utilities using Fernet encryption."""

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlsplit

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password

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

# OAuth authorization response parameters (RFC 6749 sections 4.1.2 / 4.1.2.1).
# Registered redirect URIs must not carry these query names or consent
# redirects would append duplicate parameters that shadow the OAuth response.
RESERVED_REDIRECT_QUERY_PARAMS = frozenset(
    {"code", "state", "error", "error_description", "error_uri"}
)

# RFC 7636 PKCE validation patterns (S256 only).
PKCE_SUPPORTED_METHODS = frozenset({"S256"})
_PKCE_CODE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_PKCE_S256_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_]{43}$")


def validate_pkce_challenge(
    code_challenge: str | None,
    code_challenge_method: str | None,
) -> tuple[str | None, str | None]:
    """Validate optional PKCE ``code_challenge`` and ``code_challenge_method``.

    Returns ``(normalized_challenge, error_message)``. When neither parameter is
    supplied, returns ``(None, None)`` so legacy non-PKCE clients continue to
    work. Only ``S256`` is accepted when PKCE parameters are present.
    """
    challenge = code_challenge if isinstance(code_challenge, str) else ""
    method = code_challenge_method if isinstance(code_challenge_method, str) else ""

    if not challenge:
        if method:
            return (
                None,
                "code_challenge is required when code_challenge_method is provided",
            )
        return None, None

    if method not in PKCE_SUPPORTED_METHODS:
        return None, "Unsupported code_challenge_method, must be 'S256'"

    if not _PKCE_S256_CHALLENGE_RE.fullmatch(challenge):
        return None, "Invalid code_challenge"

    return challenge, None


def verify_pkce_code_verifier(
    code_verifier: str | None,
    expected_challenge: str | None,
) -> bool:
    """Verify a PKCE S256 ``code_verifier`` against ``expected_challenge``.

    When ``expected_challenge`` is absent, any supplied ``code_verifier`` is
    rejected so a client cannot assume PKCE was enforced on a non-PKCE code.
    """
    verifier = code_verifier if isinstance(code_verifier, str) else ""
    if not expected_challenge:
        return not verifier

    if not verifier or not _PKCE_CODE_VERIFIER_RE.fullmatch(verifier):
        return False

    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, expected_challenge)


def _has_control_or_space(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _has_reserved_query_param(query: str) -> bool:
    if not query:
        return False
    return any(
        name.lower() in RESERVED_REDIRECT_QUERY_PARAMS
        for name, _ in parse_qsl(query, keep_blank_values=True)
    )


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
    section 3.1.2), reserved OAuth response query parameters, backslashes,
    and whitespace or control characters.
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
    if (
        not scheme
        or "@" in parts.netloc
        or not _port_is_valid(parts)
        or _has_reserved_query_param(parts.query)
    ):
        return False
    if scheme in ("https", "http"):
        host = parts.hostname
        if not host:
            return False
        return scheme == "https" or host in LOOPBACK_REDIRECT_HOSTS
    return scheme in ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES


def _get_fernet():
    """Get Fernet instance using Django SECRET_KEY (same approach as accounts/authentication.py)."""
    secret_key = settings.SECRET_KEY
    if isinstance(secret_key, bytes):
        secret_key_bytes = secret_key
    else:
        secret_key_bytes = secret_key.encode()
    key = base64.urlsafe_b64encode(hashlib.sha256(secret_key_bytes).digest())
    return Fernet(key)


def generate_authorization_code() -> str:
    """Generate a cryptographically secure authorization code."""
    return secrets.token_urlsafe(32)


# Written into every token of a new sign-in. A sign-in without it was approved
# when "observability" still included the online evaluation writes, so it holds
# both groups. A refresh passes on the version of its sign-in, and the names of
# its groups as they were approved.
SCOPE_VERSION = 2

# The writes that "observability" held before the split. What the new group got
# since then needs a new sign-in.
PRE_SPLIT_EVAL_WRITES = frozenset(
    {
        "create_eval_config",
        "create_eval_task",
        "pause_eval_task",
        "resume_eval_task",
        "update_eval_task",
    }
)


def widen_pre_split_scopes(scopes) -> list[str]:
    """The groups a sign-in without a scope version holds: those it names, and
    ``observability_eval_writes`` with ``observability``."""
    widened = list(scopes)
    if "observability" in widened and "observability_eval_writes" not in widened:
        widened.append("observability_eval_writes")
    return widened


def generate_oauth_token(
    user_id,
    org_id,
    workspace_id,
    client_id,
    scope,
    expires_in=3600,
    *,
    session_hash: str | None = None,
    grant_id: str | None = None,
    refresh_family_id: str | None = None,
    connection_id=None,
    connection_generation=None,
    api_key_id=None,
    cache_backed=False,
    db_backed=False,
    scope_version: int | None = SCOPE_VERSION,
):
    """Generate encrypted OAuth access token. Returns (token_str, expires_at).

    ``refresh_family_id`` names the DB-backed refresh-token family issued with
    this token so revoking that family also ends this token. ``scope_version``
    is None only when refreshing a sign-in that has none.
    """
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=expires_in)
    payload = {
        "type": "mcp_oauth",
        "user_id": str(user_id),
        "org_id": str(org_id),
        "workspace_id": str(workspace_id) if workspace_id else None,
        "client_id": client_id,
        "scope": scope,
        "issued_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    if session_hash:
        payload["session_hash"] = session_hash
    if grant_id:
        payload["grant_id"] = grant_id
    if refresh_family_id is not None:
        payload["refresh_family_id"] = str(refresh_family_id)
    if connection_id is not None:
        payload["connection_id"] = str(connection_id)
    if connection_generation is not None:
        payload["connection_generation"] = str(connection_generation)
    if api_key_id is not None:
        payload["api_key_id"] = str(api_key_id)
    if cache_backed:
        payload["cache_backed"] = True
    if db_backed:
        payload["db_backed"] = True
    if scope_version is not None:
        payload["scope_version"] = scope_version
    f = _get_fernet()
    encrypted = f.encrypt(json.dumps(payload, sort_keys=True).encode())
    return encrypted.decode(), expires_at


# Workers that accept "mcp_refresh" ignore the scope claim. A distinct wire
# type makes those workers reject a scoped grant during a rollout or rollback.
SCOPED_REFRESH_TOKEN_TYPE = "mcp_refresh_scoped"
REFRESH_TOKEN_EXPIRY_SECONDS = 30 * 24 * 3600


def refresh_token_ttl_seconds() -> int:
    """Configured lifetime for MCP OAuth refresh tokens, in seconds."""
    value = getattr(
        settings,
        "MCP_OAUTH_REFRESH_TOKEN_TTL_SECONDS",
        REFRESH_TOKEN_EXPIRY_SECONDS,
    )
    return max(int(value), 1)


def refresh_token_expiry(now: datetime | None = None) -> datetime:
    """Expiry timestamp for a refresh token minted at ``now``."""
    return (now or datetime.now(UTC)) + timedelta(seconds=refresh_token_ttl_seconds())


def hash_refresh_token(token: str) -> str:
    """SHA-256 hex digest of a refresh token for server-side lookup."""
    return hashlib.sha256(token.encode()).hexdigest()


def generate_refresh_token(
    user_id,
    org_id,
    client_id,
    scope,
    *,
    session_hash: str | None = None,
    grant_id: str | None = None,
    connection_id=None,
    connection_generation=None,
    api_key_id=None,
    expires_in: int | None = None,
    expires_at: datetime | None = None,
    scope_version: int | None = SCOPE_VERSION,
):
    """Generate an encrypted refresh token bound to the original grant.

    ``scope_version`` is None only when refreshing a sign-in that has none.
    """
    now = datetime.now(UTC)
    if expires_at is not None:
        expiry = expires_at
    else:
        ttl = refresh_token_ttl_seconds() if expires_in is None else expires_in
        expiry = now + timedelta(seconds=ttl)
    payload = {
        "type": SCOPED_REFRESH_TOKEN_TYPE,
        "user_id": str(user_id),
        "org_id": str(org_id),
        "client_id": client_id,
        "scope": scope,
        "issued_at": now.isoformat(),
        "expires_at": expiry.isoformat(),
    }
    if session_hash:
        payload["session_hash"] = session_hash
    if grant_id:
        payload["grant_id"] = grant_id
    if connection_id is not None:
        payload["connection_id"] = str(connection_id)
    if connection_generation is not None:
        payload["connection_generation"] = str(connection_generation)
    if api_key_id is not None:
        payload["api_key_id"] = str(api_key_id)
    if scope_version is not None:
        payload["scope_version"] = scope_version
    f = _get_fernet()
    encrypted = f.encrypt(json.dumps(payload, sort_keys=True).encode())
    return encrypted.decode()


def session_hash_matches(user, token_session_hash: object) -> bool:
    """Whether a token's bound session auth hash still matches ``user``.

    A password change or reset rotates ``user.get_session_auth_hash()``, so any
    grant carrying a pre-reset hash stops matching.
    """
    if not isinstance(token_session_hash, str) or not token_session_hash:
        return False
    current = user.get_session_auth_hash()
    return bool(current) and hmac.compare_digest(current, token_session_hash)


def is_canonical_oauth_token(token: object) -> bool:
    """Whether ``token`` is canonical ASCII URL-safe base64.

    Fernet uses ``base64.urlsafe_b64decode``, whose underlying decoder ignores
    non-base64 bytes (for example spaces or Unicode). Reject non-canonical
    spellings up front so cache keys and revocation digests cannot diverge.
    """
    if not isinstance(token, str) or not token:
        return False
    try:
        encoded = token.encode("ascii")
        decoded = base64.b64decode(encoded, altchars=b"-_", validate=True)
    except (UnicodeEncodeError, binascii.Error):
        return False
    return base64.urlsafe_b64encode(decoded) == encoded


def decrypt_oauth_token(token, *, allow_expired: bool = False):
    """Decrypt and validate an OAuth token. Returns payload dict or None.

    ``allow_expired`` also returns the payload of an expired token. It is for
    reading what a token names (its grant, its expiry), never for signing in.
    """
    if not is_canonical_oauth_token(token):
        return None
    try:
        f = _get_fernet()
        decrypted = f.decrypt(token.encode())
        payload = json.loads(decrypted)

        if payload.get("type") not in ("mcp_oauth", SCOPED_REFRESH_TOKEN_TYPE):
            return None
        if allow_expired:
            return payload

        # Check expiry for access tokens and refresh tokens carrying expires_at
        if payload.get("type") == "mcp_oauth":
            expires_at = datetime.fromisoformat(payload["expires_at"])
            if datetime.now(UTC) > expires_at:
                return None
        elif (
            payload.get("type") == SCOPED_REFRESH_TOKEN_TYPE
            and payload.get("expires_at") is not None
        ):
            expires_at = datetime.fromisoformat(payload["expires_at"])
            if datetime.now(UTC) > expires_at:
                return None

        return payload
    except Exception:
        return None


_LEGACY_SHA256_HEX_RE = re.compile(
    r"[0-9a-f]{64}"
)  # bare unsalted SHA-256 hex digest (pre-salting format)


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

    Returns False, never raises, for a non-string secret, a secret that
    cannot be encoded as UTF-8, or a stored hash that names a known hasher
    but has a malformed body.
    """
    if not isinstance(secret, str):
        return False
    try:
        if isinstance(stored_hash, str) and _LEGACY_SHA256_HEX_RE.fullmatch(
            stored_hash
        ):
            return hmac.compare_digest(
                hashlib.sha256(secret.encode()).hexdigest(), stored_hash
            )
        return check_password(secret, stored_hash)
    except (ValueError, TypeError, IndexError, OverflowError):
        # UnicodeEncodeError (a lone surrogate) is a ValueError.
        return False
