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

import structlog  # noqa: E402
from django.conf import settings

from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services import connector_oauth_clients as clients  # noqa: E402
from agentcc.services import mcp_safe_fetch

logger = structlog.get_logger(__name__)

RUNTIME_URL_ENV = "AGENTCC_CONNECTORS_RUNTIME_URL"
REST_RUNTIME_URL_ENV = "AGENTCC_REST_CONNECTORS_RUNTIME_URL"
ALLOW_INSECURE_RUNTIME_URL_ENV = "AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL"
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
    pkce: bool = True


def _allow_insecure_runtime_url() -> bool:
    """Return True only when internal-dev plain-HTTP runtime URLs are explicitly enabled."""
    val = getattr(settings, ALLOW_INSECURE_RUNTIME_URL_ENV, None)
    if val is None:
        val = os.environ.get(ALLOW_INSECURE_RUNTIME_URL_ENV, "")
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"1", "true", "yes"}


def runtime_url() -> str | None:
    """Return the configured connectors runtime base URL if valid, else None.

    Stays HTTPS-strict (plus loopback) by default. Plain ``http://`` operator
    addresses (such as internal Docker Compose ``http://agentcc-connectors:8090``)
    are accepted only when ``AGENTCC_CONNECTORS_ALLOW_INSECURE_RUNTIME_URL`` is
    explicitly truthy.
    """
    raw = getattr(settings, RUNTIME_URL_ENV, None) or os.environ.get(
        RUNTIME_URL_ENV, ""
    )
    base = raw.strip().rstrip("/") if isinstance(raw, str) else ""
    if base.startswith("http://") and _allow_insecure_runtime_url():
        address = base.removeprefix("http://")
        return base if mcp_safe_fetch.is_operator_address(address) else None
    return _normalize_base_url(raw)


def rest_runtime_url() -> str | None:
    """Return the configured REST connectors runtime base URL if valid, else None.

    Plain http is the operator's own runtime inside the deployment, so its
    ``host:port`` meets the gateway's rule for that address, or its host is
    loopback. ``runtime_url``, where people sign in, stays strict."""
    raw = next(
        (
            value
            for name in (REST_RUNTIME_URL_ENV, RUNTIME_URL_ENV)
            if (value := getattr(settings, name, None) or os.environ.get(name, ""))
        ),
        "",
    )
    base = raw.strip().rstrip("/") if isinstance(raw, str) else ""
    address = base.removeprefix("http://")
    if address != base and mcp_safe_fetch.is_operator_address(address):
        return base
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


def oauth_authorize_params(
    app_id: str,
    params: tuple[tuple[str, str], ...],
    scopes: tuple[str, ...] | list[str],
) -> tuple[tuple[str, str], ...]:
    """Apply vendor-specific scope encoding to a validated authorize query."""
    if app_id in {"zoho-crm", "zoho-desk"} and len(scopes) > 1:
        return (*params, ("scope", ",".join(scopes)))
    return params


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
    params = oauth_authorize_params(app_id, params, scopes_list)
    assert authorize is not None and token is not None
    parts = urlsplit(authorize)
    group = oauth2.get("clientGroup")
    client_group = group if isinstance(group, str) and group else app_id
    if clients.is_excluded_oauth_name(client_group):
        return None
    pkce = oauth2.get("pkce", True)
    if type(pkce) is not bool:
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
        pkce=pkce,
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


import structlog  # noqa: E402

from agentcc.serializers.org_config import has_catalog_ref_key  # noqa: E402
from agentcc.services import connector_catalog  # noqa: E402
from agentcc.services import mcp_connect_clients as connect_clients  # noqa: E402
from agentcc.services import microsoft_connect_gate as microsoft  # noqa: E402

logger = structlog.get_logger(__name__)

