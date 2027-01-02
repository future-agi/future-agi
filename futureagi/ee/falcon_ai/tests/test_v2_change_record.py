"""No change without a record: what was done is known in the next turn, whatever happens
to the reply, the database or the worker.

Over the real chat socket. The model and the tools are scripted, and the stream state
lives in a Redis made of a dict. ``V2_TEST_ENGINE=omega`` runs them on the Node engine.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from channels.db import database_sync_to_async
from django.db import DatabaseError, OperationalError, connection
from django.db.backends.base.base import BaseDatabaseWrapper

from ee.agent_runtime import change_record
from ee.agent_runtime.change_record import CHANGES_KEY, NOT_RECORDED
from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai import chat_metadata, consumers
from ee.falcon_ai.agent import BROKEN_CALL_ERROR, DATABASE_LOST, AgentLoop
from ee.falcon_ai.context_manager import SUMMARY_HAS_STORED_CONTENT_KEY
from ee.falcon_ai.llm_client import FalconLLMClient
from ee.falcon_ai.models import Conversation, Message
from ee.falcon_ai.stream_buffer import SILENT_SECONDS, STREAM_TTL, StreamBuffer
from ee.falcon_ai.tests.test_chat_metadata import held_from_outside
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    chat_frame,
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    HANG,
    NEW_ID,
    READ,
    ConnectorTool,
    Model,
    Tool,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    generated,
    text,
)
from ee.falcon_ai.tests.test_v2_turn import (
    V2,
    _engine_is_up,
    bare_catalogue,
    run_turn,
    tool_messages,
)
from ee.licensing.managed_ai import ManagedServiceError

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]

LEGACY = EngineChoice()
BOTH = pytest.mark.parametrize("engine", [LEGACY, V2], ids=["python", "v2"])
MAKE = ("create_dataset", {"item": "refunds"})
ASK = "Create a dataset called refunds"


class DictRedis:
    """The commands of ``StreamBuffer``. ``age`` lets time pass for a key."""

    def __init__(self):
        self.values: dict[str, object] = {}
        self.ttls: dict[str, int] = {}

    def set(self, key, value, ex=None):
        self.values[key], self.ttls[key] = value, ex

    def get(self, key):
        return self.values.get(key)

    def delete(self, key):
        self.values.pop(key, None)

    def ttl(self, key):
        return self.ttls[key] if key in self.values else -2

    def expire(self, key, seconds):
        self.ttls[key] = seconds

    def rpush(self, key, value):
        rows = self.values.setdefault(key, [])
        rows.append(value)
        return len(rows)

    def lrange(self, key, start, end):
        return self.values.get(key, [])[start:]


@pytest.fixture
def redis(monkeypatch):
    fake = DictRedis()
    monkeypatch.setattr(StreamBuffer, "_get_redis", classmethod(lambda cls: fake))
    return fake


@pytest.fixture
async def chat(socket_harness, monkeypatch, redis):
    """One chat, one browser, and what the tests look at."""
    monkeypatch.setattr(consumers, "AgentLoop", AgentLoop)
    monkeypatch.setattr(consumers, "StreamBuffer", StreamBuffer)
    monkeypatch.setattr(consumers, "_REMOTE_RUN_CHECK_SECONDS", 0.05)
    await _engine_is_up()
    world = SimpleNamespace(
        engine=V2, registry=bare_catalogue(), connectors=[], redis=redis
    )

    async def connectors(loop):
        return list(world.connectors)

    world.model = Model()
    row = socket_harness.conversation

    async def stream(payload, *args, **kwargs):
        async for chunk in world.model.stream(payload):
            yield chunk

    async def connect():
        return await socket_harness.connect()

    async def start(message, *replies, by=None):
        world.model.replies.extend(replies)
        socket, consumer = by or world.first
        consumer._agent_task = None
        frame = {**chat_frame(row), "message": message, "context": {"page": "datasets"}}
        await socket.send_json_to(frame)
        while consumer._agent_task is None:
            assert not consumer._close_sent, "the socket has closed"
            await asyncio.sleep(0.005)
        return consumer._agent_task

    async def say(message, *replies, by=None):
        task = await start(message, *replies, by=by)
        await asyncio.wait([task], timeout=60)
        assert task.done()

    async def replies():
        rows = Message._base_manager.filter(conversation=row, role="assistant")
        return [message async for message in rows.order_by("created_at", "id")]

    async def written():
        metadata = await Conversation._base_manager.values_list(
            "metadata", flat=True
        ).aget(pk=row.pk)
        return metadata.get(CHANGES_KEY, [])

    async def events(by=None):
        socket, _ = by or world.first
        got = []
        while not await socket.receive_nothing(timeout=0.05):
            got.append(await socket.receive_json_from())
        return got

    world.__dict__.update(
        row=row, connect=connect, start=start, say=say, replies=replies
    )
    world.__dict__.update(written=written, events=events, harness=socket_harness)
    with (
        patch("ee.licensing.managed_ai.stream_chat_completion", stream),
        patch("ee.falcon_ai.modes.tool_registry", world.registry),
        patch("ee.falcon_ai.agent.tool_registry", world.registry),
        patch("ee.falcon_ai.modes.check_ee_feature", lambda *a, **k: None),
        patch.object(consumers, "resolve_engine", lambda org, surface: world.engine),
        patch.object(AgentLoop, "_load_mcp_tools", connectors),
    ):
        row.title = "Datasets"
        await Conversation._base_manager.filter(pk=row.pk).aupdate(title="Datasets")
        world.first = await connect()
        yield world
        await world.first[0].disconnect()


def tool(world, name):
    return world.registry.get(name)


def sent(world, number=-1) -> str:
    return json.dumps(world.model.payloads[number]["messages"], ensure_ascii=False)


@pytest.fixture
def outage(monkeypatch):
    """``outage(seconds)``: from now on the database refuses every statement."""
    until = {"at": 0.0}
    cursor = BaseDatabaseWrapper.cursor

    def refused(self, *args, **kwargs):
        if time.monotonic() < until["at"]:
            raise OperationalError("server closed the connection unexpectedly")
        return cursor(self, *args, **kwargs)

    monkeypatch.setattr(BaseDatabaseWrapper, "cursor", refused)

    def begin(seconds=3600.0):
        until["at"] = time.monotonic() + seconds

    begin.end = lambda: until.update(at=0.0)
    return begin


async def until(condition, seconds=60.0):
    """Wait for what must happen. The limit is for a test that fails, not for a slow
    machine."""
    end = time.monotonic() + seconds
    while True:
        try:
            if value := await condition():
                return value
        except OperationalError:
            pass  # The outage meets the test as well.
        assert time.monotonic() < end, "it did not happen in time"
        await asyncio.sleep(0.02)


async def heard(chat, last, by=None):
    """What the browser got, up to the first event of the type ``last``."""
    got = []

    async def more():
        got.extend(await chat.events(by))
        return got if last in [event["type"] for event in got] else None

    return await until(more)


# ── The entry ─────────────────────────────────────────────────────────────────


async def test_a_change_is_written_down_before_it_starts_and_leaves_with_its_reply(
    chat,
):
    seen = []

    def look(params):
        row = Conversation._base_manager.get(pk=chat.row.pk)
        seen.append(row.metadata[CHANGES_KEY])
        return json.dumps({"id": NEW_ID})

    tool(chat, "create_dataset").answer = look
    await chat.say(ASK, calls(("create_dataset", MAKE[1]), MAKE), text("Made."))
    # Both calls of the step, in one write, before the first of them ran.
    assert [len(entries) for entries in seen] == [2, 2]
    first = seen[0][0]
    assert (first["tool"], first["outcome"]) == ("create_dataset", None)
    assert first["args"] == {"item": "refunds"}
    [reply] = await chat.replies()
    assert first["run"] == str(reply.pk)
    assert await chat.written() == []
    metadata = await Conversation._base_manager.values_list("metadata").aget(
        pk=chat.row.pk
    )
    assert CHANGES_KEY not in metadata[0]


@pytest.mark.parametrize(
    ("wanted", "writes"),
    [
        ([("list_datasets", {}), ("whoami", {})], 0),
        ([MAKE], 2),
        ([("create_dataset", {"item": f"d{n}"}) for n in range(10)], 2),
    ],
    ids=["reads", "one change", "ten changes"],
)
async def test_what_the_record_costs(chat, monkeypatch, wanted, writes):
    """Two writes for a step with changes, however many, and none for reading."""
    edit, done = change_record.change_key, []

    def noted(*args):
        done.append(args)
        return edit(*args)

    monkeypatch.setattr(change_record, "change_key", noted)
    await chat.say("Look at my datasets and create some", calls(*wanted), text("Ok."))
    assert len(done) == writes


async def test_no_secret_is_written_down(chat):
    seen = []

    def look(params):
        row = Conversation._base_manager.get(pk=chat.row.pk)
        seen.append(json.dumps(row.metadata))
        return "ok"

    tool(chat, "create_dataset").answer = look
    call = (MAKE[0], {"item": "refunds", "api_key": "sk-1234"})
    await chat.say(ASK, calls(call), text("Ok."))
    assert "api_key" in seen[0]
    assert "sk-1234" not in seen[0]


async def test_a_change_that_cannot_be_written_down_does_not_run(chat, monkeypatch):
    monkeypatch.setattr(change_record, "WRITE_PAUSES", (0.0, 0.01))
    tries = []

    def refused(*args):
        tries.append(1)
        raise DatabaseError("away")

    monkeypatch.setattr(change_record, "change_key", refused)
    await chat.say(
        ASK, calls(MAKE, ("list_datasets", {})), text("I could not create it.")
    )
    assert tool(chat, "create_dataset").ran == []
    # Reading needs no entry.
    assert len(tool(chat, "list_datasets").ran) == 1
    assert NOT_RECORDED in tool_messages(chat.model.payloads[1])[0]
    assert len(tries) == 2


async def test_one_failed_write_is_tried_again(chat, monkeypatch):
    edit, tries = change_record.change_key, []

    def flaky(*args):
        tries.append(1)
        if len(tries) == 1:
            raise OperationalError("server closed the connection unexpectedly")
        return edit(*args)

    monkeypatch.setattr(change_record, "change_key", flaky)
    await chat.say(ASK, calls(MAKE), text("Made."))
    assert len(tool(chat, "create_dataset").ran) == 1


# ── The next turn ─────────────────────────────────────────────────────────────


async def lost_turn(chat, outcome="unknown", **fields):
    """A turn whose worker died after the change: only its entry is there."""
    record = change_record.ChangeRecord(chat.row, str(uuid.uuid4()))
    digest = change_record_digest(MAKE[1])
    entry = record.add(tool="create_dataset", digest=digest, args=MAKE[1])
    if outcome:
        record.note(entry, outcome, fields.get("made"))
    assert await database_sync_to_async(record.write)()


def change_record_digest(args):
    from ee.falcon_ai.agent import _canonical_tool_args
    from ee.falcon_ai.change_confirmation import args_digest

    return args_digest(_canonical_tool_args(args))


async def test_the_next_turn_reads_what_a_lost_turn_started(chat):
    await lost_turn(chat, "done", made=NEW_ID)
    await chat.say("Please go on with refunds", text("I will look first."))
    [system, *_] = chat.model.payloads[0]["messages"]
    assert "create_dataset(item=refunds)" in system["content"]
    assert NEW_ID in system["content"]
    assert "check the current state" in system["content"]
    # It stays until a saved reply tells of the call, which this one does not.
    assert len(await chat.written()) == 1


@pytest.mark.parametrize("outcome", ["unknown", "done", None, "failed"])
async def test_an_exact_repeat_of_a_lost_change_needs_a_yes(chat, outcome):
    await lost_turn(chat, outcome)
    await chat.say(ASK, calls(MAKE), *([text("Made.")] if outcome == "failed" else []))
    ran = tool(chat, "create_dataset").ran
    if outcome == "failed":
        assert len(ran) == 1
        return
    assert ran == []
    [question] = await chat.replies()
    assert "Confirmation required" in question.content
    assert "started exactly this before" in question.content
    await chat.say("yes", calls(MAKE), text("Made."))
    assert len(ran) == 1


async def test_another_call_of_the_same_tool_needs_no_yes(chat):
    await lost_turn(chat)
    other = ("create_dataset", {"item": "other"})
    await chat.say("Create a dataset called other", calls(other), text("Made."))
    assert len(tool(chat, "create_dataset").ran) == 1


async def test_a_second_message_reads_what_the_first_is_doing(chat):
    """Two turns at once in one chat: neither loses or keeps the other's entries."""
    going, go = threading.Event(), threading.Event()

    def slow(params):
        going.set()
        assert go.wait(60)
        return json.dumps({"id": NEW_ID})

    tool(chat, "create_dataset").answer = slow
    second = await chat.connect()
    try:
        first = await chat.start(ASK, calls(MAKE))
        await until(lambda: asyncio.sleep(0, going.is_set()))
        update = ("update_dataset", {"item": "x"})
        await chat.say(
            "Did you create it?", calls(update), text("Not sure yet."), by=second
        )
        told = chat.model.payloads[1]["messages"][0]["content"]
        assert "create_dataset(item=refunds)" in told
        assert "may still be running" in told
        # The second reply is saved. The entry of the first is still there, alone.
        assert [e["tool"] for e in await chat.written()] == ["create_dataset"]
        chat.model.replies.append(text("Made."))
        go.set()
        await asyncio.wait([first], timeout=60)
    finally:
        go.set()
        await second[0].disconnect()
    assert len(await chat.replies()) == 2
    assert await chat.written() == []


