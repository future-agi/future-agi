"""
Configurable storage client factory.

STORAGE_BACKEND selects the backend and is the single source of truth for
URL routing:

  s3     AWS S3. URLs use the virtual-hosted bucket form.
  gcs    GCS via S3-interop HMAC keys. URLs use storage.googleapis.com.
  minio  Self-hosted MinIO (OSS local stack). The backend client talks to
         the internal endpoint (S3_ENDPOINT_URL, e.g. http://minio:9000)
         while browser-facing URLs use MINIO_URL (e.g. http://localhost:9005).
"""

import ipaddress
import json
import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, AnyStr, cast
from urllib.parse import SplitResult, unquote, urlparse, urlsplit
from xml.etree import ElementTree as ET

import structlog
import urllib3
from minio import Minio
from minio.error import MinioException, S3Error

from tfc.utils.ssrf_guard import run_before_deadline
from tfc.utils.storage_config import (
    _parse_endpoint as _parse_endpoint,
)
from tfc.utils.storage_config import (
    _split_endpoint as _split_endpoint,
)
from tfc.utils.storage_config import (
    resolve_legacy_storage,
    resolve_media_credentials,
    resolve_storage_config,
    rewrites_old_links,
)
from tfc.utils.storage_config import (
    storage_http_client as _storage_http_client,
)
from tfc.utils.storage_fallback import FallbackStorage

logger = structlog.get_logger(__name__)

STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "s3").lower()
# The MinIO that the compose files and the Helm chart (bundled mode) run: only
# there does the app keep agent source private in an existing bucket's policy.
STORAGE_BUNDLED = os.getenv("STORAGE_BUNDLED", "false").lower() == "true"
DEFAULT_PRESIGN_EXPIRY = timedelta(minutes=15)
_MAX_PRESIGN_EXPIRY = timedelta(days=7)
_client = None
_presign_clients: dict[str, Minio] = {}


# Where the Standalone app reaches the object storage bundled in its own
# container: nginx on port 9005 in front of VersityGW on port 9007, both on
# loopback.
_BUNDLED_STORE_AUTHORITIES = frozenset(
    f"{host}:{port}"
    for host in ("127.0.0.1", "localhost", "[::1]")
    for port in (9005, 9007)
)


def _is_bundled_store_endpoint(raw_endpoint: str) -> bool:
    """Whether the endpoint is the store bundled in the Standalone container."""
    try:
        authority, _ = _parse_endpoint(raw_endpoint)
    except ValueError:
        return False
    return authority in _BUNDLED_STORE_AUTHORITIES


# The Standalone image bundles VersityGW instead of MinIO and says so with
# STORAGE_BUNDLED_SERVER=versitygw (deploy/standalone/Dockerfile). Its bucket
# policies accept no principal-type condition, so it gets its own denial. Only
# when the app's endpoint is that bundled store: S3_* pointed at another store
# (a compose override) keeps the MinIO behaviour, even with STORAGE_BUNDLED.
BUNDLED_VERSITYGW = (
    STORAGE_BACKEND == "minio"
    and STORAGE_BUNDLED
    and os.getenv("STORAGE_BUNDLED_SERVER", "") == "versitygw"
    and _is_bundled_store_endpoint(
        os.getenv("S3_ENDPOINT") or os.getenv("S3_ENDPOINT_URL") or ""
    )
)


def _configured_authority(raw_endpoint: str) -> tuple[str, bool | None]:
    """Validate like _parse_endpoint, but keep the host[:port] as configured.

    Falcon builds its upload URLs from the MINIO_URL setting (public_base_url),
    and stored URLs are matched to it with IDNA applied on both sides
    (own_bucket_path), so either form of the host is recognised. Generated
    URLs keep the configured (Unicode) form, as they always have; HTTP clients
    and browsers apply IDNA themselves when they connect.
    """
    _, scheme_hint = _parse_endpoint(raw_endpoint)
    parsed, _ = _split_endpoint(raw_endpoint)
    return parsed.netloc, scheme_hint


def public_base_url(raw_endpoint: str) -> str:
    """MINIO_URL as a base to append /<bucket>/<key> to, validated first.

    Falcon has always built its upload URLs this way, keeping MINIO_URL's
    path prefix and configured host form. Surrounding whitespace, trailing
    slashes and any query or fragment are dropped so the result is one URL.
    """
    _parse_endpoint(raw_endpoint)
    parsed, has_scheme = _split_endpoint(raw_endpoint)
    base = parsed.netloc + parsed.path.rstrip("/")
    return f"{parsed.scheme}://{base}" if has_scheme else base


def storage_http_client(
    timeout: urllib3.Timeout | None = None,
    retries: urllib3.Retry | None = None,
) -> urllib3.PoolManager:
    # Preserve ordinary media's existing timeouts, retries and proxy/CA policy.
    # A caller with its own client may pass shorter timeouts and fewer retries;
    # they replace the pool defaults before any connection pool exists.
    http = _storage_http_client(connect_timeout=300, read_timeout=300, retries=5)
    if timeout is not None:
        http.connection_pool_kw["timeout"] = timeout
    if retries is not None:
        http.connection_pool_kw["retries"] = retries
    return http


def get_storage_client() -> Minio:
    """Return the ordinary-media client; never use it for private attachments."""
    global _client
    if _client is None:
        _client = build_storage_client(storage_http_client())
    return _client


def build_storage_client(http_client: urllib3.PoolManager) -> Minio:
    """A new, uncached Minio client for STORAGE_BACKEND over http_client.

    Same endpoint, credentials and region as get_storage_client(); only the
    transport is the caller's. Never use it for private attachments.

    With STORAGE_LEGACY_BACKEND set, the client also reads and deletes on that
    second store (tfc.utils.storage_fallback).
    """
    primary = _backend_client(STORAGE_BACKEND, http_client)
    legacy = resolve_legacy_storage(STORAGE_BACKEND)
    if legacy is None:
        return primary
    return cast(
        Minio,
        FallbackStorage(primary, _backend_client(legacy.backend, http_client), legacy),
    )


def _backend_client(backend: str, http_client: urllib3.PoolManager) -> Minio:
    config = resolve_storage_config(backend=backend)
    credentials = resolve_media_credentials(backend)
    return Minio(
        config.endpoint,
        access_key=credentials.access_key,
        secret_key=credentials.secret_key,
        region=config.region,
        secure=config.secure,
        http_client=http_client,
    )


