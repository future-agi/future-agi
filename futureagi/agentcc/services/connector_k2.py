"""Sign-in for FutureAGI's own pilot connectors on a hosted connector runtime:
Gmail, Google Calendar, Microsoft Outlook and Microsoft Teams.

Off by default. Nothing here applies until the operator sets
``AGENTCC_CONNECTORS_RUNTIME_URL`` (a Django setting, else the environment):
the base URL at which this deployment's gateway reaches its
``agentcc-connectors`` runtime. Unset, every catalogue sign-in stays refused
with ``sign_in_not_served``, exactly as before.

Set, a server is a pilot server only when all of these hold; any other
catalogue server stays held back:

- its ``catalog_ref`` names, in the loaded bundle, FutureAGI's own REST
  provider (``kind: rest``, ``publisher: futureagi``, id ``futureagi-rest``)
  of one of the four pilot apps, in that app's client group (``google`` or
  ``microsoft``), with a declared OAuth 2 spec: PKCE, pre-registered clients
  only, and the per-person account mode;
- its credential mode is ``per_user``;
- its URL is exactly ``<runtime>/<app>/mcp``. A member's Google or Microsoft
  token is bound to, and served for, the operator's own runtime only.

Its sign-in is offered and started only while the gateway admits its calls
(``gateway_serves``): the provider record also declares an admitted client source
and the catalog owner's connection enablement, which the gateway reads from
the same bundle. Without them the gateway refuses every call as not available
in this release, so the card and the server's Your accounts row say so too and
the sign-in stays refused.

The authorization server is the one the provider declares (``authorizeUrl``,
``tokenUrl``, ``revocation``), with the org's values for its org-scoped URL
variables (Microsoft's ``{tenant}``) filled in. Nothing is discovered, and no
MCP ``resource`` is sent: these are plain OAuth 2 servers.

Registration. The sign-in is always a confidential client: the organization's
own OAuth app (server before group), else FutureAGI's platform client only
when the provider's ``clientSources`` admits it. Without either, sign-in is
refused (``connector_oauth_org_client_required``) before anything is stored or
fetched. Microsoft still requires the organization's own registration.

A served token stays tied to the current registration: once its client id
changes (including an org app replacing the platform), it is no longer served
(``needs_reauth``) until they sign in again through the current app.

Secrets. No function here holds a client secret or a token: the secret is
resolved per request by ``mcp_connect_clients`` and goes only to the declared
token and revocation endpoints.
"""

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import structlog
from django.conf import settings

from agentcc import mcp_features
from agentcc.serializers.org_config import has_catalog_ref_key
from agentcc.services import connector_catalog, mcp_safe_fetch
from agentcc.services import connector_oauth_clients as clients
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import microsoft_connect_gate as microsoft

logger = structlog.get_logger(__name__)

RUNTIME_URL_SETTING = "AGENTCC_CONNECTORS_RUNTIME_URL"

# The four pilot apps and the client group each signs in with.
PILOT_GROUPS = {
    "gmail": "google",
    "google-calendar": "google",
    "google-docs": "google",
    "google-drive": "google",
    "google-sheets": "google",
    "google-slides": "google",
    "microsoft-outlook": "microsoft",
    "microsoft-teams": "microsoft",
}
VENDOR_NAMES = {"google": "Google", "microsoft": "Microsoft"}
PROVIDER_ID = "futureagi-rest"
PER_USER = "per_user"

# The org has no registration of its own (connector_oauth_clients'
# OrgClientRequired code).
ORG_CLIENT_REQUIRED = clients.OrgClientRequired.code

# What the gateway admits a pilot connector's calls by (agentcc-gateway
# internal/mcp/vendors: served_set.go providerClientSource, client_admission.go
# connectionEnabled), read from the same catalog record.
GATEWAY_CLIENT_SOURCE = "org"
_CLIENT_SOURCES = frozenset({"org", "platform"})
_GATEWAY_OPERATIONS = frozenset({"connect", "list_tools", "invoke"})
# The console's one not-available reason: a pilot the gateway cannot serve
# keeps its card, which reads Not available in this release and offers no
# sign-in.
COMING_SOON = microsoft.CODE
# The gateway's token fetch refuses such a pilot with this, as the hold refuses
# with microsoft.MESSAGE.
COMING_SOON_MESSAGE = "Connections to this app are not available in this release."
SIGN_IN_NOT_SERVED = "sign_in_not_served"

