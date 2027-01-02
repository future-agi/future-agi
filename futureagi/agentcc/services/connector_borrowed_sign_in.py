"""Whether an MCP server signs people in at the vendor of a catalogue app that it
is not.

A server names its authorization server itself. With an OAuth app of the
organization's own, an Owner or Admin has said which vendor that is. Without one
the sign-in would use Future AGI's own client there, the one that the vendor's app
in the catalogue uses, and the server would get what that app gets. So such a
server needs the organization's own OAuth app.
"""

from __future__ import annotations

import posixpath
import re
import time
import unicodedata
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING
from urllib.parse import SplitResult, unquote, urlsplit

import idna
import structlog

from agentcc.services import connector_catalog_oauth as catalog
from agentcc.services.connector_oauth_discovery import (
    ConnectRefused,
    is_canonical_endpoint_url,
)
from tfc.utils.path_redaction import redact_url_for_label

if TYPE_CHECKING:
    from agentcc.services.mcp_upstream_oauth import Discovery

logger = structlog.get_logger(__name__)

# Single wall-clock budget shared by all discovery lookups inside one
# borrowed-sign-in check so catalog loops cannot stack unbounded network waits.
DISCOVERY_BUDGET_SECONDS = 8.0


class _DiscoveryMemo:
    """Per-request OAuth discovery cache with one shared wall-clock budget."""

    def __init__(self, budget_seconds: float = DISCOVERY_BUDGET_SECONDS) -> None:
        self._deadline = time.monotonic() + budget_seconds
        self._cache: dict[str, Discovery | None] = {}

    def discover(self, url: str) -> Discovery | None:
        if url in self._cache:
            return self._cache[url]
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(
                "connector_borrowed_sign_in_discovery_budget_exhausted",
                url=redact_url_for_label(url),
            )
            self._cache[url] = None
            return None
        from agentcc.services import mcp_upstream_oauth as connect

        try:
            found = connect.discover(url, timeout=remaining)
        except ConnectRefused as exc:
            logger.warning(
                "connector_borrowed_sign_in_discovery_refused",
                url=redact_url_for_label(url),
                error_code=exc.code,
                status=exc.status,
            )
            found = None
        self._cache[url] = found
        return found


_STRIP_ENDS = re.compile(r"^[\x00-\x20]+|[\x00-\x20]+$")
_REMOVE_INNER = re.compile(r"[\t\r\n]+")
_HTTP_SCHEME = re.compile(r"^(https?):[/\\]*(.*)$", re.I)


def _parse_lenient(url: object) -> SplitResult | None:
    """Parse an http(s) URL after normalizing leading slashes, backslashes,
    and ASCII control whitespace so non-canonical authority spellings still
    resolve to their host and path."""
    if not isinstance(url, str) or not url:
        return None
    cleaned = _REMOVE_INNER.sub("", _STRIP_ENDS.sub("", url))
    match = _HTTP_SCHEME.match(cleaned)
    if match is None:
        return None
    scheme, rest = match.group(1).lower(), match.group(2)
    cut = len(rest)
    for sep in ("?", "#"):
        idx = rest.find(sep)
        if idx != -1 and idx < cut:
            cut = idx
    head = rest[:cut].replace("\\", "/")
    normalized = f"{scheme}://{head}{rest[cut:]}"
    try:
        return urlsplit(normalized)
    except ValueError:
        return None


def _normalize_host(raw_host: str) -> str:
    """Percent-decode and IDNA-normalize a hostname to lowercase ASCII."""
    decoded = unquote(raw_host)
    if not decoded:
        return ""
    if decoded.isascii():
        return decoded.lower().rstrip(".")
    try:
        return idna.encode(decoded, uts46=True).decode("ascii").lower().rstrip(".")
    except (idna.IDNAError, UnicodeError):
        pass
    try:
        return (
            unicodedata.normalize("NFKC", decoded)
            .encode("idna")
            .decode("ascii")
            .lower()
            .rstrip(".")
        )
    except UnicodeError:
        return decoded.lower().rstrip(".")


def _host(url: object) -> str:
    parts = _parse_lenient(url)
    if parts is None or not parts.hostname:
        return ""
    return _normalize_host(parts.hostname)


def _strict_host(url: object) -> str:
    if not isinstance(url, str) or not is_canonical_endpoint_url(url, allow_http=False):
        return ""
    return (urlsplit(url).hostname or "").lower().removesuffix(".")


def _normalize_path(path: str) -> str:
    """Normalize an HTTP(S) URL path (percent-decoding, backslashes, repeated
    slashes, dot-segments, and trailing slashes)."""
    decoded = unquote(path).replace("\\", "/")
    if not decoded:
        return ""
    if not decoded.startswith("/"):
        decoded = f"/{decoded}"
    collapsed = re.sub(r"/+", "/", decoded)
    return posixpath.normpath(collapsed).rstrip("/")


