"""Quick analysis runs the managed model only for organizations whose cloud
plan includes Falcon AI and that have credit left."""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from ee.falcon_ai import views_quick_analysis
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
            choice = {"delta": {"content": SUMMARY}, "finish_reason": None}
            yield {"choices": [choice]}

    monkeypatch.setattr(views_quick_analysis, "FalconLLMClient", StubClient)
    return calls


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
