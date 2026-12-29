"""Outbound requests to the host URL an integration connection names.

Every request goes through ``tfc.utils.ssrf_guard.safe_fetch``: the address
that is checked is the address connected to, and each redirect hop is checked
the same way. A self-hosted install whose Langfuse or PostHog runs on a private
network can allow private addresses with ``INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS``;
loopback, link-local and cloud metadata addresses stay refused either way.

HTTPS trust: a connection's own CA certificate replaces the trust store for
its requests. Otherwise the pinned pool trusts what
``tfc.utils.ssrf_guard.configured_ca_locations`` names (SSL_CERT_FILE, then
SSL_CERT_DIR, then certifi), as the other pinned clients do; the Helm chart's
global.caBundle sets SSL_CERT_FILE. REQUESTS_CA_BUNDLE and CURL_CA_BUNDLE are
not read here.
"""

import base64
import http.client
import json as json_module
import os
from typing import Any
from urllib.parse import urlencode, urlsplit

import requests
import urllib3
from requests.structures import CaseInsensitiveDict

from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked, safe_fetch
from tfc.utils.ssrf_httpx import check_outbound_url, refuse_internal_name

ALLOW_PRIVATE_ENV = "INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS"

HOST_URL_NOT_ALLOWED = (
    "The host URL must be an http(s) URL on a public address. Loopback, "
    "link-local and private addresses and internal host names are not allowed."
)

# Trace detail pages can be large; requests had no limit at all.
_MAX_BODY_BYTES = 64 * 1024 * 1024


def private_hosts_allowed() -> bool:
    return os.environ.get(ALLOW_PRIVATE_ENV, "").strip().lower() in ("1", "t", "true")


def url_destination_key(
    url: str,
) -> tuple[str, str, int | str | None, str, str, str, str]:
    """Canonical destination identity for comparing outbound URLs.

    Treats trailing slash differences, scheme/hostname case, and explicit
    default ports (80/443) as equivalent while treating any change to scheme,
    host, port, userinfo, path, query, or fragment as a destination change.
    """
    raw = (url or "").strip()
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").rstrip(".").lower()
    try:
        port: int | str | None = parts.port
    except ValueError:
        port = parts.netloc.rsplit(":", 1)[-1]
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    userinfo = parts.netloc.rpartition("@")[0] if "@" in parts.netloc else ""
    path = parts.path.rstrip("/")
    return (scheme, hostname, port, userinfo, path, parts.query, parts.fragment)


def check_host_url(url: str) -> None:
    """Raise ``ValueError`` (``HOST_URL_NOT_ALLOWED``) unless ``url`` may be saved.

    A host that does not resolve from here is accepted: every request checks
    the address again when it connects.
    """
    try:
        check_outbound_url(
            url, allow_private=private_hosts_allowed(), allow_unresolvable=True
        )
    except SsrfBlocked:
        raise ValueError(HOST_URL_NOT_ALLOWED) from None


def request(
    method: str,
    url: str,
    *,
    timeout: float,
    auth: tuple[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json: Any = None,
    headers: dict[str, str] | None = None,
    ca_certificate: str | None = None,
) -> requests.Response:
    """Send one request to ``url`` and return it as a ``requests.Response``.

    ``raise_for_status()`` on the result raises
    ``requests.exceptions.HTTPError``, as the sync activities expect. Raises
    ``SsrfBlocked`` when the address is refused, ``requests.exceptions.Timeout``
    on a timeout and ``requests.exceptions.ConnectionError`` when the host
    cannot be reached. Redirects are followed (each hop checked) only for a
    GET or HEAD without a body; otherwise a 3xx is returned as it is.
    """
    allow_private = private_hosts_allowed()
    refuse_internal_name(urlsplit(url).hostname or "", allow_private=allow_private)

    if params:
        separator = "&" if urlsplit(url).query else "?"
        url = f"{url}{separator}{urlencode(params, doseq=True)}"

    send_headers = dict(headers or {})
    if auth is not None:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode("ascii")
        send_headers["Authorization"] = f"Basic {token}"

    # A connection's own CA replaces the trust store, as the requests path did
    # with verify=<file>. Without one, nothing is passed and the pinned pool
    # uses ssrf_guard.configured_ca_locations() (the deployment's trust store).
    trust: dict[str, Any] = {}
    if ca_certificate and ca_certificate.strip():
        trust["ca_cert_data"] = ca_certificate

    body = None
    if json is not None:
        body = json_module.dumps(json, allow_nan=False).encode("utf-8")
        send_headers.setdefault("Content-Type", "application/json")

    try:
        fetched = safe_fetch(
            url,
            method=method,
            timeout=timeout,
            max_bytes=_MAX_BODY_BYTES,
            headers=send_headers,
            follow_redirects=method in ("GET", "HEAD") and body is None,
            allow_private=allow_private,
            body=body,
            **trust,
        )
    except HostNotResolved as exc:
        raise requests.exceptions.ConnectionError(str(exc)) from None
    except SsrfBlocked:
        raise
    except TimeoutError as exc:
        raise requests.exceptions.Timeout(str(exc)) from None
    except ValueError as exc:
        # safe_fetch reports transport failures as ValueError("Cannot access
        # URL: ...") raised from the urllib3 error, which stays the context.
        if isinstance(exc.__context__, urllib3.exceptions.TimeoutError):
            raise requests.exceptions.Timeout(str(exc)) from None
        raise requests.exceptions.ConnectionError(str(exc)) from None

    response = requests.Response()
    response.status_code = fetched.status_code
    response.reason = http.client.responses.get(fetched.status_code, "")
    response.headers = CaseInsensitiveDict(fetched.headers)
    response.url = fetched.final_url
    response._content = fetched.content
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response
