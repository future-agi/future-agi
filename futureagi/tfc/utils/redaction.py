"""Keep credentials and private paths out of logs and telemetry URLs."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import unquote_plus, urlsplit, urlunsplit

# scheme://user:password@ -- the password runs to the last "@" before the
# path, query or fragment. RFC 3986 forbids a raw "@" there, but redis-py,
# urllib, kombu and Go accept one and split on the last "@", so do the same.
_URL_PASSWORD = re.compile(
    r"(?P<head>[A-Za-z][A-Za-z0-9+.\-]*://[^:/?#@\s]*):[^/?#\s]*@"
)
# Query or fragment segments within a URL or free-form log message.
_URL_QUERY = re.compile(r"\?[^#\s\"'<>]*")
_URL_FRAGMENT = re.compile(r"#[^\s\"'<>]*")
_PARAM_SEPARATORS = re.compile(r"([&;])")

# Query/fragment parameter names whose lowercased form contains one of these
# carry credentials (matching agentcc.services.org_config_secrets).
_CREDENTIAL_QUERY_PARAM_PARTS = (
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "pass",
    "pwd",
    "jwt",
    "sig",
    "auth",
    "credential",
    "code",
)

# Bounded low-cardinality path shape: at most three placeholder segments plus
# a trailing "*" marker for deeper paths.
_PATH_SHAPE_MAX_SEGMENTS = 3


@dataclass(frozen=True)
class HttpClientSpanUrlScope:
    """Per-context URL redaction policy for outbound HTTP client spans."""

    redact_path: bool = False
    host_override: str | None = None


_HTTP_CLIENT_SPAN_URL_SCOPE: ContextVar[HttpClientSpanUrlScope | None] = ContextVar(
    "http_client_span_url_scope", default=None
)


def _is_credential_query_param(name: str) -> bool:
    lowered = unquote_plus(name).lower()
    return any(part in lowered for part in _CREDENTIAL_QUERY_PARAM_PARTS)


def redact_url_query(query: str) -> str:
    """Mask credential parameter values inside a raw query or fragment string."""
    if not query or "=" not in query:
        return query
    parts = _PARAM_SEPARATORS.split(query)
    for index in range(0, len(parts), 2):
        name, sep, _value = parts[index].partition("=")
        if sep and _is_credential_query_param(name):
            parts[index] = f"{name}{sep}***"
    return "".join(parts)


# scheme://userinfo@host -- matches both user:password@ and token-only userinfo
# (e.g. git/HTTP bearer tokens embedded in a URL). Runs greedily to the last
# "@" inside the authority so email-as-username and "@" inside passwords are
# fully redacted, while stopping at quotes, angle brackets, and delimiters so
# adjacent JSON fields or text are never crossed.
# The match starts at "://" (after one scheme character) rather than at the
# scheme itself: an unanchored scheme prefix costs O(n^2) on long runs of
# scheme characters (hex digests, base64url), and the scheme text is kept
# as is anyway. The userinfo run stops at "/", so runs from successive "://"
# never overlap and the whole scan stays linear.
_URL_USERINFO = re.compile(r"(?<=[A-Za-z0-9+.\-])(?P<head>://)[^/?#\s\"'<>]+@")
# A URL authority cut off at the end of a truncated string: its "@" may be
# past the cut, so the userinfo above cannot be recognised.
_URL_TRAILING_AUTHORITY = re.compile(
    r"(?<=[A-Za-z0-9+.\-])(?P<head>://)[^/?#\s\"'<>]+\Z"
)
# Sensitive credential query/fragment parameters (case-insensitive).
_QUERY_CREDENTIAL = re.compile(
    r"(?i)(?P<head>[?&#](?:password|passwd|pwd|token|access_token|refresh_token|"
    r"id_token|auth_token|session_token|api_key|api-key|apikey|x-api-key|key|"
    r"secret|client_secret|private_key|auth|authorization|sig|signature|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|"
    r"x-goog-signature|x-goog-credential)=)[^&#\s\"'<>]*"
)

# scheme://userinfo@host -- matches both user:password@ and token-only userinfo
# (e.g. git/HTTP bearer tokens embedded in a URL). Runs greedily to the last
# "@" inside the authority so email-as-username and "@" inside passwords are
# fully redacted, while stopping at quotes, angle brackets, and delimiters so
# adjacent JSON fields or text are never crossed.
# The match starts at "://" (after one scheme character) rather than at the
# scheme itself: an unanchored scheme prefix costs O(n^2) on long runs of
# scheme characters (hex digests, base64url), and the scheme text is kept
# as is anyway. The userinfo run stops at "/", so runs from successive "://"
# never overlap and the whole scan stays linear.
_URL_USERINFO = re.compile(r"(?<=[A-Za-z0-9+.\-])(?P<head>://)[^/?#\s\"'<>]+@")
# A URL authority cut off at the end of a truncated string: its "@" may be
# past the cut, so the userinfo above cannot be recognised.
_URL_TRAILING_AUTHORITY = re.compile(
    r"(?<=[A-Za-z0-9+.\-])(?P<head>://)[^/?#\s\"'<>]+\Z"
)
# Sensitive credential query/fragment parameters (case-insensitive).
_QUERY_CREDENTIAL = re.compile(
    r"(?i)(?P<head>[?&#](?:password|passwd|pwd|token|access_token|refresh_token|"
    r"id_token|auth_token|session_token|api_key|api-key|apikey|x-api-key|key|"
    r"secret|client_secret|private_key|auth|authorization|sig|signature|"
    r"x-amz-signature|x-amz-credential|x-amz-security-token|"
    r"x-goog-signature|x-goog-credential)=)[^&#\s\"'<>]*"
)


def redact_url_credentials(text: str) -> str:
    """Mask every URL credential in ``text``.

    Covers ``scheme://user:password@`` userinfo and query/fragment parameters
    with credential names (such as ``password``, ``api_key``, ``token``,
    ``secret``, ``sig``, ``credential``). The host, port, path, and
    non-credential parameters stay readable for debugging:
    ``redis://:s3cret@redis:6379/2`` becomes ``redis://:***@redis:6379/2``.
    """
    text = _URL_PASSWORD.sub(r"\g<head>:***@", text)
    text = _URL_QUERY.sub(lambda m: "?" + redact_url_query(m.group(0)[1:]), text)
    return _URL_FRAGMENT.sub(lambda m: "#" + redact_url_query(m.group(0)[1:]), text)


def redact_url_path_shape(path: str) -> str:
    """Return a bounded structural shape for ``path`` with every segment masked.

    Examples:
        - ``""`` or ``"/"`` -> ``"/"``
        - ``"/a/b/c"`` -> ``"/{segment}/{segment}/{segment}"``
        - ``"/a/b/c/d/e"`` -> ``"/{segment}/{segment}/{segment}/*"``
    """
    segments = [segment for segment in path.split("/") if segment]
    if not segments:
        return "/"
    shown = ["{segment}" for _ in segments[:_PATH_SHAPE_MAX_SEGMENTS]]
    if len(segments) > _PATH_SHAPE_MAX_SEGMENTS:
        shown.append("*")
    return "/" + "/".join(shown)


def redact_http_client_url(
    url: str,
    *,
    redact_path: bool = False,
    host_override: str | None = None,
) -> str:
    """Sanitize an outbound HTTP client URL before telemetry export.

    Always removes fragments, masks userinfo (including username-only tokens),
    and masks query parameters whose names hold credentials. When
    ``redact_path`` is true, keeps only the scheme, host (using
    ``host_override`` when given), and a redacted path shape, dropping any
    userinfo and query string.
    """
    if not url:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        if redact_path:
            return redact_url_path_shape(url)
        return redact_url_credentials(url)

    userinfo, sep, hostport = parsed.netloc.rpartition("@")
    target_hostport = (
        host_override.rpartition("@")[2] if host_override is not None else hostport
    )

    if redact_path:
        path_shape = redact_url_path_shape(parsed.path)
        return urlunsplit((parsed.scheme, target_hostport, path_shape, "", ""))

    if sep:
        masked_userinfo = "***:***" if ":" in userinfo else "***"
        new_netloc = f"{masked_userinfo}@{target_hostport}"
    else:
        new_netloc = target_hostport

    new_query = redact_url_query(parsed.query)
    return urlunsplit((parsed.scheme, new_netloc, parsed.path, new_query, ""))


def get_http_client_span_url_scope() -> HttpClientSpanUrlScope | None:
    """Return the active outbound HTTP client span URL redaction scope, if any."""
    return _HTTP_CLIENT_SPAN_URL_SCOPE.get()


@contextmanager
def http_client_span_url_scope(
    *,
    redact_path: bool = False,
    host_override: str | None = None,
) -> Iterator[None]:
    """Apply URL redaction overrides to outbound HTTP client spans in scope."""
    previous = _HTTP_CLIENT_SPAN_URL_SCOPE.get()
    effective_redact_path = redact_path or (previous.redact_path if previous else False)
    if host_override is not None:
        effective_host: str | None = host_override
    elif previous is not None:
        effective_host = previous.host_override
    else:
        effective_host = None
    effective = HttpClientSpanUrlScope(
        redact_path=effective_redact_path,
        host_override=effective_host,
    )
    token = _HTTP_CLIENT_SPAN_URL_SCOPE.set(effective)
    try:
        yield
    finally:
        _HTTP_CLIENT_SPAN_URL_SCOPE.reset(token)


def redact_http_client_url_for_current_scope(url: str) -> str:
    """Sanitize ``url`` using the active outbound HTTP client span URL scope."""
    scope = _HTTP_CLIENT_SPAN_URL_SCOPE.get()
    return redact_http_client_url(
        url,
        redact_path=scope.redact_path if scope else False,
        host_override=scope.host_override if scope else None,
    )


def redact_credential_urls(text: str) -> str:
    """Replace embedded URL credentials and credential query parameters with ``[REDACTED]``.

    Covers both ``scheme://user:password@host`` and ``scheme://token@host``
    userinfo forms as well as credential-bearing query parameters, while
    preserving non-credential URLs and query parameters.
    """
    text = _URL_USERINFO.sub(r"\g<head>[REDACTED]@", text)
    return _QUERY_CREDENTIAL.sub(r"\g<head>[REDACTED]", text)


def redact_truncated_credential_urls(text: str, max_length: int) -> str:
    """Cut ``text`` to ``max_length`` characters and redact credential URLs.

    Cutting first bounds the regex work per value. When the cut lands inside
    a URL authority, its trailing ``scheme://...`` is redacted whole, since
    the userinfo can no longer be told apart from the host.
    """
    if len(text) <= max_length:
        return redact_credential_urls(text)
    text = redact_credential_urls(text[:max_length])
    return _URL_TRAILING_AUTHORITY.sub(r"\g<head>[REDACTED]", text)


def redact_credential_urls(text: str) -> str:
    """Replace embedded URL credentials and credential query parameters with ``[REDACTED]``.

    Covers both ``scheme://user:password@host`` and ``scheme://token@host``
    userinfo forms as well as credential-bearing query parameters, while
    preserving non-credential URLs and query parameters.
    """
    text = _URL_USERINFO.sub(r"\g<head>[REDACTED]@", text)
    return _QUERY_CREDENTIAL.sub(r"\g<head>[REDACTED]", text)


def redact_truncated_credential_urls(text: str, max_length: int) -> str:
    """Cut ``text`` to ``max_length`` characters and redact credential URLs.

    Cutting first bounds the regex work per value. When the cut lands inside
    a URL authority, its trailing ``scheme://...`` is redacted whole, since
    the userinfo can no longer be told apart from the host.
    """
    if len(text) <= max_length:
        return redact_credential_urls(text)
    text = redact_credential_urls(text[:max_length])
    return _URL_TRAILING_AUTHORITY.sub(r"\g<head>[REDACTED]", text)


def redact_secret(text: str, secret: str) -> str:
    """Replace a known ``secret`` in ``text`` with ``[HIDDEN]``.

    Also covers the secret as it appears inside a quoted SQL string literal
    (backslashes, then single quotes, backslash-escaped, as ClickHouse
    writes it), since a server error can quote the statement it rejected.
    """
    if not secret:
        return text
    escaped = secret.replace("\\", "\\\\").replace("'", "\\'")
    for form in (escaped, secret):
        text = text.replace(form, "[HIDDEN]")
    return text
