"""Host-based URL routing for the dedicated RL API hostnames."""

from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.http.request import split_domain_port


def parse_rl_api_hosts(raw_hosts: Iterable[str]) -> list[str]:
    """Validate and normalize ``RL_API_HOSTS`` entries as bare lowercase hostnames.

    Wildcards (``*``) and explicit ports (``host:port``) are rejected at startup.
    """
    hosts: list[str] = []
    for raw in raw_hosts:
        entry = raw.strip().lower()
        if not entry:
            continue
        if "*" in entry:
            raise ValueError(
                f"Wildcard entries are not supported in RL_API_HOSTS: {raw!r}"
            )
        domain, port = split_domain_port(entry)
        domain = domain.rstrip(".")
        if port or not domain or ":" in domain:
            raise ValueError(f"Port numbers are not supported in RL_API_HOSTS: {raw!r}")
        if domain not in hosts:
            hosts.append(domain)
    return hosts


def apply_rl_api_hosts(
    rl_api_hosts: list[str],
    allowed_hosts: list[str],
    csrf_trusted_origins: list[str],
) -> None:
    """Extend ALLOWED_HOSTS and CSRF_TRUSTED_ORIGINS for configured RL hosts."""
    if not rl_api_hosts:
        return
    hosts = parse_rl_api_hosts(rl_api_hosts)
    if allowed_hosts != ["*"]:
        for host in hosts:
            if host not in allowed_hosts:
                allowed_hosts.append(host)
    for host in hosts:
        for origin in (f"https://{host}", f"http://{host}"):
            if origin not in csrf_trusted_origins:
                csrf_trusted_origins.append(origin)


def _rl_base_scheme(request: HttpRequest) -> str:
    """Derive the public scheme from ``BASE_URL`` so proxy-terminated TLS emits ``https``."""
    base_url = getattr(settings, "BASE_URL", "") or ""
    scheme = urlsplit(base_url).scheme
    return scheme or request.scheme or "https"


def rl_api_base_url(request: HttpRequest) -> str:
    """Return the stock-client base URL for the RL API.

    When ``RL_API_HOSTS`` is configured, return ``<scheme>://<first RL host>``
    using the scheme from ``BASE_URL`` (preserving any non-default port from
    ``request.get_host()``); otherwise fall back to ``/simulate/api/rl/v1``.
    """
    rl_hosts = getattr(settings, "RL_API_HOSTS", ()) or ()
    for raw_host in rl_hosts:
        rl_domain, rl_port = split_domain_port(raw_host.strip().lower())
        rl_domain = rl_domain.rstrip(".")
        if not rl_domain or "*" in rl_domain or rl_port:
            continue
        _, req_port = split_domain_port(request.get_host())
        netloc = f"{rl_domain}:{req_port}" if req_port else rl_domain
        return f"{_rl_base_scheme(request)}://{netloc}"
    return request.build_absolute_uri("/simulate/api/rl/v1")


class RlHostRoutingMiddleware:
    """Route requests on RL_API_HOSTS to the RL-only root URLconf."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        rl_hosts = getattr(settings, "RL_API_HOSTS", ())
        if rl_hosts:
            host, _ = split_domain_port(request.get_host())
            if host.rstrip(".") in rl_hosts:
                request.urlconf = "simulate.rl_root_urls"
        return self.get_response(request)
