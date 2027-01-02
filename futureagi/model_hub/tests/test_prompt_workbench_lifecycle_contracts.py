import uuid
from unittest.mock import Mock, patch

import pytest
from django.db import OperationalError, connection, transaction
from psycopg.errors import DeadlockDetected

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agent_playground.tests.prompt_locks import _finish_blocked_write
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.prompt_base_template import PromptBaseTemplate
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.published_contract import assert_documented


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
@pytest.mark.parametrize("route", ["detail", "bulk"])
def test_prompt_delete_deadlock_is_retryable_and_rolled_back(
    auth_client, organization, workspace, user, route
):
    """A deadlock-aborted template delete answers 409 (bulk) or 503 (detail,
    global handler), never 500, and leaves the template and version live."""
    from model_hub.services.prompt_service import delete_prompt_template

    template, version = _create_prompt_template(
        organization, workspace, user, "Prompt delete deadlock contract"
    )

    def aborted_delete(target, now=None):
        # PostgreSQL aborts the deletion transaction after its writes.
        with transaction.atomic():
            delete_prompt_template(target, now)
            driver = DeadlockDetected("deadlock detected")
            raise OperationalError(str(driver)) from driver

    with patch(
        "model_hub.views.prompt_template.delete_prompt_template", aborted_delete
    ):
        if route == "bulk":
            response = auth_client.post(
                "/model-hub/prompt-templates/bulk-delete/",
                {"ids": [str(template.id)]},
                format="json",
            )
        else:
            response = auth_client.delete(f"/model-hub/prompt-templates/{template.id}/")

    if route == "bulk":
        assert response.status_code == 409
        assert response.data["code"] == "conflict"
        assert "retry" in response.data["message"].lower()
    else:
        assert response.status_code == 503
    template.refresh_from_db()
    version.refresh_from_db()
    assert template.deleted is False
    assert version.deleted is False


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
        version.metadata = [{"usage": {"total_tokens": 1}}, None]
        version.output = ["Hello", None]
        version.save(
            update_fields=["variable_names", "evaluation_results", "metadata", "output"]
        )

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


def _base_template(name, organization, workspace, is_sample=False):
    return PromptBaseTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        is_sample=is_sample,
        prompt_config_snapshot={"messages": [{"role": "user", "content": name}]},
    )


