# ruff: noqa: F811
"""POST /agentcc/provider-credentials/<id>/test/ connection test & security guards."""

import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from django.core.cache import cache
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from accounts.services.sos_service import start_sos_session
from agentcc.models.provider_credential import AgentccProviderCredential
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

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


def _make_cred(
    organization, name="openai", api_format="openai", key=FIXED_KEY, **extra
):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name=name,
        api_format=api_format,
        base_url=extra.pop("base_url", "https://llm.example.com/v1"),
        encrypted_credentials=CredentialManager.encrypt({"api_key": key}),
        **extra,
    )


def _client_with_role(organization, workspace, org_level, org_role, ws_level, ws_role):
    suffix = uuid.uuid4().hex[:8]
    u = User.objects.create_user(
        email=f"provtest-{suffix}@futureagi.com",
        password="testpassword123",
        name=f"Provider {suffix}",
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=u,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=u,
        workspace=workspace,
        defaults={
            "role": ws_role,
            "level": ws_level,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return sign_in(u, workspace=workspace), u


def _call(client, cred, body=None):
    return client.post(
        f"/agentcc/provider-credentials/{cred.pk}/test/", body or {}, format="json"
    )


def _result(response):
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _http_error(status_code, payload=None):
    response = requests.Response()
    response.status_code = status_code
    if payload is not None:
        response._content = json.dumps(payload).encode()
        response.encoding = "utf-8"
    return requests.HTTPError(
        f"{status_code} for url with {FIXED_KEY}", response=response
    )


def test_connected_when_provider_answers(auth_client, organization):
    cred = _make_cred(organization)
    with patch(PROBE, return_value=[MODEL_ID]) as probe:
        response = _call(auth_client, cred)
    out = _result(response)
    assert out == {"outcome": "connected", "message": "Connected.", "code": None}
    assert MODEL_ID not in json.dumps(response.json())
    assert FIXED_KEY not in json.dumps(response.json())
    args = probe.call_args.args
    assert args[1] == "https://llm.example.com/v1"
    assert args[2] == FIXED_KEY
    assert probe.call_args.kwargs == {"refuse_redirects": True}


def test_provider_401_and_google_api_key_invalid_are_refused(auth_client, organization):
    cred = _make_cred(organization)
    with patch(PROBE, side_effect=_http_error(401)):
        out = _result(_call(auth_client, cred))
    assert out["outcome"] == "refused"
    assert out["code"] == "provider_authentication_failed"

    google_err = _http_error(
        400, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}
    )
    gcred = _make_cred(organization, name="google", api_format="gemini")
    with patch(PROBE, side_effect=google_err):
        gout = _result(_call(auth_client, gcred))
    assert gout["outcome"] == "refused"
    assert gout["code"] == "provider_authentication_failed"


def test_timeout(auth_client, organization):
    cred = _make_cred(organization)
    with patch(PROBE, side_effect=requests.exceptions.Timeout("slow")):
        out = _result(_call(auth_client, cred))
    assert out == {
        "outcome": "timeout",
        "message": "The provider did not answer in time.",
        "code": "provider_timeout",
    }


def test_generic_error_never_leaks_key(auth_client, organization):
    cred = _make_cred(organization)
    with patch(PROBE, side_effect=RuntimeError(f"boom {FIXED_KEY}")):
        response = _call(auth_client, cred)
    out = _result(response)
    assert out["outcome"] == "error"
    assert out["code"]
    assert out["message"]
    assert FIXED_KEY not in json.dumps(response.json())


@pytest.mark.parametrize("api_format", ["systemone", "typesafe"])
def test_decision_provider_is_not_tested(auth_client, organization, api_format):
    cred = _make_cred(organization, name="decider", api_format=api_format)
    with patch(PROBE) as probe:
        out = _result(_call(auth_client, cred))
    probe.assert_not_called()
    assert out == {
        "outcome": "not_tested",
        "message": "This provider type is not tested from here.",
        "code": "provider_test_unsupported",
    }


def test_member_viewer_and_support_session_are_forbidden(organization, workspace, user):
    cred = _make_cred(organization)
    member_client, _ = _client_with_role(
        organization,
        workspace,
        Level.MEMBER,
        OrganizationRoles.MEMBER,
        Level.WORKSPACE_MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
    )
    viewer_client, _ = _client_with_role(
        organization,
        workspace,
        Level.VIEWER,
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.WORKSPACE_VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
    )
    access = start_sos_session(user, source="test")["access"]
    support = SignedInClient()
    support.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    with patch(PROBE) as probe:
        assert _call(member_client, cred).status_code == 403
        assert _call(viewer_client, cred).status_code == 403
        assert _call(support, cred).status_code == 403
    probe.assert_not_called()


def test_other_org_and_deleted_credential_are_404(auth_client, organization):
    other = Organization.objects.create(name="Elsewhere")
    foreign = _make_cred(other)
    gone = _make_cred(organization, name="groq", deleted=True)
    with patch(PROBE) as probe:
        assert _call(auth_client, foreign).status_code == 404
        assert _call(auth_client, gone).status_code == 404
        assert (
            auth_client.post(
                f"/agentcc/provider-credentials/{uuid.uuid4()}/test/", {}, format="json"
            ).status_code
            == 404
        )
    probe.assert_not_called()


def test_body_is_refused_and_never_probed(auth_client, organization, caplog):
    cred = _make_cred(organization)
    caplog.set_level(logging.DEBUG)
    with capture_logs() as events, patch(PROBE, return_value=[]) as probe:
        response = _call(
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
    from agentcc.views.provider_credential import ProviderTestOrgThrottle

    cred = _make_cred(organization)
    with patch(PROBE, return_value=[]):
        codes = [_call(auth_client, cred).status_code for _ in range(11)]
    assert codes[:10] == [200] * 10
    assert codes[10] == 429

    other = Organization.objects.create(name="Elsewhere")
    throttle = ProviderTestOrgThrottle()
    mine = throttle.get_cache_key(SimpleNamespace(organization=organization), None)
    theirs = throttle.get_cache_key(SimpleNamespace(organization=other), None)
    assert mine and theirs and mine != theirs


@pytest.mark.parametrize(
    "failure",
    [
        None,
        _http_error(401),
        _http_error(500),
        requests.exceptions.Timeout(f"slow {FIXED_KEY}"),
        RuntimeError(f"boom {FIXED_KEY}"),
        requests.exceptions.InvalidHeader(f"Bearer {FIXED_KEY}"),
    ],
)
def test_key_is_in_no_response_or_log(auth_client, organization, caplog, failure):
    cred = _make_cred(organization)
    caplog.set_level(logging.DEBUG)
    with capture_logs() as events, patch(PROBE, return_value=[], side_effect=failure):
        response = _call(auth_client, cred)
    blob = response.content.decode() + caplog.text + json.dumps(events, default=str)
    for key in (FIXED_KEY, BODY_KEY):
        assert key not in blob
        assert key[:16] not in blob


def test_malformed_saved_key_is_refused_before_any_probe(auth_client, organization):
    cred = _make_cred(organization, key=FIXED_KEY + "\n")
    with patch(PROBE) as probe:
        response = _call(auth_client, cred)
    assert response.status_code == 400
    assert "malformed" in response.json()["result"]
    assert FIXED_KEY[:16] not in response.content.decode()
    probe.assert_not_called()


def test_provider_redirect_is_refused_with_allow_redirects_false(
    auth_client, organization
):
    cred = _make_cred(organization, base_url="https://redirect.example.com/v1")
    redirect_resp = Mock()
    redirect_resp.status_code = 302
    safe_session = Mock()
    safe_session.get.return_value = redirect_resp

    with (
        patch("agentcc.views.provider_credential.ensure_public_http_url"),
        patch(
            "agentcc.views.provider_credential.build_ssrf_safe_session",
            return_value=safe_session,
        ),
    ):
        response = _call(auth_client, cred)

    assert response.status_code == 400
    assert response.json()["code"] == "PROVIDER_REDIRECT_REFUSED"
    assert FIXED_KEY[:16] not in response.content.decode()
    assert safe_session.get.call_args.kwargs.get("allow_redirects") is False


def test_invalid_header_answers_400_without_the_key(auth_client, organization):
    cred = _make_cred(organization)
    failure = requests.exceptions.InvalidHeader(f"Bearer {FIXED_KEY}")
    with patch(PROBE, side_effect=failure):
        response = _call(auth_client, cred)
    assert response.status_code == 400
    assert FIXED_KEY[:16] not in response.content.decode()


ANSWER = "agentcc.views.provider_credential.http_requests.get"
PERPLEXITY_CHECK = "https://api.perplexity.ai/orchestrator/v1/models"


def _answer(status_code, payload=None):
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(payload or {}).encode()
    return response


@pytest.mark.parametrize("base_url", ["https://api.perplexity.ai", ""])
@pytest.mark.parametrize(
    "answer, outcome",
    [
        (_answer(200), "connected"),
        (_answer(401), "refused"),
        (_answer(403), "refused"),
        (requests.exceptions.ReadTimeout("slow"), "timeout"),
    ],
    ids=["200", "401", "403", "timeout"],
)
def test_the_perplexity_check_is_the_verdict(
    auth_client, organization, base_url, answer, outcome
):
    cred = _make_cred(organization, name="perplexity", base_url=base_url)
    with patch(ANSWER, side_effect=[answer]) as asked, patch(PROBE) as listing:
        out = _result(_call(auth_client, cred))
    assert out["outcome"] == outcome
    assert asked.call_args.args == (PERPLEXITY_CHECK,)
    listing.assert_not_called()


@pytest.mark.parametrize(
    "answer",
    [
        _answer(500),
        _answer(503),
        _answer(429),
        requests.exceptions.ConnectionError("unreachable"),
    ],
    ids=["500", "503", "429", "unreachable"],
)
def test_a_failed_perplexity_check_is_not_connected(auth_client, organization, answer):
    cred = _make_cred(
        organization, name="perplexity", base_url="https://api.perplexity.ai"
    )
    with patch(ANSWER, side_effect=[answer]):
        response = _call(auth_client, cred)
    out = _result(response)
    assert out["outcome"] not in ("connected", "refused")
    assert out["code"]
    assert FIXED_KEY not in json.dumps(response.json())


def test_a_vercel_key_is_checked_before_its_public_model_list(
    auth_client, organization
):
    cred = _make_cred(
        organization, name="vercel", base_url="https://ai-gateway.vercel.sh"
    )
    checked = (
        "agentcc.views.provider_credential.AgentccProviderCredentialViewSet._probe_key"
    )
    with patch(checked, side_effect=_http_error(401)) as check, patch(PROBE) as listing:
        out = _result(_call(auth_client, cred))
    assert out["outcome"] == "refused"
    assert check.call_args.args[0] == "https://ai-gateway.vercel.sh/v1/credits"
    listing.assert_not_called()

    with (
        patch(checked, side_effect=_http_error(503)),
        patch(PROBE, return_value=[MODEL_ID]),
    ):
        assert _result(_call(auth_client, cred))["outcome"] == "connected"


def test_a_refused_xai_key_and_a_deeply_nested_answer(auth_client, organization):
    cred = _make_cred(organization, name="xai", base_url="https://api.x.ai")
    named = _http_error(400, {"error": {"message": "Incorrect API key provided: x"}})
    with patch(PROBE, side_effect=named):
        assert _result(_call(auth_client, cred))["outcome"] == "refused"
    nested = _http_error(400)
    nested.response._content = b"[" * 200_000
    with patch(PROBE, side_effect=nested):
        assert _result(_call(auth_client, cred))["outcome"] not in (
            "refused",
            "connected",
        )
