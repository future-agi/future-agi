"""Declared pilot connector OAuth helpers for catalog connectors.

Handles runtime URL validation, URL variable rendering, endpoint reachability
checks, and client registration summaries without depending on unmerged
per-user OAuth session modules.
"""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import structlog
from django.conf import settings

from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_oauth_clients as clients
from agentcc.services import mcp_safe_fetch

logger = structlog.get_logger(__name__)

RUNTIME_URL_ENV = "AGENTCC_CONNECTORS_RUNTIME_URL"
REST_RUNTIME_URL_ENV = "AGENTCC_REST_CONNECTORS_RUNTIME_URL"
_TEMPLATE_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
_URL_VAR_VALUE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_FORBIDDEN_AUTHORIZE_PARAMS = frozenset(
    {
        "client_id",
        "redirect_uri",
        "response_type",
        "scope",
        "state",
        "code_challenge",
        "code_challenge_method",
    }
)


@dataclass(frozen=True)
class Pilot:
    """Resolved OAuth sign-in specification for a declared catalog connector."""

    app_id: str
    client_group: str
    issuer: str
    authorize_url: str
    token_url: str
    revocation_url: str
    scopes: tuple[str, ...]
    authorize_params: tuple[tuple[str, str], ...]


def runtime_url() -> str | None:
    """Return the configured connectors runtime base URL if valid, else None."""
    raw = getattr(settings, RUNTIME_URL_ENV, None) or os.environ.get(
        RUNTIME_URL_ENV, ""
    )
    return _normalize_base_url(raw)


def rest_runtime_url() -> str | None:
    """Return the configured REST connectors runtime base URL if valid, else None."""
    raw = (
        getattr(settings, REST_RUNTIME_URL_ENV, None)
        or os.environ.get(REST_RUNTIME_URL_ENV, "")
        or runtime_url()
        or ""
    )
    return _normalize_base_url(raw)


def _normalize_base_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    if parts.scheme not in ("https", "http") or not parts.netloc:
        return None
    if parts.scheme == "http" and not _is_allowed_http_host(parts.hostname or ""):
        return None
    return cleaned


