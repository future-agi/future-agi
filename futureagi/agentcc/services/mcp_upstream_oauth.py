"""Per-user upstream OAuth for MCP servers, Django half (M25x).

The gateway is an OAuth client of each vendor MCP server's authorization
server. A member connects their own account once; the gateway then fetches
that member's token just in time (``mcp-upstream-token-v1``, the token fetch
below) and sends it only to that server.

Connect (``start`` then ``complete``):

1. The start is an authenticated API call from the console (a FutureAGI
   login). With a ``binding`` (the sealed link a gateway ``auth_required``
   carries), the binding must open and name this org, this server and the
   logged-in user, or nothing starts. The server must be one of the org's
   servers whose credential mode is ``per_user``.
2. Discovery, every fetch through ``mcp_safe_fetch``: the server's
   protected-resource metadata (RFC 9728), then its authorization server's
   metadata (RFC 8414, or OpenID discovery), whose ``issuer`` must be the
   authorization server the resource named. PKCE S256 must be supported.
   The sign-in asks for the scopes the resource metadata lists; for a server
   added from a catalog record that lists its own, only those of the
   record's the vendor also offers, in the record's order, and none at all
   refuses the sign-in (``cap_scopes``). A pilot connector (``connector_k2``)
   and a vendor MCP server that takes only the organization's own OAuth app
   (``connector_org_app_oauth``) discover nothing: their authorization server
   is the one the catalog declares.
3. The client: the org's own OAuth client, else FutureAGI's platform client
   (CN11 and CN3, in ``mcp_connect_clients``' order, both confidential); else
   our client metadata document (CIMD) where the authorization server takes
   one (``uses_client_document``), else a client it registers for us (DCR),
   else the connect is refused.
   ``choose_client`` is the one place that decides. An app's end user's
   sign-in (hosted connect) never uses Future AGI's own metadata document or
   registered client: it uses the organization's own app's, named for the
   app alone, with the app's logo (else its mark), website, terms and privacy
   pages and a software statement that names Future AGI as its publisher,
   whose redirect URI is the neutral ``/connect/callback/``
   (``app_client_metadata``; one registered client per issuer and
   organization, registered again when the app is renamed or its profile
   changes).
   Organization and platform clients keep ``callback_url()``.
   So does our own client at an authorization server that names itself in its
   answer (``iss``). Any other one sends people back to an address of its own,
   and the callback takes an answer only at the address the sign-in named
   (``issuer_part``).
4. A connect row holds what the callback needs: ``state`` and the browser
   cookie only as hashes, the PKCE verifier encrypted. The response sets a
   ``__Host-`` cookie (Secure, HttpOnly, SameSite=Lax) on the browser that
   made the authenticated start, and returns the authorize URL (PKCE S256,
   ``state``, RFC 8707 ``resource``).
5. The callback consumes the row on any attempt, so ``state`` works once. It
   completes only in the browser holding the start's cookie, within 10
   minutes, for an issuer that matches the one discovered (``iss``, RFC 9207,
   required where the server advertises it). The code is exchanged with the
   verifier, as the client the start chose (a confidential client's secret
   is resolved again for the exchange, never stored with the connect), and
   the token pair is stored as the member's own vault row (scope ``user``,
   kind ``oauth``), bound to the server's origin. The connect row keeps the
   redirect URI its authorize request named, and the exchange names it again.
   An end user's page may show the account they connected, masked, from the
   ID token the token response carried (never stored), and a declined end
   user may try again while their link can still go on.

A link therefore grants nothing to whoever holds it: the start needs the
member's own login, and the callback needs the cookie their browser got.

The organization's one account (``mode: shared``, CN24) runs the same
flow on a shared server whose credential kind is ``oauth``: only an Owner or
Admin starts it, it takes no person's connect link, it completes only while
the one who started is still an Owner or Admin, and the token pair becomes
the organization's row, which the config names (``mcp_shared_oauth``).

Disconnect revokes the token upstream where the server supports it, marks the
row revoked and asks the gateway to drop what it cached.

Secrets. Tokens, the verifier and the client metadata never appear in a log
line, a response other than the token fetch's, or an error. A function here
that holds a token in clear returns a result or a reason and never raises:
the app's error reports carry every frame's local variables (the rule of
``connector_oauth_clients``).
"""

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import structlog
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.crypto import salted_hmac

from accounts.models import Organization, User
from agentcc import mcp_features
from agentcc.mcp_personal_auth import is_individual_member
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.serializers.org_config import connector_catalog_ref, has_catalog_ref_key
from agentcc.services import (
    connector_borrowed_sign_in,
    connector_icon,
    connector_k2,
    connector_oauth_discovery,
    connector_org_app_oauth,
    mcp_oauth_cancellation,
    mcp_safe_fetch,
)
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import mcp_shared_oauth as shared_account
from agentcc.services.connector_oauth_discovery import (
    ConnectRefused,
    endpoint_of,
    is_canonical_endpoint_url,
)
from agentcc.services.credential_manager import decrypt_token, encrypt_token
from agentcc.services.gateway_admin import mcp_credentials as gateway_credentials
from agentcc.services.mcp_connect_clients import ConnectorOAuthClientError
from agentcc.services.mcp_credentials import SERVER_ID, origin_of
from agentcc.services.mcp_user_credential_lifecycle import lock_identity
from agentcc.services.org_config_writer import lock_org

logger = structlog.get_logger(__name__)

Kind = AgentccMCPCredential.Kind
Scope = AgentccMCPCredential.Scope
Status = AgentccMCPCredential.Status

CONNECT_TTL = timedelta(minutes=10)
CALLBACK_PATH = "/agentcc/mcp/connect/callback/"
CLIENT_METADATA_PATH = "/agentcc/mcp/connect/client.json"
# The part of our address that one authorization server has for itself
# (``issuer_part``), as the last part of the path.
_ISSUER_PART = re.compile(r"/([0-9a-f]{16})/?$")
COOKIE_PREFIX = "__Host-agentcc_mcp_connect_"
CLIENT_NAME = "Future AGI"
# Names that no public name server answers (RFC 6761, 6762, 8375, 9476).
_PRIVATE_NAMES = (".localhost", ".local", ".internal", ".home.arpa", ".test", ".alt")
PER_USER = "per_user"

# An organization's own app's client, for its end users' hosted sign-ins: the
# vendor's consent page names the app, shows its logo (else its mark) and
# sends the person back to a path that names no internal product. Every path
# is on the host that serves the callback.
HOSTED_CALLBACK_PATH = "/connect/callback/"
APP_CLIENT_PATH = "/connect/clients/{}.json"
APP_MARK_PATH = "/connect/app-mark/{}.svg"
APP_LOGO_PATH = "/connect/app-logo/{}.png"
CLIENT_NAME_MAX = 100
_APP_MARK_SALT = "agentcc.hosted-connect.app-mark"
_APP_LOGO_SALT = "agentcc.hosted-connect.app-logo"
_APP_CLIENT_SALT = "agentcc.hosted-connect.app-client"
# The app's client's software statement (RFC 7591 section 2.3): who publishes
# the software the app's sign-in runs on, for a vendor that shows it ("via
# Future AGI"). Its software_id is a name-based UUID under this namespace.
SOFTWARE_PUBLISHER = CLIENT_NAME
_SOFTWARE_STATEMENT_SALT = "agentcc.hosted-connect.software-statement"
_SOFTWARE_ID_NAMESPACE = uuid.UUID("6f1d2c4e-8a3b-5c7d-9e0f-a1b2c3d4e5f6")
# The RFC 7591 (3.2.2) errors by which a vendor refuses a software statement.
_STATEMENT_ERRORS = ("invalid_software_statement", "unapproved_software_statement")
_MAX_SIGNED_CHARS = 1024
# The end user's account at the vendor, shown masked on the success page.
MAX_ACCOUNT_CHARS = 64
MAX_ID_TOKEN_CHARS = 16 * 1024

# The gateway-to-Django secret (M25's mcp.django.internal_token_secret): it
# authenticates the token fetch and keys the connect binding.
INTERNAL_SECRET_ENV = "AGENTCC_MCP_DJANGO_SECRET"
MIN_INTERNAL_SECRET_CHARS = 32

# The gateway's state token layout (agentcc-gateway/internal/mcp/statecodec.go)
# for the "connect" purpose: version | nonce | AES-256-GCM(expiry || payload).
_STATE_VERSION = 1
_STATE_SALT = b"agentcc-mcp-state"
_STATE_INFO = b"agentcc-mcp-state/v1/"
_BINDING_PURPOSE = "connect"
_NONCE_BYTES = 12
_EXPIRY_BYTES = 8
_MAX_BINDING_CHARS = 4096

METADATA_LIMIT = 256 * 1024
# An issuer's stored client is registered again at most once in this long,
# whichever organization's sign-in asks: its row's ``registered_at`` is set
# when a re-registration is claimed, before the vendor answers it, so one that
# fails counts too, and a further refusal within it is told, not retried.
CLIENT_RETRY_AFTER = timedelta(minutes=10)
# The vendor's answer to a look at an authorize request is read to this much.
LOOK_LIMIT = 256 * 1024
# The RFC 6749 error codes (5.2, 4.1.2.1) by which an authorization server
# says it does not know, or will not take, the client. Only the code counts,
# never words on a page: a vendor that shows a page instead is asked about a
# client that nobody has (``_treated_as_unknown``).
_CLIENT_ERRORS = ("invalid_client", "unauthorized_client")
_REDIRECTS = (301, 302, 303, 307, 308)

# OpenID Connect's name for "goes on working while the person is away".
OFFLINE_ACCESS = "offline_access"
SCOPES_NOT_OFFERED = (
    "the server offers none of the access this connector asks for, so the "
    "sign-in did not start"
)


class Sealed:
    """A token on its way through: never in a repr, a str or a pickle."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("a token is not serialisable")


@dataclass(frozen=True)
class Discovery:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    revocation_endpoint: str
    cimd_supported: bool
    iss_required: bool
    resource: str
    scopes: tuple[str, ...]
    # token_endpoint_auth_methods_supported; None where the metadata omits it.
    auth_methods: tuple[str, ...] | None = None
    # A declared spec's extra authorize parameters (connector_k2); never core ones.
    authorize_params: tuple[tuple[str, str], ...] = ()
    # What the authorization server's own metadata lists. It may serve more than
    # this resource, so it is never asked for as a whole (``cap_scopes``).
    issuer_scopes: tuple[str, ...] = ()


@dataclass(frozen=True)
class StartResult:
    authorize_url: str
    cookie_name: str
    cookie_value: str = field(repr=False)
    max_age: int
    connect_id: str


@dataclass(frozen=True)
class CompleteResult:
    ok: bool
    reason: str
    server_id: str = ""
    cookie_name: str = ""
    # Set only for an organization's end user, whose page must name that
    # organization (never the console) and may lead back to its app: the
    # organization's display name, and the success redirect its backend chose
    # when it minted the link (an allow-listed URL, or "").
    end_user_org: str = ""
    return_to: str = ""
    # What the end user knows the vendor as (its catalog name, title, name or
    # host) and the catalog's mark for it (``server_identity``).
    end_user_server: str = ""
    end_user_icon: dict | None = None
    # The end user's account at the vendor, already masked (``mask_account``),
    # plain text, on a connected end user's page; "" when the vendor did not
    # say. Never stored, never logged.
    end_user_account: str = ""
    # For an end user who declined at the vendor while their hosted link can
    # still go on: the path of the hosted continue page a "Try again" form
    # posts to; "" otherwise.
    end_user_retry: str = ""
    # Console-only completion evidence. Storage and absence of a known
    # gateway blocker do not prove agent access.
    stored: bool = False
    app_id: str = ""
    app_name: str = ""
    account_mode: str = ""
    # The host of the server that the sign-in was started for, to be named to the
    # person again; "" when the server is not the same any more.
    server_host: str = ""


@dataclass(frozen=True)
class _Tokens:
    access: Sealed
    refresh: Sealed | None
    expires_at: object
    scopes: tuple[str, ...]
    # The OpenID Connect ID token the token response carried, read only to
    # show the end user which account they connected; never stored.
    id_token: Sealed | None = None


# --- Settings ----------------------------------------------------------------


def callback_url() -> str:
    """Use the single canonical redirect URI for all upstream MCP OAuth flows."""
    return connector_oauth_discovery.callback_url()


def issuer_part(found: "Discovery") -> str:
    """What sets apart the address that ``found``'s authorization server sends
    people back to; "" for one that names itself in every answer (``iss``, RFC
    9207), which uses ``callback_url()`` like every OAuth app.

    An answer without a name is told apart by where it arrives (RFC 9700,
    section 4.4.2)."""
    return "" if found.iss_required else _hash(found.issuer.rstrip("/"))[:16]


def callback_url_with(part: str) -> str:
    """``callback_url()``, or below it the address with an ``issuer_part``."""
    return _below(callback_url(), part) if part else callback_url()


def _below(url: str, part: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"{parts.path.rstrip('/')}/{part}/"))


def own_address(redirect_uri: str, issuer: str) -> str:
    """The address below ``redirect_uri`` that ``issuer`` sends people back to
    when it does not name itself (``issuer_part``)."""
    return _below(redirect_uri, _hash(issuer.rstrip("/"))[:16])


def _part_of(redirect_uri: str) -> str:
    found = _ISSUER_PART.search(urlsplit(redirect_uri).path)
    return found.group(1) if found else ""


def client_metadata_url(part: str = "") -> str:
    """Our CIMD client id: the client metadata document, on the host that
    serves the callback. ``part``: the document for one authorization server
    (``issuer_part``), with that server's redirect URI."""
    parts = urlsplit(callback_url())
    path = CLIENT_METADATA_PATH
    if part:
        path = f"{path.removesuffix('.json')}/{part}.json"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def client_document_is_public() -> bool:
    """Whether a vendor on the internet can read our client metadata document,
    as far as its address tells: https, on a public address or name. A name
    that only the company's own network resolves passes too."""
    parts = urlsplit(client_metadata_url())
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme != "https" or not host:
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith(_PRIVATE_NAMES)


