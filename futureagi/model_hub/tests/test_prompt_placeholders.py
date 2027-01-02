import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_placeholder import parse_placeholder_bindings
from model_hub.services.prompt_service import create_prompt_template
from model_hub.utils.run_prompt_errors import SAFE_PROMPT_RUN_GENERIC_ERROR
from model_hub.views import prompt_template as prompt_views
from workspace_config.adapters.prompts import PromptsAdapter
from workspace_config.types import ApplyCtx, CurrentResource


def _invalid_placeholders():
    for top in (
        False,
        0,
        "private-value",
        ["private-value"],
        [["private-binding", [False]]],
    ):
        yield top, "Nonempty placeholders must be an object"
    for value in (None, False, 0, "private-value", {"type": "text"}):
        yield {"private-binding": value}, "Each placeholder binding must be a list"
    for item in ("private-value", 0):
        yield {"private-binding": [item]}, "Each placeholder message must be an object"
    for item in ({}, {"type": "private-value"}, {"type": []}):
        yield {"private-binding": [item]}, "Invalid message type"
    for item in (
        {"type": "text"},
        {"type": "text", "message": ""},
        {"type": "text", "message": ["private-value"]},
    ):
        yield {"private-binding": [item]}, "Message content is required for text type"
    for item in (
        {"type": "audio_url", "file_name": "clip"},
        {"type": "pdf_url", "file_url": "private-value"},
        {"type": "image_url", "file_url": "", "file_name": "photo"},
        {"type": "pdf_url", "file_url": True, "file_name": "doc"},
        {"type": "image_url", "file_url": "private-value", "file_name": 3},
    ):
        yield (
            {"private-binding": [item]},
            "Media file_url and file_name must be nonempty strings",
        )
    item = {"type": "audio_url", "file_url": "a", "file_name": "clip", "message": 1}
    yield {"private-binding": [item]}, "Media message must be a string or null"


@pytest.mark.parametrize("bindings", [None, "", {}, [], {"a": [], "b": "", "c": {}}])
def test_empty_bindings_generate_no_worker_messages(bindings):
    assert parse_placeholder_bindings(bindings) == []


@pytest.mark.django_db
@pytest.mark.parametrize("bindings,reason", _invalid_placeholders())
def test_invalid_placeholders_return_400_before_save_or_submit(
    auth_client, prompt_version, bindings, reason, monkeypatch
):
    template = prompt_version.original_template
    prompt_version.is_draft = True
    prompt_version.placeholders = {"private-binding": [False]}
    prompt_version.save(update_fields=["is_draft", "placeholders"])
    submit = Mock()
    logger = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    monkeypatch.setattr(prompt_views, "logger", logger)

    def stored_rows():
        return (
            PromptTemplate.no_workspace_objects.values().get(pk=template.pk),
            list(template.collaborators.values_list("pk", flat=True)),
            list(
                PromptVersion.no_workspace_objects.filter(
                    original_template=template
                ).values()
            ),
        )

    before = stored_rows()
    for is_run in (False, "prompt"):
        response = auth_client.post(
            f"/model-hub/prompt-templates/{template.id}/run_template/",
            {
                "version": prompt_version.template_version,
                "is_run": is_run,
                "variable_names": {"changed": [1]},
                "prompt_config": [{"messages": [{"role": "user", "content": "new"}]}],
                "placeholders": bindings,
            },
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["details"] == {"placeholders": [reason]}
        assert b"private-binding" not in response.content
        assert b"private-value" not in response.content
        logger.warning.assert_called_once_with(
            "Invalid request prompt placeholders", reason=reason
        )
        logger.warning.reset_mock()
        assert stored_rows() == before
    submit.assert_not_called()
    logger.error.assert_not_called()
    logger.exception.assert_not_called()


def _autosave_payload(version, bindings):
    return {
        "name": version.original_template.name,
        "version": version.template_version,
        "variable_names": {},
        "evaluation_configs": [],
        "is_run": False,
        "placeholders": bindings,
        "prompt_config": [
            {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "edited"}]}
                ],
                "configuration": {"tool_choice": "", "template_format": "mustache"},
                "placeholders": list(bindings),
            }
        ],
    }


