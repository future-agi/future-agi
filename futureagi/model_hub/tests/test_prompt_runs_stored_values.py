"""Prompt values as they are stored: how often they are billed, and how they read.

Older prompts hold a plain value where a list of row values belongs. No test imports
a helper of the fix, so each one can run against older code and fail on behaviour.
"""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync

from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.tool_generation import generate_tool_manifest, write_tool_manifest
from model_hub.models.run_prompt import PromptLabel, PromptTemplate, PromptVersion
from model_hub.utils import async_prompt_runner

REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG = REPO_ROOT / "futureagi/mcp_server/catalog"
CONFIG = {
    "messages": [{"role": "user", "content": "Say {{topic}} in {{tone}}"}],
    "configuration": {"model": "gpt-4o-mini"},
}


# --- a workbench run over the websocket ------------------------------------------


@pytest.fixture
def socket_run(prompt_template, prompt_version, workspace):
    """Run a version with these stored values and report what it cost."""

    def run(variable_names, run_index=None, saved=()):
        PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
            prompt_config_snapshot=CONFIG,
            variable_names=variable_names,
            output=list(saved),
            metadata=[{"saved": text} for text in saved],
        )
        texts = []

        def fake_model(**kwargs):
            content = kwargs["messages"][-1]["content"]
            text = content if isinstance(content, str) else content[0]["text"]

            async def answer(**_kwargs):
                texts.append(text)
                return f"answer {len(texts)}", {"metadata": {"usage": {}}}

            return SimpleNamespace(litellm_response_async=answer)

        manager = MagicMock(stop_seen=False)
        for name in (
            "notify_process_started",
            "send_error_message",
            "send_all_completed_message",
        ):
            setattr(manager, name, AsyncMock())
        manager.is_streaming_stopped = AsyncMock(return_value=False)
        charge = MagicMock()
        with (
            patch.object(async_prompt_runner, "RunPrompt", fake_model),
            patch.object(
                async_prompt_runner, "log_and_deduct_cost_for_api_request", charge
            ),
        ):
            async_to_sync(async_prompt_runner.run_template_async)(
                template=prompt_template,
                execution=PromptVersion.no_workspace_objects.get(pk=prompt_version.pk),
                organization_id=workspace.organization_id,
                version_to_run=prompt_version.template_version,
                is_run="prompt",
                run_index=run_index,
                workspace=workspace,
                ws_manager=manager,
            )
        prompt_version.refresh_from_db()
        return SimpleNamespace(
            texts=texts,
            charges=charge.call_count,
            announced=manager.notify_process_started.await_args.kwargs[
                "total_iterations"
            ],
            errors=manager.send_error_message.await_count,
            output=prompt_version.output,
            metadata=prompt_version.metadata,
        )

    return run


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("variable_names", "texts"),
    [
        ({"topic": "cats", "tone": "verse"}, ["Say cats in verse"]),
        ({"topic": "cats", "tone": ["verse"]}, ["Say cats in verse"]),
        (
            {"topic": ["cats", "dogs"], "tone": ["verse", "prose"]},
            ["Say cats in verse", "Say dogs in prose"],
        ),
        (
            {"topic": ["cats", "dogs"], "tone": ["verse"]},
            ["Say cats in verse", "Say dogs in None"],
        ),
        (
            {"topic": [], "tone": ["verse", "prose"]},
            ["Say None in verse", "Say None in prose"],
        ),
        (
            {"topic": None, "tone": ["verse", "prose"]},
            ["Say None in verse", "Say None in prose"],
        ),
        ({"topic": [], "tone": []}, []),
    ],
    ids=[
        "scalars",
        "scalar-and-list",
        "two-rows",
        "shorter-list",
        "empty-list-and-list",
        "null-and-list",
        "empty-lists",
    ],
)
def test_a_socket_run_calls_the_model_once_per_row(socket_run, variable_names, texts):
    run = socket_run(variable_names)

    assert len(run.texts) == len(texts)
    assert run.texts == texts
    assert run.charges == run.announced == len(texts)
    assert run.output == [f"answer {row + 1}" for row in range(len(texts))]
    assert run.errors == 0


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "variable_names",
    [None, {}, [], {"topic": None}, {"topic": ""}, {"topic": 7}, {"topic": {"a": 1}}],
    ids=["null", "empty", "old-list", "null-value", "empty-text", "number", "object"],
)
def test_a_socket_run_without_a_list_of_values_is_one_call(socket_run, variable_names):
    run = socket_run(variable_names)

    assert len(run.texts) == 1
    assert run.charges == run.announced == 1
    assert run.output == ["answer 1"]