def client_metadata(part: str = "") -> dict:
    """Our client metadata document (CIMD): a public client with one
    redirect URI, that of ``part`` (``client_metadata_url``)."""
    document = {
        "client_id": client_metadata_url(part),
        "client_name": CLIENT_NAME,
        "redirect_uris": [callback_url_with(part)],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    # The deployment's public console origin, from configuration only, so a
    # vendor's consent page can say who is asking. Vendors refuse the whole
    # registration for one without https.
    console = urlsplit(getattr(settings, "FRONTEND_BASE_URL", "") or "")
    if console.scheme == "https" and console.netloc:
        document["client_uri"] = urlunsplit(
            (console.scheme, console.netloc, "", "", "")
        )
    return document


def _callback_origin() -> str:
    """The scheme and host that serve the callback."""
    parts = urlsplit(callback_url())
    return urlunsplit((parts.scheme, parts.netloc, "", "", ""))


def hosted_callback_url(part: str = "") -> str:
    """The redirect URI of an organization's own app's client (an end user's
    hosted sign-in): ``/connect/callback/`` on the host that serves the
    callback, a path that names no internal product. The same view answers it
    as ``callback_url()``; every other client keeps that one. ``part``: the
    address below it for one authorization server (``issuer_part``)."""
    url = _callback_origin() + HOSTED_CALLBACK_PATH
    return _below(url, part) if part else url


# --- An organization's own app's client (hosted connect) ------------------------


def app_label(org) -> str:
    """The app's name as its end users know it, plain text on one line."""
    return " ".join(str(org.display_name or org.name or "").split())


def app_client_name(org) -> str:
    """The app's name alone, trimmed to ``CLIENT_NAME_MAX``, so a vendor's
    consent heading names only the app; just ``Future AGI`` for an app with
    no name. That Future AGI runs the sign-in is said in the software
    statement (``app_software_statement``), not in the name."""
    app = app_label(org)
    if not app:
        return CLIENT_NAME
    return app[:CLIENT_NAME_MAX].rstrip()


def app_software_id(org) -> str:
    """The app's client's ``software_id``: the same UUID for the organization
    every time, whatever its name."""
    return str(uuid.uuid5(_SOFTWARE_ID_NAMESPACE, str(org.pk)))


def _b64url_json(value: dict) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def app_software_statement(org) -> str:
    """The app's client's software statement (RFC 7591 section 2.3): a
    compact JWS (HS256, keyed from the deployment's secret key with a salt of
    its own) whose claims say Future AGI publishes the software (``iss``),
    the app's ``software_id`` and its ``client_name``, so a vendor can show
    "via Future AGI" beside the app's name. No issue time, expiry or token
    id: the same app gets the same statement, so its metadata (and the
    metadata digest) stays put between sign-ins until the app is renamed."""
    claims = {
        "iss": SOFTWARE_PUBLISHER,
        "software_id": app_software_id(org),
        "client_name": app_client_name(org),
    }
    signing_input = (
        _b64url_json({"alg": "HS256", "typ": "JWT"}) + "." + _b64url_json(claims)
    )
    mac = salted_hmac(
        _SOFTWARE_STATEMENT_SALT, signing_input, algorithm="sha256"
    ).digest()
    return signing_input + "." + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def _signed(value, salt: str) -> str:
    """``value`` sealed with ``salt``, the same string every time: no
    timestamp, so the mark URL and the CIMD client id an app's client is
    known by (and the metadata digest over them) stay put between sign-ins."""
    return signing.Signer(salt=salt).sign_object(value, compress=True)


def _unsigned(signed, salt: str):
    """What ``_signed`` sealed, or None for anything else."""
    if not isinstance(signed, str) or not signed or len(signed) > _MAX_SIGNED_CHARS:
        return None
    try:
        return signing.Signer(salt=salt).unsign_object(signed)
    except (signing.BadSignature, ValueError):
        return None


def app_mark_url(org) -> str:
    """The app's mark (its monogram), on the host that serves the callback:
    the ``logo_uri`` a vendor's consent page shows. Signed, so the URL names
    only an organization we made it for."""
    return _callback_origin() + APP_MARK_PATH.format(
        _signed(str(org.pk), _APP_MARK_SALT)
    )


def app_mark_org(signed) -> Organization | None:
    """The organization an app mark URL was made for, or None."""
    org_id = _unsigned(signed, _APP_MARK_SALT)
    return _organization(org_id) if isinstance(org_id, str) else None


def _organization(org_id: str) -> Organization | None:
    try:
        return Organization.objects.filter(pk=org_id).first()
    except (ValueError, TypeError, ValidationError):
        return None


def app_logo_url(org, profile=None) -> str | None:
    """The app's own logo, on the host that serves the callback, when its
    profile has one (``hosted_connect.app_profile``; ``profile`` when the
    caller read it already), else None. Signed, and naming a digest of the
    logo's bytes: the same URL while the logo stays, a new one (and so new
    client metadata) when it changes."""
    from agentcc.services import hosted_connect  # noqa: PLC0415 - imports this module

    if profile is None:
        profile = hosted_connect.app_profile(org)
    raw = profile.get("logo_png")
    if not raw:
        return None
    signed = _signed(
        {"o": str(org.pk), "d": hosted_connect.logo_digest(raw)}, _APP_LOGO_SALT
    )
    return _callback_origin() + APP_LOGO_PATH.format(signed)


def app_logo(signed) -> bytes | None:
    """The PNG an ``app_logo_url`` names, while it is still the app's logo;
    None for a URL we did not make, an organization that is gone, or a logo
    since changed or removed."""
    from agentcc.services import hosted_connect  # noqa: PLC0415 - imports this module

    payload = _unsigned(signed, _APP_LOGO_SALT)
    if not isinstance(payload, dict):
        return None
    org_id, digest = payload.get("o"), payload.get("d")
    if not isinstance(org_id, str) or not isinstance(digest, str):
        return None
    org = _organization(org_id)
    if org is None:
        return None
    raw = hosted_connect.app_profile(org).get("logo_png")
    if not raw or not hmac.compare_digest(hosted_connect.logo_digest(raw), digest):
        return None
    return raw  # type: ignore[no-any-return]


def app_client_metadata(org, scopes=(), part: str = "") -> dict:
    """The metadata an organization's own app's client is registered with
    (DCR) or published under (CIMD), without ``client_id``: a public client
    named for the app alone, with the software statement naming Future AGI
    as the publisher, the scopes the sign-in asks for and the hosted callback
    as its one redirect URI (that of ``part``), and from the app's profile
    (``hosted_connect.app_profile``):

    - ``logo_uri``: its logo (``app_logo_url``) when it has one, else its
      mark (``app_mark_url``);
    - ``client_uri``: its website, only. With no website there is none: never
      a return origin, the callback's, the console's or any host of ours;
    - ``tos_uri`` and ``policy_uri``: its terms and privacy pages, when set.

    Any change to these changes the metadata digest (``_ClientSpec.digest``),
    so the app's registered client is registered again."""
    from agentcc.services import hosted_connect  # noqa: PLC0415 - imports this module

    profile = hosted_connect.app_profile(org)
    document = {
        "client_name": app_client_name(org),
        "redirect_uris": [hosted_callback_url(part)],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "logo_uri": app_logo_url(org, profile) or app_mark_url(org),
        "software_id": app_software_id(org),
        "software_statement": app_software_statement(org),
    }
    for key, name in (
        ("client_uri", "website"),
        ("tos_uri", "terms_url"),
        ("policy_uri", "privacy_url"),
    ):
        if profile.get(name):
            document[key] = profile[name]
    if scopes:
        document["scope"] = " ".join(scopes)
    return document


def app_client_metadata_url(org, scopes=(), part: str = "") -> str:
    """An organization's own app's CIMD client id: its client metadata
    document on the host that serves the callback. Signed: it names the
    organization, the ``part`` of its redirect URI and the scopes the document
    lists (none when they would make the URL too long to open again: each
    authorize request names its own)."""
    named = {"o": str(org.pk), **({"p": part} if part else {})}
    signed = _signed({**named, "s": " ".join(scopes)}, _APP_CLIENT_SALT)
    if len(signed) > _MAX_SIGNED_CHARS:
        signed = _signed({**named, "s": ""}, _APP_CLIENT_SALT)
    return _callback_origin() + APP_CLIENT_PATH.format(signed)


def app_client_document(signed) -> dict | None:
    """The client metadata document ``app_client_metadata_url`` names, with
    that URL as its ``client_id``; None when the URL was not made by us or
    the organization is gone."""
    payload = _unsigned(signed, _APP_CLIENT_SALT)
    if not isinstance(payload, dict):
        return None
    org_id, scope, part = payload.get("o"), payload.get("s"), payload.get("p", "")
    if not isinstance(org_id, str) or not isinstance(scope, str):
        return None
    if not isinstance(part, str):
        return None
    org = _organization(org_id)
    if org is None:
        return None
    return {
        "client_id": _callback_origin() + APP_CLIENT_PATH.format(signed),
        **app_client_metadata(org, tuple(scope.split()), part),
    }


def mask_account(value) -> str:
    """An account name shown without most of it: ``s***@example.test`` for
    an email address, else its first character and ``***``. "" for nothing,
    more than 64 characters, or anything with a space or control character
    in it."""
    if not isinstance(value, str) or not value or len(value) > MAX_ACCOUNT_CHARS:
        return ""
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        return ""
    local, at, domain = value.rpartition("@")
    if at and local and domain:
        return f"{local[0]}***@{domain}"
    if at:
        return ""
    return f"{value[0]}***"


def console_connect_url(server_id: str, binding: str) -> str:
    """Where a gateway connect link sends the browser: the console, which
    signs the member in and makes the authenticated start."""
    base = getattr(settings, "AGENTCC_MCP_CONNECT_CONSOLE_URL", "") or (
        settings.FRONTEND_BASE_URL.rstrip("/") + "/dashboard/gateway/integrations"
    )
    query = {"connect": server_id}
    if binding:
        query["binding"] = binding
    return f"{base}?{urlencode(query)}"


def internal_secret() -> str | None:
    """``AGENTCC_MCP_DJANGO_SECRET`` when usable: at least 32 characters and
    not the gateway admin token. None refuses every use."""
    from agentcc.services import gateway_client

    # Django settings are the testable/deployment configuration source, while
    # direct environment lookup keeps ``monkeypatch.setenv`` and lightweight
    # workers (which do not materialize every setting) compatible.  Prefer an
    # explicit setting so an intentionally blank setting can still disable the
    # channel even when a stale process environment contains a value.
    value = getattr(settings, INTERNAL_SECRET_ENV, "") or os.environ.get(
        INTERNAL_SECRET_ENV, ""
    )
    if len(value) < MIN_INTERNAL_SECRET_CHARS:
        return None
    admin = gateway_client.AGENTCC_ADMIN_TOKEN or ""
    if admin and hmac.compare_digest(value.encode(), admin.encode()):
        return None
    return value


# --- The connect binding -------------------------------------------------------


def _binding_key(secret: str, purpose: str = _BINDING_PURPOSE) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_STATE_SALT,
        info=_STATE_INFO + purpose.encode(),
    ).derive(secret.encode())


def _aad(purpose: str = _BINDING_PURPOSE) -> bytes:
    return bytes([_STATE_VERSION]) + purpose.encode()


