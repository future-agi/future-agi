"""The script a script scenario is built from: checking and loading its URL.

A script uploaded through the app (``/model-hub/upload-file/``) is an object in
our upload bucket at ``tempcust/<organization id>/<uuid>.<ext>``, addressed by
the URL ``get_object_url`` built for it. On the self-hosted stack that URL
names the browser-facing MinIO host (``http://localhost:9005`` by default),
which the server cannot and must not fetch over HTTP. Such a URL is accepted
only when it is exactly that shape and the key is under the caller's own
organization; the object is then read with the storage client, by bucket and
key. Any other URL into the upload bucket in a form the app builds or
``is_own_storage_url`` recognises is refused, never fetched.

Every other URL is loaded through ``tfc.utils.ssrf_guard.safe_fetch``: the host
is resolved once, every address it resolves to must be public, the connection
goes to that address, and every redirect hop is checked the same way. The body
is read up to ``SCRIPT_MAX_BYTES`` within ``SCRIPT_FETCH_TIMEOUT_SECONDS``.

Whatever stops a script from loading, the caller sees the same outcome
(``None`` from ``fetch_script``, ``SCRIPT_UNAVAILABLE`` in ``script_info``).
The reason is logged here only, with the URL's query string left out.
"""

import re
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog
from django.conf import settings

from tfc.utils import storage_client
from tfc.utils.ssrf_guard import (
    HostNotResolved,
    IPClass,
    SsrfBlocked,
    classify_ip,
    safe_fetch,
)
from tfc.utils.ssrf_httpx import refuse_internal_name
from tfc.utils.storage import is_own_storage_url, upload_key_prefix

logger = structlog.get_logger(__name__)

SCRIPT_URL_SCHEMES = ("http", "https")
SCRIPT_MAX_BYTES = 1024 * 1024
SCRIPT_FETCH_TIMEOUT_SECONDS = 30
_READ_CHUNK_BYTES = 64 * 1024

SCRIPT_URL_NOT_ALLOWED = (
    "script_url must be an http(s) URL on a public host, without a user name "
    "or password."
)

SCRIPT_LOADED = "loaded"
SCRIPT_UNAVAILABLE = "unavailable"

# The last part of an upload's generated key: <uuid4>.<extension>.
_UPLOAD_NAME = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.[a-z0-9]{1,8}"
)
_ORGANIZATION_ID = re.compile(r"[0-9A-Za-z-]{1,64}")


class _ScriptNotLoaded(Exception):
    """A fetch that finished but gave no usable script."""

    def __init__(self, reason: str, status_code: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


def _upload_bucket() -> str:
    return getattr(settings, "UPLOAD_BUCKET_NAME", "") or ""


def _own_upload_key(url: str, organization_id: Any) -> str | None:
    """The object key when ``url`` is an upload of ``organization_id``, else None.

    The URL must be exactly what ``get_object_url`` builds for the upload
    bucket and a key ``tempcust/<organization_id>/<uuid>.<ext>``: our storage
    origin as configured (scheme, host and port), no user name, no other
    bucket or prefix, nothing encoded, no query or fragment. A script saved
    before uploads moved between S3 and GCS keeps its old form of that URL
    (``cloud_object_key``); it too is read by its key, never fetched.
    """
    bucket = _upload_bucket()
    organization = str(organization_id) if organization_id else ""
    if not bucket or not _ORGANIZATION_ID.fullmatch(organization):
        return None
    prefix = upload_key_prefix(organization) + "/"
    try:
        base = storage_client.get_object_url(bucket, prefix)
    except ValueError:
        return None
    if not url.startswith(base):
        moved_key = storage_client.cloud_object_key(url, bucket) or ""
        moved_name = moved_key.removeprefix(prefix)
        if moved_name == moved_key or not _UPLOAD_NAME.fullmatch(moved_name):
            return None
        return moved_key
    name = url[len(base) :]
    if not _UPLOAD_NAME.fullmatch(name):
        return None
    key = prefix + name
    if storage_client.get_object_url(bucket, key) != url:
        return None
    return key


def _names_upload_bucket(url: str) -> bool:
    """Whether ``url`` points into our upload bucket in a form the app builds
    (``get_object_url``) or ``is_own_storage_url`` recognises."""
    bucket = _upload_bucket()
    if not bucket:
        return False
    if is_own_storage_url(url, bucket):
        return True
    try:
        base = storage_client.get_object_url(bucket, "")
    except ValueError:
        return False
    return url.lower().startswith(base.lower())


def script_url_error(url: Any, organization_id: Any = None) -> str | None:
    """Why ``url`` cannot be a script URL, or None when it may be saved.

    Looks only at the URL as written (scheme, credentials, host name, an IP
    literal); nothing is resolved. The fetch checks the resolved address again
    every time, since a name can resolve differently later. A URL into our
    upload bucket is accepted only as an upload of ``organization_id``.
    """
    if not isinstance(url, str) or not url:
        return SCRIPT_URL_NOT_ALLOWED
    if "\\" in url or any(ord(char) < 33 or ord(char) == 127 for char in url):
        return SCRIPT_URL_NOT_ALLOWED
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on an invalid port
    except ValueError:
        return SCRIPT_URL_NOT_ALLOWED
    if parts.scheme.lower() not in SCRIPT_URL_SCHEMES:
        return SCRIPT_URL_NOT_ALLOWED
    if parts.username is not None or parts.password is not None:
        return SCRIPT_URL_NOT_ALLOWED
    if not host:
        return SCRIPT_URL_NOT_ALLOWED
    if _own_upload_key(url, organization_id) is not None:
        return None  # read with the storage client, never over HTTP
    if _names_upload_bucket(url):
        # Another organization's upload, another prefix of the bucket, or a
        # shape the app never builds. Never fetched, over HTTP or otherwise.
        return SCRIPT_URL_NOT_ALLOWED
    try:
        refuse_internal_name(host)
    except SsrfBlocked:
        return SCRIPT_URL_NOT_ALLOWED
    try:
        ip_class = classify_ip(host)
    except ValueError:
        return None  # a host name; its addresses are checked at fetch time
    if ip_class is not IPClass.PUBLIC:
        return SCRIPT_URL_NOT_ALLOWED
    return None


def loggable_url(url: Any) -> str:
    """``url`` without credentials, query string or fragment, for logs."""
    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable>"
    return f"{parts.scheme}://{host}{port}{parts.path}"


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, _ScriptNotLoaded):
        return exc.reason
    if isinstance(exc, HostNotResolved):
        return "unresolved"
    if isinstance(exc, SsrfBlocked):
        return "refused"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ValueError) and "byte limit" in str(exc):
        return "too_large"
    return "error"