def _sibling_workspace(organization, user, name):
    """A second, non-default workspace of the caller's organization."""
    return Workspace.objects.create(
        name=name,
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.mark.django_db
def test_prompt_template_create_draft_refuses_out_of_scope_base_template(
    auth_client, organization, workspace, user
):
    sibling_workspace = _sibling_workspace(
        organization, user, "Prompt base sibling workspace"
    )
    other_org = Organization.objects.create(name="Prompt base other org")
    clear_workspace_context()
    other_org_sample = _base_template(
        "Other org flagged sample", other_org, None, is_sample=True
    )
    other_org_template = _base_template("Other org base template", other_org, None)
    # Same organization, another workspace: refused like another org's template.
    sibling_template = _base_template(
        "Sibling workspace base template", organization, sibling_workspace
    )
    global_sample = _base_template("Global sample", None, None, is_sample=True)
    own_template = _base_template("Own base template", organization, workspace)

    for refused in (other_org_sample, other_org_template, sibling_template):
        response = auth_client.post(
            "/model-hub/prompt-templates/create-draft/",
            {
                "name": f"Draft from {refused.name}",
                "prompt_config": [_prompt_config()],
                "prompt_base_template": str(refused.id),
            },
            format="json",
        )
        assert response.status_code == 400
        assert "Prompt base template not found" in response.json()["result"]
        assert not PromptVersion.all_objects.filter(
            prompt_base_template=refused
        ).exists()

    for accepted in (global_sample, own_template):
        response = auth_client.post(
            "/model-hub/prompt-templates/create-draft/",
            {
                "name": f"Draft from {accepted.name}",
                "prompt_config": [_prompt_config()],
                "prompt_base_template": str(accepted.id),
            },
            format="json",
        )
        assert response.status_code == 200
        assert PromptVersion.all_objects.filter(prompt_base_template=accepted).exists()


def _placeholder_prompt(organization, workspace, user):
    """A prompt naming a column of the caller's workspace, one of a sibling
    workspace in the same organization and one of another organization.

    Returns the prompt and the prompt as it reads once only the caller's
    column is resolved."""
    own_dataset = Dataset.no_workspace_objects.create(
        name="Own placeholder dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    own_column = Column.no_workspace_objects.create(
        dataset=own_dataset, name="own_question", data_type="text", source="OTHERS"
    )
    sibling_dataset = Dataset.no_workspace_objects.create(
        name="Sibling workspace placeholder dataset",
        organization=organization,
        workspace=_sibling_workspace(organization, user, "Placeholder sibling"),
        user=user,
    )
    sibling_column = Column.no_workspace_objects.create(
        dataset=sibling_dataset,
        name="sibling_workspace_column",
        data_type="text",
        source="OTHERS",
    )
    other_org = Organization.objects.create(name="Placeholder other org")
    clear_workspace_context()
    other_dataset = Dataset.no_workspace_objects.create(
        name="Other org placeholder dataset",
        organization=other_org,
        workspace=None,
    )
    other_column = Column.no_workspace_objects.create(
        dataset=other_dataset,
        name="other_org_secret_column",
        data_type="text",
        source="OTHERS",
    )
    own_placeholder = "{{" + str(own_column.id) + "}}"
    sibling_placeholder = "{{" + str(sibling_column.id) + "}}"
    other_placeholder = "{{" + str(other_column.id) + "}}"
    rest = f" and {sibling_placeholder} and {other_placeholder}"
    return f"Answer {own_placeholder}{rest}", "Answer {{own_question}}" + rest


@pytest.mark.django_db
def test_prompt_analyze_resolves_only_the_callers_column_placeholders(
    auth_client, organization, workspace, user, monkeypatch
):
    suggestions = []

    class FakePromptSuggestionGenerator:
        def _prompt_suggestion(self, payload):
            suggestions.append(payload)
            return "Synthetic suggestion."

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        FakePromptSuggestionGenerator,
    )
    monkeypatch.setattr(
        "model_hub.utils.prompt_generate_llm.configure_prompt_generator_llm",
        lambda *_, **__: None,
    )
    prompt, expected = _placeholder_prompt(organization, workspace, user)

    response = auth_client.post(
        "/model-hub/prompt-templates/analyze-prompt/",
        {"prompt": prompt, "explanation": "Synthetic feedback."},
        format="json",
    )

    assert response.status_code == 200
    (payload,) = suggestions
    # The caller's column resolves to its name; the sibling workspace's and the
    # other org's IDs stay as they are.
    assert payload["prompt"] == expected
    assert "sibling_workspace_column" not in payload["prompt"]
    assert "other_org_secret_column" not in payload["prompt"]