def seal_state(purpose: str, payload: dict, ttl) -> str:
    """``payload`` sealed with the state codec under ``purpose``: the key and
    the AAD both name the purpose, so a token sealed for one purpose never
    opens for another. Raises ``ConnectRefused`` without the shared secret."""
    secret = internal_secret()
    if secret is None:
        raise ConnectRefused("binding_unavailable", f"{INTERNAL_SECRET_ENV} is not set")
    expiry = int((timezone.now() + ttl).timestamp() * 1000)
    body = json.dumps(payload, separators=(",", ":")).encode()
    nonce = secrets.token_bytes(_NONCE_BYTES)
    sealed = AESGCM(_binding_key(secret, purpose)).encrypt(
        nonce, expiry.to_bytes(_EXPIRY_BYTES, "big") + body, _aad(purpose)
    )
    raw = bytes([_STATE_VERSION]) + nonce + sealed
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def open_state(purpose: str, token) -> dict | None:
    """The payload ``seal_state`` sealed under ``purpose``, or None when the
    token does not open, has expired or is malformed. One answer for every
    failure."""
    secret = internal_secret()
    if secret is None or not isinstance(token, str) or len(token) > _MAX_BINDING_CHARS:
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        if len(raw) < 1 + _NONCE_BYTES or raw[0] != _STATE_VERSION:
            return None
        nonce, sealed = raw[1 : 1 + _NONCE_BYTES], raw[1 + _NONCE_BYTES :]
        plain = AESGCM(_binding_key(secret, purpose)).decrypt(
            nonce, sealed, _aad(purpose)
        )
    except Exception:  # noqa: BLE001 - boundary exception handling
        return None
    if len(plain) < _EXPIRY_BYTES:
        return None
    expiry = int.from_bytes(plain[:_EXPIRY_BYTES], "big")
    if timezone.now().timestamp() * 1000 >= expiry:
        return None
    try:
        payload = json.loads(plain[_EXPIRY_BYTES:])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def seal_binding(org_id: str, server_id: str, user_id: str, ttl=CONNECT_TTL) -> str:
    """A connect binding as the gateway seals it (M25), for tests and tools."""
    return seal_state(
        _BINDING_PURPOSE,
        {"org_id": org_id, "server_id": server_id, "user_id": user_id},
        ttl,
    )


def open_binding(token: str) -> dict | None:
    """The binding's ``{org_id, server_id, user_id}``, or None when it does
    not open, has expired or is malformed. One answer for every failure."""
    payload = open_state(_BINDING_PURPOSE, token)
    keys = ("org_id", "server_id", "user_id")
    if payload is None or not all(
        isinstance(payload.get(k), str) and payload.get(k) for k in keys
    ):
        return None
    return {k: payload[k] for k in keys}


# --- The org's server --------------------------------------------------------


@dataclass(frozen=True)
class ServerIdentity:
    """What an end user knows a server as. ``name`` is plain text (the caller
    escapes it); ``icon`` is the catalog's own mark, ``{"light", "dark"}``
    plain inline SVG (``connector_icon``), or None."""

    name: str
    icon: dict | None = None


def server_label(org_id, server_id: str) -> str:
    """What an end user knows the server as (``server_identity``). Plain
    text; the caller escapes it."""
    return server_identity(org_id, server_id).name


def server_identity(org_id, server_id: str) -> ServerIdentity:
    """The server as an end user knows it: the catalog app's name and mark
    when it was added from the catalog and its url is still on the host the
    catalog's provider serves. Any other server, one added by its address or
    one whose url was moved to another host, is shown by its configured title
    or name together with its real host, else by its host, else its id, and
    with no mark: the title is the organization's own word, and the sign-in
    follows the url. Never raises for a catalog problem: a page must still be
    drawn."""
    entry = server_entry(org_id, server_id, include_hidden=True) or {}
    card, record = _catalog_record(entry)
    if card is not None and _on_catalog_host(entry, record):
        name = card.get("name")
        if isinstance(name, str) and name.strip():
            return ServerIdentity(name.strip(), _plain_mark(card.get("icon")))
    host = host_of(entry.get("url"))
    title = _own_title(entry)
    if title and host and title.lower() != host:
        if title.lower().endswith(f"({host})"):
            return ServerIdentity(title)
        return ServerIdentity(f"{title} ({host})")
    return ServerIdentity(host or title or server_id)


def _own_title(entry: dict) -> str | None:
    """The server's configured title or name, or None."""
    for key in ("title", "name", "display_name"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def host_of(url) -> str | None:
    """The configured url's host, or None; a malformed url never breaks a
    page."""
    try:
        return urlsplit(url).hostname if isinstance(url, str) else None
    except ValueError:
        return None


def _catalog_record(entry: dict) -> tuple[dict | None, object]:
    """The catalogue's app and provider that ``entry`` was added from, or
    ``(None, None)`` for a server added by its address, and while the catalogue
    cannot be read."""
    from agentcc.services import connector_catalog_oauth as catalog

    record = catalog.provider_record(entry)
    if record is None:
        return None, None
    try:
        app = catalog.load_bundle().apps.get(str(record.get("app")))
    except catalog.ConnectorCatalogError:
        return None, None
    return (dict(app), record) if app is not None else (None, None)


def _on_catalog_host(entry: dict, record) -> bool:
    """Whether the server is still at the address the catalogue has for it. A
    record that leaves its host open has no address to compare with, so no
    server is at it."""
    from agentcc.services import connector_catalog_oauth as catalog

    transport = record.get("transport")
    template = transport.get("url") if isinstance(transport, Mapping) else None
    if not isinstance(template, str):
        return False
    if not catalog.record_sets_host(template, transport.get("urlVariables")):
        return False
    values = entry.get("url_variables")
    try:
        url, _ = catalog.render_url(
            template,
            catalog.parse_url_variables(template, transport.get("urlVariables")),
            values if isinstance(values, Mapping) else {},
        )
    except catalog.ConnectorCatalogError:
        return False
    return origin_of(url) is not None and origin_of(url) == origin_of(entry.get("url"))


def _plain_mark(icon) -> dict | None:
    """The card's mark when both its variants are plain inline SVG; checked
    again here because the page inlines it."""
    if not isinstance(icon, dict):
        return None
    light = icon.get("light")
    dark = icon.get("dark") or light
    if connector_icon.valid_svg(light) and connector_icon.valid_svg(dark):
        return {"light": light, "dark": dark}
    return None


def server_entry(org_id, server_id: str, *, include_hidden=False) -> dict | None:
    """The org's active config entry for ``server_id``, or None."""
    mcp = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization_id=org_id, is_active=True, deleted=False
        )
        .values_list("mcp", flat=True)
        .first()
    )
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    entry = servers.get(server_id) if isinstance(servers, dict) else None
    return (
        entry
        if isinstance(entry, dict)
        and (include_hidden or mcp_features.server_visible(entry))
        else None
    )


def per_user_server_url(org_id, server_id: str) -> str:
    """The URL of the org's ``per_user`` server ``server_id``; raises
    ``ConnectRefused`` for any other server."""
    if not isinstance(server_id, str) or not SERVER_ID.fullmatch(server_id):
        raise ConnectRefused("server_not_found", "no such MCP server", 404)
    entry = server_entry(org_id, server_id)
    if entry is None:
        raise ConnectRefused("server_not_found", "no such MCP server", 404)
    credential = entry.get("credential")
    mode = credential.get("mode") if isinstance(credential, dict) else None
    if mode != PER_USER:
        raise ConnectRefused(
            "server_not_per_user",
            "this MCP server does not connect each member's own account",
        )
    url = entry.get("url")
    if not isinstance(url, str) or not origin_of(url):
        raise ConnectRefused("server_not_found", "the MCP server has no URL", 404)
    return url


def shared_oauth_server_url(org_id, server_id: str) -> str:
    """The URL of the org's shared OAuth server ``server_id``; raises
    ``ConnectRefused`` for any other server."""
    if not isinstance(server_id, str) or not SERVER_ID.fullmatch(server_id):
        raise ConnectRefused("server_not_found", "no such MCP server", 404)
    entry = server_entry(org_id, server_id)
    if entry is None:
        raise ConnectRefused("server_not_found", "no such MCP server", 404)
    if not shared_account.is_shared_oauth(entry):
        raise ConnectRefused(
            "server_not_shared_oauth",
            "this MCP server does not sign in one account for the organization "
            "over OAuth",
        )
    url = entry.get("url")
    if not isinstance(url, str) or not origin_of(url):
        raise ConnectRefused("server_not_found", "the MCP server has no URL", 404)
    return url


def is_member(user, org) -> bool:
    return is_individual_member(user, org)


# --- Discovery ---------------------------------------------------------------


def discover(server_url: str, *, timeout: float | None = None) -> Discovery:
    """The server's resource and authorization server metadata, checked.
    Raises ``ConnectRefused`` (``discovery_failed``, 502)."""
    if timeout is not None and timeout <= 0:
        raise _discovery("OAuth metadata discovery exceeded time budget")
    deadline = time.monotonic() + timeout if timeout is not None else None
    try:
        prm, from_root = _protected_resource(server_url, deadline=deadline)
    except ConnectRefused as exc:
        if str(exc) != "the server publishes no protected-resource metadata":
            raise
        # RFC 8414 permits discovery directly from the authorization-server
        # origin when a protected-resource metadata document is unavailable.
        parts = urlsplit(server_url)
        origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
        meta = _authorization_server(origin, deadline=deadline)
        resource: str = server_url
        servers: list[Any] = [meta.get("issuer") or origin]
        resource_scopes: tuple[str, ...] = ()
    else:
        raw_resource = prm.get("resource")
        resource: str | None = raw_resource if isinstance(raw_resource, str) else None
        if not isinstance(resource, str) or not _resource_covers(
            resource, server_url, from_root
        ):
            raise _discovery("the server's resource metadata names another resource")
        resource_scopes = _scope_list(prm.get("scopes_supported"))
        raw_servers = prm.get("authorization_servers")
        servers: list[Any] = raw_servers if isinstance(raw_servers, list) else []
        if (
            not isinstance(servers, list)
            or not servers
            or not isinstance(servers[0], str)
        ):
            raise _discovery(
                "the server's resource metadata names no authorization server"
            )
        issuer = servers[0]
        meta = _authorization_server(issuer, deadline=deadline)
    issuer = str(servers[0])
    if (meta.get("issuer") or "").rstrip("/") != issuer.rstrip("/"):
        raise _discovery("the authorization server's metadata names another issuer")
    methods = meta.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise _discovery("the authorization server does not support PKCE S256")
    authorize = endpoint_of(meta, "authorization_endpoint", issuer, required=True)
    token = endpoint_of(meta, "token_endpoint", issuer, required=True)
    auth_methods = meta.get("token_endpoint_auth_methods_supported")
    return Discovery(
        issuer=meta["issuer"],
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
        issuer_scopes=_scope_list(meta.get("scopes_supported")),
    )


def _scope_list(value) -> tuple[str, ...]:
    """The scopes a metadata document lists. One vendor writes the whole list
    as a single item with commas."""
    if not isinstance(value, list):
        return ()
    listed = tuple(scope for scope in value if isinstance(scope, str))
    return tuple(listed[0].split(",")) if len(listed) == 1 else listed


def cap_scopes(found: Discovery, listed) -> Discovery:
    """``found`` asking only for the scopes in ``listed`` (a catalog
    record's own, ``connector_catalog.requested_scopes``) that the vendor also
    offers, in the record's order: in the server's resource metadata, or where
    that lists none, in the authorization server's. A vendor that publishes no
    list anywhere is asked for the record's. ``offline_access`` is added where
    it is offered: without it the account is lost when its first token ends.
    An empty ``listed`` asks for every scope the resource metadata lists.
    Raises ``ConnectRefused`` (``scopes_not_offered``, 502) when none of the
    record's is offered, before a client is chosen or registered and before
    anything is stored."""
    if not listed:
        return found
    if not found.scopes:
        # RFC 9728 makes PRM scopes_supported optional; trust the catalog's
        # declared scopes when the resource metadata omits the field.
        return replace(found, scopes=tuple(listed))
    offered = set(found.scopes)
    scopes = tuple(scope for scope in listed if scope in offered)
    if not scopes:
        raise ConnectRefused("scopes_not_offered", SCOPES_NOT_OFFERED, 502)
    if OFFLINE_ACCESS not in scopes and OFFLINE_ACCESS in (
        *found.scopes,
        *found.issuer_scopes,
    ):
        scopes = (*scopes, OFFLINE_ACCESS)
    return replace(found, scopes=scopes)


def authorization_server_metadata(issuer: str) -> dict:
    """An issuer's metadata, checked to name that issuer (for refresh and
    revocation, which start from the issuer the vault row recorded)."""
    meta = _authorization_server(issuer)
    if (meta.get("issuer") or "").rstrip("/") != issuer.rstrip("/"):
        raise _discovery("the authorization server's metadata names another issuer")
    return meta


def _discovery(message: str) -> ConnectRefused:
    return ConnectRefused("discovery_failed", message, 502)


