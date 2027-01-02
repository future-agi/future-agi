"""Prompts whose stored variables are a plain list of names.

An agent step stores the names of a prompt's variables without values. Such a prompt
opens, runs and is scored like a prompt without values. Only the model, the
background thread and billing are replaced.
"""

from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.db.models import Model

from agent_playground.services.node_crud import _resolve_or_create_pt_ptv
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate, PromptVersion
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = pytest.mark.django_db

VIEW = "model_hub.views.prompt_template."
RUNNER = "model_hub.utils.async_prompt_runner."
NAMES = ["topic", "tone"]
TEXT = "Say {{topic}} in a {{tone}} way"


def _config(text=TEXT):
    return {
        "messages": [{"role": "user", "content": text}],
        "configuration": {"model": "gpt-4o-mini"},
    }


def _url(template, path=""):
    return f"/model-hub/prompt-templates/{template.id}/{path}"


@pytest.fixture
def template(prompt_template):
    prompt_template.variable_names = NAMES
    prompt_template.save(update_fields=["variable_names"])
    return prompt_template


@pytest.fixture
def add_version(template):
    def _add(name="v1", **fields):
        fields.setdefault("prompt_config_snapshot", _config())
        fields.setdefault("variable_names", NAMES)
        fields.setdefault("is_draft", False)
        return PromptVersion.no_workspace_objects.create(
            original_template=template, template_version=name, **fields
        )

    return _add


@pytest.fixture
def model_calls(monkeypatch):
    """The text of every model call; runs happen inside the request."""
    calls = []

    def answer(self, *args, **kwargs):
        calls.append(self.messages[-1]["content"][0]["text"])
        return f"answer {len(calls)}", {"metadata": {"usage": {"total_tokens": 1}}}

    def inline(_pool, func, *args, **kwargs):
        result = func(*args, **kwargs)
        return MagicMock(result=lambda: result)

    monkeypatch.setattr(VIEW + "RunPrompt.litellm_response", answer)
    monkeypatch.setattr(VIEW + "submit_with_retry", inline)
    monkeypatch.setattr(VIEW + "close_old_connections", Mock())
    monkeypatch.setattr(VIEW + "get_websocket_manager", Mock(return_value=MagicMock()))
    monkeypatch.setattr(VIEW + "log_and_deduct_cost_for_api_request", Mock())
    monkeypatch.setattr(VIEW + "track_mixpanel_event", Mock())
    cache.clear()
    return calls


@pytest.fixture
def binding(template, organization, workspace, monkeypatch):
    """An evaluation of the prompt, scored by a fake judge."""
    evaluator = EvalTemplate.no_workspace_objects.create(
        name="name-list-eval",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
    )
    monkeypatch.setattr(
        PromptTemplateViewSet,
        "run_evaluation",
        lambda *args: ("Pass", {"output": "Pass", "runtime": 1, "metadata": {}}),
    )
    return PromptEvalConfig.no_workspace_objects.create(
        name="binding",
        prompt_template=template,
        eval_template=evaluator,
        mapping={"output": "output_prompt"},
        config={},
    )


# --- reading -------------------------------------------------------------------


def test_opening_an_agent_step_prompt_keeps_the_names(
    auth_client, user, organization, workspace
):
    """The names an agent step stores go into the first draft and the answer."""
    template, version = _resolve_or_create_pt_ptv(
        {"messages": _config()["messages"]}, "Step", user, organization, workspace
    )
    assert template.variable_names == NAMES
    Model.delete(version)

    opened = auth_client.get(_url(template))

    assert opened.status_code == 200, opened.content
    assert opened.json()["version"] == "v1"
    assert opened.json()["variable_names"] == NAMES
    draft = PromptVersion.no_workspace_objects.get(
        original_template=template, deleted=False
    )
    assert draft.variable_names == NAMES
    again = auth_client.get(_url(template))
    assert again.status_code == 200, again.content
    assert again.json()["variable_names"] == NAMES


def test_a_run_over_http_is_one_row(auth_client, add_version, template, model_calls):
    version = add_version()

    ran = auth_client.post(
        _url(template, "run_template/"),
        {"version": "v1", "is_run": "prompt"},
        format="json",
    )

    assert ran.status_code == 200, ran.content
    assert ran.json()["result"]["variable_names"] == NAMES
    assert model_calls == [TEXT]
    version.refresh_from_db()
    template.refresh_from_db()
    assert version.output == ["answer 1"]
    assert version.variable_names == NAMES
    assert template.variable_names == NAMES