# ── Only its own keys, on the row as it is now ────────────────────────────────

PENDING = "pending_destructive_confirmation"
REFUSED = "pending_refused_access_changes"
DROP = ("delete_dataset", {"item": "old"})
DROP_ASK = "Please delete the old dataset"


async def stored(chat, **changed):
    """The metadata in the row, after another turn has written ``changed``."""
    rows = Conversation._base_manager.filter(pk=chat.row.pk)
    metadata = await rows.values_list("metadata", flat=True).aget()
    if changed:
        metadata = {**metadata, **changed}
        await rows.aupdate(metadata=metadata)
    return metadata


@pytest.mark.parametrize("asks", ["while the change runs", "after its reply is saved"])
async def test_a_question_neither_loses_nor_brings_back_an_entry(chat, asks):
    """The other turn has changed the record since the one that asks read the chat."""
    going, go = threading.Event(), threading.Event()
    asked, hold = asyncio.Event(), asyncio.Event()

    def slow(params):
        going.set()
        assert go.wait(60)
        return json.dumps({"id": NEW_ID})

    async def by_words(payload):
        said = [m["content"] for m in payload["messages"] if m["role"] == "user"][-1]
        if DROP_ASK in str(said):
            asked.set()
            await hold.wait()
            reply = calls(DROP, say="I can. ")
        else:
            reply = text("Made.") if tool_messages(payload) else calls(MAKE)
        for chunk in reply:
            yield chunk

    chat.model.stream = by_words
    tool(chat, "create_dataset").answer = slow
    second = await chat.connect()
    try:
        if asks == "while the change runs":
            asking = await chat.start(DROP_ASK, by=second)
            await asyncio.wait_for(asked.wait(), 60)
            first = await chat.start(ASK)
            await until(lambda: asyncio.sleep(0, going.is_set()))
            hold.set()
            await asyncio.wait([asking], timeout=60)
            assert [e["tool"] for e in await chat.written()] == ["create_dataset"]
            go.set()
            await asyncio.wait([first], timeout=60)
        else:
            first = await chat.start(ASK)
            await until(lambda: asyncio.sleep(0, going.is_set()))
            asking = await chat.start(DROP_ASK, by=second)
            await asyncio.wait_for(asked.wait(), 60)
            go.set()
            await asyncio.wait([first], timeout=60)
            hold.set()
            await asyncio.wait([asking], timeout=60)
    finally:
        go.set()
        hold.set()
        await second[0].disconnect()
    assert len(await chat.replies()) == 2
    assert await chat.written() == []
    # The save of the other reply has not taken the question away.
    assert [held["tool_name"] for held in (await stored(chat))[PENDING]] == [DROP[0]]


