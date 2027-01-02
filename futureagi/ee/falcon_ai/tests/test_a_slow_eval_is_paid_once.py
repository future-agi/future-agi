"""A saved eval that takes longer than other tools may, asked for in a chat."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from channels.db import database_sync_to_async

from ai_tools.registry import registry as real_registry
from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai.tests.test_flag_off_golden import (
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    text,
)
from ee.falcon_ai.tests.test_v2_turn import bare_catalogue, run_turn
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]


@pytest.mark.parametrize("engine", ["python", "python_v2"])
async def test_the_verdict_comes_after_one_yes_and_one_run(
    falcon_context, conversation, engine
):
    template = await database_sync_to_async(EvalTemplate.no_workspace_objects.create)(
        name="polite",
        organization=falcon_context.organization,
        workspace=falcon_context.workspace,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        model="gpt-4o-mini",
        config={"eval_type_id": "AgentEvaluator", "required_keys": ["output"]},
    )
    test_it = (
        "run_evaluation",
        {"template_id": str(template.id), "mapping": {"output": "Thank you."}},
    )
    paid, history = [], []

    def judge(*args, **kwargs):
        time.sleep(2)
        paid.append(1)
        return {"output": "Passed"}

    def impatient(loop):
        loop.BUILTIN_TOOL_TIMEOUT_SECONDS = 0.5

    ended = []
    with patch("model_hub.views.separate_evals.run_eval_func", judge):
        for message in ("Test my eval polite on: Thank you.", "yes"):
            turn = await run_turn(
                falcon_context,
                conversation,
                message,
                calls(test_it),
                text("It passed."),
                engine=EngineChoice(name=engine, reason="setting"),
                registry=bare_catalogue(real_registry.get("run_evaluation")),
                history=history,
                setup=impatient,
                context_page="evaluations",
            )
            history += [
                {"role": "user", "content": message},
                {
                    "role": "assistant",
                    "content": turn.result["content"],
                    "tool_calls": turn.result["tool_calls"],
                },
            ]
            ended += [
                call
                for call in turn.result["tool_calls"]
                if not call.get("requires_confirmation")
            ]
            if ended:
                break
    assert paid == [1]
    assert [call["status"] for call in ended] == ["completed"]
    assert "Passed" in ended[0]["result_full"]
