import ast
import json
import os
import shlex
import uuid
from concurrent.futures import Future
from unittest.mock import DEFAULT, AsyncMock, Mock

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache, caches

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from model_hub.serializers.prompt_requests import PromptRunRequestSerializer
from model_hub.tests.prompt_run_fixtures import (  # noqa: F401 - pytest fixtures
    age_prompt_cache,
    isolated_prompt_runs,
)
from model_hub.utils.prompt_run_lease import (
    LEASE_SECONDS,
    RECEIPT_SECONDS,
    RUN_EXPIRED,
    RUN_UNAVAILABLE,
    prompt_run_lease,
    prompt_run_outcome,
)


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


def _create_prompt_template(organization, workspace, user, name, folder=None):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        created_by=user,
        prompt_folder=folder,
        variable_names={"name": ["Ada"]},
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=_prompt_config(),
        variable_names={"name": ["Ada"]},
        is_draft=True,
    )
    return template, version


def _create_prompt_version(
    template,
    template_version,
    *,
    text=None,
    is_default=False,
    is_draft=True,
):
    return PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version=template_version,
        prompt_config_snapshot=_prompt_config(text or f"Hello from {template_version}"),
        variable_names={"name": ["Ada"]},
        is_default=is_default,
        is_draft=is_draft,
    )


def _create_eval_template(organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name="prompt_eval_config_contract",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        output_type_normalized="pass_fail",
        config={
            "output": "Pass/Fail",
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["text"],
            "custom_eval": True,
        },
    )


@pytest.mark.django_db
def test_prompt_bulk_delete_stamps_deleted_at_on_template_and_versions(
    auth_client, organization, workspace, user
):
    template, version = _create_prompt_template(
        organization, workspace, user, "Prompt bulk delete contract"
    )

    response = auth_client.post(
        "/model-hub/prompt-templates/bulk-delete/",
        {"ids": [str(template.id)]},
        format="json",
    )

    assert response.status_code == 200
    template.refresh_from_db()
    version.refresh_from_db()
    assert template.deleted is True
    assert template.deleted_at is not None
    assert version.deleted is True
    assert version.deleted_at is not None


@pytest.mark.django_db
def test_prompt_folder_delete_stamps_deleted_at_and_cascades_prompt_versions(
    auth_client, organization, workspace, user
):
    folder = PromptFolder.no_workspace_objects.create(
        name="Prompt folder delete contract",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    template, version = _create_prompt_template(
        organization, workspace, user, "Prompt folder cascade contract", folder
    )

    response = auth_client.delete(f"/model-hub/prompt-folders/{folder.id}/")

    assert response.status_code == 200
    folder.refresh_from_db()
    template.refresh_from_db()
    version.refresh_from_db()
    assert folder.deleted is True
    assert folder.deleted_at is not None
    assert template.deleted is True
    assert template.deleted_at is not None
    assert version.deleted is True
    assert version.deleted_at is not None


@pytest.mark.django_db
def test_run_evals_rejects_eval_config_from_another_prompt(
    auth_client, organization, workspace, user
):
    target_template, target_version = _create_prompt_template(
        organization, workspace, user, "Prompt eval run target"
    )
    other_template, _ = _create_prompt_template(
        organization, workspace, user, "Prompt eval run other"
    )
    eval_template = _create_eval_template(organization, workspace)
    other_config = PromptEvalConfig.no_workspace_objects.create(
        name="Other prompt eval config",
        prompt_template=other_template,
        eval_template=eval_template,
        user=user,
        mapping={"text": "text"},
    )

    url = (
        f"/model-hub/prompt-templates/{target_template.id}/"
        "run-evals-on-multiple-versions/"
    )
    response = auth_client.post(
        url,
        {
            "version_to_run": ["v1"],
            "prompt_eval_config_ids": [str(other_config.id)],
        },
        format="json",
    )

    assert response.status_code == 400
    assert "do not exist for this prompt template" in str(response.data)
    target_version.refresh_from_db()
    assert target_version.evaluation_results in ({}, None)


@pytest.mark.django_db
def test_run_evals_run_index_zero_marks_single_result_and_submits_scoped_job(
    auth_client, organization, workspace, user, monkeypatch
):
    template, version_v1 = _create_prompt_template(
        organization, workspace, user, "Prompt eval run indexed target"
    )
    version_v2 = _create_prompt_version(
        template,
        "v2",
        text="Second indexed eval {{name}}",
    )
    eval_template = _create_eval_template(organization, workspace)
    eval_config = PromptEvalConfig.no_workspace_objects.create(
        name="Indexed prompt eval config",
        prompt_template=template,
        eval_template=eval_template,
        user=user,
        mapping={"text": "name"},
    )
    initial_results = {
        str(eval_config.id): {
            "name": eval_config.name,
            "average_score": None,
            "results": [
                {"status": StatusType.COMPLETED.value},
                {"status": StatusType.COMPLETED.value},
            ],
        }
    }
    for version in (version_v1, version_v2):
        version.variable_names = {"name": ["Ada", "Grace"]}
        version.evaluation_results = initial_results
        version.save(update_fields=["variable_names", "evaluation_results"])

    tracked_counts = []
    submitted = {}

    def fake_track_running_eval_count(
        prompt_config_eval_id, start=False, operation="set", num=None
    ):
        tracked_counts.append(
            {
                "prompt_config_eval_id": prompt_config_eval_id,
                "start": start,
                "operation": operation,
                "num": num,
            }
        )

    def fake_submit_with_retry(
        _executor,
        func,
        template_arg,
        executions_arg,
        prompt_eval_config_ids,
        run_index,
        **kwargs,
    ):
        submitted["func_name"] = func.__name__
        submitted["template_id"] = template_arg.id
        submitted["execution_versions"] = sorted(
            execution.template_version for execution in executions_arg
        )
        submitted["prompt_eval_config_ids"] = list(prompt_eval_config_ids)
        submitted["run_index"] = run_index
        submitted["user_id"] = kwargs["user_id"]

    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_running_eval_count",
        fake_track_running_eval_count,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit_with_retry,
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run-evals-on-multiple-versions/",
        {
            "version_to_run": ["v1", "v2"],
            "prompt_eval_config_ids": [str(eval_config.id)],
            "run_index": 0,
        },
        format="json",
    )

    assert response.status_code == 200
    assert submitted == {
        "func_name": "run_evals_task",
        "template_id": template.id,
        "execution_versions": ["v1", "v2"],
        "prompt_eval_config_ids": [str(eval_config.id)],
        "run_index": 0,
        "user_id": str(user.id),
    }
    assert tracked_counts == [
        {
            "prompt_config_eval_id": str(eval_config.id),
            "start": True,
            "operation": "set",
            "num": 1,
        },
        {
            "prompt_config_eval_id": str(eval_config.id),
            "start": True,
            "operation": "set",
            "num": 1,
        },
    ]
    for version in (version_v1, version_v2):
        version.refresh_from_db()
        results = version.evaluation_results[str(eval_config.id)]["results"]
        assert results[0]["status"] == StatusType.RUNNING.value
        assert results[1]["status"] == StatusType.COMPLETED.value


@pytest.mark.django_db
def test_prompt_template_partial_update_preserves_scope_and_validates_folder(
    auth_client, organization, workspace, user
):
    active_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template PATCH active folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_workspace = Workspace.objects.create(
        name="Prompt template PATCH other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template PATCH hidden folder",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Prompt template PATCH other org")
    other_user = User.objects.create_user(
        email=f"prompt-template-patch-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Prompt Template Patch Owner",
        organization=organization,
    )
    template, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt template PATCH contract",
        active_folder,
    )

    response = auth_client.patch(
        f"/model-hub/prompt-templates/{template.id}/",
        {
            "description": "Updated through partial patch",
            "variable_names": {"customer": ["Ada"]},
            "prompt_folder": str(active_folder.id),
            "organization": str(other_org.id),
            "created_by": str(other_user.id),
        },
        format="json",
    )

    assert response.status_code == 200
    template.refresh_from_db()
    assert template.description == "Updated through partial patch"
    assert template.variable_names == {"customer": ["Ada"]}
    assert template.prompt_folder_id == active_folder.id
    assert template.organization_id == organization.id
    assert template.workspace_id == workspace.id
    assert template.created_by_id == user.id

    hidden_folder_response = auth_client.patch(
        f"/model-hub/prompt-templates/{template.id}/",
        {"prompt_folder": str(other_folder.id)},
        format="json",
    )

    assert hidden_folder_response.status_code == 400
    template.refresh_from_db()
    assert template.prompt_folder_id == active_folder.id