@pytest.mark.django_db(transaction=True)
def test_async_column_placeholders_resolve_only_in_the_callers_workspace(
    organization, workspace, user
):
    from asgiref.sync import async_to_sync

    from model_hub.views.prompt_template import replace_ids_with_column_name_async

    prompt, expected = _placeholder_prompt(organization, workspace, user)
    replace = async_to_sync(replace_ids_with_column_name_async)

    # Only the caller's workspace column resolves; the sibling workspace's
    # and the other org's IDs stay as they are.
    assert replace(prompt, workspace, organization.id) == expected

    # Without an organization nothing resolves.
    assert replace(prompt, workspace, None) == prompt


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
@pytest.mark.parametrize("v1_requested", [False, True])
@pytest.mark.parametrize(
    "action,data",
    [
        ("generate-prompt", {"statement": "Write a support triage prompt."}),
        (
            "improve-prompt",
            {"existing_prompt": "Hello", "improvement_requirements": "Be concise."},
        ),
    ],
)
def test_prompt_job_starts_quiesced(
    auth_client, settings, monkeypatch, action, data, v1_requested
):
    settings.PROMPT_JOB_DELIVERY_V1 = v1_requested
    charge, submit = Mock(), Mock()
    monkeypatch.setattr(
        "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request", charge
    )
    monkeypatch.setattr("model_hub.views.prompt_template.submit_with_retry", submit)
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_args, **_kw: None)

    response = auth_client.post(
        f"/model-hub/prompt-templates/{action}/", data, format="json"
    )

    assert response.status_code == 503
    assert response.json() == {"code": "prompt_job_unavailable"}
    charge.assert_not_called()
    submit.assert_not_called()


@pytest.mark.django_db
def test_prompt_assistant_helpers_validate_required_fields_before_agent(
    auth_client, monkeypatch
):
    def fail_agent(*_args, **_kwargs):
        raise AssertionError("assistant agent should not be constructed")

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

    for response in (generate_response, improve_response):
        assert response.status_code == 503
        assert response.json() == {"code": "prompt_job_unavailable"}
    assert analyze_response.status_code == 400
    assert variables_response.status_code == 400


@pytest.mark.django_db
def test_prompt_assistant_helpers_surface_entitlement_denial_without_ee(
    auth_client, monkeypatch
):
    from tfc.ee_stub import _ee_stub

    for symbol in (
        "PromptSuggestionGenerator",
        "SyntheticDataAgent",
    ):
        monkeypatch.setattr(
            f"model_hub.views.prompt_template.{symbol}", _ee_stub(symbol)
        )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request", None
    )

    generate_response = auth_client.post(
        "/model-hub/prompt-templates/generate-prompt/",
        {"statement": "Draft a support reply."},
        format="json",
    )
    assert generate_response.status_code == 503
    assert generate_response.json() == {"code": "prompt_job_unavailable"}

    responses = [
        auth_client.post(
            "/model-hub/prompt-templates/analyze-prompt/",
            {"prompt": "Hello {{customer}}", "explanation": "Too vague."},
            format="json",
        ),
        auth_client.post(
            "/model-hub/prompt-templates/generate-variables/",
            {"prompt_name": "Greeting", "variable_names": ["customer"]},
            format="json",
        ),
    ]

    for response in responses:
        assert response.status_code == 402
        assert response.data["status"] is False
        assert response.data["error"]["code"] == "ENTITLEMENT_DENIED"
        assert response.data["upgrade_required"] is True


@pytest.mark.django_db
def test_prompt_assistant_helpers_submit_scoped_payloads(auth_client, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder-key")
    suggestions = []
    generated_variable_payloads = []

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

    monkeypatch.setattr(
        "model_hub.views.prompt_template.PromptSuggestionGenerator",
        FakePromptSuggestionGenerator,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.SyntheticDataAgent", FakeSyntheticDataAgent
    )
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_args, **_kw: None)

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

    assert analyze_response.status_code == 200
    assert variables_response.status_code == 200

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
def test_prompt_sdk_code_accepts_dict_prompt_config_snapshot(
    auth_client, organization, workspace, user
):
    template, _ = _create_prompt_template(
        organization, workspace, user, "Prompt SDK code snapshot contract"
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{template.id}/get-sdk-code/python/"
    )

    assert response.status_code == 200
    code = response.json()["result"]["python"]
    assert f"/model-hub/prompt-templates/{template.id}/run_template/" in code
    assert "YOUR_API_KEY" in code
    assert "gpt-4o-mini" in code


