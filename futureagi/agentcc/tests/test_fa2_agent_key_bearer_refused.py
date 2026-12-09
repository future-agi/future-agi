"""FA-2: a models-only gateway key (scopes = "models"), as a Bearer or X-Api-Key,
bound as an EE agent key or not, gets 401/403 and no data on the agentcc key,
catalogue and billing routes. (/usage/ is mounted from ee/ only.)
"""

import hashlib
import secrets
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from agentcc.models import AgentccAPIKey
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

ROUTES = [
    ("get", "/agentcc/api-keys/"),
    ("post", "/agentcc/api-keys/"),
    ("get", "/agentcc/connectors/catalog/"),
    ("get", "/agentcc/managed-credits/"),
    ("get", "/agentcc/spend-summary/"),
]
# Unauthenticated (401/403 by the route's authenticator) or the EE scope refusal.
REFUSED = {"authentication_failed", "not_authenticated", "key_scope_denied"}


def _models_only_key(user, organization, workspace, *, bound):
    raw = "sk-agentcc-" + secrets.token_hex(24)  # synthetic, never a real key
    key = AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        user=user,
        gateway_key_id=f"gk-fa2-{secrets.token_hex(4)}",
        key_prefix=raw[:16],
        key_hash=hashlib.sha256(raw.encode()).hexdigest(),
        name="fa2 per-deployment grant",
        status=AgentccAPIKey.ACTIVE,
        metadata={"scopes": "models"},
    )
    if bound:
        AgentccEEAgentKey.objects.create(
            organization=organization, workspace=workspace, api_key=key
        )
    return raw


@pytest.mark.parametrize("bound", [False, True], ids=["grant", "ee_bound"])
@pytest.mark.parametrize("header", ["bearer", "x_api_key"])
@pytest.mark.parametrize("method,route", ROUTES, ids=[f"{m}:{r}" for m, r in ROUTES])
def test_models_only_gateway_key_is_refused(
    user, organization, workspace, bound, header, method, route
):
    raw = _models_only_key(user, organization, workspace, bound=bound)
    credential = (
        {"HTTP_AUTHORIZATION": f"Bearer {raw}"}
        if header == "bearer"
        else {"HTTP_X_API_KEY": raw}
    )
    client = APIClient()
    client.credentials(
        **credential,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    # With EE provisioning on, a live agent key is the EE agent-key middleware's to
    # refuse (403 key_scope_denied + audit). With it off, the middleware answers
    # 401 itself, which a route's authenticator would also say (FA2-MUT-1).
    with (
        mock.patch(
            "agentcc.middleware_ee_agent_key.provisioning_enabled",
            return_value=bound,
        ),
        mock.patch(
            "agentcc.services.ee_agent_key_policy.audit_refusal"
        ) as audit_refusal,
    ):
        response = getattr(client, method)(route, {"name": "fa2-probe"}, format="json")

    assert response.status_code in (401, 403), (route, response.content[:300])
    body = response.json()  # the error envelope only: no caller, no data
    assert body.get("code") in REFUSED and body.get("status") is not True, body
    assert not isinstance(body.get("result"), (dict, list)) and "results" not in body
    assert AgentccAPIKey.no_workspace_objects.filter(name="fa2-probe").count() == 0
    if bound:
        assert response.status_code == 403, body
        assert body.get("code") == "key_scope_denied", body
        assert audit_refusal.call_count == 1
        assert audit_refusal.call_args.args[1] == "key_scope_denied"
        assert audit_refusal.call_args.kwargs.get("surface") == "django"


def test_live_agent_key_is_refused_by_the_middleware_when_provisioning_is_off(
    user, organization, workspace
):
    """With EE provisioning off, the middleware itself answers a live agent key
    401 authentication_failed (WWW-Authenticate: ApiKey) before any route's
    authenticator runs (FA2-MUT-1)."""
    raw = _models_only_key(user, organization, workspace, bound=True)
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {raw}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    with (
        mock.patch(
            "agentcc.middleware_ee_agent_key.provisioning_enabled",
            return_value=False,
        ),
        mock.patch(
            "accounts.authentication.APIKeyAuthentication.authenticate",
            return_value=None,
        ) as route_authenticate,
    ):
        response = client.get("/agentcc/api-keys/")

    assert response.status_code == 401, response.content[:300]
    assert response.json().get("code") == "authentication_failed"
    assert response["WWW-Authenticate"] == "ApiKey"
    route_authenticate.assert_not_called()


def test_control_a_console_session_bearer_reads_the_same_routes(user, workspace):
    """The refusals above are the key's: a signed-in owner reads these routes."""
    access = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    token = generate_encrypted_message({"user_id": str(user.id), "id": str(access.id)})
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )
    for route in ("/agentcc/api-keys/", "/agentcc/spend-summary/"):
        response = client.get(route)
        assert response.status_code == 200, (route, response.content[:300])
