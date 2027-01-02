"""Dispatch organization-specific feature checks after authentication."""

from collections.abc import Callable

from django.http import HttpRequest
from django.http.response import HttpResponseBase

_Handler = Callable[[HttpRequest], HttpResponseBase]


def ee_feature_middleware(get_response: _Handler) -> _Handler:
    from ee.usage.middleware.ee import EEFeatureMiddleware

    check_path: _Handler = EEFeatureMiddleware(get_response)

    def middleware(request: HttpRequest) -> HttpResponseBase:
        # The prefix check runs before DRF resolves the organization and role.
        # AuditLogListView checks both before asking about the license.
        if request.path_info == "/api/audit-logs/":
            return get_response(request)
        return check_path(request)

    return middleware