def _select_before_version_save(monkeypatch, *, loaded, selected):
    original_save = PromptVersion.save

    def save(instance, *args, **kwargs):
        if instance.pk == loaded.pk:
            # Select using a separate instance; the request still has the old flag.
            selected.is_default = True
            original_save(selected, update_fields=["is_default"])
        return original_save(instance, *args, **kwargs)

    monkeypatch.setattr(PromptVersion, "save", save)


@pytest.mark.django_db(transaction=True)
def test_run_start_preserves_concurrent_default_selection(
    auth_client, prompt_template, monkeypatch
):
    running = _create_prompt_version(
        prompt_template, "v1", is_default=True, is_draft=False
    )
    selected = _create_prompt_version(prompt_template, "v2", is_draft=False)
    selected.is_default = True
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        lambda *args, **kwargs: None,
    )

    def start_run():
        return auth_client.post(
            f"/model-hub/prompt-templates/{prompt_template.id}/run_template/",
            {
                "version": "v1",
                "is_run": "prompt",
                "variable_names": {"name": ["Grace"]},
            },
            format="json",
        )

    # The request sees v1 as default, then waits on the parent write.
    response = _finish_blocked_write(
        lambda: selected.save(update_fields=["is_default"]), start_run
    )

    assert response.status_code == 200
    running.refresh_from_db()
    selected.refresh_from_db()
    assert running.variable_names == {"name": ["Grace"]}
    assert not running.is_default
    assert selected.is_default


@pytest.mark.django_db
@pytest.mark.parametrize("named", [True, False], ids=["named-draft", "latest-draft"])
def test_draft_edit_preserves_new_default(
    auth_client, prompt_template, monkeypatch, named
):
    _create_prompt_version(prompt_template, "v1", is_default=True)
    draft = _create_prompt_version(prompt_template, "v2")
    _select_before_version_save(monkeypatch, loaded=draft, selected=draft)
    config = _prompt_config("Edited {{name}}")
    payload = {"prompt_config": [config], "variable_names": {"name": ["Grace"]}}
    if named:
        payload["version"] = draft.template_version

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.pk}/run_template/",
        payload,
        format="json",
    )

    assert response.status_code == 200
    draft.refresh_from_db()
    assert draft.prompt_config_snapshot == config
    assert draft.variable_names == {"name": ["Grace"]}
    defaults = PromptVersion.objects.filter(
        original_template=prompt_template, is_default=True
    )
    assert list(defaults.values_list("pk", flat=True)) == [draft.pk]


