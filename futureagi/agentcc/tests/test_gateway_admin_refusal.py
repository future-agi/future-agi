"""A Member's gateway config write is a refusal: GATEWAY_ADMIN_ONLY.

The 403 keeps its status and every legacy field (status, type, code, detail,
message, result, details) and adds ``error: {type: "refusal", kind: "auth",
code: "GATEWAY_ADMIN_ONLY", cause, next}``. A missing or other-organization
object gets the same answer as an existing one, and the refused write is still
logged as an auth failure.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory
from rest_framework import status
from rest_framework.exceptions import PermissionDenied

from accounts.authentication import custom_exception_handler
from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.permissions import (
    GATEWAY_ADMIN_MESSAGE,
    IsOrgGatewayAdmin,
    require_gateway_admin,
)
from conftest import WorkspaceAwareAPIClient
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware import auth_monitoring
from tfc.utils.refusals import is_refusal_body

GATEWAY = "/agentcc/gateways/default"
CREDENTIALS = "/agentcc/provider-credentials/"
ROUTING_POLICIES = "/agentcc/routing-policies/"
ENVELOPE_KEYS = {"type", "kind", "code", "cause", "next"}

LEVEL_ROLES = {
    Level.OWNER: OrganizationRoles.OWNER,
    Level.ADMIN: OrganizationRoles.ADMIN,
    Level.MEMBER: OrganizationRoles.MEMBER,
    Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
}


def _legacy_body():
    """The body a Member's refused gateway write returned before the envelope:
    DRF's PermissionDenied with the gateway admin message, through the global
    handler."""
    response = custom_exception_handler(PermissionDenied(GATEWAY_ADMIN_MESSAGE), {})
    return dict(response.data)


def _assert_gateway_admin_refusal(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN
    body = response.json()
    assert is_refusal_body(body)
    error = body["error"]
    assert set(error) == ENVELOPE_KEYS
    assert error["type"] == "refusal"
    assert error["kind"] == "auth"
    assert error["code"] == "GATEWAY_ADMIN_ONLY"
    assert error["cause"].strip()
    assert error["next"].strip()
    legacy = _legacy_body()
    assert legacy["error"] == GATEWAY_ADMIN_MESSAGE
    assert {k: v for k, v in body.items() if k != "error"} == {
        k: v for k, v in legacy.items() if k != "error"
    }
    return body


def _member(level):
    return SimpleNamespace(
        is_authenticated=True,
        is_staff=False,
        get_membership_level=lambda organization: level,
    )


# -- No database: the permission class and the helper -------------------------


def test_permission_class_raises_the_refusal_for_a_member():
    request = SimpleNamespace(user=_member(Level.MEMBER), organization=object())

    with pytest.raises(PermissionDenied) as denied:
        IsOrgGatewayAdmin().has_permission(request, view=None)

    exc = denied.value
    assert exc.status_code == status.HTTP_403_FORBIDDEN
    # Callers that read the PermissionDenied detail see the old message.
    assert str(exc.detail) == GATEWAY_ADMIN_MESSAGE
    assert exc.refusal["code"] == "GATEWAY_ADMIN_ONLY"
    assert exc.refusal["kind"] == "auth"


def test_permission_class_lets_an_admin_through_and_leaves_anonymous_to_auth():
    admin = SimpleNamespace(user=_member(Level.ADMIN), organization=object())
    anonymous = SimpleNamespace(
        user=SimpleNamespace(is_authenticated=False, is_staff=False),
        organization=object(),
    )

    assert IsOrgGatewayAdmin().has_permission(admin, view=None) is True
    # No refusal for a request with no user: DRF answers it as unauthenticated.
    assert IsOrgGatewayAdmin().has_permission(anonymous, view=None) is False


def test_require_gateway_admin_raises_the_same_refusal():
    request = SimpleNamespace(user=_member(Level.VIEWER), organization=object())

    with pytest.raises(PermissionDenied) as denied:
        require_gateway_admin(request)

    response = custom_exception_handler(denied.value, {})
    assert response.status_code == status.HTTP_403_FORBIDDEN
    body = dict(response.data)
    assert body["error"]["code"] == "GATEWAY_ADMIN_ONLY"
    legacy = _legacy_body()
    assert {k: v for k, v in body.items() if k != "error"} == {
        k: v for k, v in legacy.items() if k != "error"
    }


def test_refusal_text_names_no_object_or_internal_id():
    request = SimpleNamespace(user=_member(Level.MEMBER), organization=object())

    with pytest.raises(PermissionDenied) as denied:
        IsOrgGatewayAdmin().has_permission(request, view=None)

    error = denied.value.refusal
    for text in (error["cause"], error["next"]):
        assert "<" not in text and "](" not in text
        assert not any(ch.isdigit() for ch in text)


# -- Through the API -----------------------------------------------------------


def _user_with_level(organization, level):
    user = User.objects.create_user(
        email=f"gw-refusal-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Gateway Refusal User",
        organization=organization,
        organization_role=LEVEL_ROLES[level],
    )
    workspace = Workspace.no_workspace_objects.get(
        organization=organization, is_default=True
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=LEVEL_ROLES[level],
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    return user


@pytest.fixture
def member_client(organization, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=_user_with_level(organization, Level.MEMBER))
    client.set_workspace(workspace)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def gateway():
    client = MagicMock()
    with (
        patch("agentcc.services.config_push.get_gateway_client", return_value=client),
        patch("agentcc.views.gateway.get_gateway_client", return_value=client),
    ):
        yield client


def _credential(organization):
    return AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        provider_name="openai",
        display_name="OpenAI",
        encrypted_credentials=CredentialManager.encrypt(
            {"api_key": "stored-provider-key-test-value"}
        ),
        api_format="openai",
    )


@pytest.mark.integration
@pytest.mark.api
class TestMemberGatewayWriteIsARefusal:
    def test_update_config_answers_403_with_the_envelope(self, member_client, gateway):
        response = member_client.post(
            f"{GATEWAY}/update-config/", {"cache": {"enabled": True}}, format="json"
        )

        _assert_gateway_admin_refusal(response)
        gateway.set_org_config.assert_not_called()

    def test_viewset_write_answers_403_with_the_envelope(self, member_client, gateway):
        response = member_client.post(
            ROUTING_POLICIES,
            {"name": "secondary", "config": {"strategy": "round_robin"}},
            format="json",
        )

        _assert_gateway_admin_refusal(response)

    def test_missing_and_other_org_objects_get_the_same_refusal(
        self, member_client, organization, user, gateway
    ):
        existing = _credential(organization)
        other_org = Organization.objects.create(name="Other gateway org")
        foreign = _credential(other_org)
        policy = AgentccRoutingPolicy.no_workspace_objects.create(
            organization=organization,
            name="primary",
            version=1,
            is_active=True,
            config={"strategy": "round_robin"},
            created_by=user,
        )

        bodies = {}
        for name, pk in (
            ("existing", existing.pk),
            ("missing", uuid.uuid4()),
            ("other-org", foreign.pk),
        ):
            response = member_client.patch(
                f"{CREDENTIALS}{pk}/", {"display_name": "Renamed"}, format="json"
            )
            bodies[name] = _assert_gateway_admin_refusal(response)
        for name, pk in (("policy", policy.pk), ("missing-policy", uuid.uuid4())):
            response = member_client.delete(f"{ROUTING_POLICIES}{pk}/")
            bodies[name] = _assert_gateway_admin_refusal(response)

        first = bodies["existing"]
        assert all(body == first for body in bodies.values()), bodies
        existing.refresh_from_db()
        assert existing.display_name == "OpenAI"

    def test_refused_write_is_still_logged_as_an_auth_failure(
        self, member_client, gateway
    ):
        # The deployed stack logs every 401/403 response as an auth failure
        # (tfc/middleware/auth_monitoring.py); the test settings run a reduced
        # middleware list, so the refused response is passed through it here.
        response = member_client.post(
            f"{GATEWAY}/update-config/",
            {"cache": {"enabled": True}},
            format="json",
        )
        _assert_gateway_admin_refusal(response)
        request = RequestFactory().post(f"{GATEWAY}/update-config/")
        request.user = SimpleNamespace(is_authenticated=True, username="member")

        with patch.object(auth_monitoring.logger, "warning") as auth_log:
            passed = auth_monitoring.AuthMonitoringMiddleware(lambda _: response)(
                request
            )

        assert passed is response
        messages = [str(call.args[0]) for call in auth_log.call_args_list]
        assert len(messages) == 1, messages
        assert messages[0].startswith("Auth failure: /agentcc/gateways/")
