"""Quick analysis runs the managed model only for organizations whose cloud
plan includes Falcon AI and that have credit left."""

import asyncio
import uuid

import httpx
import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from ee.falcon_ai import views_quick_analysis
from ee.licensing import activation_client, managed_ai
from ee.usage.deployment import DeploymentMode
from ee.usage.schemas.events import CheckResult
from tfc.capabilities import service as capability_service
from tfc.capabilities.service import CapabilityDecision
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.licensing.types import DenialReason
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

URL = "/falcon-ai/quick-analysis/"
PROMPT = "Summarize this sample trace"
SUMMARY = "The sample trace has one span."
GATEWAY_HOST = "gateway-internal.example.test"
GATEWAY_URL = f"http://{GATEWAY_HOST}:8080"
COMPLETION_PATH = "/v1/chat/completions"


@pytest.fixture
def falcon_grants(monkeypatch):
    """Cloud deployment where Falcon AI is on only for the listed org ids."""
    granted = set()

    def check(feature_id, *, org_id=None):
        if feature_id != "falcon_ai" or org_id in granted:
            return CapabilityDecision(allowed=True, feature_id=feature_id)
        return CapabilityDecision(
            allowed=False,
            feature_id=feature_id,
            reason_code=DenialReason.PLAN_FEATURE_MISSING.value,
        )

    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    monkeypatch.setattr(capability_service, "_configured", True)
    monkeypatch.setattr(capability_service, "check", check)
    return granted


@pytest.fixture(autouse=True)
def credit(monkeypatch):
    """Credit pre-check result, allowed unless a test replaces it."""
    state = {"result": CheckResult(allowed=True)}
    monkeypatch.setattr(
        views_quick_analysis,
        "check_usage",
        lambda org_id, event_type: state["result"],
    )
    return state


@pytest.fixture
def gateway(monkeypatch):
    """Stub managed gateway that records every completion it is asked for."""
    calls = []

    class StubClient:
        async def stream_completion(self, messages, tools=None):
            calls.append(messages)
            choice = {"delta": {"content": SUMMARY}, "finish_reason": "stop"}
            yield {"choices": [choice]}

    monkeypatch.setattr(views_quick_analysis, "FalconLLMClient", StubClient)
    return calls


@pytest.fixture
def gateway_without_completion_route(monkeypatch):
    """Managed gateway at a sample internal address that answers 404 for the
    completion route. Records every request the transport sends to it."""
    requests = []
    real_client = httpx.AsyncClient

    def handler(request):
        requests.append(request)
        return httpx.Response(404, json={"error": "route not found"})

    def make_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    monkeypatch.setattr(
        managed_ai,
        "_cloud_gateway_credentials",
        lambda: (GATEWAY_URL, "sample-internal-key"),
    )
    monkeypatch.setattr(
        activation_client,
        "get_service_token",
        lambda: activation_client.ServiceToken(
            "sample-token",
            GATEWAY_URL,
            9999999999,
            ["falcon"],
            ["falcon_ai"],
            "enterprise",
        ),
    )
    return requests


def _writer_client(label):
    """A workspace member of a new organization, signed in to its workspace."""
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{label} {suffix}")
    clear_workspace_context()
    set_workspace_context(organization=org)
    try:
        user = User.objects.create_user(
            email=f"{label.lower()}-{suffix}@futureagi.com",
            password="testpassword123",
            name=f"{label} Writer",
            organization=org,
            organization_role=OrganizationRoles.MEMBER,
        )
        workspace = Workspace.no_workspace_objects.create(
            name=f"{label} Workspace",
            organization=org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=org,
            defaults={
                "role": OrganizationRoles.MEMBER,
                "level": Level.MEMBER,
                "is_active": True,
            },
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "organization_membership": membership,
                "role": "Workspace Member",
                "level": Level.WORKSPACE_MEMBER,
                "is_active": True,
            },
        )
    finally:
        clear_workspace_context()
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return org, client


def test_quick_analysis_rejects_unknown_fields_before_inference(
    auth_client, organization, falcon_grants, gateway
):
    falcon_grants.add(str(organization.id))
    response = auth_client.post(
        URL, {"prompt": PROMPT, "contextPage": "/dashboard/observe"}, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["details"]["contextPage"] == ["Unknown field."]
    assert gateway == []

    response = auth_client.post(URL, {"prompt": PROMPT}, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"] == SUMMARY
    assert gateway == [[{"role": "user", "content": PROMPT}]]


def test_quick_analysis_runs_only_while_falcon_is_granted(
    auth_client, organization, falcon_grants, gateway
):
    falcon_grants.add(str(organization.id))

    response = auth_client.post(URL, {"prompt": PROMPT}, format="json")

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"] == SUMMARY
    assert len(gateway) == 1

    falcon_grants.discard(str(organization.id))

    response = auth_client.post(URL, {"prompt": PROMPT}, format="json")

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert len(gateway) == 1


def test_quick_analysis_follows_each_organization_plan(falcon_grants, gateway):
    granted_org, granted_client = _writer_client("Granted")
    _, other_client = _writer_client("Other")
    falcon_grants.add(str(granted_org.id))

    granted = granted_client.post(URL, {"prompt": PROMPT}, format="json")
    other = other_client.post(URL, {"prompt": PROMPT}, format="json")

    assert granted.status_code == status.HTTP_200_OK
    assert granted.data["result"] == SUMMARY
    assert other.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert len(gateway) == 1


def test_quick_analysis_stops_when_credit_is_used_up(
    auth_client, organization, falcon_grants, gateway, credit
):
    falcon_grants.add(str(organization.id))
    credit["result"] = CheckResult(
        allowed=False,
        reason="Usage limit exceeded",
        error_code="FREE_TIER_LIMIT",
    )

    response = auth_client.post(URL, {"prompt": PROMPT}, format="json")

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert gateway == []


def test_quick_analysis_hides_gateway_address_when_route_is_missing(
    auth_client, organization, falcon_grants, gateway_without_completion_route
):
    falcon_grants.add(str(organization.id))

    response = auth_client.post(URL, {"prompt": "Summarize this trace."}, format="json")

    assert len(gateway_without_completion_route) == 1
    sent = gateway_without_completion_route[0]
    assert sent.url.host == GATEWAY_HOST
    assert sent.url.path == COMPLETION_PATH
    assert response.status_code == status.HTTP_502_BAD_GATEWAY
    assert response.data["result"] == views_quick_analysis.ANALYSIS_FAILED_MESSAGE
    body = response.content.decode()
    assert GATEWAY_HOST not in body
    assert GATEWAY_URL not in body
    assert COMPLETION_PATH not in body


@pytest.mark.parametrize("cloud", [True, False], ids=["cloud", "licensed"])
def test_missing_gateway_route_error_omits_gateway_address(
    monkeypatch, gateway_without_completion_route, cloud
):
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: cloud))
    payload = {"model": "falcon_ai", "messages": [], "stream": True}

    async def run():
        async for _ in managed_ai.stream_chat_completion(payload):
            pass

    with pytest.raises(httpx.HTTPStatusError) as exc:
        asyncio.run(run())

    assert len(gateway_without_completion_route) == 1
    assert gateway_without_completion_route[0].url.host == GATEWAY_HOST
    assert exc.value.response.status_code == 404
    assert GATEWAY_HOST not in str(exc.value)
    assert COMPLETION_PATH not in str(exc.value)
