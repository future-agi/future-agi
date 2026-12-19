"""Hosted connect links for an app's own end users, slice 1
(agentcc/docs/HOSTED-CONNECT-END-USERS.md).

- ``mint``: an org API key names one of the organization's end users by its
  own ``external_user_id`` and one of the org's per-user servers; we store a
  single-use link row and return a URL whose ``link`` is sealed with the state
  codec (``mcp_upstream_oauth.seal_state``) under ``PURPOSE``, never under the
  gateway connect binding's purpose.
- ``check_link`` (the start page's GET) checks a link and writes nothing;
  ``open_link`` (its POST, a person's click) consumes the row once and binds
  it to the browser cookie it returns. Every failure is the same
  ``LinkInvalid``.
- Opening also issues the link's one-time connect proof to that browser, as a
  redirect to the link's ``return_url`` with the proof in the URL fragment;
  ``confirm`` needs it, so only the opening browser's app can confirm.

Rate limit: ``MINT_LIMIT_PER_MINUTE`` links per organization in any rolling
minute, counted from the link table under the org lock.

The app profile (``app_profile`` / ``set_app_profile``): the app's website,
logo and terms and privacy pages, which its own client is registered with
(``mcp_upstream_oauth.app_client_metadata``) so a vendor's consent page shows
them. Stored as one tagged object (``{"kind": "app_profile", ...}``) in the
settings row's ``return_origins`` array; every reader of origins keeps only
its strings.
"""

import base64
import binascii
import hashlib
import hmac
import ipaddress
import re
import secrets
import struct
import uuid
import zlib
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from agentcc import mcp_features
from agentcc.models.hosted_connect import (
    AgentccEndUser,
    AgentccEndUserConnectLink,
    AgentccHostedConnectSettings,
)
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.org_config_writer import lock_org

logger = structlog.get_logger(__name__)

PURPOSE = "end_user_connect"
LINK_TTL = timedelta(minutes=10)
MINT_LIMIT_PER_MINUTE = 60
RATE_WINDOW = timedelta(minutes=1)
HOSTED_PATH = "/agentcc/hosted-connect/{org_id}/start/"
LINK_PARAM = "link"
COOKIE_PREFIX = "__Host-agentcc_end_user_connect_"
EXTERNAL_USER_ID = re.compile(r"[A-Za-z0-9._:@-]{1,128}")
MAX_REDIRECT_CHARS = 2048
MAX_RETURN_URL_CHARS = 2048
MAX_RETURN_ORIGINS = 20
PROOF_TTL = timedelta(minutes=5)
PROOF_MAX_CHARS = 256
_HOST = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")