def _protected_resource(
    server_url: str, *, deadline: float | None = None
) -> tuple[dict, bool]:
    parts = urlsplit(server_url)
    root = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    path = parts.path.rstrip("/")
    candidates = []
    if path:
        candidates.append(
            (root + "/.well-known/oauth-protected-resource" + path, False)
        )
    candidates.append((root + "/.well-known/oauth-protected-resource", True))
    busy: list[int] = []
    for url, from_root in candidates:
        body = _metadata(url, busy, deadline=deadline)
        if body is not None:
            return body, from_root
    raise _no_metadata("the server publishes no protected-resource metadata", busy)


def _authorization_server(issuer: str, *, deadline: float | None = None) -> dict:
    if not is_canonical_endpoint_url(issuer, allow_http=True, allow_query=False):
        raise _discovery("the authorization server's issuer is not a URL")
    parts = urlsplit(issuer)
    root = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    path = parts.path.rstrip("/")
    busy: list[int] = []
    for url in (
        root + "/.well-known/oauth-authorization-server" + path,
        root + "/.well-known/openid-configuration" + path,
        root + path + "/.well-known/openid-configuration",
    ):
        body = _metadata(url, busy, deadline=deadline)
        if body is not None:
            return body
    raise _no_metadata("the authorization server publishes no metadata", busy)


def _no_metadata(message: str, busy: list[int]) -> ConnectRefused:
    """Why there is no metadata: none is published, or the vendor was asked too
    often or has trouble (``busy``, its statuses) and may answer the next time."""
    if not busy:
        return _discovery(message)
    return ConnectRefused(
        "vendor_busy",
        f"The vendor did not say how to sign in (it answered {busy[-1]}). "
        "Try again in a few minutes.",
        502,
    )


def _metadata(
    url: str, busy: list[int], *, deadline: float | None = None
) -> dict | None:
    timeout = mcp_safe_fetch.DEFAULT_TIMEOUT_SECONDS
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _discovery("OAuth metadata discovery exceeded time budget")
        timeout = min(timeout, remaining)
    try:
        response = mcp_safe_fetch.fetch(url, max_bytes=METADATA_LIMIT, timeout=timeout)
    except mcp_safe_fetch.EgressRefused as refused:
        if refused.reason in ("forbidden", "not_allowed", "https_required"):
            raise ConnectRefused("discovery_refused", str(refused), 502) from None
        return None
    if response.status != 200:
        if response.status == 429 or response.status >= 500:
            busy.append(response.status)
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _resource_covers(resource: str, server_url: str, from_root: bool) -> bool:
    """Whether the resource the metadata names is the server, or (for
    metadata found at the root) the server's origin or a parent path of it."""
    if origin_of(resource) != origin_of(server_url):
        return False
    resource_path = urlsplit(resource).path.rstrip("/")
    server_path = urlsplit(server_url).path.rstrip("/")
    if resource_path == server_path:
        return True
    return not resource_path or server_path.startswith(resource_path + "/")


# --- The client ---------------------------------------------------------------


def _is_public_cimd_url(url: str) -> bool:
    """CIMD is safe only when every address for its HTTPS host is public."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or not parts.hostname:
        return False
    host = parts.hostname.rstrip(".").lower()
    private_names = {name.lstrip(".") for name in _PRIVATE_NAMES}
    if host in private_names or any(host.endswith(name) for name in _PRIVATE_NAMES):
        return False
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        return mcp_safe_fetch.classify(literal) == mcp_safe_fetch.PUBLIC
    try:
        infos = socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    addresses = {str(info[4][0]).split("%", 1)[0] for info in infos}
    return bool(addresses) and all(
        mcp_safe_fetch.classify(address) == mcp_safe_fetch.PUBLIC
        for address in addresses
    )


def choose_client(
    org: Organization, server_id: str, found: Discovery, *, hosted: bool = False
) -> connect_clients.Client:
    """The client the connect identifies itself with: the org's own or the
    platform's (``mcp_connect_clients.choose``), else our client metadata
    document where the authorization server takes one (``uses_client_document``),
    else a client it registers for us, else ``ConnectRefused``. ``hosted`` (an end user's
    sign-in): the metadata document or the registered client is the
    organization's own app's (``app_client_metadata``), never Future AGI's
    shared one."""
    refused = None
    try:
        chosen = connect_clients.choose(
            org,
            server_id,
            server_entry(org.pk, server_id) or {},
            cimd=found.cimd_supported,
            dcr=bool(found.registration_endpoint),
            auth_methods=found.auth_methods,
        )
    except ConnectorOAuthClientError as error:
        refused, chosen = (error.code, str(error)), None
    if refused is not None:
        # Raised outside the handler: nothing is chained to the refusal.
        raise ConnectRefused(refused[0], refused[1], 409)
    if chosen is not None:
        return chosen
    # From here on it is a client of Future AGI's own, or of the organization's app.
    entry = server_entry(org.pk, server_id, include_hidden=hosted) or {}
    if not _catalog_callback_app(entry)[0]:
        # A catalogue app at its own address may sign in at another vendor's.
        connector_borrowed_sign_in.refuse(str(entry.get("url") or ""), found)
    registers_at = confirmed_host(org, server_id)
    if hosted or (registers_at and has_catalog_ref_key(entry)):
        require_app_registration()
    cimd_url = (
        app_client_metadata_url(org, found.scopes, issuer_part(found))
        if hosted
        else client_metadata_url(issuer_part(found))
    )
    if uses_client_document(found, registers_at) and _is_public_cimd_url(cimd_url):
        return connect_clients.Client(
            cimd_url,
            AgentccMCPConnectState.ClientKind.CIMD,
        )
    if found.registration_endpoint:
        return _registered_client(
            found,
            bound=(org, server_id),
            spec=_app_spec(org, found) if hosted else None,
        )
    raise ConnectRefused(
        "oauth_client_unavailable",
        "the server's authorization server accepts neither a client metadata "
        "document nor client registration",
        409,
    )


def require_app_registration() -> None:
    """Refuse a catalogue app that was, or would be, set up for its vendor to get
    to know us by itself, and an end user's sign-in with the client of the
    organization's app, which vendors get to know the same way, while that is
    switched off
    (``mcp_features.app_registration_enabled``)."""
    if not mcp_features.app_registration_enabled():
        raise ConnectRefused(
            "app_registration_off",
            "On this deployment, vendors may not register Future AGI by "
            "themselves. Whoever runs it can turn that on, or an admin can set up "
            "your organization's own OAuth app.",
            409,
        )


def uses_client_document(found: Discovery, registers_at: str | None) -> bool:
    """Whether a sign-in that uses no OAuth app of the organization's names our
    client metadata document. Where a vendor cannot read it, the client is
    registered instead, if an admin confirmed where (``registers_at``). A
    server without that yes keeps the document: it may be in our network."""
    return found.cimd_supported and (
        client_document_is_public()
        or not (found.registration_endpoint and registers_at)
    )


def register_shared_client(found: Discovery) -> None:
    """Have the client registered that sign-ins with ``found`` will use, when
    they need one. For the admin's save, which names the host itself: a vendor
    that refuses us says so to the admin, not to the first person signing in."""
    if not uses_client_document(found, takes_us_by_itself(found)):
        _registered_client(found)


@dataclass(frozen=True)
class _ClientSpec:
    """Which registered client a sign-in uses: Future AGI's shared one
    (``organization`` None), or an organization's own app's, with the
    redirect URI and the metadata it is registered with."""

    redirect_uri: str
    metadata: dict
    organization: Organization | None = None

    @property
    def digest(self) -> str:
        """What a renamed app or a changed app profile changes: the
        metadata (its logo URL names the logo's digest) without its scopes (two
        of the app's servers on one issuer may ask for different ones, and
        each authorize request names its own). "" for the shared client."""
        if self.organization is None:
            return ""
        shown = {k: v for k, v in self.metadata.items() if k != "scope"}
        return _hash(json.dumps(shown, sort_keys=True, separators=(",", ":")))


def _shared_spec(found: Discovery) -> _ClientSpec:
    part = issuer_part(found)
    metadata = {k: v for k, v in client_metadata(part).items() if k != "client_id"}
    return _ClientSpec(callback_url_with(part), metadata)


def _app_spec(org, found: Discovery) -> _ClientSpec:
    part = issuer_part(found)
    return _ClientSpec(
        hosted_callback_url(part), app_client_metadata(org, found.scopes, part), org
    )


def _registered_row(found: Discovery, spec: _ClientSpec):
    """The stored rows of ``spec``'s client with ``found``'s issuer."""
    return AgentccMCPUpstreamClient.objects.filter(
        issuer=found.issuer,
        redirect_uri=spec.redirect_uri,
        app_organization=spec.organization,
    )


def registration_host(url) -> str | None:
    """The host a registration POST to ``url`` would reach; None when there is no URL."""
    return urlsplit(url).hostname if url else None


def _registration_authority(url) -> str | None:
    """The host and optional port bound by registration confirmation."""
    if not url:
        return None
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    return f"{host}:{port}" if port is not None else host


def takes_us_by_itself(found: Discovery) -> str | None:
    """Where a vendor that needs no OAuth app of the organization's gets to know
    us: the host it registers clients at, or its own when it reads our client
    metadata document from this deployment instead. None when it does neither."""
    if found.registration_endpoint:
        return _registration_authority(found.registration_endpoint)
    if found.cimd_supported and client_document_is_public():
        return _registration_authority(found.issuer)
    return None


def confirm_registration_host(org, server_id: str, found: Discovery, actor=None):
    """Record the host the admin confirmed (``takes_us_by_itself``) when saving
    the organization's setup of ``server_id`` without an OAuth app of its own."""
    AgentccMCPRegistrationHost.objects.update_or_create(
        organization=org,
        server_id=server_id,
        defaults={
            "host": takes_us_by_itself(found) or "",
            "confirmed_by": actor,
        },
    )


def confirmed_host(org, server_id: str) -> str | None:
    """Where the organization's admin confirmed that clients for ``server_id``
    are registered, or None for a server that was not set up that way."""
    return (
        AgentccMCPRegistrationHost.objects.filter(organization=org, server_id=server_id)
        .values_list("host", flat=True)
        .first()
    )


def _require_confirmed_host(org, server_id: str, found: Discovery) -> None:
    """Refuse a registration at sign-in unless the registration endpoint
    discovery returns now is on the host the admin confirmed."""
    confirmed = confirmed_host(org, server_id)
    host = _registration_authority(found.registration_endpoint)
    if not confirmed or host != confirmed:
        logger.info("mcp_connect_registration_host_refused", server_id=server_id)
        raise ConnectRefused(
            "registration_host_changed",
            f"Ask an admin to set up {_vendor_name(org, server_id)} sign-in again",
            409,
        )


def _client_of(row) -> connect_clients.Client:
    """The client a stored registration ``row`` signs in as."""
    return connect_clients.Client(
        row.client_id, AgentccMCPConnectState.ClientKind.DCR, row.client_auth
    )


def _ends_soon(row) -> bool:
    """Whether the secret of ``row``'s client may end before a sign-in that
    starts now is finished."""
    return row.secret_expires_at is not None and (
        row.secret_expires_at <= timezone.now() + CONNECT_TTL
    )


def _registered_client(
    found: Discovery, bound=None, spec=None
) -> connect_clients.Client:
    """The client registered for us with ``found``'s authorization server,
    registering one when there is none. ``bound`` is ``(org, server_id)`` at
    sign-in: Future AGI's shared client is used, and any POST sent, only for
    the host the org's admin confirmed. The admin's own save passes none (it
    confirms the host).
    ``spec`` names an organization's own app's client (``_app_spec``); none is
    Future AGI's shared one. An app's client registered under other metadata
    (the app was renamed, or its profile changed) is registered again
    (``_registered_anew``)."""
    spec = spec or _shared_spec(found)
    known = _registered_row(found, spec).first()
    if known is not None and spec.organization is not None:
        if known.metadata_digest == spec.digest and not _ends_soon(known):
            return _client_of(known)
        return _registered_anew(found, known, spec, bound)
    if bound is not None:
        # Also for a client that is there already: another organization's set-up
        # may have registered it, and its yes does not count for this one's.
        _require_confirmed_host(*bound, found)  # type: ignore[call-arg]
    if known is not None:
        if _ends_soon(known):
            return _registered_anew(found, known, spec, bound)
        return _client_of(known)
    registered = _register(found, spec.metadata)
    if not _store_registered(found, spec, registered):
        # A concurrent connect registered first: use the one stored.
        first = _registered_row(found, spec).first()
        if first is not None:
            return _client_of(first)
    return registered.client


def _store_registered(found: Discovery, spec: _ClientSpec, registered) -> bool:
    """Whether ``registered`` is now ``spec``'s stored client with ``found``'s
    authorization server; False when there is one already."""
    try:
        with transaction.atomic():
            AgentccMCPUpstreamClient.objects.create(
                issuer=found.issuer,
                redirect_uri=spec.redirect_uri,
                app_organization=spec.organization,
                metadata_digest=spec.digest,
                **registered.fields(),
            )
    except IntegrityError:
        return False
    return True


