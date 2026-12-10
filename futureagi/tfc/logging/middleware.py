"""Request-event formatting for OAuth callbacks and emailed links."""

import structlog
from django_structlog.middlewares import RequestMiddleware

from tfc.utils.client_ip import get_client_ip, trusted_proxies_configured
from tfc.utils.path_redaction import redact_token_path

from .share_paths import redact_share_path

# Paths whose query carries a credential: SSO callbacks, and the signed
# tokens in notification unsubscribe and snooze links.
_QUERY_DROPPED_PREFIXES = ("/saml2_auth/", "/accounts/notifications/")


class CallbackRequestMiddleware(RequestMiddleware):
    """Request-event formatting for OAuth callbacks and emailed links.

    Drop the entire query on these paths rather than enumerating secret
    names: SSO providers may add code, token, state or error parameters, and
    notification links carry a signed token. Only the log representation
    changes; the views still receive the original request.
    ``format_request`` also covers request_finished and request_failed events.
    A trace share bearer in the path is redacted by route shape (the checkout
    session is redacted afterwards by tfc.logging.checkout_requests).
    Activation, password-reset, invitation, shared trace and harness ingress
    links carry their token in the path; that segment is logged as "[token]".
    """

    @staticmethod
    def format_request(request):
        path = request.get_full_path()
        if request.path_info.startswith(_QUERY_DROPPED_PREFIXES):
            path = path.partition("?")[0]
        return f"{request.method} {redact_share_path(redact_token_path(path))}"

    @classmethod
    def bind_ip(cls, request):
        # With AUTH_TRUSTED_PROXY_CIDRS set, request logs carry the same
        # client address the rate limits use.
        if trusted_proxies_configured():
            structlog.contextvars.bind_contextvars(ip=get_client_ip(request)[0])
            return
        super().bind_ip(request)
