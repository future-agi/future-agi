"""Saving a prompt draft must not start a prompt run.

Released SDKs send ``is_run="draft"`` when they only save a draft. A non-empty
string is truthy, so the serializer and view must parse ``is_run`` strictly
instead of treating any truthy value as a run request.
"""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.serializers.prompt_requests import PromptRunRequestSerializer
from model_hub.views import prompt_template as prompt_views

API_KEY_HEADER = {"HTTP_X_API_KEY": "synthetic-api-key"}

# Distinct, nonempty values so a save that ignores the request, or one that
# clears fields it should leave alone, cannot match the model defaults.
SEEDED_EVAL_CONFIGS = [{"id": "synthetic-eval-seeded", "name": "seeded check"}]
SAVED_EVAL_CONFIGS = [{"id": "synthetic-eval-saved", "name": "saved check"}]
SEEDED_OUTPUT = [{"output": "earlier result"}]
SEEDED_METADATA = {"usage": {"total_tokens": 7}}


def _prompt_config(text="Hello {{name}}"):
    return {
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": text}],
            }
        ],
        "configuration": {
            "model": "gpt-4o-mini",
            "model_detail": {"type": "chat"},
            "template_format": "mustache",
        },
    }


@pytest.fixture
def execution_hooks(monkeypatch):
    hooks = SimpleNamespace(
        submit=Mock(),
        executor=Mock(),
        run=Mock(),
        track=Mock(),
        usage=Mock(),
        model=Mock(),
    )
    monkeypatch.setattr(prompt_views, "submit_with_retry", hooks.submit)
    monkeypatch.setattr(prompt_views, "_PROMPT_TEMPLATE_EXECUTOR", hooks.executor)
    monkeypatch.setattr(prompt_views.PromptTemplateViewSet, "run", hooks.run)
    monkeypatch.setattr(prompt_views, "track_mixpanel_event", hooks.track)
    monkeypatch.setattr(prompt_views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(
        prompt_views, "log_and_deduct_cost_for_api_request", hooks.usage
    )
    monkeypatch.setattr(prompt_views, "RunPrompt", hooks.model)
    return hooks


@pytest.fixture
def template(organization, workspace, user):
    return PromptTemplate.no_workspace_objects.create(
        name="Prompt draft save contract",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )


@pytest.fixture
def draft_version(template):
    return PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=_prompt_config("Hello"),
        variable_names={},
        evaluation_configs=deepcopy(SEEDED_EVAL_CONFIGS),
        output=deepcopy(SEEDED_OUTPUT),
        metadata=deepcopy(SEEDED_METADATA),
        is_draft=True,
    )


@pytest.fixture
def draft_payload():
    return {
        "is_run": "draft",
        "prompt_config": [_prompt_config()],
        "variable_names": {"name": ["Ada"]},
        "evaluation_configs": deepcopy(SAVED_EVAL_CONFIGS),
        "placeholders": {"context": [{"type": "text", "message": "Saved context"}]},
    }


def _post_run_template(client, template, payload):
    return client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        payload,
        format="json",
        **API_KEY_HEADER,
    )


def _assert_saved(version, payload, *, is_draft=True):
    version.refresh_from_db()
    assert version.prompt_config_snapshot == payload["prompt_config"][0]
    assert version.variable_names == payload["variable_names"]
    assert version.placeholders == payload["placeholders"]
    assert version.evaluation_configs == payload["evaluation_configs"]
    assert version.is_draft is is_draft
    template = version.original_template
    template.refresh_from_db()
    assert template.variable_names == payload["variable_names"]
    assert template.placeholders == payload["placeholders"]


def _assert_not_run(hooks):
    hooks.submit.assert_not_called()
    hooks.executor.submit.assert_not_called()
    hooks.run.assert_not_called()
    hooks.track.assert_not_called()
    hooks.usage.assert_not_called()
    hooks.model.assert_not_called()


