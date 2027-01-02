"""Which addresses a custom model's API base may use, by deployment."""

from contextlib import ExitStack

import pytest

from model_hub.utils import custom_model_credentials as credentials
from model_hub.utils import litellm_client_guard as guard
from model_hub.utils.custom_model_credentials import (
    API_BASE_NOT_ALLOWED,
    api_base_url_error,
    private_model_endpoints_allowed,
)
from tfc.utils import ssrf_guard
from tfc.utils.ssrf_guard import EndpointPolicy

PRIVATE_LITERAL = "http://10.20.30.40:8080/v1"
PRIVATE_NAME = "http://mock-llm:8080"
NEVER_ALLOWED = (
    "http://127.0.0.1:8080/v1",
    "http://localhost:8080/v1",
    "http://169.254.169.254/latest",
    "http://metadata.google.internal/computeMetadata/v1",
)


@pytest.fixture
def private_allowed(monkeypatch):
    def set_allowed(value):
        monkeypatch.setattr(
            credentials, "private_model_endpoints_allowed", lambda: value
        )

    return set_allowed


@pytest.mark.parametrize("url", [PRIVATE_LITERAL, PRIVATE_NAME])
def test_public_only_refuses_private_api_base(private_allowed, url):
    private_allowed(False)
    assert api_base_url_error(url) == API_BASE_NOT_ALLOWED


@pytest.mark.parametrize("url", [PRIVATE_LITERAL, PRIVATE_NAME])
def test_private_allowed_accepts_private_api_base(private_allowed, url):
    private_allowed(True)
    assert api_base_url_error(url) is None


@pytest.mark.parametrize("url", NEVER_ALLOWED)
@pytest.mark.parametrize("value", [False, True])
def test_loopback_and_metadata_refused_under_every_policy(private_allowed, value, url):
    private_allowed(value)
    assert api_base_url_error(url) == API_BASE_NOT_ALLOWED


@pytest.mark.parametrize(
    ("deployment", "allow_env", "deny_env", "expected"),
    [
        ("", "", "", True),
        ("", "true", "", True),
        ("", "", "false", True),
        ("", "", "true", False),
        ("", "true", "true", False),
        ("US", "", "", False),
        ("US", "true", "false", False),
        ("EU", "", "", False),
    ],
)
def test_self_hosted_allows_private_api_bases_unless_denied(
    monkeypatch, settings, deployment, allow_env, deny_env, expected
):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    settings.CLOUD_DEPLOYMENT = deployment
    monkeypatch.setenv("FALCON_MCP_ALLOW_PRIVATE_URLS", allow_env)
    monkeypatch.setenv(ssrf_guard.DENY_PRIVATE_MODEL_ENDPOINTS_ENV, deny_env)
    assert private_model_endpoints_allowed() is expected
    assert (api_base_url_error(PRIVATE_LITERAL) is None) is expected


def test_self_hosted_default_still_refuses_loopback_and_metadata(monkeypatch, settings):
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv(ssrf_guard.DENY_PRIVATE_MODEL_ENDPOINTS_ENV, raising=False)
    assert {api_base_url_error(url) for url in NEVER_ALLOWED} == {API_BASE_NOT_ALLOWED}


def test_mcp_connectors_keep_their_own_opt_in(monkeypatch, settings):
    """Custom models allow private addresses; connectors still need their
    own setting."""
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.delenv("FALCON_MCP_ALLOW_PRIVATE_URLS", raising=False)
    monkeypatch.delenv(ssrf_guard.DENY_PRIVATE_MODEL_ENDPOINTS_ENV, raising=False)
    assert private_model_endpoints_allowed() is True
    assert ssrf_guard.model_endpoint_policy() is EndpointPolicy.PUBLIC_ONLY


@pytest.mark.parametrize("value", [False, True])
def test_guarded_clients_pin_with_the_policy(monkeypatch, value):
    seen = []

    class _Stop(Exception):
        pass

    def fake_pinned(**kwargs):
        seen.append(kwargs["allow_private"])
        raise _Stop

    monkeypatch.setattr(guard, "private_model_endpoints_allowed", lambda: value)
    monkeypatch.setattr(guard, "pinned_client", fake_pinned)
    payload = {"model": "openai/m", "api_key": "k", "api_base": PRIVATE_LITERAL}
    with ExitStack() as stack, pytest.raises(_Stop):
        stack.enter_context(guard.guarded_litellm_client(payload))
    assert seen == [value]
