# ruff: noqa: F811
"""POST /agentcc/provider-credentials/<id>/test/ reports whether the saved
credential reaches its provider. It decrypts the saved key, probes the saved
base URL only, returns no model ids and never shows the key."""

import json
import logging
import uuid
from unittest.mock import patch

import pytest
import requests
from django.core.cache import cache
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.tests.test_provider_key_hint import (  # noqa: F401
    _client_at,
    gateway,
    member_client,
    viewer_client,
)
from integrations.services.credentials import CredentialManager

pytestmark = pytest.mark.django_db

FIXED_KEY = "sk-proj-" + "Rt6yU8iO0pA2sD4fG7hJ9kL1" + "z3x5"
BODY_KEY = "sk-proj-" + "Wq1eR3tY5uI7oP9aS2dF4gH6" + "j8k0"
PROBE = (
    "agentcc.views.provider_credential."
    "AgentccProviderCredentialViewSet._fetch_models_from_provider"
)
MODEL_ID = "gpt-secret-listing-id"


@pytest.fixture(autouse=True)
def clear_throttle():
    cache.clear()
    yield
    cache.clear()


def make(organization, name="openai", api_format="openai", key=FIXED_KEY, **extra):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name=name,
        api_format=api_format,
        base_url=extra.pop("base_url", "https://llm.example.com/v1"),
        encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
        **extra,
    )


def call(client, cred, body=None):
    return client.post(
        f"/agentcc/provider-credentials/{cred.pk}/test/", body or {}, format="json"
    )


def result(response):
    assert response.status_code == 200, response.content
    return response.json()["result"]


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} for url with {FIXED_KEY}", response=response)


def test_connected_when_provider_answers(auth_client, organization):
    cred = make(organization)
    with patch(PROBE, return_value=[MODEL_ID]) as probe:
        response = call(auth_client, cred)
    out = result(response)
    assert out["outcome"] == "connected"
    assert out["message"] == "Connected."
    assert out["code"] is None
    assert MODEL_ID not in json.dumps(response.json())
    args = probe.call_args.args
    assert args[1] == "https://llm.example.com/v1"
    assert args[2] == FIXED_KEY


def test_provider_401_is_refused(auth_client, organization):
    cred = make(organization)
    with patch(PROBE, side_effect=http_error(401)):
        out = result(call(auth_client, cred))
    assert out["outcome"] == "refused"
    assert out["code"] == "provider_authentication_failed"
    assert out["message"].startswith("Provider rejected the credential")


def test_timeout(auth_client, organization):
    cred = make(organization)
    with patch(PROBE, side_effect=requests.exceptions.Timeout("slow")):
        out = result(call(auth_client, cred))
    assert out == {
        "outcome": "timeout",
        "message": "The provider did not answer in time.",
        "code": "provider_timeout",
    }


def test_generic_error(auth_client, organization):
    cred = make(organization)
    with patch(PROBE, side_effect=RuntimeError(f"boom {FIXED_KEY}")):
        response = call(auth_client, cred)
    out = result(response)
    assert out["outcome"] == "error"
    assert out["code"]
    assert out["message"]
    assert FIXED_KEY not in json.dumps(response.json())


@pytest.mark.parametrize("api_format", ["systemone", "typesafe"])
def test_decision_provider_is_not_tested(auth_client, organization, api_format):
    cred = make(organization, name="decider", api_format=api_format)
    with patch(PROBE) as probe:
        out = result(call(auth_client, cred))
    probe.assert_not_called()
    assert out == {
        "outcome": "not_tested",
        "message": "This provider type is not tested from here.",
        "code": "provider_test_unsupported",
    }


def test_member_and_viewer_are_forbidden(
    organization,
    member_client,
    viewer_client,
):
    cred = make(organization)
    with patch(PROBE) as probe:
        assert call(member_client, cred).status_code == 403
        assert call(viewer_client, cred).status_code == 403
    probe.assert_not_called()


def test_other_org_and_deleted_credential_are_404(auth_client, organization):
    other = Organization.objects.create(name="Elsewhere")
    foreign = make(other)
    gone = make(organization, name="groq", deleted=True)
    with patch(PROBE) as probe:
        assert call(auth_client, foreign).status_code == 404
        assert call(auth_client, gone).status_code == 404
        assert (
            auth_client.post(
                f"/agentcc/provider-credentials/{uuid.uuid4()}/test/", {}, format="json"
            ).status_code
            == 404
        )
    probe.assert_not_called()


