import structlog
from django.core.cache import cache
from django.urls import Resolver404, resolve

from tfc.logging.share_paths import redact_share_path

from tfc.utils import client_ip

logger = structlog.get_logger(__name__)

# Whether the current cache outage has been logged: once per outage, not per
# request.
_cache_outage_logged = False


class AuthMonitoringMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Invitation previews/refusals must not change auth cache, including
        # this anonymous-session counter (DRF bearer auth runs after middleware).
        # Skip only the counter, never downstream auth/rate limits or logging.
        if (
            hasattr(request, "user")
            and not request.user.is_authenticated
            and not self._is_invitation_request(request)
        ):
            self.count_attempt(self.get_client_ip(request))

        response = self.get_response(request)

        if response.status_code in [401, 403]:
            # Restricted share links answer 401/403: never log their bearer.
            logger.warning(
                f"Auth failure: {redact_share_path(request.path)} - "
                f"User: {getattr(request.user, 'username', 'anonymous')} - "
                f"IP: {self.get_client_ip(request)}"
            )

        return response

    @staticmethod
    def _is_invitation_request(request):
        if request.method not in ("GET", "POST"):
            return False
        # Match the actual view, not a user-controlled path prefix or URL name.
        # Django has not populated request.resolver_match at this boundary yet.
        try:
            match = resolve(
                request.path_info, urlconf=getattr(request, "urlconf", None)
            )
        except Resolver404:
            return False
        from accounts.views.signup import accept_invitation_mail

        return match.func is accept_invitation_mail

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
        if client_ip.trusted_proxies_configured():
            return client_ip.get_client_ip(request)[0]
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        return (
            x_forwarded_for.split(",")[0]
            if x_forwarded_for
            else request.META.get("REMOTE_ADDR")
        )
