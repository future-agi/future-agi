"""A provider saved on the AI Gateway page serves the whole organization.

The gateway config has no workspace level, so a row the page creates or edits
must stay organization-wide: a workspace tag would hide it from the evals and
prompts of every other workspace.
"""

from unittest.mock import patch

import pytest

from accounts.models.workspace import Workspace
from agentcc.models.provider_credential import AgentccProviderCredential
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from integrations.services.credentials import CredentialManager
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db

UPDATE_PROVIDER = "/agentcc/gateways/default/update-provider/"
KEY = "org-wide-gateway-key"


@pytest.fixture(autouse=True)
def _page_request(workspace):
    """The save signals see the page's workspace, as they do in production; the
    test client only sets it on the request."""
    with (
        patch("tfc.utils.signals.get_current_workspace", return_value=workspace),
        patch(
            "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
            return_value=True,
        ),
    ):
        yield
    clear_workspace_context()


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _saved(organization):
    return AgentccProviderCredential.no_workspace_objects.get(
        organization=organization, provider_name="openai", deleted=False
    )


def _row(organization, workspace=None):
    row = AgentccProviderCredential.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        provider_name="openai",
        display_name="Before",
        encrypted_credentials=CredentialManager.encrypt({"api_key": KEY}),
    )
    row.refresh_from_db()
    return row


def test_a_key_added_on_the_page_is_found_from_every_workspace(
    auth_client, organization, workspace, other_workspace
):
    response = auth_client.post(
        UPDATE_PROVIDER,
        {"name": "openai", "config": {"api_key": KEY, "models": ["gpt-4o-mini"]}},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert _saved(organization).workspace_id is None
    for scope in (workspace, other_workspace):
        set_workspace_context(workspace=scope, organization=organization)
        assert (
            LiteLLMModelManager("").get_provider_api_key(
                organization.id, "openai", scope.id
            )
            == KEY
        )


def test_editing_an_org_wide_key_does_not_move_it_into_the_workspace(
    auth_client, organization
):
    _row(organization)

    response = auth_client.post(
        UPDATE_PROVIDER,
        {"name": "openai", "config": {"display_name": "After"}},
        format="json",
    )

    assert response.status_code == 200, response.data
    saved = _saved(organization)
    assert saved.display_name == "After"
    assert saved.workspace_id is None


def test_a_row_saved_for_one_workspace_keeps_it(auth_client, organization, workspace):
    _row(organization, workspace=workspace)

    response = auth_client.post(
        UPDATE_PROVIDER,
        {"name": "openai", "config": {"display_name": "After"}},
        format="json",
    )

    assert response.status_code == 200, response.data
    assert _saved(organization).workspace_id == workspace.id
