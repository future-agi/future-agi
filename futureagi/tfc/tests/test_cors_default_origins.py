"""Regression tests for default CORS origin and credential settings."""

import pytest
from corsheaders.middleware import CorsMiddleware
from django.apps import apps
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from tfc.settings import settings as app_settings
from tfc.settings.cors import check_cors_origins_setting, resolve_cors_settings

pytestmark = pytest.mark.unit


class _Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, event, **fields):
        self.warnings.append((event, fields))


def _cors_response(origin: str, path: str = "/api/v1/health/"):
    middleware = CorsMiddleware(lambda _req: HttpResponse("ok", status=200))
    request = RequestFactory().get(
        path,
        HTTP_HOST="api.example.com",
        HTTP_ORIGIN=origin,
    )
    return middleware(request)


def test_unset_cors_allowed_origins_defaults_fail_closed_without_credentials():
    resolved = resolve_cors_settings([], [])
    assert resolved["CORS_ALLOW_ALL_ORIGINS"] is False
    assert resolved["CORS_ORIGIN_ALLOW_ALL"] is False
    assert resolved["CORS_ALLOWED_ORIGINS"] == []
    assert resolved["CORS_ALLOW_CREDENTIALS"] is False

    # Verify the booted settings module itself does not combine wildcard + credentials.
    if not app_settings.CORS_ALLOWED_ORIGINS and not (
        app_settings.CORS_ALLOWED_ORIGIN_REGEXES
    ):
        assert app_settings.CORS_ALLOW_ALL_ORIGINS is False
        assert app_settings.CORS_ALLOW_CREDENTIALS is False

    with override_settings(**resolved):
        resp = _cors_response("https://unlisted.example")
        assert "Access-Control-Allow-Credentials" not in resp
        assert "Access-Control-Allow-Origin" not in resp


def test_explicit_cors_allowed_origins_keeps_credentials_for_listed_origin_only():
    resolved = resolve_cors_settings(["https://app.example.com"], [])
    assert resolved["CORS_ALLOW_ALL_ORIGINS"] is False
    assert resolved["CORS_ALLOWED_ORIGINS"] == ["https://app.example.com"]
    assert resolved["CORS_ALLOW_CREDENTIALS"] is True

    with override_settings(**resolved):
        allowed = _cors_response("https://app.example.com")
        assert allowed["Access-Control-Allow-Origin"] == "https://app.example.com"
        assert allowed["Access-Control-Allow-Credentials"] == "true"

        unlisted = _cors_response("https://unlisted.example")
        assert "Access-Control-Allow-Origin" not in unlisted
        assert "Access-Control-Allow-Credentials" not in unlisted


def test_regex_only_cors_origins_enables_credentials_without_allow_all():
    resolved = resolve_cors_settings([], [r"^https://.*\.preview\.example\.com$"])
    assert resolved["CORS_ALLOW_ALL_ORIGINS"] is False
    assert resolved["CORS_ALLOW_CREDENTIALS"] is True

    with override_settings(**resolved):
        matched = _cors_response("https://pr-7.preview.example.com")
        assert matched["Access-Control-Allow-Origin"] == (
            "https://pr-7.preview.example.com"
        )
        assert matched["Access-Control-Allow-Credentials"] == "true"

        unlisted = _cors_response("https://unlisted.example")
        assert "Access-Control-Allow-Origin" not in unlisted
        assert "Access-Control-Allow-Credentials" not in unlisted


def test_explicit_wildcard_disables_credentials():
    resolved = resolve_cors_settings(["*"], [])
    assert resolved["CORS_ALLOW_ALL_ORIGINS"] is True
    assert resolved["CORS_ALLOWED_ORIGINS"] == []
    assert resolved["CORS_ALLOW_CREDENTIALS"] is False

    with override_settings(**resolved):
        resp = _cors_response("https://any.example")
        assert resp["Access-Control-Allow-Origin"] == "*"
        assert "Access-Control-Allow-Credentials" not in resp


@pytest.mark.parametrize("deployment", ["US", "eu", " DEV ", "staging"])
def test_cloud_deployment_without_cors_origins_logs_warning(deployment):
    logger = _Logger()
    assert check_cors_origins_setting(deployment, [], [], logger) is False
    assert len(logger.warnings) == 1
    event, fields = logger.warnings[0]
    assert event == "cors_allowed_origins_missing"
    assert fields["setting"] == "CORS_ALLOWED_ORIGINS"


@pytest.mark.parametrize("deployment", ["", "  ", None])
def test_self_hosted_without_cors_origins_logs_nothing(deployment):
    logger = _Logger()
    assert check_cors_origins_setting(deployment, [], [], logger) is True
    assert logger.warnings == []


def test_cloud_deployment_with_explicit_origins_logs_nothing():
    logger = _Logger()
    assert (
        check_cors_origins_setting("US", ["https://app.example.com"], [], logger)
        is True
    )
    assert logger.warnings == []


def test_tfc_app_config_startup_hook_runs_without_error():
    apps.get_app_config("tfc")._check_cors_origins_setting()