def reset_storage_client():
    """Reset the cached client. Useful in tests."""
    global _client
    _client = None
    _presign_clients.clear()
    _verified_buckets.clear()
    _checked_bucket_policies.clear()
    _ensured_private_buckets.clear()


def _get_presign_storage_client() -> Minio:
    """Return a Minio client whose host matches what browsers connect to when signing URLs.

    On self-hosted MinIO, ``get_storage_client()`` connects to the internal endpoint
    (``S3_ENDPOINT_URL``, e.g. ``http://minio:9000``), whereas browsers request
    ``MINIO_URL`` (e.g. ``http://localhost:9005``). SigV4 binds the ``Host`` header, so
    signing must happen against ``MINIO_URL`` with an explicit region (no network lookup).
    """
    if STORAGE_BACKEND != "minio":
        return get_storage_client()
    cached = _presign_clients.get("minio")
    if cached is not None:
        return cached
    host, scheme_hint = _parse_endpoint(os.getenv("MINIO_URL", "http://localhost:9005"))
    client = Minio(
        host,
        access_key=os.getenv("S3_ACCESS_KEY") or os.getenv("AWS_ACCESS_KEY_ID", ""),
        secret_key=os.getenv("S3_SECRET_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY", ""),
        region=os.getenv("S3_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1",
        secure=bool(scheme_hint),
        http_client=storage_http_client(),
    )
    _presign_clients["minio"] = client
    return client


def get_presigned_object_url(
    bucket_name: str,
    object_key: str,
    *,
    expires: timedelta = DEFAULT_PRESIGN_EXPIRY,
    response_headers: dict[str, str | list[str] | tuple[str]] | None = None,
    request_date: datetime | None = None,
) -> str:
    """Build a short-lived signed read URL for an object under a private storage prefix."""
    if expires <= timedelta(0) or expires > _MAX_PRESIGN_EXPIRY:
        raise ValueError("Presigned URL expiry must be between 1 second and 7 days")
    client = _get_presign_storage_client()
    kwargs: dict[str, Any] = {"expires": expires}
    if response_headers:
        kwargs["response_headers"] = response_headers
    if request_date is not None:
        kwargs["request_date"] = request_date
    return client.presigned_get_object(bucket_name, object_key, **kwargs)


def get_object_url(bucket_name: str, object_key: str) -> str:
    """Build a browser-reachable URL for the given bucket/key."""
    if STORAGE_BACKEND == "gcs":
        return f"https://storage.googleapis.com/{bucket_name}/{object_key}"

    if STORAGE_BACKEND == "minio":
        host, scheme_hint = _configured_authority(
            os.getenv("MINIO_URL", "http://localhost:9005")
        )
        scheme = "https" if scheme_hint else "http"
        return f"{scheme}://{host}/{bucket_name}/{object_key}"

    region = os.getenv("AWS_DEFAULT_REGION", "us-east-2")
    return f"https://{bucket_name}.s3.{region}.amazonaws.com/{object_key}"


def cloud_object_key(url: str, bucket_name: str) -> str | None:
    """The rest of ``url`` after ``bucket_name``, when it is written exactly as
    get_object_url writes one on S3 or on GCS, else None.

    Saved URLs keep the store they were made on, so after a move both forms
    name files of the same bucket. A MinIO deployment never wrote either.
    """
    if STORAGE_BACKEND == "minio" or not bucket_name:
        return None
    gcs_base = f"https://storage.googleapis.com/{bucket_name}/"
    if url.startswith(gcs_base):
        return url[len(gcs_base) :]
    s3_base = re.match(
        rf"https://{re.escape(bucket_name)}\.s3\.[a-z0-9-]+\.amazonaws\.com/", url
    )
    return url[s3_base.end() :] if s3_base else None


def relink_object(text: str, bucket_name: str, key: str, new_key: str) -> str:
    """``text`` with the file ``key`` replaced by its copy ``new_key``.

    The copy is on the current store. A saved URL of ``key`` may name the
    store it was made on, so a URL in either form (cloud_object_key) is
    replaced whole; any other mention keeps what surrounds the key.
    """
    if STORAGE_BACKEND != "minio":
        new_url = get_object_url(bucket_name, new_key)
        bucket, old = re.escape(bucket_name), re.escape(key)
        text = re.sub(
            rf"https://(?:storage\.googleapis\.com/{bucket}"
            rf"|{bucket}\.s3\.[a-z0-9-]+\.amazonaws\.com)/{old}",
            lambda _: new_url,
            text,
        )
    return text.replace(key, new_key)


# The folders of the upload bucket whose files open by plain URL on either
# cloud store. A saved URL of any other folder stays as it is: written for the
# current store it would be refused there.
_PLAIN_URL_FOLDERS = (
    "tempcust",
    "tempaudio",
    "images",
    "audio",
    "documents",
    "call-recordings",
    "alk-harness",
    "alk-sim",
)
# How far a saved URL is followed after its bucket to see whether it has a
# query. Longer than any object key.
_SAVED_URL_KEY_MAX = 4096
# What a saved URL never holds, so it ends a URL in JSON, CSV, HTML and text.
_SAVED_URL_ENDS = tuple(bytes([char]) for char in b" \t\n\r\f\v\"'<>,")
_SAVED_URL_SCHEME = b"https:"


@lru_cache(maxsize=8)
def _saved_url_patterns(
    backend: str, bucket_name: str
) -> tuple[str, re.Pattern[str], re.Pattern[bytes]]:
    """What every upload-bucket URL written on the store other than ``backend``
    contains, and the pattern of one of _PLAIN_URL_FOLDERS up to its key, for
    str and for bytes.

    The two forms are those of cloud_object_key. Each slash may be escaped by
    backslashes, as in JSON, also JSON inside a JSON string; ``slash`` is one
    as it is written there. A URL with a query (a signed one) does not
    match: its signature is for the host it names.
    """
    bucket = re.escape(bucket_name)
    if backend == "gcs":
        marker = f"{bucket_name}.s3."
        base = rf"{bucket}\.s3\.[a-z0-9-]+\.amazonaws\.com(?P=slash)"
    else:
        marker = "storage.googleapis.com"
        base = rf"storage\.googleapis\.com(?P=slash){bucket}(?P=slash)"
    folders = "|".join(_PLAIN_URL_FOLDERS)
    pattern = (
        rf"https:(?P<slash>\\{{0,8}}/)(?P=slash){base}"
        rf"(?=(?:{folders})(?P=slash))"
        rf"(?!(?:[^\s\"'<>\\,?]|\\{{1,8}}/){{0,{_SAVED_URL_KEY_MAX}}}\?[A-Za-z0-9])"
    )
    return marker, re.compile(pattern, re.ASCII), re.compile(pattern.encode("ascii"))


def relink_saved_urls(text: AnyStr) -> AnyStr:
    """``text`` with every saved URL of the upload bucket that names the other
    cloud store written as get_object_url writes it on the current one.

    Only with STORAGE_REWRITE_OLD_LINKS; otherwise, and when there is no such
    URL, ``text`` itself comes back. Other buckets, folders not in
    _PLAIN_URL_FOLDERS, URLs with a query and percent-encoded URLs are left as
    they are.
    """
    if not text or not rewrites_old_links(STORAGE_BACKEND):
        return text
    from tfc.utils.private_storage import upload_bucket_name

    bucket = upload_bucket_name()
    if not bucket:
        return text
    marker, str_pattern, bytes_pattern = _saved_url_patterns(STORAGE_BACKEND, bucket)
    base = get_object_url(bucket, "")
    if isinstance(text, bytes):
        if marker.encode("ascii") not in text:
            return text
        bytes_base = base.encode("ascii")
        return bytes_pattern.sub(
            lambda url: bytes_base.replace(b"/", url["slash"]), text
        )
    if marker not in text:
        return text
    return str_pattern.sub(lambda url: base.replace("/", url["slash"]), text)


def relink_saved_urls_in(value: Any) -> Any:
    """relink_saved_urls on every string in nested lists and dicts, such as the
    messages of a model call. ``value`` is not changed: what holds a rewritten
    URL is copied, the rest is the same object."""
    if isinstance(value, str):
        return relink_saved_urls(value)
    if isinstance(value, dict):
        fields = {key: relink_saved_urls_in(item) for key, item in value.items()}
        changed = any(fields[key] is not item for key, item in value.items())
        return fields if changed else value
    if isinstance(value, list):
        items = [relink_saved_urls_in(item) for item in value]
        changed = any(new is not old for new, old in zip(items, value, strict=True))
        return items if changed else value
    return value


def saved_url_cut(data: bytes) -> int:
    """Where to cut ``data`` when more follows, so that relink_saved_urls sees
    each URL whole: the start of a URL that may go on, else the end."""
    start = max(0, len(data) - 2 * _SAVED_URL_KEY_MAX)
    last_end = max(data.rfind(end, start) for end in _SAVED_URL_ENDS)
    found = data.find(_SAVED_URL_SCHEME, max(start, last_end + 1))
    if found >= 0:
        return found
    for size in range(len(_SAVED_URL_SCHEME) - 1, 0, -1):
        if data.endswith(_SAVED_URL_SCHEME[:size]):
            return len(data) - size
    return len(data)


def server_reachable_url(file_url: str) -> str:
    """The same object, addressed the way a process inside the deployment can reach it.

    A stored MinIO URL names the browser host, which is not resolvable server side; S3 and GCS
    URLs already are, so they come back unchanged, or as URLs of the current store
    (relink_saved_urls).
    """
    if STORAGE_BACKEND != "minio":
        return relink_saved_urls(file_url)
    try:
        browser_host, _ = _parse_endpoint(
            os.getenv("MINIO_URL", "http://localhost:9005")
        )
        internal_host, internal_secure = _parse_endpoint(
            os.getenv("S3_ENDPOINT_URL", "http://minio:9000")
        )
    except ValueError:
        # Without both endpoints there is nothing to rewrite to; leave the URL
        # as stored rather than failing the caller.
        return file_url
    if browser_host == internal_host:
        return file_url
    parsed = urlparse(file_url)
    try:
        stored_host, _ = _parse_endpoint(parsed.netloc)
    except ValueError:
        return file_url
    if stored_host != browser_host:
        return file_url
    scheme = "https" if internal_secure else "http"
    return parsed._replace(scheme=scheme, netloc=internal_host).geturl()


# What follows the bucket in an S3 host: <bucket>.s3[.<region>].amazonaws.com.
_S3_VIRTUAL_HOST = r"\.s3(?:\.[a-z0-9-]+)?\.amazonaws\.com"
# A slash, backslash or dot written percent-encoded inside a key.
_ENCODED_SEPARATORS = ("%2f", "%5c", "%2e")
# The port a URL of each scheme has when it names none.
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
# MINIO_URL where the environment does not set it (get_object_url,
# server_reachable_url).
_MINIO_URL_DEFAULT = "http://localhost:9005"
# An IP address value (_address_value).
_Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _endpoint_settings() -> tuple[tuple[str, bool], ...]:
    """The MinIO / S3-compatible endpoint settings our object URLs are made
    on, each with whether the storage client connects to it: MINIO_URL as
    get_object_url reads it (the environment, with its default), MINIO_URL as
    tfc.settings.settings holds it (Falcon builds its upload URLs from it,
    with a default of its own), S3_ENDPOINT_URL and S3_ENDPOINT. When
    MINIO_URL is not set the two defaults differ, and URLs on either are
    ours."""
    try:
        from tfc.settings import settings as app_settings
    except ImportError:
        app_settings = None  # type: ignore[assignment]
    settings_minio_url: object = getattr(app_settings, "MINIO_URL", "")
    return (
        (os.getenv("MINIO_URL", _MINIO_URL_DEFAULT), False),
        (settings_minio_url if isinstance(settings_minio_url, str) else "", False),
        (os.getenv("S3_ENDPOINT_URL", ""), True),
        (os.getenv("S3_ENDPOINT", ""), True),
    )


def _address_value(address: object) -> _Address | None:
    """An IP address as one value however it is written: an IPv6 address in
    any spelling and without a zone, an IPv4-mapped IPv6 address as its IPv4
    address. None when ``address`` is not an IP address."""
    try:
        value = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(value, ipaddress.IPv6Address) and value.ipv4_mapped is not None:
        return value.ipv4_mapped
    return value


def _host_form(host: str | None) -> str | None:
    """``host`` as one spelling: lowercase and IDNA for a name, as
    _parse_endpoint writes it, without a trailing dot; an IP address in its
    canonical form (_address_value), IPv6 in brackets. None when it is not a
    usable host."""
    if not host:
        return None
    if ":" in host:
        address = _address_value(host)
        if address is None:
            return None
        return f"[{address}]" if address.version == 6 else str(address)
    try:
        name: str = _parse_endpoint(host)[0].rstrip(".")
    except ValueError:
        return None
    address = _address_value(name)
    return name if address is None else str(address)


def _effective_port(parsed: SplitResult) -> int | None:
    """The port a URL connects to: the one it names, else its scheme's
    default. None when it names something that is not a port: not a number,
    0, or above 65535."""
    try:
        port: int | None = parsed.port
    except ValueError:
        return None
    if port is None:
        return _DEFAULT_PORTS.get(parsed.scheme.lower())
    return port or None


def names_valid_port(url: object) -> bool:
    """False when ``url`` names a port that is not one (not a number, 0, or
    above 65535) or does not parse; True otherwise, including when it names
    no port."""
    try:
        parsed: SplitResult = urlsplit(str(url))
        port: int | None = parsed.port
    except ValueError:
        return False
    return port != 0


def _client_scheme(has_scheme: bool, scheme: str) -> str:
    """The scheme the storage client connects to an S3 endpoint setting with
    (get_storage_client): S3_SECURE when it is set, else the setting's own
    scheme, else HTTPS on S3 and HTTP otherwise."""
    secure_env: str | None = os.getenv("S3_SECURE")
    if secure_env is not None:
        secure: bool = secure_env.lower() == "true"
    elif has_scheme:
        secure = scheme == "https"
    else:
        secure = STORAGE_BACKEND == "s3"
    return "https" if secure else "http"


def _own_endpoints() -> list[tuple[str, frozenset[tuple[str, int]], str]]:
    """(host, listeners, path prefix) of each endpoint setting
    (_endpoint_settings) that names a usable authority. The host is in
    _host_form. The listeners are the (scheme, port) pairs URLs on the
    setting use, each port a number (a scheme's default filled in): the
    setting's own scheme (HTTP without one, as get_object_url and
    server_reachable_url write it) and, for a setting the storage client
    connects to, the scheme it connects with (_client_scheme). The prefix is
    the setting's path as public_base_url keeps it, "" for none."""
    endpoints: list[tuple[str, frozenset[tuple[str, int]], str]] = []
    for raw, client_endpoint in _endpoint_settings():
        try:
            _parse_endpoint(raw)
            parsed, has_scheme = _split_endpoint(raw)
            port: int | None = parsed.port
        except ValueError:
            continue
        host: str | None = _host_form(parsed.hostname)
        if host is None:
            continue
        written: str = parsed.scheme.lower() if has_scheme else "http"
        schemes: set[str] = {written}
        if client_endpoint:
            schemes.add(_client_scheme(has_scheme, written))
        listeners: frozenset[tuple[str, int]] = frozenset(
            (scheme, _DEFAULT_PORTS[scheme] if port is None else port)
            for scheme in schemes
        )
        endpoints.append((host, listeners, parsed.path.rstrip("/")))
    return endpoints


def _after_bucket(path: str, prefix: str, bucket_name: str) -> str | None:
    """The rest of ``path`` after ``<prefix>/<bucket>/``, "" for the bucket
    itself, or None when the path does not name the bucket there."""
    base: str = f"{prefix}/{bucket_name}"
    if path.startswith(base + "/"):
        return path[len(base) + 1 :]
    if path == base or path.startswith(base + "#"):
        return ""
    return None


def own_bucket_path(
    file_url: object, bucket_name: str, *, any_port: bool = False
) -> tuple[str, bool] | None:
    """Where ``file_url`` names ``bucket_name`` on our own storage: (the rest
    of its path after the bucket, whether the URL is in a shape our URLs are
    made in), else None.

    This is the one reading of a storage URL that routing
    (tfc.utils.storage.is_own_storage_url) and key extraction
    (extract_object_key) share:

    - ``<bucket>.s3.<...>.amazonaws.com`` with any path, and
      ``storage.googleapis.com/<bucket>/...``, on any port; in shape only
      without a port and, on S3, as ``<bucket>.s3[.<region>].amazonaws.com``.
    - An endpoint setting (_own_endpoints) with the same host (IDNA applied,
      an IP address in its canonical form) and the same scheme and numeric
      port (a scheme's default filled in), with the bucket right after the
      setting's own path prefix (Falcon's upload URLs keep MINIO_URL's
      prefix) or first in the path. The prefix is tried first, so a prefix
      named like the bucket still gives the key. With ``any_port`` the scheme
      and port are not compared, and a URL on another one is not in shape.
      A port that is not one (0, above 65535, not a number) is never in
      shape.

    A user name, password or query does not change the answer here;
    extract_object_key refuses each of them."""
    if not isinstance(file_url, str) or not bucket_name:
        return None
    try:
        parsed: SplitResult = urlsplit(file_url, allow_fragments=False)
    except ValueError:
        return None
    scheme: str = parsed.scheme.lower()
    host: str | None = _host_form(parsed.hostname)
    if scheme not in _DEFAULT_PORTS or host is None:
        return None
    port: int | None = _effective_port(parsed)
    # parsed.port reads only once _effective_port has found a port.
    no_port_named: bool = port is not None and parsed.port is None
    path: str = parsed.path
    bucket: str = bucket_name.lower()
    if host == f"{bucket}.s3.amazonaws.com" or (
        host.startswith(f"{bucket}.s3.") and host.endswith(".amazonaws.com")
    ):
        s3_host: str = re.escape(bucket) + _S3_VIRTUAL_HOST
        in_shape: bool = no_port_named and bool(re.fullmatch(s3_host, host))
        return path.removeprefix("/"), in_shape
    if host == "storage.googleapis.com":
        rest: str | None = _after_bucket(path, "", bucket_name)
        return None if rest is None else (rest, no_port_named)
    found: tuple[str, bool] | None = None
    for own_host, listeners, prefix in _own_endpoints():
        same_port: bool = port is not None and (scheme, port) in listeners
        if own_host != host or not (same_port or any_port):
            continue
        for own_prefix in dict.fromkeys((prefix, "")):
            rest = _after_bucket(path, own_prefix, bucket_name)
            if rest is None:
                continue
            if same_port:
                return rest, True
            found = found or (rest, False)
            break
    return found


# Layers of percent-encoding read from a path on our storage host
# (on_own_storage_host). Generated URLs carry none.
_PATH_DECODE_ROUNDS: int = 4


def on_own_storage_host(url: object, bucket_name: str) -> bool:
    """Whether ``url`` names ``bucket_name`` on one of our storage hosts, on
    any port (own_bucket_path with ``any_port``), whether or not an object
    key parses from it. The path is also read as an HTTP client or a reverse
    proxy may send it: percent-decoded, with ``.``, ``..`` and empty
    segments collapsed. Such a URL is read only with the storage client, and
    only when its key parses (extract_object_key); it is never downloaded
    over HTTP as an external URL.

    Only a host of ours is decoded, and at most ``_PATH_DECODE_ROUNDS``
    times: a path on our host still encoded after that counts as ours."""
    if not isinstance(url, str) or not bucket_name:
        return False
    if own_bucket_path(url, bucket_name, any_port=True) is not None:
        return True
    try:
        parsed: SplitResult = urlsplit(url)
    except ValueError:
        return False
    bucket_root: str = parsed._replace(
        path=f"/{bucket_name}/", query="", fragment=""
    ).geturl()
    if own_bucket_path(bucket_root, bucket_name, any_port=True) is None:
        return False
    path: str = parsed.path
    decoded: str = unquote(path)
    rounds: int = 1
    while decoded != path:
        if rounds > _PATH_DECODE_ROUNDS:
            return True
        path, decoded = decoded, unquote(decoded)
        rounds += 1
    segments: list[str] = []
    for part in path.replace("\\", "/").split("/"):
        if part == "..":
            if segments:
                segments.pop()
        elif part not in ("", "."):
            segments.append(part)
    collapsed: str = parsed._replace(path="/" + "/".join(segments)).geturl()
    return own_bucket_path(collapsed, bucket_name, any_port=True) is not None


def _shared_provider_host(host: str) -> bool:
    """Whether ``host`` serves every customer's buckets of a cloud provider
    (AWS S3, GCS): its addresses are not ours alone."""
    if host in ("amazonaws.com", "storage.googleapis.com"):
        return True
    return host.endswith(".amazonaws.com")


_ENDPOINT_LOOKUP_TIMEOUT_SECONDS = 5.0
_ENDPOINT_RESOLVERS = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="storage-endpoint-resolver"
)
_ENDPOINT_RESOLVER_SLOTS = threading.BoundedSemaphore(4)


