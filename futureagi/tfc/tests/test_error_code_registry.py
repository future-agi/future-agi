"""Typed error codes a client branches on, and the messages shown with them.

``get_error_message`` answers "An unknown error occurred." for a key it does
not know, so a misspelt key would ship silently; these pin every registered
code to its wire string and its message.
"""

import uuid

import pytest

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.run_prompt import PromptTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

UNKNOWN = "An unknown error occurred."


@pytest.mark.parametrize(
    ("code", "wire", "message_key", "message"),
    [
        (
            ApiErrorCode.USER_FILTER_REQUIRES_CURSOR,
            "user_filter_requires_cursor",
            "USER_FILTER_REQUIRES_CURSOR",
            "These user filters need cursor pagination. Retry with cursor_mode=true.",
        ),
        (
            ApiErrorCode.SCORE_PROJECT_MISMATCH,
            "score_project_mismatch",
            "SCORE_PROJECT_MISMATCH",
            "This queue item belongs to another project's copy of this source. "
            "Annotate it from that project.",
        ),
        (
            ApiErrorCode.SCORE_PROJECT_MISMATCH,
            "score_project_mismatch",
            "SCORE_PROJECT_MISMATCH_EXISTING_SCORE",
            "A score on this queue item belongs to another project's copy of "
            "this source. Annotate it from that project.",
        ),
        (
            ApiErrorCode.DATASET_LIMIT_CHECK_FAILED,
            "dataset_limit_check_failed",
            "DATASET_LIMIT_CHECK_FAILED",
            "Could not verify your plan's dataset limit. Please try again in a moment.",
        ),
        (
            ApiErrorCode.FILTER_VALUE_INVENTORY_TOO_BROAD,
            "filter_value_inventory_too_broad",
            "FILTER_VALUE_INVENTORY_TOO_BROAD",
            "Too many values to browse exactly. Enter a more specific search.",
        ),
        (
            ApiErrorCode.KEY_LIMIT_NOT_ENFORCED,
            "key_limit_not_enforced",
            "KEY_LIMIT_NOT_ENFORCED",
            "These API key settings are not enforced by the gateway yet, so "
            "they cannot be set: {}.",
        ),
        (
            ApiErrorCode.API_KEY_EXPIRED,
            "api_key_expired",
            "API_KEY_EXPIRED",
            "API key has expired",
        ),
    ],
)
def test_registered_code_and_message(code, wire, message_key, message):
    assert code == wire
    assert str(code) == wire
    assert get_error_message(message_key) == message != UNKNOWN


@pytest.mark.parametrize(
    ("message_key", "message"),
    [
        (
            "ONLY_OWNER_CAN_DELETE_WORKSPACES",
            "Only organization owners can delete workspaces.",
        ),
        (
            "MISSING_NAME",
            "Name is required.",
        ),
    ],
)
def test_message_keys_resolve_to_specific_messages(message_key, message):
    assert get_error_message(message_key) == message != UNKNOWN


@pytest.mark.django_db
def test_workspace_delete_as_non_owner_returns_specific_message(
    api_client, user, organization, workspace
):
    suffix = uuid.uuid4().hex[:8]
    admin = User.objects.create_user(
        email=f"ws-admin-{suffix}@futureagi.com",
        password="adminpassword123",
        name="Workspace Admin",
        organization=organization,
        organization_role=OrganizationRoles.ADMIN,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=admin,
        organization=organization,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        workspace=workspace,
        user=admin,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "is_active": True,
        },
    )
    second_workspace = Workspace.objects.create(
        name=f"Secondary {suffix}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )

    api_client.force_authenticate(user=admin)
    api_client.set_workspace(workspace)
    try:
        response = api_client.delete(f"/accounts/workspaces/{second_workspace.id}/")
    finally:
        api_client.stop_workspace_injection()

    assert response.status_code == 403
    body = response.json()
    assert body["message"] == "Only organization owners can delete workspaces."
    assert body["result"] == "Only organization owners can delete workspaces."
    assert body["message"] != UNKNOWN
    second_workspace.refresh_from_db()
    assert second_workspace.is_active is True


@pytest.mark.django_db
def test_prompt_save_name_with_blank_name_returns_specific_message(
    auth_client, organization, workspace, user
):
    original_name = f"Prompt {uuid.uuid4().hex[:8]}"
    template = PromptTemplate.no_workspace_objects.create(
        name=original_name,
        organization=organization,
        workspace=workspace,
        created_by=user,
        variable_names={},
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/save-name/",
        {"name": ""},
        format="json",
    )

    assert response.status_code == 400
    body = response.json()
    assert body["message"] == "Name is required."
    assert body["result"] == "Name is required."
    assert body["message"] != UNKNOWN
    template.refresh_from_db()
    assert template.name == original_name