@pytest.mark.django_db
def test_prompt_template_full_update_preserves_scope_and_validates_folder(
    auth_client, organization, workspace, user
):
    active_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template PUT active folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    replacement_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template PUT replacement folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_workspace = Workspace.objects.create(
        name="Prompt template PUT other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template PUT hidden folder",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Prompt template PUT other org")
    other_user = User.objects.create_user(
        email=f"prompt-template-put-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Prompt Template Put Owner",
        organization=organization,
    )
    template, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt template PUT contract",
        active_folder,
    )

    response = auth_client.put(
        f"/model-hub/prompt-templates/{template.id}/",
        {
            "name": "Prompt template PUT contract updated",
            "description": "Updated through full put",
            "variable_names": {"customer": ["Ada", "Grace"]},
            "prompt_folder": str(replacement_folder.id),
            "organization": str(other_org.id),
            "created_by": str(other_user.id),
        },
        format="json",
    )

    assert response.status_code == 200
    template.refresh_from_db()
    assert template.name == "Prompt template PUT contract updated"
    assert template.description == "Updated through full put"
    assert template.variable_names == {"customer": ["Ada", "Grace"]}
    assert template.prompt_folder_id == replacement_folder.id
    assert template.organization_id == organization.id
    assert template.workspace_id == workspace.id
    assert template.created_by_id == user.id

    hidden_folder_response = auth_client.put(
        f"/model-hub/prompt-templates/{template.id}/",
        {
            "name": "Prompt template PUT hidden folder attempt",
            "description": "Should not persist",
            "variable_names": {"customer": ["Hidden"]},
            "prompt_folder": str(other_folder.id),
        },
        format="json",
    )

    assert hidden_folder_response.status_code == 400
    template.refresh_from_db()
    assert template.name == "Prompt template PUT contract updated"
    assert template.prompt_folder_id == replacement_folder.id


@pytest.mark.django_db
def test_prompt_template_save_name_scopes_duplicate_checks_to_workspace(
    auth_client, organization, workspace, user
):
    other_workspace = Workspace.objects.create(
        name="Prompt save-name other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    template, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt save-name contract",
    )
    _same_workspace_duplicate, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt save-name duplicate",
    )
    _other_workspace_duplicate, _ = _create_prompt_template(
        organization,
        other_workspace,
        user,
        "Prompt save-name other workspace duplicate",
    )

    duplicate_response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/save-name/",
        {"name": "Prompt save-name duplicate"},
        format="json",
    )

    assert duplicate_response.status_code == 400
    template.refresh_from_db()
    assert template.name == "Prompt save-name contract"

    other_workspace_name_response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/save-name/",
        {"name": "Prompt save-name other workspace duplicate"},
        format="json",
    )

    assert other_workspace_name_response.status_code == 200
    template.refresh_from_db()
    assert template.name == "Prompt save-name other workspace duplicate"
    assert template.organization_id == organization.id
    assert template.workspace_id == workspace.id
    assert template.created_by_id == user.id


@pytest.mark.django_db
def test_prompt_template_save_prompt_folder_rejects_other_workspace_folder(
    auth_client, organization, workspace, user
):
    active_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt save-folder active folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    replacement_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt save-folder replacement folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_workspace = Workspace.objects.create(
        name="Prompt save-folder other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt save-folder hidden folder",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )
    template, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt save-folder contract",
        active_folder,
    )

    move_response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/save-prompt-folder/",
        {"prompt_folder_id": str(replacement_folder.id)},
        format="json",
    )

    assert move_response.status_code == 200
    template.refresh_from_db()
    assert template.prompt_folder_id == replacement_folder.id

    hidden_folder_response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/save-prompt-folder/",
        {"prompt_folder_id": str(other_folder.id)},
        format="json",
    )

    assert hidden_folder_response.status_code == 400
    template.refresh_from_db()
    assert template.prompt_folder_id == replacement_folder.id
    assert template.organization_id == organization.id
    assert template.workspace_id == workspace.id
    assert template.created_by_id == user.id


@pytest.mark.django_db
def test_prompt_template_create_draft_rejects_other_workspace_folder(
    auth_client, organization, workspace, user
):
    active_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt create-draft active folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_workspace = Workspace.objects.create(
        name="Prompt create-draft other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt create-draft hidden folder",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )

    hidden_folder_response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        {
            "name": "Prompt create-draft hidden folder draft",
            "prompt_config": [_prompt_config()],
            "prompt_folder": str(other_folder.id),
        },
        format="json",
    )

    assert hidden_folder_response.status_code == 400
    assert hidden_folder_response.json()["result"] == "Prompt folder not found"
    assert not PromptTemplate.all_objects.filter(prompt_folder=other_folder).exists()
    assert not PromptTemplate.all_objects.filter(
        name="Prompt create-draft hidden folder draft"
    ).exists()

    active_folder_response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        {
            "name": "Prompt create-draft active folder draft",
            "prompt_config": [_prompt_config()],
            "prompt_folder": str(active_folder.id),
        },
        format="json",
    )

    assert active_folder_response.status_code == 200
    draft = PromptTemplate.all_objects.get(
        id=active_folder_response.json()["result"]["id"]
    )
    assert draft.prompt_folder_id == active_folder.id
    assert draft.organization_id == organization.id
    assert PromptVersion.all_objects.filter(
        original_template=draft, template_version="v1"
    ).exists()


@pytest.mark.django_db
def test_prompt_template_stop_streaming_accepts_session_uuid_and_scopes_template(
    auth_client, organization, workspace, user, monkeypatch
):
    template, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt stop-streaming active contract",
    )
    other_workspace = Workspace.objects.create(
        name="Prompt stop-streaming other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden_template, _ = _create_prompt_template(
        organization,
        other_workspace,
        user,
        "Prompt stop-streaming hidden contract",
    )
    session_uuid = str(uuid.uuid4())
    calls = []

    class FakeWebSocketManager:
        def handle_stop_streaming_request(self, template_id, versions, session_uuids):
            calls.append(
                {
                    "template_id": template_id,
                    "versions": versions,
                    "session_uuids": session_uuids,
                }
            )
            return {"status": "success", "message": "Stop requested"}

    def fake_get_websocket_manager(organization_id):
        calls.append({"organization_id": str(organization_id)})
        return FakeWebSocketManager()

    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_websocket_manager",
        fake_get_websocket_manager,
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/stop-streaming/",
        {"session_uuid": [session_uuid]},
    )

    assert response.status_code == 200
    assert response.json()["result"] == "Stop requested"
    assert calls[0]["organization_id"] == str(organization.id)
    assert calls[1] == {
        "template_id": str(template.id),
        "versions": [],
        "session_uuids": [session_uuid],
    }

    hidden_response = auth_client.get(
        f"/model-hub/prompt-templates/{hidden_template.id}/stop-streaming/",
        {"session_uuid": [str(uuid.uuid4())]},
    )

    assert hidden_response.status_code == 404
    assert len(calls) == 2


@pytest.mark.django_db
def test_prompt_template_stop_streaming_validates_versions_before_manager(
    auth_client, organization, workspace, user, monkeypatch
):
    template, _ = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt stop-streaming validation contract",
    )
    calls = []

    def fake_get_websocket_manager(organization_id):
        calls.append(str(organization_id))
        raise AssertionError("websocket manager should not be created")

    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_websocket_manager",
        fake_get_websocket_manager,
    )

    too_many_versions = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/stop-streaming/",
        {"version": ["v1", "v2", "v3", "v4"]},
    )
    invalid_version = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/stop-streaming/",
        {"version": ["draft"]},
    )

    assert too_many_versions.status_code == 400
    assert invalid_version.status_code == 400
    assert calls == []


