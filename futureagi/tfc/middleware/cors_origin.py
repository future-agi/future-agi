import re
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.http import HttpResponseForbidden

from tfc.utils.request_id import request_id_middleware

# Another site's page posts a form to these: a customer's identity provider, and
# the AWS and Google Cloud marketplaces. No allowlist can name every sender, and
# what is sent proves itself: the marketplace views check their token, and a SAML
# response is only stored here. saml2_auth's CompleteView then checks its
# signature and the cookie of the browser that started the sign-in.
EXTERNAL_FORM_POST_PATHS = frozenset(
    {
        "/saml2_auth/acs/",
        "/accounts/aws-marketplace/verify-token/",
        "/accounts/aws-marketplace/launch-software/",
        "/accounts/gcp-marketplace/verify-token/",
    }
)


class OriginCheckMiddleware:
    """Enforce configured CORS origin allowlists on cross-origin requests.

    When ``CORS_ALLOW_ALL_ORIGINS`` is True (the default for local installs
    without explicit origins), requests pass through. When explicit origins or
    regexes are configured (``CORS_ALLOW_ALL_ORIGINS`` is False), requests
    carrying a disallowed cross-origin ``Origin`` header receive 403, except a
    form post to one of ``EXTERNAL_FORM_POST_PATHS``.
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
        external_form_post = (
            request.method == "POST" and request.path_info in EXTERNAL_FORM_POST_PATHS
        )
        if origin and request.method != "OPTIONS" and not external_form_post:
            if not self._is_allowed_origin(request, origin):
                return HttpResponseForbidden("Invalid origin")

        return self.get_response(request)
