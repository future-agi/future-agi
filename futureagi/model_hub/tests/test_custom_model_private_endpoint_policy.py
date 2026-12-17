"""Custom model API bases follow the deployment's model endpoint policy."""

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
def policy(monkeypatch):
    def set_policy(value):
        monkeypatch.setattr(credentials, "model_endpoint_policy", lambda: value)

    return set_policy


@pytest.mark.parametrize("url", [PRIVATE_LITERAL, PRIVATE_NAME])
def test_public_only_refuses_private_api_base(policy, url):
    policy(EndpointPolicy.PUBLIC_ONLY)
    assert api_base_url_error(url) == API_BASE_NOT_ALLOWED


@pytest.mark.parametrize("url", [PRIVATE_LITERAL, PRIVATE_NAME])
def test_private_allowed_accepts_private_api_base(policy, url):
    policy(EndpointPolicy.PRIVATE_ALLOWED)
    assert api_base_url_error(url) is None


@pytest.mark.parametrize("url", NEVER_ALLOWED)
@pytest.mark.parametrize(
    "value", [EndpointPolicy.PUBLIC_ONLY, EndpointPolicy.PRIVATE_ALLOWED]
)
def test_loopback_and_metadata_refused_under_every_policy(policy, value, url):
    policy(value)
    assert api_base_url_error(url) == API_BASE_NOT_ALLOWED


@pytest.mark.parametrize(
    ("hosted", "allow_env", "deny_env", "expected"),
    [
        (False, "", "", False),
        (False, "true", "", True),
        (False, "true", "true", False),
        (True, "true", "", False),
    ],
)
def test_policy_is_public_only_unless_a_self_hosted_operator_opts_in(
    monkeypatch, settings, hosted, allow_env, deny_env, expected
):
    monkeypatch.setattr(ssrf_guard, "_is_hosted", lambda: hosted)
    if hasattr(settings, "FALCON_MCP_ALLOW_PRIVATE_URLS"):
        del settings.FALCON_MCP_ALLOW_PRIVATE_URLS
    monkeypatch.setenv("FALCON_MCP_ALLOW_PRIVATE_URLS", allow_env)
    monkeypatch.setenv(ssrf_guard.DENY_PRIVATE_MODEL_ENDPOINTS_ENV, deny_env)
    assert private_model_endpoints_allowed() is expected
    assert (api_base_url_error(PRIVATE_LITERAL) is None) is expected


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