@pytest.mark.django_db
def test_prompt_template_create_stamps_request_scope_and_validates_folder(
    auth_client, organization, workspace, user
):
    active_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template create active folder",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    other_workspace = Workspace.objects.create(
        name="Prompt template create other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_folder = PromptFolder.no_workspace_objects.create(
        name="Prompt template create hidden folder",
        organization=organization,
        workspace=other_workspace,
        created_by=user,
    )
    other_org = Organization.objects.create(name="Prompt template create other org")
    other_user = User.objects.create_user(
        email=f"prompt-template-create-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Prompt Template Create Owner",
        organization=organization,
    )

    response = auth_client.post(
        "/model-hub/prompt-templates/",
        {
            "name": "Prompt template REST create contract",
            "description": "Created through the REST prompt-template endpoint",
            "variable_names": {"customer": ["Ada"]},
            "placeholders": {"customer": "Ada"},
            "prompt_folder": str(active_folder.id),
            "organization": str(other_org.id),
            "created_by": str(other_user.id),
        },
        format="json",
    )

    assert response.status_code == 201
    template = PromptTemplate.all_objects.get(id=response.data["id"])
    assert template.organization_id == organization.id
    assert template.workspace_id == workspace.id
    assert template.created_by_id == user.id
    assert template.prompt_folder_id == active_folder.id
    assert template.variable_names == {"customer": ["Ada"]}
    assert template.placeholders == {"customer": "Ada"}

    hidden_folder_response = auth_client.post(
        "/model-hub/prompt-templates/",
        {
            "name": "Prompt template REST create hidden folder",
            "prompt_folder": str(other_folder.id),
        },
        format="json",
    )

    assert hidden_folder_response.status_code == 400
    assert not PromptTemplate.all_objects.filter(
        name="Prompt template REST create hidden folder"
    ).exists()


@pytest.mark.django_db
def test_prompt_template_delete_scopes_and_soft_deletes_versions(
    auth_client, organization, workspace, user
):
    template, version = _create_prompt_template(
        organization,
        workspace,
        user,
        "Prompt template REST delete contract",
    )
    other_workspace = Workspace.objects.create(
        name="Prompt template delete other workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    hidden_template, hidden_version = _create_prompt_template(
        organization,
        other_workspace,
        user,
        "Prompt template REST delete hidden",
    )

    hidden_response = auth_client.delete(
        f"/model-hub/prompt-templates/{hidden_template.id}/"
    )

    assert hidden_response.status_code == 404
    hidden_template.refresh_from_db()
    hidden_version.refresh_from_db()
    assert hidden_template.deleted is False
    assert hidden_version.deleted is False

    response = auth_client.delete(f"/model-hub/prompt-templates/{template.id}/")

    assert response.status_code == 204
    template.refresh_from_db()
    version.refresh_from_db()
    assert template.deleted is True
    assert template.deleted_at is not None
    assert version.deleted is True
    assert version.deleted_at is not None


@pytest.mark.django_db
def test_prompt_assistant_helpers_validate_required_fields_before_agent(
    auth_client, monkeypatch
):
    def fail_agent(*_args, **_kwargs):
        raise AssertionError("assistant agent should not be constructed")

    monkeypatch.setattr("model_hub.views.prompt_template.PromptGenerator", fail_agent)
    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator", fail_agent
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.SyntheticDataAgent", fail_agent
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request", None
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("assistant task should not be submitted")
        ),
    )
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_args, **_kw: None)

    generate_response = auth_client.post(
        "/model-hub/prompt-templates/generate-prompt/",
        {},
        format="json",
    )
    improve_response = auth_client.post(
        "/model-hub/prompt-templates/improve-prompt/",
        {"improvement_requirements": "Make it shorter."},
        format="json",
    )
    analyze_response = auth_client.post(
        "/model-hub/prompt-templates/analyze-prompt/",
        {"prompt": "Hello {{customer}}"},
        format="json",
    )
    variables_response = auth_client.post(
        "/model-hub/prompt-templates/generate-variables/",
        {"prompt_name": "Greeting"},
        format="json",
    )

    assert generate_response.status_code == 400
    assert improve_response.status_code == 400
    assert analyze_response.status_code == 400
    assert variables_response.status_code == 400


@pytest.mark.django_db
def test_prompt_assistant_helpers_submit_scoped_payloads(
    auth_client, organization, workspace, user, monkeypatch
):
    submitted = []
    suggestions = []
    generated_variable_payloads = []

    class FakePromptGenerator:
        def generate_prompt(self, payload):
            return payload

        def improve_prompt(self, payload):
            return payload

    class FakePromptSuggestionGenerator:
        def _prompt_suggestion(self, payload):
            suggestions.append(payload)
            return "Use a measurable success criterion."

    class FakeSeries(list):
        def tolist(self):
            return list(self)

    class FakeFrame:
        columns = ["customer", "tone"]

        def __getitem__(self, column):
            return FakeSeries(
                {
                    "customer": ["Ada", "Grace"],
                    "tone": ["warm", "direct"],
                }[column]
            )

    class FakeSyntheticDataAgent:
        def generate_and_validate(self, payload):
            generated_variable_payloads.append(payload)
            return FakeFrame()

    def fake_submit_with_retry(_executor, func, payload, call_log_row=None):
        submitted.append(
            {
                "func_name": getattr(func, "__name__", ""),
                "payload": payload,
                "call_log_row": call_log_row,
            }
        )

    monkeypatch.setattr(
        "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request", None
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptGenerator", FakePromptGenerator
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        FakePromptSuggestionGenerator,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.SyntheticDataAgent", FakeSyntheticDataAgent
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry", fake_submit_with_retry
    )
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_args, **_kw: None)

    generate_response = auth_client.post(
        "/model-hub/prompt-templates/generate-prompt/",
        {"statement": "Write a support triage prompt."},
        format="json",
    )
    improve_response = auth_client.post(
        "/model-hub/prompt-templates/improve-prompt/",
        {
            "existing_prompt": "Hello {{customer}}",
            "improvement_requirements": "Make it more specific.",
        },
        format="json",
    )
    analyze_response = auth_client.post(
        "/model-hub/prompt-templates/analyze-prompt/",
        {
            "prompt": "Hello {{customer}}",
            "explanation": "Needs clearer success criteria.",
            "example": {"customer": "Ada"},
        },
        format="json",
    )
    variables_response = auth_client.post(
        "/model-hub/prompt-templates/generate-variables/",
        {
            "prompt_name": "Greeting",
            "prompt_instructions": ["Greet the customer"],
            "variable_names": ["customer", "tone"],
            "variable_count": 2,
        },
        format="json",
    )

    assert generate_response.status_code == 200
    assert improve_response.status_code == 200
    assert analyze_response.status_code == 200
    assert variables_response.status_code == 200

    assert len(submitted) == 2
    generate_payload = submitted[0]["payload"]
    improve_payload = submitted[1]["payload"]
    assert submitted[0]["func_name"] == "generate_prompt"
    assert generate_payload["description"] == "Write a support triage prompt."
    assert generate_payload["organization_id"] == str(organization.id)
    assert generate_payload["user_id"] == str(user.id)
    assert generate_payload["generation_id"].startswith("generate_")
    assert submitted[1]["func_name"] == "improve_prompt"
    assert improve_payload["original_prompt"] == "Hello {{customer}}"
    assert improve_payload["improvement_suggestions"] == "Make it more specific."
    assert improve_payload["organization_id"] == str(organization.id)
    assert improve_payload["user_id"] == str(user.id)
    assert improve_payload["improve_id"].startswith("improve_")

    assert suggestions == [
        {
            "prompt": "Hello {{customer}}",
            "example": {"customer": "Ada"},
            "feedback": "Needs clearer success criteria.",
        }
    ]
    assert (
        analyze_response.json()["result"]["improvement_suggestions"]
        == "Use a measurable success criterion."
    )
    assert generated_variable_payloads == [
        {
            "prompt_name": "Greeting",
            "variable_names": ["customer", "tone"],
            "batch_size": 2,
            "generation_type": "prompt",
            "prompt_instructions": "['Greet the customer']",
        }
    ]
    assert variables_response.json()["result"]["variables"] == {
        "customer": ["Ada", "Grace"],
        "tone": ["warm", "direct"],
    }