async def test_a_late_save_does_not_bring_back_a_question_the_user_cancelled(
    chat, monkeypatch
):
    monkeypatch.setattr(consumers, "_WAIT_FOR_SAVE_SECONDS", 0.05)
    consumer = chat.first[1]
    save, back = consumer._save_assistant_message, asyncio.Event()

    async def away(*args, **kwargs):
        if not back.is_set() and "delete_dataset" in str(args[1]["tool_calls"]):
            raise OperationalError("the database is away")
        return await save(*args, **kwargs)

    monkeypatch.setattr(consumer, "_save_assistant_message", away)
    asking = await chat.start(DROP_ASK, calls(DROP, say="I can. "))
    await until(lambda: asyncio.sleep(0, consumers._SAVES_GOING_ON))
    assert PENDING in await stored(chat)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([asking], timeout=60)
    await chat.say("cancel", text("All right, it stays."))
    assert PENDING not in await stored(chat)
    back.set()
    await until(lambda: asyncio.sleep(0, not consumers._SAVES_GOING_ON))
    assert len(await chat.replies()) == 2
    assert PENDING not in await stored(chat)
    await chat.say("yes, show me the list", calls(DROP))
    assert tool(chat, "delete_dataset").ran == []


async def test_a_late_save_leaves_a_newer_summary_and_mode(chat):
    """The reply of an earlier turn arrives after the next one was saved."""
    ended = consumers.timezone.now()
    await chat.say("Hello", text("Hi."))
    newer = {"context_summary": "the newer one", "mode": "traces"}
    await Conversation._base_manager.filter(pk=chat.row.pk).aupdate(**newer)
    await stored(chat, **{SUMMARY_HAS_STORED_CONTENT_KEY: True, "hidden": True})
    late = {"id": str(uuid.uuid4()), "content": "Late.", "run_info": {}}
    copy = {"context_summary": "the older one", "total_tokens": 7, "metadata": {}}
    await chat.first[1]._save_assistant_message(
        str(chat.row.pk),
        {**late, "input_tokens": 2, "output_tokens": 3},
        mode="datasets",
        pending_updates=copy,
        again_from=ended,
        raise_unavailable=True,
    )
    assert [reply.content for reply in await chat.replies()] == ["Late.", "Hi."]
    row = await Conversation._base_manager.aget(pk=chat.row.pk)
    assert (row.context_summary, row.mode) == ("the newer one", "traces")
    assert row.metadata == {SUMMARY_HAS_STORED_CONTENT_KEY: True, "hidden": True}