def _read_upload(key: str) -> tuple[bytes, str]:
    """An uploaded object's body and Content-Type, read with the storage
    client. At most ``SCRIPT_MAX_BYTES`` + 1 bytes are read."""
    response = storage_client.get_storage_client().get_object(_upload_bucket(), key)
    try:
        chunks = []
        total = 0
        while total <= SCRIPT_MAX_BYTES:
            chunk = response.read(min(_READ_CHUNK_BYTES, SCRIPT_MAX_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > SCRIPT_MAX_BYTES:
            raise _ScriptNotLoaded("too_large")
        headers = getattr(response, "headers", None) or {}
        return b"".join(chunks), headers.get("Content-Type", "")
    finally:
        response.close()
        release_conn = getattr(response, "release_conn", None)
        if callable(release_conn):
            release_conn()


def _fetch_url(url: str) -> tuple[bytes, str]:
    response = safe_fetch(
        url,
        method="GET",
        timeout=SCRIPT_FETCH_TIMEOUT_SECONDS,
        total_timeout=SCRIPT_FETCH_TIMEOUT_SECONDS,
        max_bytes=SCRIPT_MAX_BYTES,
        allowed_schemes=SCRIPT_URL_SCHEMES,
    )
    if not 200 <= response.status_code < 300:
        raise _ScriptNotLoaded("status", response.status_code)
    # safe_fetch has already removed any Content-Encoding.
    return response.content, response.headers.get("Content-Type", "")


def fetch_script(url: str | None, organization_id: Any = None) -> str | None:
    """The script text at ``url``, or None when it cannot be loaded.

    ``organization_id`` is the scenario's organization: an upload is loaded
    only when it is that organization's own. Never raises. A refused URL or
    address, a name that does not resolve, a timeout, a non-2xx answer, a
    missing object, a body over ``SCRIPT_MAX_BYTES`` and an empty body all
    return None, so the caller cannot tell them apart.
    """
    source = "url"
    try:
        if not url or script_url_error(url, organization_id):
            raise _ScriptNotLoaded("refused")
        key = _own_upload_key(url, organization_id)
        if key is not None:
            source = "storage"
            content, content_type = _read_upload(key)
        else:
            content, content_type = _fetch_url(url)
        # httpx decodes with the declared charset; nothing is sent here.
        text = httpx.Response(
            200, headers={"Content-Type": content_type}, content=content
        ).text
        if not text.strip():
            raise _ScriptNotLoaded("empty")
        return text
    except Exception as exc:  # noqa: BLE001 - one outcome for every failure
        # A boundary: any failure, whatever its type, must look the same to
        # the caller, and an exception escaping here would carry its text into
        # the scenario's failure message.
        logger.warning(
            "scenario_script_not_loaded",
            url=loggable_url(url),
            source=source,
            reason=_failure_reason(exc),
            error_type=type(exc).__name__,
            status_code=getattr(exc, "status_code", None),
        )
        return None


def script_info(script_url: str | None, script_content: str | None) -> dict[str, Any]:
    """What a saved graph records about its script: whether one was asked for
    and loaded. A script that was asked for but not loaded always records the
    same value, whatever the reason."""
    if not script_url:
        return {"has_script": False}
    if script_content:
        return {"has_script": True, "status": SCRIPT_LOADED}
    return {"has_script": False, "status": SCRIPT_UNAVAILABLE}