@pytest.mark.django_db
def test_prompt_versions_endpoint_returns_prompt_version_rows(
    auth_client, organization, workspace, user
):
    template, version_v1 = _create_prompt_template(
        organization, workspace, user, "Prompt versions contract"
    )
    version_v2 = _create_prompt_version(
        template,
        "v2",
        text="Second version {{name}}",
    )

    response = auth_client.get(f"/model-hub/prompt-templates/{template.id}/versions/")

    assert response.status_code == 200
    rows = response.json()["results"]
    versions = [row["template_version"] for row in rows]
    assert versions[:2] == ["v2", "v1"]
    row_ids = {row["id"] for row in rows}
    assert str(version_v1.id) in row_ids
    assert str(version_v2.id) in row_ids


@pytest.mark.django_db
def test_prompt_versions_keeps_accepting_large_limits(
    auth_client, organization, workspace, user
):
    """Documenting the versions list must not cap `limit`; limit=200 worked
    before the query serializer existed."""
    template, _version = _create_prompt_template(
        organization, workspace, user, "Prompt versions large limit"
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/versions/?limit=200"
    )

    assert response.status_code == 200, response.content


@pytest.mark.django_db
def test_prompt_versions_still_rejects_non_positive_limit(
    auth_client, organization, workspace, user
):
    template, _version = _create_prompt_template(
        organization, workspace, user, "Prompt versions zero limit"
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/versions/?limit=0"
    )

    assert response.status_code == 400


@pytest.mark.django_db
@pytest.mark.parametrize("language", ["python", "typescript", "nodejs", "curl", "go"])
def test_prompt_sdk_code_accepts_dict_prompt_config_snapshot(
    auth_client, organization, workspace, user, language
):
    template, _ = _create_prompt_template(
        organization, workspace, user, "Prompt SDK code snapshot contract"
    )
    version = _create_prompt_version(
        template, "v2", text="What's new?", is_default=True
    )
    response = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-sdk-code/{language}/"
    )

    assert response.status_code == 200
    code = response.json()["result"][language]
    assert f"/model-hub/prompt-templates/{template.id}/run_template/" in code
    assert "YOUR_API_KEY" in code
    if language == "python":
        payload = ast.literal_eval(code.split("\ndata = ")[1].split("\n\n")[0])
    elif language == "curl":
        payload = json.loads(shlex.split(code)[-1])
    elif language == "go":
        literal = code.split("data := ")[1].splitlines()[0]
        payload = json.loads(json.loads(literal))
    else:
        payload, _ = json.JSONDecoder().raw_decode(code.split("const data = ")[1])

    assert payload["version"] == version.template_version
    assert payload["is_run"] == "prompt"
    assert payload["prompt_config"] == [version.prompt_config_snapshot]
    serializer = PromptRunRequestSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
def test_run_template_prompt_run_submits_organization_id(
    auth_client, organization, workspace, user, monkeypatch
):
    template, version = _create_prompt_template(
        organization, workspace, user, "Prompt run organization id contract"
    )
    submitted = {}

    def fake_submit_with_retry(_executor, _func, *args, **_kwargs):
        submitted["args"] = args
        future = Future()
        future.set_result(None)
        return future

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit_with_retry,
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "version": version.template_version,
            "is_run": "prompt",
            "variable_names": {"name": ["Ada"]},
            "placeholders": {},
            "evaluation_configs": [],
            "prompt_config": [_prompt_config("Say hello to {{name}}")],
        },
        format="json",
    )

    assert response.status_code == 200
    assert str(submitted["args"][2]) == str(organization.id)
    assert submitted["args"][2] != organization


@pytest.mark.django_db
def test_busy_run_refused_before_inputs_or_submission(
    auth_client, prompt_template, prompt_version, monkeypatch, lease_backend
):
    prompt_version.output = ["previous answer"]
    prompt_version.is_draft = True
    prompt_version.save(update_fields=["output", "is_draft"])
    first, next_run = Future(), Future()
    submit = Mock(side_effect=[first, next_run])
    monkeypatch.setattr("model_hub.views.prompt_template.submit_with_retry", submit)
    url = f"/model-hub/prompt-templates/{prompt_template.id}/run_template/"

    client_run_id = str(uuid.uuid4())

    def run(value, **extra):
        return auth_client.post(
            url,
            {
                "version": "v1",
                "is_run": "prompt",
                "variable_names": {"name": [value]},
                "prompt_config": [_prompt_config(value)],
                **extra,
            },
            format="json",
        )

    admitted = run("first", client_run_id=client_run_id)
    assert admitted.status_code == 200
    attempt_id = admitted.data["result"]["attempt_id"]
    prompt_template.refresh_from_db()
    prompt_version.refresh_from_db()
    timestamps = prompt_template.updated_at, prompt_version.updated_at

    handoff = run("fallback", client_run_id=client_run_id)
    assert handoff.status_code == 202
    assert handoff.data["result"]["status"] == "running"
    status_url = f"/model-hub/prompt-templates/{prompt_template.id}/get-run-status/"
    assert handoff.data["result"]["attempt_id"] == attempt_id
    status_params = {"template_version": "v1", "attempt_id": attempt_id}
    polled = auth_client.get(status_url, status_params)
    assert polled.data["result"]["status"] == "running"
    versionless = auth_client.post(
        url, {"is_run": "prompt", "prompt_config": [_prompt_config()]}, format="json"
    )
    assert versionless.status_code == 400
    refused = run("second", client_run_id=str(uuid.uuid4()))
    assert refused.status_code == 409
    assert refused.data["code"] == "PROMPT_RUN_IN_PROGRESS"
    assert submit.call_count == 1
    prompt_template.refresh_from_db()
    prompt_version.refresh_from_db()
    assert (prompt_template.updated_at, prompt_version.updated_at) == timestamps
    assert prompt_template.variable_names == {"name": ["first"]}
    assert prompt_version.variable_names == prompt_template.variable_names
    assert prompt_version.prompt_config_snapshot == _prompt_config("first")

    # Covers a worker failure before the runner itself entered its try block.
    first.set_exception(RuntimeError("worker unavailable"))
    assert run("second").status_code == 200
    assert submit.call_count == 2
    next_run.set_result(None)


@pytest.mark.django_db
def test_handoff_only_completes_from_its_saved_version(
    auth_client, organization, workspace, user
):
    template, version = _create_prompt_template(
        organization, workspace, user, "Prompt version row count"
    )
    template.variable_names = {"name": ["Ada", "Grace", "Katherine"]}
    template.save(update_fields=["variable_names"])
    run_id = uuid.uuid4()
    tag = version.template_version
    lease = prompt_run_lease(template.id, tag, client_run_id=run_id, user_id=user.id)
    assert lease.acquire() is lease
    lease.begin_attempt()
    base = f"/model-hub/prompt-templates/{template.id}"
    try:
        handoff = auth_client.post(
            f"{base}/run_template/",
            {"version": tag, "is_run": "prompt", "client_run_id": str(run_id)},
            format="json",
        )
        assert handoff.status_code == 202
        version.output = ["Hello Ada"]
        version.save(update_fields=["output", "updated_at"])
        lease.output_saved(version, [0])
    finally:
        lease.release()

    params = {
        "template_version": tag,
        "attempt_id": handoff.data["result"]["attempt_id"],
    }
    status = auth_client.get(f"{base}/get-run-status/", params)
    assert status.status_code == 200
    assert status.data["result"]["status"] == "completed"
    assert status.data["result"]["executions_result"]["output"] == ["Hello Ada"]

    version.output = ["later answer"]
    version.save(update_fields=["output"])  # Even a write without a timestamp bump.
    status = auth_client.get(f"{base}/get-run-status/", params)
    assert status.data["result"]["status"] == "failed"
    assert status.data["result"]["executions_result"]["output"] == []