def _endpoint_key(
    url: object,
    *,
    require_https: bool = False,
    fold_path: bool = False,
) -> tuple[str, str] | None:
    """Lowercase host (without port or trailing dot) and normalized path for an
    http(s) URL; None for any other input. When ``require_https`` is set, only
    canonical HTTPS URLs are accepted."""
    if require_https:
        if not isinstance(url, str) or not is_canonical_endpoint_url(
            url, allow_http=False
        ):
            return None
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().removesuffix(".")
        if not host:
            return None
        path = parts.path.rstrip("/")
        if fold_path:
            path = path.lower()
        return host, path
    lenient = _parse_lenient(url)
    if lenient is None or not lenient.hostname:
        return None
    host = _normalize_host(lenient.hostname)
    if not host:
        return None
    path = _normalize_path(lenient.path)
    if fold_path:
        path = path.lower()
    return host, path


def _same_url(
    left: object,
    right: object,
    *,
    require_https: bool = False,
    fold_path: bool = False,
) -> bool:
    a = _endpoint_key(left, require_https=require_https, fold_path=fold_path)
    b = _endpoint_key(right, require_https=require_https, fold_path=fold_path)
    return a is not None and a == b


def _under(host: str, domains: list[str]) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def _domains(app: Mapping) -> list[str]:
    vendor = app.get("vendor")
    named = vendor.get("domains") if isinstance(vendor, Mapping) else None
    return [
        domain.lower()
        for domain in (named if isinstance(named, list | tuple) else [])
        if isinstance(domain, str) and domain
    ]


def _sign_ins(bundle, app_id: str) -> Iterator[tuple[str, str]]:
    """The server address and the declared sign-in page ("" for none) of each of
    the app's providers whose vendor gets to know Future AGI by itself."""
    for record in bundle.providers_by_app.get(app_id, ()):
        auth, transport = record.get("auth"), record.get("transport")
        if not isinstance(auth, Mapping) or not isinstance(transport, Mapping):
            continue
        if auth.get("kind") != "mcp_oauth" and not catalog.oauth2_by_discovery(record):
            continue
        spec = auth.get("oauth2")
        page = spec.get("authorizeUrl") if isinstance(spec, Mapping) else ""
        url = transport.get("url")
        yield url if isinstance(url, str) else "", page if isinstance(page, str) else ""


def _address(url: str) -> tuple[str, str]:
    """The host, with its port, and the path of a canonical https ``url``; two
    empty strings for any other, and for one whose host each customer fills in."""
    if not is_canonical_endpoint_url(url, allow_http=False):
        return "", ""
    parts = urlsplit(url)
    return parts.netloc.lower().removesuffix(":443"), parts.path.rstrip("/")


def _same_sign_in(
    url: str,
    page: str,
    found,
    *,
    memo: _DiscoveryMemo | None = None,
) -> bool | None:
    """Whether the catalogue's server at ``url`` signs people in where ``found``
    does (matching any of issuer, authorization or token endpoint); None when
    that cannot be told."""
    auth = getattr(found, "authorization_endpoint", "")
    token = getattr(found, "token_endpoint", "")
    if page and _same_url(page, auth, fold_path=True):
        return True
    if not url or "{" in url:
        return None
    own = (memo or _DiscoveryMemo()).discover(url)
    if own is None:
        return None
    return any(
        (
            _same_url(own.issuer, getattr(found, "issuer", ""), fold_path=True),
            _same_url(own.authorization_endpoint, auth, fold_path=True),
            _same_url(own.token_endpoint, token, fold_path=True),
        )
    )


def _matches_provider_strict(
    url: str,
    page: str,
    token_url: str,
    domains: list[str],
    found,
    *,
    memo: _DiscoveryMemo | None = None,
) -> bool:
    """Whether every OAuth endpoint of ``found`` strictly matches the catalogue
    provider at ``url`` (canonical HTTPS required, no mixed-vendor endpoints)."""
    if found is None:
        return False
    issuer = getattr(found, "issuer", "")
    auth = getattr(found, "authorization_endpoint", "")
    token = getattr(found, "token_endpoint", "")
    if not all(
        _endpoint_key(u, require_https=True) is not None for u in (issuer, auth, token)
    ):
        return False
    if url and "{" not in url:
        own = (memo or _DiscoveryMemo()).discover(url)
        if own is not None:
            return (
                _same_url(own.issuer, issuer, require_https=True)
                and _same_url(own.authorization_endpoint, auth, require_https=True)
                and _same_url(own.token_endpoint, token, require_https=True)
            )
    if not page or not _same_url(page, auth, require_https=True):
        return False
    allowed_hosts = {_strict_host(page), _strict_host(token_url)} - {""}
    return all(
        _strict_host(u) in allowed_hosts or _under(_strict_host(u), domains)
        for u in (issuer, auth, token)
    )


