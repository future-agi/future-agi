"""The prompt tools of the MCP server, through the real executor and views.

Only the model, the background thread and billing are replaced. No test imports a
helper of the fix, so each one can run against older code and fail on behaviour.
"""

import json
import shutil
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from django.core.cache import cache

from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.tool_generation import generate_tool_manifest, write_tool_manifest
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate, PromptVersion
from model_hub.serializers.prompt_requests import PromptCreateDraftRequestSerializer
from model_hub.views.prompt_template import PromptTemplateViewSet

pytestmark = pytest.mark.django_db

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG = REPO_ROOT / "futureagi/mcp_server/catalog"
VIEW = "model_hub.views.prompt_template."


def _config(text="Say {{topic}}", role="user"):
    return {
        "messages": [{"role": role, "content": text}],
        "configuration": {"model": "gpt-4o-mini"},
    }


@pytest.fixture(scope="module")
def tools(tmp_path_factory):
    """The tools as the checked-in guides describe them."""
    folder = tmp_path_factory.mktemp("catalog")
    shutil.copytree(CATALOG / "guide", folder / "guide")
    for name in ("tools.yaml", "surface.yaml"):
        shutil.copy(CATALOG / name, folder / name)
    manifest = generate_tool_manifest(
        REPO_ROOT / "api_contracts/openapi/swagger.json", folder / "tools.yaml"
    )
    write_tool_manifest(manifest, folder / "tools.generated.json")
    return GeneratedToolRegistry.from_manifest(folder / "tools.generated.json")


@pytest.fixture
def call(tools, user, workspace):
    def _call(tool, /, **arguments):
        return executor.execute_sync(
            tools.get(tool),
            arguments,
            MCPRequestContext(user, user.organization, workspace),
        )

    return _call


@pytest.fixture
def model_calls(monkeypatch):
    """The messages of every model call; runs happen inside the request."""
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
        fields.setdefault("prompt_config_snapshot", _config())
        fields.setdefault("is_draft", False)
        return PromptVersion.no_workspace_objects.create(
            original_template=prompt_template, template_version=name, **fields
        )

    return _add


def _url(template, path=""):
    return f"/model-hub/prompt-templates/{template.id}/{path}"


# --- a scalar variable is one row ------------------------------------------------


@pytest.mark.parametrize(
    ("value", "text"),
    [("cats", "Say cats"), (7, "Say 7"), (True, "Say True"), (["cats"], "Say cats")],
)
def test_one_value_is_one_model_call(call, add_version, model_calls, value, text):
    version = add_version()
    receipt = call(
        "run_prompt",
        id=str(version.original_template_id),
        version="v1",
        is_run="prompt",
        variable_names={"topic": value},
    )

    assert model_calls == [text]
    assert receipt["version"] == "v1"
    version.refresh_from_db()
    assert version.output == ["answer 1"]
    assert version.variable_names == {
        "topic": value if isinstance(value, list) else [value]
    }


def test_a_stored_scalar_runs_once_and_reads_as_one_row(
    auth_client, add_version, prompt_template, model_calls
):
    """Rows written before the fix hold plain strings of different length."""
    values = {"topic": "cats", "tone": "dry"}
    PromptTemplate.no_workspace_objects.filter(pk=prompt_template.pk).update(
        variable_names=values
    )
    version = add_version(variable_names=values)

    ran = auth_client.post(
        _url(prompt_template, "run_template/"),
        {"version": "v1", "is_run": "prompt"},
        format="json",
    )
    assert ran.status_code == 200, ran.content
    assert model_calls == ["Say cats"]

    status = auth_client.get(
        _url(prompt_template, "get-run-status/"), {"template_version": "v1"}
    )
    assert status.status_code == 200, status.content
    result = status.json()["result"]
    assert result["status"] == "completed"
    assert result["executions_result"]["output"] == ["answer 1"]
    assert result["executions_result"]["variable_names"] == {
        "topic": ["cats"],
        "tone": ["dry"],
    }
    opened = auth_client.get(_url(prompt_template)).json()
    assert opened["variable_names"] == {"topic": ["cats"], "tone": ["dry"]}
    code = auth_client.get(
        _url(prompt_template, "get-sdk-code/python/"), {"version": "v1"}
    )
    assert code.status_code == 200, code.content
    snippet = code.json()["result"]["python"]
    assert "cats" in snippet and '"c"' not in snippet
    version.refresh_from_db()
    assert version.output == ["answer 1"]


