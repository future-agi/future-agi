from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.cache import cache

from accounts.models import OrgApiKey
from analytics.utils import MixpanelEvents
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)
from model_hub.models.prompt_label import (
    LabelTypeChoices,
    PromptLabel,
    PromptLabelHead,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_actor import acting_as
from model_hub.utils.run_prompt_errors import RunPromptValidationError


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
        dataset=dataset,
        user=user,
    )
    exp_dataset = ExperimentDatasetTable.no_workspace_objects.create(
        name="Prompt A",
        experiment=experiment,
    )
    epc = ExperimentPromptConfig.no_workspace_objects.create(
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
def test_running_edited_committed_version_with_api_key_forks_and_keeps_committed_frozen(
    auth_client, organization, workspace, user, monkeypatch
):
    template, v1, epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=False
    )
    v1.is_default = True
    v1.placeholders = {"context": [{"type": "text", "message": "v1 context"}]}
    v1.evaluation_configs = [{"id": "eval-1"}]
    v1.output = ["Original output"]
    v1.metadata = [{"usage": {"total_tokens": 5}}]
    v1.save(
        update_fields=[
            "is_default",
            "placeholders",
            "evaluation_configs",
            "output",
            "metadata",
        ]
    )
    prod_label, _ = PromptLabel.no_workspace_objects.get_or_create(
        name="Production",
        organization=None,
        type=LabelTypeChoices.SYSTEM.value,
        defaults={"workspace": None},
    )
    with acting_as(user):
        v1.add_label(prod_label)

    versions = PromptVersion.no_workspace_objects.filter(original_template=template)
    original_v1 = versions.values().get(pk=v1.pk)

    submitted = {}

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted["execution_id"] = execution.id
        submitted["version_str"] = version_str

    track = Mock()
    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_mixpanel_properties",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_mixpanel_event",
        track,
    )

    edited = _prompt_config("SDK updated prompt {{name}}")
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "prompt_config": [edited],
            "variable_names": {"name": ["Grace"]},
            "version": "v1",
            "is_run": "prompt",
        },
        format="json",
        HTTP_X_API_KEY="synthetic-sdk-key",
    )

    assert response.status_code == 200
    assert versions.values().get(pk=v1.pk) == original_v1
    epc.refresh_from_db()
    assert epc.get_messages() == _prompt_config("Original v1 prompt {{name}}")
    head = PromptLabelHead.objects.get(template=template, label=prod_label)
    assert head.version_id == v1.pk

    result = response.json()["result"]
    assert result["created_version"] == "v2"
    v2 = versions.get(template_version="v2")
    assert v2.is_draft is False
    assert v2.is_default is False
    assert v2.prompt_config_snapshot == edited
    assert v2.variable_names == {"name": ["Grace"]}
    assert v2.placeholders == {"context": [{"type": "text", "message": "v1 context"}]}
    assert v2.evaluation_configs == [{"id": "eval-1"}]
    assert versions.count() == 2
    assert submitted["execution_id"] == v2.id
    assert submitted["version_str"] == "v2"
    track.assert_called_once_with(MixpanelEvents.SDK_PROMPT_RUN.value, {})