def _registered_anew(
    found: Discovery, known, spec: _ClientSpec, bound
) -> connect_clients.Client:
    """An app's client registered again under the app's current metadata, or any
    client whose secret ends, in place of ``known``: by the rule a
    re-registration follows, only to the host the admin confirmed and at most
    once per ``CLIENT_RETRY_AFTER`` (``_claim_re_registration``). Until then, or
    when the vendor does not register it, the sign-in uses the client the vendor
    already knows."""
    if bound is not None:
        try:
            _require_confirmed_host(*bound, found)  # type: ignore[call-arg]
        except ConnectRefused:
            return _client_of(known)
    claim = _claim_re_registration(found, _client_of(known), spec)
    if claim is None:
        return _client_of(known)
    action, client = claim
    if action != "register":
        return client  # type: ignore[no-any-return]
    try:
        return _registered_again(found, client.client_id, spec)
    except ConnectRefused:
        logger.info("mcp_connect_app_client_kept", issuer=found.issuer)
        return client  # type: ignore[no-any-return]


@dataclass(frozen=True)
class _Registered:
    """What a vendor answered to a registration, its secret sealed."""

    client: connect_clients.Client
    secret: Sealed | None = None
    secret_expires_at: object = None

    def fields(self) -> dict:
        """The stored row's fields that change with every registration."""
        return {
            "client_id": self.client.client_id,
            "client_auth": self.client.auth,
            "encrypted_secret": encrypt_token(self.secret.reveal())
            if self.secret is not None
            else None,
            "secret_expires_at": self.secret_expires_at,
        }


def _register(found: Discovery, metadata=None) -> _Registered:
    """The client that ``found``'s authorization server registers for us, or
    ``ConnectRefused``. ``metadata`` is the client's (``_ClientSpec``), else
    Future AGI's shared one. Stores nothing; the caller decides where it goes.
    A vendor that refuses what we say of ourselves is asked once more with less
    (``_plainer``)."""
    if metadata is None:
        metadata = _shared_spec(found).metadata
    registered, error = _registration_answer(found, metadata)
    plain = _plainer(found, metadata, error)
    if registered is None and plain is not None:
        registered, error = _registration_answer(found, plain)
    if registered is not None:
        return registered  # type: ignore[no-any-return]
    if error == "invalid_redirect_uri":
        raise ConnectRefused(
            "redirect_not_accepted",
            "The vendor does not send people back to "
            f"{metadata['redirect_uris'][0]}, so nobody could finish a sign-in "
            "there. Vendors often take public https addresses only.",
            502,
        )
    raise ConnectRefused(
        "oauth_client_unavailable",
        "The vendor did not register Future AGI as a client. Some admit only apps "
        "that they have approved: use your organization's own OAuth app.",
        502,
    )


def _plainer(found: Discovery, metadata: dict, error: str) -> dict | None:
    """``metadata`` without what the vendor's ``error`` (RFC 7591 section
    3.2.2) can be about, or None: the software statement; or else our website,
    and a public client where its metadata lists none."""
    if error in _STATEMENT_ERRORS:
        gone, method = "software_statement", "none"
    elif error == "invalid_client_metadata":
        gone = "client_uri"
        takes_public = found.auth_methods is None or "none" in found.auth_methods
        method = (
            "none"
            if takes_public
            else connect_clients.auth_method(None, found.auth_methods) or "none"
        )
    else:
        return None
    plain = {k: v for k, v in metadata.items() if k != gone}
    plain["token_endpoint_auth_method"] = method
    return plain if plain != metadata else None


def _registration_answer(found: Discovery, metadata: dict):
    """One registration POST: ``(_Registered, "")`` for a 200 or 201 with a
    client we can use, else ``(None, error)``, where ``error`` is the RFC 7591
    error code of a 400's JSON body, or "" for anything else. The answer may
    hold a secret: it leaves here sealed, and nothing here raises."""
    try:
        response = mcp_safe_fetch.fetch(
            found.registration_endpoint,
            method="POST",
            json_body=metadata,
            max_bytes=METADATA_LIMIT,
        )
        if response.status not in (200, 201, 400):
            return None, ""
        answer = response.json()
    except (mcp_safe_fetch.EgressRefused, ValueError):
        return None, ""
    if not isinstance(answer, dict):
        return None, ""
    if response.status != 400:
        return _registered_from(answer), ""
    # One vendor calls the code ``error_code``.
    error = answer.get("error") or answer.get("error_code")
    return None, error if isinstance(error, str) else ""


def _registered_from(answer: dict) -> _Registered | None:
    """The client of a registration response (RFC 7591 section 3.2.1), or None
    when it names none or wants a proof we do not have. Never raises."""
    client_id, secret = answer.get("client_id"), answer.get("client_secret")
    secret = secret if isinstance(secret, str) and secret else None
    if not isinstance(client_id, str) or not client_id:
        return None
    if len(client_id) > connect_clients.MAX_CLIENT_ID_CHARS:
        return None
    if not client_id.isprintable() or not (secret or "").isprintable():
        return None  # neither storage nor a request takes it
    # Without the field a client with a secret proves itself by HTTP Basic.
    default = connect_clients.BASIC if secret else connect_clients.NONE
    method = answer.get("token_endpoint_auth_method") or default
    kind = AgentccMCPConnectState.ClientKind.DCR
    if method == connect_clients.NONE:
        return _Registered(connect_clients.Client(client_id, kind))
    if secret is None or method not in (connect_clients.BASIC, connect_clients.POST):
        return None
    return _Registered(
        connect_clients.Client(client_id, kind, method),
        Sealed(secret),
        _secret_end(answer.get("client_secret_expires_at")),
    )


def _secret_end(value):
    """When a client secret ends, from ``client_secret_expires_at`` (seconds
    since 1970, 0 for never), or None."""
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _vendor_name(org, server_id: str) -> str:
    """What a person knows the server as, in a message about its sign-in."""
    return server_identity(org.pk, server_id).name


def _client_refused(
    found: Discovery, client: connect_clients.Client, redirect_uri: str = ""
) -> bool:
    """Whether the authorization server says it does not know ``client`` when
    asked on its authorize page. Read-only: one GET of the authorize request,
    with a throwaway state and challenge and no cookie, that follows no
    redirect. ``redirect_uri`` is the one the client is registered with
    (an app's own client's is the hosted callback), else ``callback_url()``.
    Only an RFC 6749 error code counts: ``invalid_client`` or
    ``unauthorized_client`` as the ``error`` of a JSON body on a 400 or 401,
    or of the redirect back to that redirect URI with the look's own state
    (``_look_error``). Anything else (a page whose words mention the client,
    another error code, no page, a redirect elsewhere, a server error, a
    request the egress guard refuses) says nothing about the client."""
    redirect_uri = redirect_uri or callback_url()
    response, state = _authorize_look(found, client.client_id, redirect_uri)
    return _look_error(response, state, redirect_uri) in _CLIENT_ERRORS


def _treated_as_unknown(
    found: Discovery, client: connect_clients.Client, answer, redirect_uri: str
) -> bool:
    """Whether ``answer``, the authorization server's to ``client``'s authorize
    request, is the 400 or 401 that a client nobody has gets too. Some drop a
    registered client that is not used, and say so only on a page for people.
    This is a sign and no proof: a server may refuse every look."""
    ours = _look_words(answer, client.client_id)
    if ours is None:
        return False
    nobody = str(uuid.uuid4())
    theirs = _look_words(_authorize_look(found, nobody, redirect_uri)[0], nobody)
    return bool(ours == theirs)


def _look_words(response, client_id: str):
    """What a refused look says to a person, without the client's own id; None
    for any other answer. Never raises."""
    if response is None or response.status not in (400, 401):
        return None
    text = response.content.decode("utf-8", "replace").replace(client_id, "")
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>|<[^>]*>", " ", text)
    return response.status, " ".join(text.split())


def _authorize_look(found: Discovery, client_id: str, redirect_uri: str):
    """The answer to one authorize request of ``client_id``, and the state it
    named; None when there is no answer."""
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(secrets.token_bytes(32)).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(32)
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "resource": found.resource,
    }
    if not found.resource:
        del query["resource"]
    if found.scopes:
        query["scope"] = " ".join(found.scopes)
    query.update(found.authorize_params)
    try:
        response = mcp_safe_fetch.fetch(
            _with_query(found.authorization_endpoint, query),
            max_bytes=LOOK_LIMIT,
        )
    except Exception as error:  # noqa: BLE001 - a look never blocks a sign-in
        logger.info("mcp_connect_client_look_failed", error_type=type(error).__name__)
        return None, state
    return response, state


def _look_error(response, state: str, redirect_uri: str = "") -> str | None:
    """The RFC 6749 ``error`` code an authorize look was answered with, or
    None (also without an answer): the ``error`` member of an ``application/json`` body on a 400 or
    401, or the one ``error`` parameter of a redirect to the look's redirect
    URI (``redirect_uri``, else ``callback_url()``) that carries no state but
    ``state``. Never raises."""
    try:
        if response.status in (400, 401, 422):
            kind = response.headers.get("Content-Type") or ""
            kind = kind.split(";", 1)[0].strip().lower()
            if kind != "application/json" and not kind.endswith("+json"):
                return None
            return _client_error(response)
        if response.status not in _REDIRECTS:
            return None
        to = urlsplit(response.headers.get("Location") or "")
        ours = urlsplit(redirect_uri or callback_url())
        if (to.scheme.lower(), to.netloc.lower(), to.path) != (
            ours.scheme.lower(),
            ours.netloc.lower(),
            ours.path,
        ):
            return None
        params = parse_qs(to.query)
        if params.get("state", [state]) != [state]:
            return None
        errors = params.get("error") or []
        return errors[0] if len(errors) == 1 else None
    except Exception:  # noqa: BLE001 - an unreadable answer says nothing
        return None


def _claim_re_registration(found: Discovery, client: connect_clients.Client, spec=None):
    """Whether this sign-in may register ``found``'s client again, decided
    under a lock on the stored row of ``spec``'s client (Future AGI's shared
    one, which every organization shares, when none): ``("register", client)``
    when the stored ``client`` was registered (or last claimed) longer than
    ``CLIENT_RETRY_AFTER`` ago, after setting its ``registered_at`` to now, so
    no other sign-in, in any process or organization, claims it again within
    the window; ``("replaced", client)`` when another sign-in has already stored
    another client; None otherwise (claimed within the window, or no row)."""
    spec = spec or _shared_spec(found)
    with transaction.atomic():
        row = _registered_row(found, spec).select_for_update().first()
        if row is None:
            return None
        if row.client_id != client.client_id:
            return "replaced", _client_of(row)
        now = timezone.now()
        if now - row.registered_at < CLIENT_RETRY_AFTER:
            return None
        row.registered_at = now
        row.save(update_fields=["registered_at"])
        return "register", _client_of(row)


def _registered_again(
    found: Discovery, stale_id: str, spec=None
) -> connect_clients.Client:
    """A client registered with ``found``'s authorization server in place of
    ``stale_id``, with ``spec``'s current metadata (Future AGI's shared
    client's when none), stored in the same row (the claim's)."""
    spec = spec or _shared_spec(found)
    registered = _register(found, spec.metadata)
    replaced = (
        _registered_row(found, spec)
        .filter(client_id=stale_id)
        .update(
            registered_at=timezone.now(),
            metadata_digest=spec.digest,
            **registered.fields(),
        )
    )
    if not replaced:
        # The row went meanwhile (forgotten by an operator): store this one
        # unless another sign-in already stored its own.
        _store_registered(found, spec, registered)
    return registered.client


def _client_the_vendor_knows(
    org: Organization,
    server_id: str,
    found: Discovery,
    client: connect_clients.Client,
    *,
    hosted: bool = False,
) -> connect_clients.Client:
    """``client``, or a freshly registered one when the authorization server
    says it does not know the one we registered with it (a vendor prunes
    unused clients and resets tenants), by an RFC 6749 error code
    (``_client_refused``). Only a stored dynamic client is registered again,
    through the registration endpoint of the same authorization server and
    with the same metadata, at most once per issuer in ``CLIENT_RETRY_AFTER``
    whichever organization asks (``_claim_re_registration``); the stored row
    takes the new client. ``hosted``: the dynamic client is the organization's
    own app's (``choose_client``), looked at and registered again with its
    own redirect URI, metadata and row. This is the registration the admin
    confirmed when saving the app (``connector_mcp_oauth_app.configure``),
    sent only to the host confirmed: no new capability, so no second
    confirmation. The organization's own OAuth app is never replaced; the
    person is told it is not recognised."""
    if client.kind not in (
        AgentccMCPConnectState.ClientKind.DCR,
        connect_clients.ORG,
    ):
        return client
    redirect_uri = _redirect_for(client, found, hosted=hosted)
    answer, state = _authorize_look(found, client.client_id, redirect_uri)
    if _look_error(answer, state, redirect_uri) not in _CLIENT_ERRORS:
        if client.kind == connect_clients.ORG or not _treated_as_unknown(
            found, client, answer, redirect_uri
        ):
            return client
        spec = _app_spec(org, found) if hosted else _shared_spec(found)
        known = _registered_row(found, spec).first()
        # Not certain, so nothing here keeps a person from the vendor's page, and
        # no account that is connected is put at risk: one of a client with a
        # secret cannot be refreshed once another client takes its place.
        if known is None or known.encrypted_secret:
            return client
        return _registered_anew(found, known, spec, (org, server_id))
    name = _vendor_name(org, server_id)
    if client.kind == connect_clients.ORG:
        raise ConnectRefused(
            "org_oauth_app_refused",
            f"{name} no longer recognises your organization's OAuth app. "
            "Check its client ID and secret in OAuth app setup.",
            409,
        )
    refused = ConnectRefused(
        "oauth_client_refused",
        f"{name} is not accepting this sign-in right now. Try again in a few minutes.",
        409,
    )
    spec = _app_spec(org, found) if hosted else _shared_spec(found)
    # Before the claim: a refusal keeps the window for the day the confirmed
    # host answers again.
    _require_confirmed_host(org, server_id, found)
    claim = _claim_re_registration(found, client, spec)
    if claim is None:
        raise refused
    action, fresh = claim
    if action == "register":
        fresh = _registered_again(found, fresh.client_id, spec)
        logger.info("mcp_connect_client_registered_again", server_id=server_id)
    if _client_refused(found, fresh, spec.redirect_uri):
        raise refused
    return fresh  # type: ignore[no-any-return]


