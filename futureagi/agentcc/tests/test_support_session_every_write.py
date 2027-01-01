"""No agentcc route changes anything for a session support started.

The first test walks the URL map, so a new route has to refuse support sessions
or be named here with the reason it need not.
"""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.urls import get_resolver
from rest_framework import status

from accounts.authentication import APIKeyAuthentication
from accounts.permissions import RefusesSupportSession, RequiresIndependentAuth
from accounts.services.sos_service import start_sos_session
from agentcc.models.account_pool import AgentccAccountPoolPolicy
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.session import AgentccSession
from tfc.tests.sign_in import SignedInClient, sign_in

WRITES = ("post", "put", "patch", "delete")

ORG_KEY_ONLY = "takes an organization API key only"
ALLOWED = {
    ("AgentccAPIKeyViewSet", "sync"): "reads the keys back from the gateway",
    ("AgentccGatewayViewSet", "health_check"): "asks whether the gateway is up",
    ("MCPRunStopView", "post"): "stops a run that spends the organization's money",
    ("ConsentDetailView", "delete"): "ends a connected app's access",
    ("ConsoleRunAuthorizationsView", "post"): "takes a fresh own sign-in only",
    ("HostedConnectLinkView", "post"): ORG_KEY_ONLY,
    ("HostedConnectConfirmView", "post"): ORG_KEY_ONLY,
    ("HostedConnectSettingsView", "put"): ORG_KEY_ONLY,
    ("EndUserConnectionView", "delete"): ORG_KEY_ONLY,
    ("EndUserAccountsView", "delete"): ORG_KEY_ONLY,
}


def _callbacks(patterns):
    for pattern in patterns:
        if hasattr(pattern, "url_patterns"):
            yield from _callbacks(pattern.url_patterns)
        else:
            yield pattern.callback


def _agentcc_writes():
    """Every (view class, its arguments, method, action) of an agentcc write."""
    for callback in _callbacks(get_resolver().url_patterns):
        view = getattr(callback, "cls", None)
        if view is None or not view.__module__.startswith("agentcc."):
            continue
        actions = getattr(callback, "actions", None)
        for method in WRITES:
            name = actions.get(method) if actions else method
            if name and hasattr(view, name) and method in view.http_method_names:
                yield view, getattr(callback, "initkwargs", {}), method, name


def _refuses_support(view, initkwargs, method, name):
    instance = view(**initkwargs)
    instance.action = name
    instance.request = SimpleNamespace(
        method=method.upper(), organization=object(), query_params={}, data={}
    )
    if not any(
        isinstance(authenticator, APIKeyAuthentication)
        for authenticator in instance.get_authenticators()
    ):
        return True  # No bearer of a person signs in here.
    return any(
        isinstance(permission, (RefusesSupportSession, RequiresIndependentAuth))
        for permission in instance.get_permissions()
    )


def test_every_write_refuses_support_sessions_or_is_allowed_by_name():
    writes = list(_agentcc_writes())
    assert len(writes) > 100

    open_to_support = {
        (view.__name__, name)
        for view, initkwargs, method, name in writes
        if not _refuses_support(view, initkwargs, method, name)
    }

    # Equal, so that a name left here after its route is gone or refuses support
    # sessions does not let a later one through.
    assert open_to_support == set(ALLOWED)


