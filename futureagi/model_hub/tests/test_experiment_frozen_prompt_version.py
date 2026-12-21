import pytest

from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion


def _prompt_config(text: str) -> dict:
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


def _make_prompt_and_experiment(organization, workspace, user, *, is_draft=False):
    template = PromptTemplate.no_workspace_objects.create(
        name="Frozen prompt test",
        organization=organization,
        workspace=workspace,
        variable_names={"name": ["Ada"]},
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        is_draft=is_draft,
        prompt_config_snapshot=_prompt_config("Original v1 prompt {{name}}"),
        variable_names={"name": ["Ada"]},
        placeholders={},
        evaluation_configs=[],
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Frozen prompt dataset",
        organization=organization,
        workspace=workspace,
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Frozen prompt experiment",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        user=user,
    )
    exp_dataset = ExperimentDatasetTable.no_workspace_objects.create(
        name="Prompt A",
        organization=organization,
        workspace=workspace,
        experiment=experiment,
    )
    epc = ExperimentPromptConfig.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        experiment_dataset=exp_dataset,
        prompt_template=template,
        prompt_version=version,
        name="Prompt A-gpt-4o-mini",
        model="gpt-4o-mini",
        model_display_name="gpt-4o-mini",
        model_config={},
        model_params={},
        configuration={},
        output_format="string",
        order=0,
    )
    return template, version, epc


@pytest.mark.django_db
def test_running_edited_committed_version_forks_draft_and_keeps_experiment_frozen(
    auth_client, organization, workspace, user, monkeypatch
):
    template, v1, epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=False
    )

    submitted = {}

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted["execution_id"] = execution.id
        submitted["version_str"] = version_str

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )

    edited = _prompt_config("Updated prompt text {{name}}")
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "prompt_config": [edited],
            "version": "v1",
            "is_run": "prompt",
        },
        format="json",
    )

    assert response.status_code == 200
    v1.refresh_from_db()
    epc.refresh_from_db()

    # Committed v1 and the pinned experiment snapshot remain untouched.
    assert v1.prompt_config_snapshot == _prompt_config("Original v1 prompt {{name}}")
    assert epc.get_messages() == _prompt_config("Original v1 prompt {{name}}")

    # Edited run executes on a newly forked version, committed as soon as
    # _mark_prompt_run_started marks the run started.
    created_version = response.json()["result"]["created_version"]
    assert created_version == "v2"
    v2 = PromptVersion.no_workspace_objects.get(
        original_template=template, template_version="v2"
    )
    assert v2.is_draft is False
    assert v2.prompt_config_snapshot == edited
    assert submitted["execution_id"] == v2.id
    assert submitted["version_str"] == "v2"


@pytest.mark.django_db
def test_running_unchanged_committed_version_does_not_fork(
    auth_client, organization, workspace, user, monkeypatch
):
    template, v1, _epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=False
    )

    submitted = {}

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted["execution_id"] = execution.id
        submitted["version_str"] = version_str

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "prompt_config": [_prompt_config("Original v1 prompt {{name}}")],
            "version": "v1",
            "is_run": "prompt",
        },
        format="json",
    )

    assert response.status_code == 200
    assert "created_version" not in response.json()["result"]
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )
    assert submitted["execution_id"] == v1.id
    assert submitted["version_str"] == "v1"


@pytest.mark.django_db
def test_running_edited_draft_version_updates_draft_in_place(
    auth_client, organization, workspace, user, monkeypatch
):
    template, v1, _epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=True
    )

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        lambda *_args, **_kwargs: None,
    )

    edited = _prompt_config("Edited draft prompt {{name}}")
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "prompt_config": [edited],
            "version": "v1",
            "is_run": "prompt",
        },
        format="json",
    )

    assert response.status_code == 200
    v1.refresh_from_db()
    assert v1.prompt_config_snapshot == edited
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )


@pytest.mark.django_db
def test_running_edited_committed_version_with_api_key_updates_in_place(
    auth_client, organization, workspace, user, monkeypatch
):
    template, v1, _epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=False
    )

    submitted = {}

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted["execution_id"] = execution.id
        submitted["version_str"] = version_str

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )

    edited = _prompt_config("SDK updated prompt {{name}}")
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "prompt_config": [edited],
            "version": "v1",
            "is_run": "prompt",
        },
        format="json",
        HTTP_X_API_KEY="synthetic-sdk-key",
    )

    assert response.status_code == 200
    assert "created_version" not in response.json()["result"]
    v1.refresh_from_db()
    assert v1.prompt_config_snapshot == edited
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )
    assert submitted["execution_id"] == v1.id
    assert submitted["version_str"] == "v1"
