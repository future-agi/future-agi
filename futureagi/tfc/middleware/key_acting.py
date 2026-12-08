"""Every request starts and ends with no key acting value."""

from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from accounts.services.key_acting import clear_key_acting, reset_key_acting


class KeyActingMiddleware:
    """Clear the key acting value when a request starts; restore it when it ends.

    Worker threads reuse their context from one request to the next, so a
    value that one request's key authentication set never reaches the next
    request. Only key authentication sets a value; this middleware never does.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        token = clear_key_acting()
        try:
            return self.get_response(request)
        finally:
            reset_key_acting(token)