def _storage_endpoint_addresses() -> set[tuple[_Address | None, int]]:
    """(address, port) of every listener of every endpoint setting
    (_own_endpoints): each address its host resolves to now, on each port
    URLs on it use. A host that does not resolve adds none; a lookup that
    times out records a ``(None, port)`` wildcard for its listener ports so
    restricted reads refuse connections on those ports rather than treating
    the timeout as empty. Hosts of a cloud provider shared by every customer
    (_shared_provider_host) are left out."""
    addresses: set[tuple[_Address | None, int]] = set()
    for host, listeners, _ in _own_endpoints():
        if _shared_provider_host(host):
            continue
        deadline = time.monotonic() + _ENDPOINT_LOOKUP_TIMEOUT_SECONDS
        try:
            answers = run_before_deadline(
                socket.getaddrinfo,
                (host.strip("[]"), None),
                deadline,
                pool=_ENDPOINT_RESOLVERS,
                slots=_ENDPOINT_RESOLVER_SLOTS,
            )
        except TimeoutError:
            addresses.update((None, port) for _, port in listeners)
            continue
        except (OSError, UnicodeError):
            continue
        for answer in answers:
            address = _address_value(answer[4][0])
            if address is None:
                continue
            addresses.update((address, port) for _, port in listeners)
    return addresses


