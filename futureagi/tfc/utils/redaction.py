"""Keep credentials out of log lines: a known secret, or one inside a connection URL."""

import re

# scheme://user:password@ -- the password runs to the last "@" before the
# path, query or fragment. RFC 3986 forbids a raw "@" there, but redis-py,
# urllib, kombu and Go accept one and split on the last "@", so do the same.
_URL_PASSWORD = re.compile(
    r"(?P<head>[A-Za-z][A-Za-z0-9+.\-]*://[^:/?#@\s]*):[^/?#\s]*@"
)
# ?password=... / &password=... -- redis-py and ClickHouse read it there too.
_QUERY_PASSWORD = re.compile(r"(?P<head>[?&]password=)[^&#\s]*")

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
    """Mask every URL password in ``text``.

    Covers the ``scheme://user:password@`` userinfo and a ``password=``
    query parameter. The user, host, port and path stay readable for
    debugging: ``redis://:s3cret@redis:6379/2`` becomes
    ``redis://:***@redis:6379/2``.
    """
    text = _URL_PASSWORD.sub(r"\g<head>:***@", text)
    return _QUERY_PASSWORD.sub(r"\g<head>***", text)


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
