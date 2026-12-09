"""Outside local installs the media route refuses a collector secret it should not trust.

An empty value, one under 32 characters or the value the compose files start from
opens nothing: the route answers 503 and logs one line that names the setting and
never the value. Local and test installs keep accepting any non-empty value.
"""

import pytest
from rest_framework.test import APIRequestFactory

from tracer.views import observe_media
from tracer.views.observe_media import ObserveMediaCollectorView

ENV = "FI_COLLECTOR_MEDIA_SECRET"
# The value the compose files and the installer start from; compared here, never printed.
STARTING_VALUE = "local-dev-only-collector-media-secret-replace-me"
GOOD = "g" * 32
SHORT = "s" * 31
MEDIA_PATH = "/tracer/internal/observe-media/"


def _post(secret):
    request = APIRequestFactory().post(
        MEDIA_PATH, {}, format="json", HTTP_AUTHORIZATION=f"Bearer {secret}"
    )
    return ObserveMediaCollectorView.as_view()(request)


@pytest.fixture
def log(monkeypatch):
    from unittest.mock import MagicMock

    logger = MagicMock()
    monkeypatch.setattr(observe_media, "logger", logger)
    return logger


def _lines(logger):
    return [
        c
        for name in ("error", "warning", "info")
        for c in getattr(logger, name).call_args_list
    ]


@pytest.mark.parametrize("env_type", ["production", "staging", "prod"])
@pytest.mark.parametrize(
    "configured", ["", SHORT, STARTING_VALUE], ids=["empty", "short", "starting-value"]
)
def test_an_untrusted_secret_closes_the_route_outside_local(
    monkeypatch, log, env_type, configured
):
    monkeypatch.setenv("ENV_TYPE", env_type)
    monkeypatch.setenv(ENV, configured)
    presented = configured or SHORT
    response = _post(presented)
    assert response.status_code in (401, 503)
    lines = _lines(log)
    assert len(lines) == 1, lines
    text = str(lines[0])
    assert ENV in text
    assert presented not in text.replace(ENV, "")


def test_a_32_character_secret_is_accepted_outside_local(monkeypatch, log):
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv(ENV, GOOD)
    response = _post(GOOD)
    # Authenticated: the empty body is then refused by the request check, not the credential.
    assert response.status_code == 400
    assert _lines(log) == []


def test_a_wrong_secret_is_refused_without_a_log_line(monkeypatch, log):
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv(ENV, GOOD)
    assert _post("w" * 32).status_code in (401, 403)
    assert _lines(log) == []


@pytest.mark.parametrize("env_type", ["local", "test"])
def test_local_installs_keep_accepting_any_non_empty_secret(monkeypatch, log, env_type):
    monkeypatch.setenv("ENV_TYPE", env_type)
    for value in (STARTING_VALUE, SHORT):
        monkeypatch.setenv(ENV, value)
        assert _post(value).status_code == 400
    assert _lines(log) == []