def storage_endpoint_address(address: str, port: int) -> bool:
    """Whether ``address`` on ``port`` is where a configured storage endpoint
    listens (_storage_endpoint_addresses), comparing addresses as values
    (_address_value). A download made on a URL's say-so is refused there
    (tfc.utils.ssrf_guard.safe_fetch ``refuse_address``), so a spelling of a
    storage address that own_bucket_path does not read as ours (another
    name, an IP literal) is not fetched over HTTP either."""
    value = _address_value(address)
    if value is None:
        return False
    endpoints = _storage_endpoint_addresses()
    return (value, port) in endpoints or (None, port) in endpoints


def extract_object_key(file_url: str, bucket_name: str) -> str | None:
    """The object key of a URL into ``bucket_name`` on our own storage, else None.

    Only URLs own_bucket_path finds in shape are read, and the key comes from
    the parsed path alone: ``<bucket>.s3[.<region>].amazonaws.com/<key>``,
    ``storage.googleapis.com/<bucket>/<key>``, or ``<endpoint>/<bucket>/<key>``
    on MINIO_URL, S3_ENDPOINT_URL or S3_ENDPOINT (same host, scheme and
    port), also after the endpoint's own path prefix. None for a user name or
    password, a port the shape does not carry, a query string, a backslash,
    an encoded slash, backslash or dot, an empty, ``.`` or ``..`` segment, and
    a bucket named anywhere else in the path. A ``#`` stays in the key: generated keys
    keep an uploaded file's name unencoded.
    """
    if not isinstance(file_url, str) or not bucket_name:
        return None
    if "?" in file_url or "\\" in file_url:
        return None
    try:
        parsed: SplitResult = urlsplit(file_url, allow_fragments=False)
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    location: tuple[str, bool] | None = own_bucket_path(file_url, bucket_name)
    if location is None or not location[1]:
        return None
    key: str = location[0]
    if any(code in key.lower() for code in _ENCODED_SEPARATORS):
        return None
    if any(part in ("", ".", "..") for part in key.split("/")):
        return None
    return key


