"""SSRF-safe OAuth 2.0 / MCP authorization server discovery helpers.

All outbound HTTP requests go through mcp_safe_fetch.fetch with
allow_redirects=False and finite timeouts so discovery can never reach
loopback, link-local, RFC1918, or metadata targets or follow open redirects.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings

from agentcc.services import mcp_safe_fetch
from agentcc.services.mcp_credentials import origin_of

METADATA_LIMIT = 256 * 1024
DISCOVERY_TIMEOUT_SECONDS = 8.0
CALLBACK_PATH = "/agentcc/mcp/connect/callback/"
CONFIDENTIAL_AUTH_METHODS = ("client_secret_basic", "client_secret_post")
_CANONICAL_PORT = re.compile(r"^[1-9][0-9]{0,4}$")
_HEX_LABEL = re.compile(r"^0x[0-9a-f]+$")


class ConnectRefused(Exception):
    """A sign-in's discovery, set-up or start was refused. ``code`` is for the
    client; the message names what failed, never a value that could be secret."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Discovery:
    """Validated OAuth 2.0 protected-resource and authorization-server metadata."""

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str = ""
    revocation_endpoint: str = ""
    cimd_supported: bool = False
    iss_required: bool = False
    resource: str = ""
    scopes: tuple[str, ...] = ()
    auth_methods: tuple[str, ...] | None = None
    authorize_params: tuple[tuple[str, str], ...] = ()
    pkce: bool = True


