"""Which browser origins may call the API with credentials (CORS).

Settings call ``resolve_cors_policy`` once at import time. It returns the pair
``(allow_all, allowed_origins)`` for ``CORS_ALLOW_ALL_ORIGINS`` and
``CORS_ALLOWED_ORIGINS``.

The order of precedence:

1. ``CORS_ALLOWED_ORIGINS`` containing ``*``: any origin (an explicit opt-in).
2. ``CORS_ALLOWED_ORIGINS`` with origins: exactly those.
3. ``CORS_RESTRICT_TO_UI`` on, with ``CORS_ALLOWED_ORIGIN_REGEXES``: only
   origins those match.
4. ``CORS_RESTRICT_TO_UI`` on, with a public UI URL (``FRONTEND_URL`` or
   ``APP_URL`` naming a host other than ``localhost`` or a loopback address):
   the UI's origins, the origins the sign-in checks already trust
   (``EXTRA_CSRF_ORIGINS`` / ``trusted_origins``), the API's own origin
   (``BASE_URL``) and, on local or debug installs, the usual dev-server
   origins. A trusted ``https://*.example.com`` cannot be listed as an origin:
   settings add it with ``wildcard_origin_regexes``.
5. Otherwise, any origin, and a warning in the log tells the operator how to
   restrict origins. Naming the UI's address does not restrict them by itself:
   ``FRONTEND_URL`` and ``APP_URL`` also serve the links in emails, and other
   pages may call the API with an API key. ``deploy/setup.sh`` turns
   ``CORS_RESTRICT_TO_UI`` on for a new production install. The switch does not
   restrict an install that has only the loopback ``APP_URL=localhost:<port>``
   compose ships: its UI may be served from another host or port (split
   origins, a LAN address, the E2E stacks), and a list built from the loopback
   default would refuse it.

This module imports only the standard library: settings import it.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Iterable
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

LOCAL_DEV_CORS_ORIGINS = (
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:3031",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3031",
)

ANY_ORIGIN_WARNING = (
    "CORS allows any origin: to allow only your own origins, set "
    "CORS_ALLOWED_ORIGINS, or CORS_RESTRICT_TO_UI=true with FRONTEND_URL (or "
    "APP_URL) set to the UI's public URL."
)


def normalize_cors_origin(raw: str | None) -> str | None:
    """``scheme://host[:port]`` for an http(s) URL or ``host[:port]``, else None.

    A value without a scheme (``app.example.com``, as ``APP_URL`` allows) is
    read as ``https://`` unless its host is loopback, which is ``http://``.
    The default port is dropped; IDNA hosts become ASCII.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        host_part = text.split("/", 1)[0]
        bare = host_part.rsplit(":", 1)[0] if host_part.count(":") == 1 else host_part
        scheme = "http" if _is_loopback_host(bare.strip("[]")) else "https"
        text = f"{scheme}://{text}"
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    hostname = parsed.hostname
    if ":" in hostname:
        host = f"[{hostname.lower()}]"
    else:
        try:
            host = hostname.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _is_loopback_host(host: str) -> bool:
    host = (host or "").strip().lower().strip("[]")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def is_public_origin(origin: str | None) -> bool:
    """True for an origin whose host is not localhost or a loopback address."""
    if not origin:
        return False
    return not _is_loopback_host(urlsplit(origin).hostname or "")


def _unique(values: Iterable[str | None]) -> list[str]:
    out: list[str] = []
    for value in values:
        if value and value not in out:
            out.append(value)
    return out


def wildcard_origin_regexes(origins: Iterable[str] | None) -> list[str]:
    """A ``CORS_ALLOWED_ORIGIN_REGEXES`` entry for each ``scheme://*.host`` origin.

    That is the wildcard form ``CSRF_TRUSTED_ORIGINS`` takes. Other entries are
    skipped: ``resolve_cors_policy`` lists those.
    """
    out: list[str] = []
    for item in origins or []:
        origin = normalize_cors_origin(item) or ""
        scheme, _, host = origin.partition("://*.")
        if host and "*" not in host:
            out.append(rf"^{scheme}://[a-z0-9.-]+\.{re.escape(host)}$")
    return out


def resolve_cors_policy(
    *,
    explicit_origins: Iterable[str] | None,
    origin_regexes: Iterable[str] | None,
    app_base_url: str | None,
    frontend_base_url: str | None,
    base_url: str | None,
    is_local: bool,
    restrict_to_ui: bool = False,
    extra_origins: Iterable[str] | None = None,
    trusted_origins: Iterable[str] | None = None,
    log: logging.Logger | None = None,
) -> tuple[bool, list[str]]:
    """``(allow_all, allowed_origins)``; see the module docstring for the order."""
    raw = [str(item).strip() for item in (explicit_origins or []) if str(item).strip()]
    if "*" in raw:
        return True, []
    explicit = _unique(normalize_cors_origin(item) or item for item in raw)
    if explicit:
        return False, explicit
    if restrict_to_ui:
        if any(str(item).strip() for item in (origin_regexes or [])):
            return False, []

        ui_origins = _unique(
            normalize_cors_origin(url) for url in (frontend_base_url, app_base_url)
        )
        if any(is_public_origin(origin) for origin in ui_origins):
            trusted = [
                normalize_cors_origin(item)
                for item in (*(extra_origins or ()), *(trusted_origins or ()))
            ]
            origins = _unique(
                [
                    *ui_origins,
                    normalize_cors_origin(base_url),
                    # A list of origins has no wildcard form.
                    *(origin for origin in trusted if origin and "*" not in origin),
                ]
            )
            if is_local:
                origins = _unique([*origins, *LOCAL_DEV_CORS_ORIGINS])
            return False, origins

    if not is_local:
        (log or logger).warning(ANY_ORIGIN_WARNING)
    return True, []
