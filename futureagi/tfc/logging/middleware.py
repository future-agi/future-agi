"""Request-event formatting for OAuth callbacks and emailed links."""

import structlog
from django_structlog.middlewares import RequestMiddleware

from .share_paths import redact_share_path


class CallbackRequestMiddleware(RequestMiddleware):
    """Request-event formatting for OAuth callbacks and emailed links.

    Drop the entire query on these paths rather than enumerating secret
    names: SSO providers may add code, token, state or error parameters, and
    notification links carry a signed token. Only the log representation
    changes; the views still receive the original request.
    ``format_request`` also covers request_finished and request_failed events.
    A trace share bearer in the path is redacted by route shape (the checkout
    session is redacted afterwards by tfc.logging.checkout_requests).
    """

    @staticmethod
    def format_request(request):
        path = request.get_full_path()
        if request.path_info.startswith(_QUERY_DROPPED_PREFIXES):
            path = path.partition("?")[0]
        return f"{request.method} {redact_share_path(path)}"