REGISTERED = "registered"
PLATFORM_CLIENT = "platform"
UNREADABLE = "unreadable"
MISSING = "missing"

# Authorize parameters the flow sets itself: a declared extra never replaces one.
_RESERVED_PARAMS = frozenset(
    {
        "response_type",
        "client_id",
        "redirect_uri",
        "state",
        "code_challenge",
        "code_challenge_method",
        "scope",
        "resource",
    }
)
_PARAM_NAME = re.compile(r"^[a-z_]{1,32}$")
_PARAM_VALUE = re.compile(r"^[A-Za-z0-9_.\- ]{1,64}$")


@dataclass(frozen=True)
class Pilot:
    """A pilot server's declared sign-in, its URL variables filled in."""

    app_id: str
    client_group: str
    issuer: str  # the authorize endpoint's origin, recorded on the token row
    authorize_url: str
    token_url: str
    revocation_url: str  # "" where the provider declares none
    scopes: tuple[str, ...]
    authorize_params: tuple[tuple[str, str], ...]

    @property
    def vendor(self) -> str:
        return VENDOR_NAMES[self.client_group]


def runtime_url() -> str | None:
    """The operator's runtime base URL for the K2 pilots, or None (off): the
    K2 apps flag must be on too."""
    if not mcp_features.enabled(mcp_features.K2_APPS):
        return None
    return rest_runtime_url()