# --- Start ---------------------------------------------------------------------


def cookie_name(state: str) -> str:
    return COOKIE_PREFIX + _hash(state)[:16]


def start(
    org: Organization,
    user: User,
    server_id: str,
    binding: str | None = None,
    mode: str = shared_account.USER,
    *,
    individual_authenticated: bool = False,
) -> StartResult:
    """Begin a connect for ``user``'s own account on ``server_id``, or, with
    ``mode`` ``shared``, for the organization's one account (an Owner or Admin
    only). Raises ``ConnectRefused`` before anything is stored or fetched when
    the binding, the membership or role, or the server is wrong."""
    if not individual_authenticated or not is_member(user, org):
        raise ConnectRefused(
            "individual_required", "an authenticated individual is required", 403
        )
    if mcp_features.hidden_server(org.pk, server_id):
        raise ConnectRefused("not_found", "Not found.", 404)
    if mode not in shared_account.MODES:
        raise ConnectRefused("invalid_mode", "mode is user or shared")
    _require_usable_sign_in()
    from agentcc.services import microsoft_connect_gate as microsoft

    entry = server_entry(org.pk, server_id, include_hidden=True)
    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    if not microsoft.platform_allowed(entry, server_id=server_id):
        # No discovery, state or platform credential read before the org-only
        # requirement, including shared, non-pilot and WorkIQ providers.
        if mode == shared_account.SHARED and not shared_account.is_admin(user, org):
            _shared_start(org, user, server_id, binding)  # retain its authority check
        try:
            connect_clients.choose(
                org, server_id, entry or {}, cimd=False, dcr=False, auth_methods=None
            )
        except ConnectorOAuthClientError as refused:
            raise ConnectRefused(refused.code, str(refused), 409) from None
    shared_generation = None
    if mode == shared_account.SHARED:
        server_url = _shared_start(org, user, server_id, binding)
        # Linearize the shared start before discovery/client I/O. A Disconnect
        # during that work must not let this older start join the new generation.
        with transaction.atomic():
            lock_org(org.pk)
            shared_generation = mcp_oauth_cancellation.current_shared(org.pk, server_id)
    else:
        server_url = _user_start(org, user, server_id, binding)
    found, client, org_only, redirect_uri = _sign_in_client(
        org, server_id, entry, server_url, shared=mode == shared_account.SHARED
    )
    return _begin(
        org,
        user,
        server_id,
        server_url,
        found,
        client,
        mode,
        org_only=org_only,
        shared_generation=shared_generation,
        redirect_uri=redirect_uri,
        console_entry=entry,
    )


def _require_usable_sign_in() -> None:
    """Refuse a sign-in that this deployment could not use or finish. Both show
    only after the person has agreed at the vendor, who then holds a grant that
    nobody can use."""
    if internal_secret() is None:
        raise ConnectRefused(
            "per_user_channel_off",
            "The gateway of this deployment cannot use signed-in accounts yet. "
            "Whoever runs it has to finish that part of its set-up first.",
            409,
        )
    parts = urlsplit(callback_url())
    if parts.scheme != "https" and not _is_loopback(parts.hostname):
        # The browser that started is known by a Secure cookie, which it sends
        # back over https or to its own machine only.
        raise ConnectRefused(
            "callback_needs_https",
            f"The sign-in would come back to {parts.scheme}://{parts.netloc}, and a "
            "browser finishes it over https only. Whoever runs this deployment "
            "has to give it an https address first.",
            409,
        )


def _is_loopback(host: str | None) -> bool:
    if host == "localhost" or (host or "").endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _redirect_for(
    client: connect_clients.Client, found: Discovery, *, hosted: bool
) -> str:
    """The redirect URI a sign-in with ``client`` names: for our metadata
    document or a registered client, the one it gives ``found``'s authorization
    server (``issuer_part``), or the hosted callback for an organization's own
    app's client (an end user's sign-in); ``callback_url()`` for every other
    client."""
    if client.kind not in (
        AgentccMCPConnectState.ClientKind.CIMD,
        AgentccMCPConnectState.ClientKind.DCR,
    ):
        return callback_url()
    part = issuer_part(found)
    return hosted_callback_url(part) if hosted else callback_url_with(part)


def _sign_in_client(
    org, server_id, entry, server_url, *, shared: bool, hosted: bool = False
):
    """Discover authorization server and choose client for ``server_url``.
    Every sign-in starts here, so an app that is held back is refused here,
    and one from the catalogue asks for no more than its record lists."""
    from agentcc.services import microsoft_connect_gate as microsoft
    from agentcc.services.connector_catalog import requested_scopes

    if connector_k2.held_back(entry):
        raise ConnectRefused(
            connector_k2.SIGN_IN_NOT_SERVED, "catalogue sign-in is not served", 409
        )
    try:
        connect_clients.preflight_identity(org, server_id, entry)
    except ConnectorOAuthClientError as refused:
        raise ConnectRefused(refused.code, str(refused), 409) from None
    # K2 only owns the sign-in path when the gateway explicitly serves this
    # catalogue provider. Unsupported catalogue apps must continue through the
    # org-app/discovery paths instead of returning sign_in_not_served.
    if connector_k2.gateway_serves(entry):
        pilot_result = connector_k2.sign_in(org, server_id, entry)
        if pilot_result is not None:
            found, client = pilot_result
            return found, client, client.kind == connect_clients.ORG, callback_url()
    try:
        org_app_result = connector_org_app_oauth.resolve_org_app_sign_in(
            org, server_id, entry
        )
    except connector_oauth_discovery.ConnectRefused as refused:
        raise ConnectRefused(refused.code, str(refused), refused.status) from None
    if org_app_result is not None:
        found, client_ref = org_app_result
        client = connect_clients.Client(
            client_ref.client_id,
            connect_clients.ORG,
            connect_clients.auth_method(None, found.auth_methods)
            or connect_clients.POST,
        )
        return found, client, True, callback_url()
    found = cap_scopes(discover(server_url), requested_scopes(entry or {}))
    microsoft.require_microsoft_connect_enabled(
        entry, server_id=server_id, issuer=found.issuer
    )
    client = choose_client(org, server_id, found, hosted=hosted)
    client = _client_the_vendor_knows(org, server_id, found, client, hosted=hosted)
    redirect_uri = _redirect_for(client, found, hosted=hosted)
    return found, client, False, redirect_uri


def end_user_uses_app_client(org: Organization, server_id: str) -> bool:
    """If sign-in succeeds, can it only use the app's CIMD/DCR identity?

    A page load must not contact the vendor. Declared sign-ins always use a
    pre-registered client. Otherwise reuse the POST's local client-selection
    rule: discovery can disallow public registration, but cannot turn either
    public method into a confidential client.
    """
    entry = server_entry(org.pk, server_id) or {}
    if connector_k2.pilot(
        entry
    ) is not None or connector_org_app_oauth.is_org_app_server(entry):
        return False
    try:
        return (
            connect_clients.choose(
                org, server_id, entry, cimd=True, dcr=True, auth_methods=None
            )
            is None
        )
    except ConnectorOAuthClientError:
        return False


def start_end_user(org: Organization, link) -> StartResult:
    """Begin a connect for the end user of ``link`` (an opened, confirmed
    hosted connect link), the same connect as a person's: discovery, client
    choice and the callback are shared, the principal differs. The caller has
    checked the link and its browser. Raises ``ConnectRefused`` before
    anything is stored when the server is no longer connectable."""
    from agentcc.services import microsoft_connect_gate as microsoft

    server_id = link.server_id
    if mcp_features.hidden_server(org.pk, server_id):
        raise ConnectRefused("not_found", "Not found.", 404)
    _require_usable_sign_in()
    entry = server_entry(org.pk, server_id, include_hidden=True)
    microsoft.require_microsoft_connect_enabled(entry, server_id=server_id)
    if not microsoft.platform_allowed(entry, server_id=server_id):
        try:
            connect_clients.choose(
                org, server_id, entry or {}, cimd=False, dcr=False, auth_methods=None
            )
        except ConnectorOAuthClientError as refused:
            raise ConnectRefused(refused.code, str(refused), 409) from None
    server_url = per_user_server_url(org.pk, server_id)
    found, client, org_only, redirect_uri = _sign_in_client(
        org, server_id, entry, server_url, shared=False, hosted=True
    )
    return _begin(
        org,
        None,
        server_id,
        server_url,
        found,
        client,
        AgentccMCPConnectState.Mode.END_USER,
        org_only=org_only,
        end_user=link.end_user,
        link=link,
        redirect_uri=redirect_uri,
    )


def _shared_start(org, user, server_id: str, binding) -> str:
    if binding is not None:
        raise ConnectRefused(
            "binding_not_shared",
            "a connect link names a person; the organization'''s account is "
            "signed in without one",
        )
    if not shared_account.is_admin(user, org):
        raise ConnectRefused(
            "not_admin",
            "only an Owner or Admin signs in the organization'''s account",
            403,
        )
    return shared_oauth_server_url(org.pk, server_id)


def _user_start(org, user, server_id: str, binding) -> str:
    if binding is not None:
        bound = open_binding(binding)
        if bound is None:
            raise ConnectRefused(
                "binding_invalid", "the connect link is not valid or has expired", 403
            )
        if (bound["org_id"], bound["server_id"], bound["user_id"]) != (
            str(org.pk),
            server_id,
            str(user.pk),
        ):
            raise ConnectRefused(
                "binding_mismatch", "the connect link was made for someone else", 403
            )
    if not is_member(user, org):
        raise ConnectRefused("not_member", "not a member of this organization", 403)
    from agentcc.services import mcp_connection_cleanup as cleanup

    own = AgentccMCPCredential.objects.filter(
        organization=org,
        user=user,
        server_id=server_id,
        scope=Scope.USER,
        kind=Kind.OAUTH,
    )
    if own.filter(gateway_purge_pending=True).exists():
        # Removing a server leaves each person's cleanup outstanding, and only
        # shared cleanup is retried on a schedule: retry this person's own
        # first, as their Disconnect does. Reached outside any transaction or
        # lock, so finish() takes the identity lock alone and has released it
        # before _begin takes the org lock.
        cleanup.finish(
            org,
            list(own.filter(status=Status.REVOKED).filter(cleanup.UNFINISHED)),
            user.pk,
        )
    if own.filter(gateway_purge_pending=True).exists():
        raise ConnectRefused(
            "cleanup_pending", "retry disconnect cleanup before connecting again", 409
        )
    return per_user_server_url(org.pk, server_id)