@pytest.mark.django_db
@pytest.mark.parametrize("named", [True, False], ids=["named-draft", "latest-draft"])
def test_draft_edit_forks_version_committed_after_lookup(
    auth_client, prompt_template, monkeypatch, named
):
    draft = _create_prompt_version(prompt_template, "v1")
    snapshot = draft.prompt_config_snapshot
    config = _prompt_config("Edited {{name}}")
    payload = {"prompt_config": [config], "variable_names": {"name": ["Grace"]}}
    if named:
        # Falling through to editing the latest draft would overwrite this one.
        _create_prompt_version(prompt_template, "v2")
        payload["version"] = draft.template_version

    from_db = PromptVersion.from_db

    def load_then_commit(db, field_names, values):
        loaded = from_db(db, field_names, values)
        if loaded.pk == draft.pk and draft.is_draft:
            assert loaded.is_draft
            draft.is_draft = False
            draft.commit_message = "Keep this snapshot"
            draft.save(update_fields=["is_draft", "commit_message"])
        return loaded

    with monkeypatch.context() as patch:
        patch.setattr(PromptVersion, "from_db", staticmethod(load_then_commit))
        response = auth_client.post(
            f"/model-hub/prompt-templates/{prompt_template.pk}/run_template/",
            payload,
            format="json",
        )

    assert response.status_code == 200, response.content
    draft.refresh_from_db()
    assert not draft.is_draft
    assert draft.commit_message == "Keep this snapshot"
    assert draft.prompt_config_snapshot == snapshot
    assert draft.variable_names == {"name": ["Ada"]}
    fork_name = "v3" if named else "v2"
    assert response.json()["result"]["version"] == fork_name
    fork = PromptVersion.objects.get(
        original_template=prompt_template, template_version=fork_name
    )
    assert fork.is_draft
    assert fork.prompt_config_snapshot == config
    assert fork.variable_names == payload["variable_names"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("named", [True, False], ids=["named-draft", "latest-draft"])
def test_draft_edit_reads_draft_flag_under_version_lock(
    auth_client, prompt_template, named
):
    draft = _create_prompt_version(prompt_template, "v1")
    snapshot = draft.prompt_config_snapshot
    config = _prompt_config("Edited {{name}}")
    payload = {"prompt_config": [config], "variable_names": {"name": ["Grace"]}}
    if named:
        _create_prompt_version(prompt_template, "v2")
        payload["version"] = draft.template_version

    def commit_draft():
        # A plain commit locks only the version row, not its template.
        PromptVersion.objects.filter(pk=draft.pk).update(
            is_draft=False, commit_message="Keep this snapshot"
        )

    def edit_draft():
        return auth_client.post(
            f"/model-hub/prompt-templates/{prompt_template.pk}/run_template/",
            payload,
            format="json",
        )

    # The edit loads v1 as a draft, then waits on the version row. Without the
    # version lock it would wait on its UPDATE and overwrite the commit.
    response = _finish_blocked_write(commit_draft, edit_draft)

    assert response.status_code == 200, response.content
    draft.refresh_from_db()
    assert not draft.is_draft
    assert draft.commit_message == "Keep this snapshot"
    assert draft.prompt_config_snapshot == snapshot
    assert draft.variable_names == {"name": ["Ada"]}
    fork_name = "v3" if named else "v2"
    assert response.json()["result"]["version"] == fork_name
    fork = PromptVersion.objects.get(
        original_template=prompt_template, template_version=fork_name
    )
    assert fork.is_draft
    assert fork.prompt_config_snapshot == config


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("named", [True, False], ids=["named-draft", "latest-draft"])
def test_draft_edit_syncs_graph_after_commit(
    auth_client, prompt_template, monkeypatch, named
):
    draft = _create_prompt_version(prompt_template, "v1")
    calls = []

    def record_sync(version, ptn_ids=None):
        # Graph writes here must not run under the edit's prompt locks.
        calls.append((connection.in_atomic_block, version.pk, version.variable_names))

    monkeypatch.setattr(
        "agent_playground.services.prompt_sync.sync_nodes_for_prompt_version",
        record_sync,
    )
    variables = {"name": ["Grace"], "city": ["Paris"]}
    payload = {
        "prompt_config": [_prompt_config("Hello {{name}} in {{city}}")],
        "variable_names": variables,
    }
    if named:
        payload["version"] = draft.template_version

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.pk}/run_template/",
        payload,
        format="json",
    )

    assert response.status_code == 200, response.content
    assert calls == [(False, draft.pk, variables)]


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
def test_run_result_save_preserves_new_default(auth_client, prompt_template):
    running = _create_prompt_version(
        prompt_template, "v1", is_default=True, is_draft=False
    )
    selected = _create_prompt_version(prompt_template, "v2", is_draft=False)
    _create_prompt_version(prompt_template, "v3", is_draft=False)

    selected.is_default = True
    selected.save(update_fields=["is_default"])

    # Finish the run with the v1 instance loaded before the selection.
    running.output = ["Hello from v1"]
    running.metadata = [{"usage": {"total_tokens": 5}}]
    running.save(update_fields=["output", "is_draft", "updated_at", "metadata"])

    running.refresh_from_db()
    assert running.output == ["Hello from v1"]
    assert running.metadata == [{"usage": {"total_tokens": 5}}]
    assert not running.is_default
    lookup = auth_client.get(
        "/model-hub/prompt-templates/get-template-by-name/",
        {"name": prompt_template.name},
    )
    assert lookup.status_code == 200
    assert lookup.json()["version"] == "v2"
    assert lookup.json()["is_default"] is True


