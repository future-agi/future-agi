"""Host-based URL routing for the dedicated RL API hostnames."""

from django.conf import settings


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


class RlHostRoutingMiddleware:
    """Route requests on RL_API_HOSTS to the RL-only root URLconf."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        rl_hosts = getattr(settings, "RL_API_HOSTS", ())
        if rl_hosts:
            host = request.get_host().split(":", 1)[0].lower()
            if host in rl_hosts:
                request.urlconf = "simulate.rl_root_urls"
        return self.get_response(request)