@transaction.atomic
def _begin(
    org,
    user,
    server_id,
    server_url,
    found,
    client,
    mode,
    *,
    org_only=False,
    shared_generation=None,
    end_user=None,
    link=None,
    redirect_uri=None,
    console_entry=None,
) -> StartResult:
    """Store the connect row and answer the authorize URL. The row keeps the
    redirect URI the authorize request names (``redirect_uri``, else
    ``callback_url()``), and the code is exchanged with that one."""
    # State creation, Disconnect and publication use the same org authority.
    lock_org(org.pk)
    if mode == AgentccMCPConnectState.Mode.END_USER:
        generation = 0
    elif mode == shared_account.USER:
        generation = mcp_oauth_cancellation.current(org.pk, user.pk, server_id)
    else:
        generation = mcp_oauth_cancellation.current_shared(org.pk, server_id)
        if shared_generation != generation:
            raise ConnectRefused(
                "connect_cancelled", "Disconnect cancelled this sign-in", 409
            )
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    cookie = secrets.token_urlsafe(32)
    if mode != AgentccMCPConnectState.Mode.END_USER:
        current = server_entry(org.pk, server_id)
        if current is None or console_entry is None:
            raise ConnectRefused("server_changed", "sign-in setup changed", 409)
        server_binding = _console_server_binding(current)
        if (
            console_entry.get("url") != server_url
            or _console_server_binding(console_entry) != server_binding
        ):
            raise ConnectRefused("server_changed", "sign-in setup changed", 409)
        app_id, _ = _catalog_callback_app(current)
        # The stored hash authenticates the nonce and start binding together.
        # The browser cannot substitute a server binding or app without it.
        cookie = f"{cookie}.{server_binding}.{app_id}"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    now = timezone.now()
    if end_user is None:
        AgentccMCPConnectState.objects.filter(
            organization=org, user=user, expires_at__lt=now
        ).delete()
    else:
        # One connect in flight per link: a Continue pressed again replaces it.
        AgentccMCPConnectState.objects.filter(link=link).delete()
        AgentccMCPConnectState.objects.filter(
            organization=org, end_user=end_user, expires_at__lt=now
        ).delete()
    row = AgentccMCPConnectState.objects.create(
        organization=org,
        user=user,
        end_user=end_user,
        link=link,
        server_id=server_id,
        state_hash=_hash(state),
        cookie_hash=_hash(cookie),
        individual_authenticated=end_user is None,
        cancellation_generation=generation,
        encrypted_verifier=encrypt_token(verifier),
        issuer=found.issuer,
        token_endpoint=found.token_endpoint,
        client_id=client.client_id,
        client_kind=client.kind,
        client_auth=client.auth,
        org_only=org_only,
        resource=found.resource,
        redirect_uri=redirect_uri or callback_url(),
        origin=origin_of(server_url),
        scopes=list(found.scopes),
        iss_required=found.iss_required,
        mode=mode,
        expires_at=now + CONNECT_TTL,
    )
    query = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": row.redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "resource": found.resource,
    }
    if not found.resource:
        del query["resource"]  # a declared OAuth 2 server (K2) names no resource
    if found.scopes:
        query["scope"] = " ".join(found.scopes)
    query.update(found.authorize_params)
    logger.info(
        "mcp_connect_started",
        org_id=str(org.pk),
        user_id=str(user.pk) if user is not None else "",
        end_user_id=str(end_user.pk) if end_user is not None else "",
        server_id=server_id,
        connect_id=str(row.pk),
        client_kind=client.kind,
        mode=mode,
    )
    return StartResult(
        authorize_url=_with_query(found.authorization_endpoint, query),
        cookie_name=cookie_name(state),
        cookie_value=cookie,
        max_age=int(CONNECT_TTL.total_seconds()),
        connect_id=str(row.pk),
    )


# --- Callback ------------------------------------------------------------------


def callback_hidden(state) -> bool:
    """An in-flight callback cannot complete a sub-feature switched OFF."""
    if mcp_features.enabled(mcp_features.K2_APPS):
        return False
    if not isinstance(state, str) or not state or len(state) > 4096:
        return False
    row = (
        AgentccMCPConnectState.objects.filter(state_hash=_hash(state))
        .only("organization_id", "server_id")
        .first()
    )
    return row is not None and mcp_features.hidden_server(
        row.organization_id, row.server_id
    )


def complete(params, cookies, part: str = "") -> CompleteResult:
    """Finish a connect from the query and browser cookies, single-use. ``part``
    is the ``issuer_part`` of the address the answer came to.

    Shared callbacks retain an unreachable state row through exchange as an
    additional fence (including for older workers). Publication also checks the
    durable shared generation; neither fence holds the org lock over exchange.
    """
    state = params.get("state")
    if not isinstance(state, str) or not state:
        return CompleteResult(False, "invalid_state")
    name = cookie_name(state)
    with transaction.atomic():
        row = (
            AgentccMCPConnectState.objects.select_for_update()
            .filter(state_hash=_hash(state))
            .first()
        )
        if row is not None:
            from agentcc.services import microsoft_connect_gate as microsoft

            microsoft.require_microsoft_connect_enabled(
                server_entry(row.organization_id, row.server_id, include_hidden=True),
                server_id=row.server_id,
                issuer=row.issuer,
            )
            if row.mode == shared_account.SHARED:
                # Consume the public lookup immediately, but retain the row as
                # a cancellation fence while provider I/O runs. Disconnect
                # deletes it, including callbacks already exchanging a code.
                row.state_hash = _hash(secrets.token_urlsafe(32))
                row.save(update_fields=["state_hash"])
            else:
                row.delete()
    if row is None:
        return CompleteResult(False, "invalid_state", cookie_name=name)
    try:
        return _complete_consumed(row, params, cookies, name, part)  # type: ignore[no-any-return]
    finally:
        if row.mode == shared_account.SHARED:
            AgentccMCPConnectState.objects.filter(pk=row.pk).delete()


def _complete_consumed(row, params, cookies, name, part):
    if row.mode == AgentccMCPConnectState.Mode.END_USER:
        organization = row.organization
        identity = server_identity(row.organization_id, row.server_id)
        done = _result_for(
            row.server_id,
            name,
            end_user_org=organization.display_name or organization.name,
            return_to=_end_user_return(row),
            end_user_server=identity.name,
            end_user_icon=identity.icon,
        )
    else:
        done = _result_for(row.server_id, name)
    if timezone.now() >= row.expires_at:
        return done(False, "expired")
    cookie = cookies.get(name)
    if not isinstance(cookie, str) or not hmac.compare_digest(
        _hash(cookie), row.cookie_hash
    ):
        return done(False, "browser_mismatch")
    hosted = row.mode == AgentccMCPConnectState.Mode.END_USER
    if not hosted:
        if (refusal := _console_callback_refusal(row)) is not None:
            return done(False, refusal)
        _, _, snapshot = cookie.partition(".")
        server_binding, _, bound_app_id = snapshot.partition(".")
        result_for = done

        def done(ok, reason, *, stored=False):
            entry = _console_attempt_entry(row, server_binding, mode=row.mode)
            if stored and entry is None:
                return result_for(False, "server_changed")
            app_id, app_name = _catalog_callback_app(entry)
            if app_id != bound_app_id:
                app_id, app_name = "", ""
            return replace(
                result_for(ok, reason),
                stored=stored,
                app_id=app_id,
                app_name=app_name,
                account_mode=row.mode,
                server_host=(host_of(entry.get("url")) or "") if entry else "",
            )

    if part != _part_of(row.redirect_uri):
        # This sign-in's vendor was given another address.
        return done(False, "issuer_mismatch")
    if params.get("error") in _CLIENT_ERRORS:
        return done(False, "client_refused")
    if not hosted and params.get("error") == "access_denied":
        return done(False, "access_denied")
    if params.get("error"):
        if hosted:
            return done(False, "denied", end_user_retry=_end_user_retry(row, cookies))
        return done(False, "denied")
    iss = params.get("iss")
    if (row.iss_required and not iss) or (
        iss and iss.rstrip("/") != row.issuer.rstrip("/")
    ):
        return done(False, "issuer_mismatch")
    code = params.get("code")
    if not isinstance(code, str) or not code:
        return done(False, "invalid_response")
    org, user = row.organization, row.user
    if hosted:
        return _complete_end_user(row, code, done)
    is_shared = row.mode == shared_account.SHARED
    if _console_attempt_entry(row, server_binding, mode=row.mode) is None:
        return result_for(False, "server_changed")
    tokens, reason = _exchange_code(row, code, org)
    # The vendor round trip does not hold the org lock; authorization may have
    # changed since it began. Do not attribute a save or disclose an app then.
    if (refusal := _console_callback_refusal(row)) is not None:
        return result_for(False, refusal)
    if tokens is None:
        return done(False, reason)
    if is_shared:
        try:
            credential, reason = _store_shared(row, tokens)
        except DatabaseError:
            return result_for(False, "storage_unknown")
        if credential is None:
            return done(False, reason)
        gateway_credentials.purge(str(org.pk), row.server_id, None)
        if reason:
            return done(False, reason, stored=True)
    else:
        try:
            credential = _store_tokens(row, tokens, server_binding=server_binding)
        except DatabaseError:
            return result_for(False, "storage_unknown")
        except ConnectRefused as refused:
            if refused.code == "server_changed":
                return result_for(False, refused.code)
            return done(False, refused.code)
        if credential.gateway_purge_pending:
            return done(False, "cleanup_pending", stored=True)
    if internal_secret() is None:
        # Both scopes need the internal token channel. The stored grant
        # cannot be used by the gateway on this deployment without it.
        logger.warning(
            "mcp_connect_channel_off",
            org_id=str(org.pk),
            server_id=row.server_id,
            mode=row.mode,
        )
        return done(False, "gateway_unreachable", stored=True)
    logger.info(
        "mcp_connect_completed",
        org_id=str(org.pk),
        user_id=str(user.pk),
        server_id=row.server_id,
        credential_id=str(credential.pk),
        version=credential.version,
        mode=row.mode,
    )
    return done(True, "connected", stored=True)


def _console_callback_refusal(row) -> str | None:
    if not row.individual_authenticated:
        return "individual_required"
    if not is_member(row.user, row.organization):
        return "not_member"
    if row.mode == shared_account.SHARED and not shared_account.is_admin(
        row.user, row.organization
    ):
        return "not_admin"
    return None


def _console_server_binding(entry) -> str:
    """Bind the attempt to its configured route and catalog provider."""
    credential = entry.get("credential")
    credential = credential if isinstance(credential, dict) else {}
    return _hash(
        json.dumps(
            [
                entry.get("url"),
                entry.get("transport"),
                connector_catalog_ref(entry),
                credential.get("mode"),
                credential.get("kind"),
            ],
            sort_keys=True,
        )
    )


def _console_attempt_entry(
    row, server_binding: str | None, *, mode: str
) -> dict | None:
    entry = server_entry(row.organization_id, row.server_id)
    if entry is None or origin_of(entry.get("url")) != row.origin:
        return None
    if server_binding is not None and _console_server_binding(entry) != server_binding:
        return None
    if mode == shared_account.SHARED:
        return entry if shared_account.is_shared_oauth(entry) else None
    credential = entry.get("credential")
    if not isinstance(credential, dict) or credential.get("mode") != PER_USER:
        return None
    return entry


def _catalog_callback_app(entry) -> tuple[str, str]:
    """The catalogue's id and name of the app, for the way back to its page and
    the words on the way. ("", "") without one, and for a server that was moved
    away from the catalogue's address: the server's own id is never used."""
    app, record = _catalog_record(entry) if isinstance(entry, dict) else (None, None)
    if app is None or not _on_catalog_host(entry, record):
        return "", ""
    app_id, name = app.get("id"), app.get("name")
    if not isinstance(app_id, str) or not isinstance(name, str):
        return "", ""
    return app_id, name.strip()


def _store_shared(row: AgentccMCPConnectState, tokens: _Tokens):
    """Return the saved credential and any known sync blocker, or
    ``(None, reason)`` if the grant was not published."""
    from agentcc.services.config_push import OrgConfigRejected
    from agentcc.services.mcp_credentials import MCPCredentialError

    failed = None
    try:
        credential, gateway_synced = shared_account.store(row, tokens)
    except shared_account.ConnectCancelled:
        return None, "connect_cancelled"
    except (shared_account.ServerChanged, OrgConfigRejected, MCPCredentialError) as e:
        failed = type(e).__name__
    if failed is not None:
        logger.warning(
            "mcp_connect_shared_not_stored", server_id=row.server_id, error_type=failed
        )
        return None, "server_changed"
    return credential, "" if gateway_synced else "gateway_unreachable"


def _complete_end_user(row, code, done):
    """An end user's callback: the developer's backend must have confirmed
    the connection, and the link connects once. The link is spent before the
    code is exchanged, so a failed exchange needs a new link, never a replay."""
    org, link = row.organization, row.link
    now = timezone.now()
    if (
        link is None
        or link.end_user_id != row.end_user_id
        or link.organization_id != row.organization_id
        or link.server_id != row.server_id
        or link.expires_at <= now
    ):
        return done(False, "expired")
    if link.confirmed_at is None:
        return done(False, "confirm_required")
    try:
        url = per_user_server_url(org.pk, row.server_id)
    except ConnectRefused:
        return done(False, "server_changed")
    if origin_of(url) != row.origin:
        return done(False, "server_changed")
    spent = (
        type(link)
        .objects.filter(
            pk=link.pk, completed_at__isnull=True, confirmed_at__isnull=False
        )
        .update(completed_at=now)
    )
    if spent != 1:
        return done(False, "invalid_state")
    tokens, reason = _exchange_code(row, code, org)
    if tokens is None:
        return done(False, reason)
    credential = _store_end_user_tokens(row, tokens)
    account = _end_user_account(tokens, row)
    gateway_credentials.purge(
        str(org.pk),
        row.server_id,
        None,
        end_user_id=row.end_user.external_user_id,
    )
    logger.info(
        "mcp_connect_completed",
        org_id=str(org.pk),
        end_user_id=str(row.end_user_id),
        server_id=row.server_id,
        credential_id=str(credential.pk),
        version=credential.version,
        mode=row.mode,
    )
    return done(True, "connected", end_user_account=account)