# The app profile (see the module docstring).
APP_PROFILE_KIND = "app_profile"
APP_URL_KEYS = ("website", "terms_url", "privacy_url")
APP_KEYS = (*APP_URL_KEYS, "logo_png")
MAX_APP_URL_CHARS = 2048
MAX_LOGO_BYTES = 64 * 1024
LOGO_MIN_SIDE = 16
LOGO_MAX_SIDE = 1024
_LOGO_DATA_URL = "data:image/png;base64,"
# Base64 of MAX_LOGO_BYTES, padded, plus the optional data URL prefix.
_MAX_LOGO_CHARS = 4 * ((MAX_LOGO_BYTES + 2) // 3) + len(_LOGO_DATA_URL)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# The characters RFC 3986 allows in a URL, less "#" (no fragment) and "[]"
# (no IPv6 literal host).
_APP_URL_CHARS = re.compile(r"[A-Za-z0-9\-._~:/?@!$&'()*+,;=%]+")
# A top-level label: a letter first, so no spelling of an IP address ends one.
_TLD = re.compile(r"[a-z][a-z0-9-]*")
# ``set_hosted_settings``'s ``app`` when the stored profile stays as it is.
KEEP = object()


class MintRefused(Exception):
    """A mint refused before anything is stored."""

    def __init__(self, code: str, message: str, status: int = 400, retry_after=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after


class AppProfileInvalid(ValueError):
    """An app profile refused before anything is stored. The message names
    the field and the rule, never the value."""

    code = "app_profile_invalid"


class ConfirmRefused(Exception):
    """A confirm that matched no open link of this organization and user.
    Carries no detail."""


class LinkInvalid(Exception):
    """Any reason a link does not open. The JSON refusal carries no detail.

    ``reason`` and ``link`` are for the browser page only, and are set only
    once the caller has proven it holds the link (the sealed link itself, or
    the cookie its open set): ``"expired"`` or ``"used"``, with the link's
    row. Every other failure is ``"invalid"`` with no row.
    """

    def __init__(self, reason: str = "invalid", link=None):
        super().__init__(reason)
        self.reason = reason
        self.link = link


@dataclass(frozen=True)
class Minted:
    url: str
    expires_at: object
    link_id: str


@dataclass(frozen=True)
class Opened:
    link: AgentccEndUserConnectLink
    cookie_name: str
    cookie_value: str
    max_age: int
    # The one-time proof for the opening browser, and the redirect that
    # carries it in the fragment.
    proof: str
    return_to: str


def valid_external_user_id(value) -> bool:
    return isinstance(value, str) and EXTERNAL_USER_ID.fullmatch(value) is not None


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _server_addable(org_id, server_id) -> bool:
    """The org's visible per-user server, served by the catalogue."""
    if not isinstance(server_id, str) or mcp_features.hidden_server(org_id, server_id):
        return False
    try:
        connect.per_user_server_url(org_id, server_id)
    except connect.ConnectRefused:
        return False
    return True


def _allowed_redirect(org, uri) -> str:
    """``uri`` when it is exactly one of the org's allow-listed URLs; with no
    ``uri``, no redirect. Anything else is refused: there is no open redirect."""
    if uri is None or uri == "":
        return ""
    refused = MintRefused(
        "redirect_not_allowed",
        "success_redirect_uri is not on the organization's allow-list",
    )
    if not isinstance(uri, str) or len(uri) > MAX_REDIRECT_CHARS:
        raise refused
    try:
        parts = urlsplit(uri)
    except ValueError:
        raise refused from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or "#" in uri
    ):
        raise refused
    allowed = (
        AgentccHostedConnectSettings.objects.filter(organization=org)
        .values_list("success_redirect_uris", flat=True)
        .first()
    )
    if not isinstance(allowed, list) or uri not in [
        a for a in allowed if isinstance(a, str)
    ]:
        raise refused
    return uri


def origin_of(value, *, bare=False):
    """The normalized ``https://host[:port]`` origin of ``value``, or None.

    Strict on purpose: it is the only judge of where a proof may be sent. An
    absolute ``https://`` URL only (so ``//host``, ``javascript:`` and
    ``data:`` are out), printable ASCII with no whitespace, control character
    or backslash, no userinfo and no fragment, a plain DNS host and a numeric
    port. ``bare`` also refuses any path or query, for a registered origin.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_RETURN_URL_CHARS:
        return None
    if not value.isascii() or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "\\%[]*"
        for ch in value
    ):
        return None
    if not value.startswith("https://") or "#" in value:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname
    if (
        not host
        or "@" in parts.netloc
        or parts.netloc.endswith(":")
        or _HOST.fullmatch(host) is None
    ):
        return None
    if bare and (parts.path or parts.query or "?" in value or value.endswith("/")):
        return None
    if port is not None and (port < 1 or not parts.netloc.endswith(f":{port}")):
        # Port 0, or a port written with leading zeros: not a canonical origin.
        return None
    suffix = f":{port}" if port not in (None, 443) else ""
    return f"https://{host}{suffix}"


def _stored(org) -> list:
    """The settings row's raw ``return_origins`` array: the origins (strings)
    and the app profile (one tagged object); [] when there is no row."""
    stored = (
        AgentccHostedConnectSettings.objects.filter(
            organization_id=getattr(org, "pk", org)
        )
        .values_list("return_origins", flat=True)
        .first()
    )
    return stored if isinstance(stored, list) else []


def _profile_in(stored: list) -> dict:
    """The app profile object in a raw ``return_origins`` array, or {}."""
    for entry in stored:
        if isinstance(entry, dict) and entry.get("kind") == APP_PROFILE_KIND:
            return entry
    return {}


def return_origins(org) -> list:
    """The org's registered return origins; ``org`` is an organization or its id."""
    return [o for o in _stored(org) if isinstance(o, str)]


def _clean_origins(origins) -> list:
    if not isinstance(origins, list) or len(origins) > MAX_RETURN_ORIGINS:
        raise ValueError("return_origins is a list of at most 20 origins")
    clean = []
    for entry in origins:
        origin = origin_of(entry, bare=True)
        if origin is None:
            raise ValueError(
                "each return origin is a bare https origin: scheme, host and "
                "an optional port, with no path, query, fragment or userinfo"
            )
        if origin not in clean:
            clean.append(origin)
    return clean


def _save(org, origins=KEEP, profile=KEEP) -> None:
    """Store the origins and the app profile in one update of the row, under
    its lock; either one given as ``KEEP`` stays as stored."""
    with transaction.atomic():
        row, _ = AgentccHostedConnectSettings.objects.select_for_update().get_or_create(
            organization=org
        )
        stored = row.return_origins if isinstance(row.return_origins, list) else []
        if origins is KEEP:
            origins = [o for o in stored if isinstance(o, str)]
        if profile is KEEP:
            profile = _profile_in(stored)
        elif profile:
            profile = {"kind": APP_PROFILE_KIND, **profile}
        row.return_origins = list(origins) + ([profile] if profile else [])
        row.save(update_fields=["return_origins", "updated_at"])


def set_return_origins(org, origins) -> list:
    """Register the origins a return URL may name, keeping the app profile.
    Raises ``ValueError`` with nothing stored when any entry is not a bare
    ``https`` origin."""
    clean = _clean_origins(origins)
    _save(org, origins=clean)
    return clean


def set_hosted_settings(org, origins, app=KEEP) -> None:
    """The settings ``PUT``: the origins, and the app profile unless ``app``
    is ``KEEP`` (the body had no ``"app"``). Both are checked before either
    is stored: ``ValueError`` for an origin, ``AppProfileInvalid`` for the
    profile."""
    clean = _clean_origins(origins)
    profile = KEEP if app is KEEP else clean_app_profile(app)
    _save(org, origins=clean, profile=profile)


# --- The app profile -------------------------------------------------------------


def _host_of(url) -> str:
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def _own_hosts() -> set:
    """The deployment's own hosts, from configuration only: the callback's,
    the API's and the console's. An app's profile may name none of them."""
    configured = (
        connect.callback_url(),
        getattr(settings, "BASE_URL", ""),
        getattr(settings, "FRONTEND_BASE_URL", ""),
        getattr(settings, "AGENTCC_MCP_CONNECT_CONSOLE_URL", ""),
    )
    return {host for host in map(_host_of, configured) if host}


def _public_host(host: str) -> bool:
    """A DNS name with a top-level label that starts with a letter: not
    localhost, no IP address in any spelling, and neither the deployment's
    own host nor a name under it."""
    if not host or _HOST.fullmatch(host) is None or "." not in host:
        return False
    if _TLD.fullmatch(host.rsplit(".", 1)[1]) is None:
        return False
    if host.endswith(".localhost"):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    return not any(host == own or host.endswith("." + own) for own in _own_hosts())


def app_url_of(value) -> str | None:
    """``value`` as an app profile URL, or None: an absolute ``https`` URL of
    at most 2048 printable ASCII URL characters, with no userinfo and no
    fragment, on a public host (``_public_host``). The host is lowercased;
    nothing else changes."""
    if not isinstance(value, str) or not value or len(value) > MAX_APP_URL_CHARS:
        return None
    if _APP_URL_CHARS.fullmatch(value) is None or not value.startswith("https://"):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    netloc = parts.netloc
    if not netloc or "@" in netloc or "%" in netloc or netloc.endswith(":"):
        return None
    if port is not None and (port < 1 or not netloc.endswith(f":{port}")):
        return None
    if not _public_host((parts.hostname or "").lower()):
        return None
    return "https://" + netloc.lower() + value[len("https://") + len(netloc) :]


def _png_size(raw: bytes) -> tuple | None:
    """A PNG's ``(width, height)`` when ``raw`` is one whole PNG: the
    signature, IHDR as the first chunk and only there, every chunk's CRC
    right, and nothing after its IEND. None for anything else."""
    if not raw.startswith(PNG_SIGNATURE):
        return None
    at, size, ended = len(PNG_SIGNATURE), None, False
    while at < len(raw):
        if ended or at + 12 > len(raw):
            return None
        (length,) = struct.unpack(">I", raw[at : at + 4])
        kind = raw[at + 4 : at + 8]
        end = at + 12 + length
        if end > len(raw) or not kind.isalpha():
            return None
        data = raw[at + 8 : at + 8 + length]
        (crc,) = struct.unpack(">I", raw[at + 8 + length : end])
        if zlib.crc32(kind + data) != crc:
            return None
        if size is None:
            if kind != b"IHDR" or length != 13:
                return None
            size = struct.unpack(">II", data[:8])
        elif kind == b"IHDR":
            return None
        ended = kind == b"IEND"
        at = end
    return size if ended else None


def logo_png_of(value) -> bytes | None:
    """The PNG ``value`` encodes in base64 (optionally as a
    ``data:image/png;base64,`` URL), or None: at most 64 KiB decoded, one
    whole PNG (``_png_size``) of 16 to 1024 pixels on each side."""
    if not isinstance(value, str) or not value or len(value) > _MAX_LOGO_CHARS:
        return None
    if value.startswith(_LOGO_DATA_URL):
        value = value[len(_LOGO_DATA_URL) :]
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw or len(raw) > MAX_LOGO_BYTES:
        return None
    size = _png_size(raw)
    if size is None:
        return None
    if not all(LOGO_MIN_SIDE <= side <= LOGO_MAX_SIDE for side in size):
        return None
    return raw


def clean_app_profile(app) -> dict:
    """The profile to store for ``app`` (the settings ``PUT``'s ``"app"``):
    {} (no profile) for None or {}. Every key is optional, and one given as
    null or "" is not set. Raises ``AppProfileInvalid``."""
    if app is None:
        return {}
    if not isinstance(app, dict):
        raise AppProfileInvalid("app is an object")
    unknown = sorted(str(k) for k in app if k not in APP_KEYS)
    if unknown:
        raise AppProfileInvalid(f"app has unknown fields: {', '.join(unknown)}")
    clean = {}
    for key in APP_URL_KEYS:
        value = app.get(key)
        if value is None or value == "":
            continue
        url = app_url_of(value)
        if url is None:
            raise AppProfileInvalid(
                f"app.{key} is an absolute https URL of at most "
                f"{MAX_APP_URL_CHARS} characters, with no userinfo or fragment, "
                "on a public host name: not localhost, an IP address or this "
                "deployment's own host"
            )
        clean[key] = url
    logo = app.get("logo_png")
    if logo is not None and logo != "":
        raw = logo_png_of(logo)
        if raw is None:
            raise AppProfileInvalid(
                "app.logo_png is a base64 PNG image of at most 64 KiB, "
                f"{LOGO_MIN_SIDE} to {LOGO_MAX_SIDE} pixels on each side"
            )
        clean["logo_png"] = base64.b64encode(raw).decode()
    return clean


def set_app_profile(org, app) -> dict:
    """Replace the app profile, keeping the origins; {} or None clears it.
    Raises ``AppProfileInvalid`` with nothing stored."""
    clean = clean_app_profile(app)
    _save(org, profile=clean)
    return clean


def app_profile(org) -> dict:
    """The org's app profile as it holds now: each URL that still passes
    ``app_url_of`` (one on a host the deployment has since taken is dropped),
    and ``logo_png`` as the PNG's bytes. {} when none is set. ``org`` is an
    organization or its id."""
    stored = _profile_in(_stored(org))
    profile = {}
    for key in APP_URL_KEYS:
        url = app_url_of(stored.get(key))
        if url is not None:
            profile[key] = url
    raw = logo_png_of(stored.get("logo_png"))
    if raw is not None:
        profile["logo_png"] = raw  # type: ignore[assignment]
    return profile


def app_profile_shown(profile: dict) -> dict:
    """What the settings API shows of a profile: its URLs (null when not
    set) and whether it has a logo, never the logo's bytes."""
    shown = {key: profile.get(key) for key in APP_URL_KEYS}
    shown["has_logo"] = bool(profile.get("logo_png"))
    return shown


def logo_digest(raw: bytes) -> str:
    """A short digest of a logo's bytes: its URL changes when they do."""
    return hashlib.sha256(raw).hexdigest()[:16]


def app_return_url(link) -> str:
    """Where a person is sent back to the app that asked, after a visit ends:
    the success redirect its backend chose, else the root of the origin its
    return URL is on, while that origin is still registered. Never the return
    URL itself (that page expects a connect proof) and never a fragment.
    "" when there is nowhere registered to send them."""
    if link is None:
        return ""
    if link.success_redirect_uri:
        return link.success_redirect_uri  # type: ignore[no-any-return]
    origin = origin_of(link.return_url)
    if origin and origin in return_origins(link.organization_id):
        return origin + "/"  # type: ignore[no-any-return]
    return ""


def _allowed_return_url(org, url) -> str:
    """``url`` when its origin is one the org registered, else a refusal
    before any link or proof exists."""
    origin = origin_of(url)
    if origin is None or origin not in return_origins(org):
        raise MintRefused(
            "return_url_not_allowed",
            "return_url is not on one of the organization's registered return origins",
        )
    return url  # type: ignore[no-any-return]


def hosted_url(org_id) -> str:
    """The hosted start page on the API's configured origin (the one the
    connect callback is registered at), never the request's Host."""
    parts = urlsplit(connect.callback_url())
    return f"{parts.scheme}://{parts.netloc}" + HOSTED_PATH.format(org_id=org_id)


def mint(
    org, external_user_id, server_id, return_url, success_redirect_uri=None
) -> Minted:
    """A single-use link for ``external_user_id`` to connect ``server_id``,
    whose opening browser is returned to ``return_url`` with the connect
    proof. Raises ``MintRefused``."""
    if not valid_external_user_id(external_user_id):
        raise MintRefused(
            "invalid_external_user_id",
            "external_user_id is 1-128 characters of A-Z a-z 0-9 . _ : @ -",
        )
    if not _server_addable(org.pk, server_id):
        raise MintRefused(
            "server_not_addable",
            "server_id is not one of the organization's per-user MCP servers",
        )
    return_to = _allowed_return_url(org, return_url)
    redirect = _allowed_redirect(org, success_redirect_uri)
    if connect.internal_secret() is None:
        raise MintRefused(
            "links_unavailable", "hosted connect links are not configured", 503
        )
    with transaction.atomic():
        lock_org(org.pk)
        now = timezone.now()
        recent = list(
            AgentccEndUserConnectLink.objects.filter(
                organization=org, created_at__gt=now - RATE_WINDOW
            )
            .order_by("created_at")
            .values_list("created_at", flat=True)[: max(MINT_LIMIT_PER_MINUTE, 1)]
        )
        if len(recent) >= MINT_LIMIT_PER_MINUTE:
            oldest = recent[0] if recent else now
            wait = (oldest + RATE_WINDOW - now).total_seconds()
            raise MintRefused(
                "rate_limited",
                "too many connect links for this organization; retry later",
                429,
                retry_after=max(1, int(wait) + 1),
            )
        end_user, _ = AgentccEndUser.objects.get_or_create(
            organization=org, external_user_id=external_user_id
        )
        expires_at = now + LINK_TTL
        row = AgentccEndUserConnectLink.objects.create(
            organization=org,
            end_user=end_user,
            server_id=server_id,
            success_redirect_uri=redirect,
            return_url=return_to,
            expires_at=expires_at,
        )
    sealed = connect.seal_state(
        PURPOSE,
        {
            "v": 1,
            "org_id": str(org.pk),
            "link_id": str(row.pk),
            "server_id": server_id,
            "external_user_id": external_user_id,
        },
        LINK_TTL,
    )
    logger.info(
        "hosted_connect_link_minted",
        org_id=str(org.pk),
        link_id=str(row.pk),
        server_id=server_id,
    )
    return Minted(
        url=f"{hosted_url(org.pk)}?{urlencode({LINK_PARAM: sealed})}",
        expires_at=expires_at,
        link_id=str(row.pk),
    )


def _payload(org_id: str, sealed) -> dict:
    payload = connect.open_state(PURPOSE, sealed)
    keys = ("org_id", "link_id", "server_id", "external_user_id")
    if (
        payload is None
        or payload.get("v") != 1
        or not all(isinstance(payload.get(k), str) and payload.get(k) for k in keys)
        or payload["org_id"] != org_id
    ):
        raise LinkInvalid()
    try:
        uuid.UUID(payload["link_id"])
    except ValueError:
        raise LinkInvalid() from None
    return payload


def check_link(org_id, sealed) -> AgentccEndUserConnectLink:
    """The hosted start page's read-only check: the link's unused row, or
    ``LinkInvalid``. Writes nothing, so a link scanner or prefetch that only
    fetches the page cannot use the link up."""
    try:
        org_id = str(uuid.UUID(str(org_id)))
    except ValueError:
        raise LinkInvalid() from None
    payload = _payload(org_id, sealed)
    now = timezone.now()
    row = (
        AgentccEndUserConnectLink.objects.select_related("end_user")
        .filter(
            pk=payload["link_id"],
            organization_id=org_id,
            server_id=payload["server_id"],
            end_user__organization_id=org_id,
            end_user__external_user_id=payload["external_user_id"],
        )
        .first()
    )
    if row is None:
        raise LinkInvalid()
    # The sealed link is the capability here, so telling a spent link from a
    # lapsed one reveals nothing to someone who does not already hold it.
    if row.used_at is not None:
        raise LinkInvalid("used", row)
    if row.expires_at <= now:
        raise LinkInvalid("expired", row)
    if not _server_addable(org_id, row.server_id):
        raise LinkInvalid()
    return row


def open_link(org_id, sealed) -> Opened:
    """Consume the link (the start page's POST, a person's action) and bind it
    to the browser cookie returned. Raises ``LinkInvalid``, consuming
    nothing, on any failure."""
    row = check_link(org_id, sealed)
    org_id = str(row.organization_id)
    if origin_of(row.return_url) not in return_origins(row.organization_id):
        # Nowhere allowed to deliver a proof (no return URL, or its origin was
        # unregistered since the mint): it cannot be confirmed, so do not open it.
        raise LinkInvalid()
    now = timezone.now()
    cookie = secrets.token_urlsafe(32)
    browser_hash = _hash(cookie)
    proof = secrets.token_urlsafe(32)
    proof_expires_at = min(now + PROOF_TTL, row.expires_at)
    # Single use: only the first open that finds it unused consumes it, and
    # the same update stores its one proof's hash, so a link issues one proof.
    consumed = AgentccEndUserConnectLink.objects.filter(
        pk=row.pk, used_at__isnull=True, expires_at__gt=now
    ).update(
        used_at=now,
        browser_hash=browser_hash,
        proof_hash=_hash(proof),
        proof_expires_at=proof_expires_at,
    )
    if consumed != 1:
        raise LinkInvalid()
    row.used_at, row.browser_hash = now, browser_hash
    logger.info(
        "hosted_connect_link_opened",
        org_id=org_id,
        link_id=str(row.pk),
        server_id=row.server_id,
    )
    return Opened(
        link=row,
        cookie_name=cookie_name(row),
        cookie_value=cookie,
        max_age=max(1, int((row.expires_at - now).total_seconds())),
        proof=proof,
        return_to=row.return_url
        + "#"
        + urlencode({"link_id": str(row.pk), "connect_proof": proof}),
    )


def confirm(org, link_id, external_user_id, connect_proof) -> None:
    """The organization's backend confirms an opened link for the end user it
    signed in, with the proof the opening browser carried to the backend's own
    app: only then may the connection complete. Matches only this org's link,
    for this ``external_user_id``, that a browser has opened and that has
    neither expired nor connected, whose stored proof hash equals the hash of
    ``connect_proof`` (compared in constant time), unspent and unexpired. The
    proof is spent by the success; any other outcome changes nothing. Raises
    ``ConfirmRefused``."""
    try:
        link_id = uuid.UUID(str(link_id))
    except ValueError:
        raise ConfirmRefused() from None
    if not valid_external_user_id(external_user_id):
        raise ConfirmRefused()
    if (
        not isinstance(connect_proof, str)
        or not connect_proof
        or len(connect_proof) > PROOF_MAX_CHARS
    ):
        raise ConfirmRefused()
    now = timezone.now()
    row = AgentccEndUserConnectLink.objects.filter(
        pk=link_id,
        organization=org,
        end_user__organization=org,
        end_user__external_user_id=external_user_id,
        used_at__isnull=False,
        completed_at__isnull=True,
        expires_at__gt=now,
        proof_spent_at__isnull=True,
        proof_expires_at__gt=now,
    ).first()
    candidate = _hash(connect_proof)
    stored = row.proof_hash if row is not None else ""
    # Compared even when no row matched, so a miss costs the same as a near miss.
    if not hmac.compare_digest(candidate, stored) or row is None:
        raise ConfirmRefused()
    # The conditions that selected the row are re-checked, so a proof or link
    # that lapsed (or a link a revoke ended) since the read is not spent.
    spent = AgentccEndUserConnectLink.objects.filter(
        pk=row.pk,
        used_at__isnull=False,
        completed_at__isnull=True,
        expires_at__gt=now,
        proof_spent_at__isnull=True,
        proof_expires_at__gt=now,
        proof_hash=stored,
    ).update(proof_spent_at=now, confirmed_at=now)
    if spent != 1:
        raise ConfirmRefused()
    logger.info(
        "hosted_connect_link_confirmed", org_id=str(org.pk), link_id=str(link_id)
    )


def continue_link(org_id, link_id, cookies) -> AgentccEndUserConnectLink:
    """The hosted page's Continue after the link was opened: the link's row
    when this browser is the one that opened it (its cookie's hash is the one
    stored) and the link is still open. Writes nothing. ``LinkInvalid``
    otherwise, the one refusal."""
    try:
        org_id = str(uuid.UUID(str(org_id)))
        link_id = str(uuid.UUID(str(link_id)))
    except ValueError:
        raise LinkInvalid() from None
    row = (
        AgentccEndUserConnectLink.objects.select_related("end_user", "organization")
        .filter(pk=link_id, organization_id=org_id, end_user__organization_id=org_id)
        .first()
    )
    now = timezone.now()
    if row is None or row.used_at is None or not row.browser_hash:
        raise LinkInvalid()
    cookie = cookies.get(cookie_name(row))
    if not isinstance(cookie, str) or not hmac.compare_digest(
        _hash(cookie), row.browser_hash
    ):
        raise LinkInvalid()
    # This browser opened the link, so it may be told why it no longer works.
    if row.completed_at is not None:
        raise LinkInvalid("used", row)
    if row.expires_at <= now:
        raise LinkInvalid("expired", row)
    if not _server_addable(org_id, row.server_id):
        raise LinkInvalid()
    return row


def cookie_name(row) -> str:
    return COOKIE_PREFIX + _hash(str(row.pk))[:16]