@pytest.mark.parametrize(
    "value, expected",
    [
        (True, True),
        ("true", True),
        ("prompt", "prompt"),
        (" Prompt ", "prompt"),
        ("eval", "eval"),
        ("evaluation", "evaluation"),
        ("draft", False),
        ("DRAFT", False),
        (False, False),
        ("false", False),
        ("", False),
        (None, False),
        (1, False),
        ("save", False),
    ],
)
def test_requested_run_only_accepts_explicit_run_values(value, expected):
    assert prompt_views._requested_run(value) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        ("draft", False),
        ("DRAFT", False),
        ("false", False),
        ("", False),
        ("true", "prompt"),
        (" Prompt ", "prompt"),
        ("evaluation", "evaluation"),
    ],
)
def test_prompt_run_request_serializer_accepts_draft_and_string_modes(value, expected):
    serializer = PromptRunRequestSerializer(data={"version": "v1", "is_run": value})
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["is_run"] == expected


@pytest.mark.django_db
@pytest.mark.parametrize("is_run", ["draft", False], ids=["draft", "false"])
def test_save_version_persists_draft_without_running(
    auth_client, draft_version, draft_payload, execution_hooks, is_run
):
    draft_payload.update(version=draft_version.template_version, is_run=is_run)
    original_output = deepcopy(draft_version.output)
    original_metadata = deepcopy(draft_version.metadata)

    response = _post_run_template(
        auth_client, draft_version.original_template, draft_payload
    )

    assert response.status_code == 200, response.content
    _assert_saved(draft_version, draft_payload)
    _assert_not_run(execution_hooks)
    assert draft_version.output == original_output
    assert draft_version.metadata == original_metadata


@pytest.mark.django_db
def test_save_without_version_updates_latest_draft_without_running(
    auth_client, template, draft_version, draft_payload, execution_hooks
):
    original_config = deepcopy(draft_version.prompt_config_snapshot)
    draft_version.is_draft = False
    draft_version.save(update_fields=["is_draft"])
    latest = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        prompt_config_snapshot=deepcopy(original_config),
        variable_names={},
        evaluation_configs=deepcopy(SEEDED_EVAL_CONFIGS),
        output=deepcopy(SEEDED_OUTPUT),
        metadata=deepcopy(SEEDED_METADATA),
        is_draft=True,
    )
    original_output = deepcopy(latest.output)
    original_metadata = deepcopy(latest.metadata)

    response = _post_run_template(auth_client, template, draft_payload)

    assert response.status_code == 200, response.content
    assert response.json()["result"]["version"] == latest.template_version
    _assert_saved(latest, draft_payload)
    _assert_not_run(execution_hooks)
    assert latest.output == original_output
    assert latest.metadata == original_metadata
    draft_version.refresh_from_db()
    assert draft_version.prompt_config_snapshot == original_config
    assert draft_version.variable_names == {}
    assert draft_version.is_draft is False
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 2
    )


@pytest.mark.django_db
@pytest.mark.parametrize("is_run", ["prompt", True], ids=["prompt", "true"])
def test_run_version_still_submits_once(
    auth_client, draft_version, draft_payload, execution_hooks, is_run
):
    draft_payload.update(version=draft_version.template_version, is_run=is_run)

    response = _post_run_template(
        auth_client, draft_version.original_template, draft_payload
    )

    assert response.status_code == 200, response.content
    _assert_saved(draft_version, draft_payload, is_draft=False)
    execution_hooks.submit.assert_called_once()
    args = execution_hooks.submit.call_args.args
    assert args[1] is execution_hooks.run
    assert args[2].id == draft_version.original_template_id
    assert args[3].id == draft_version.id
    assert args[5] == draft_version.template_version
    assert args[6] == "prompt"
    execution_hooks.track.assert_called_once_with(
        prompt_views.MixpanelEvents.SDK_PROMPT_RUN.value, {}
    )
    execution_hooks.run.assert_not_called()
    execution_hooks.usage.assert_not_called()
    execution_hooks.model.assert_not_called()