def test_saved_key_and_base_url_are_what_is_probed(auth_client, organization):
    cred = make(organization)
    with patch(PROBE, return_value=[]) as probe:
        response = call(auth_client, cred)
    assert result(response)["outcome"] == "connected"
    args = probe.call_args.args
    assert args[2] == FIXED_KEY
    assert args[1] == "https://llm.example.com/v1"
    assert FIXED_KEY not in json.dumps(response.json())


def test_a_body_is_refused_and_never_probed(auth_client, organization, caplog):
    # The test takes no input: a supplied key or URL is refused with a 400
    # (the empty-body contract), never sent anywhere and never echoed.
    cred = make(organization)
    caplog.set_level(logging.DEBUG)
    with capture_logs() as events, patch(PROBE, return_value=[]) as probe:
        response = call(
            auth_client,
            cred,
            {"api_key": BODY_KEY, "base_url": "https://evil.example.org"},
        )
    assert response.status_code == 400
    probe.assert_not_called()
    blob = response.content.decode() + caplog.text + json.dumps(events, default=str)
    for key in (FIXED_KEY, BODY_KEY):
        assert key not in blob
        assert key[:16] not in blob


def test_rate_limit_is_per_org(auth_client, organization):
    cred = make(organization)
    with patch(PROBE, return_value=[]):
        codes = [call(auth_client, cred).status_code for _ in range(11)]
    assert codes[:10] == [200] * 10
    assert codes[10] == 429


@pytest.mark.parametrize(
    "failure",
    [
        None,
        http_error(401),
        http_error(500),
        requests.exceptions.Timeout(f"slow {FIXED_KEY}"),
        RuntimeError(f"boom {FIXED_KEY}"),
        requests.exceptions.InvalidHeader(f"Bearer {FIXED_KEY}"),
    ],
)
def test_key_is_in_no_response_or_log(auth_client, organization, caplog, failure):
    cred = make(organization)
    caplog.set_level(logging.DEBUG)
    with capture_logs() as events, patch(PROBE, return_value=[], side_effect=failure):
        response = call(auth_client, cred)
    blob = response.content.decode() + caplog.text + json.dumps(events, default=str)
    for key in (FIXED_KEY, BODY_KEY):
        assert key not in blob
        assert key[:16] not in blob


def test_rate_limit_of_one_org_leaves_another_org_untouched(organization):
    from types import SimpleNamespace

    from agentcc.views.provider_credential import ProviderTestOrgThrottle

    other = Organization.objects.create(name="Elsewhere")
    throttle = ProviderTestOrgThrottle()
    mine = throttle.get_cache_key(SimpleNamespace(organization=organization), None)
    theirs = throttle.get_cache_key(SimpleNamespace(organization=other), None)
    assert mine and theirs and mine != theirs


def test_malformed_saved_key_is_refused_before_any_probe(auth_client, organization):
    cred = make(organization, key=FIXED_KEY + "\n")
    with patch(PROBE) as probe:
        response = call(auth_client, cred)
    assert response.status_code == 400
    assert "malformed" in response.json()["result"]
    assert FIXED_KEY[:16] not in response.content.decode()
    probe.assert_not_called()


def test_provider_redirect_is_refused_not_followed(auth_client, organization):
    from agentcc.views.provider_credential import _ProviderRedirectRefused

    cred = make(organization)
    with patch(PROBE, side_effect=_ProviderRedirectRefused):
        response = call(auth_client, cred)
    assert response.status_code == 400
    assert response.json()["code"] == "PROVIDER_REDIRECT_REFUSED"
    assert FIXED_KEY[:16] not in response.content.decode()


def test_invalid_header_answers_400_without_the_key(auth_client, organization):
    cred = make(organization)
    failure = requests.exceptions.InvalidHeader(f"Bearer {FIXED_KEY}")
    with patch(PROBE, side_effect=failure):
        response = call(auth_client, cred)
    assert response.status_code == 400
    assert FIXED_KEY[:16] not in response.content.decode()
