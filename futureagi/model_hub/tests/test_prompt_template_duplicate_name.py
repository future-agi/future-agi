import uuid

import pytest
from rest_framework import status as http_status

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message


def _prompt_config(text="Hello {{name}}"):
    return {
        "messages": [
            {
                "role": "system",
                "content": [{"type": "text", "text": "Be concise."}],
            },
            {
                "role": "user",
                "content": [{"type": "text", "text": text}],
            },
        ],
        "configuration": {
            "model": "gpt-4o-mini",
            "model_detail": {"type": "chat"},
            "template_format": "mustache",
        },
    }


@pytest.mark.django_db
def test_create_draft_rejects_duplicate_name_in_same_organization(
    auth_client, organization
):
    payload = {
        "name": "support-reply",
        "prompt_config": [_prompt_config()],
    }

    first_response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        payload,
        format="json",
    )

    assert first_response.status_code == http_status.HTTP_200_OK
    first_id = first_response.json()["result"]["id"]

    duplicate_response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        payload,
        format="json",
    )

    assert duplicate_response.status_code == http_status.HTTP_400_BAD_REQUEST
    data = duplicate_response.json()
    assert data["status"] is False
    assert data["code"] == "TEMPLATE_ALREADY_EXIST"
    assert data["message"] == get_error_message("TEMPLATE_ALREADY_EXIST")
    assert data["result"] == get_error_message("TEMPLATE_ALREADY_EXIST")

    matching = list(
        PromptTemplate.no_workspace_objects.filter(
            name="support-reply",
            organization=organization,
            deleted=False,
        ).values_list("id", flat=True)
    )
    assert [str(item) for item in matching] == [first_id]


@pytest.mark.django_db
def test_create_draft_allows_same_name_in_other_organization_and_after_delete(
    auth_client, organization, workspace, user
):
    other_org = Organization.objects.create(name="Prompt Duplicate Other Org")
    other_user = User.objects.create_user(
        email=f"prompt-dup-other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other Org User",
        organization=other_org,
    )
    other_org_workspace = Workspace.objects.create(
        name="Prompt Duplicate Other Org Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    PromptTemplate.no_workspace_objects.create(
        name="cross-org-template",
        organization=other_org,
        workspace=other_org_workspace,
        created_by=other_user,
    )
    other_org_legacy = PromptTemplate.no_workspace_objects.create(
        name="cross-org-legacy-template",
        organization=other_org,
        workspace=other_org_workspace,
        created_by=other_user,
    )
    PromptTemplate.no_workspace_objects.filter(id=other_org_legacy.id).update(
        workspace=None
    )

    same_org_legacy = PromptTemplate.no_workspace_objects.create(
        name="same-org-legacy-template",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    PromptTemplate.no_workspace_objects.filter(id=same_org_legacy.id).update(
        workspace=None
    )

    soft_deleted = PromptTemplate.no_workspace_objects.create(
        name="reusable-deleted-template",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    soft_deleted.delete()

    other_workspace = Workspace.objects.create(
        name="Prompt Duplicate Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    PromptTemplate.no_workspace_objects.create(
        name="other-workspace-template",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )

    for allowed_name in (
        "cross-org-template",
        "cross-org-legacy-template",
        "reusable-deleted-template",
        "other-workspace-template",
    ):
        response = auth_client.post(
            "/model-hub/prompt-templates/create-draft/",
            {
                "name": allowed_name,
                "prompt_config": [_prompt_config()],
            },
            format="json",
        )
        assert response.status_code == http_status.HTTP_200_OK
        assert response.json()["result"]["name"] == allowed_name

    legacy_duplicate_response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        {
            "name": "same-org-legacy-template",
            "prompt_config": [_prompt_config()],
        },
        format="json",
    )
    assert legacy_duplicate_response.status_code == http_status.HTTP_400_BAD_REQUEST
    assert legacy_duplicate_response.json()["code"] == "TEMPLATE_ALREADY_EXIST"


@pytest.mark.django_db
def test_prompt_label_lookups_return_client_error_when_duplicate_templates_exist(
    auth_client, organization, workspace, user
):
    first = PromptTemplate.no_workspace_objects.create(
        name="duplicated-prompt",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    second = PromptTemplate.no_workspace_objects.create(
        name="duplicated-prompt",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    first_version = PromptVersion.no_workspace_objects.create(
        original_template=first,
        template_version="v1",
        prompt_config_snapshot=_prompt_config("first"),
        variable_names={},
        is_draft=False,
    )
    PromptVersion.no_workspace_objects.create(
        original_template=second,
        template_version="v1",
        prompt_config_snapshot=_prompt_config("second"),
        variable_names={},
        is_draft=False,
    )
    custom_label = PromptLabel.no_workspace_objects.create(
        name="Canary",
        type=LabelTypeChoices.CUSTOM.value,
        organization=organization,
        workspace=workspace,
    )
    first_version.labels.add(custom_label)

    by_version = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": "duplicated-prompt", "version": "v1"},
    )
    assert by_version.status_code == http_status.HTTP_400_BAD_REQUEST
    by_version_data = by_version.json()
    assert by_version_data["status"] is False
    assert by_version_data["code"] == ApiErrorCode.AMBIGUOUS_NAME.value
    assert "Multiple prompt templates" in by_version_data["result"]

    by_label = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": "duplicated-prompt", "label": "Canary"},
    )
    assert by_label.status_code == http_status.HTTP_400_BAD_REQUEST
    assert by_label.json()["code"] == ApiErrorCode.AMBIGUOUS_NAME.value

    by_template_name = auth_client.get(
        "/model-hub/prompt-labels/template-labels/",
        {"template_name": "duplicated-prompt"},
    )
    assert by_template_name.status_code == http_status.HTTP_400_BAD_REQUEST
    assert by_template_name.json()["code"] == ApiErrorCode.AMBIGUOUS_NAME.value

    set_default = auth_client.post(
        "/model-hub/prompt-labels/set-default/",
        {"template_name": "duplicated-prompt", "version": "v1"},
        format="json",
    )
    assert set_default.status_code == http_status.HTTP_400_BAD_REQUEST
    assert set_default.json()["code"] == ApiErrorCode.AMBIGUOUS_NAME.value

    by_template_id = auth_client.get(
        "/model-hub/prompt-labels/template-labels/",
        {"template_id": str(first.id)},
    )
    assert by_template_id.status_code == http_status.HTTP_200_OK