def _complete_attempt(version, user, output, indices):
    lease = prompt_run_lease(
        version.original_template_id,
        version.template_version,
        client_run_id=uuid.uuid4(),
        user_id=user.id,
    )
    assert lease.acquire() is lease
    try:
        lease.begin_attempt()
        version.output = output
        version.metadata = [{"row": i} for i in range(len(output))]
        version.save(update_fields=["output", "metadata", "updated_at"])
        lease.output_saved(version, indices)
    finally:
        lease.release()
    status, _ = prompt_run_outcome(
        version.original_template_id, version.template_version, lease.attempt_id
    )
    assert status == "completed"
    return lease.attempt_id


def _poll_version(auth_client, version, **params):
    return auth_client.get(
        f"/model-hub/prompt-templates/{version.original_template_id}/get-run-status/",
        {"template_version": version.template_version, **params},
    )


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_poll_rejects_attempt_outside_request_scope(
    auth_client, organization, user, scope
):
    if scope == "organization":
        organization = Organization.objects.create(name="Other receipt organization")
        user = User.objects.create_user(
            email="receipt-owner@example.test", organization=organization
        )
    hidden_workspace = Workspace.objects.create(
        name="Other receipt workspace",
        organization=organization,
        created_by=user,
        is_default=False,
    )
    _, version = _create_prompt_template(organization, hidden_workspace, user, "Hidden")
    attempt_id = _complete_attempt(version, user, ["out-of-scope answer"], [0])

    response = _poll_version(auth_client, version, attempt_id=attempt_id)
    # The status view maps a missing scoped template to a bad request.
    assert response.status_code == 400
    assert response.data["status"] is False
    assert "out-of-scope answer" not in str(response.data)


@pytest.mark.django_db
@pytest.mark.parametrize("scope", ["version", "template"])
def test_poll_does_not_return_another_attempts_answers(
    auth_client, organization, workspace, user, scope
):
    template, target = _create_prompt_template(organization, workspace, user, "Target")
    if scope == "version":
        source = _create_prompt_version(template, "v2")
    else:
        _, source = _create_prompt_template(organization, workspace, user, "Other")
    _complete_attempt(target, user, ["target answer"], [0])
    attempt_id = _complete_attempt(source, user, ["source answer"], [0])

    response = _poll_version(auth_client, target, attempt_id=attempt_id)
    assert response.status_code == 200
    result = response.data["result"]
    assert result["attempt_id"] == attempt_id
    assert result["status"] == "failed"
    assert result["output_indices"] == []
    assert result["executions_result"]["output"] == []
    assert result["executions_result"]["metadata"] == []


@pytest.mark.django_db
def test_poll_receipt_is_version_scoped_not_submitter_scoped(
    auth_client, organization, workspace, prompt_version
):
    submitter = User.objects.create_user(
        email="other-submitter@example.test", organization=organization
    )
    membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        organization=organization, user=submitter
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=workspace,
        user=submitter,
        defaults={"organization_membership": membership},
    )
    attempt_id = _complete_attempt(prompt_version, submitter, ["shared answer"], [0])

    # A receipt only indexes rows the caller can already read on the version.
    scoped = _poll_version(auth_client, prompt_version, attempt_id=attempt_id)
    legacy = _poll_version(auth_client, prompt_version)
    assert scoped.status_code == legacy.status_code == 200
    result = scoped.data["result"]
    assert result["attempt_id"] == attempt_id
    assert result["status"] == "completed"
    assert result["output_indices"] == [0]
    rows = result["executions_result"]
    history = legacy.data["result"]["executions_result"]
    assert rows["output"] == history["output"] == ["shared answer"]
    assert rows["metadata"] == history["metadata"] == [{"row": 0}]


@pytest.mark.django_db
def test_poll_with_attempt_requires_template_version(auth_client, prompt_version, user):
    attempt_id = _complete_attempt(prompt_version, user, ["versioned answer"], [0])
    response = auth_client.get(
        f"/model-hub/prompt-templates/{prompt_version.original_template_id}/get-run-status/",
        {"attempt_id": attempt_id},
    )
    assert response.status_code == 400
    assert "template_version" in str(response.data)
    assert "versioned answer" not in str(response.data)


@pytest.mark.django_db
def test_legacy_poll_returns_version_history_without_an_attempt_id(
    auth_client, prompt_version, user
):
    prompt_version.variable_names = {"name": ["Ada", "Grace"]}
    prompt_version.output = ["old zero"]
    prompt_version.save(update_fields=["variable_names", "output"])

    def expect(status, output):
        response = _poll_version(auth_client, prompt_version)
        assert response.status_code == 200
        result = response.data["result"]
        assert result["status"] == status
        assert result["executions_result"]["output"] == output
        assert "attempt_id" not in result
        assert "output_indices" not in result

    # Without a receipt, the row count decides whether the version is finished.
    expect("running", ["old zero"])
    prompt_version.output.append("old one")
    prompt_version.save(update_fields=["output"])
    expect("completed", ["old zero", "old one"])

    # With an indexed receipt the unscoped result still includes both rows.
    _complete_attempt(prompt_version, user, ["old zero", "new one"], [1])
    expect("completed", ["old zero", "new one"])


def _prompt_consumer(user, workspace):
    from sockets.prompt_stream_consumer import PromptStreamConsumer

    consumer = PromptStreamConsumer()
    consumer.user = user
    consumer._resolve_workspace_and_org = AsyncMock(
        return_value=(workspace, workspace.organization_id)
    )
    consumer.send_json = AsyncMock()
    return consumer


@pytest.fixture(params=["rest", "socket"])
def run_and_poll(
    request, auth_client, organization, workspace, user, monkeypatch, settings
):
    from model_hub.utils import async_prompt_runner
    from model_hub.views import prompt_template as prompt_views

    settings.USAGE_EVENTS_ENABLED = False
    template, version = _create_prompt_template(
        organization, workspace, user, "Row receipts"
    )
    version.variable_names = {"name": ["Ada", "Grace"]}
    version.output = ["old zero", "old one"]
    version.metadata = [{"row": "old zero"}, {"row": "old one"}]
    version.save()
    base = f"/model-hub/prompt-templates/{template.id}"

    def run(outcomes=None, *, stop_checks=None, **inputs):
        payload = {"version": "v1", "is_run": "prompt", **inputs}
        is_rest = request.param == "rest"
        mock = Mock if is_rest else AsyncMock
        ws_manager = mock()
        if stop_checks is not None:
            ws_manager.is_streaming_stopped.side_effect = stop_checks
        if outcomes is not None:
            provider = mock(side_effect=outcomes)
            method = "litellm_response" if is_rest else "litellm_response_async"
            monkeypatch.setattr(prompt_views.RunPrompt, method, provider)
        if is_rest:
            # Run inline; the view still attaches its real release callback.
            def submit(_executor, worker, *args, **kwargs):
                future = Future()
                future.set_result(worker(*args, ws_manager=ws_manager, **kwargs))
                return future

            monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
            monkeypatch.setattr(
                prompt_views, "log_and_deduct_cost_for_api_request", None
            )
            response = auth_client.post(f"{base}/run_template/", payload, format="json")
            assert response.status_code == 200
            attempt_id = response.data["result"]["attempt_id"]
        else:
            consumer = _prompt_consumer(user, workspace)
            consumer._make_ws_manager = Mock(return_value=ws_manager)
            monkeypatch.setattr(
                async_prompt_runner, "log_and_deduct_cost_for_api_request", None
            )
            async_to_sync(consumer.execute_template_async)(payload, str(template.id))
            consumer.send_json.assert_awaited_once()
            ack = consumer.send_json.await_args.args[0]
            assert ack["type"] == "execution_started"
            attempt_id = ack["attempt_id"]

        if outcomes is not None:
            assert provider.call_count == len(outcomes)
        if stop_checks is not None:
            ws_manager.send_stopped_message.assert_called_once()
        response = auth_client.get(
            f"{base}/get-run-status/",
            {"template_version": "v1", "attempt_id": attempt_id},
        )
        assert response.status_code == 200
        result = response.data["result"]
        assert result["attempt_id"] == attempt_id
        version.refresh_from_db()
        return result, version

    return run


