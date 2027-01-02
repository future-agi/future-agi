"""A reply that was stopped or failed before its first word is saved, but is no answer.

So that the model does not take its question for a new one. Whoever asks for the last
reply, or whether there is one, must not find it.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from channels.db import database_sync_to_async

from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.context_manager import without_blank_replies
from ee.falcon_ai.models import Message, Skill
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    text,
)
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    V2,
    chat,
    redis,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]

DELETE = ("delete_dataset", {"item": "refunds"})


async def stop_at_once(chat, monkeypatch, message):  # noqa: F811
    """Ask, and press Stop before the model is asked."""
    here, consumer = asyncio.Event(), chat.first[1]
    read = consumer._get_conversation_and_history

    async def slow(*args, **kwargs):
        here.set()
        await asyncio.sleep(0.2)
        return await read(*args, **kwargs)

    monkeypatch.setattr(consumer, "_get_conversation_and_history", slow)
    task = await chat.start(message)
    await asyncio.wait_for(here.wait(), 60)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    monkeypatch.setattr(consumer, "_get_conversation_and_history", read)
    blank = (await chat.replies())[-1]
    assert (blank.content, blank.tool_calls) == ("", [])


@BOTH
@pytest.mark.parametrize("first", ["stop", "failure"])
async def test_the_cluster_analysis_starts_again(chat, engine, first, monkeypatch):  # noqa: F811
    """It starts with the first answer of a chat. After a Stop the ordinary chat
    answered in its place, however often it was asked for."""
    chat.engine = engine
    await database_sync_to_async(Skill.no_workspace_objects.update_or_create)(
        slug="cluster-rca",
        organization=None,
        defaults={"name": "RCA", "is_builtin": True, "instructions": "Analyse."},
    )
    started, here = [], asyncio.Event()

    async def analysis(**kwargs):
        started.append(kwargs["user_message"])
        if len(started) == 1:
            if first == "failure":
                raise RuntimeError("the gateway is down")
            here.set()
            await asyncio.sleep(3600)
        return {"id": str(uuid.uuid4()), "content": "Root cause found."}

    monkeypatch.setattr(
        "ee.agenthub.cluster_rca.falcon_bridge.run_cluster_rca", analysis
    )
    task = await chat.start("/cluster-rca")
    if first == "stop":
        await asyncio.wait_for(here.wait(), 60)
        await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    await chat.say("/cluster-rca", text("I am the ordinary chat."))
    assert len(started) == 2
    assert (await chat.replies())[-1].content == "Root cause found."
    # Its answer is one: what comes now is for the ordinary chat.
    await chat.say("/cluster-rca")
    assert len(started) == 2


@pytest.mark.parametrize("stops", [0, 1, 4])
async def test_a_yes_after_a_stopped_yes_has_what_was_read(chat, stops, monkeypatch):  # noqa: F811
    chat.engine = V2
    chat.registry.get("list_datasets").answer = '[{"name": "refunds", "rows": 4711}]'
    await chat.say(
        "Which dataset has the most rows? Delete it.",
        calls(("list_datasets", {}), say="Looking."),
        calls(DELETE, say="It is refunds."),
    )
    for _ in range(stops):
        await stop_at_once(chat, monkeypatch, "yes")
    asked = len(chat.model.payloads)
    await chat.say("yes", calls(DELETE), text("Done."))
    assert "4711" in json.dumps(chat.model.payloads[asked]["messages"])
    assert len(chat.registry.get("delete_dataset").ran) == 1


async def test_a_stop_between_two_questions_hides_neither(chat, monkeypatch):  # noqa: F811
    """A yes that led to the next question is part of the same request."""
    chat.engine = V2
    chat.registry.get("list_datasets").answer = '[{"name": "refunds", "rows": 4711}]'
    await chat.say(
        "Delete the largest dataset, then the next one",
        calls(("list_datasets", {})),
        calls(DELETE),
    )
    await stop_at_once(chat, monkeypatch, "yes")
    other = ("delete_dataset", {"item": "orders"})
    await chat.say("yes", calls(DELETE), calls(other))
    asked = len(chat.model.payloads)
    await chat.say("yes", calls(other), text("Done."))
    assert "4711" in json.dumps(chat.model.payloads[asked]["messages"])


async def test_results_stay_readable_over_several_stops(chat, monkeypatch):  # noqa: F811
    """A turn is told of the results of the last three replies."""
    chat.engine = V2
    chat.registry.get("list_datasets").answer = '[{"name": "refunds", "rows": 4711}]'
    await chat.say("What is there?", calls(("list_datasets", {})), text("Refunds."))
    for _ in range(3):
        await stop_at_once(chat, monkeypatch, "And how many rows?")
    await chat.say("And how many rows?", text("4711."))
    request = json.dumps(chat.model.payloads[-1]["messages"])
    assert "Results from before this message" in request


@BOTH
@pytest.mark.parametrize("ended", ["stopped", "failed"])
async def test_a_stop_takes_no_picture_out_of_the_chat(chat, engine, ended):  # noqa: F811
    """A provider may have refused a picture of a message without an answer, so it is
    not sent again, nor those before it. A Stop is no refusal."""
    chat.engine = engine
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    info = {"outcome": "stopped"} if ended == "stopped" else {"outcome": "error"}
    for role, fields in (
        ("user", {"files": [{"id": first}]}),
        ("assistant", {"content": "A chart.", "output_tokens": 9}),
        ("user", {"files": [{"id": second}]}),
        ("assistant", {"run_info": info}),
    ):
        await Message._base_manager.acreate(conversation=chat.row, role=role, **fields)
    got = await chat.first[1]._answered_file_ids(str(chat.row.pk))
    assert got == ({first, second} if ended == "stopped" else set())


async def test_a_fixed_text_takes_no_picture_out_of_the_chat(chat):  # noqa: F811
    """A yes to a question that is closed is answered without a model call, so no
    provider has refused anything."""
    picture, later = str(uuid.uuid4()), str(uuid.uuid4())
    for role, fields in (
        ("user", {"files": [{"id": picture}]}),
        ("assistant", {"content": "A chart.", "output_tokens": 9}),
        ("user", {"content": "yes", "files": [{"id": later}]}),
    ):
        await Message._base_manager.acreate(conversation=chat.row, role=role, **fields)
    consumer = chat.first[1]
    reply = await AgentLoop._say_without_model(
        SimpleNamespace(), "The question is no longer open.", AsyncMock()
    )
    saved = await consumer._save_assistant_message(str(chat.row.pk), reply)

    assert saved.content == "The question is no longer open."
    got = await consumer._answered_file_ids(str(chat.row.pk))
    assert got == {picture, later}


async def test_what_counts_as_blank():
    said = {"role": "assistant", "content": "Two."}
    did = {"role": "assistant", "content": "", "tool_calls": [{"tool_name": "x"}]}
    asked = {"role": "user", "content": ""}
    blank = {"role": "assistant", "content": "[stopped]", "is_blank": True}
    old = {"role": "assistant", "content": "", "tool_calls": []}
    history = [asked, said, blank, did, old]
    assert without_blank_replies(history) == [asked, said, did]
    assert without_blank_replies(None) == []
    assert EngineChoice().v2 is False