@pytest.mark.parametrize("says", [True, None])
async def test_a_reply_stores_of_its_copy_only_what_its_summary_says(chat, says):
    await stored(chat, **{PENDING: [{"tool_name": "x"}], "hidden": True})
    copy = {PENDING: [{"tool_name": "gone"}], "other": 1}
    if says:
        copy[SUMMARY_HAS_STORED_CONTENT_KEY] = says
    reply = {"id": str(uuid.uuid4()), "content": "Hi.", "run_info": {}}
    await chat.first[1]._save_assistant_message(
        str(chat.row.pk),
        reply,
        pending_updates={"context_summary": "short", "metadata": copy},
    )
    wanted = {PENDING: [{"tool_name": "x"}], "hidden": True}
    if says:
        wanted[SUMMARY_HAS_STORED_CONTENT_KEY] = True
    assert await stored(chat) == wanted


def one_turn(chat):
    """What a v2 run of this chat has read at its start."""
    loop = AgentLoop(
        tool_context=SimpleNamespace(),
        conversation=Conversation._base_manager.get(pk=chat.row.pk),
    )
    loop.engine_choice = V2
    return loop


async def test_a_refusal_adds_to_those_of_another_turn(chat):
    role = {"kind": "member_role", "role": "admin"}
    one, two, three = ({**role, "email": f"{name}@b.co"} for name in "abc")
    await stored(chat, **{REFUSED: [one]})
    loop = await database_sync_to_async(one_turn)(chat)
    await stored(chat, **{REFUSED: [one, two], "hidden": True})
    await loop._write_pending_refused_access_changes([three])
    assert await stored(chat) == {REFUSED: [one, two, three], "hidden": True}


async def test_a_turn_of_the_old_loop_keeps_the_record_of_a_running_change(chat):
    """While an organization is switched, a chat can have one turn on each loop. Each
    stores only what is its own: the question here, the record there."""
    ask, make, running = asyncio.Event(), threading.Event(), threading.Event()

    def slow(params):
        running.set()
        make.wait(20)
        return json.dumps({"id": NEW_ID})

    async def stream(payload, *args, **kwargs):
        messages = payload["messages"]
        said = [m["content"] for m in messages if m["role"] == "user"][-1]
        reply = calls(MAKE) if messages[-1]["role"] == "user" else text("Made.")
        if "delete" in said:
            thinks.set()
            await ask.wait()
            reply = calls(("delete_dataset", {"item": "old"}))
        for chunk in reply:
            yield chunk

    thinks = asyncio.Event()
    chat.model.stream = stream
    tool(chat, "create_dataset").answer = slow
    chat.engine = LEGACY
    asks = await chat.start("Please delete the old one", by=await chat.connect())
    await asyncio.wait_for(thinks.wait(), 10)
    chat.engine = V2
    makes = await chat.start("Create a dataset")
    assert await asyncio.to_thread(running.wait, 10)

    [entry] = await chat.written()
    ask.set()
    await asyncio.wait([asks])
    assert await chat.written() == [entry]
    make.set()
    await asyncio.wait([makes])
    assert await chat.written() == []
    # And the end of the v2 turn leaves the question of the other one open.
    row = await Conversation._base_manager.aget(pk=chat.row.pk)
    assert [c["tool_name"] for c in row.metadata[PENDING]] == ["delete_dataset"]
    assert len(await chat.replies()) == 2


async def test_a_change_does_not_start_while_somebody_holds_the_chat(chat, monkeypatch):
    """Else it would run without a record, or all chats of the worker would wait."""
    monkeypatch.setattr(chat_metadata, "LOCK_SECONDS", 0.1)
    monkeypatch.setattr(change_record, "WRITE_PAUSES", (0.0, 0.1))
    outside = held_from_outside(chat.row)
    seen = []

    async def stream(payload, *args, **kwargs):
        seen.append(payload)
        if len(seen) == 1:
            outside.__enter__()
            threading.Timer(1.5, outside.__exit__, (None, None, None)).start()
        reply = calls(MAKE) if len(seen) == 1 else text("I could not create it.")
        for chunk in reply:
            yield chunk

    chat.model.stream = stream
    await chat.say(ASK)
    assert tool(chat, "create_dataset").ran == []
    assert NOT_RECORDED in tool_messages(seen[1])[0]
    # The reply is saved as soon as the row is free.
    [reply] = await until(chat.replies)
    assert reply.content == "I could not create it."


# ── An outcome that nobody knows ──────────────────────────────────────────────