@pytest.mark.django_db
@pytest.mark.parametrize(
    "send_same_config,use_api_key,set_is_sdk",
    [
        (False, True, False),
        (True, True, False),
        (False, False, True),
    ],
    ids=["omitted-config-api-key", "unchanged-config-api-key", "is-sdk-body-flag"],
)
def test_repeated_pinned_sdk_runs_save_inputs_without_forking_or_editing_the_prompt(
    auth_client,
    organization,
    workspace,
    user,
    monkeypatch,
    send_same_config,
    use_api_key,
    set_is_sdk,
):
    template, v1, epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=False
    )
    original_snapshot = _prompt_config("Original v1 prompt {{name}}")
    original_placeholders = {"context": [{"type": "text", "message": "v1 context"}]}
    original_eval_configs = [{"id": "eval-1"}]
    template.placeholders = original_placeholders
    template.save(update_fields=["placeholders"])
    v1.is_default = True
    v1.placeholders = original_placeholders
    v1.evaluation_configs = original_eval_configs
    v1.save(update_fields=["is_default", "placeholders", "evaluation_configs"])
    prod_label, _ = PromptLabel.no_workspace_objects.get_or_create(
        name="Production",
        organization=None,
        type=LabelTypeChoices.SYSTEM.value,
        defaults={"workspace": None},
    )
    with acting_as(user):
        v1.add_label(prod_label)

    versions = PromptVersion.no_workspace_objects.filter(original_template=template)
    submitted_calls = []

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted_calls.append(
            {
                "execution_id": execution.id,
                "version_str": version_str,
                "variable_names": execution.variable_names,
                "placeholders": execution.placeholders,
                "evaluation_configs": execution.evaluation_configs,
            }
        )

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_mixpanel_properties",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_mixpanel_event",
        Mock(),
    )

    headers = {"HTTP_X_API_KEY": "synthetic-sdk-key"} if use_api_key else {}
    runtime_requests = [
        {"variable_names": {"name": ["Bob"]}},
        {"variable_names": {"name": ["Carol"]}},
        {
            "variable_names": {"name": ["Dave"]},
            "placeholders": {
                "notes": [{"type": "text", "message": "Runtime note"}],
            },
            "evaluation_configs": [{"id": "eval-runtime"}],
        },
    ]

    for extra in runtime_requests:
        payload = {
            "name": template.name,
            "version": "v1",
            "is_run": "prompt",
            **extra,
        }
        if send_same_config:
            payload["prompt_config"] = [original_snapshot]
        if set_is_sdk:
            payload["is_sdk"] = True

        response = auth_client.post(
            f"/model-hub/prompt-templates/{template.id}/run_template/",
            payload,
            format="json",
            **headers,
        )

        assert response.status_code == 200
        result = response.json()["result"]
        assert "created_version" not in result
        assert result["variable_names"] == extra["variable_names"]
        assert versions.count() == 1

    assert len(submitted_calls) == 3
    assert [c["version_str"] for c in submitted_calls] == ["v1", "v1", "v1"]
    assert [c["execution_id"] for c in submitted_calls] == [v1.id, v1.id, v1.id]
    assert [c["variable_names"] for c in submitted_calls] == [
        {"name": ["Bob"]},
        {"name": ["Carol"]},
        {"name": ["Dave"]},
    ]
    assert submitted_calls[2]["placeholders"] == {
        "notes": [{"type": "text", "message": "Runtime note"}]
    }
    assert submitted_calls[2]["evaluation_configs"] == [{"id": "eval-runtime"}]

    v1.refresh_from_db()
    template.refresh_from_db()
    epc.refresh_from_db()
    assert v1.prompt_config_snapshot == original_snapshot
    assert v1.variable_names == runtime_requests[-1]["variable_names"]
    assert v1.placeholders == original_placeholders
    assert v1.evaluation_configs == original_eval_configs
    assert v1.is_default is True
    assert template.variable_names == runtime_requests[-1]["variable_names"]
    assert template.placeholders == original_placeholders
    assert epc.get_messages() == original_snapshot
    head = PromptLabelHead.objects.get(template=template, label=prod_label)
    assert head.version_id == v1.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "stored_names,sent_names,expected_status,expected_error",
    [
        (["Ada", "Grace", "Lin"], ["Bob"], "completed", None),
        (["Ada"], ["Bob", "Carol"], "partial", "Invalid second row"),
    ],
    ids=["three-rows-to-one", "one-row-to-two-with-second-row-failure"],
)
def test_api_key_run_status_uses_the_rows_that_finished(
    api_client,
    organization,
    workspace,
    user,
    monkeypatch,
    stored_names,
    sent_names,
    expected_status,
    expected_error,
):
    template, v1, _epc = _make_prompt_and_experiment(organization, workspace, user)
    template.variable_names = v1.variable_names = {"name": stored_names}
    template.save(update_fields=["variable_names"])
    v1.save(update_fields=["variable_names"])
    secret = f"sk-{uuid4().hex}"
    key = OrgApiKey.no_workspace_objects.create(
        name="Prompt run test",
        api_key=f"ak-{uuid4().hex}",
        secret_key=secret,
        type="user",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    api_client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)

    # Run the worker inside the request, including its row saves and cache cleanup.
    view = "model_hub.views.prompt_template."
    model = Mock(
        side_effect=[
            ("Hello Bob", {"metadata": {"usage": {"total_tokens": 1}}}),
            RunPromptValidationError("Invalid second row"),
        ]
    )
    monkeypatch.setattr(view + "RunPrompt.litellm_response", model)
    monkeypatch.setattr(
        view + "submit_with_retry",
        lambda _pool, func, *args, **kwargs: func(*args, **kwargs),
    )
    monkeypatch.setattr(view + "close_old_connections", Mock())
    monkeypatch.setattr(view + "get_websocket_manager", Mock(return_value=Mock()))
    monkeypatch.setattr(view + "log_and_deduct_cost_for_api_request", Mock())
    monkeypatch.setattr(view + "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(view + "track_mixpanel_event", Mock())

    url = f"/model-hub/prompt-templates/{template.id}"
    sent = {"name": sent_names}
    response = api_client.post(
        f"{url}/run_template/",
        {"version": "v1", "is_run": "prompt", "variable_names": sent},
        format="json",
    )
    assert response.status_code == 200, response.content
    assert "created_version" not in response.json()["result"]
    assert model.call_count == len(sent_names)
    expected_output = ["Hello Bob"]
    if expected_error:
        expected_output.append(expected_error)

    def check_status():
        poll = api_client.get(f"{url}/get-run-status/", {"template_version": "v1"})
        assert poll.status_code == 200, poll.content
        result = poll.json()["result"]
        assert result["status"] == expected_status
        assert result["error_message"] == expected_error
        assert result["executions_result"]["output"] == expected_output
        assert result["executions_result"]["variable_names"] == sent

    check_status()
    if expected_error:
        # The second row must still be counted after the cached run error expires.
        cache.delete(f"prompt_template_{template.id}_v1_run_error")
        check_status()

    template.refresh_from_db()
    v1.refresh_from_db()
    assert template.variable_names == v1.variable_names == sent
    assert v1.output == expected_output
    assert v1.prompt_config_snapshot == _prompt_config("Original v1 prompt {{name}}")
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )


@pytest.mark.django_db
@pytest.mark.parametrize("second_name", ["Grace", "Lin"])
def test_repeated_sdk_prompt_edits_reuse_one_fork_across_inputs(
    auth_client, organization, workspace, user, monkeypatch, second_name
):
    template, v1, _epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=False
    )
    versions = PromptVersion.no_workspace_objects.filter(original_template=template)
    original_v1 = versions.values().get(pk=v1.pk)

    submitted_calls = []

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted_calls.append((execution.id, version_str))

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_mixpanel_properties",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_mixpanel_event",
        Mock(),
    )

    edited = _prompt_config("SDK mutated prompt {{name}}")
    payload = {
        "name": template.name,
        "prompt_config": [edited],
        "variable_names": {"name": ["Grace"]},
        "version": "v1",
        "is_run": "prompt",
    }

    first = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        payload,
        format="json",
        HTTP_X_API_KEY="synthetic-sdk-key",
    )
    payload["variable_names"] = {"name": [second_name]}
    second = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        payload,
        format="json",
        HTTP_X_API_KEY="synthetic-sdk-key",
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["result"]["created_version"] == "v2"
    assert second.json()["result"]["created_version"] == "v2"
    assert versions.count() == 2
    assert versions.values().get(pk=v1.pk) == original_v1
    v2 = versions.get(template_version="v2")
    assert v2.variable_names == payload["variable_names"]
    assert v2.prompt_config_snapshot == edited
    assert submitted_calls == [(v2.id, "v2"), (v2.id, "v2")]

    # Once a fork carries a label, do not reuse it for future mutating runs.
    staging_label, _ = PromptLabel.no_workspace_objects.get_or_create(
        name="Staging",
        organization=None,
        type=LabelTypeChoices.SYSTEM.value,
        defaults={"workspace": None},
    )
    with acting_as(user):
        v2.add_label(staging_label)

    third = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        payload,
        format="json",
        HTTP_X_API_KEY="synthetic-sdk-key",
    )
    assert third.status_code == 200
    assert third.json()["result"]["created_version"] == "v3"
    assert versions.count() == 3


@pytest.mark.django_db
@pytest.mark.parametrize(
    "use_api_key,protected_fields",
    [
        (False, {"commit_message": None}),
        (True, {"commit_message": "Saved by the author"}),
        (True, {"commit_message": ""}),
        (True, {"commit_message": None, "evaluation_results": {"quality": {}}}),
        (True, {"commit_message": None, "is_default": True}),
    ],
    ids=["ui", "manual-commit", "blank-commit", "saved-scores", "default"],
)
def test_prompt_edit_leaves_matching_saved_version_alone(
    auth_client,
    organization,
    workspace,
    user,
    monkeypatch,
    use_api_key,
    protected_fields,
):
    template, _v1, _epc = _make_prompt_and_experiment(organization, workspace, user)
    edited = _prompt_config("Edited prompt {{name}}")
    versions = PromptVersion.no_workspace_objects.filter(original_template=template)
    saved = versions.create(
        original_template=template,
        template_version="v2",
        is_draft=False,
        prompt_config_snapshot=edited,
        variable_names={"name": ["Ada"]},
        output=["Previous answer"],
        **protected_fields,
    )
    before = versions.values().get(pk=saved.pk)
    view = "model_hub.views.prompt_template."
    monkeypatch.setattr(view + "submit_with_retry", Mock())
    monkeypatch.setattr(view + "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(view + "track_mixpanel_event", Mock())
    headers = {"HTTP_X_API_KEY": "synthetic-sdk-key"} if use_api_key else {}
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {"version": "v1", "is_run": "prompt", "prompt_config": [edited]},
        format="json",
        **headers,
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["created_version"] == "v3"
    assert versions.values().get(pk=saved.pk) == before


@pytest.mark.django_db
def test_ui_run_on_committed_version_with_runtime_placeholders_and_evals_does_not_fork(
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

    new_placeholders = {"notes": [{"type": "text", "message": "UI runtime note"}]}
    new_evals = [{"id": "eval-ui"}]
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "version": "v1",
            "is_run": "prompt",
            "placeholders": new_placeholders,
            "evaluation_configs": new_evals,
        },
        format="json",
    )

    assert response.status_code == 200
    assert "created_version" not in response.json()["result"]
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )
    v1.refresh_from_db()
    assert v1.placeholders == new_placeholders
    assert v1.evaluation_configs == new_evals
    assert submitted["execution_id"] == v1.id
    assert submitted["version_str"] == "v1"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "extra_payload",
    [
        {},
        {
            "prompt_config": [_prompt_config("Original v1 prompt {{name}}")],
            "variable_names": {"name": ["Ada"]},
            "placeholders": {},
            "evaluation_configs": [],
        },
    ],
    ids=["minimal-payload", "identical-payload"],
)
def test_running_unchanged_committed_version_with_api_key_does_not_fork(
    auth_client, organization, workspace, user, monkeypatch, extra_payload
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
    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_mixpanel_properties",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_mixpanel_event",
        Mock(),
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "version": "v1",
            "is_run": "prompt",
            **extra_payload,
        },
        format="json",
        HTTP_X_API_KEY="synthetic-sdk-key",
    )

    assert response.status_code == 200
    assert "created_version" not in response.json()["result"]
    v1.refresh_from_db()
    assert v1.prompt_config_snapshot == _prompt_config("Original v1 prompt {{name}}")
    assert v1.variable_names == {"name": ["Ada"]}
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )
    assert submitted["execution_id"] == v1.id
    assert submitted["version_str"] == "v1"