ANONYMOUS_READ_ACTION = "s3:GetObject"

# Prefixes the app reads only with its own keys or serves through short-lived
# signed URLs. A new prefix read that way goes here.
PRIVATE_PREFIXES = (
    # Agent code: fix runs, uploaded sources, connected repository checkouts,
    # chat workspaces and the contracts read from them.
    "agent-fix/",
    "harness-sources/",
    "code-archives/",
    "harness-conversations/",
    "falcon-ai/",
    "agent-contracts/",
    # Harness archives and records built around the agent.
    "harness-environments/",
    "harness-suites/",
    "harness-authoring/",
    "harness-sealed/",
    "harness-assembled/",
    "harness-bundles/",
    "harness-bundle-uploads/",
    "harness-releases/",
    "harness-customizations/",
    "harness-diagnostics/",
    "harness-build-checkpoints/",
    # Source files and design documents chosen for an environment.
    "environment-source-imports/",
    "environment-source-snapshots/",
    "harness-design-documents/",
    # Trial visual media (browser/desktop screenshots and replay videos) that may capture
    # authenticated portals and must only be served through short-lived presigned URLs.
    "harness-trial-media/",
    # Knowledge base files: models read them through short-lived signed URLs,
    # users through the authenticated download route.
    "knowledge-base/",
    # RL training/session logs and approved environment contracts.
    "rl-logs/",
    "environment-contracts/",
    # Dataset comparison page snapshots read only by the backend.
    "compare/",
)
PRIVATE_OBJECTS_SID = "PrivateObjectsNotAnonymous"