def test_the_status_of_a_run_counts_one_row(auth_client, add_version, template):
    cache.clear()
    add_version(output=["answer 1"], metadata=[{"usage": {}}])

    status = auth_client.get(
        _url(template, "get-run-status/"), {"template_version": "v1"}
    )
    assert status.status_code == 200, status.content
    assert status.json()["result"]["status"] == "completed"
    assert status.json()["result"]["executions_result"]["output"] == ["answer 1"]


def test_a_run_with_values_replaces_the_names(
    auth_client, add_version, template, model_calls
):
    version = add_version()
    values = {"topic": ["cats", "dogs"], "tone": ["dry", "warm"]}

    ran = auth_client.post(
        _url(template, "run_template/"),
        {"version": "v1", "is_run": "prompt", "variable_names": values},
        format="json",
    )

    assert ran.status_code == 200, ran.content
    assert model_calls == ["Say cats in a dry way", "Say dogs in a warm way"]
    version.refresh_from_db()
    template.refresh_from_db()
    assert version.variable_names == template.variable_names == values


def test_a_changed_committed_version_passes_its_names_on(
    auth_client, add_version, template, model_calls
):
    add_version()

    ran = auth_client.post(
        _url(template, "run_template/"),
        {
            "version": "v1",
            "is_run": "prompt",
            "prompt_config": [_config("Sing {{topic}}")],
        },
        format="json",
    )

    assert ran.status_code == 200, ran.content
    assert ran.json()["result"]["created_version"] == "v2"
    assert model_calls == ["Sing {{topic}}"]
    created = PromptVersion.no_workspace_objects.get(
        original_template=template, template_version="v2"
    )
    assert created.variable_names == NAMES


def test_saving_a_draft_keeps_the_names(auth_client, add_version, template):
    version = add_version(is_draft=True)

    saved = auth_client.post(
        _url(template, "run_template/"),
        {
            "version": "v1",
            "is_run": False,
            "prompt_config": [_config("Sing {{topic}}")],
        },
        format="json",
    )

    assert saved.status_code == 200, saved.content
    assert saved.json()["result"]["variable_names"] == NAMES
    version.refresh_from_db()
    template.refresh_from_db()
    assert version.prompt_config_snapshot == _config("Sing {{topic}}")
    assert version.variable_names == template.variable_names == NAMES


def test_values_of_another_version_are_saved_on_the_template(
    auth_client, add_version, template, model_calls
):
    add_version()
    add_version("v2", variable_names={"topic": ["cats"]})

    ran = auth_client.post(
        _url(template, "run_template/"),
        {"version": "v1", "is_run": "prompt"},
        format="json",
    )

    assert ran.status_code == 200, ran.content
    template.refresh_from_db()
    assert template.variable_names == {"topic": ["cats"]}


def test_evaluations_score_one_row(
    auth_client, add_version, template, model_calls, binding
):
    version = add_version(output=["answer"], metadata=[{"usage": {}}])

    started = auth_client.post(
        _url(template, "run-evals-on-multiple-versions/"),
        {"version_to_run": ["v1"], "prompt_eval_config_ids": [str(binding.id)]},
        format="json",
    )
    assert started.status_code == 200, started.content
    version.refresh_from_db()
    results = version.evaluation_results[str(binding.id)]["results"]
    assert [row["status"] for row in results] == [StatusType.COMPLETED.value]


def test_evaluations_list_no_values(auth_client, add_version, template):
    add_version()

    listed = auth_client.get(
        _url(template, "evaluations/"), {"versions": '["v1"]', "show_var": "true"}
    )
    assert listed.status_code == 200, listed.content
    assert listed.json()["result"]["variables"] == {}


def test_saving_an_evaluation_can_start_it(
    auth_client, add_version, template, model_calls, binding, monkeypatch
):
    add_version(output=["answer"], metadata=[{"usage": {}}])
    pool = MagicMock()
    monkeypatch.setattr(VIEW + "_PROMPT_TEMPLATE_EXECUTOR", pool)

    saved = auth_client.post(
        _url(template, "update-evaluation-configs/"),
        {
            "id": str(binding.eval_template_id),
            "user_eval_id": str(binding.id),
            "name": "binding",
            "mapping": {"output": "output_prompt"},
            "is_run": True,
            "version_to_run": ["v1"],
        },
        format="json",
    )

    assert saved.status_code == 200, saved.content
    assert "evaluation started" in saved.json()["result"]["message"]
    pool.submit.assert_called_once()