@pytest.mark.django_db(transaction=True)
def test_concurrent_default_selections_keep_last_committed_version(prompt_template):
    from model_hub.services.prompt_service import set_default_prompt_version

    def select_first():
        # The second selector cannot see v1 until this transaction commits.
        first = _create_prompt_version(prompt_template, "v1")
        set_default_prompt_version(template=prompt_template, version_id=first.pk)

    def select_second():
        return _create_prompt_version(prompt_template, "v2", is_default=True).pk

    last_id = _finish_blocked_write(select_first, select_second)

    defaults = PromptVersion.objects.filter(
        original_template=prompt_template, is_default=True
    )
    assert list(defaults.values_list("pk", flat=True)) == [last_id]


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
    assert set_default_response.json()["result"]["id"] == str(version_v2.id)
    assert_documented(
        "post",
        "/model-hub/prompt-templates/{id}/set_default/",
        set_default_response,
    )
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


@pytest.mark.django_db
def test_set_default_by_version_id_reaches_a_version_named_outside_v_number(
    auth_client, organization, workspace, user
):
    template, version_v1 = _create_prompt_template(
        organization, workspace, user, "Prompt default by id contract"
    )
    version_v1.is_default = True
    version_v1.is_draft = False
    version_v1.save(update_fields=["is_default", "is_draft"])
    named = _create_prompt_version(template, "v2.3", is_draft=False)
    path = f"/model-hub/prompt-templates/{template.id}/set_default/"

    # The name check refuses "v2.3"; the version's id reaches it.
    by_name = auth_client.post(path, {"version_name": "v2.3"}, format="json")
    assert by_name.status_code == 400
    by_id = auth_client.post(path, {"version_id": str(named.id)}, format="json")
    assert by_id.status_code == 200, by_id.content

    version_v1.refresh_from_db()
    named.refresh_from_db()
    assert version_v1.is_default is False
    assert named.is_default is True
    defaults = PromptVersion.no_workspace_objects.filter(
        original_template=template, is_default=True
    ).values_list("template_version", flat=True)
    assert list(defaults) == ["v2.3"]


@pytest.mark.django_db
def test_set_default_by_version_id_refuses_another_templates_version(
    auth_client, organization, workspace, user
):
    template, version_v1 = _create_prompt_template(
        organization, workspace, user, "Prompt default by id owner"
    )
    _, foreign = _create_prompt_template(
        organization, workspace, user, "Prompt default by id elsewhere"
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/set_default/",
        {"version_id": str(foreign.id)},
        format="json",
    )

    assert response.status_code == 400
    foreign.refresh_from_db()
    version_v1.refresh_from_db()
    assert foreign.is_default is False
    assert version_v1.is_default is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"version_name": "v1", "version_id": "__version__"},
        {"version_name": "2"},
        {"version_name": "v2.3"},
        {"version_id": "not-a-uuid"},
    ],
)
def test_set_default_needs_exactly_one_valid_version_field(
    auth_client, organization, workspace, user, body
):
    template, version_v1 = _create_prompt_template(
        organization, workspace, user, "Prompt default fields contract"
    )
    version_v1.is_draft = False
    version_v1.save(update_fields=["is_draft"])
    sent = {
        key: str(version_v1.id) if value == "__version__" else value
        for key, value in body.items()
    }

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/set_default/",
        sent,
        format="json",
    )

    assert response.status_code == 400
    version_v1.refresh_from_db()
    assert version_v1.is_default is False