# Buckets whose anonymous policy this process has already checked.
_checked_bucket_policies: set[str] = set()
# Private buckets this process has already ensured exist without anonymous access.
_ensured_private_buckets: set[str] = set()
_verified_buckets: set[str] = set()

# What a bucket-policy call can raise besides an S3 answer: a refused or timed-out
# connection is urllib3's MaxRetryError (not an OSError); an answer that is not
# storage (a proxy's error page, a cut-off body) is a MinioException other than
# S3Error, or ElementTree's ParseError.
_STORAGE_POLICY_ERRORS = (
    MinioException,
    OSError,
    RuntimeError,
    ValueError,
    urllib3.exceptions.HTTPError,
    ET.ParseError,
)

# The startup check waits this long for storage that may not be there (offline
# callers such as the update rehearsal's loader) instead of the cached client's
# 300 s waits and five retries.
_STARTUP_STORAGE_TIMEOUT = (2, 5)

# After a startup check that storage did not answer in time, one more try after
# each of these many seconds, in the background, then the first upload decides.
_STARTUP_RETRY_GAPS = (5, 15, 30, 60, 120)
# Buckets with a retry thread running, so a second startup call for the same
# bucket does not start a second one.
_startup_retry_lock = threading.Lock()
_startup_retry_buckets: set[str] = set()


def _anonymous_read_statement(bucket_name: str) -> dict:
    """Anyone may download an object by its URL, and do nothing else.

    Stored files reach browsers as plain object URLs (get_object_url), so
    anonymous reads are needed. Uploads, overwrites, deletes and listings all
    go through the backend's own credentials. _private_objects_statement takes
    agent source back out.
    """
    return {
        "Effect": "Allow",
        "Principal": {"AWS": ["*"]},
        "Action": [ANONYMOUS_READ_ACTION],
        "Resource": [f"arn:aws:s3:::{bucket_name}/*"],
    }


def _private_objects_statement(bucket_name: str) -> dict:
    """Nobody may download agent source by its URL, whatever an Allow says.

    Anonymous callers only: on S3 a Deny for "*" with no condition also refuses
    the backend's own signed and presigned reads. Keep the key lowercase: MinIO
    refuses "aws:PrincipalType" as a MalformedPolicy and accepts only
    "aws:principaltype"; AWS key names are case-insensitive. Values are lists,
    as MinIO stores them.

    The bundled VersityGW refuses any policy naming that key, and needs no
    condition: it applies a bucket policy to unsigned requests only, and the
    app signs (and presigns) with the gateway's root keys, which no bucket
    policy applies to.
    """
    statement = {
        "Sid": PRIVATE_OBJECTS_SID,
        "Effect": "Deny",
        "Principal": {"AWS": ["*"]},
        "Action": [ANONYMOUS_READ_ACTION],
        "Resource": [
            f"arn:aws:s3:::{bucket_name}/{prefix}*" for prefix in PRIVATE_PREFIXES
        ],
    }
    if not BUNDLED_VERSITYGW:
        statement["Condition"] = {"StringEquals": {"aws:principaltype": ["Anonymous"]}}
    return statement


