"""Regression tests for OriginCheckMiddleware (CORS origin allowlist enforcement)."""

import pytest
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.urls import resolve

from tfc.middleware.cors_origin import (
    EXTERNAL_FORM_POST_PATHS,
    OriginCheckMiddleware,
)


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

    @pytest.mark.parametrize(
        "path,view",
        [
            ("/saml2_auth/acs/", "acs"),
            ("/accounts/aws-marketplace/verify-token/", "aws-marketplace-verify-token"),
            (
                "/accounts/aws-marketplace/launch-software/",
                "aws-marketplace-launch-software",
            ),
            ("/accounts/gcp-marketplace/verify-token/", "gcp-marketplace-verify-token"),
        ],
    )
    @pytest.mark.parametrize("origin", ["https://idp.customer.example", "null"])
    @override_settings(
        CORS_ALLOW_ALL_ORIGINS=False,
        CORS_ALLOWED_ORIGINS=["https://app.example.com"],
        CORS_ALLOWED_ORIGIN_REGEXES=[],
        CORS_ORIGIN_REGEX_WHITELIST=[],
    )
    def test_a_form_that_another_site_posts_by_design_arrives(self, path, view, origin):
        assert resolve(path).url_name == view
        headers = {"HTTP_HOST": "api.example.com", "HTTP_ORIGIN": origin}

        assert self.mw(self.factory.post(path, **headers)).status_code == 200
        # Only the form post itself: no other call, and no address next to it.
        assert self.mw(self.factory.get(path, **headers)).status_code == 403
        assert self.mw(self.factory.post(f"{path}x/", **headers)).status_code == 403

    def test_the_list_names_only_the_pages_tested_above(self):
        assert len(EXTERNAL_FORM_POST_PATHS) == 4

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


@pytest.fixture
def restricted(settings):
    settings.CORS_ALLOW_ALL_ORIGINS = False
    settings.CORS_ALLOWED_ORIGINS = ["https://app.example.com"]
    settings.CORS_ALLOWED_ORIGIN_REGEXES = []
    settings.CORS_ORIGIN_REGEX_WHITELIST = []


def _status(path, origin, method="post"):
    request = getattr(RequestFactory(), method)(
        path, HTTP_HOST="api.example.com", HTTP_ORIGIN=origin
    )
    return OriginCheckMiddleware(_ok_view)(request).status_code


@pytest.mark.parametrize("path", sorted(EXTERNAL_FORM_POST_PATHS))
@pytest.mark.parametrize("origin", ["https://idp.example.org", "null"])
def test_forms_posted_from_another_site_pass(restricted, path, origin):
    # A renamed route must be renamed in the list too.
    assert resolve(path)
    assert _status(path, origin) == 200
    assert _status(f"/api{path}", origin) == 200
    assert _status(path, origin, method="get") == 403


@pytest.mark.parametrize(
    "path",
    [
        "/accounts/user-info/",
        "/saml2_auth/idp-uploads/",
        "/saml2_auth/acs/extra/",
        "/accounts/aws-marketplace/signup/",
    ],
)
def test_other_posts_from_another_site_are_refused(restricted, path):
    assert _status(path, "https://idp.example.org") == 403
    assert _status(path, "null") == 403
