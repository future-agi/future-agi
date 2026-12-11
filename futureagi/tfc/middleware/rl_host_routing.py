"""Host-based URL routing for the dedicated RL API hostnames."""

from collections.abc import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.http.request import split_domain_port


def apply_rl_api_hosts(
    rl_api_hosts: list[str],
    allowed_hosts: list[str],
    csrf_trusted_origins: list[str],
) -> None:
    """Extend ALLOWED_HOSTS and CSRF_TRUSTED_ORIGINS for configured RL hosts."""
    if not rl_api_hosts:
        return
    if allowed_hosts != ["*"]:
        for host in rl_api_hosts:
            if host != "*" and host not in allowed_hosts:
                allowed_hosts.append(host)
    for host in rl_api_hosts:
        if "*" in host:
            continue
        for origin in (f"https://{host}", f"http://{host}"):
            if origin not in csrf_trusted_origins:
                csrf_trusted_origins.append(origin)


def rl_api_base_url(request: HttpRequest) -> str:
    """Return the stock-client base URL for the RL API.

    When ``RL_API_HOSTS`` is configured, return ``<scheme>://<first RL host>``
    (preserving any non-default port from ``request.get_host()`` when the
    configured host omits one); otherwise fall back to ``/simulate/api/rl/v1``.
    """
    rl_hosts = getattr(settings, "RL_API_HOSTS", ()) or ()
    for raw_host in rl_hosts:
        if not raw_host or "*" in raw_host:
            continue
        rl_domain, rl_port = split_domain_port(raw_host)
        if not rl_domain:
            continue
        if not rl_port:
            _, req_port = split_domain_port(request.get_host())
            netloc = f"{rl_domain}:{req_port}" if req_port else rl_domain
        else:
            netloc = f"{rl_domain}:{rl_port}"
        return f"{request.scheme}://{netloc}"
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