def _end_user_account(tokens: _Tokens, row) -> str:
    """The end user's account at the vendor, masked (``mask_account``), from
    the ID token the token response carried, or "". Never raises."""
    if tokens.id_token is None:
        return ""
    try:
        claims = _id_token_claims(tokens.id_token.reveal())
        if claims is None:
            return ""
        iss, aud = claims.get("iss"), claims.get("aud")
        audience = aud if isinstance(aud, list) else [aud]
        if (
            not isinstance(iss, str)
            or iss.rstrip("/") != row.issuer.rstrip("/")
            or row.client_id not in audience
        ):
            return ""
        for name in ("email", "preferred_username"):
            value = claims.get(name)
            if isinstance(value, str) and value:
                return mask_account(value)
    except Exception:  # noqa: BLE001 - a page never fails for a display hint
        return ""
    return ""


def _id_token_claims(token) -> dict | None:
    """The payload of a compact JWT, unverified, or None when it is not one."""
    if not isinstance(token, str) or len(token) > MAX_ID_TOKEN_CHARS:
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        claims = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return claims if isinstance(claims, dict) else None


def _end_user_retry(row, cookies) -> str:
    """Where an end user who declined at the vendor may try again: the hosted
    continue page's path while their link can still go on there, else ""."""
    if row.mode != AgentccMCPConnectState.Mode.END_USER or row.link_id is None:
        return ""
    from agentcc.services import hosted_connect  # noqa: PLC0415 - imports this module

    try:
        link = hosted_connect.continue_link(row.organization_id, row.link_id, cookies)
        return reverse(
            "agentcc-hosted-connect-continue",
            kwargs={"org_id": str(link.organization_id), "link_id": str(link.pk)},
        )
    except (hosted_connect.LinkInvalid, NoReverseMatch):
        return ""


def _store_end_user_tokens(row, tokens: _Tokens) -> AgentccMCPCredential:
    """Store the end user's grant as a vault row with scope ``end_user`` (user
    NULL), replacing its current one for this server."""
    fields = {
        "kind": Kind.OAUTH,
        "header_name": "",
        "encrypted_secret": encrypt_token(tokens.access.reveal()),
        "encrypted_refresh": encrypt_token(tokens.refresh.reveal())
        if tokens.refresh
        else None,
        "token_expires_at": tokens.expires_at,
        "oauth_issuer": row.issuer,
        "oauth_client_id": row.client_id,
        "oauth_resource": row.resource,
        "oauth_org_only": row.org_only,
        "scopes": list(tokens.scopes or row.scopes),
        "origin": row.origin,
    }
    with transaction.atomic():
        lock_org(row.organization_id)
        current = (
            AgentccMCPCredential.objects.select_for_update()
            .filter(
                organization_id=row.organization_id,
                server_id=row.server_id,
                scope=Scope.END_USER,
                end_user_id=row.end_user_id,
                account_label="",
                status=Status.ACTIVE,
            )
            .first()
        )
        if current is not None:
            for name, value in fields.items():
                setattr(current, name, value)
            current.version += 1
            current.rotated_at = timezone.now()
            current.save(update_fields=[*fields, "version", "rotated_at"])
            return current
        return AgentccMCPCredential.objects.create(
            organization_id=row.organization_id,
            server_id=row.server_id,
            scope=Scope.END_USER,
            end_user_id=row.end_user_id,
            status=Status.ACTIVE,
            **fields,
        )


def _end_user_return(row) -> str:
    """Where the end user's app wants them back (``hosted_connect.
    app_return_url``): "" when none is registered."""
    from agentcc.services import hosted_connect  # noqa: PLC0415 - imports this module

    return hosted_connect.app_return_url(row.link)


def _result_for(
    server_id: str,
    name: str,
    end_user_org: str = "",
    return_to: str = "",
    end_user_server: str = "",
    end_user_icon: dict | None = None,
):
    def done(
        ok: bool, reason: str, *, end_user_account="", end_user_retry=""
    ) -> CompleteResult:
        if not ok:
            logger.warning("mcp_connect_refused", server_id=server_id, reason=reason)
        return CompleteResult(
            ok,
            reason,
            server_id=server_id,
            cookie_name=name,
            end_user_org=end_user_org,
            return_to=return_to,
            end_user_server=end_user_server,
            end_user_icon=end_user_icon,
            end_user_account=end_user_account,
            end_user_retry=end_user_retry,
        )

    return done


def _exchange_code(row: AgentccMCPConnectState, code: str, org: Organization):
    """``(_Tokens, "")`` or ``(None, reason)``; never raises. A confidential
    client is resolved again here, and the code is exchanged only while it is
    the client the start chose (``client_changed`` otherwise)."""
    from agentcc.services.microsoft_client_identity import deny_if_excluded

    try:
        deny_if_excluded(row.client_id, origins=(row.token_endpoint, row.resource))
    except ConnectorOAuthClientError:
        return None, "client_changed"
    client = connect_clients.Client(row.client_id, row.client_kind, row.client_auth)
    ref = None
    own_token_type = False
    if client.confidential:
        entry = server_entry(org.pk, row.server_id) or {}
        org_only = bool(row.org_only)
        own_token_type = bool(
            row.org_only and connector_org_app_oauth.is_org_app_server(entry)
        )
        try:
            issued, ref = connect_clients.issuing(
                org,
                row.server_id,
                entry,
                row.client_id,
                org_only=org_only,
                issuer=row.issuer,
            )
        except ConnectorOAuthClientError:
            return None, "client_changed"
        if issued.kind != client.kind or (
            org_only and issued.kind != connect_clients.ORG
        ):
            return None, "client_changed"
    try:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": row.redirect_uri,
            "code_verifier": decrypt_token(row.encrypted_verifier),
            "resource": row.resource,
        }
        if not row.resource:
            del form["resource"]
    except Exception as error:  # noqa: BLE001 - boundary exception handling
        logger.warning("mcp_connect_exchange_failed", error_type=type(error).__name__)
        return None, "exchange_failed"
    response = connect_clients.post(
        row.token_endpoint, form, client, ref, max_bytes=METADATA_LIMIT
    )
    if response is None:
        return None, "exchange_failed"
    tokens = parse_token_response(response, any_token_type=own_token_type)
    if tokens is None:
        if _client_error(response) in _CLIENT_ERRORS:
            return None, "client_refused"
        return None, "exchange_failed"
    return tokens, ""


def _client_error(response) -> str | None:
    """The ``error`` of a failed token response, or None."""
    try:
        body = response.json()
    except (ValueError, AttributeError, TypeError):
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, str):
        return error
    message = str(body.get("message") or body.get("error_description") or "").lower()
    if any(
        phrase in message
        for phrase in ("unrecognized client_id", "unknown client", "invalid client_id")
    ):
        return "invalid_client"
    return None


def parse_token_response(response, *, any_token_type=False) -> "_Tokens | None":
    """The tokens of a 200 token response (RFC 6749 5.1), sealed; None for
    anything else. Never raises. The token type is Bearer, or with
    ``any_token_type`` any non-empty one: a server that signs in only with the
    organization's own OAuth app (``connector_org_app_oauth``) may name its
    own (Slack's user token method answers ``user``), and the gateway presents
    the token as a bearer token either way."""
    try:
        if response.status != 200:
            return None
        body = response.json()
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            return None
        token_type = body.get("token_type")
        if not isinstance(token_type, str) or not (
            token_type.lower() == "bearer" or (any_token_type and token_type.strip())
        ):
            return None
        refresh = body.get("refresh_token")
        expires_in = body.get("expires_in")
        expires_at = None
        if isinstance(expires_in, int | float) and not isinstance(expires_in, bool):
            expires_at = timezone.now() + timedelta(seconds=max(0, int(expires_in)))
        scope = body.get("scope")
        id_token = body.get("id_token")
        return _Tokens(
            access=Sealed(access),
            refresh=Sealed(refresh) if isinstance(refresh, str) and refresh else None,
            expires_at=expires_at,
            scopes=tuple(scope.split()) if isinstance(scope, str) else (),
            id_token=Sealed(id_token)
            if isinstance(id_token, str) and id_token
            else None,
        )
    except Exception:  # noqa: BLE001 - boundary exception handling
        return None


def _store_tokens(
    row: AgentccMCPConnectState, tokens: _Tokens, *, server_binding: str | None = None
) -> AgentccMCPCredential:
    """Recheck cancellation and the server before publishing under the org lock."""
    fields = {
        "kind": Kind.OAUTH,
        "header_name": "",
        "encrypted_secret": encrypt_token(tokens.access.reveal()),
        "encrypted_refresh": encrypt_token(tokens.refresh.reveal())
        if tokens.refresh
        else None,
        "token_expires_at": tokens.expires_at,
        "oauth_issuer": row.issuer,
        "oauth_client_id": row.client_id,
        "oauth_resource": row.resource,
        "oauth_org_only": row.org_only,
        "scopes": list(tokens.scopes or row.scopes),
        "origin": row.origin,
    }
    with transaction.atomic():
        lock_org(row.organization_id)
        lock_identity(row.organization_id, row.user_id, row.server_id)
        generation = mcp_oauth_cancellation.current(
            row.organization_id, row.user_id, row.server_id
        )
        if row.cancellation_generation == generation:
            if (
                _console_attempt_entry(row, server_binding, mode=shared_account.USER)
                is None
            ):
                raise ConnectRefused("server_changed", "sign-in setup changed", 409)
            return _store_current_tokens(row, fields)  # type: ignore[no-any-return]
        discarded = mcp_oauth_cancellation.retain_cancelled(row, fields)
    # Persist the retry obligation before vendor I/O or raising the refusal.
    # A discarded grant must never evict or overwrite a later valid sign-in.
    mcp_oauth_cancellation.finish_cancelled(discarded)
    raise ConnectRefused("connect_cancelled", "Disconnect cancelled this sign-in", 409)


def _store_current_tokens(row, fields):
    """Caller holds org and identity locks and validated cancellation generation."""
    from agentcc.services.mcp_connection_cleanup import supersede
    from agentcc.services.mcp_user_credential_lifecycle import evict

    supersede(row.organization_id, row.user_id, row.server_id)
    current = (
        AgentccMCPCredential.objects.select_for_update()
        .filter(
            organization_id=row.organization_id,
            server_id=row.server_id,
            scope=Scope.USER,
            user_id=row.user_id,
            account_label="",
            status=Status.ACTIVE,
        )
        .first()
    )
    if current is not None and current.kind == Kind.OAUTH:
        for name, value in fields.items():
            setattr(current, name, value)
        current.version += 1
        current.rotated_at = timezone.now()
        current.save(update_fields=[*fields, "version", "rotated_at"])
        evict(current)
        return current
    if current is not None:
        # A static secret this member entered by hand: replaced.
        current.status = Status.REVOKED
        current.save(update_fields=["status"])
    current = AgentccMCPCredential.objects.create(
        organization_id=row.organization_id,
        server_id=row.server_id,
        scope=Scope.USER,
        user_id=row.user_id,
        created_by_id=row.user_id,
        status=Status.ACTIVE,
        **fields,
    )
    evict(current)
    return current


# --- Disconnect ----------------------------------------------------------------


def disconnect(
    org: Organization, user: User, server_id: str, mode: str = shared_account.USER
) -> tuple[bool, bool, bool]:
    """Return (found, gateway_synced, cleanup_pending). Local revocation is
    not confirmation of gateway eviction or upstream invalidation."""
    if mode == shared_account.SHARED:
        return _disconnect_shared(org, user, server_id)
    from agentcc.services.mcp_connection_cleanup import disconnect_user

    return disconnect_user(org, user, server_id)  # type: ignore[no-any-return]


def _disconnect_shared(org, user, server_id: str) -> tuple[bool, bool, bool]:
    from agentcc.services.mcp_connection_cleanup import finish

    rows, config_synced = shared_account.disconnect(org, user, server_id)
    return finish(org, rows, None, config_synced=config_synced)  # type: ignore[no-any-return]


def _revoke_upstream(
    org,
    server_id,
    issuer,
    client_id,
    encrypted_refresh,
    encrypted_access,
    *,
    org_only=False,
):
    from agentcc.services.mcp_revocation import revoke

    return revoke(
        org,
        server_id,
        issuer,
        client_id,
        encrypted_refresh,
        encrypted_access,
        org_only=org_only,
    )


# --- Helpers -------------------------------------------------------------------


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _with_query(url: str, query: dict) -> str:
    parts = urlsplit(url)
    joined = f"{parts.query}&{urlencode(query)}" if parts.query else urlencode(query)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, joined, ""))
