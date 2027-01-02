"""Unit tests for the CORS origin policy settings derive at start-up."""

from __future__ import annotations

import logging
import re

import pytest
from corsheaders.middleware import CorsMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from tfc.middleware.cors_origin import OriginCheckMiddleware
from tfc.utils.cors_defaults import (
    ANY_ORIGIN_WARNING,
    LOCAL_DEV_CORS_ORIGINS,
    is_public_origin,
    normalize_cors_origin,
    resolve_cors_policy,
    wildcard_origin_regexes,
)


def _policy(**overrides):
    kwargs = {
        "explicit_origins": [],
        "origin_regexes": [],
        "app_base_url": "",
        "frontend_base_url": "",
        "base_url": "",
        "is_local": False,
    }
    kwargs.update(overrides)
    return resolve_cors_policy(**kwargs)


@pytest.mark.unit
class TestNormalizeOrigin:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("https://App.Example.com/login", "https://app.example.com"),
            ("HTTPS://App.Example.com:443/path", "https://app.example.com"),
            ("http://App.Example.com:80/", "http://app.example.com"),
            ("https://app.example.com:8443/path", "https://app.example.com:8443"),
            ("https://münchen.example/app", "https://xn--mnchen-3ya.example"),
            ("http://localhost:3000/", "http://localhost:3000"),
            # APP_URL may be host[:port] without a scheme.
            ("app.example.com", "https://app.example.com"),
            ("localhost:3000", "http://localhost:3000"),
            ("127.0.0.1:3000", "http://127.0.0.1:3000"),
            ("ftp://example.com", None),
            ("", None),
            (None, None),
        ],
    )
    def test_normalize(self, raw, expected):
        assert normalize_cors_origin(raw) == expected

    @pytest.mark.parametrize(
        "origin, public",
        [
            ("https://app.example.com", True),
            ("http://192.168.1.5:3000", True),
            ("http://localhost:3000", False),
            ("http://app.localhost:3000", False),
            ("http://127.0.0.1:3000", False),
            ("http://[::1]:3000", False),
            ("http://0.0.0.0:3000", False),
            (None, False),
        ],
    )
    def test_is_public_origin(self, origin, public):
        assert is_public_origin(origin) is public


@pytest.mark.unit
class TestResolveCorsPolicy:
    def test_explicit_star_keeps_any_origin(self):
        assert _policy(explicit_origins=["*"]) == (True, [])

    def test_explicit_origins_win_over_derived_urls(self):
        assert _policy(
            explicit_origins=["https://ui.example.com/", "https://ui.example.com"],
            frontend_base_url="https://other.example.com",
        ) == (False, ["https://ui.example.com"])

    @pytest.mark.parametrize("restrict_to_ui", [False, True])
    def test_explicit_origins_do_not_need_the_switch(self, restrict_to_ui):
        assert _policy(
            explicit_origins=["https://ui.example.com"],
            restrict_to_ui=restrict_to_ui,
        ) == (False, ["https://ui.example.com"])

    def test_public_ui_url_alone_keeps_any_origin(self, caplog):
        with caplog.at_level(logging.WARNING, logger="tfc.utils.cors_defaults"):
            assert _policy(
                app_base_url="https://app.example.com",
                frontend_base_url="https://app.example.com",
                base_url="https://api.example.com",
            ) == (True, [])
        assert ANY_ORIGIN_WARNING in caplog.text

    def test_regexes_alone_keep_any_origin(self):
        assert _policy(origin_regexes=[r"^https://.*\.example\.com$"]) == (True, [])

    def test_regexes_with_the_switch_turn_off_allow_all(self):
        assert _policy(
            origin_regexes=[r"^https://.*\.example\.com$"], restrict_to_ui=True
        ) == (False, [])

    def test_extra_origins_join_the_restricted_list(self):
        assert _policy(
            app_base_url="https://app.example.com",
            restrict_to_ui=True,
            extra_origins=["https://tools.example.com/", "https://*.example.com"],
        ) == (False, ["https://app.example.com", "https://tools.example.com"])

    def test_public_ui_url_restricts_to_own_origins(self):
        assert _policy(
            app_base_url="https://app.example.com",
            frontend_base_url="https://ui.example.com/path",
            base_url="https://api.example.com",
            restrict_to_ui=True,
        ) == (
            False,
            [
                "https://ui.example.com",
                "https://app.example.com",
                "https://api.example.com",
            ],
        )

    def test_public_ui_url_on_local_install_keeps_dev_servers(self):
        allow_all, origins = _policy(
            app_base_url="https://app.example.com",
            is_local=True,
            restrict_to_ui=True,
        )
        assert allow_all is False
        assert origins[0] == "https://app.example.com"
        for dev_origin in LOCAL_DEV_CORS_ORIGINS:
            assert dev_origin in origins

    @pytest.mark.parametrize("restrict_to_ui", [False, True])
    def test_compose_default_loopback_app_url_keeps_any_origin(
        self, caplog, restrict_to_ui
    ):
        # A compose install ships APP_URL=localhost:<port>; the UI can still be
        # served from another origin (split origins, a LAN address, E2E stacks).
        with caplog.at_level(logging.WARNING, logger="tfc.utils.cors_defaults"):
            assert _policy(
                app_base_url="http://localhost:3000",
                frontend_base_url="http://localhost:3000",
                base_url="http://localhost:8000",
                restrict_to_ui=restrict_to_ui,
            ) == (True, [])
        assert ANY_ORIGIN_WARNING in caplog.text

    def test_no_urls_keeps_any_origin(self, caplog):
        with caplog.at_level(logging.WARNING, logger="tfc.utils.cors_defaults"):
            assert _policy() == (True, [])
        assert ANY_ORIGIN_WARNING in caplog.text

    def test_local_install_does_not_warn(self, caplog):
        with caplog.at_level(logging.WARNING, logger="tfc.utils.cors_defaults"):
            assert _policy(is_local=True) == (True, [])
        assert ANY_ORIGIN_WARNING not in caplog.text

    def test_api_only_public_base_url_does_not_restrict(self):
        # BASE_URL names the API, not the UI: requests from the API's own
        # origin pass the same-origin check anyway.
        assert _policy(base_url="https://api.example.com", restrict_to_ui=True) == (
            True,
            [],
        )

    def test_trusted_origins_join_a_derived_list_without_wildcards(self):
        assert _policy(
            app_base_url="http://app.example.com",
            base_url="https://api.example.com",
            restrict_to_ui=True,
            trusted_origins=[
                "https://app.example.com",
                "http://app.example.com",
                "https://second.example.com/",
                "https://*.preview.example.com",
            ],
        ) == (
            False,
            [
                "http://app.example.com",
                "https://api.example.com",
                "https://app.example.com",
                "https://second.example.com",
            ],
        )

    @pytest.mark.parametrize(
        "overrides, expected",
        [
            (
                {"explicit_origins": ["https://ui.example.com"]},
                (False, ["https://ui.example.com"]),
            ),
            ({"origin_regexes": [r"^https://ui\.example\.com$"]}, (False, [])),
            # A second trusted address does not name the UI's own.
            ({"app_base_url": "http://localhost:3000"}, (True, [])),
        ],
    )
    def test_trusted_origins_change_no_other_policy(self, overrides, expected):
        assert (
            _policy(
                restrict_to_ui=True,
                trusted_origins=["https://second.example.com"],
                **overrides,
            )
            == expected
        )

    def test_wildcard_origins_become_regexes(self):
        regexes = wildcard_origin_regexes(
            ["https://*.example.com", "https://app.example.com", "https://*", ""]
        )
        assert len(regexes) == 1
        for origin, matches in (
            ("https://a.example.com", True),
            ("https://a.b.example.com", True),
            ("https://example.com", False),
            ("http://a.example.com", False),
            ("https://a.example.com:8443", False),
            ("https://a.example.com.evil.test", False),
            ("https://aXexample.com", False),
            ("https://evil.test/.example.com", False),
        ):
            assert bool(re.match(regexes[0], origin)) is matches, origin