def _version_state(version):
    version.refresh_from_db()
    return {
        "prompt_config_snapshot": deepcopy(version.prompt_config_snapshot),
        "variable_names": deepcopy(version.variable_names),
        "evaluation_configs": deepcopy(version.evaluation_configs),
        "placeholders": deepcopy(version.placeholders),
        "output": deepcopy(version.output),
        "metadata": deepcopy(version.metadata),
        "is_draft": version.is_draft,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("is_run", ["draft", False], ids=["draft", "false"])
def test_save_to_named_committed_version_leaves_newer_draft_untouched(
    auth_client, template, draft_version, draft_payload, execution_hooks, is_run
):
    draft_version.is_draft = False
    draft_version.save(update_fields=["is_draft"])
    newer_draft = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        prompt_config_snapshot=_prompt_config("Newer draft"),
        variable_names={"topic": ["tides"]},
        evaluation_configs=deepcopy(SEEDED_EVAL_CONFIGS),
        placeholders={"context": [{"role": "user", "content": "Newer context"}]},
        output=deepcopy(SEEDED_OUTPUT),
        metadata=deepcopy(SEEDED_METADATA),
        is_draft=True,
    )
    committed_before = _version_state(draft_version)
    newer_draft_before = _version_state(newer_draft)
    draft_payload.update(version=draft_version.template_version, is_run=is_run)

    response = _post_run_template(auth_client, template, draft_payload)

    assert response.status_code == 400, response.content
    # The draft guard rejected the save, not the view's generic error handler.
    assert (
        prompt_views.get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
        in response.content.decode()
    )
    assert _version_state(newer_draft) == newer_draft_before
    assert _version_state(draft_version) == committed_before
    assert (
        PromptVersion.no_workspace_objects.filter(original_template=template).count()
        == 2
    )
    _assert_not_run(execution_hooks)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "payload, expected",
    [
        (
            {"prompt_config": [_prompt_config("Edited {{name}}")]},
            {
                "prompt_config_snapshot": _prompt_config("Edited {{name}}"),
                "variable_names": {"name": ["Grace"]},
                "evaluation_configs": SEEDED_EVAL_CONFIGS,
            },
        ),
        (
            {"variable_names": {"name": ["Lin"]}},
            {
                "prompt_config_snapshot": _prompt_config("Seeded {{name}}"),
                "variable_names": {"name": ["Lin"]},
                "evaluation_configs": SEEDED_EVAL_CONFIGS,
            },
        ),
        (
            {"variable_names": {}, "evaluation_configs": []},
            {
                "prompt_config_snapshot": _prompt_config("Seeded {{name}}"),
                "variable_names": {},
                "evaluation_configs": [],
            },
        ),
    ],
    ids=["prompt-only", "variables-only", "explicit-clear"],
)
def test_partial_draft_save_keeps_omitted_fields(
    auth_client, template, execution_hooks, payload, expected
):
    draft = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=_prompt_config("Seeded {{name}}"),
        variable_names={"name": ["Grace"]},
        evaluation_configs=deepcopy(SEEDED_EVAL_CONFIGS),
        output=deepcopy(SEEDED_OUTPUT),
        metadata=deepcopy(SEEDED_METADATA),
        is_draft=True,
    )
    request_payload = {"version": "v1", "is_run": "draft", **deepcopy(payload)}

    response = _post_run_template(auth_client, template, request_payload)

    assert response.status_code == 200, response.content
    draft.refresh_from_db()
    assert draft.prompt_config_snapshot == expected["prompt_config_snapshot"]
    assert draft.variable_names == expected["variable_names"]
    assert draft.evaluation_configs == expected["evaluation_configs"]
    assert draft.output == SEEDED_OUTPUT
    assert draft.metadata == SEEDED_METADATA
    assert draft.is_draft is True
    _assert_not_run(execution_hooks)


def _compare_versions(client, template, is_run):
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        prompt_config_snapshot=_prompt_config("Hello again"),
        variable_names={},
        is_draft=True,
    )
    return client.post(
        f"/model-hub/prompt-templates/{template.id}/compare-versions/",
        {"versions": ["v1", "v2"], "is_run": is_run},
        format="json",
    )


@pytest.mark.django_db
@pytest.mark.parametrize("is_run", ["draft", False], ids=["draft", "false"])
def test_compare_versions_without_run_request_does_not_run(
    auth_client, template, draft_version, execution_hooks, is_run
):
    response = _compare_versions(auth_client, template, is_run)

    assert response.status_code == 200, response.content
    assert len(response.json()["result"]["data"]) == 2
    _assert_not_run(execution_hooks)


@pytest.mark.django_db
def test_compare_versions_with_boolean_true_runs_each_version(
    auth_client, template, draft_version, execution_hooks
):
    response = _compare_versions(auth_client, template, True)

    assert response.status_code == 200, response.content
    assert len(response.json()["result"]["data"]) == 2
    assert execution_hooks.executor.submit.call_count == 2
    execution_hooks.submit.assert_not_called()
    execution_hooks.run.assert_not_called()