@pytest.mark.django_db
def test_running_edited_draft_version_with_api_key_updates_draft_in_place(
    auth_client, organization, workspace, user, monkeypatch
):
    template, v1, _epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=True
    )

    submitted = {}

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted["execution_id"] = execution.id
        submitted["version_str"] = version_str

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_mixpanel_properties",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_mixpanel_event",
        Mock(),
    )

    edited = _prompt_config("SDK edited draft prompt {{name}}")
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "name": template.name,
            "prompt_config": [edited],
            "variable_names": {"name": ["Grace"]},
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
    assert v1.variable_names == {"name": ["Grace"]}
    assert v1.is_draft is False
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 1
    )
    assert submitted["execution_id"] == v1.id
    assert submitted["version_str"] == "v1"


@pytest.mark.django_db
def test_running_draft_committed_after_lookup_with_api_key_forks(
    auth_client, organization, workspace, user, monkeypatch
):
    template, draft, _epc = _make_prompt_and_experiment(
        organization, workspace, user, is_draft=True
    )
    original_snapshot = _prompt_config("Original v1 prompt {{name}}")
    edited = _prompt_config("Racing SDK prompt {{name}}")

    submitted = {}

    def fake_submit(_executor, _func, _tpl, execution, _org_id, version_str, *_args):
        submitted["execution_id"] = execution.id
        submitted["version_str"] = version_str

    from_db = PromptVersion.from_db

    def load_then_commit(db, field_names, values):
        loaded = from_db(db, field_names, values)
        if loaded.pk == draft.pk and draft.is_draft:
            assert loaded.is_draft
            draft.is_draft = False
            draft.commit_message = "Committed before run lock"
            draft.save(update_fields=["is_draft", "commit_message"])
        return loaded

    monkeypatch.setattr(
        "model_hub.views.prompt_template.submit_with_retry",
        fake_submit,
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.get_mixpanel_properties",
        Mock(return_value={}),
    )
    monkeypatch.setattr(
        "model_hub.views.prompt_template.track_mixpanel_event",
        Mock(),
    )

    with monkeypatch.context() as patch_ctx:
        patch_ctx.setattr(PromptVersion, "from_db", staticmethod(load_then_commit))
        response = auth_client.post(
            f"/model-hub/prompt-templates/{template.id}/run_template/",
            {
                "name": template.name,
                "prompt_config": [edited],
                "variable_names": {"name": ["Grace"]},
                "version": "v1",
                "is_run": "prompt",
            },
            format="json",
            HTTP_X_API_KEY="synthetic-sdk-key",
        )

    assert response.status_code == 200
    draft.refresh_from_db()
    assert draft.is_draft is False
    assert draft.commit_message == "Committed before run lock"
    assert draft.prompt_config_snapshot == original_snapshot
    assert draft.variable_names == {"name": ["Ada"]}
    assert response.json()["result"]["created_version"] == "v2"
    v2 = PromptVersion.no_workspace_objects.get(
        original_template=template, template_version="v2"
    )
    assert v2.prompt_config_snapshot == edited
    assert v2.variable_names == {"name": ["Grace"]}
    assert submitted["execution_id"] == v2.id
    assert submitted["version_str"] == "v2"
