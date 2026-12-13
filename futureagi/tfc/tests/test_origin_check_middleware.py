"""Regression tests for OriginCheckMiddleware (CORS origin allowlist enforcement)."""

from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from tfc.middleware.cors_origin import OriginCheckMiddleware


def _ok_view(_request):
    return HttpResponse("ok", status=200)


class TestOriginCheckMiddleware:
    def setup_method(self):
        self.factory = RequestFactory()
        self.mw = OriginCheckMiddleware(_ok_view)

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=["https://app.example.com"],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
        CORS_ORIGIN_REGEX_WHITELIST=[],
    )
    def test_rejects_disallowed_cross_origin_request_with_403(self):
        req = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://evil.attacker.invalid",
        )
        resp = self.mw(req)
        assert resp.status_code == 403

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=["https://app.example.com"],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
        CORS_ORIGIN_REGEX_WHITELIST=[],
    )
    def test_allows_explicitly_listed_origin(self):
        req = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://app.example.com",
        )
        resp = self.mw(req)
        assert resp.status_code == 200

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=[],
        CORS_ALLOWED_ORIGIN_REGEXES=[r"^https://.*\.preview\.example\.com$"],
        CORS_ORIGIN_REGEX_WHITELIST=[],
    )
    def test_allows_regex_matched_origin_and_blocks_non_matching(self):
        ok_req = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://pr-42.preview.example.com",
        )
        assert self.mw(ok_req).status_code == 200

        bad_req = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://preview.example.com.evil.invalid",
        )
        assert self.mw(bad_req).status_code == 403

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=[],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
        CORS_ORIGIN_REGEX_WHITELIST=[],
    )
    def test_allows_same_origin_and_options_preflight_and_missing_origin(self):
        same_origin = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://api.example.com",
            secure=True,
        )
        assert self.mw(same_origin).status_code == 200

        scheme_mismatch = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="http://api.example.com",
            secure=True,
        )
        assert self.mw(scheme_mismatch).status_code == 403

        no_origin = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
        )
        assert self.mw(no_origin).status_code == 200

        preflight = self.factory.options(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://evil.attacker.invalid",
        )
        assert self.mw(preflight).status_code == 200

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=True,
        CORS_ALLOWED_ORIGINS=[],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
        CORS_ORIGIN_REGEX_WHITELIST=[],
    )
    def test_allows_cross_origin_when_cors_allow_all_origins_enabled(self):
        req = self.factory.post(
            "/accounts/user-info/",
            HTTP_HOST="localhost:8000",
            HTTP_ORIGIN="http://localhost:3000",
        )
        assert self.mw(req).status_code == 200
