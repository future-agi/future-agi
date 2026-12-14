import structlog
from django.core.cache import cache

from tfc.utils import client_ip
from tfc.utils.path_redaction import redact_request_path

logger = structlog.get_logger(__name__)

# Whether the current cache outage has been logged: once per outage, not per
# request.
_cache_outage_logged = False


class AuthMonitoringMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Monitor failed auth attempts
        if hasattr(request, "user") and not request.user.is_authenticated:
            self.count_attempt(self.get_client_ip(request))

        response = self.get_response(request)

        if response.status_code in [401, 403]:
            message = (
                f"Auth failure: {redact_request_path(request)} - "
                f"User: {getattr(request.user, 'username', 'anonymous')} - "
                f"IP: {self.get_client_ip(request)}"
            )
            logger.warning(message)

        return response

    def count_attempt(self, client_ip):
        """Fails open: this runs on every anonymous request, /health/ and the
        setup screen's checks included, and a cache that is down (Standalone's
        Redis restarting, or full) must not turn each of them into a 500."""
        global _cache_outage_logged
        try:
            failed_attempts = cache.get(f"failed_auth_{client_ip}", 0)
            cache.set(f"failed_auth_{client_ip}", failed_attempts + 1, 300)  # 5 minutes
        except Exception as exc:
            if not _cache_outage_logged:
                _cache_outage_logged = True
                logger.warning("auth_monitoring_cache_unavailable", error=str(exc))
            return
        _cache_outage_logged = False

    def get_client_ip(self, request):
        # The connection's address, or the client's behind a proxy listed in
        # AUTH_TRUSTED_PROXY_CIDRS.
        return client_ip.get_client_ip(request)[0]