@pytest.mark.parametrize("stored", [[], {}, ["topic"]])
def test_web_answers_keep_an_empty_or_old_list_value_as_stored(
    auth_client, add_version, prompt_template, stored
):
    add_version(variable_names=stored, is_default=True)
    by_name = auth_client.get(
        "/model-hub/prompt-templates/get-template-by-name/",
        {"name": prompt_template.name},
    )
    assert by_name.status_code == 200, by_name.content
    assert by_name.json()["variable_names"] == stored


@pytest.mark.parametrize("path", ["create-draft/", "add-new-draft/"])
def test_a_draft_stores_a_scalar_as_one_row(auth_client, prompt_template, path):
    draft = {"prompt_config": [_config()], "variable_names": {"topic": "cats", "n": 7}}
    if path == "create-draft/":
        response = auth_client.post(
            f"/model-hub/prompt-templates/{path}",
            {**draft, "name": "scalar draft"},
            format="json",
        )
    else:
        response = auth_client.post(
            _url(prompt_template, path), {"new_prompts": [draft]}, format="json"
        )
    assert response.status_code == 200, response.content
    stored = PromptVersion.no_workspace_objects.latest("created_at")
    assert stored.variable_names == {"topic": ["cats"], "n": [7]}


def test_a_draft_value_of_null_is_one_row():
    request = PromptCreateDraftRequestSerializer(
        data={"prompt_config": [_config()], "variable_names": {"topic": None}}
    )
    assert request.is_valid(), request.errors
    assert request.validated_data["variable_names"] == {"topic": [None]}


