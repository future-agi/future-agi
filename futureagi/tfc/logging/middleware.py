"""Request-event formatting for OAuth callbacks and emailed links."""

import structlog
from django_structlog.middlewares import RequestMiddleware

from tfc.telemetry.middleware import (
    WHY_COMPARE_PATH,
    WHY_COMPARE_PATH_PATTERN,
    is_skill_library_query,
    recorded_path,
)
from tfc.utils.client_ip import get_client_ip
from tfc.utils.path_redaction import redact_token_path
from tfc.utils.private_paths import INSIGHTS_PATH_PREFIXES, sensitive_path_pattern

from .share_paths import redact_share_path

# Paths whose query is never logged: SSO callbacks and the signed tokens in
# notification unsubscribe and snooze links carry credentials, and Insights
# queries carry the customer's own trace text (filter values, split labels,
# topic names).
_QUERY_DROPPED_PREFIXES = (
    "/saml2_auth/",
    "/accounts/notifications/",
    # The SSO step-up callback carries the IdP code and the one-time state.
    "/accounts/step-up/sso/callback/",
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
    A trace share bearer in the path is redacted by route shape (the checkout
    session is redacted afterwards by tfc.logging.checkout_requests).
    Activation, password-reset, invitation, shared trace and harness ingress
    links carry their token in the path; that segment is logged as "[token]".
    """

    @staticmethod
    def format_request(request):
        if WHY_COMPARE_PATH_PATTERN.match(request.path_info):
            return f"{request.method} {WHY_COMPARE_PATH}"
        path = recorded_path(request)
        if path == request.path:
            path = request.get_full_path()
            if any(
                pattern.match(request.path_info) for pattern in _QUERY_DROPPED_PATHS
            ) or is_skill_library_query(request):
                path = path.partition("?")[0]
        # Before redact_token_path, so a share link keeps its "[token]" placeholder.
        path = redact_share_path(path)
        return f"{request.method} {redact_token_path(path)}"

    @classmethod
    def bind_ip(cls, request):
        structlog.contextvars.bind_contextvars(ip=get_client_ip(request)[0])