def lose_the_database(params):
    """The change is made, and the next statement of the tool finds nobody."""
    with connection.cursor():
        pass
    connection.connection.close()
    Conversation._base_manager.exists()


async def test_a_change_that_lost_the_database_may_have_been_made(chat):
    create = tool(chat, "create_dataset")
    create.answer = lose_the_database
    await chat.say(ASK, calls(MAKE), calls(MAKE))
    # The same call again asks first, in the same turn.
    assert DATABASE_LOST in tool_messages(chat.model.payloads[1])[0]
    assert len(create.ran) == 1
    [reply] = await chat.replies()
    assert "started exactly this before" in reply.content
    [entry] = await chat.written()
    assert (entry["outcome"], entry["told"]) == ("unknown", True)
    # In the next turn too. The history tells of it, and the note does not once more.
    create.answer = json.dumps({"id": NEW_ID})
    await chat.say("What is a dataset?", text("A table."))
    assert "## Changes of this chat" not in sent(chat)
    assert "outcome unknown" in sent(chat)
    await chat.say("Please try again", calls(MAKE))
    assert len(create.ran) == 1
    # The yes ends the entry.
    await chat.say("yes", calls(MAKE), text("Made."))
    assert len(create.ran) == 2
    assert await chat.written() == []


async def test_reading_that_lost_the_database_has_failed(chat):
    tool(chat, "list_datasets").answer = lose_the_database
    await chat.say("List them", calls(("list_datasets", {})), text("I could not."))
    assert "unknown" not in tool_messages(chat.model.payloads[1])[0]


async def test_a_change_that_a_stop_cut_off_asks_before_it_is_made_again(chat):
    going, go = threading.Event(), threading.Event()

    def slow(params):
        going.set()
        assert go.wait(60)
        return "ok"

    create = tool(chat, "create_dataset")
    create.answer = slow
    update = tool(chat, "update_dataset")
    task = await chat.start(ASK, calls(MAKE, ("update_dataset", {"item": "x"})))

    def one_is_left():
        names = [t.get_coro().__qualname__ for t in asyncio.all_tasks()]
        return sum(name.endswith("_run_tool") for name in names) == 1

    await until(
        lambda: asyncio.sleep(0, going.is_set() and update.ran and one_is_left())
    )
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    go.set()
    await until(chat.replies)
    # The other change of the step was at its end, and the reply tells of it.
    [entry] = await chat.written()
    assert (entry["tool"], entry["outcome"]) == ("create_dataset", "unknown")
    await chat.say(ASK, calls(MAKE))
    assert len(create.ran) == 1
    assert "started exactly this before" in (await chat.replies())[-1].content


async def test_the_entry_of_a_lost_turn_ends_when_the_call_has_run_again(chat):
    await lost_turn(chat)
    await chat.say(ASK, calls(MAKE))
    assert len(await chat.written()) == 1
    await chat.say("yes", calls(MAKE), text("Made."))
    assert len(tool(chat, "create_dataset").ran) == 1
    assert await chat.written() == []


async def test_a_yes_for_another_call_is_none_for_a_lost_change(chat):
    """One answer covers more calls of the same kind. This one needs its own."""
    await lost_turn(chat)
    chat.connectors.append(ConnectorTool("desk_read", annotations=READ))
    other = ("create_dataset", {"item": "other"})
    await chat.say("Read ticket 7", calls(("desk_read", {})), calls(other))
    await chat.say("yes", calls(other), calls(MAKE))
    assert tool(chat, "create_dataset").ran == [{**other[1], "limit": 10}]


# ── The save ──────────────────────────────────────────────────────────────────


async def test_a_stop_that_meets_no_database_does_not_lose_the_reply(chat, outage):
    """The check of the Stop cannot read, says no, and closes the socket."""

    def make(params):
        outage()
        return json.dumps({"id": NEW_ID})

    tool(chat, "create_dataset").answer = make
    task = await chat.start(ASK, calls(MAKE, say="Creating it. "), text("Made."))
    await until(lambda: asyncio.sleep(0, consumers._SAVES_GOING_ON))
    await chat.first[0].send_json_to({"type": "stop"})
    await until(lambda: asyncio.sleep(0, chat.first[1]._workspace_closed))
    outage.end()
    await asyncio.wait([task], timeout=60)
    [reply] = await until(chat.replies)
    assert reply.content.startswith("Creating it. ")
    assert await chat.written() == []


async def test_a_database_that_takes_no_writes_for_a_moment_loses_no_reply(
    chat, monkeypatch
):
    """Postgres itself refuses, as during a failover."""
    lock, tries = consumers.FalconAIConsumer._lock_run_access_rows, []

    def locked(consumer):
        lock(consumer)
        tries.append(1)
        if len(tries) < 3:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")

    monkeypatch.setattr(consumers.FalconAIConsumer, "_lock_run_access_rows", locked)
    await chat.say(ASK, calls(MAKE), text("Made."))
    assert len(tries) == 3
    [reply] = await chat.replies()
    assert reply.tool_calls[0]["status"] == "completed"
    assert [event["type"] for event in await chat.events()][-1] == "done"


async def test_a_reply_is_saved_when_the_database_is_back(chat, outage):
    def make(params):
        outage(0.6)
        return json.dumps({"id": NEW_ID})

    tool(chat, "create_dataset").answer = make
    await chat.say(ASK, calls(MAKE, say="Creating it. "), text("Made."))
    [reply] = await until(chat.replies)
    assert reply.content.startswith("Creating it. ")
    [call] = reply.tool_calls
    assert (call["tool_name"], call["status"]) == ("create_dataset", "completed")
    assert await chat.written() == []