@pytest.mark.django_db(transaction=True)
def test_indexed_attempt_returns_only_the_replaced_row(run_and_poll):
    metadata = {"row": "new one"}
    result, version = run_and_poll([("new one", {"metadata": metadata})], run_index=1)
    assert version.output == ["old zero", "new one"]
    assert version.metadata == [{"row": "old zero"}, metadata]
    assert result["status"] == "completed"
    assert result["output_indices"] == [1]
    assert result["executions_result"]["output"] == ["new one"]
    assert result["executions_result"]["metadata"] == [metadata]


@pytest.mark.django_db(transaction=True)
def test_full_attempt_after_inputs_shrink_drops_surplus_rows(run_and_poll):
    metadata = {"row": "new zero"}
    result, version = run_and_poll(
        [("new zero", {"metadata": metadata})], variable_names={"name": ["Ada"]}
    )
    assert version.output == ["new zero"]
    assert version.metadata == [metadata]
    assert result["status"] == "completed"
    assert result["output_indices"] == [0]
    assert result["executions_result"]["output"] == ["new zero"]
    assert result["executions_result"]["metadata"] == [metadata]


@pytest.mark.django_db(transaction=True)
def test_attempt_with_only_a_provider_error_is_failed(run_and_poll):
    result, version = run_and_poll(
        [RuntimeError("provider unavailable")], variable_names={"name": ["Ada"]}
    )
    assert version.output == ["provider unavailable"]
    assert result["status"] == "failed"
    assert result["error_message"] == (
        "Prompt generation failed: no rows produced an answer."
    )
    assert result["output_indices"] == []
    assert result["executions_result"]["output"] == []
    assert result["executions_result"]["metadata"] == []


@pytest.mark.django_db(transaction=True)
def test_partial_attempt_reports_only_successful_rows(run_and_poll):
    metadata = {"row": "new one"}
    result, version = run_and_poll(
        [
            RuntimeError("first row failed"),
            ("new one", {"metadata": metadata}),
            RuntimeError("last row failed"),
        ],
        variable_names={"name": ["Ada", "Grace", "Katherine"]},
    )
    assert version.output == ["first row failed", "new one", "last row failed"]
    assert result["status"] == "completed"
    assert result["output_indices"] == [1]
    assert result["output_row_count"] == 3
    assert result["executions_result"]["output"] == ["new one"]
    assert result["executions_result"]["metadata"] == [metadata]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("stop_checks", "partial"), [([True], None), ([False, True], "first token")]
)
def test_stopped_stream_only_counts_generated_text(
    run_and_poll, monkeypatch, stop_checks, partial
):
    import litellm

    from agentic_eval.core_evals.run_prompt import litellm_response

    manager = Mock()
    manager.get_provider.return_value = "openai"
    manager.get_api_key.return_value = "test-key"
    monkeypatch.setattr(
        litellm_response, "LiteLLMModelManager", Mock(return_value=manager)
    )

    # Leave RunPrompt, the stop check, and the receipt path intact on both transports.
    chunks = [
        Mock(model="gpt-4o-mini", choices=[Mock(delta=Mock(content=text))])
        for text in ("first token", "not consumed")
    ]
    monkeypatch.setattr(litellm, "completion", Mock(return_value=iter(chunks)))
    stream = AsyncMock()
    stream.__aiter__.return_value = chunks
    monkeypatch.setattr(litellm, "acompletion", AsyncMock(return_value=stream))

    result, version = run_and_poll(
        stop_checks=stop_checks, variable_names={"name": ["Ada"]}
    )
    assert version.output == [partial]
    if partial is None:
        assert result["status"] == "failed"
        assert result["error_message"] == (
            "Prompt generation failed: no rows produced an answer."
        )
        assert result["output_indices"] == []
        assert result["executions_result"]["output"] == []
        assert result["executions_result"]["metadata"] == []
    else:
        assert result["status"] == "completed"
        assert result["output_indices"] == [0]
        assert result["executions_result"]["output"] == [partial]


@pytest.mark.django_db(transaction=True)
def test_falsy_json_answers_count_as_generated_rows(run_and_poll):
    answers = [0, False, {}, []]
    result, _ = run_and_poll(
        [(answer, {"metadata": {}}) for answer in answers],
        variable_names={"name": ["one", "two", "three", "four"]},
    )
    assert result["status"] == "completed"
    assert result["output_indices"] == [0, 1, 2, 3]
    # Compare JSON so that zero and false aren't interchangeable in Python.
    assert json.dumps(result["executions_result"]["output"]) == json.dumps(answers)


@pytest.mark.django_db
def test_same_client_uuid_from_another_user_is_contention(
    auth_client, prompt_version, user, monkeypatch, lease_backend
):
    other = User.objects.create_user(
        email="other-runner@example.test", organization=user.organization
    )
    template_id = prompt_version.original_template_id
    run_id = uuid.uuid4()
    owner = prompt_run_lease(template_id, "v1", client_run_id=run_id, user_id=other.id)
    assert owner.acquire() is owner
    submit = Mock()
    monkeypatch.setattr("model_hub.views.prompt_template.submit_with_retry", submit)
    try:
        refused = auth_client.post(
            f"/model-hub/prompt-templates/{template_id}/run_template/",
            {"version": "v1", "is_run": "prompt", "client_run_id": str(run_id)},
            format="json",
        )
        assert refused.status_code == 409
        assert refused.data["code"] == "PROMPT_RUN_IN_PROGRESS"
        submit.assert_not_called()
        assert cache.get(owner.key) == owner.token
    finally:
        owner.release()


@pytest.mark.django_db
@pytest.mark.parametrize("same_client", [False, True], ids=["refusal", "handoff"])
def test_redis_owner_reply_without_a_redis_service(
    auth_client, prompt_version, user, monkeypatch, same_client
):
    from django_redis.cache import RedisCache

    from model_hub.utils import prompt_run_lease as leases

    # Use django-redis's real codec and key prefixing, replacing only Redis I/O.
    backend = RedisCache("redis://localhost/0", {})
    client = backend.client
    template_id = prompt_version.original_template_id
    run_id = uuid.uuid4()
    owner = prompt_run_lease(template_id, "v1", client_run_id=run_id, user_id=user.id)
    connection = Mock()
    connection.eval.return_value = client.encode(owner.token)
    monkeypatch.setattr(client, "get_client", Mock(return_value=connection))
    monkeypatch.setattr(leases, "caches", {"default": backend})
    monkeypatch.setattr(leases, "cache", backend)
    submit = Mock()
    monkeypatch.setattr("model_hub.views.prompt_template.submit_with_retry", submit)
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template_id}/run_template/",
        {
            "version": "v1",
            "is_run": "prompt",
            "client_run_id": str(run_id if same_client else uuid.uuid4()),
        },
        format="json",
    )
    if same_client:
        assert response.status_code == 202
        assert response.data["result"] == {
            "status": "running",
            "attempt_id": owner.attempt_id,
        }
    else:
        assert response.status_code == 409
        assert response.data["code"] == "PROMPT_RUN_IN_PROGRESS"
    connection.eval.assert_called_once()
    submit.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_socket_lease_expired_before_start_polls_as_failed(
    auth_client, prompt_version, workspace, user, monkeypatch
):
    from model_hub.utils.prompt_run_lease import PromptRunLease
    from sockets import prompt_stream_consumer

    prompt_version.output = ["older socket answer"]
    prompt_version.save(update_fields=["output"])
    consumer = _prompt_consumer(user, workspace)
    runner = AsyncMock()
    consumer._make_ws_manager = Mock(return_value=AsyncMock())
    monkeypatch.setattr(prompt_stream_consumer, "run_template_async", runner)

    # Expire the actual admission between fetching the version and the start ack.
    expired = []
    renew = PromptRunLease.renew

    def expire_before_renew(lease):
        assert cache.delete(lease.key)
        expired.append(lease.attempt_id)
        renew(lease)

    monkeypatch.setattr(PromptRunLease, "renew", expire_before_renew)
    async_to_sync(consumer.execute_template_async)(
        {"version": "v1", "is_run": "prompt"}, str(prompt_version.original_template_id)
    )
    (attempt_id,) = expired
    consumer.send_json.assert_awaited_once()
    assert consumer.send_json.await_args.args[0]["type"] == "error"
    runner.assert_not_awaited()
    response = _poll_version(auth_client, prompt_version, attempt_id=attempt_id)
    assert response.status_code == 200
    result = response.data["result"]
    assert result["attempt_id"] == attempt_id
    assert result["status"] == "failed"
    assert result["executions_result"]["output"] == []
    assert result["output_indices"] == []