def rest_runtime_url() -> str | None:
    """The operator's runtime base URL, or None (off). A value that is not an
    absolute http(s) URL with a host and nothing after its path is off too.
    FutureAGI's API-key REST apps (batch 9) read it without the K2 apps flag."""
    raw = getattr(settings, RUNTIME_URL_SETTING, "") or os.environ.get(
        RUNTIME_URL_SETTING, ""
    )
    if not isinstance(raw, str) or not raw:
        return None
    parts = urlsplit(raw)
    if (
        parts.scheme not in ("https", "http")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        logger.warning("connector_k2_runtime_url_invalid", setting=RUNTIME_URL_SETTING)
        return None
    return raw.rstrip("/")


def pilot(entry, *, provider=None) -> Pilot | None:
    """The declared sign-in of a pilot server entry, or None: off, not a
    pilot, or a record this module cannot vouch for (fail closed)."""
    try:
        return _pilot(entry, provider)
    except (AttributeError, KeyError, TypeError, ValueError, re.error) as exc:
        logger.warning("connector_k2_record_unreadable", error_type=type(exc).__name__)
        return None


def _pilot(entry, record=None) -> Pilot | None:
    base = runtime_url()
    if base is None or not isinstance(entry, Mapping):
        return None
    credential = entry.get("credential")
    if not isinstance(credential, Mapping) or credential.get("mode") != PER_USER:
        return None
    # During bundle planning the record is already in hand; do not load recursively.
    if record is None:
        record = connector_catalog.provider_record(entry)
    if not isinstance(record, Mapping):
        return None
    app_id = record.get("app")
    group = PILOT_GROUPS.get(app_id)  # type: ignore[arg-type]
    auth = record.get("auth")
    oauth2 = auth.get("oauth2") if isinstance(auth, Mapping) else None
    if (
        group is None
        or record.get("id") != PROVIDER_ID
        or record.get("kind") != "rest"
        or record.get("publisher") != "futureagi"
        or "user" not in (record.get("accountModes") or [])
        or auth.get("kind") != "oauth2"  # type: ignore[union-attr]
        or not isinstance(oauth2, Mapping)
        or oauth2.get("clientGroup") != group
        or oauth2.get("pkce") is not True
        or list(oauth2.get("registration") or []) != ["preregistered"]
        or entry.get("url") != f"{base}/{app_id}/mcp"
    ):
        return None
    values = _variables(entry, oauth2.get("urlVariables") or {})
    if values is None:
        return None
    authorize = _render(oauth2.get("authorizeUrl"), values)
    token = _render(oauth2.get("tokenUrl"), values)
    revocation = oauth2.get("revocation")
    revoke = ""
    if isinstance(revocation, Mapping):
        revoke = _render(revocation.get("url"), values)  # type: ignore[assignment]
        if revoke is None or revocation.get("tokenField", "token") != "token":
            return None
    if not (_reachable(authorize) and _reachable(token)) or (
        revoke and not _reachable(revoke)
    ):
        return None
    params = _authorize_params(oauth2.get("extraAuthorizeParams") or {})
    scopes = oauth2.get("scopes") or []
    if params is None or not all(isinstance(s, str) and s for s in scopes):
        return None
    parts = urlsplit(authorize)
    return Pilot(
        app_id=app_id,  # type: ignore[arg-type]
        client_group=group,
        issuer=f"{parts.scheme}://{parts.netloc}",  # type: ignore[str-bytes-safe]
        authorize_url=authorize,  # type: ignore[arg-type]
        token_url=token,  # type: ignore[arg-type]
        revocation_url=revoke or "",
        scopes=tuple(scopes),
        authorize_params=params,
    )


def _variables(entry: Mapping, declared: Mapping) -> dict[str, str] | None:
    """The org's value, else the default, for each org-scoped variable of the
    declared spec, each meeting its pattern; None when one cannot be filled."""
    supplied = entry.get("url_variables")
    supplied = supplied if isinstance(supplied, Mapping) else {}
    values = {}
    for name, spec in declared.items():
        if not isinstance(spec, Mapping) or spec.get("scope") != "org":
            return None
        value = supplied.get(name, spec.get("default"))
        pattern = spec.get("pattern")
        if not isinstance(value, str) or not isinstance(pattern, str):
            return None
        if not re.fullmatch(pattern, value):
            return None
        values[name] = value
    return values


def _render(template, values: Mapping[str, str]) -> str | None:
    if not isinstance(template, str) or not template:
        return None
    missing = []

    def fill(match):
        name = match.group(0)[1:-1]
        if name not in values:
            missing.append(name)
            return ""
        return quote(values[name], safe="")

    url = clients.TEMPLATE_VARIABLE.sub(fill, template)
    return None if missing or "{" in url or "}" in url else url


def _reachable(url) -> bool:
    """https, or plain http to an address the operator's egress list opens
    (``mcp_safe_fetch``: the local mocks); never userinfo, query or fragment."""
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    if (
        not parts.hostname
        or parts.username is not None
        or parts.fragment
        or parts.query
    ):
        return False
    if parts.scheme == "https":
        return True
    if parts.scheme != "http":
        return False
    host, port = parts.hostname, parts.port or 80
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    for allowed in mcp_safe_fetch.private_allow():
        if allowed.port is not None and allowed.port != port:
            continue
        if allowed.host and allowed.host == host:
            return True
        if ip is not None and (allowed.network is not None or allowed.ip is not None):
            if allowed.matches(host, ip, port):
                return True
    return False


def _authorize_params(declared: Mapping) -> tuple[tuple[str, str], ...] | None:
    params = []
    for name, value in declared.items():
        if (
            not isinstance(name, str)
            or not _PARAM_NAME.fullmatch(name)
            or name in _RESERVED_PARAMS
            or not isinstance(value, str)
            or not _PARAM_VALUE.fullmatch(value)
        ):
            return None
        params.append((name, value))
    return tuple(params)


def pilot_provider(entry) -> bool:
    """Whether a server was added from FutureAGI's own provider of a pilot app,
    whatever the runtime's state."""
    if not isinstance(entry, Mapping):
        return False
    record = connector_catalog.provider_record(entry)
    return (
        isinstance(record, Mapping)
        and record.get("id") == PROVIDER_ID
        and record.get("app") in PILOT_GROUPS
    )


# The pilot apps that may be served with FutureAGI's platform client.
PLATFORM_CLIENT_APPS = frozenset(
    app for app, group in PILOT_GROUPS.items() if group == "google"
)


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
    client: only a Google pilot record that declares the platform source does.
    Microsoft's pilots stay on the organization's own client, whatever their
    record declares."""
    if not pilot_provider(entry):
        return False
    record = connector_catalog.provider_record(entry)
    return record.get("app") in PLATFORM_CLIENT_APPS and (  # type: ignore[union-attr,operator]
        connect_clients.PLATFORM in _client_sources(record)
    )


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


def required_message(app_id: str, group: str) -> str:
    try:
        app = connector_catalog.load_bundle().apps.get(app_id)
    except connector_catalog.ConnectorCatalogError:
        app = None
    name = app.card["name"] if app is not None else app_id
    return (
        f"{name} signs in only through your organization's own "
        f"{VENDOR_NAMES.get(group, group)} OAuth app registration; an Owner or "
        "Admin registers it under Integrations first"
    )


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
    )
    return found, chosen