@pytest.mark.django_db
@pytest.mark.parametrize("source", ["parent", "target", "sibling"])
@pytest.mark.parametrize("pair_list", [False, True])
def test_autosave_persists_edited_config_on_exact_stored_echo(
    auth_client, prompt_version, source, pair_list, monkeypatch
):
    template = prompt_version.original_template
    prompt_version.is_draft = True
    prompt_version.save(update_fields=["is_draft"])
    sibling = PromptVersion.no_workspace_objects.create(
        original_template=template, template_version="v2"
    )
    legacy = [{"message": "  private-value  ", "extra": [False, 0]}]
    bindings = {"history": legacy}
    row = {"parent": template, "target": prompt_version, "sibling": sibling}[source]
    stored = [["history", legacy]] if pair_list else bindings
    row.placeholders = stored
    row.save(update_fields=["placeholders"])
    # Neither validating the merged map nor matching its last value would work.
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v3",
        placeholders={"history": "different", "unrelated": "also malformed"},
    )

    submit = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    payload = _autosave_payload(prompt_version, bindings)
    assert prompt_version.prompt_config_snapshot != payload["prompt_config"][0]
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        payload,
        format="json",
    )
    assert response.status_code == 200
    submit.assert_not_called()
    prompt_version.refresh_from_db()
    template.refresh_from_db()
    assert prompt_version.prompt_config_snapshot == payload["prompt_config"][0]
    assert prompt_version.placeholders == bindings
    assert template.placeholders == {**bindings, "unrelated": "also malformed"}
    if source == "sibling":
        sibling.refresh_from_db()
        assert sibling.placeholders == stored


@pytest.mark.django_db
def test_autosave_persists_edited_config_on_numeric_echo(
    auth_client, prompt_version, monkeypatch
):
    prompt_version.is_draft = True
    prompt_version.placeholders = {"history": [1.0]}
    prompt_version.save(update_fields=["is_draft", "placeholders"])
    submit = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    payload = _autosave_payload(prompt_version, {"history": [1]})
    assert prompt_version.prompt_config_snapshot != payload["prompt_config"][0]
    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_version.original_template_id}/run_template/",
        payload,
        format="json",
    )
    assert response.status_code == 200
    prompt_version.refresh_from_db()
    assert prompt_version.prompt_config_snapshot == payload["prompt_config"][0]
    submit.assert_not_called()


@pytest.mark.django_db
def test_autosave_requires_same_name_on_same_template_or_live_version(
    auth_client, prompt_version, monkeypatch
):
    template = prompt_version.original_template
    prompt_version.is_draft = True
    prompt_version.placeholders = {"other": ["private-value"]}
    prompt_version.save(update_fields=["is_draft", "placeholders"])
    bindings = {"private-binding": ["private-value"]}
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        deleted=True,
        placeholders=bindings,
    )
    other = PromptTemplate.no_workspace_objects.create(
        name="Unrelated template",
        workspace=template.workspace,
        organization=template.organization,
        placeholders=bindings,
    )
    PromptVersion.no_workspace_objects.create(
        original_template=other, template_version="v1", placeholders=bindings
    )
    submit = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    before = prompt_version.prompt_config_snapshot
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        _autosave_payload(prompt_version, bindings),
        format="json",
    )
    assert response.status_code == 400
    assert b"private-binding" not in response.content
    assert b"private-value" not in response.content
    prompt_version.refresh_from_db()
    assert prompt_version.prompt_config_snapshot == before
    submit.assert_not_called()


@pytest.mark.django_db
def test_valid_versioned_sdk_run_keeps_bindings_and_nested_name_list(
    auth_client, prompt_version, monkeypatch
):
    submit = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    monkeypatch.setattr(prompt_views, "get_mixpanel_properties", Mock(return_value={}))
    monkeypatch.setattr(prompt_views, "track_mixpanel_event", Mock())
    template = prompt_version.original_template
    versions = PromptVersion.no_workspace_objects.filter(original_template=template)
    original = versions.values().get(pk=prompt_version.pk)
    bindings = {
        "notes": [
            {"type": "text", "message": "  one  ", "ui_id": 1},
            {"type": "image_url", "file_url": "image", "file_name": "photo"},
        ],
        "unused": [],
        "blank": "",
        "empty_object": {},
    }
    config = {**prompt_version.prompt_config_snapshot, "placeholders": list(bindings)}
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "version": prompt_version.template_version,
            "is_run": "prompt",
            "is_sdk": True,
            "prompt_config": [config],
            "placeholders": bindings,
        },
        HTTP_X_API_KEY="sdk-test",
        format="json",
    )
    assert response.status_code == 200
    assert versions.values().get(pk=prompt_version.pk) == original
    created = versions.get(
        template_version=response.json()["result"]["created_version"]
    )
    assert created.pk != prompt_version.pk
    submit.assert_called_once()
    assert submit.call_args.args[2:4] == (template, created)
    template.refresh_from_db()
    assert created.placeholders == template.placeholders == bindings
    assert created.prompt_config_snapshot == config