def _ok_view(_request):
    return HttpResponse("ok", status=200)


def _send(origin, method="post"):
    factory = RequestFactory()
    mw = CorsMiddleware(OriginCheckMiddleware(_ok_view))
    request = getattr(factory, method)(
        "/accounts/user-info/",
        HTTP_HOST="api.example.com",
        HTTP_ORIGIN=origin,
    )
    return mw(request)


@pytest.mark.unit
class TestPolicyThroughMiddleware:
    def test_split_origin_install_without_public_ui_url_is_served(self):
        allow_all, origins = _policy(
            app_base_url="http://localhost:3000", base_url="http://localhost:8000"
        )
        with override_settings(
            CORS_ALLOW_ALL_ORIGINS=allow_all,
            CORS_ALLOWED_ORIGINS=origins,
            CORS_ALLOWED_ORIGIN_REGEXES=[],
            CORS_ORIGIN_REGEX_WHITELIST=[],
            CORS_ALLOW_CREDENTIALS=True,
        ):
            response = _send("https://attachments.example.test")
        assert response.status_code == 200
        assert (
            response["Access-Control-Allow-Origin"]
            == "https://attachments.example.test"
        )

    def test_page_of_another_address_is_served_next_to_a_public_ui_url(self):
        allow_all, origins = _policy(
            frontend_base_url="https://app.example.com",
            base_url="https://api.example.com",
        )
        with override_settings(
            CORS_ALLOW_ALL_ORIGINS=allow_all,
            CORS_ALLOWED_ORIGINS=origins,
            CORS_ALLOWED_ORIGIN_REGEXES=[],
            CORS_ORIGIN_REGEX_WHITELIST=[],
            CORS_ALLOW_CREDENTIALS=True,
        ):
            response = _send("https://tools.example.org")
        assert response.status_code == 200
        assert response["Access-Control-Allow-Origin"] == "https://tools.example.org"

    def test_restricted_public_ui_url_refuses_other_origins(self):
        allow_all, origins = _policy(
            frontend_base_url="https://app.example.com",
            base_url="https://api.example.com",
            restrict_to_ui=True,
        )
        with override_settings(
            CORS_ALLOW_ALL_ORIGINS=allow_all,
            CORS_ALLOWED_ORIGINS=origins,
            CORS_ALLOWED_ORIGIN_REGEXES=[],
            CORS_ORIGIN_REGEX_WHITELIST=[],
            CORS_ALLOW_CREDENTIALS=True,
        ):
            blocked = _send("https://unlisted.example")
            allowed = _send("https://app.example.com")
        assert blocked.status_code == 403
        assert "Access-Control-Allow-Origin" not in blocked
        assert allowed.status_code == 200
        assert allowed["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert allowed["Access-Control-Allow-Credentials"] == "true"