@pytest.mark.django_db(transaction=True)
def test_a_character_of_a_stored_value_is_not_a_row(socket_run):
    run = socket_run({"topic": "cats"}, run_index=1)

    assert run.texts == []
    assert run.charges == 0
    assert run.errors == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("variable_names", "answers"),
    [
        ({"topic": "cats"}, ["answer 1"]),
        ({"topic": ["cats", "dogs"]}, ["answer 1", "answer 2"]),
    ],
    ids=["scalar", "shorter-list"],
)
def test_a_full_socket_run_drops_the_answers_of_rows_that_are_gone(
    socket_run, variable_names, answers
):
    """The old bug saved one answer per character of "cats"."""
    run = socket_run(variable_names, saved=["c", "a", "t", "s"])

    assert run.output == answers
    assert run.metadata == [{"usage": {}}] * len(answers)


@pytest.mark.django_db(transaction=True)
def test_a_socket_run_of_one_or_no_row_keeps_the_other_answers(socket_run):
    saved = ["old 1", "old 2", "old 3"]

    one = socket_run({"topic": ["cats", "dogs", "owls"]}, run_index=1, saved=saved)
    assert one.output == ["old 1", "answer 1", "old 3"]
    none = socket_run({"topic": []}, saved=saved)
    assert none.output == saved


# --- reading a prompt by version or label ----------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("by", ["version", "label"])
@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ({"topic": "cats"}, {"topic": ["cats"]}),
        ({"topic": ["cats", "dogs"]}, {"topic": ["cats", "dogs"]}),
        ({}, {}),
        (None, None),
        (["topic"], ["topic"]),
    ],
    ids=["scalar", "list", "empty", "null", "old-list"],
)
def test_get_by_name_shows_a_stored_scalar_as_one_row(
    auth_client, prompt_template, prompt_version, workspace, by, stored, shown
):
    PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
        variable_names=stored
    )
    lookup = {"version": prompt_version.template_version}
    if by == "label":
        label = PromptLabel.no_workspace_objects.create(
            name="canary",
            type="custom",
            organization=workspace.organization,
            workspace=workspace,
        )
        prompt_version.labels.add(label)
        lookup = {"label": "canary"}

    response = auth_client.get(
        "/model-hub/prompt-labels/get-by-name/",
        {"name": prompt_template.name, **lookup},
    )

    assert response.status_code == 200, response.content
    assert response.json()["result"]["variable_names"] == shown


# --- create_prompt_with_text -----------------------------------------------------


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
def create_prompt(tools, user, workspace):
    def _create(prompt_config):
        return executor.execute_sync(
            tools.get("create_prompt_with_text"),
            {"name": "refund-agent", "prompt_config": prompt_config},
            MCPRequestContext(user, user.organization, workspace),
        )

    return _create


@pytest.mark.django_db
@pytest.mark.parametrize(
    "entry",
    [
        "You help with refunds.",
        {},
        {"configuration": {"model": "gpt-4o-mini"}},
        {"messages": []},
        {"messages": "You help with refunds."},
        {"messages": ["You help with refunds."]},
    ],
    ids=json.dumps,
)
def test_an_agent_cannot_create_a_prompt_without_messages(create_prompt, entry):
    with pytest.raises(APIExecutionError, match="Nothing was saved") as refused:
        create_prompt([entry])

    assert refused.value.status_code == 400
    assert '"role": "user"' in str(refused.value)
    assert not PromptTemplate.no_workspace_objects.filter(name="refund-agent").exists()


@pytest.mark.django_db
def test_an_agent_can_send_the_example_of_the_refusal(create_prompt):
    with pytest.raises(APIExecutionError) as refused:
        create_prompt(["Hello"])
    message = str(refused.value)
    example = json.loads(message[message.index("[{") : message.rindex("}]") + 2])

    made = create_prompt(example)

    version = PromptVersion.no_workspace_objects.get(original_template_id=made["id"])
    assert version.prompt_config_snapshot == example[0]


@pytest.mark.django_db
def test_the_web_app_and_sdks_can_still_save_an_empty_draft(auth_client):
    response = auth_client.post(
        "/model-hub/prompt-templates/create-draft/",
        {"name": "blank", "prompt_config": [{}]},
        format="json",
    )

    assert response.status_code == 200, response.content
    assert PromptTemplate.no_workspace_objects.filter(name="blank").exists()