async def test_a_run_ends_before_a_long_outage_and_its_reply_is_saved_later(
    chat, outage, monkeypatch
):
    """The browser gets its answer. The next message comes before the save."""
    monkeypatch.setattr(consumers, "_WAIT_FOR_SAVE_SECONDS", 0.1)

    def make(params):
        outage()
        return json.dumps({"id": NEW_ID})

    tool(chat, "create_dataset").answer = make
    await chat.say(ASK, calls(MAKE), text("Made."))
    # The run is over, and its save is still being tried.
    assert consumers._SAVES_GOING_ON
    ended = time.time()
    outage.end()
    saved = await until(chat.replies)
    # In its place in the chat, not after what was said in the meantime.
    assert saved[0].created_at.timestamp() <= ended


async def test_a_reply_stored_by_a_try_that_failed_is_stored_once(chat, monkeypatch):
    """The commit went through, and the connection was lost before it could say so."""
    # The harness wraps the methods of each socket's own consumer.
    consumer = chat.first[1]
    save, tries = consumer._save_assistant_message, []

    async def lost_answer(*args, **kwargs):
        tries.append(1)
        message = await save(*args, **kwargs)
        if len(tries) == 1:
            raise OperationalError("server closed the connection unexpectedly")
        return message

    monkeypatch.setattr(consumer, "_save_assistant_message", lost_answer)
    await chat.say(ASK, calls(MAKE), text("Made."))
    assert len(tries) == 2
    # The second try finds the reply, and the browser learns that it is there.
    assert [event["type"] for event in await chat.events()][-1] == "done"
    [reply] = await chat.replies()
    row = await Conversation._base_manager.aget(pk=chat.row.pk)
    assert row.total_tokens == reply.input_tokens + reply.output_tokens


async def test_a_reply_that_cannot_be_saved_is_an_error_and_its_change_is_known(
    chat, monkeypatch
):
    monkeypatch.setattr(consumers, "_SAVE_AGAIN_SECONDS", 0.5)

    async def refused(*args, **kwargs):
        raise OperationalError("the database is away")

    monkeypatch.setattr(chat.first[1], "_save_assistant_message", refused)
    await chat.say(ASK, calls(MAKE), text("Made."))
    assert [event["type"] for event in await chat.events()][-1] == "error"
    assert StreamBuffer(chat.row.pk).get_status() == "error"
    assert await chat.replies() == []
    [entry] = await chat.written()
    assert (entry["outcome"], entry["made"]) == ("done", NEW_ID)


async def test_nothing_is_saved_for_a_user_whose_access_has_ended(chat, monkeypatch):
    """Not to be confused with an access that could not be read."""
    monkeypatch.setattr(
        consumers.FalconAIConsumer,
        "_detached_access_allowed_now",
        lambda consumer: False,
    )
    await chat.say(ASK, calls(MAKE), text("Made."))
    assert await chat.replies() == []


BAD = [
    ("NUL in a result", "a\0b", text("Made."), {}),
    ("half a character", "ok", text("Made \ud83d", "\ude00 and \ud83d."), {}),
    ("NaN", "ok", text("Made."), '{"item": "x", "score": NaN}'),
]


@BOTH
@pytest.mark.parametrize(
    ("body", "reply", "args"), [case[1:] for case in BAD], ids=[case[0] for case in BAD]
)
async def test_no_character_loses_a_reply(chat, engine, body, reply, args):
    """In the old loop too: there the reply was lost."""
    chat.engine = engine
    chat.connectors.append(ConnectorTool("desk_read", body, annotations=READ))
    await chat.say(ASK, calls(MAKE, ("desk_read", args)), reply)
    [saved] = await chat.replies()
    assert [call["tool_name"] for call in saved.tool_calls] == [MAKE[0], "desk_read"]
    assert saved.content in ("Made.", "Made 😀 and \ufffd.")


@pytest.mark.parametrize("name", ["python", "python_v2", "omega"])
@pytest.mark.parametrize(
    ("typed", "kept"),
    [("Hello \ud83d", "Hello \ufffd"), ("Hel\0lo", "Hello"), ("Hello 😀", "Hello 😀")],
    ids=["half an emoji", "NUL", "an emoji"],
)
async def test_no_character_loses_what_the_user_wrote(chat, name, typed, kept):
    """In the old loop too: there the socket closed and the message was lost."""
    chat.engine = LEGACY if name == "python" else dataclasses.replace(V2, name=name)
    await chat.say(typed, text("Hi."))
    rows = Message._base_manager.filter(conversation=chat.row, role="user")
    assert [message.content async for message in rows] == [kept]
    assert [reply.content for reply in await chat.replies()] == ["Hi."]
    [payload] = chat.model.payloads
    assert kept in json.dumps(payload["messages"][-1], ensure_ascii=False)
    json.dumps(payload, ensure_ascii=False).encode()
    assert not chat.first[1]._close_sent


async def test_half_a_character_does_not_end_the_turn(chat):
    """The next request holds the reply, and must be UTF-8."""
    cut = calls(("desk_read", {"item": "x"}), say="Let me look \ud83d")
    chat.connectors.append(ConnectorTool("desk_read", annotations=READ))
    await chat.say("Read ticket 7", cut, text("Done."))
    json.dumps(chat.model.payloads[1], ensure_ascii=False, allow_nan=False).encode()


# ── The end of a run ──────────────────────────────────────────────────────────


@BOTH
async def test_a_stop_in_the_first_moments_leaves_no_running_state(
    chat, engine, monkeypatch
):
    chat.engine = engine
    began = asyncio.Event()
    loop = asyncio.get_running_loop()
    set_status, written = StreamBuffer.set_status, []

    def noted(buffer, status):
        set_status(buffer, status)
        written.append(status)
        # First when the message is read, and again by the run.
        if written == ["running", "running"]:
            loop.call_soon_threadsafe(began.set)
            time.sleep(0.05)

    monkeypatch.setattr(StreamBuffer, "set_status", noted)
    task = await chat.start("Hello")
    await began.wait()
    # While the state is still being written.
    assert chat.first[1]._request_agent_cancel(task)
    await asyncio.wait([task], timeout=60)
    assert StreamBuffer(chat.row.pk).get_status() == "cancelled"