@pytest.mark.django_db
@pytest.mark.parametrize("initial_default", ["v1", "v2", None])
def test_commit_without_default_request_preserves_default(
    auth_client, prompt_template, initial_default
):
    _create_prompt_version(prompt_template, "v1", is_default=initial_default == "v1")
    target = _create_prompt_version(
        prompt_template, "v2", is_default=initial_default == "v2"
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.pk}/commit/",
        {"version_name": "v2", "message": "Commit revised greeting"},
        format="json",
    )

    assert response.status_code == 200
    target.refresh_from_db()
    assert target.commit_message == "Commit revised greeting"
    assert not target.is_draft
    defaults = PromptVersion.no_workspace_objects.filter(
        original_template=prompt_template, is_default=True
    ).values_list("template_version", flat=True)
    assert list(defaults) == ([initial_default] if initial_default else [])


@pytest.mark.django_db(transaction=True)
def test_commit_without_default_request_preserves_concurrent_selection(
    auth_client, prompt_template
):
    _create_prompt_version(prompt_template, "v1", is_default=True)
    target = _create_prompt_version(prompt_template, "v2")
    target.is_default = True

    def commit():
        return auth_client.post(
            f"/model-hub/prompt-templates/{prompt_template.pk}/commit/",
            {"version_name": "v2", "message": "Commit revised greeting"},
            format="json",
        )

    # The commit reads v2 as non-default, then blocks trying to update v2.
    response = _finish_blocked_write(
        lambda: target.save(update_fields=["is_default"]), commit
    )
    assert response.status_code == 200, response.content
    target.refresh_from_db()
    assert not target.is_draft
    assert target.commit_message == "Commit revised greeting"
    defaults = PromptVersion.objects.filter(
        original_template=prompt_template, is_default=True
    )
    assert list(defaults.values_list("pk", flat=True)) == [target.pk]


@pytest.mark.django_db
def test_unrun_prompt_version_refused_before_start(
    auth_client, organization, workspace, user, mocker
):
    template, version = _create_prompt_template(
        organization, workspace, user, "Unrun prompt"
    )
    config = PromptEvalConfig.no_workspace_objects.create(
        name="Quality",
        prompt_template=template,
        eval_template=_create_eval_template(organization, workspace),
        user=user,
        mapping={"text": "name"},
    )
    submit = mocker.patch("model_hub.views.prompt_template.submit_with_retry")
    track = mocker.patch("model_hub.views.prompt_template.track_running_eval_count")
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run-evals-on-multiple-versions/",
        {"version_to_run": ["v1"], "prompt_eval_config_ids": [str(config.id)]},
        format="json",
    )
    assert response.status_code == 400
    assert "Run the prompt" in str(response.data)
    track.assert_not_called()
    submit.assert_not_called()
    version.refresh_from_db()
    assert not version.evaluation_results


@pytest.mark.django_db
@pytest.mark.parametrize("index, expected", [(None, 200), (1, 400), (0, 200), (3, 400)])
def test_partial_workbench_batch(
    auth_client, organization, workspace, user, mocker, index, expected
):
    template, version = _create_prompt_template(
        organization, workspace, user, "Partial prompt"
    )
    version.variable_names = {"name": ["Ada", "Bob", "Eve"]}
    version.metadata = [{"usage": {}}, {"error": "rate limited"}, {"usage": {}}]
    version.output = ["Hello Ada", "rate limited", "Hello Eve"]
    version.save()
    _create_prompt_version(template, "v2")
    config = PromptEvalConfig.no_workspace_objects.create(
        name="Quality",
        prompt_template=template,
        eval_template=_create_eval_template(organization, workspace),
        user=user,
        mapping={"text": "name"},
    )
    submit = mocker.patch("model_hub.views.prompt_template.submit_with_retry")
    mocker.patch("model_hub.views.prompt_template.track_running_eval_count")
    body = {"version_to_run": ["v1", "v2"], "prompt_eval_config_ids": [str(config.id)]}
    if index is not None:
        body["run_index"] = index
    result = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run-evals-on-multiple-versions/",
        body,
        format="json",
    )
    assert result.status_code == expected, result.data
    assert submit.call_count == int(expected == 200)