@pytest.mark.django_db
@pytest.mark.parametrize("compare", [False, True], ids=["rest", "compare"])
def test_queued_run_expiry_is_visible_only_to_its_attempt(
    auth_client, prompt_template, prompt_version, monkeypatch, compare
):
    from model_hub.views import prompt_template as views

    # Hold the actual submitted closures without starting executor threads.
    jobs = []

    def enqueue(job):
        future = Future()
        jobs.append((job, future))
        return future

    monkeypatch.setattr(views._PROMPT_TEMPLATE_EXECUTOR, "submit", enqueue)
    monkeypatch.setattr(views, "close_old_connections", Mock())
    monkeypatch.setattr("django.db.close_old_connections", Mock())
    provider = Mock()
    monkeypatch.setattr(views.RunPrompt, "litellm_response", provider)
    prompt_version.output = ["previous answer"]
    prompt_version.save(update_fields=["output"])
    base = f"/model-hub/prompt-templates/{prompt_template.id}"
    if compare:
        _create_prompt_version(prompt_template, "v2")
        response = auth_client.post(
            f"{base}/compare-versions/",
            {"versions": ["v1", "v2"], "is_run": "prompt"},
            format="json",
        )
        assert response.status_code == 200
        first, second = response.data["result"]["data"]
        attempt_id = first["attempt_id"]
        assert attempt_id != second["attempt_id"]
    else:
        response = auth_client.post(
            f"{base}/run_template/",
            {"version": "v1", "is_run": "prompt"},
            format="json",
        )
        assert response.status_code == 200
        attempt_id = response.data["result"]["attempt_id"]

    def poll():
        status = auth_client.get(
            f"{base}/get-run-status/",
            {"template_version": "v1", "attempt_id": attempt_id},
        )
        assert status.status_code == 200
        result = status.data["result"]
        assert result["attempt_id"] == attempt_id
        assert result["executions_result"]["output"] == []
        return result

    replacement = prompt_run_lease(prompt_template.id, "v1")
    try:
        assert poll()["status"] == "running"
        assert cache.delete(replacement.key)  # Simulate TTL expiry while queued.
        ownerless = poll()  # No replacement or worker cleanup yet.
        assert ownerless["status"] == "failed"
        assert "lease expired" in ownerless["error_message"]
        assert replacement.acquire() is replacement
        assert poll()["status"] == "failed"  # Do not wait for the executor to drain.
        job, future = jobs[0]
        with pytest.raises(RuntimeError, match="lease expired") as expired:
            job()
        future.set_exception(expired.value)
        failed = poll()
        assert failed["status"] == "failed"
        assert "lease expired" in failed["error_message"]
        provider.assert_not_called()
        assert cache.get(replacement.key) == replacement.token
        prompt_version.refresh_from_db()
        assert prompt_version.output == ["previous answer"]
    finally:
        replacement.release()
        for _, future in jobs:
            future.cancel()


@pytest.fixture
def receipt_clock(monkeypatch):
    clock = Mock()
    clock.time.return_value = 1000.0
    with monkeypatch.context() as patch:
        patch.setattr("model_hub.utils.prompt_run_lease.time", clock)
        yield clock


@pytest.mark.parametrize("superseded", [False, True], ids=["latest", "superseded"])
def test_ownerless_heartbeat_only_refreshes_its_own_latest_key(
    receipt_clock,
    age_prompt_cache,  # noqa: F811 - pytest fixture
    superseded,
):
    def advance(seconds):
        age_prompt_cache(seconds)
        receipt_clock.time.return_value += seconds

    template_id = uuid.uuid4()
    lease = prompt_run_lease(template_id, "v1").acquire()
    lease.begin_attempt()
    assert cache.delete(lease.key)
    if superseded:
        newer = prompt_run_lease(template_id, "v1").acquire()
        newer.begin_attempt(queued=True)

    margin = LEASE_SECONDS // 2
    advance(RECEIPT_SECONDS - margin)
    lease.heartbeat_tick()
    if superseded:
        # Version-only polls still see the newer queued attempt whose lease expired.
        assert prompt_run_outcome(template_id, "v1", None) == ("failed", RUN_EXPIRED)

    advance(margin + 1)
    assert prompt_run_outcome(template_id, "v1", None) == (
        None if superseded else ("running", None)
    )


@pytest.mark.django_db
def test_orphaned_running_receipt_does_not_complete_from_previous_output(
    auth_client, prompt_version, user, receipt_clock
):
    _complete_attempt(prompt_version, user, ["previous completed answer"], [0])
    lease = prompt_run_lease(prompt_version.original_template_id, "v1").acquire()
    assert lease is not None
    try:
        lease.begin_attempt()
        # No worker remains to refresh the receipt or record a result.
        receipt_clock.time.return_value += LEASE_SECONDS + 1
        assert cache.delete(lease.key)
        response = _poll_version(
            auth_client, prompt_version, attempt_id=lease.attempt_id
        )
        assert response.status_code == 200
        result = response.data["result"]
        assert result["attempt_id"] == lease.attempt_id
        assert result["executions_result"]["output"] == []
        assert result["output_indices"] == []
        assert result["status"] == "failed"
        assert result["error_message"] == RUN_UNAVAILABLE
    finally:
        lease.release()


@pytest.mark.django_db
def test_running_worker_without_lease_stays_visible_until_completion(
    auth_client, prompt_version, receipt_clock
):
    template_id = prompt_version.original_template_id
    version = prompt_version.template_version
    lease = prompt_run_lease(template_id, version).acquire()
    assert lease is not None
    try:
        lease.begin_attempt()
        assert cache.delete(lease.key)
        receipt_clock.time.return_value += LEASE_SECONDS
        assert prompt_run_outcome(template_id, version, lease.attempt_id) == (
            "running",
            None,
        )
        lease.heartbeat_tick()  # Renewal fails, but the worker is still generating.
        receipt_clock.time.return_value += 1
        response = _poll_version(
            auth_client, prompt_version, attempt_id=lease.attempt_id
        )
        assert response.status_code == 200
        result = response.data["result"]
        assert result["status"] == "running"
        assert result["error_message"] is None
        assert result["executions_result"]["output"] == []

        prompt_version.output = ["finished without lease"]
        prompt_version.save(update_fields=["output", "updated_at"])
        lease.output_saved(prompt_version, [0])
    finally:
        lease.release()

    lease.heartbeat_tick()  # A late tick cannot reopen the completed receipt.
    response = _poll_version(auth_client, prompt_version, attempt_id=lease.attempt_id)
    assert response.status_code == 200
    result = response.data["result"]
    assert result["status"] == "completed"
    assert result["executions_result"]["output"] == ["finished without lease"]


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["prompt", "evaluation"])
def test_compare_only_returns_attempts_for_generated_prompt_answers(
    auth_client, organization, workspace, user, monkeypatch, settings, mode
):
    from model_hub.views import prompt_template as views

    template, v1 = _create_prompt_template(organization, workspace, user, "Compare")
    v2 = _create_prompt_version(template, "v2")
    settings.USAGE_EVENTS_ENABLED = False
    monkeypatch.setattr(views, "log_and_deduct_cost_for_api_request", None)
    monkeypatch.setattr(views, "close_old_connections", Mock())
    ws_manager = Mock()
    monkeypatch.setattr(views, "get_websocket_manager", Mock(return_value=ws_manager))
    answers = ["first version answer", "second version answer"]
    provider = Mock(side_effect=[(answer, {"metadata": {}}) for answer in answers])
    monkeypatch.setattr(views.RunPrompt, "litellm_response", provider)

    def submit(job):
        future = Future()
        future.set_result(job())
        return future

    monkeypatch.setattr(views._PROMPT_TEMPLATE_EXECUTOR, "submit", submit)
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/compare-versions/",
        {"versions": ["v1", "v2"], "is_run": mode},
        format="json",
    )
    assert response.status_code == 200
    rows = response.data["result"]["data"]
    assert [row["template_version"] for row in rows] == ["v1", "v2"]
    assert ws_manager.send_all_completed_message.call_count == 2
    if mode != "prompt":
        provider.assert_not_called()
        assert all("attempt_id" not in row for row in rows)
        return

    assert provider.call_count == 2
    assert rows[0]["attempt_id"] != rows[1]["attempt_id"]
    for row, version, answer in zip(rows, [v1, v2], answers, strict=True):
        response = _poll_version(auth_client, version, attempt_id=row["attempt_id"])
        assert response.status_code == 200
        result = response.data["result"]
        assert result["attempt_id"] == row["attempt_id"]
        assert result["status"] == "completed"
        assert result["executions_result"]["output"] == [answer]
        assert result["output_indices"] == [0]