_EMPTY_REQUESTS = [
    ({}, {}),
    ({"placeholders": None}, {}),
    ({"placeholders": {}}, {}),
    ({"placeholders": []}, []),
    ({"placeholders": ""}, ""),
]


@pytest.mark.django_db
@pytest.mark.parametrize("update,expected_new", _EMPTY_REQUESTS)
def test_empty_bindings_retain_draft_but_preserve_dataset_modal_storage(
    auth_client, prompt_version, update, expected_new, monkeypatch
):
    template = prompt_version.original_template
    bindings = {"history": ["stored"]}
    prompt_version.is_draft = True
    prompt_version.placeholders = bindings
    prompt_version.save(update_fields=["is_draft", "placeholders"])
    submit = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    url = f"/model-hub/prompt-templates/{template.id}/run_template/"
    payload = _autosave_payload(prompt_version, bindings)
    del payload["placeholders"]
    response = auth_client.post(url, {**payload, **update}, format="json")
    assert response.status_code == 200
    prompt_version.refresh_from_db()
    template.refresh_from_db()
    assert prompt_version.placeholders == template.placeholders == bindings
    assert prompt_version.prompt_config_snapshot == payload["prompt_config"][0]

    # SavePromptModal saves a new dataset version (no version key). Its top-level
    # [] and its nested list of names have distinct meanings and both must survive.
    modal_config = {
        "messages": [{"role": "user", "content": "from the dataset"}],
        "configuration": {
            "model": "gpt-4o-mini",
            "output_format": "string",
            "tools": [],
        },
        "placeholders": ["history"],
    }
    response = auth_client.post(
        url,
        {
            "is_run": None,
            "name": template.name,
            "variable_names": {},
            "evaluation_configs": [],
            "source": "dataset",
            "prompt_config": [modal_config],
            **update,
        },
        format="json",
    )
    assert response.status_code == 200
    created = PromptVersion.no_workspace_objects.get(
        original_template=template,
        template_version=response.json()["result"]["created_version"],
    )
    assert created.pk != prompt_version.pk
    assert created.placeholders == expected_new
    assert created.prompt_config_snapshot == modal_config
    submit.assert_not_called()


@pytest.mark.django_db
def test_multipart_save_uses_decoded_placeholder_field(
    auth_client, prompt_version, monkeypatch
):
    # Saving a new version from a committed one does not require prompt updates.
    template = prompt_version.original_template
    versions = PromptVersion.no_workspace_objects.filter(original_template=template)
    original = versions.values().get(pk=prompt_version.pk)
    bindings = {"notes": [{"type": "text", "message": "hello"}]}
    submit = Mock()
    monkeypatch.setattr(prompt_views, "submit_with_retry", submit)
    response = auth_client.post(
        f"/model-hub/prompt-templates/{template.id}/run_template/",
        {
            "version": prompt_version.template_version,
            "source": "dataset",
            "is_run": "false",
            "placeholders": json.dumps(bindings),
        },
        format="multipart",
    )
    assert response.status_code == 200
    submit.assert_not_called()
    assert versions.values().get(pk=prompt_version.pk) == original
    created = versions.get(
        template_version=response.json()["result"]["created_version"]
    )
    assert created.pk != prompt_version.pk
    assert created.placeholders == bindings


def test_parser_preserves_order_and_media_content():
    parsed = parse_placeholder_bindings(
        {
            "second": [
                {"type": "text", "message": "  text  "},
                {
                    "type": "audio_url",
                    "file_url": "a",
                    "file_name": "clip",
                    "message": None,
                },
            ],
            "empty": [],
            "first": [
                {
                    "type": "pdf_url",
                    "file_url": "p",
                    "file_name": "doc",
                    "message": "caption",
                },
                {
                    "type": "image_url",
                    "file_url": "i",
                    "file_name": "photo",
                    "message": "",
                },
            ],
        }
    )
    assert [message["role"] for message in parsed] == ["user"] * 4
    assert [message["content"] for message in parsed] == [
        [{"type": "text", "text": "  text  "}],
        [{"type": "audio_url", "audio_url": {"url": "a", "audio_name": "clip"}}],
        [
            {
                "type": "pdf_url",
                "pdf_url": {"url": "p", "pdf_name": "doc", "file_name": "doc"},
            },
            {"type": "text", "text": "caption"},
        ],
        [{"type": "image_url", "image_url": {"url": "i", "image_name": "photo"}}],
    ]