def _is_the_vendors(
    server_url: str, found, bundle, *, memo: _DiscoveryMemo | None = None
) -> bool:
    """Whether the server is one of the catalogue's own, added by its address: at
    the very address of an app's server, or on its host and with all of its
    sign-in endpoints. A vendor may be on hosts that its listed domains leave out,
    and sign people in at another vendor's. The host alone says nothing: customers
    can have servers there too."""
    host, path = _address(server_url)
    if not host:
        return False
    beside = []
    for record in bundle.providers.values():
        transport, auth = record.get("transport"), record.get("auth")
        url = transport.get("url") if isinstance(transport, Mapping) else None
        if record.get("kind") != "vendor_mcp" or not isinstance(url, str):
            continue
        at, below = _address(url)
        if at != host:
            continue
        if below == path:
            return True
        if not isinstance(auth, Mapping):
            continue
        if auth.get("kind") != "mcp_oauth" and not catalog.oauth2_by_discovery(record):
            continue
        spec = auth.get("oauth2")
        page = spec.get("authorizeUrl") if isinstance(spec, Mapping) else None
        token_url = spec.get("tokenUrl") if isinstance(spec, Mapping) else None
        app_id = record.get("app")
        app = bundle.apps.get(app_id) if isinstance(app_id, str) else None
        domains = tuple(_domains(app)) if isinstance(app, Mapping) else ()
        beside.append(
            (
                url,
                page if isinstance(page, str) else "",
                token_url if isinstance(token_url, str) else "",
                domains,
            )
        )
    shared = memo or _DiscoveryMemo()
    return any(
        _matches_provider_strict(
            url, page, token_url, list(domains), found, memo=shared
        )
        for url, page, token_url, domains in set(beside)
    )


def _endpoint_hosts(found) -> tuple[str, ...]:
    hosts: list[str] = []
    for url in (
        getattr(found, "issuer", ""),
        getattr(found, "authorization_endpoint", ""),
        getattr(found, "token_endpoint", ""),
    ):
        host = _host(url)
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _lender_with_host(server_url: str, found) -> tuple[str, str] | None:
    endpoints, server = _endpoint_hosts(found), _strict_host(server_url)
    if not endpoints:
        return None
    try:
        bundle = catalog.load_bundle()
    except catalog.ConnectorCatalogError as exc:
        logger.exception(
            "connector_catalog_unavailable",
            server_url=redact_url_for_label(server_url),
        )
        raise ConnectRefused(
            "catalog_unavailable",
            "Connector catalog is temporarily unavailable.",
            503,
        ) from exc
    memo = _DiscoveryMemo()
    for app_id, app in bundle.apps.items():
        domains, sign_ins = _domains(app), list(_sign_ins(bundle, app_id))
        if _under(server, domains):
            continue
        # A vendor's own server or page may be on a host that it does not list.
        hosts = {_strict_host(url) for sign_in in sign_ins for url in sign_in} - {""}
        matched = next(
            (host for host in endpoints if _under(host, domains) or host in hosts),
            None,
        )
        if matched is None:
            continue
        for url, page in sign_ins:
            if _same_sign_in(url, page, found, memo=memo) is False:
                continue
            if _is_the_vendors(server_url, found, bundle, memo=memo):
                return None
            return str(app.get("name") or app_id), matched
    return None


def lender(server_url: str, found) -> str | None:
    """The name of the catalogue app whose sign-in the server at ``server_url``
    uses, although it is neither on that vendor's domains nor a server of the
    catalogue itself; else None. A vendor's domains can hold the sign-ins of its
    customers too, so the app's own authorization server decides. It is asked for
    only then, and one that cannot be read counts as the same."""
    found_lender = _lender_with_host(server_url, found)
    return found_lender[0] if found_lender is not None else None


def refuse(server_url: str, found) -> None:
    """Raise ``ConnectRefused`` for a server with a ``lender``."""
    found_lender = _lender_with_host(server_url, found)
    if found_lender is not None:
        name, host = found_lender
        raise ConnectRefused(
            "another_vendors_sign_in",
            f"This server sends people to {host} to sign in, which "
            f"belongs to {name}, and it is not {name}'s own server. An admin can set "
            "up your organization's own OAuth app for it.",
            409,
        )