@pytest.mark.parametrize(
    ("values", "outputs"),
    [
        ({"topic": "cats"}, ["one"]),
        ({"topic": ["cats", "dogs"], "tone": ["dry"]}, ["one", "two"]),
    ],
    ids=["stored-scalar", "shorter-list"],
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
):
    version = add_version(
        variable_names=values, output=outputs, metadata=[{"usage": {}}] * len(outputs)
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="mcp-prompt-eval",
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

    topics = ["cats"] if values == {"topic": "cats"} else ["cats", "dogs"]
    assert scored == list(zip(outputs, topics, strict=True))
    version.refresh_from_db()
    results = version.evaluation_results[str(binding.id)]["results"]
    assert [row["status"] for row in results] == [StatusType.COMPLETED.value] * len(
        outputs
    )


# --- run status ------------------------------------------------------------------


def test_a_version_that_never_ran_is_not_run_for_agents_only(
    call, auth_client, add_version, prompt_template
):
    add_version(variable_names={"topic": ["cats"]})
    answer = call("get_prompt_run", id=str(prompt_template.id), template_version="v1")
    assert answer["status"] == "not_run"
    # A program that polls while the status is "running" must see no new value.
    web = auth_client.get(
        _url(prompt_template, "get-run-status/"), {"template_version": "v1"}
    )
    assert web.json()["result"]["status"] == "running"


@pytest.mark.parametrize("outputs", [None, ["old answer"]], ids=["first", "again"])
def test_a_started_row_is_running_until_the_model_answers(
    call, add_version, prompt_template, model_calls, monkeypatch, outputs
):
    add_version(
        variable_names={"topic": ["cats"]},
        output=outputs,
        metadata=[{}] if outputs else {},
    )
    waiting = []
    monkeypatch.setattr(
        VIEW + "submit_with_retry",
        lambda _pool, func, *args: waiting.append((func, args)),
    )
    where = {"id": str(prompt_template.id)}
    call("run_prompt", **where, version="v1", is_run="prompt", run_index=0)
    assert call("get_prompt_run", **where, template_version="v1")["status"] == "running"

    func, args = waiting.pop()
    func(*args)
    done = call("get_prompt_run", **where, template_version="v1")
    assert done["status"] == "completed"
    assert done["executions_result"]["output"] == ["answer 1"]


def test_a_run_saved_with_one_answer_per_character_is_finished(
    auth_client, add_version, prompt_template
):
    add_version("v1", variable_names={"topic": ["cats"]}, output=list("Hello"))

    web = auth_client.get(
        _url(prompt_template, "get-run-status/"), {"template_version": "v1"}
    )

    assert web.status_code == 200, web.content
    assert web.json()["result"]["status"] == "completed"


def test_status_counts_the_rows_of_its_own_version(
    call, auth_client, add_version, prompt_template, model_calls
):
    """The template collects the values of all versions; v1 has one row."""
    add_version("v1", variable_names={"topic": ["cats"]})
    add_version("v2", variable_names={"topic": ["dogs", "ants", "bees"]})
    where = {"id": str(prompt_template.id)}
    call("run_prompt", **where, version="v1", is_run="prompt")
    call("run_prompt", **where, version="v2", is_run="prompt")

    first = call("get_prompt_run", **where, template_version="v1")
    assert first["status"] == "completed"
    assert first["executions_result"]["output"] == ["answer 1"]
    assert first["executions_result"]["variable_names"] == {"topic": ["cats"]}
    web = auth_client.get(
        _url(prompt_template, "get-run-status/"), {"template_version": "v1"}
    )
    assert web.json()["result"]["status"] == "completed"


# --- reading and saving the text -------------------------------------------------

LONG_TEXT = "".join(f"line {number:05d}.\n" for number in range(1000))


def test_a_long_prompt_comes_back_complete_and_once(call, add_version, prompt_template):
    assert len(LONG_TEXT) == 12_000
    add_version(
        "v1",
        prompt_config_snapshot=_config(LONG_TEXT, "system"),
        is_default=True,
        # Enough output to push the answer over the size limit.
        output=["x" * 5000] * 20,
        metadata=[{}] * 20,
    )
    answer = call("get_prompt_template", id=str(prompt_template.id))

    assert answer["prompt_config"] == [_config(LONG_TEXT, "system")]
    assert json.dumps(answer, default=str).count("line 00500.") == 1
    assert "_mcp" not in answer


def test_a_run_returns_the_complete_text_and_outputs_of_the_named_version(
    call, add_version, prompt_template
):
    """list_prompt_versions only previews the text, so this reads an old version."""
    outputs = [LONG_TEXT[:5000], LONG_TEXT[5000:]]
    add_version(
        "v1",
        prompt_config_snapshot=_config(LONG_TEXT, "system"),
        variable_names={"topic": ["cats", "dogs"]},
        output=outputs,
        metadata=[{}, {}],
    )
    add_version("v2", is_default=True)
    answer = call("get_prompt_run", id=str(prompt_template.id), template_version="v1")
    assert answer["status"] == "completed"
    assert answer["executions_result"]["output"] == outputs
    assert answer["executions_result"]["prompt_config_snapshot"]["messages"] == [
        {"role": "system", "content": LONG_TEXT}
    ]
    assert "_mcp" not in answer


def test_the_answer_names_the_shown_and_the_default_version(
    call, add_version, prompt_template
):
    add_version("v1", is_default=True)
    add_version("v2", is_draft=True, prompt_config_snapshot=_config("Draft text"))
    answer = call("get_prompt_template", id=str(prompt_template.id))
    assert answer["shown_version"] == "v2"
    assert answer["shown_version_is_draft"] is True
    assert answer["default_version"] == "v1"


@pytest.mark.parametrize("is_run", [False, "prompt"])
@pytest.mark.parametrize("version", [{"version": "v1"}, {}], ids=["named", "latest"])
@pytest.mark.parametrize(
    "text",
    [
        "Be kind. Nev\u2026 [truncated]",
        "Be kind. Nev... [truncated]",
        "Be kind.\u2026 [9500 characters left out] \u2026Bye.",
        "[left out: 5120 bytes]",
        "Be kind.\n\n... [truncated 4312 chars] ...\n\nBye.",
    ],
)
def test_an_agent_cannot_save_shortened_text(
    call, add_version, prompt_template, model_calls, text, version, is_run
):
    draft = add_version("v1", is_draft=True)
    with pytest.raises(APIExecutionError, match="shortened for display") as refused:
        call(
            "run_prompt",
            id=str(prompt_template.id),
            is_run=is_run,
            prompt_config=[_config(text)],
            **version,
        )
    assert refused.value.status_code == 400
    assert model_calls == []
    draft.refresh_from_db()
    assert draft.prompt_config_snapshot == _config()
    assert PromptVersion.no_workspace_objects.count() == 1


def test_an_agent_cannot_create_a_prompt_from_shortened_text(call, auth_client):
    """create_prompt_with_text also stores text, for example a copy of a prompt."""
    draft = {
        "name": "copy",
        "prompt_config": [
            _config("Be kind.\u2026 [9500 characters left out] \u2026Bye.")
        ],
    }
    with pytest.raises(APIExecutionError, match="shortened for display") as refused:
        call("create_prompt_with_text", **draft)
    assert refused.value.status_code == 400
    assert not PromptTemplate.no_workspace_objects.filter(name="copy").exists()

    web = auth_client.post(
        "/model-hub/prompt-templates/create-draft/", draft, format="json"
    )
    assert web.status_code == 200, web.content


def test_the_web_app_can_save_a_prompt_about_truncated_text(
    auth_client, add_version, prompt_template
):
    draft = add_version("v1", is_draft=True)
    config = _config("A log that ends with [truncated] is incomplete.")
    saved = auth_client.post(
        _url(prompt_template, "run_template/"),
        {"version": "v1", "is_run": False, "prompt_config": [config]},
        format="json",
    )
    assert saved.status_code == 200, saved.content
    draft.refresh_from_db()
    assert draft.prompt_config_snapshot == config


def test_versions_are_small_rows_for_agents_and_unchanged_for_the_web(
    call, auth_client, add_version, prompt_template
):
    add_version(
        "v1",
        prompt_config_snapshot=_config(LONG_TEXT),
        output=["x" * 3000],
        commit_message="first",
        is_default=True,
    )
    (row,) = call("list_prompt_versions", id=str(prompt_template.id))["results"]
    assert row["template_version"] == "v1"
    assert row["is_default"] is True
    assert row["is_draft"] is False
    assert row["model"] == "gpt-4o-mini"
    assert row["commit_message"] == "first"
    assert row["prompt"] == LONG_TEXT[:300] + "\u2026 [truncated]"
    assert len(json.dumps(row)) < 1000

    (full,) = auth_client.get(_url(prompt_template, "versions/")).json()["results"]
    assert full["prompt_config_snapshot"]["messages"][0]["content"] == LONG_TEXT
    assert full["output"] == ["x" * 3000]


def test_a_new_prompt_with_text_takes_three_calls(call, model_calls):
    template_id = call("create_prompt_template", name="refund-agent")["id"]
    save = {
        "id": template_id,
        "version": "v1",
        "is_run": False,
        "prompt_config": [_config()],
    }
    with pytest.raises(APIExecutionError, match="Call get_prompt_template once"):
        call("run_prompt", **save)

    assert call("get_prompt_template", id=template_id)["shown_version"] == "v1"
    assert call("run_prompt", **save)["version"] == "v1"
    opened = call("get_prompt_template", id=template_id)
    assert opened["prompt_config"] == [_config()]
    assert opened["shown_version_is_draft"] is True
    assert model_calls == []


# --- clear refusals instead of odd or billed runs --------------------------------


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"variable_names": {"topic": ["a", "b"], "tone": "dry"}}, "topic: 2, tone: 1"),
        ({"variable_names": {"topic": []}}, "have no values"),
        ({}, "have no values"),
        ({"variable_names": {"topic": "a"}, "run_index": 1}, "out of range"),
    ],
    ids=["uneven", "empty", "stored-empty", "row-out-of-range"],
)
def test_an_agent_is_told_why_a_run_cannot_start(
    call, add_version, prompt_template, model_calls, arguments, message
):
    # The SDK stores an empty list for each variable of a new prompt.
    version = add_version(variable_names={"topic": []}, output=["kept"])
    with pytest.raises(APIExecutionError, match=message) as refused:
        call(
            "run_prompt",
            id=str(prompt_template.id),
            version="v1",
            is_run="prompt",
            **arguments,
        )
    assert refused.value.status_code == 400
    assert model_calls == []
    version.refresh_from_db()
    assert version.output == ["kept"]


