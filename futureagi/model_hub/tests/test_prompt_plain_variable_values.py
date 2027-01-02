"""A plain value of a prompt variable is one row, and one billed model call.

Prompt variables hold a list with one value per row. A caller may send a plain
text, number or boolean instead, and older prompts are stored with one. Its
characters were once read as rows. Only the model, the background thread and billing
are replaced here.
"""

from unittest.mock import MagicMock, Mock

import pytest
from django.core.cache import cache

from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate, PromptVersion
from model_hub.serializers.prompt_requests import PromptCreateDraftRequestSerializer
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = pytest.mark.django_db

VIEW = "model_hub.views.prompt_template."
CONFIG = {
    "messages": [{"role": "user", "content": "Say {{topic}}"}],
    "configuration": {"model": "gpt-4o-mini"},
}


@pytest.fixture
def model_calls(monkeypatch):
    """The text of every model call; runs happen inside the request."""
    calls = []

    def answer(self, *args, **kwargs):
        calls.append(self.messages[-1]["content"][0]["text"])
        return f"answer {len(calls)}", {"metadata": {"usage": {"total_tokens": 1}}}

    monkeypatch.setattr(VIEW + "RunPrompt.litellm_response", answer)
    monkeypatch.setattr(
        VIEW + "submit_with_retry",
        lambda _pool, func, *args, **kwargs: func(*args, **kwargs),
    )
    monkeypatch.setattr(VIEW + "close_old_connections", Mock())
    monkeypatch.setattr(VIEW + "get_websocket_manager", Mock(return_value=MagicMock()))
    monkeypatch.setattr(VIEW + "log_and_deduct_cost_for_api_request", Mock())
    monkeypatch.setattr(VIEW + "track_mixpanel_event", Mock())
    cache.clear()
    return calls


@pytest.fixture
def add_version(prompt_template):
    def _add(name="v1", **fields):
        fields.setdefault("prompt_config_snapshot", CONFIG)
        fields.setdefault("is_draft", False)
        return PromptVersion.no_workspace_objects.create(
            original_template=prompt_template, template_version=name, **fields
        )

    return _add


@pytest.fixture
def stored(prompt_template, add_version):
    """A prompt whose template and version hold these values."""

    def _store(values, **fields):
        PromptTemplate.no_workspace_objects.filter(pk=prompt_template.pk).update(
            variable_names=values
        )
        return add_version(variable_names=values, **fields)

    return _store


def _url(template, path=""):
    return f"/model-hub/prompt-templates/{template.id}/{path}"


def _status(auth_client, template):
    response = auth_client.get(
        _url(template, "get-run-status/"), {"template_version": "v1"}
    )
    assert response.status_code == 200, response.content
    return response.json()["result"]


