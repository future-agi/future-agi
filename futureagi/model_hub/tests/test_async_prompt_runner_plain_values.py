"""A workbench run over the websocket makes one billed model call per row.

Older prompts, and a run message, can hold a plain value where a list of row values
belongs. Its characters were once read as rows.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync

from model_hub.models.run_prompt import PromptVersion
from model_hub.utils import async_prompt_runner

pytestmark = pytest.mark.django_db(transaction=True)

CONFIG = {
    "messages": [{"role": "user", "content": "Say {{topic}} in {{tone}}"}],
    "configuration": {"model": "gpt-4o-mini"},
}


@pytest.fixture
def socket_run(prompt_template, prompt_version, workspace):
    """Run a version with these stored values and report what it cost."""

    def run(variable_names, run_index=None, saved=()):
        PromptVersion.no_workspace_objects.filter(pk=prompt_version.pk).update(
            prompt_config_snapshot=CONFIG,
            variable_names=variable_names,
            output=list(saved),
            metadata=[{} for _ in saved],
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


@pytest.mark.parametrize(
    ("variable_names", "texts"),
    [
        ({"topic": "cats", "tone": "verse"}, ["Say cats in verse"]),
        ({"topic": "cats", "tone": ["verse"]}, ["Say cats in verse"]),
        (
            {"topic": ["cats", "dogs"], "tone": ["verse", "prose"]},
            ["Say cats in verse", "Say dogs in prose"],
        ),
    ],
    ids=["plain", "plain-and-list", "two-rows"],
)
def test_a_socket_run_calls_the_model_once_per_row(socket_run, variable_names, texts):
    run = socket_run(variable_names)

    assert run.texts == texts
    assert run.charges == run.announced == len(texts)
    assert run.output == [f"answer {row + 1}" for row in range(len(texts))]
    assert run.errors == 0


@pytest.mark.parametrize(
    "variable_names",
    [{}, {"topic": 7}, {"topic": True}, {"topic": ""}, {"topic": None}],
    ids=["no-variables", "number", "boolean", "empty-text", "null"],
)
def test_a_value_without_characters_is_one_call_too(socket_run, variable_names):
    run = socket_run(variable_names)

    assert len(run.texts) == 1
    assert run.charges == run.announced == 1
    assert run.output == ["answer 1"]


def test_a_character_of_a_stored_value_is_not_a_row(socket_run):
    run = socket_run({"topic": "cats"}, run_index=1)

    assert run.texts == []
    assert run.charges == 0
    assert run.errors == 1


@pytest.mark.parametrize(
    ("variable_names", "rows"),
    [({"topic": "cats"}, 1), ({"topic": ["cats", "dogs"]}, 2)],
    ids=["one-answer-per-character", "fewer-rows-than-before"],
)
def test_a_new_run_replaces_all_answers_of_a_longer_run(
    socket_run, variable_names, rows
):
    run = socket_run(variable_names, saved=["on c", "on a", "on t", "on s"])

    assert run.output == [f"answer {row + 1}" for row in range(rows)]
    assert len(run.metadata) == rows


def test_a_run_without_rows_keeps_the_saved_answers(socket_run):
    run = socket_run({"topic": []}, saved=["old a", "old b"])

    assert run.texts == []
    assert run.output == ["old a", "old b"]


def test_a_run_of_one_row_keeps_the_other_answers(socket_run):
    run = socket_run({"topic": ["a", "b"]}, run_index=0, saved=["old a", "old b"])

    assert run.output == ["answer 1", "old b"]