def test_saving_the_latest_draft_keeps_the_values_that_were_not_sent(
    call, add_version, prompt_template
):
    draft = add_version(is_draft=True, variable_names={"topic": ["cats"]})
    receipt = call(
        "run_prompt",
        id=str(prompt_template.id),
        is_run=False,
        prompt_config=[_config("Tell me about {{topic}}")],
    )
    assert receipt["version"] == "v1"
    draft.refresh_from_db()
    assert draft.prompt_config_snapshot == _config("Tell me about {{topic}}")
    assert draft.variable_names == {"topic": ["cats"]}


def test_the_prompt_list_takes_the_dates_it_took_before(auth_client):
    url = "/model-hub/prompt-templates/"
    for day in ("12/25/2026", "2026-12-25", "2026-12-25T10:00:00Z", ""):
        answer = auth_client.get(url, {"created_at_after": day})
        assert answer.status_code == 200, (day, answer.content)
    assert auth_client.get(url, {"created_at_after": "monday"}).status_code == 400


# --- what an agent leaves out keeps its value ------------------------------------


def test_new_text_on_a_committed_version_keeps_the_other_fields(call, add_version):
    placeholders = {"context": [{"type": "text", "message": "Company rules"}]}
    first = add_version(variable_names={"topic": ["cats"]}, placeholders=placeholders)
    answer = call(
        "run_prompt",
        id=str(first.original_template_id),
        is_run=False,
        prompt_config=[_config("Tell me about {{topic}}")],
    )
    second = PromptVersion.no_workspace_objects.get(
        original_template=first.original_template, template_version=answer["version"]
    )
    assert second.id != first.id
    assert second.variable_names == answer["variable_names"] == {"topic": ["cats"]}
    assert second.placeholders == answer["placeholders"] == placeholders


