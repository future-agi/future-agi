"""Unit tests for explicit default CORS allowed-origin configuration."""

from __future__ import annotations

import pytest
from corsheaders.middleware import CorsMiddleware
from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from tfc.middleware.cors_origin import OriginCheckMiddleware
from tfc.settings.settings import (
    _LOCAL_DEV_CORS_ORIGINS,
    _default_cors_allowed_origins,
    _normalize_cors_origin,
    _parse_cors_allowed_origins,
    _resolve_cors_allowed_origins,
)


def _ok_view(_request):
    return HttpResponse("ok", status=200)


@pytest.mark.unit
class TestCorsSettingsDefaults:
    def test_cors_allow_all_origins_is_disabled_by_default(self):
        assert settings.CORS_ALLOW_ALL_ORIGINS is False
        assert settings.CORS_ORIGIN_ALLOW_ALL is False
        assert settings.CORS_ALLOW_CREDENTIALS is True

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("https://App.Example.com/login", "https://app.example.com"),
            ("HTTPS://App.Example.com:443/path", "https://app.example.com"),
            ("http://App.Example.com:80/", "http://app.example.com"),
            ("https://app.example.com:8443/path", "https://app.example.com:8443"),
            ("https://münchen.example/app", "https://xn--mnchen-3ya.example"),
            ("http://localhost:3000/", "http://localhost:3000"),
            ("ftp://example.com", None),
            ("app.example.com", None),
            ("", None),
            (None, None),
        ],
    )
    def test_normalize_cors_origin(self, raw, expected):
        assert _normalize_cors_origin(raw) == expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("", []),
            ("*", []),
            (" * , ", []),
            ("https://app.example.com,*", ["https://app.example.com"]),
            (
                "*, https://a.example.com, *, https://b.example.com",
                ["https://a.example.com", "https://b.example.com"],
            ),
        ],
    )
    def test_parse_cors_allowed_origins_filters_wildcard(self, raw, expected):
        assert _parse_cors_allowed_origins(raw) == expected

    def test_default_origins_non_local_uses_configured_urls_only(self):
        origins = _default_cors_allowed_origins(
            app_base_url="https://app.example.com",
            frontend_base_url="https://ui.example.com/path",
            base_url="https://api.example.com",
            is_local=False,
        )
        assert origins == [
            "https://ui.example.com",
            "https://app.example.com",
            "https://api.example.com",
        ]

    def test_default_origins_bare_app_url_and_extra_csrf_origins(self):
        origins = _default_cors_allowed_origins(
            app_base_url="https://app.example.com",
            frontend_base_url="https://ui.example.com",
            base_url="https://api.example.com",
            is_local=False,
            app_url="app.example.com",
            app_url_scheme="",
            extra_csrf_origins=(
                "http://app.localhost:3100, https://Partner.Example.com:443/path, *"
            ),
        )
        assert origins == [
            "https://ui.example.com",
            "https://app.example.com",
            "https://api.example.com",
            "http://app.example.com",
            "http://app.localhost:3100",
            "https://partner.example.com",
        ]

    def test_default_origins_explicit_app_url_scheme_keeps_only_that_scheme(self):
        origins = _default_cors_allowed_origins(
            app_base_url="https://app.example.com",
            frontend_base_url="https://app.example.com",
            base_url="https://api.example.com",
            is_local=False,
            app_url="app.example.com",
            app_url_scheme="https",
        )
        assert origins == [
            "https://app.example.com",
            "https://api.example.com",
        ]

    def test_resolve_cors_allowed_origins_derives_from_env_when_cors_unset(self):
        env = {
            "APP_URL": "app.example.com",
            "FRONTEND_URL": "https://ui.example.com/login",
            "BASE_URL": "https://api.example.com",
            "EXTRA_CSRF_ORIGINS": (
                "http://app.localhost:3100, https://extra.example.com:8443/cb"
            ),
        }
        origins = _resolve_cors_allowed_origins(env, is_local=False)
        assert origins == [
            "https://ui.example.com",
            "https://app.example.com",
            "https://api.example.com",
            "http://app.example.com",
            "http://app.localhost:3100",
            "https://extra.example.com:8443",
        ]

    def test_resolve_cors_allowed_origins_stays_empty_when_only_regexes_set(self):
        env = {
            "APP_URL": "app.example.com",
            "FRONTEND_URL": "https://ui.example.com",
            "BASE_URL": "https://api.example.com",
            "EXTRA_CSRF_ORIGINS": "http://app.localhost:3100",
            "CORS_ALLOWED_ORIGIN_REGEXES": r"^https://.*\.example\.com$",
        }
        assert _resolve_cors_allowed_origins(env, is_local=False) == []

    def test_resolve_cors_allowed_origins_ignores_wildcard_and_falls_back(self):
        env = {
            "CORS_ALLOWED_ORIGINS": "*",
            "APP_URL": "app.example.com",
            "EXTRA_CSRF_ORIGINS": "http://app.localhost:3100",
        }
        origins = _resolve_cors_allowed_origins(env, is_local=False)
        assert origins == [
            "https://app.example.com",
            "http://app.example.com",
            "http://app.localhost:3100",
        ]

    def test_default_origins_non_local_empty_when_no_urls_configured(self):
        assert (
            _default_cors_allowed_origins(
                app_base_url="",
                frontend_base_url="",
                base_url="",
                is_local=False,
            )
            == []
        )

    def test_default_origins_local_includes_loopback_dev_origins(self):
        origins = _default_cors_allowed_origins(
            app_base_url="http://localhost:3000",
            frontend_base_url="http://localhost:3000",
            base_url="http://localhost:8000",
            is_local=True,
        )
        assert origins[0] == "http://localhost:3000"
        assert "http://localhost:8000" in origins
        for dev_origin in _LOCAL_DEV_CORS_ORIGINS:
            assert dev_origin in origins

    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=["https://app.example.com"],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
        CORS_ORIGIN_REGEX_WHITELIST=[],
        CORS_ALLOW_CREDENTIALS=True,
    )
    def test_unlisted_origin_does_not_receive_credentialed_cors(self):
        factory = RequestFactory()
        mw = CorsMiddleware(OriginCheckMiddleware(_ok_view))

        preflight = factory.options(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://unlisted.example",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        )
        preflight_resp = mw(preflight)
        assert "Access-Control-Allow-Origin" not in preflight_resp
        assert "Access-Control-Allow-Credentials" not in preflight_resp

        blocked = factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://unlisted.example",
        )
        blocked_resp = mw(blocked)
        assert blocked_resp.status_code == 403
        assert "Access-Control-Allow-Origin" not in blocked_resp

        allowed = factory.post(
            "/accounts/user-info/",
            HTTP_HOST="api.example.com",
            HTTP_ORIGIN="https://app.example.com",
        )
        allowed_resp = mw(allowed)
        assert allowed_resp.status_code == 200
        assert allowed_resp["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert allowed_resp["Access-Control-Allow-Credentials"] == "true"
