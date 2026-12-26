"""Hide the token in capability-link paths before a request path is logged.

Some links carry their credential in the URL path:

- account activation, password reset and invitation links
  (``/accounts/<route>/<uidb64>/<token>/``);
- public shared trace links (``/tracer/shared/<token>/...``);
- outside review links (``/model-hub/review-links/<token>/...`` and their page
  ``/review/<token>``);
- hosted harness ingress (``/simulate/api/harness/ingress/<token>/...``).

Request logs record the path, so each place that logs one passes it through
``redact_token_path``. Only the logged text changes: views still receive the
original request. The uid segment and anything after the token are kept; they
name an account or a resource, not a credential.
"""

import logging
import re
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

TOKEN_PLACEHOLDER = "[token]"

# Group 1 is the route up to the token segment, which is then replaced. It
# matches inside a longer string too (a request line or a full URL). The token
# segment ends at a slash, query, fragment, whitespace or quote.
_TOKEN_PATH = re.compile(
    r"("
    r"/accounts/(?:activate|password-reset-confirm|accept-invitation)/"
    r"[^/?#\s\"']+/"
    r"|/auth/jwt/(?:invitation/(?:accept|set-password)|verify)/"
    r"[^/?#\s\"']+/"
    r"|/tracer/shared/"
    r"|/model-hub/review-links/"
    r"|(?:(?<=^)|(?<=[\s\"'(\[=]))(?:https?://[^/?#\s\"']+)?/(?:shared|review)/"
    r"|/simulate/api/harness/ingress/"
    r")[^/?#\s\"']+"
)

# The request path is logged in these: "Bad Request: <path>" and the like from
# django.request, and the request line from the server: runserver's
# django.server, and granian.access where the access log is on.
REQUEST_LOGGERS = ("django.request", "django.server", "granian.access")


def redact_token_path(text: str) -> str:
    """Return ``text`` with the token segment of these routes replaced.

    Every other path, and any text without one of these routes, is returned
    unchanged.
    """
    return _TOKEN_PATH.sub(r"\g<1>" + TOKEN_PLACEHOLDER, text)


def redact_request_path(request: Any) -> str:
    """Return the request path with update detail IDs and capability tokens redacted."""
    from tfc.telemetry.middleware import recorded_path

    return redact_token_path(recorded_path(request))


def _redact_text(value: str, raw_path: str | None, safe_path: str | None) -> str:
    if raw_path and safe_path is not None and raw_path != safe_path:
        value = value.replace(raw_path, safe_path)
    return redact_token_path(value)


def _redact_arg(
    value: object, raw_path: str | None = None, safe_path: str | None = None
) -> object:
    return _redact_text(value, raw_path, safe_path) if isinstance(value, str) else value


def _record_request_paths(record: logging.LogRecord) -> tuple[str | None, str | None]:
    request = getattr(record, "request", None)
    if request is None:
        return None, None
    raw_path = getattr(request, "path", None)
    path_info = getattr(request, "path_info", None)
    meta = getattr(request, "META", None)
    method = getattr(request, "method", None)
    if (
        not isinstance(raw_path, str)
        or not isinstance(path_info, str)
        or not isinstance(meta, dict)
        or not isinstance(method, str)
    ):
        return None, None
    return raw_path, redact_request_path(request)