PILOT_GROUPS = {
    "gmail": "google",
    "google_drive": "google",
    "google-drive": "google",
    "google_calendar": "google",
    "google-calendar": "google",
    "google_docs": "google",
    "google-docs": "google",
    "google_sheets": "google",
    "google-sheets": "google",
    "google_slides": "google",
    "google-slides": "google",
    "google_meet": "google",
    "google-meet": "google",
    "google_bigquery": "google",
    "google-bigquery": "google",
    "google_analytics": "google",
    "google-analytics": "google",
    "google_tasks": "google",
    "google-tasks": "google",
    "google-admin": "google",
    "google-chat": "google",
    "google-contacts": "google",
    "google-forms": "google",
    "gcp-gcs": "google",
    "gcp-pubsub": "google",
    "youtube": "google",
    "microsoft_teams": "microsoft",
    "microsoft-teams": "microsoft",
    "microsoft_outlook": "microsoft",
    "microsoft-outlook": "microsoft",
    "microsoft_onedrive": "microsoft",
    "microsoft-onedrive": "microsoft",
    "microsoft_sharepoint": "microsoft",
    "microsoft-sharepoint": "microsoft",
    "microsoft_excel": "microsoft",
    "microsoft-excel": "microsoft",
    "microsoft_entra": "microsoft",
    "microsoft-entra": "microsoft",
    "microsoft_entra_id": "microsoft",
    "microsoft-entra-id": "microsoft",
    "microsoft-onenote": "microsoft",
    "microsoft-planner": "microsoft",
    "microsoft-todo": "microsoft",
    "azure-devops": "microsoft",
}
VENDOR_NAMES = {"google": "Google", "microsoft": "Microsoft"}
PROVIDER_ID = "futureagi-rest"
# FutureAGI's own providers outside the Google and Microsoft groups that sign
# each person in with the OAuth their record declares: app id to provider id.
# The gateway pins the same pairs (declaredOAuthPilots in
# internal/mcp/vendors/served_set.go) and refuses any other.
DECLARED_PILOTS = {
    "discord": "oauth",
    "linkedin": "futureagi-rest",
    "outreach": "futureagi-rest",
    "quickbooks": "futureagi-rest",
    "reddit": "futureagi-rest",
    "salesloft": "futureagi-rest",
    "spotify": "futureagi-rest",
    "zoho-crm": "futureagi-rest",
    "zoho-desk": "futureagi-rest",
}
PER_USER = "per_user"
ORG_CLIENT_REQUIRED = clients.OrgClientRequired.code
GATEWAY_CLIENT_SOURCE = "org"
_CLIENT_SOURCES = frozenset({"org", "platform"})
_GATEWAY_OPERATIONS = frozenset({"connect", "list_tools", "invoke"})
COMING_SOON = microsoft.CODE
COMING_SOON_MESSAGE = "Connections to this app are not available in this release."
SIGN_IN_NOT_SERVED = "sign_in_not_served"
REGISTERED = "registered"
PLATFORM_CLIENT = "platform"
UNREADABLE = "unreadable"
MISSING = "missing"


def pilot_provider(entry) -> bool:
    """Whether a server was added from FutureAGI's own provider of a pilot app,
    whatever the runtime's state."""
    if not isinstance(entry, Mapping):
        return False
    record = connector_catalog.provider_record(entry)
    if not isinstance(record, Mapping):
        return False
    app, provider = record.get("app"), record.get("id")
    if provider == PROVIDER_ID and isinstance(app, str) and app in PILOT_GROUPS:
        return True
    return (
        isinstance(app, str)
        and provider is not None
        and DECLARED_PILOTS.get(app) == provider
    )


# The pilot apps that may be served with FutureAGI's platform client.
PLATFORM_CLIENT_APPS = frozenset(
    app for app, group in PILOT_GROUPS.items() if group in ("google", "microsoft")
) | frozenset(DECLARED_PILOTS)


def _client_sources(record):
    """Only explicitly declared, recognized sources; malformed means none."""
    if not isinstance(record, Mapping):
        return ()
    auth = record.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    sources = oauth2.get("clientSources") if isinstance(oauth2, Mapping) else None
    if not isinstance(sources, list) or not all(
        isinstance(s, str) and s in _CLIENT_SOURCES for s in sources
    ):
        return ()
    return sources


def admits_platform(entry) -> bool:
    """Whether a pilot server's provider record admits FutureAGI's platform
    client: its ``clientSources`` names ``platform``, and for a Microsoft pilot
    the Microsoft connect gate is open too."""
    if not pilot_provider(entry):
        return False
    record = connector_catalog.provider_record(entry)
    if not isinstance(record, Mapping):
        return False
    app = record.get("app")
    if app not in PLATFORM_CLIENT_APPS:
        return False
    if microsoft.blocked(record, app_id=app) or not microsoft.platform_allowed(
        record, app_id=app
    ):
        return False
    return connect_clients.PLATFORM in _client_sources(record)


def gateway_admits(record) -> bool:
    """Whether the gateway admits calls for a pilot provider ``record``:
    ``auth.oauth2.clientSources`` names org, platform or both, and
    ``x-gateway.connectionEnablement`` is schema version 1, enabled, for
    exactly connect, list_tools and invoke. Anything less is False."""
    if not _client_sources(record):
        return False
    gateway = record.get("x-gateway")
    enablement = (
        gateway.get("connectionEnablement") if isinstance(gateway, Mapping) else None
    )
    if not isinstance(enablement, Mapping):
        return False
    version = enablement.get("schemaVersion")
    operations = enablement.get("operations")
    return (
        type(version) is int
        and version == 1
        and enablement.get("enabled") is True
        and isinstance(operations, list)
        and len(operations) == len(_GATEWAY_OPERATIONS)
        and all(isinstance(op, str) for op in operations)
        and set(operations) == _GATEWAY_OPERATIONS
    )


def gateway_serves(entry) -> bool:
    """Whether the gateway admits calls for the provider a server names."""
    if not isinstance(entry, Mapping):
        return False
    return gateway_admits(connector_catalog.provider_record(entry))


def sign_in_refused(record) -> bool:
    """Whether a provider ``record`` declares a sign-in the gateway refuses, so
    its card reads ``COMING_SOON`` whatever clients are installed."""
    return (
        isinstance(record, Mapping)
        and not connector_catalog._mcp_oauth(record)
        and pilot({}, provider=record) is not None
        and not gateway_admits(record)
    )