@pytest.fixture
def worker(prompt_version, organization, monkeypatch):
    # The worker normally owns its DB connection, unlike the test transaction.
    monkeypatch.setattr(prompt_views, "close_old_connections", Mock())
    logger, websocket, render, model = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(prompt_views, "logger", logger)
    monkeypatch.setattr(prompt_views, "replace_variables", render)
    monkeypatch.setattr(prompt_views, "RunPrompt", model)

    def run(**kwargs):
        return prompt_views.PromptTemplateViewSet().run(
            prompt_version.original_template,
            prompt_version,
            organization.id,
            prompt_version.template_version,
            is_run="prompt",
            ws_manager=websocket,
            **kwargs,
        )

    yield run, logger, websocket
    render.assert_not_called()
    model.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("bindings,message", _invalid_placeholders())
def test_worker_warns_without_traceback_for_bad_stored_messages(
    worker, prompt_version, bindings, message
):
    run, logger, websocket = worker
    prompt_version.placeholders = bindings
    prompt_version.save(update_fields=["placeholders"])
    prompt_version.refresh_from_db()
    before = prompt_version.output, prompt_version.metadata
    assert run() == {"responses": [message], "evaluations": [None]}
    logger.warning.assert_called_once_with(
        "Invalid stored prompt placeholders",
        template_id=str(prompt_version.original_template_id),
        version_id=str(prompt_version.id),
        reason=message,
    )
    logger.exception.assert_not_called()
    logger.error.assert_not_called()
    websocket.send_error_message.assert_called_once_with(
        template_id=str(prompt_version.original_template_id),
        version=prompt_version.template_version,
        error=message,
        result_index=0,
        num_results=1,
    )
    prompt_version.refresh_from_db()
    assert prompt_version.output == before[0]
    expected_metadata = {**before[1]}
    run_state = (prompt_version.metadata or {}).get("_run_state")
    assert isinstance(run_state, dict)
    assert run_state.get("status") == "failed"
    assert run_state.get("error") == message
    assert run_state.get("finished_at")
    expected_metadata["_run_state"] = run_state
    assert prompt_version.metadata == expected_metadata


@pytest.mark.django_db
def test_worker_keeps_unrelated_value_error_visible(worker, monkeypatch):
    run, logger, websocket = worker
    monkeypatch.setattr(
        prompt_views,
        "parse_placeholder_bindings",
        Mock(side_effect=ValueError("parser bug")),
    )
    assert run() == {
        "responses": [SAFE_PROMPT_RUN_GENERIC_ERROR],
        "evaluations": [None],
    }
    logger.exception.assert_called_once()
    logger.warning.assert_not_called()
    websocket.send_error_message.assert_called_once()
    assert websocket.send_error_message.call_args.kwargs["error"] == (
        SAFE_PROMPT_RUN_GENERIC_ERROR
    )


@pytest.mark.django_db
def test_service_and_workspace_adapter_keep_variable_inputs_out_of_bindings(
    organization, workspace, user
):
    # These are ordinary substitution values, not lists of message objects.
    values = {"question": ["first", "second"]}
    spec = {
        "messages": [{"role": "user", "content": "{{question}}"}],
        "configuration": {},
        "placeholders": ["history"],
    }
    created = create_prompt_template(
        name="Service variables",
        organization=organization,
        workspace=workspace,
        user=user,
        prompt_config=[spec],
        variable_values=values,
    )
    template, initial = created["template"], created["version"]
    template.refresh_from_db()
    initial.refresh_from_db()
    assert created["variable_values"] == values
    assert template.variable_names == initial.variable_names == values
    assert template.placeholders == initial.placeholders == {}
    assert initial.prompt_config_snapshot["placeholders"] == ["history"]

    # Adapter updates omit variable_values, so inherit the variable inputs, not
    # the old message binding even when the two fields contain the same name.
    template.placeholders = {"question": "legacy binding"}
    template.save(update_fields=["placeholders"])
    ctx = ApplyCtx(organization, workspace, user, uuid4(), "test-plan")
    adapter = PromptsAdapter()
    updated = adapter.update(ctx, CurrentResource(template.id, spec, None), spec)
    version = PromptVersion.no_workspace_objects.get(pk=updated.new_version_id)
    assert version.variable_names == values
    assert version.placeholders == {}
    assert version.prompt_config_snapshot["placeholders"] == ["history"]
    template.refresh_from_db()
    assert template.placeholders == {"question": "legacy binding"}

    added = adapter.create(ctx, "Adapter variables", spec)
    version = PromptVersion.no_workspace_objects.get(pk=added.new_version_id)
    assert version.variable_names == {"question": []}
    assert version.placeholders == version.original_template.placeholders == {}