def callback_url() -> str:
    """Return the canonical redirect URI shared by upstream MCP OAuth flows."""
    for attr in ("AGENTCC_MCP_CONNECT_CALLBACK_URL", "AGENTCC_MCP_OAUTH_CALLBACK_URL"):
        raw = getattr(settings, attr, None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    for attr in ("BASE_URL", "BACKEND_URL", "SITE_URL"):
        raw = getattr(settings, attr, None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip().rstrip("/") + CALLBACK_PATH
    return f"https://api.futureagi.com{CALLBACK_PATH}"


def registration_host(url: object) -> str | None:
    """Return the lowercase host (and explicit port) of a registration endpoint."""
    if not isinstance(url, str) or not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if parts.port is not None:
        return f"{host}:{parts.port}"
    return host


def confidential_auth_method(auth_methods: tuple[str, ...] | None) -> str | None:
    """Return the preferred confidential client auth method supported by the AS."""
    if auth_methods is None:
        return "client_secret_basic"
    for method in CONFIDENTIAL_AUTH_METHODS:
        if method in auth_methods:
            return method
    return None


def discover(server_url: str) -> Discovery:
    """Discover OAuth metadata, falling back to AS discovery when PRM is absent."""
    resource: str = server_url
    resource_scopes: tuple[str, ...] = ()
    servers: list[object] = []
    try:
        prm, from_root = _protected_resource(server_url)
    except ConnectRefused as exc:
        if str(exc) != "the server publishes no protected-resource metadata":
            raise
        parts = urlsplit(server_url)
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        meta = _authorization_server(origin)
        servers = [meta.get("issuer") or origin]
        from_root = False
    else:
        resource_value = prm.get("resource")
        if not isinstance(resource_value, str) or not _resource_covers(
            resource_value, server_url, from_root
        ):
            raise _discovery("the server's resource metadata names another resource")
        resource = resource_value
        scopes = prm.get("scopes_supported")
        resource_scopes = (
            tuple(s for s in scopes if isinstance(s, str))
            if isinstance(scopes, list)
            else ()
        )
        raw_servers = prm.get("authorization_servers")
        if (
            not isinstance(raw_servers, list)
            or not raw_servers
            or not isinstance(raw_servers[0], str)
        ):
            raise _discovery(
                "the server's resource metadata names no authorization server"
            )
        servers = raw_servers
        issuer = raw_servers[0]
        meta = _authorization_server(issuer)
    issuer = str(servers[0])
    issuer_val = meta.get("issuer")
    if not isinstance(issuer_val, str) or issuer_val.rstrip("/") != issuer.rstrip("/"):
        raise _discovery("the authorization server's metadata names another issuer")
    methods = meta.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise _discovery("the authorization server does not support PKCE S256")
    authorize = endpoint_of(meta, "authorization_endpoint", issuer, required=True)
    token = endpoint_of(meta, "token_endpoint", issuer, required=True)
    auth_methods = meta.get("token_endpoint_auth_methods_supported")
    return Discovery(
        issuer=issuer_val,
        authorization_endpoint=authorize,
        token_endpoint=token,
        registration_endpoint=endpoint_of(meta, "registration_endpoint", issuer),
        revocation_endpoint=endpoint_of(meta, "revocation_endpoint", issuer),
        cimd_supported=meta.get("client_id_metadata_document_supported") is True,
        iss_required=meta.get("authorization_response_iss_parameter_supported") is True,
        resource=resource,
        scopes=resource_scopes,
        auth_methods=tuple(m for m in auth_methods if isinstance(m, str))
        if isinstance(auth_methods, list)
        else None,
    )


def authorization_server_metadata(issuer: str) -> dict[str, object]:
    """Fetch and validate authorization server metadata for issuer."""
    meta = _authorization_server(issuer)
    issuer_val = meta.get("issuer")
    if not isinstance(issuer_val, str) or issuer_val.rstrip("/") != issuer.rstrip("/"):
        raise _discovery("the authorization server's metadata names another issuer")
    return meta


def is_canonical_endpoint_url(
    value: object,
    *,
    allow_http: bool = False,
    allow_query: bool = True,
) -> bool:
    """Whether ``value`` is a canonical http(s) URL with an ASCII DNS or IP
    authority, no backslash or fragment, no userinfo, and no whitespace or
    control characters."""
    if not isinstance(value, str) or not value:
        return False
    if (
        "\\" in value
        or "#" in value
        or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme != "https" and not (scheme == "http" and allow_http):
        return False
    prefix = f"{scheme}://"
    if value[: len(prefix)].lower() != prefix:
        return False
    after = value[len(prefix) :]
    if not after or after[0] in ("/", "\\", "?", "#"):
        return False
    if not allow_query and parts.query:
        return False
    netloc = parts.netloc
    if not netloc or not netloc.isascii() or "%" in netloc or "@" in netloc:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if netloc.startswith("["):
        if "]" not in netloc:
            return False
        raw_host, _, rest = netloc[1:].partition("]")
        if rest and (not rest.startswith(":") or not _CANONICAL_PORT.match(rest[1:])):
            return False
        try:
            ipaddress.IPv6Address(raw_host)
        except ValueError:
            return False
        return True
    raw_host, sep, raw_port = netloc.partition(":")
    if sep and not _CANONICAL_PORT.match(raw_port):
        return False
    if not raw_host:
        return False
    try:
        ipaddress.IPv4Address(raw_host)
        return True
    except ValueError:
        pass
    stripped = raw_host.lower().removesuffix(".")
    if not stripped or not mcp_safe_fetch._HOST_NAME.match(stripped):
        return False
    last_label = stripped.rsplit(".", 1)[-1]
    return not (last_label.isdigit() or _HEX_LABEL.match(last_label))


def endpoint_of(
    meta: Mapping[str, object], name: str, issuer: str, *, required: bool = False
) -> str:
    """Extract and validate an OAuth metadata endpoint URL."""
    value = meta.get(name)
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise _discovery(f"the authorization server's {name} is missing")
    allow_http = issuer.startswith("http://")
    try:
        scheme = urlsplit(value).scheme.lower()
    except ValueError:
        raise _discovery(
            f"the authorization server's {name} is not a valid URL"
        ) from None
    if scheme != "https" and not (scheme == "http" and allow_http):
        raise _discovery(f"the authorization server's {name} is not https")
    if not is_canonical_endpoint_url(value, allow_http=allow_http):
        raise _discovery(f"the authorization server's {name} is not a valid URL")
    return value


def _discovery(message: str) -> ConnectRefused:
    return ConnectRefused("discovery_failed", message, 502)


def _protected_resource(server_url: str) -> tuple[dict[str, object], bool]:
    parts = urlsplit(server_url)
    if parts.scheme not in ("https", "http") or not parts.netloc:
        raise _discovery("the server URL is not a valid HTTP(S) URL")
    root = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    path = parts.path.rstrip("/")
    candidates: list[tuple[str, bool]] = []
    if path:
        candidates.append(
            (root + "/.well-known/oauth-protected-resource" + path, False)
        )
    candidates.append((root + "/.well-known/oauth-protected-resource", True))
    for url, from_root in candidates:
        body = _metadata(url)
        if body is not None:
            return body, from_root
    raise _discovery("the server publishes no protected-resource metadata")


def _authorization_server(issuer: str) -> dict[str, object]:
    if not is_canonical_endpoint_url(issuer, allow_http=True, allow_query=False):
        raise _discovery("the authorization server's issuer is not a URL")
    parts = urlsplit(issuer)
    root = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    path = parts.path.rstrip("/")
    for url in (
        root + "/.well-known/oauth-authorization-server" + path,
        root + "/.well-known/openid-configuration" + path,
        root + path + "/.well-known/openid-configuration",
    ):
        body = _metadata(url)
        if body is not None:
            return body
    raise _discovery("the authorization server publishes no metadata")


def _metadata(url: str) -> dict[str, object] | None:
    try:
        response = mcp_safe_fetch.fetch(
            url,
            max_bytes=METADATA_LIMIT,
            timeout=DISCOVERY_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
    except mcp_safe_fetch.EgressRefused as refused:
        if refused.reason in ("forbidden", "not_allowed", "https_required"):
            raise ConnectRefused("discovery_refused", str(refused), 502) from None
        return None
    if response.status != 200:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _resource_covers(resource: str, server_url: str, from_root: bool = False) -> bool:
    del from_root
    if origin_of(resource) != origin_of(server_url):
        return False
    resource_path = urlsplit(resource).path.rstrip("/")
    server_path = urlsplit(server_url).path.rstrip("/")
    if resource_path == server_path:
        return True
    return not resource_path or server_path.startswith(resource_path + "/")