def held_back(entry) -> bool:
    """Only a pilot connector the gateway serves, or vendor MCP OAuth (discovered,
    or with the organization's own OAuth app), may sign in."""
    from agentcc.services.connector_mcp_oauth_app import is_catalog_oauth

    return (
        isinstance(entry, Mapping)
        and has_catalog_ref_key(entry)
        and (pilot(entry) is None or not gateway_serves(entry))
        and not is_catalog_oauth(entry)
    )


def coming_soon(entry) -> bool:
    """A pilot server the gateway cannot serve yet (``COMING_SOON``): it reads
    Not available in this release, nobody signs in to it, and no token is
    served for it."""
    return (
        isinstance(entry, Mapping)
        and has_catalog_ref_key(entry)
        and pilot(entry) is not None
        and not gateway_serves(entry)
    )


# --- Registration ----------------------------------------------------------------


def registration(org, server_id: str, entry) -> tuple[str, str | None]:
    """Current registration state and client id (or None), never a secret."""
    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    try:
        platform = admits_platform(entry)
        ref = connect_clients.resolve(org, server_id, entry, platform=platform)
    except clients.OrgClientUnreadable:
        return UNREADABLE, None
    except clients.ConnectorOAuthClientError as refused:
        logger.warning("connector_k2_client_unresolved", code=refused.code)
        return MISSING, None
    if ref is not None:
        if ref.source == connect_clients.ORG:
            return REGISTERED, ref.client_id
        if platform and ref.source == connect_clients.PLATFORM:
            return PLATFORM_CLIENT, ref.client_id
    return MISSING, None


def platform_client_id(org, server_id: str, entry) -> str | None:
    """For a vendor MCP server that signs in only with an org-app and whose
    org has none of its own: the id of the installed Future AGI platform
    client it would sign in with, else None. Reads no secret into a result."""
    from agentcc.services import connector_org_app_oauth

    if pilot(entry) is not None or connector_org_app_oauth.declared(entry) is None:
        return None
    try:
        ref = connect_clients.resolve(org, server_id, entry)
    except clients.ConnectorOAuthClientError:
        return None
    if ref is None or ref.source != connect_clients.PLATFORM:
        return None
    return ref.client_id


def issued_by_registration(org, server_id: str, entry, client_id: str) -> bool:
    """For a pilot server, or a vendor MCP server that signs in only with the
    organization's own OAuth app (``connector_org_app_oauth``), whether the
    current registration is the client that issued a token with
    ``client_id``; True for any other server."""
    from agentcc.services import connector_org_app_oauth

    if pilot(entry) is None and connector_org_app_oauth.declared(entry) is None:
        return True
    state, current = registration(org, server_id, entry)
    if state in (REGISTERED, PLATFORM_CLIENT):
        return bool(client_id) and current == client_id
    if state != MISSING or pilot(entry) is not None or not client_id:
        return False
    # An org with no app of its own of an org-app server: a token from the
    # platform client stays good while that client is still the one installed.
    return platform_client_id(org, server_id, entry) == client_id


# --- The sign-in -------------------------------------------------------------------


def sign_in(org, server_id: str, entry):
    """``(Discovery, Client)`` for a pilot server's connect start, or None for
    any other server. Raises ``ConnectRefused`` when the gateway cannot serve
    pilot, or when neither an org registration nor an admitted platform client
    resolves, before anything is stored."""
    from agentcc.services import mcp_upstream_oauth as connect

    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    declared = pilot(entry)
    if declared is None:
        return None
    if not gateway_serves(entry):
        raise connect.ConnectRefused(
            SIGN_IN_NOT_SERVED, "catalogue sign-in is not served", 409
        )
    refused = None
    chosen = None
    try:
        chosen = connect_clients.choose(
            org, server_id, entry, cimd=False, dcr=False, auth_methods=None
        )
    except clients.ConnectorOAuthClientError as error:
        refused = error.code
    if refused == clients.OrgClientUnreadable.code:
        raise connect.ConnectRefused(
            refused,
            "the organization's OAuth app for this server cannot be read; an "
            "Owner or Admin replaces it",
            409,
        )
    if chosen is None or not (
        chosen.kind == connect_clients.ORG
        or (chosen.kind == connect_clients.PLATFORM and admits_platform(entry))
    ):
        raise connect.ConnectRefused(
            ORG_CLIENT_REQUIRED,
            required_message(declared.app_id, declared.client_group),
            409,
        )
    found = connect.Discovery(
        issuer=declared.issuer,
        authorization_endpoint=declared.authorize_url,
        token_endpoint=declared.token_url,
        registration_endpoint="",
        revocation_endpoint=declared.revocation_url,
        cimd_supported=False,
        iss_required=False,
        resource="",
        scopes=declared.scopes,
        authorize_params=declared.authorize_params,
        pkce=getattr(declared, "pkce", True),
    )
    return found, chosen