def test_a_prompt_without_messages_does_not_replace_a_draft(call, add_version):
    draft = add_version(is_draft=True)
    with pytest.raises(APIExecutionError) as error:
        call(
            "run_prompt",
            id=str(draft.original_template_id),
            is_run=False,
            prompt_config=[{"configuration": {"model": "gpt-4o"}}],
        )
    assert error.value.status_code == 400
    draft.refresh_from_db()
    assert draft.prompt_config_snapshot == _config()


@pytest.mark.parametrize(
    "value",
    [
        "x… [7000 characters left out] …x",
        "Ada\n\n... [truncated 4312 chars] ...\n\nLin",
    ],
)
def test_a_shortened_value_does_not_replace_the_stored_one(
    call, add_version, model_calls, value
):
    stored = {"topic": ["x" * 9000]}
    version = add_version(variable_names=stored)
    with pytest.raises(APIExecutionError) as error:
        call(
            "run_prompt",
            id=str(version.original_template_id),
            version="v1",
            is_run="prompt",
            variable_names={"topic": [value]},
        )
    assert error.value.status_code == 400 and model_calls == []
    version.refresh_from_db()
    assert version.variable_names == stored


def test_a_saved_draft_answers_a_plain_value_as_one_row(
    auth_client, add_version, prompt_template
):
    add_version(is_draft=True, variable_names={"topic": "hello"})
    response = auth_client.post(
        _url(prompt_template, "run_template/"),
        {
            "name": prompt_template.name,
            "version": "v1",
            "prompt_config": [_config("Hi {{topic}}")],
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.json()["result"]["variable_names"] == {"topic": ["hello"]}


@pytest.mark.parametrize("stored", [["a", "b", "c"], []])
@pytest.mark.parametrize("is_draft", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_new_text_without_variables_runs_once(
    call, add_version, prompt_template, model_calls, stored, is_draft, named
):
    add_version(is_draft=is_draft, variable_names={"topic": stored})
    receipt = call(
        "run_prompt",
        id=str(prompt_template.id),
        is_run="prompt",
        prompt_config=[_config("Write a haiku")],
        variable_names={},
        **({"version": "v1"} if named else {}),
    )
    assert model_calls == ["Write a haiku"]
    ran = PromptVersion.no_workspace_objects.get(
        original_template=prompt_template, template_version=receipt["version"]
    )
    assert ran.variable_names == {}
    assert ran.output == ["answer 1"]


def test_new_text_alone_keeps_the_saved_rows(
    call, add_version, prompt_template, model_calls
):
    add_version(variable_names={"topic": ["a", "b"]})
    call(
        "run_prompt",
        id=str(prompt_template.id),
        version="v1",
        is_run="prompt",
        prompt_config=[_config("About {{topic}}")],
    )
    assert sorted(model_calls) == ["About a", "About b"]


def test_saving_new_text_can_clear_the_saved_rows(call, add_version, prompt_template):
    version = add_version(variable_names={"topic": ["a", "b"]})
    receipt = call(
        "run_prompt",
        id=str(prompt_template.id),
        is_run=False,
        prompt_config=[_config("Write a haiku")],
        variable_names={},
    )
    saved = PromptVersion.no_workspace_objects.get(
        original_template=prompt_template, template_version=receipt["version"]
    )
    assert saved.pk != version.pk
    assert saved.variable_names == {}
    version.refresh_from_db()
    assert version.variable_names == {"topic": ["a", "b"]}