def _bucket_policy(bucket_name: str) -> dict:
    """The whole policy of a bucket the app owns."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            _anonymous_read_statement(bucket_name),
            _private_objects_statement(bucket_name),
        ],
    }


def _same_statement(stored: dict, wanted: dict) -> bool:
    # MinIO keeps resources as a set, so their order comes back changed.
    return {**stored, "Resource": sorted(stored.get("Resource") or [])} == {
        **wanted,
        "Resource": sorted(wanted["Resource"]),
    }


def _is_anonymous(principal) -> bool:
    if principal == "*":
        return True
    if isinstance(principal, dict):
        aws = principal.get("AWS")
        return aws == "*" or (isinstance(aws, list) and "*" in aws)
    return False


def _restrict_anonymous_access(
    policy: dict, bucket_name: str, *, private_objects: bool
) -> dict | None:
    """The policy with anonymous access cut down to object reads, or None if it
    already is. With private_objects, reads of agent source are refused too.
    Statements for named principals are kept."""
    statements = policy.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    private = _private_objects_statement(bucket_name)
    ours = [s for s in statements if s.get("Sid") == PRIVATE_OBJECTS_SID]
    private_current = not private_objects or (
        len(ours) == 1 and _same_statement(ours[0], private)
    )
    kept, too_broad = [], False
    for statement in statements:
        if private_objects and statement.get("Sid") == PRIVATE_OBJECTS_SID:
            # Put back below with today's prefixes, so there is only ever one.
            continue
        if statement.get("Effect") == "Allow" and _is_anonymous(
            statement.get("Principal")
        ):
            actions = statement.get("Action") or []
            if isinstance(actions, str):
                actions = [actions]
            if any(action != ANONYMOUS_READ_ACTION for action in actions):
                too_broad = True
                continue
        kept.append(statement)
    if not too_broad and private_current:
        return None
    if too_broad and not any(
        statement.get("Effect") == "Allow" and _is_anonymous(statement.get("Principal"))
        for statement in kept
    ):
        kept.append(_anonymous_read_statement(bucket_name))
    if private_objects:
        kept.append(private)
    return {**policy, "Statement": kept}


def _tighten_existing_bucket_policy(client: Minio, bucket_name: str) -> bool:
    """Buckets created by earlier releases let anyone list, overwrite and delete
    every object; on the bundled MinIO, also read agent source by URL. Cut that
    back; never fail the caller. False when the policy could not be read or
    written for a reason that may pass, so the next call tries again."""
    try:
        current = client.get_bucket_policy(bucket_name)
    except Exception as exc:
        if (
            BUNDLED_VERSITYGW
            and isinstance(exc, S3Error)
            and exc.code == "NoSuchBucketPolicy"
        ):
            # The bundled store's bucket is the app's, so it gets the whole
            # policy: without one nobody can read any object by its URL (a
            # bucket migrated from MinIO whose policy VersityGW refused, say).
            return _write_missing_bucket_policy(client, bucket_name)
        # The storage's own answer (NoSuchBucketPolicy, AccessDenied) stays the
        # same on the next call; a dropped connection may not.
        logger.debug(
            "storage_bucket_policy_unreadable", bucket=bucket_name, error=str(exc)
        )
        return isinstance(exc, S3Error)
    try:
        restricted = _restrict_anonymous_access(
            json.loads(current), bucket_name, private_objects=STORAGE_BUNDLED
        )
    except (TypeError, ValueError, AttributeError):
        return True
    if restricted is None:
        return True
    try:
        client.set_bucket_policy(bucket_name, json.dumps(restricted))
    except Exception as exc:
        logger.warning(
            "storage_bucket_policy_tighten_failed", bucket=bucket_name, error=str(exc)
        )
        return False
    logger.warning(
        "storage_bucket_policy_tightened",
        bucket=bucket_name,
        detail="anonymous access is limited to object reads",
    )
    return True


def _write_missing_bucket_policy(client: Minio, bucket_name: str) -> bool:
    """Give an existing bucket of the bundled store its whole policy; never fail
    the caller. False when the write failed, so the next call tries again."""
    try:
        client.set_bucket_policy(bucket_name, json.dumps(_bucket_policy(bucket_name)))
    except _STORAGE_POLICY_ERRORS as exc:
        logger.warning(
            "storage_bucket_policy_write_failed", bucket=bucket_name, error=str(exc)
        )
        return False
    logger.info(
        "storage_bucket_policy_written",
        bucket=bucket_name,
        detail="the bucket had no policy",
    )
    return True


def ensure_bucket(client: Minio, bucket_name: str) -> None:
    """Create the bucket if needed, readable (not writable or listable) by URL,
    except agent source. Policy only applies on S3/MinIO."""
    if STORAGE_BACKEND == "gcs":
        # GCS buckets are pre-created via Terraform with IAM — skip
        return
    if bucket_name in _verified_buckets and (
        STORAGE_BACKEND != "minio" or bucket_name in _checked_bucket_policies
    ):
        return
    if bucket_name not in _verified_buckets:
        if not callable(getattr(client, "bucket_exists", None)):
            return
        try:
            exists = client.bucket_exists(bucket_name)
        except S3Error as exc:
            # External S3 buckets pre-provisioned by operators may only grant
            # object-level permissions without HeadBucket/ListBucket.
            if exc.code in {"AccessDenied", "Forbidden"}:
                logger.debug(
                    "storage_bucket_exists_check_forbidden",
                    bucket=bucket_name,
                    code=exc.code,
                )
                return
            raise
        if not exists:
            try:
                client.make_bucket(bucket_name)
            except S3Error as exc:
                # Another worker created it between the check and here. Only this
                # code means ours: BucketAlreadyExists is someone else's bucket.
                if exc.code != "BucketAlreadyOwnedByYou":
                    raise
            _verified_buckets.add(bucket_name)
            try:
                client.set_bucket_policy(
                    bucket_name, json.dumps(_bucket_policy(bucket_name))
                )
            except _STORAGE_POLICY_ERRORS as exc:
                logger.warning(
                    "storage_bucket_policy_create_failed",
                    bucket=bucket_name,
                    error=str(exc),
                )
                return
            _checked_bucket_policies.add(bucket_name)
            return
        _verified_buckets.add(bucket_name)
    # MinIO only: an operator's own S3 bucket policy is theirs. Once per process,
    # counted only when the policy is known to be as tight as it gets.
    if (
        STORAGE_BACKEND == "minio"
        and bucket_name not in _checked_bucket_policies
        and _tighten_existing_bucket_policy(client, bucket_name)
    ):
        _checked_bucket_policies.add(bucket_name)


def _strip_anonymous_allow_from_private_bucket(client: Minio, bucket_name: str) -> bool:
    """Ensure a bundled private MinIO bucket has no anonymous Allow policy."""
    try:
        current = client.get_bucket_policy(bucket_name)
    except (S3Error, OSError, RuntimeError, ValueError) as exc:
        logger.debug(
            "private_bucket_policy_unreadable", bucket=bucket_name, error=str(exc)
        )
        return isinstance(exc, S3Error)
    try:
        policy = json.loads(current)
    except (TypeError, ValueError):
        return True
    statements = policy.get("Statement") or []
    if isinstance(statements, dict):
        statements = [statements]
    kept = [
        stmt
        for stmt in statements
        if not (stmt.get("Effect") == "Allow" and _is_anonymous(stmt.get("Principal")))
    ]
    if len(kept) == len(statements):
        return True
    try:
        if kept:
            client.set_bucket_policy(
                bucket_name, json.dumps({**policy, "Statement": kept})
            )
        elif hasattr(client, "delete_bucket_policy"):
            client.delete_bucket_policy(bucket_name)
        else:
            client.set_bucket_policy(
                bucket_name, json.dumps({**policy, "Statement": []})
            )
    except (S3Error, OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "private_bucket_policy_strip_failed", bucket=bucket_name, error=str(exc)
        )
        return False
    logger.warning(
        "private_bucket_anonymous_policy_removed",
        bucket=bucket_name,
    )
    return True


def ensure_private_bucket(
    client: Minio,
    bucket_name: str,
    *,
    upload_bucket: str | None = None,
) -> None:
    """Ensure a dedicated private bucket exists without anonymous access.

    On GCS, buckets are provisioned with IAM and HMAC keys may lack ListBucket,
    so this is a no-op. During single-bucket deprecation fallback (when
    ``bucket_name`` equals ``upload_bucket``), delegates to ``ensure_bucket``
    so the shared upload bucket keeps its private-prefix Deny policy.
    """
    if STORAGE_BACKEND == "gcs":
        return
    if upload_bucket and bucket_name.lower() == upload_bucket.lower():
        ensure_bucket(client, bucket_name)
        return
    if bucket_name in _ensured_private_buckets:
        return
    if not callable(getattr(client, "bucket_exists", None)):
        return
    try:
        exists = client.bucket_exists(bucket_name)
    except S3Error as exc:
        # External S3 buckets pre-provisioned by operators may only grant
        # object-level permissions without HeadBucket/ListBucket.
        if exc.code in {"AccessDenied", "Forbidden"}:
            logger.debug(
                "private_bucket_exists_check_forbidden",
                bucket=bucket_name,
                code=exc.code,
            )
            _ensured_private_buckets.add(bucket_name)
            return
        raise
    if not exists:
        try:
            client.make_bucket(bucket_name)
        except S3Error as exc:
            if exc.code != "BucketAlreadyOwnedByYou":
                raise
        _ensured_private_buckets.add(bucket_name)
        return
    if STORAGE_BUNDLED and STORAGE_BACKEND == "minio":
        if _strip_anonymous_allow_from_private_bucket(client, bucket_name):
            _ensured_private_buckets.add(bucket_name)
        return
    _ensured_private_buckets.add(bucket_name)


def _try_startup_tighten(target_bucket: str) -> str:
    """One bounded attempt, on a client of its own. "done" when the bucket is
    tightened, "absent" when there is no bucket (the first upload makes it, with
    its policy), "retry" when storage did not answer in time or at all."""
    http_client = None
    try:
        # Its own short-lived client: the cached one would wait up to 300 s a
        # request and retry five times, holding django.setup() past a caller's deadline.
        connect, read = _STARTUP_STORAGE_TIMEOUT
        http_client = storage_http_client(
            timeout=urllib3.Timeout(connect=connect, read=read),
            retries=urllib3.Retry(total=0),
        )
        client = build_storage_client(http_client)
        if not client.bucket_exists(target_bucket):
            return "absent"
        if _tighten_existing_bucket_policy(client, target_bucket):
            _checked_bucket_policies.add(target_bucket)
            return "done"
    except _STORAGE_POLICY_ERRORS as exc:
        logger.warning(
            "storage_bucket_policy_startup_tighten_failed",
            bucket=target_bucket,
            error=str(exc),
        )
    finally:
        if http_client is not None:
            http_client.clear()
    return "retry"


def _retry_startup_tighten(target_bucket: str, gaps: tuple[float, ...]) -> None:
    try:
        for gap in gaps:
            time.sleep(gap)
            # The first storage call (ensure_bucket) does the same work, and the
            # settings may have changed under a test; either way nothing is left.
            if (
                target_bucket in _checked_bucket_policies
                or not STORAGE_BUNDLED
                or STORAGE_BACKEND != "minio"
            ):
                return
            if _try_startup_tighten(target_bucket) != "retry":
                return
    finally:
        with _startup_retry_lock:
            _startup_retry_buckets.discard(target_bucket)


def tighten_bundled_bucket_policy_on_startup(bucket_name: str | None = None) -> bool:
    """Tighten the bundled MinIO upload bucket policy on app startup so upgraded
    installs immediately protect newly added private prefixes without waiting for
    the next upload. Never raises on startup.

    Storage that was too slow or not there yet is tried again in the background
    (a bucket from an older release stays loose until it is tightened), by one
    thread per bucket. A process that forks after this call loses that thread; its
    first upload still tightens the bucket (ensure_bucket)."""
    if not STORAGE_BUNDLED or STORAGE_BACKEND != "minio":
        return False
    target_bucket = (
        bucket_name
        or os.getenv("UPLOAD_BUCKET_NAME", "").strip()
        or os.getenv("S3_BUCKET", "").strip()
        or "futureagi"
    )
    if not target_bucket or target_bucket in _checked_bucket_policies:
        return False
    outcome = _try_startup_tighten(target_bucket)
    gaps = tuple(_STARTUP_RETRY_GAPS)
    if outcome == "retry" and gaps:
        with _startup_retry_lock:
            if target_bucket in _startup_retry_buckets:
                return False
            _startup_retry_buckets.add(target_bucket)
        try:
            # A daemon: a short-lived caller of django.setup() (bootstrap, a
            # consumer's startup, a management command) must be able to exit
            # without waiting for the gaps to run out.
            threading.Thread(
                target=_retry_startup_tighten,
                args=(target_bucket, gaps),
                name="storage-startup-tighten-retry",
                daemon=True,
            ).start()
        except RuntimeError:
            # No new threads (the interpreter is shutting down): the first upload
            # tightens the bucket, as before.
            with _startup_retry_lock:
                _startup_retry_buckets.discard(target_bucket)
    return outcome == "done"


def ensure_bundled_private_bucket_on_startup(bucket_name: str | None = None) -> bool:
    """Create the bundled MinIO private bucket on app startup with no anonymous
    access so fresh and upgraded local installs start with both buckets ready.
    Never raises on startup."""
    if not STORAGE_BUNDLED or STORAGE_BACKEND != "minio":
        return False
    upload_bucket = (
        os.getenv("UPLOAD_BUCKET_NAME", "").strip()
        or os.getenv("S3_BUCKET", "").strip()
        or "futureagi"
    )
    explicit = bucket_name or os.getenv("PRIVATE_STORAGE_BUCKET", "").strip()
    if explicit:
        target_bucket = explicit
    else:
        target_bucket = (
            f"{upload_bucket}-private"
            if upload_bucket.lower() == "futureagi-private"
            else "futureagi-private"
        )
    if target_bucket.lower() == upload_bucket.lower():
        return False
    http_client = None
    try:
        # Same short-lived client as the upload-bucket startup check, so storage
        # that is not there cannot hold django.setup() for minutes.
        connect, read = _STARTUP_STORAGE_TIMEOUT
        http_client = storage_http_client(
            timeout=urllib3.Timeout(connect=connect, read=read),
            retries=urllib3.Retry(total=0),
        )
        client = build_storage_client(http_client)
        ensure_private_bucket(client, target_bucket, upload_bucket=upload_bucket)
        return True
    except _STORAGE_POLICY_ERRORS as exc:
        logger.warning(
            "private_bucket_startup_ensure_failed",
            bucket=target_bucket,
            error=str(exc),
        )
    finally:
        if http_client is not None:
            http_client.clear()
    return False
