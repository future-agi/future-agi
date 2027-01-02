"""The package inside a whole run: a chat turn records what it used, a judge has none."""

from __future__ import annotations

import json
import sys
from html import escape
from unittest.mock import patch

import pytest

from ee.agent_runtime import omega_driver
from ee.agent_runtime.contracts import EngineChoice
from ee.evals.llm.agent_evaluator.tests.v2_judge import PASS, judge
from ee.falcon_ai import serializers
from ee.falcon_ai.models import Conversation, FalconMemory, Message
from ee.falcon_ai.tests.test_flag_off_golden import _managed_route  # noqa: F401
from ee.falcon_ai.tests.test_v2_turn import run_turn, text

PACKAGE = "ee.falcon_ai.memory"


@pytest.fixture
def conversation(context):
    return Conversation.objects.create(
        user=context.user,
        organization=context.organization,
        workspace=context.workspace,
        title="Memories",
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "engine, setting, message, ranked_by",
    [
        ("python_v2", False, "What is value 47?", "words"),
        ("python_v2", False, "Hello", "recency"),
        ("omega", False, "What is value 47?", "words"),
        ("omega", True, "What is value 47?", "engine"),
    ],
)
async def test_the_record_names_the_memories_that_stand_in_the_prompt(
    context, remember, conversation, settings, engine, setting, message, ranked_by
):
    context.support_session = False
    settings.OMEGA_ENGINE_MEMORY = setting
    values = {f"note_{n:02d}": f"value {n} <&> " + "x" * (n * 37) for n in range(60)}
    ids = await _saved(remember, values.items())

    async def rank(query, records, limit):
        assert query == message
        return [record["id"] for record in reversed(records)]

    with patch("ee.agent_runtime.omega_driver.rank_memories", rank):
        turn = await run_turn(
            context,
            conversation,
            message,
            text("Hello."),
            engine=EngineChoice(name=engine, reason="setting"),
            expect_takeover=True,
        )
    prompt = turn.requests[0]["messages"][0]["content"]
    shown = [
        id_
        for id_, (key, value) in zip(ids, values.items(), strict=True)
        if f"- {key}: {escape(value, quote=False)}\n" in prompt
    ]
    record = turn.info["memory"]
    assert record["ranked_by"] == ranked_by
    today, on_top = record["newest"], record["used"][record["newest"] :]
    assert record["used"][:today] == ids[:today] and 15 <= today <= 20
    assert (record["asked"], record["matched"]) == (0, len(on_top))
    if ranked_by == "engine":
        # Long ones, so the characters end before the tenth.
        assert on_top[:2] == [ids[-1], ids[-2]] and 2 <= len(on_top) < 10
    elif ranked_by == "words":
        assert on_top == [ids[47]]
    else:
        assert on_top == []
    # All of them are there, the last one of today with its beginning only.
    assert set(on_top) <= set(shown) and set(shown) <= set(record["used"])
    assert len(record["used"]) - len(shown) in (0, 1)
    named = [key for key in values if f"- {key}: " in prompt]
    assert len(named) == len(record["used"])
    assert (
        prompt.count("<workspace_memory>") == prompt.count("</workspace_memory>") == 1
    )


async def _saved(remember, memories):
    from channels.db import database_sync_to_async

    return await database_sync_to_async(remember)(list(memories))


@pytest.mark.django_db(transaction=True)
def test_the_record_reaches_no_client(context, conversation):
    message = Message.objects.create(
        conversation=conversation,
        role="assistant",
        content="Hello.",
        run_info={"memory": {"used": ["marker-7f"], "ranked_by": "words"}},
    )
    checked = []
    for name, serializer in vars(serializers).items():
        model = getattr(getattr(serializer, "Meta", None), "model", None)
        one = {Message: message, Conversation: conversation}.get(model)
        if one is None:
            continue
        said = json.dumps(serializer(one).data, default=str)
        assert "marker-7f" not in said and "run_info" not in said, name
        checked.append(name)
    assert {"MessageSerializer", "ConversationDetailSerializer"} <= set(checked)
    assert Message.objects.get(pk=message.pk).run_info["memory"]["used"] == [
        "marker-7f"
    ]


@pytest.mark.parametrize("engine", ["python_v2", "omega"])
def test_a_judge_never_loads_this_package(monkeypatch, engine):
    def loaded():
        return {
            name
            for name in sys.modules
            if name == PACKAGE or name.startswith(f"{PACKAGE}.")
        }

    for name in loaded():
        monkeypatch.delitem(sys.modules, name)
    roles = []
    real = omega_driver.get_process

    def get_process(role="run"):
        roles.append(role)
        return real(role)

    monkeypatch.setattr(omega_driver, "get_process", get_process)
    monkeypatch.setattr(
        FalconMemory.objects.__class__,
        "get_queryset",
        lambda manager: pytest.fail("a judge has read the database"),
    )
    run = judge([PASS], engine=EngineChoice(name=engine, reason="setting"))
    assert (run.error, run.verdict) == (None, "Pass")
    assert "search_memory" not in run.calls[0].tools
    assert "memory" not in run.record
    assert set(roles) == ({"run"} if engine == "omega" else set())
    assert loaded() == set()