async def test_a_stop_right_after_a_failed_call_loses_nothing(chat, monkeypatch):
    emit = consumers.FalconAIConsumer._emit_turn_usage
    billing = asyncio.Event()

    async def slow_bill(consumer, *args):
        run = consumer._agent_task
        billing.set()
        await until(lambda: asyncio.sleep(0, run.cancelling()))
        await emit(consumer, *args)

    monkeypatch.setattr(consumers.FalconAIConsumer, "_emit_turn_usage", slow_bill)
    task = await chat.start(ASK, calls(MAKE), [ManagedServiceError("UPSTREAM", "down")])
    await asyncio.wait_for(billing.wait(), 60)
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    [reply] = await until(chat.replies)
    assert reply.tool_calls[0]["tool_name"] == "create_dataset"
    assert StreamBuffer(chat.row.pk).get_status() == "cancelled"
    await until(lambda: asyncio.sleep(0, chat.harness.billed.call_count == 1))


async def test_a_stop_while_the_last_state_is_written_leaves_no_running_state(
    chat, monkeypatch
):
    """The state "error" waits for the database thread, and the Stop overtakes it."""
    failed, loop = asyncio.Event(), asyncio.get_running_loop()
    make_async = consumers.database_sync_to_async

    def overtaken(function, *args, **kwargs):
        call = make_async(function, *args, **kwargs)
        if getattr(function, "__name__", "") != "set_status":
            return call

        async def slow(status):
            if status == "error":
                loop.call_soon(failed.set)
                await asyncio.sleep(0.2)
            return await call(status)

        return slow

    monkeypatch.setattr(consumers, "database_sync_to_async", overtaken)
    task = await chat.start(ASK, [ManagedServiceError("UPSTREAM", "down")])
    await asyncio.wait_for(failed.wait(), 60)
    assert chat.first[1]._request_agent_cancel(task)
    await asyncio.wait([task], timeout=60)
    assert StreamBuffer(chat.row.pk).get_status() == "cancelled"


# ── A dead worker ─────────────────────────────────────────────────────────────


def dead_worker(chat, silent=SILENT_SECONDS + 1):
    """The stream state as a killed worker leaves it, ``silent`` seconds later."""
    buffer = StreamBuffer(chat.row.pk)
    buffer.set_status("running")
    buffer.append_event(
        {"type": "text_delta", "data": {"delta": "Hal", "message_id": "m1"}}
    )
    buffer.beat()
    chat.redis.ttls[buffer.alive_key] = STREAM_TTL - silent
    return buffer


async def test_a_worker_that_fell_silent_is_no_running_turn(chat):
    buffer = dead_worker(chat, silent=SILENT_SECONDS - 1)
    assert buffer.get_status() == "running"
    buffer = dead_worker(chat)
    assert buffer.get_status() == "cancelled"
    # Neither a finished turn nor one of a worker with older code is meant.
    buffer.set_status("done")
    assert buffer.get_status() == "done"
    buffer.end_beats()
    buffer.set_status("running")
    assert buffer.get_status() == "running"


@pytest.mark.parametrize("asked_early", [True, False])
async def test_a_stop_gets_an_answer_when_the_worker_is_dead(chat, asked_early):
    buffer = dead_worker(chat, silent=1)
    stop = {"type": "stop", "conversation_id": str(chat.row.pk)}
    if asked_early:
        await chat.first[0].send_json_to(stop)
        await until(lambda: asyncio.sleep(0, chat.first[1]._remote_watches))
        assert await chat.events() == []
    chat.redis.ttls[buffer.alive_key] = STREAM_TTL - SILENT_SECONDS - 1
    if not asked_early:
        await chat.first[0].send_json_to(stop)
    told = await heard(chat, "stopped")
    assert [event["type"] for event in told] == ["error", "stopped"]
    assert told[0]["data"]["message_id"] == "m1"