def _is_allowed_http_host(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host in ("localhost",)
    return ip.is_loopback


def extract_variables(
    entry: Mapping[str, object], declared: Mapping[str, object]
) -> dict[str, str] | None:
    """Validate URL variables carried by a server entry against declared."""
    raw_values = entry.get("url_variables")
    supplied = raw_values if isinstance(raw_values, Mapping) else {}
    if not declared:
        return {}
    result: dict[str, str] = {}
    for name, spec in declared.items():
        default = spec.get("default") if isinstance(spec, Mapping) else None
        pattern = spec.get("pattern") if isinstance(spec, Mapping) else None
        value = supplied.get(name, default)
        if not isinstance(value, str) or not _URL_VAR_VALUE.fullmatch(value):
            return None
        if isinstance(pattern, str) and pattern:
            try:
                if re.fullmatch(pattern, value) is None:
                    return None
            except re.error:
                return None
        result[name] = value
    return result


def render_endpoint(template: object, values: Mapping[str, str]) -> str | None:
    """Substitute validated URL variables into an OAuth endpoint template."""
    if not isinstance(template, str) or not template:
        return None
    scheme, sep, rest = template.partition("://")
    if not sep or scheme not in ("https", "http"):
        return None
    cut = min(
        (idx for idx in (rest.find("/"), rest.find("?")) if idx >= 0),
        default=len(rest),
    )
    host_part = rest[:cut]
    tail_part = rest[cut:]
    needed = set(_TEMPLATE_VAR_RE.findall(template))
    if not needed.issubset(values.keys()):
        return None
    rendered_host = _TEMPLATE_VAR_RE.sub(lambda m: values[m.group(1)], host_part)
    rendered_tail = _TEMPLATE_VAR_RE.sub(
        lambda m: quote(values[m.group(1)], safe=""), tail_part
    )
    return f"{scheme}://{rendered_host}{rendered_tail}"


def is_reachable_endpoint(url: object) -> bool:
    """Return True when url is a valid HTTPS (or allow-listed) non-private endpoint."""
    if not isinstance(url, str) or not url:
        return False
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    allow = mcp_safe_fetch.private_allow()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if parts.scheme == "http":
            return any(entry.host == host for entry in allow)
        return True
    if mcp_safe_fetch.classify(ip) != "public":
        return any(
            entry.matches(
                host, ip, parts.port or (443 if parts.scheme == "https" else 80)
            )
            for entry in allow
        )
    return parts.scheme == "https"


def authorize_params(
    declared: Mapping[str, object],
) -> tuple[tuple[str, str], ...] | None:
    """Validate extra static OAuth authorize query parameters from a manifest."""
    params: list[tuple[str, str]] = []
    for key, value in sorted(declared.items()):
        if not isinstance(key, str) or not key or key in _FORBIDDEN_AUTHORIZE_PARAMS:
            return None
        if not isinstance(value, str):
            return None
        params.append((key, value))
    return tuple(params)


def pilot(
    entry: Mapping[str, object], *, provider: Mapping[str, object] | None = None
) -> Pilot | None:
    """Extract a Pilot OAuth spec from entry / provider, or None."""
    record = provider if provider is not None else catalog.provider_record(entry)
    if not isinstance(record, Mapping):
        return None
    app_id = record.get("app")
    if not isinstance(app_id, str) or clients.is_excluded_oauth_name(app_id):
        return None
    auth = record.get("auth")
    if not isinstance(auth, Mapping) or auth.get("kind") != "oauth2":
        return None
    oauth2 = auth.get("oauth2")
    if not isinstance(oauth2, Mapping):
        return None
    raw_vars = oauth2.get("urlVariables")
    values = extract_variables(entry, raw_vars if isinstance(raw_vars, Mapping) else {})
    if values is None:
        return None
    authorize = render_endpoint(oauth2.get("authorizeUrl"), values)
    token = render_endpoint(oauth2.get("tokenUrl"), values)
    revocation = oauth2.get("revocation")
    revoke = ""
    if isinstance(revocation, Mapping):
        rendered_revoke = render_endpoint(revocation.get("url"), values)
        if rendered_revoke is None:
            return None
        revoke = rendered_revoke
    if not (is_reachable_endpoint(authorize) and is_reachable_endpoint(token)):
        return None
    if revoke and not is_reachable_endpoint(revoke):
        return None
    raw_params = oauth2.get("extraAuthorizeParams")
    params = authorize_params(raw_params if isinstance(raw_params, Mapping) else {})
    raw_scopes = oauth2.get("scopes")
    scopes_list = raw_scopes if isinstance(raw_scopes, list) else []
    if params is None or not all(isinstance(s, str) and s for s in scopes_list):
        return None
    assert authorize is not None and token is not None
    parts = urlsplit(authorize)
    group = oauth2.get("clientGroup")
    client_group = group if isinstance(group, str) and group else app_id
    if clients.is_excluded_oauth_name(client_group):
        return None
    return Pilot(
        app_id=app_id,
        client_group=client_group,
        issuer=f"{parts.scheme}://{parts.netloc}",
        authorize_url=authorize,
        token_url=token,
        revocation_url=revoke,
        scopes=tuple(str(s) for s in scopes_list),
        authorize_params=params,
    )


def required_message(app_id: str, group: str) -> str:
    """Return an admin-facing message explaining org OAuth client registration."""
    try:
        app = catalog.load_bundle().apps.get(app_id)
    except catalog.ConnectorCatalogError:
        app = None
    name = (
        str(app.get("name")) if isinstance(app, Mapping) and app.get("name") else app_id
    )
    return (
        f"{name} requires an OAuth client for group '{group}'. "
        "Register your organization's OAuth client under Connectors -> OAuth Clients."
    )