class TokenPathFilter(logging.Filter):
    """Redact token paths and sensitive update detail IDs in stdlib log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        raw_path, safe_path = _record_request_paths(record)
        if isinstance(record.msg, str):
            record.msg = _redact_text(record.msg, raw_path, safe_path)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(_redact_arg(arg, raw_path, safe_path) for arg in args)
        elif isinstance(args, dict):
            record.args = {
                key: _redact_arg(value, raw_path, safe_path)
                for key, value in args.items()
            }
        return True


TOKEN_PATH_FILTER = TokenPathFilter()


def install_request_log_filter() -> None:
    """Attach the filter to the request loggers.

    Safe to call more than once: a logger holds a given filter only once.
    """
    for name in REQUEST_LOGGERS:
        logging.getLogger(name).addFilter(TOKEN_PATH_FILTER)


# Account routes carrying ``<uid>/<token>`` after ``/accounts/``.
_TWO_SEGMENT_ACCOUNT_ROUTES = frozenset(
    {"activate", "password-reset-confirm", "accept-invitation"}
)

# Path keywords whose immediately following segment carries a share token,
# capability key, signature, or credential.
_CREDENTIAL_PATH_PREFIXES = frozenset(
    {
        "accept-invitation",
        "access",
        "activate",
        "activation",
        "api-key",
        "api_key",
        "apikey",
        "auth",
        "b",
        "bearer",
        "confirm",
        "cred",
        "credential",
        "credentials",
        "creds",
        "d",
        "dl",
        "f",
        "hook",
        "hooks",
        "ingress",
        "invitation",
        "invitations",
        "invite",
        "invites",
        "jwt",
        "k",
        "key",
        "keys",
        "link",
        "magic",
        "magic-link",
        "oauth",
        "p",
        "pass",
        "password",
        "password-reset",
        "password-reset-confirm",
        "pat",
        "pre-signed",
        "presigned",
        "private",
        "pwd",
        "reset",
        "s",
        "sas",
        "secret",
        "secrets",
        "session",
        "sessions",
        "share",
        "shared",
        "sig",
        "signature",
        "signed",
        "signed-url",
        "t",
        "tok",
        "token",
        "tokens",
        "unsubscribe",
        "verify",
        "webhook",
        "webhooks",
    }
)

_KNOWN_TOKEN_PREFIX = re.compile(
    r"^(?:"
    r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"
    r"|gAAAA[A-Za-z0-9_=-]+"
    r"|(?:gh[pousr]|github_pat|glpat|xox[abps]|hf|npm|pypi)[_-]"
    r"|(?:tok|sec|key|pat|cap|hx)[_-]"
    r"|(?:sk|pk|rk)[-_][A-Za-z0-9]"
    r"|(?:AKIA|ASIA|AIza)[A-Za-z0-9_-]{8,}"
    r"|ya29\.[A-Za-z0-9_.-]+"
    r"|SG\.[A-Za-z0-9_.-]+"
    r"|sq0[a-z]{3}-"
    r"|GHSAT[0-9A-Za-z]+"
    r")"
)
_EMBEDDED_CREDENTIAL_WORD = re.compile(
    r"(?:^|[-_.])(?:"
    r"apikey|api[-_]key|auth|bearer|credential|jwt|oauth|passwd|password|"
    r"presigned|secret|signature|token"
    r")(?:$|[-_.])"
)
_BENIGN_EXTENSION = re.compile(
    r"\.(?:csv|go|htm|html|ipynb|jpeg|jpg|js|json|md|pdf|png|py|"
    r"svg|ts|txt|webp|xml|yaml|yml)$",
    re.IGNORECASE,
)
_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PURE_HEX = re.compile(r"^[0-9a-fA-F]+$")
_LONG_ALNUM_RUN = re.compile(r"[A-Za-z0-9]{20,}")
_SLACK_ID_SEGMENT = re.compile(r"^[TB][A-Z0-9]{8,}$")
_MALFORMED_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*)://(.*)$", re.DOTALL)
_SAFE_HOSTPORT = re.compile(r"^(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.\-]+)(?::\d{1,5})?$")
# A match only starts where a run of scheme characters starts, so a long run
# (hex digest, base64url, a long path segment) is scanned once, not once per
# character. Group 1 is the run's leading digits and punctuation, kept as is;
# group 2 is the URL, from the first letter of the run: the same text the
# unanchored pattern matched.
_URL_IN_TEXT = re.compile(
    r"(?<![A-Za-z0-9+.\-])([0-9+.\-]*)"
    r"([A-Za-z][A-Za-z0-9+.\-]*://(?:\[token\]|[^\s<>\"')\]\}])+)"
)
_URLLIB3_PATH_IN_TEXT = re.compile(
    r"(\bwith url:\s*)(/(?:\[token\]|[^\s<>\"')\]\}])+)",
    re.IGNORECASE,
)
_UNSAFE_SEGMENT_CHARS = frozenset("=:;@?#\\/")


def _has_unsafe_segment_char(value: str) -> bool:
    return any(
        ord(ch) < 32 or ord(ch) == 127 or ch in _UNSAFE_SEGMENT_CHARS for ch in value
    )


def _is_credential_segment(raw_seg: str, decoded: str, decoded_twice: str) -> bool:
    for candidate in (raw_seg, decoded, decoded_twice):
        if _has_unsafe_segment_char(candidate):
            return True

    lower = decoded_twice.lower()
    if lower in _CREDENTIAL_PATH_PREFIXES or lower in _TWO_SEGMENT_ACCOUNT_ROUTES:
        return False

    for candidate in (raw_seg, decoded_twice):
        if _KNOWN_TOKEN_PREFIX.match(candidate):
            return True

    stem = _BENIGN_EXTENSION.sub("", decoded_twice)
    if not stem:
        return False

    if _EMBEDDED_CREDENTIAL_WORD.search(stem.lower()):
        return True

    if _UUID_SEGMENT.match(stem):
        return True

    hex_only = stem.replace("-", "").replace("_", "")
    if _PURE_HEX.match(hex_only) and (
        len(hex_only) >= 16
        or (
            len(hex_only) >= 8
            and any("0" <= ch <= "9" for ch in hex_only)
            and any("a" <= ch.lower() <= "f" for ch in hex_only)
        )
    ):
        return True

    if stem.isdigit() and len(stem) >= 10:
        return True

    if _LONG_ALNUM_RUN.search(stem):
        return True

    has_lower = any("a" <= ch <= "z" for ch in stem)
    has_upper = any("A" <= ch <= "Z" for ch in stem)
    has_digit = any("0" <= ch <= "9" for ch in stem)
    class_count = int(has_lower) + int(has_upper) + int(has_digit)

    if len(stem) >= 8 and class_count == 3:
        return True

    if (
        "+" in stem
        and len(stem) >= 8
        and (has_lower or has_upper)
        and (has_digit or (has_lower and has_upper))
    ):
        return True

    if len(stem) >= 12 and has_digit and (has_lower or has_upper):
        return True

    if len(stem) >= 16 and has_lower and has_upper:
        return True

    return False


def redact_path_shape(path: str) -> str:
    """Return a URL path with query/fragment stripped and credential segments masked."""
    clean = path.split("#", 1)[0].split("?", 1)[0]
    if not clean:
        return ""

    out: list[str] = []
    redact_remaining = 0
    skip_then_redact = False
    prev_lower = ""

    for raw_seg in clean.split("/"):
        if raw_seg == "":
            out.append("")
            continue
        if raw_seg == TOKEN_PLACEHOLDER:
            if redact_remaining > 0:
                redact_remaining -= 1
            elif skip_then_redact:
                skip_then_redact = False
                redact_remaining = max(redact_remaining, 1)
            out.append(TOKEN_PLACEHOLDER)
            prev_lower = ""
            continue

        decoded = unquote(raw_seg)
        decoded_twice = unquote(decoded)
        lower = decoded_twice.lower()

        next_skip_then_redact = False
        next_redact_count = 0
        if prev_lower == "accounts" and lower in _TWO_SEGMENT_ACCOUNT_ROUTES:
            next_skip_then_redact = True
        elif lower == "webhooks":
            next_redact_count = 2
        elif prev_lower == "scl" and lower in ("fi", "fo"):
            next_redact_count = 1
        elif lower in _CREDENTIAL_PATH_PREFIXES:
            next_redact_count = 1

        is_slack_service_id = prev_lower == "services" and bool(
            _SLACK_ID_SEGMENT.match(decoded_twice)
        )
        if is_slack_service_id:
            next_redact_count = max(next_redact_count, 2)

        if redact_remaining > 0:
            is_redacted = True
            redact_remaining -= 1
        elif skip_then_redact:
            skip_then_redact = False
            redact_remaining = max(redact_remaining, 1)
            is_redacted = _is_credential_segment(raw_seg, decoded, decoded_twice)
        elif is_slack_service_id:
            is_redacted = True
        else:
            is_redacted = _is_credential_segment(raw_seg, decoded, decoded_twice)

        if next_skip_then_redact:
            skip_then_redact = True
        if next_redact_count:
            redact_remaining = max(redact_remaining, next_redact_count)

        out.append(TOKEN_PLACEHOLDER if is_redacted else raw_seg)
        prev_lower = lower

    return "/".join(out)


def _redact_malformed_url(text: str) -> str:
    """Fail-closed URL redaction when ``urlsplit`` cannot parse ``text``."""
    cleaned = text.split("#", 1)[0].split("?", 1)[0]
    cleaned = "".join(ch if 32 <= ord(ch) != 127 else "/" for ch in cleaned)
    match = _MALFORMED_SCHEME.match(cleaned)
    if not match:
        return TOKEN_PLACEHOLDER
    scheme, rest = match.group(1), match.group(2)
    authority, sep, tail = rest.replace("\\", "/").partition("/")
    hostport = authority.rsplit("@", 1)[-1]
    if not hostport or not _SAFE_HOSTPORT.match(hostport):
        return f"{scheme}://{TOKEN_PLACEHOLDER}"
    redacted_path = redact_path_shape(f"/{tail}") if sep else ""
    return f"{scheme}://{hostport}{redacted_path}"


def redact_url_for_label(url: str) -> str:
    """Keep only scheme, host[:port], and a redacted path shape for ``url``.

    Strips userinfo, query parameters (including signature parameters), and
    fragments, and replaces credential-bearing path segments with
    ``TOKEN_PLACEHOLDER``.
    """
    if not url:
        return ""
    no_query = url.split("#", 1)[0].split("?", 1)[0]
    try:
        parts = urlsplit(no_query)
    except ValueError:
        return _redact_malformed_url(no_query)

    scheme = parts.scheme
    hostport = parts.netloc.rsplit("@", 1)[-1]
    path = parts.path

    if "\\" in hostport:
        hostport, backslash_tail = hostport.split("\\", 1)
        path = "/" + backslash_tail.replace("\\", "/") + path

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in scheme + hostport):
        return _redact_malformed_url(no_query)

    if hostport and not _SAFE_HOSTPORT.match(hostport):
        return _redact_malformed_url(no_query)

    redacted_path = redact_path_shape(path)
    return urlunsplit((scheme, hostport, redacted_path, "", ""))


def _replace_url_match(match: re.Match[str]) -> str:
    return match.group(1) + redact_url_for_label(match.group(2))


def _replace_path_match(match: re.Match[str]) -> str:
    return match.group(1) + redact_path_shape(match.group(2))


def redact_urls_in_text(text: str, *, raw_url: str = "", raw_path: str = "") -> str:
    """Redact URLs and credentialed paths embedded inside error or log text."""
    if not text:
        return text
    result = text
    if raw_url and raw_url in result:
        result = result.replace(raw_url, redact_url_for_label(raw_url))
    if raw_path and len(raw_path) > 1 and raw_path in result:
        result = result.replace(raw_path, redact_path_shape(raw_path))
    result = _URL_IN_TEXT.sub(_replace_url_match, result)
    result = _URLLIB3_PATH_IN_TEXT.sub(_replace_path_match, result)
    return result
