import re
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http import HttpResponseForbidden

from tfc.utils.request_id import request_id_middleware


class OriginCheckMiddleware:
    """Enforce configured CORS origin allowlists on cross-origin requests.

    ``CORS_ALLOW_ALL_ORIGINS`` is False by default, with
    ``CORS_ALLOWED_ORIGINS`` populated from configured origins or derived
    explicit defaults (``FRONTEND_URL``, ``APP_URL``, ``BASE_URL``,
    ``EXTRA_CSRF_ORIGINS``, and local loopback origins in local/debug mode).
    Requests carrying a disallowed cross-origin ``Origin`` header receive 403;
    only when ``CORS_ALLOW_ALL_ORIGINS`` is explicitly enabled do all origins
    pass through.
    """

    def __init__(self, get_response):
        # This layer wraps CommonMiddleware, which can replace an inner 404
        # (including its headers) with an APPEND_SLASH redirect.
        self.get_response = request_id_middleware(get_response)

    @staticmethod
    def _is_same_origin(request, origin: str) -> bool:
        try:
            parsed = urlparse(origin)
            host = request.get_host()
        except (DisallowedHost, ValueError):
            return False
        if not parsed.scheme or not parsed.netloc or not host:
            return False
        expected_scheme = getattr(request, "scheme", None) or (
            "https" if request.is_secure() else "http"
        )
        return bool(
            parsed.scheme.lower() == str(expected_scheme).lower()
            and parsed.netloc.lower() == str(host).lower()
        )

    def _is_allowed_origin(self, request, origin: str) -> bool:
        if getattr(settings, "CORS_ALLOW_ALL_ORIGINS", False):
            return True
        if self._is_same_origin(request, origin):
            return True
        allowed_origins = getattr(settings, "CORS_ALLOWED_ORIGINS", []) or []
        if origin in allowed_origins:
            return True
        regex_list = (
            getattr(settings, "CORS_ALLOWED_ORIGIN_REGEXES", None)
            or getattr(settings, "CORS_ORIGIN_REGEX_WHITELIST", None)
            or []
        )
        for pattern in regex_list:
            compiled = re.compile(pattern) if isinstance(pattern, str) else pattern
            if compiled.match(origin):
                return True
        return False

    def __call__(self, request):
        origin = request.headers.get("Origin")
        if origin and request.method != "OPTIONS":
            if not self._is_allowed_origin(request, origin):
                return HttpResponseForbidden("Invalid origin")

        return self.get_response(request)