@pytest.mark.parametrize(
    ("value", "text"),
    [("cats", "Say cats"), (7, "Say 7"), (True, "Say True"), (["cats"], "Say cats")],
)
def test_one_value_is_one_model_call(
    auth_client, add_version, prompt_template, model_calls, value, text
):
    version = add_version()

    response = auth_client.post(
        _url(prompt_template, "run_template/"),
        {"version": "v1", "is_run": "prompt", "variable_names": {"topic": value}},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert model_calls == [text]
    rows = {"topic": value if isinstance(value, list) else [value]}
    assert response.json()["result"]["variable_names"] == rows
    version.refresh_from_db()
    assert version.output == ["answer 1"]
    assert version.variable_names == rows


def test_two_rows_are_still_two_model_calls(
    auth_client, add_version, prompt_template, model_calls
):
    add_version()

    response = auth_client.post(
        _url(prompt_template, "run_template/"),
        {
            "version": "v1",
            "is_run": "prompt",
            "variable_names": {"topic": ["cats", "dogs"]},
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert model_calls == ["Say cats", "Say dogs"]


def test_a_stored_plain_value_runs_once(
    auth_client, stored, prompt_template, model_calls
):
    """Values of different length, as an older prompt can hold them."""
    version = stored({"topic": "cats", "tone": "dry"})

    ran = auth_client.post(
        _url(prompt_template, "run_template/"),
        {"version": "v1", "is_run": "prompt"},
        format="json",
    )

    assert ran.status_code == 200, ran.content
    assert model_calls == ["Say cats"]
    version.refresh_from_db()
    assert version.output == ["answer 1"]
    result = _status(auth_client, prompt_template)
    assert result["status"] == "completed"
    assert result["executions_result"]["output"] == ["answer 1"]
    assert result["executions_result"]["variable_names"] == {
        "topic": ["cats"],
        "tone": ["dry"],
    }


def test_a_stored_plain_value_reads_as_one_row(auth_client, stored, prompt_template):
    """The workbench sends back what it reads, one entry per row."""
    stored({"topic": "cats", "tone": "dry"})
    rows = {"topic": ["cats"], "tone": ["dry"]}

    opened = auth_client.get(_url(prompt_template))
    assert opened.status_code == 200, opened.content
    assert opened.json()["variable_names"] == rows
    listed = auth_client.get(_url(prompt_template, "all-variables/"))
    assert listed.json()["result"]["variable_names"] == rows
    code = auth_client.get(
        _url(prompt_template, "get-sdk-code/python/"), {"version": "v1"}
    )
    assert code.status_code == 200, code.content
    snippet = code.json()["result"]["python"]
    assert "cats" in snippet
    assert '"c"' not in snippet


def test_a_null_on_the_template_does_not_hide_the_values_of_a_version(
    auth_client, stored, prompt_template
):
    """The template of an older prompt can hold a null for a variable."""
    cache.clear()
    stored({"topic": ["cats"]}, output=["answer 1"], metadata=[{}])
    prompt_template.variable_names = {"topic": None}
    prompt_template.save(update_fields=["variable_names"])

    result = _status(auth_client, prompt_template)

    assert result["executions_result"]["variable_names"] == {"topic": ["cats"]}


@pytest.mark.parametrize("values", [[], {}], ids=["list", "mapping"])
def test_an_empty_stored_value_is_answered_as_stored(
    auth_client, stored, prompt_template, values
):
    stored(values)

    opened = auth_client.get(_url(prompt_template))

    assert opened.status_code == 200, opened.content
    assert opened.json()["variable_names"] == values


def test_a_run_saved_with_an_answer_per_character_is_finished(
    auth_client, stored, prompt_template
):
    """Such a run is over. A client that polls it must not wait for ever."""
    cache.clear()
    answers = ["on c", "on a", "on t", "on s"]
    stored({"topic": "cats"}, output=answers, metadata=[{}] * 4)

    result = _status(auth_client, prompt_template)

    assert result["status"] == "completed"
    assert result["executions_result"]["output"] == answers


@pytest.mark.parametrize("path", ["create-draft/", "add-new-draft/"])
def test_a_new_draft_stores_a_plain_value_as_one_row(
    auth_client, prompt_template, path
):
    draft = {"prompt_config": [CONFIG], "variable_names": {"topic": "cats", "n": 7}}
    if path == "create-draft/":
        response = auth_client.post(
            f"/model-hub/prompt-templates/{path}",
            {**draft, "name": "plain value draft"},
            format="json",
        )
    else:
        response = auth_client.post(
            _url(prompt_template, path), {"new_prompts": [draft]}, format="json"
        )

    assert response.status_code == 200, response.content
    saved = PromptVersion.no_workspace_objects.latest("created_at")
    assert saved.variable_names == {"topic": ["cats"], "n": [7]}


def test_saving_a_draft_stores_a_plain_value_as_one_row(
    auth_client, add_version, prompt_template, model_calls
):
    draft = add_version(is_draft=True)

    response = auth_client.post(
        _url(prompt_template, "run_template/"),
        {"version": "v1", "is_run": False, "variable_names": {"topic": "cats"}},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert model_calls == []
    draft.refresh_from_db()
    assert draft.variable_names == {"topic": ["cats"]}


def test_a_draft_value_of_null_is_one_row():
    request = PromptCreateDraftRequestSerializer(
        data={"prompt_config": [CONFIG], "variable_names": {"topic": None}}
    )
    assert request.is_valid(), request.errors
    assert request.validated_data["variable_names"] == {"topic": [None]}


@pytest.mark.parametrize(
    ("values", "outputs", "topics"),
    [
        ({"topic": "cats"}, ["one"], ["cats"]),
        ({"topic": ["cats", "dogs"], "tone": "dry"}, ["one", "two"], ["cats", "dogs"]),
    ],
    ids=["plain", "plain-beside-a-list"],
)
def test_evaluations_score_every_row_once(
    organization,
    workspace,
    user,
    add_version,
    prompt_template,
    model_calls,
    monkeypatch,
    values,
    outputs,
    topics,
):
    version = add_version(
        variable_names=values, output=outputs, metadata=[{"usage": {}}] * len(outputs)
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="plain-value-eval",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
    )
    binding = PromptEvalConfig.no_workspace_objects.create(
        name="binding",
        prompt_template=prompt_template,
        eval_template=template,
        mapping={"output": "output_prompt"},
        config={},
    )
    scored = []

    def judge(self, evaluation, response, messages, combination, *args):
        scored.append((response, combination["topic"]))
        return "Pass", {"output": "Pass", "runtime": 1, "metadata": {}}

    monkeypatch.setattr(PromptTemplateViewSet, "run_evaluation", judge)
    # submit_with_retry runs inline here and has to answer like a future.
    monkeypatch.setattr(
        VIEW + "submit_with_retry",
        lambda _pool, func, *args: MagicMock(result=lambda: func(*args)),
    )

    PromptTemplateViewSet().run_evals_task(
        prompt_template,
        PromptVersion.no_workspace_objects.filter(pk=version.pk),
        [str(binding.id)],
        None,
        str(user.id),
    )

    assert scored == list(zip(outputs, topics, strict=True))
    version.refresh_from_db()
    results = version.evaluation_results[str(binding.id)]["results"]
    assert [row["status"] for row in results] == [StatusType.COMPLETED.value] * len(
        outputs
    )


def test_an_evaluation_of_a_missing_row_is_refused_not_left_running(
    auth_client, stored, organization, workspace, prompt_template, monkeypatch
):
    template = EvalTemplate.no_workspace_objects.create(
        name="plain-value-eval",
        owner=OwnerChoices.USER.value,
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
    )
    binding = PromptEvalConfig.no_workspace_objects.create(
        name="binding", prompt_template=prompt_template, eval_template=template
    )
    # Saved when each of the four characters was a row.
    results = [{"status": StatusType.COMPLETED.value}] * 4
    version = stored(
        {"topic": "cats"},
        output=["on c", "on a", "on t", "on s"],
        metadata=[{"usage": {}}] * 4,
        evaluation_results={str(binding.id): {"name": "binding", "results": results}},
    )
    started = Mock()
    monkeypatch.setattr(VIEW + "submit_with_retry", started)
    monkeypatch.setattr(VIEW + "track_running_eval_count", Mock())

    def evaluate(run_index):
        body = {
            "version_to_run": ["v1"],
            "prompt_eval_config_ids": [str(binding.id)],
            "run_index": run_index,
        }
        url = _url(prompt_template, "run-evals-on-multiple-versions/")
        return auth_client.post(url, body, format="json").status_code

    assert evaluate(1) == 400
    started.assert_not_called()
    version.refresh_from_db()
    assert version.evaluation_results[str(binding.id)]["results"] == results
    assert evaluate(0) == 200
    started.assert_called_once()