GATEWAY = "/agentcc/gateways/default/"
POOLS = "/agentcc/account-pools"
UNKNOWN = str(uuid4())
REFUSED = {
    "connect-account": (
        "post",
        f"{POOLS}/",
        {
            "provider": "openai",
            "auth_type": "oauth",
            "credentials": {"access_token": "at"},
        },
    ),
    "update-account": ("patch", f"{POOLS}/acct-1/", {"paused": True}),
    "disconnect-account": ("delete", f"{POOLS}/acct-1/", None),
    "refresh-account-usage": ("post", f"{POOLS}/acct-1/usage/refresh/", {}),
    "refresh-account": ("post", f"{POOLS}/acct-1/refresh/", {}),
    "spend-account-limit-reset": (
        "post",
        f"{POOLS}/acct-1/limit-reset/consume/",
        {"redeem_request_id": UNKNOWN},
    ),
    "refresh-account-sign-in": ("post", f"{POOLS}/acct-1/oauth/refresh/", {}),
    "account-policy": ("put", f"{POOLS}/policy/", {"strategy": "round_robin"}),
    "account-sign-in-start": ("post", f"{POOLS}/oauth/start/", {"provider": "openai"}),
    "account-sign-in-exchange": (
        "post",
        f"{POOLS}/oauth/exchange/",
        {"state": "s", "code": "c"},
    ),
    "account-oauth-app": (
        "put",
        f"{POOLS}/oauth/client-config/",
        {"provider": "anthropic", "client_id": "cid"},
    ),
    "account-models-refresh": ("post", f"{POOLS}/models/refresh/", {}),
    "account-test": ("post", f"{POOLS}/test/", {"model": "gpt-5.4"}),
    "gateway-reload": ("post", f"{GATEWAY}reload/", {}),
    "gateway-toggle-guardrail": (
        "post",
        f"{GATEWAY}toggle-guardrail/",
        {"name": "pii-detection", "enabled": False},
    ),
    "gateway-set-budget": (
        "post",
        f"{GATEWAY}set-budget/",
        {"level": "org", "config": {"limit": 1, "period": "monthly"}},
    ),
    "gateway-remove-budget": ("post", f"{GATEWAY}remove-budget/", {"level": "org"}),
    "gateway-mcp-guardrails": ("post", f"{GATEWAY}update-mcp-guardrails/", {}),
    "gateway-submit-batch": ("post", f"{GATEWAY}submit-batch/", {"requests": []}),
    "gateway-cancel-batch": ("post", f"{GATEWAY}cancel-batch/", {"batch_id": "b-1"}),
    "credit-checkout": (
        "post",
        "/agentcc/managed-credits/checkout/",
        {"amount_usd": "10"},
    ),
    "credit-settings": ("put", "/agentcc/managed-credits/settings/", {}),
    "credit-auto-reload": ("post", "/agentcc/managed-credits/auto-reload/trigger/", {}),
    "managed-tool-settings": (
        "put",
        "/agentcc/managed-tools/settings/",
        {"enabled": True},
    ),
    "mcp-server": ("post", "/agentcc/mcp-registry/", {"name": "docs"}),
    "mcp-probe": ("post", "/agentcc/mcp/probe/", {"url": "https://mcp.example.com"}),
    "session": ("post", "/agentcc/sessions/", {"session_id": "s-1", "name": "n"}),
}


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.mark.django_db
@pytest.mark.api
@pytest.mark.parametrize(("method", "path", "body"), REFUSED.values(), ids=REFUSED)
def test_a_support_session_is_refused_and_nothing_is_saved(
    user, workspace, method, path, body
):
    with (
        patch(
            "agentcc.services.gateway_client.GatewayClient._request",
            side_effect=AssertionError("the gateway was called"),
        ),
        patch(
            "agentcc.services.gateway_client.GatewayClient.account_pools_request",
            side_effect=AssertionError("the gateway was called"),
        ),
    ):
        response = getattr(_support_client(user, workspace), method)(
            path, body, format="json"
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    for model in (AgentccAccountPoolPolicy, AgentccOrgConfig, AgentccSession):
        assert not model._base_manager.filter(organization=user.organization).exists()


@pytest.mark.django_db
@pytest.mark.api
def test_a_support_session_cannot_finish_an_account_sign_in(user, workspace):
    with patch(
        "agentcc.views.account_pools._forward_gateway",
        side_effect=AssertionError("the gateway was called"),
    ):
        response = _support_client(user, workspace).get(
            f"{POOLS}/oauth/callback/", {"state": "s", "code": "c"}
        )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


@pytest.mark.django_db
@pytest.mark.api
def test_support_reads_stay_open_and_the_person_still_writes(user, workspace):
    with patch(
        "agentcc.views.account_pools._forward_gateway", return_value=(200, {})
    ) as forwarded:
        support = _support_client(user, workspace)
        assert support.get(f"{POOLS}/policy/").status_code == status.HTTP_200_OK
        assert support.get("/agentcc/sessions/").status_code == 200

        forwarded.reset_mock()
        saved = sign_in(user, workspace=workspace).put(
            f"{POOLS}/policy/", {"strategy": "round_robin"}, format="json"
        )

    assert saved.status_code == status.HTTP_200_OK, saved.content
    forwarded.assert_called_once()
    assert (
        AgentccAccountPoolPolicy.objects.get(
            organization=user.organization
        ).policy_config["strategy"]
        == "round_robin"
    )