@pytest.mark.parametrize("query", [{}, {"version": "v1"}])
def test_sdk_code_sends_no_values(auth_client, add_version, template, query):
    add_version()
    code = auth_client.get(_url(template, "get-sdk-code/curl/"), query)
    assert code.status_code == 200, code.content
    assert '"variable_names": {}' in code.json()["result"]["curl"]


# --- writing -------------------------------------------------------------------


def test_a_new_draft_stores_the_names_it_is_sent(auth_client):
    created = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        {"name": "names only", "prompt_config": [_config()], "variable_names": NAMES},
        format="json",
    )
    assert created.status_code == 200, created.content
    template = PromptTemplate.no_workspace_objects.get(
        id=created.json()["result"]["id"]
    )
    version = PromptVersion.no_workspace_objects.get(original_template=template)
    assert template.variable_names == version.variable_names == NAMES


def test_a_run_refuses_a_list_and_saves_nothing(
    auth_client, add_version, template, model_calls
):
    values = {"topic": ["cats"], "tone": ["dry"]}
    version = add_version(variable_names=values)
    refused = auth_client.post(
        _url(template, "run_template/"),
        {"version": "v1", "is_run": "prompt", "variable_names": NAMES},
        format="json",
    )
    assert refused.status_code == 400
    assert "variable_names" in refused.content.decode()
    assert model_calls == []
    version.refresh_from_db()
    assert version.variable_names == values


# --- the websocket ---------------------------------------------------------------


@pytest.fixture
def run_over_websocket(template, workspace, monkeypatch):
    """Send one run frame; returns the error frames, model texts and run manager."""
    from sockets.prompt_stream_consumer import PromptStreamConsumer

    texts = []

    def runner(**kwargs):
        texts.append(kwargs["messages"][-1]["content"][0]["text"])
        return MagicMock(
            litellm_response_async=AsyncMock(
                return_value=("answer", {"metadata": {"usage": {"total_tokens": 1}}})
            )
        )

    manager = MagicMock(stop_seen=False)
    for name in (
        "is_streaming_stopped",
        "notify_process_started",
        "send_error_message",
        "send_all_completed_message",
    ):
        setattr(manager, name, AsyncMock(return_value=False))
    monkeypatch.setattr(RUNNER + "RunPrompt", runner)
    monkeypatch.setattr(RUNNER + "log_and_deduct_cost_for_api_request", None)
    consumer = PromptStreamConsumer.__new__(PromptStreamConsumer)
    consumer.session_uuid = "session"
    consumer.send_json = AsyncMock()
    consumer._make_ws_manager = Mock(return_value=manager)

    def _run(**content):
        async_to_sync(consumer.execute_template_async)(
            {
                "template_id": str(template.id),
                "version": "v1",
                "is_run": "prompt",
                **content,
            },
            str(template.id),
            resolved=(workspace, workspace.organization_id),
        )
        frames = [call.args[0] for call in consumer.send_json.await_args_list]
        return [f for f in frames if f["type"] == "error"], texts, manager

    return _run


@pytest.mark.django_db(transaction=True)
def test_a_run_over_the_websocket_is_one_row(add_version, run_over_websocket):
    version = add_version()

    errors, texts, manager = run_over_websocket()

    assert errors == []
    assert texts == [TEXT]
    started = manager.notify_process_started.await_args.kwargs
    assert started["total_iterations"] == 1
    version.refresh_from_db()
    assert version.output == ["answer"]
    assert version.variable_names == NAMES


@pytest.mark.django_db(transaction=True)
def test_a_list_sent_over_the_websocket_is_refused(add_version, run_over_websocket):
    values = {"topic": ["cats"], "tone": ["dry"]}
    version = add_version(variable_names=values)

    errors, texts, _manager = run_over_websocket(variable_names=NAMES)

    assert len(errors) == 1
    assert "variable_names must be an object" in errors[0]["message"]
    assert texts == []
    version.refresh_from_db()
    assert version.variable_names == values
