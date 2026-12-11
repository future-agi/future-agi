"""Redact media URLs and URL-parser error text before writing logs."""

import re
from urllib.parse import SplitResult, urlsplit

REDACTED_URL = "[redacted-url]"
_ALLOWED_SCHEMES = frozenset({"http", "https", "s3", "gs"})

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^\s\"'<>]+")
_PORT_PARSE_ERR_RE = re.compile(r"Port could not be cast to integer value as '[^']*'")
_LOCATION_PARSE_ERR_RE = re.compile(r"Failed to parse:\s*[^\r\n]+")
_URLLIB3_PATH_RE = re.compile(r"(with url:\s*)\S+", re.IGNORECASE)


def redact_media_url(value: object) -> str:
    """Return a log-safe form of a media URL.

    Removes userinfo, path segments, query strings, and fragments so signed
    URLs, capability paths, and embedded credentials never reach logs.
    Malformed URLs collapse to ``[redacted-url]`` without leaking parser text.
    """
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text.lower().startswith("data:"):
        return "data:[redacted]"
    if "://" not in text:
        return REDACTED_URL
    try:
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return REDACTED_URL
    if scheme not in _ALLOWED_SCHEMES or not host:
        return REDACTED_URL
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in host):
        return REDACTED_URL
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    if parsed.path and parsed.path != "/":
        return f"{scheme}://{authority}/[redacted]"
    return f"{scheme}://{authority}"


def _redact_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    trimmed = raw.rstrip(".,;:)")
    suffix = raw[len(trimmed) :]
    return redact_media_url(trimmed) + suffix


def _scrub_raw_url_parts(text: str, raw_url: str) -> str:
    stripped = raw_url.strip()
    if not stripped:
        return text
    redacted = redact_media_url(stripped)
    text = text.replace(raw_url, redacted).replace(stripped, redacted)

    parsed: SplitResult | None = None
    try:
        parsed = urlsplit(stripped)
    except ValueError:
        parsed = None

    if parsed is not None:
        if parsed.path and parsed.query:
            text = text.replace(f"{parsed.path}?{parsed.query}", "/[redacted]")
        if parsed.query:
            text = text.replace(f"?{parsed.query}", "?[redacted]")
            if len(parsed.query) >= 4:
                text = text.replace(parsed.query, "[redacted]")
        if parsed.fragment:
            text = text.replace(f"#{parsed.fragment}", "#[redacted]")
            if len(parsed.fragment) >= 4:
                text = text.replace(parsed.fragment, "[redacted]")
        if parsed.path and parsed.path != "/" and len(parsed.path) >= 2:
            text = text.replace(parsed.path, "/[redacted]")
        if parsed.netloc and "@" in parsed.netloc:
            userinfo = parsed.netloc.rsplit("@", 1)[0]
            if userinfo:
                text = text.replace(f"{userinfo}@", "[redacted]@")
                if len(userinfo) >= 4:
                    text = text.replace(userinfo, "[redacted]")
        try:
            _ = parsed.port
        except ValueError:
            hostport = parsed.netloc.rsplit("@", 1)[-1]
            if ":" in hostport:
                bad_port = hostport.split(":", 1)[1]
                if bad_port:
                    text = text.replace(bad_port, "[redacted]")

    if "://" in stripped:
        remainder = stripped.split("://", 1)[1]
        if remainder and len(remainder) >= 4:
            text = text.replace(remainder, "[redacted]")
    return text


def redact_media_error(exc: object, *, raw_url: object = None) -> str:
    """Return a log-safe error string with URLs and parser echoes removed."""
    text = str(exc)
    if not text:
        return ""
    text = _LOCATION_PARSE_ERR_RE.sub("Invalid URL", text)
    text = _PORT_PARSE_ERR_RE.sub("Invalid URL port", text)
    text = _URL_RE.sub(_redact_url_match, text)
    text = _URLLIB3_PATH_RE.sub(r"\1/[redacted]", text)
    if isinstance(raw_url, str) and raw_url.strip():
        text = _scrub_raw_url_parts(text, raw_url)
    return text
