"""The organization's one agent-invoke origin, checked at registration and at dial.

Registration and every call go through the existing public-destination guard
(tfc.utils.outbound_destination): no private, loopback or link-local address,
DNS answers all checked, redirects never followed. The guard's address checks
run again here, in this process, right before each dial.
"""

try:
    from tfc.utils import outbound_destination
except ImportError:
    from model_hub._compat import outbound_destination

ENDPOINT_ORIGIN = "endpoint_origin"


class OriginRefused(ValueError):
    """The origin or URL is not allowed; carries no value from the request."""


def _public(url):
    try:
        parsed, host, port = outbound_destination._parse_url(url)
        outbound_destination._resolve(host, port)
    except outbound_destination.DestinationError as exc:
        raise OriginRefused(ENDPOINT_ORIGIN) from exc
    except OSError as exc:  # DNS failure: refuse, do not dial
        raise OriginRefused(ENDPOINT_ORIGIN) from exc
    return parsed


def normalize_origin(value):
    """``https://host[:port]`` with no path, query, fragment or userinfo."""
    if not isinstance(value, str):
        raise OriginRefused(ENDPOINT_ORIGIN)
    parsed = _public(value)
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise OriginRefused(ENDPOINT_ORIGIN)
    port = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    return f"https://{parsed.hostname.lower()}{port}"


def _origin_of(parsed):
    port = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    return f"{parsed.scheme}://{parsed.hostname.lower()}{port}"


def require_under_origin(url, origin):
    """Refuse ``url`` unless it sits under ``origin`` and is a public destination."""
    if not origin:
        raise OriginRefused(ENDPOINT_ORIGIN)
    parsed = _public(url)
    if _origin_of(parsed) != origin or parsed.fragment:
        raise OriginRefused(ENDPOINT_ORIGIN)
    return url


def check_before_dial(url, origin):
    """The same checks again at dial time: DNS is re-resolved and re-checked."""
    return require_under_origin(url, origin)