@pytest.mark.django_db
def test_busy_compare_submits_nothing_and_returns_other_leases(
    auth_client, prompt_template, prompt_version, monkeypatch
):
    _create_prompt_version(prompt_template, "v2")
    submit = Mock()
    monkeypatch.setattr(
        "model_hub.views.prompt_template._PROMPT_TEMPLATE_EXECUTOR.submit", submit
    )
    busy = prompt_run_lease(prompt_template.id, "v2").acquire()
    assert busy is not None
    try:
        url = f"/model-hub/prompt-templates/{prompt_template.id}/compare-versions/"
        payload = {"versions": ["v1", "v2"]}
        assert auth_client.post(url, payload, format="json").status_code == 200
        refused = auth_client.post(url, {**payload, "is_run": "prompt"}, format="json")
        assert refused.status_code == 409
        assert refused.data["code"] == "PROMPT_RUN_IN_PROGRESS"
        submit.assert_not_called()
        assert prompt_run_lease(prompt_template.id, "v2").acquire() is None
        other = prompt_run_lease(prompt_template.id, "v1").acquire()
        assert other is not None
        other.release()
    finally:
        busy.release()


@pytest.fixture(params=["locmem", pytest.param("redis", marks=pytest.mark.integration)])
def lease_backend(
    request,
    settings,
    isolated_prompt_runs,  # noqa: F811 - pytest fixture
):
    if request.param == "redis":
        if not (url := os.environ.get("REDIS_URL")):
            pytest.skip("Redis test service not configured")
        settings.CACHES = {
            **settings.CACHES,
            "default": {
                "BACKEND": "django_redis.cache.RedisCache",
                "LOCATION": url,
                "KEY_PREFIX": f"test-prompt-run-lease-{uuid.uuid4()}",
            },
        }
        # Run after lease releases. Never clear the entire Redis test database.
        isolated_prompt_runs.callback(caches["default"].delete_pattern, "*")


def test_delayed_begin_preserves_newer_attempt_pointer(lease_backend):
    template_id = uuid.uuid4()
    older = prompt_run_lease(template_id, "v1").acquire()
    assert cache.delete(older.key)
    newer = prompt_run_lease(
        template_id, "v1", client_run_id=uuid.uuid4(), user_id=1
    ).acquire()
    try:
        newer.begin_attempt()
        older.begin_attempt()
        assert cache.get(f"latest:{newer.key}") == newer.attempt_id
    finally:
        older.release()
        newer.release()


def test_finalized_owner_cannot_republish_pointer(lease_backend, monkeypatch):
    lease = prompt_run_lease(uuid.uuid4(), "v1").acquire()
    lease.begin_attempt()
    try:
        with monkeypatch.context() as patch:
            # Keep the owner key as if cleanup failed.
            patch.setattr("model_hub.utils.prompt_run_lease._update_if_value", Mock())
            lease.release()
        latest = f"latest:{lease.key}"
        assert cache.delete(latest)
        lease.begin_attempt()
        assert cache.get(latest) is None
    finally:
        lease.release()


def test_release_retries_only_the_first_terminal_result(lease_backend, monkeypatch):
    template_id = uuid.uuid4()
    lease = prompt_run_lease(template_id, "v1").acquire()
    lease.begin_attempt(queued=True)
    # Patch the instance, not Django's proxy: its target changes when the
    # CACHES override unwinds, so undo could bind set() to the wrong store.
    backend = caches["default"]
    write = Mock(
        wraps=backend.set, side_effect=[ConnectionError("cache timeout"), DEFAULT]
    )
    monkeypatch.setattr(backend, "set", write)
    lease.release()
    assert prompt_run_outcome(template_id, "v1", lease.attempt_id) == (
        "failed",
        RUN_EXPIRED,
    )
    lease.heartbeat_tick()
    write.assert_called_once()

    lease.output_saved(None, [])  # A later error must not replace the first result.
    lease.release()
    lease.release()
    assert write.call_count == 2
    assert write.call_args_list[0] == write.call_args_list[1]
    assert prompt_run_outcome(template_id, "v1", lease.attempt_id) == (
        "failed",
        RUN_UNAVAILABLE,
    )


def test_expired_owner_cannot_renew_or_release_replacement(lease_backend):
    template_id = uuid.uuid4()
    old = prompt_run_lease(template_id, "v1").acquire()
    assert old.token is not None
    cache.delete(old.key)  # Expiry without a clock-dependent sleep.
    current = prompt_run_lease(template_id, "v1").acquire()
    try:
        current.renew()
        with pytest.raises(RuntimeError, match="lease expired"):
            old.renew()
        old.release()
        assert cache.get(current.key) == current.token
    finally:
        current.release()
    assert cache.get(current.key) is None


@pytest.mark.django_db
@pytest.mark.parametrize("written", [False, True])
def test_lease_cache_error_still_submits_run(
    auth_client, prompt_version, monkeypatch, written
):
    from model_hub.utils import prompt_run_lease as lease_module

    uncertain_cache = Mock(wraps=cache)

    def add_then_timeout(*args, **kwargs):
        if written:
            assert cache.add(*args, **kwargs)
        raise ConnectionError("cache reply lost")

    uncertain_cache.add.side_effect = add_then_timeout
    monkeypatch.setattr(lease_module, "cache", uncertain_cache)
    future = Future()
    submit = Mock(return_value=future)
    monkeypatch.setattr("model_hub.views.prompt_template.submit_with_retry", submit)
    template_id = prompt_version.original_template_id
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template_id}/run_template/",
        {"version": "v1", "is_run": "prompt"},
        format="json",
    )
    assert response.status_code == 200
    submit.assert_called_once()
    lease = submit.call_args.kwargs["lease"]
    assert cache.get(lease.key) == (lease.token if written else None)
    future.set_result(None)
    assert cache.get(lease.key) is None


@pytest.mark.django_db
def test_prompt_default_version_is_exclusive_for_set_default_and_commit(
    auth_client, organization, workspace, user
):
    template, version_v1 = _create_prompt_template(
        organization, workspace, user, "Prompt default exclusivity contract"
    )
    version_v1.is_default = True
    version_v1.is_draft = False
    version_v1.save(update_fields=["is_default", "is_draft"])
    version_v2 = _create_prompt_version(
        template,
        "v2",
        text="Default v2 {{name}}",
        is_draft=False,
    )

    set_default_response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/set_default/",
        {"version_name": "v2"},
        format="json",
    )

    assert set_default_response.status_code == 200
    version_v1.refresh_from_db()
    version_v2.refresh_from_db()
    assert version_v1.is_default is False
    assert version_v2.is_default is True

    default_lookup = auth_client.get(
        "/model-hub/prompt-templates/get-template-by-name/",
        {"name": template.name},
    )
    assert default_lookup.status_code == 200
    assert default_lookup.json()["version"] == "v2"

    commit_response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/commit/",
        {
            "version_name": "v1",
            "message": "restore v1 default",
            "is_draft": False,
            "set_default": True,
        },
        format="json",
    )

    assert commit_response.status_code == 200
    version_v1.refresh_from_db()
    version_v2.refresh_from_db()
    assert version_v1.is_default is True
    assert version_v2.is_default is False
