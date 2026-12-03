"""Request-event formatting for OAuth callbacks and emailed links."""

from django_structlog.middlewares import RequestMiddleware


class CallbackRequestMiddleware(RequestMiddleware):
    """Request-event formatting for OAuth callbacks and emailed links.

    The request line carries the method and path only, never the query: SSO
    callbacks carry code, token, state or error parameters, notification links
    carry a signed token, and search parameters can carry an address or other
    personal data. Only the log representation changes; the views still
    receive the original request.
    ``format_request`` also covers request_finished and request_failed events.
    """

    @staticmethod
    def format_request(request):
        path = request.get_full_path().partition("?")[0]
        return f"{request.method} {path}"

    @classmethod
    def bind_ip(cls, request):
        # Request logs never carry the client address, with or without
        # trusted proxies. Rate limits read it from the request directly.
        return
