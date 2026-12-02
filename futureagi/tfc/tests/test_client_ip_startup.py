"""Startup reporting and request logging for AUTH_TRUSTED_PROXY_CIDRS."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
import structlog
from django.apps import apps
from django_structlog.middlewares import RequestMiddleware
from structlog.testing import capture_logs

from tfc.logging.middleware import CallbackRequestMiddleware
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


def _request(peer, forwarded):
    return SimpleNamespace(
        META={"REMOTE_ADDR": peer, "HTTP_X_FORWARDED_FOR": forwarded}
    )


# Intended change: request logs used to bind the client address (the resolved
# one with trusted proxies, django-structlog's default without). The address
# is a personal field, so nothing is bound in either case and the base
# binding is never reached. Rate limits still resolve it from the request.
@pytest.mark.parametrize("proxies", ["10.0.0.0/24", ""], ids=["proxies", "unset"])
def test_request_logs_never_bind_the_client_address(settings, proxies):
    settings.AUTH_TRUSTED_PROXY_CIDRS = proxies
    structlog.contextvars.clear_contextvars()
    try:
        with patch.object(RequestMiddleware, "bind_ip") as base:
            CallbackRequestMiddleware.bind_ip(
                _request("10.0.0.1", "198.51.100.4, 10.0.0.2")
            )
        base.assert_not_called()
        bound = structlog.contextvars.get_contextvars()
        assert "ip" not in bound
        assert "198.51.100.4" not in repr(bound)
    finally:
        structlog.contextvars.clear_contextvars()