async def test_a_stop_is_answered_once_by_a_worker_that_lives(chat):
    """The run answers itself, and nobody speaks for it."""
    task = await chat.start("Hello", [text("Hal")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    second = await chat.connect()
    try:
        with patch.object(consumers, "_ACTIVE_CONVERSATION_RUNS", {}):
            stop = {"type": "stop", "conversation_id": str(chat.row.pk)}
            await second[0].send_json_to(stop)
            await asyncio.wait([task], timeout=60)
        told = await heard(chat, "stopped", by=second)
        # Time for a second answer, which must not come.
        await asyncio.sleep(0.3)
        types = [event["type"] for event in [*told, *await chat.events(by=second)]]
    finally:
        await second[0].disconnect()
    assert types.count("stopped") == 1
    assert "error" not in types


async def test_a_browser_that_comes_back_learns_that_the_worker_died(chat):
    dead_worker(chat)
    back = {"type": "reconnect", "conversation_id": str(chat.row.pk), "last_seq": 0}
    await chat.first[0].send_json_to(back)
    told = await heard(chat, "error")
    assert told[0]["data"]["status"] == "cancelled"
    assert [event["type"] for event in told[1:]] == ["text_delta", "error"]


async def test_a_dead_worker_that_had_saved_its_reply_lost_nothing(chat):
    """It died before it could say so."""
    reply = await Message._base_manager.acreate(
        conversation=chat.row, role="assistant", content="Made."
    )
    buffer = StreamBuffer(chat.row.pk)
    event = {"type": "text_delta", "data": {"delta": "M", "message_id": str(reply.pk)}}
    buffer.set_status("running")
    buffer.append_event(event)
    buffer.beat()
    chat.redis.ttls[buffer.alive_key] = 1
    back = {"type": "reconnect", "conversation_id": str(chat.row.pk), "last_seq": 0}
    await chat.first[0].send_json_to(back)
    told = await heard(chat, "done")
    assert [event["type"] for event in told[1:]] == ["text_delta", "done"]
    assert told[-1]["data"]["message_id"] == str(reply.pk)


async def test_a_worker_that_died_at_once_leaves_no_page_waiting(chat):
    """The page unlocks only for an error that names a message."""
    buffer = StreamBuffer(chat.row.pk)
    buffer.set_status("running")
    buffer.beat()
    chat.redis.ttls[buffer.alive_key] = 1
    back = {"type": "reconnect", "conversation_id": str(chat.row.pk), "last_seq": 0}
    await chat.first[0].send_json_to(back)
    told = await heard(chat, "error")
    assert told[-1]["type"] == "error"
    assert uuid.UUID(told[-1]["data"]["message_id"])


async def test_a_stop_reaches_a_run_that_only_seemed_dead(chat):
    task = await chat.start("Hello", [text("Hal")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    buffer = StreamBuffer(chat.row.pk)
    chat.redis.ttls[buffer.alive_key] = 1
    second = await chat.connect()
    try:
        with patch.object(consumers, "_ACTIVE_CONVERSATION_RUNS", {}):
            stop = {"type": "stop", "conversation_id": str(chat.row.pk)}
            await second[0].send_json_to(stop)
            await asyncio.wait([task], timeout=60)
        assert task.done()
        await heard(chat, "stopped", by=second)
    finally:
        await second[0].disconnect()


async def test_calls_that_hang_do_not_stop_the_signs_of_life(chat, monkeypatch):
    """Python's shared pool is full, for example of calls to a server that hangs."""
    monkeypatch.setattr(consumers, "BEAT_SECONDS", 0.05)
    go, loop = threading.Event(), asyncio.get_running_loop()
    task = await chat.start("Hello", [text("Hal")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    try:
        for _ in range(100):
            loop.run_in_executor(None, go.wait, 60)
        await asyncio.sleep(0.2)
        buffer = StreamBuffer(chat.row.pk)
        chat.redis.ttls[buffer.alive_key] = 1
        await until(
            lambda: asyncio.sleep(0, chat.redis.ttls[buffer.alive_key] == STREAM_TTL),
            30,
        )
    finally:
        go.set()
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)


async def test_a_running_turn_gives_signs_of_life(chat, monkeypatch):
    monkeypatch.setattr(consumers, "BEAT_SECONDS", 0.05)
    task = await chat.start("Hello", [text("Hal")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    buffer = StreamBuffer(chat.row.pk)
    chat.redis.ttls[buffer.alive_key] = 1
    await until(
        lambda: asyncio.sleep(0, chat.redis.ttls[buffer.alive_key] == STREAM_TTL)
    )
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)
    assert buffer.alive_key not in chat.redis.values


async def test_an_old_sign_of_life_does_not_end_a_new_turn(chat, monkeypatch):
    """The new turn has not given one yet."""
    dead_worker(chat)
    monkeypatch.setattr(StreamBuffer, "beat", lambda buffer: None)
    task = await chat.start("Hello", [text("Hal")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    assert StreamBuffer(chat.row.pk).get_status() == "running"
    await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([task], timeout=60)


# ── A reply that broke off ────────────────────────────────────────────────────


async def test_nothing_of_a_broken_reply_is_part_of_the_next(chat, monkeypatch):
    """The direct route of a self-hosted chat asks again after a read timeout."""
    tries = []

    async def direct(client, messages, tools=None, **options):
        tries.append(1)
        if len(tries) == 1:
            for chunk in calls(MAKE, say="Hm. ")[:-2]:
                yield chunk
            # As the real one notes it: only a reply that had begun is asked for again.
            client._is_writing = True
            raise httpx.ReadTimeout("silent for 300 s")
        # The same place in the reply, and no arguments of its own.
        for chunk in calls(("list_datasets", "")) if len(tries) == 2 else text("Ok."):
            yield chunk

    monkeypatch.setattr(FalconLLMClient, "stream_completion", direct)
    await chat.say(ASK)
    assert len(tries) == 3
    assert tool(chat, "create_dataset").ran == []
    assert tool(chat, "list_datasets").ran == [{"item": "one", "limit": 10}]
    [reply] = await chat.replies()
    assert reply.content == "Ok."


@pytest.mark.parametrize("ended", [True, False])
async def test_a_call_without_arguments_runs_only_when_the_reply_was_at_its_end(
    falcon_context, conversation, ended
):
    """A stream can close in good order after the name of a tool. ``""`` from a reply
    that says it is complete means a call without arguments."""
    reply = calls(("create_dataset", ""))
    turn = await run_turn(
        falcon_context,
        conversation,
        ASK,
        reply if ended else reply[:-2],
        text("Ok."),
    )
    assert len(turn.registry.get("create_dataset").ran) == int(ended)
    answer = tool_messages(turn.requests[1])[0]
    assert (BROKEN_CALL_ERROR in answer) is not ended


# ── Tools that break the rules ────────────────────────────────────────────────


class _OutsideError(BaseException):
    pass


@pytest.mark.parametrize(
    "raised", [SystemExit(3), _OutsideError("x"), asyncio.CancelledError()]
)
@pytest.mark.parametrize("kind", ["native", "connector"])
async def test_a_tool_that_raises_no_exception_fails_alone(chat, kind, raised):
    def leave(params):
        raise raised

    if kind == "native":
        odd = Tool("read_odd", leave, "datasets", generated=generated("GET"))
        chat.registry.register(odd)
    else:
        chat.connectors.append(ConnectorTool("read_odd", leave, annotations=READ))
    await chat.say(ASK, calls(MAKE, ("read_odd", {})), text("One of them failed."))
    [reply] = await chat.replies()
    assert reply.content == "One of them failed."
    assert [call["status"] for call in reply.tool_calls] == ["completed", "error"]
