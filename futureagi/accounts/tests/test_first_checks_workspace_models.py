"""Get Started checks shared by the profile and the checklist."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from accounts.views.user import get_user_checks
from model_hub.models.ai_model import AIModel
from model_hub.models.custom_models import CustomAIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project, ProjectSourceChoices

pytestmark = pytest.mark.django_db


def _checks(client):
    response = client.get("/accounts/first-checks/")
    assert response.status_code == status.HTTP_200_OK
    return response.json()["result"]


def _project(organization, workspace, *, trace_type="observe", **kwargs):
    project = Project.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="Collector project",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
        **kwargs,
    )
    if workspace is None:
        # Saving fills in the current workspace; clear it for an organization row.
        Project.no_workspace_objects.filter(pk=project.pk).update(workspace=None)
    return project


def _model(organization, workspace, config, *, provider="openai"):
    model = CustomAIModel.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider=provider,
        user_model_id="checklist-model",
        key_config=config,
        input_token_cost=0,
        output_token_cost=0,
    )
    if workspace is None:
        CustomAIModel.no_workspace_objects.filter(pk=model.pk).update(workspace=None)
    return model


def test_collector_project_needs_no_creator(auth_client, organization, workspace):
    assert _checks(auth_client)["observe"] is False
    _project(organization, workspace, user=None)
    assert _checks(auth_client)["observe"] is True


@pytest.mark.parametrize(
    "fields",
    [
        {"source": ProjectSourceChoices.DEMO.value},
        {"deleted": True},
        {"trace_type": "experiment"},
    ],
)
def test_only_live_non_demo_observe_projects_count(
    auth_client, user, organization, workspace, fields
):
    _project(organization, workspace, user=user, **fields)
    assert _checks(auth_client)["observe"] is False


@pytest.mark.parametrize(
    ("provider", "config"),
    [
        ("openai", {"key": "synthetic-model-key"}),
        ("bedrock", {"api_key": "synthetic-model-key", "aws_region_name": "us-east-1"}),
        ("custom", {"api_base": "https://8.8.8.8/v1", "key": "synthetic-model-key"}),
    ],
)
def test_custom_model_alone_completes_keys(
    auth_client, organization, workspace, provider, config
):
    assert _checks(auth_client)["keys"] is False
    model = _model(organization, workspace, config, provider=provider)
    assert _checks(auth_client)["keys"] is True
    CustomAIModel.no_workspace_objects.filter(pk=model.pk).update(deleted=True)
    assert _checks(auth_client)["keys"] is False


@pytest.mark.parametrize(
    ("provider", "config"),
    [
        ("openai", None),
        ("openai", {}),
        ("openai", {"key": "   "}),
        ("openai", {"key": "********"}),
        ("openai", {"key": "abcd******wxyz"}),
        ("openai", {"key": "placeholder"}),
        ("openai", {"key": "__encrypted__"}),
        ("openai", {"api_key": "os.environ/EXAMPLE"}),
        ("openai", {"key": "synthetic-model-key", "model": "override"}),
        ("bedrock", {"aws_region_name": "us-east-1"}),
        ("azure", {"api_key": "synthetic-model-key"}),
        ("custom", {"custom_provider": True}),
        (
            "custom",
            {
                "api_base": "https://example.invalid",
                "headers": {"Authorization": "Bearer ********"},
            },
        ),
        ("custom", {"api_base": "https://example.invalid", "headers": {}}),
        ("openai", {"key": '{"api_key": "synthetic-model-key"}'}),
        ("openai", {"key": "synthetic-model-key", "apiBase": "https://example.com/v1"}),
        ("openai", {"key": "sk-••••wxyz"}),
        ("gemini", {"key": "synthetic-model-key", "type": "authorized_user"}),
        (
            "custom",
            {
                "api_base": "http://127.0.0.1:9/v1",
                "headers": {"Authorization": "Bearer synthetic-model-key"},
            },
        ),
    ],
)
def test_custom_model_without_usable_credentials_does_not_count(
    auth_client, organization, workspace, provider, config
):
    _model(organization, workspace, config, provider=provider)
    assert _checks(auth_client)["keys"] is False


def test_custom_endpoint_requires_usable_auth(auth_client, organization, workspace):
    config = {
        "api_base": "https://example.invalid/v1/chat/completions",
        "headers": {"Authorization": "Bearer synthetic-model-key"},
    }
    _model(organization, workspace, config, provider="custom")
    with patch("model_hub.utils.custom_model_credentials.check_outbound_url"):
        assert _checks(auth_client)["keys"] is True


def test_unreadable_stored_key_does_not_count(auth_client, organization, workspace):
    model = _model(organization, workspace, None)
    CustomAIModel.no_workspace_objects.filter(pk=model.pk).update(
        key_config={"key": "enc::invalid"}
    )
    assert _checks(auth_client)["keys"] is False


def test_sibling_rows_only_count_in_their_workspace(auth_client, organization):
    other = Workspace.objects.create(organization=organization, name="Other")
    _project(organization, other)
    _model(organization, other, {"key": "synthetic-model-key"})
    before = _checks(auth_client)
    assert before["observe"] is False
    assert before["keys"] is False

    auth_client.set_workspace(other)
    after = _checks(auth_client)
    assert after["observe"] is True
    assert after["keys"] is True


def test_org_models_are_shared_but_org_projects_belong_to_default(
    auth_client, organization
):
    _project(organization, None)
    _model(organization, None, {"key": "synthetic-model-key"})
    default = _checks(auth_client)
    assert default["observe"] is True
    assert default["keys"] is True

    other = Workspace.objects.create(organization=organization, name="Other")
    auth_client.set_workspace(other)
    scoped = _checks(auth_client)
    assert scoped["observe"] is False
    assert scoped["keys"] is True


def test_other_organization_rows_never_count(auth_client, user, organization):
    other = Organization.objects.create(name="Other organization")
    _project(other, None)
    _model(other, None, {"key": "synthetic-model-key"})
    global_checks = get_user_checks(user, organization=organization)
    for checks in (_checks(auth_client), global_checks):
        assert checks["observe"] is False
        assert checks["keys"] is False


@pytest.mark.parametrize("state", [{"is_active": False}, {"deleted": True}])
def test_inactive_workspaces_cannot_complete_setup(user, organization, state):
    other = Workspace.objects.create(organization=organization, name="Other")
    _model(organization, other, {"key": "synthetic-model-key"})
    _project(organization, other)
    before = get_user_checks(user, organization=organization)
    assert before["keys"] is True
    assert before["observe"] is True
    Workspace.objects.filter(pk=other.pk).update(**state)
    other.refresh_from_db()
    after = get_user_checks(user, organization=organization)
    assert after["keys"] is False
    assert after["observe"] is False
    checks = get_user_checks(user, organization=organization, workspace=other)
    assert not any(checks.values())


def test_workspace_must_belong_to_the_selected_organization(user, organization):
    other = Organization.objects.create(name="Other organization")
    other_workspace = Workspace.objects.create(organization=other, name="Other")
    OrganizationMembership.no_workspace_objects.create(
        user=user, organization=other, role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    _model(organization, None, {"key": "synthetic-model-key"})
    assert user.can_access_workspace(other_workspace)
    checks = get_user_checks(user, organization=organization, workspace=other_workspace)
    assert not any(checks.values())


def test_checks_require_membership_and_workspace_access(user, organization, workspace):
    _project(organization, workspace)
    _model(organization, None, {"key": "synthetic-model-key"})
    membership = OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    )
    membership.update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    allowed = get_user_checks(user, organization=organization, workspace=workspace)
    assert allowed["observe"] is True
    assert allowed["keys"] is True

    other = Workspace.objects.create(organization=organization, name="No seat")
    _project(organization, other)
    for scope in (None, other):
        denied = get_user_checks(user, organization=organization, workspace=scope)
        assert not any(denied.values())

    membership.update(is_active=False)
    denied = get_user_checks(user, organization=organization, workspace=workspace)
    assert not any(denied.values())
