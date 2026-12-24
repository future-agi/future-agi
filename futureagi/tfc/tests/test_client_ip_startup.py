"""Startup reporting and request logging for AUTH_TRUSTED_PROXY_CIDRS."""

from unittest.mock import patch

import pytest
import structlog
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory
from django_structlog.middlewares import RequestMiddleware
from structlog.testing import capture_logs

from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.telemetry.middleware import OTelContextMiddleware
from tfc.utils import client_ip

pytestmark = pytest.mark.unit


class _Logger:
    def __init__(self):
        self.errors = []

    def error(self, event, **fields):
        self.errors.append((event, fields))


@pytest.fixture(autouse=True)
def no_environment_value(monkeypatch):
    monkeypatch.delenv("AUTH_TRUSTED_PROXY_CIDRS", raising=False)


@pytest.mark.parametrize("deployment", ["US", "eu", " DEV ", "staging"])
def test_hosted_deployment_without_proxies_logs_an_error(settings, deployment):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    logger = _Logger()
    assert client_ip.check_trusted_proxy_setting(deployment, logger) is False
    assert logger.errors == [
        (
            "trusted_proxy_setting_missing",
            {
                "setting": "AUTH_TRUSTED_PROXY_CIDRS",
                "detail": (
                    "see AUTH_TRUSTED_PROXY_CIDRS in deploy/env-reference.toml; "
                    "set the per-region values from the deployment configuration"
                ),
            },
        )
    ]


@pytest.mark.parametrize("deployment", ["", "  ", None])
def test_self_hosted_install_without_proxies_logs_nothing(settings, deployment):
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    logger = _Logger()
    assert client_ip.check_trusted_proxy_setting(deployment, logger) is True
    assert logger.errors == []


@pytest.mark.parametrize("deployment", ["US", ""])
def test_configured_proxies_log_nothing(settings, deployment):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "35.191.0.0/16,130.211.0.0/22"
    logger = _Logger()
    assert client_ip.check_trusted_proxy_setting(deployment, logger) is True
    assert logger.errors == []


@pytest.mark.parametrize("deployment", ["US", ""])
def test_unparseable_value_logs_an_error(settings, deployment):
    settings.AUTH_TRUSTED_PROXY_CIDRS = "35.191.0.0/16,not-a-network"
    logger = _Logger()
    assert client_ip.check_trusted_proxy_setting(deployment, logger) is False
    assert [event for event, _ in logger.errors] == [
        "trusted_proxy_setting_unparseable"
    ]
    assert logger.errors[0][1]["setting"] == "AUTH_TRUSTED_PROXY_CIDRS"


@pytest.mark.parametrize("value", [",", "0"])
@pytest.mark.parametrize("deployment", ["US", ""])
def test_value_without_a_usable_entry_logs_an_error(settings, deployment, value):
    settings.AUTH_TRUSTED_PROXY_CIDRS = value
    logger = _Logger()
    assert client_ip.check_trusted_proxy_setting(deployment, logger) is False
    assert [event for event, _ in logger.errors] == [
        "trusted_proxy_setting_unparseable"
    ]


def test_the_check_never_raises(settings):
    settings.AUTH_TRUSTED_PROXY_CIDRS = object()
    logger = _Logger()
    assert client_ip.check_trusted_proxy_setting("US", logger) is False


def test_app_startup_runs_the_check(settings):
    settings.CLOUD_DEPLOYMENT = "US"
    settings.AUTH_TRUSTED_PROXY_CIDRS = ""
    with capture_logs() as records:
        apps.get_app_config("tfc")._check_trusted_proxy_setting()
    errors = [r for r in records if r["log_level"] == "error"]
    assert [r["event"] for r in errors] == ["trusted_proxy_setting_missing"]
    assert errors[0]["setting"] == "AUTH_TRUSTED_PROXY_CIDRS"


def test_app_startup_is_quiet_when_configured(settings):
    settings.CLOUD_DEPLOYMENT = "US"
    settings.AUTH_TRUSTED_PROXY_CIDRS = "35.191.0.0/16"
    with capture_logs() as records:
        apps.get_app_config("tfc")._check_trusted_proxy_setting()
    assert [r for r in records if r["log_level"] == "error"] == []


@pytest.mark.parametrize(
    "middleware,field",
    [(CallbackRequestMiddleware, "ip"), (OTelContextMiddleware, "client_ip")],
)
@pytest.mark.parametrize("cidrs", ["", "10.0.0.0/24"], ids=["unset", "proxies"])
def test_request_middleware_never_binds_client_address(
    settings, middleware, field, cidrs
):
    settings.AUTH_TRUSTED_PROXY_CIDRS = cidrs
    request = RequestFactory().get(
        "/",
        REMOTE_ADDR="10.0.0.1",
        HTTP_X_FORWARDED_FOR="198.51.100.4, 10.0.0.2",
    )
    request.user = AnonymousUser()

    def get_response(request):
        bound = structlog.contextvars.get_contextvars()
        assert field not in bound
        assert "10.0.0.1" not in repr(bound)
        assert "198.51.100.4" not in repr(bound)
        return HttpResponse()

    structlog.contextvars.clear_contextvars()
    try:
        with patch.object(RequestMiddleware, "bind_ip") as base:
            assert middleware(get_response)(request).status_code == 200
        base.assert_not_called()
    finally:
        structlog.contextvars.clear_contextvars()
