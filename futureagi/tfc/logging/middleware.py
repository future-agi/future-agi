"""Request-event formatting for OAuth callbacks and emailed links."""

import structlog
from django_structlog.middlewares import RequestMiddleware

from tfc.utils.client_ip import get_client_ip, trusted_proxies_configured
from tfc.utils.path_redaction import redact_token_path
from tfc.utils.private_paths import INSIGHTS_PATH_PREFIXES, sensitive_path_pattern

# Paths whose query is never logged: SSO callbacks and the signed tokens in
# notification unsubscribe and snooze links carry credentials, and Insights
# queries carry the customer's own trace text (filter values, split labels,
# topic names).
_QUERY_DROPPED_PREFIXES = (
    "/saml2_auth/",
    "/accounts/notifications/",
    *INSIGHTS_PATH_PREFIXES,
)
_QUERY_DROPPED_PATHS = tuple(
    sensitive_path_pattern(prefix) for prefix in _QUERY_DROPPED_PREFIXES
)


class CallbackRequestMiddleware(RequestMiddleware):
    """Request-event formatting for OAuth callbacks and emailed links.

    Drop the entire query on these paths rather than enumerating secret
    names: SSO providers may add code, token, state or error parameters, and
    notification links carry a signed token. Only the log representation
    changes; the views still receive the original request.
    ``format_request`` also covers request_finished and request_failed events.
    Activation, password-reset, invitation, shared trace and harness ingress
    links carry their token in the path; that segment is logged as "[token]".
    """

    @staticmethod
    def format_request(request):
        path = request.get_full_path()
        if any(pattern.match(request.path_info) for pattern in _QUERY_DROPPED_PATHS):
            path = path.partition("?")[0]
        return f"{request.method} {redact_token_path(path)}"

    @classmethod
    def bind_ip(cls, request):
        # With AUTH_TRUSTED_PROXY_CIDRS set, request logs carry the same
        # client address the rate limits use.
        if trusted_proxies_configured():
            structlog.contextvars.bind_contextvars(ip=get_client_ip(request)[0])
            return
        super().bind_ip(request)
