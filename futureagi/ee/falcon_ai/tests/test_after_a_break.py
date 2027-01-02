"""What a page is told after its connection broke, or while Redis was away.

Over the real chat socket, on today's loop and on v2. The model is scripted.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from redis import ConnectionError as RedisDown

from ee.falcon_ai import consumers
from ee.falcon_ai.serializers import MessageSerializer
from ee.falcon_ai.stream_buffer import StreamBuffer
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    chat_frame,
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_flag_off_golden import (
    HANG,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    text,
)
from ee.falcon_ai.tests.test_stopped_reply import stop_at_hang
from ee.falcon_ai.tests.test_v2_change_record import (  # noqa: F401
    BOTH,
    chat,
    redis,
    until,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.asyncio]


async def back_in_the_chat(chat, last_seq=0, **more):  # noqa: F811
    """A new connection asks for the chat; every frame it is told, in order."""
    tab = await chat.connect()
    chat_id = str(chat.row.pk)
    ask = {"type": "reconnect", "conversation_id": chat_id, "last_seq": last_seq}
    await tab[0].send_json_to({**ask, **more})
    frames = []

    async def told():
        frames.extend(await chat.events(tab))
        status = next((f for f in frames if f["type"] == "reconnect_status"), None)
        promised = status and status["data"].get("event_count", 0)
        return status and len([f for f in frames if "seq" in f]) >= promised

    await until(told)
    frames += await chat.events(tab)
    await tab[0].disconnect()
    return frames


def redis_forgets(monkeypatch, redis, word, *, for_good=False):  # noqa: F811
    """Redis does not take the frame with this word, once or from there on."""
    push, missed = redis.rpush, []

    def rpush(key, value):
        is_it = json.loads(value)["data"].get("delta") == word
        if is_it and (for_good or not missed):
            missed.append(word)
            raise RedisDown("a brief outage")
        return push(key, value)

    monkeypatch.setattr(redis, "rpush", rpush)


def words(frames):
    return [(f["seq"], f["data"]["delta"]) for f in frames if f["type"] == "text_delta"]


@BOTH
async def test_a_frame_that_redis_missed_moves_no_number(chat, engine, monkeypatch):  # noqa: F811
    """The next word got the number of the missed one, and the page left it out."""
    chat.engine = engine
    redis_forgets(monkeypatch, chat.redis, "blue ")
    await chat.say("List colors", text("red ", "blue ", "green ", "gold"))
    live = await chat.events()
    numbers = [frame["seq"] for frame in live if "seq" in frame]
    assert numbers == list(range(1, len(numbers) + 1))
    assert "".join(word for _, word in words(live)) == "red blue green gold"
    # It went in with the next one, so a page that comes back misses nothing either.
    first, blue, *_ = words(live)
    assert words(await back_in_the_chat(chat)) == words(live)
    assert words(await back_in_the_chat(chat, last_seq=first[0]))[0] == blue


def test_a_replay_goes_by_the_numbers_of_the_events(monkeypatch, redis):  # noqa: F811
    buffer = StreamBuffer("chat")
    redis_forgets(monkeypatch, redis, "lost", for_good=True)
    for seq, word in enumerate(("one", "lost"), start=1):
        buffer.append_event({"type": "text_delta", "seq": seq, "data": {"delta": word}})
    # Another worker goes on, which knows nothing of the lost one.
    other = StreamBuffer("chat")
    for seq, word in enumerate(("three", "four"), start=3):
        other.append_event({"type": "text_delta", "seq": seq, "data": {"delta": word}})
    assert words(buffer.get_events_after(1)) == [(3, "three"), (4, "four")]
    assert words(buffer.get_events_after(3)) == [(4, "four")]
    assert len(buffer.get_all_events()) == 3


@BOTH
async def test_a_refused_question_is_answered_on_a_new_connection_too(chat, engine):  # noqa: F811
    """The refusal went only to the connection that asked. A page that came back found an
    ended run without a word, and waited for ever."""
    chat.engine = engine
    chat.harness.quota.return_value = SimpleNamespace(
        allowed=False, reason="No credit left", error_code="BUDGET_PAUSED"
    )
    await chat.say("Hello!")
    [live] = [f for f in await chat.events() if f["type"] == "error"]
    [reply] = await chat.replies()
    assert live["data"]["error"] == "No credit left"
    assert live["data"]["error_code"] == "BUDGET_PAUSED"
    assert live["data"]["message_id"] == str(reply.pk)
    assert MessageSerializer().get_error(reply) == "No credit left"
    status, *replayed = await back_in_the_chat(chat)
    assert status["data"]["status"] == "error"
    assert replayed == [live]


@BOTH
@pytest.mark.parametrize("what", ["title", "answer"])
async def test_a_stop_is_replayed_as_it_was_told(chat, engine, what):  # noqa: F811
    """A Stop that only ended the work on the title came back as "Stopped. This answer
    isn't finished." under a complete answer."""
    from ee.falcon_ai.models import Conversation

    chat.engine = engine
    if what == "title":
        rows = Conversation._base_manager.filter(pk=chat.row.pk)
        await rows.aupdate(title="New conversation")
        await stop_at_hang(chat, "Hello", text("Hello!"), [HANG])
    else:
        await stop_at_hang(chat, "Hello", [text("Hello!")[0], HANG])
    [reply] = await chat.replies()
    live = await until(lambda: _stops_of(chat, chat.first))
    frames = await back_in_the_chat(chat)
    [stopped] = [f for f in frames if f["type"] == "stopped"]
    assert stopped["data"] == live[0]["data"]
    assert stopped["data"].get("finished", False) is (what == "title")
    assert MessageSerializer().get_stopped(reply) is (what == "answer")
    # Once, and as the last word.
    assert frames[-1] is stopped


async def _stops_of(chat, by):  # noqa: F811
    return [f for f in await chat.events(by) if f["type"] == "stopped"]


@BOTH
async def test_a_stop_that_redis_missed_is_told_all_the_same(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    chat.engine = engine
    push = chat.redis.rpush

    def rpush(key, value):
        if json.loads(value)["type"] == "stopped":
            raise RedisDown("a brief outage")
        return push(key, value)

    monkeypatch.setattr(chat.redis, "rpush", rpush)
    await stop_at_hang(chat, "Hello", [text("Hello!")[0], HANG])
    frames = await back_in_the_chat(chat)
    assert [f["type"] for f in frames].count("stopped") == 1


# ── A Stop is for one turn ────────────────────────────────────────────────────


async def ask(chat, name, *replies):  # noqa: F811
    """A question of a page that gives its turns a name."""
    chat.model.replies.extend(replies)
    socket, consumer = chat.first
    consumer._agent_task = None
    frame = {**chat_frame(chat.row), "message": "Write", "turn_id": name}
    await socket.send_json_to(frame)
    await until(lambda: asyncio.sleep(0, consumer._agent_task))
    return consumer._agent_task


@BOTH
@pytest.mark.parametrize("worker", ["same", "other"])
async def test_a_late_stop_ends_only_the_turn_it_names(
    chat,  # noqa: F811
    engine,
    worker,
    monkeypatch,
):
    """Stop was clicked while the connection was away. When it is back, another tab may
    have asked the next question."""
    chat.engine = engine
    if worker == "other":
        monkeypatch.setattr(consumers, "_ACTIVE_CONVERSATION_RUNS", {})
    task = await ask(chat, "turn-2", [text("Two")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    if worker == "other":
        consumers._ACTIVE_CONVERSATION_RUNS.clear()
    tab = await chat.connect()
    stop = {"type": "stop", "conversation_id": str(chat.row.pk)}
    await tab[0].send_json_to({**stop, "turn_id": "turn-1"})
    [told] = await until(lambda: _stops_of(chat, tab))
    assert told["data"] == {
        "conversation_id": str(chat.row.pk),
        "turn_id": "turn-1",
    }
    await asyncio.sleep(0.4)  # Longer than a worker needs to see a Stop of another one.
    assert not task.done()
    await tab[0].send_json_to({**stop, "turn_id": "turn-2"})
    await asyncio.wait([task], timeout=60)
    assert task.done()
    [told] = await until(lambda: _stops_of(chat, tab))
    assert told["data"]["turn_id"] == "turn-2"
    assert "finished" not in told["data"]
    await tab[0].disconnect()


@BOTH
async def test_every_frame_of_a_turn_has_its_name(chat, engine):  # noqa: F811
    chat.engine = engine
    await asyncio.wait([await ask(chat, "turn-1", text("One"))], timeout=60)
    live = [f for f in await chat.events() if "seq" in f]
    assert live[-1]["type"] == "done"
    assert {f["data"]["turn_id"] for f in live} == {"turn-1"}
    status, *replayed = await back_in_the_chat(chat)
    assert (status["data"]["status"], status["data"]["turn_id"]) == ("done", "turn-1")
    assert replayed == live
    # An older page gives none. Nothing of the turn before is said of its own.
    await chat.say("Write", text("Two"))
    status, *replayed = await back_in_the_chat(chat)
    assert all("turn_id" not in f["data"] for f in (status, *replayed))


@BOTH
async def test_a_stop_after_the_end_of_the_turn_says_that_it_is_over(chat, engine):  # noqa: F811
    chat.engine = engine
    await asyncio.wait([await ask(chat, "turn-1", text("One"))], timeout=60)
    await chat.events()
    stop = {"type": "stop", "conversation_id": str(chat.row.pk), "turn_id": "turn-1"}
    await chat.first[0].send_json_to(stop)
    [told] = await until(lambda: _stops_of(chat, chat.first))
    assert told["data"]["finished"] is True
    [reply] = await chat.replies()
    assert MessageSerializer().get_stopped(reply) is False


@BOTH
@pytest.mark.parametrize("worker", ["same", "other"])
async def test_the_first_of_two_answers_in_one_chat_can_be_stopped(
    chat,  # noqa: F811
    engine,
    worker,
    monkeypatch,
):
    """Two tabs asked. Only the newest run was known by its chat."""
    chat.engine = engine
    first = await ask(chat, "turn-a", [text("One")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    chat.model.waiting.clear()
    home, chat.first = chat.first, await chat.connect()
    second = await ask(chat, "turn-b", [text("Two")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    if worker == "other":
        monkeypatch.setattr(consumers, "_ACTIVE_CONVERSATION_RUNS", {})
        monkeypatch.setattr(consumers, "_RUNS_BY_TURN", {})
    tab = await chat.connect()
    stop = {"type": "stop", "conversation_id": str(chat.row.pk)}
    await tab[0].send_json_to({**stop, "turn_id": "turn-a"})
    await asyncio.wait([first], timeout=30)
    assert (first.done(), second.done()) == (True, False)
    await tab[0].send_json_to({**stop, "turn_id": "turn-b"})
    await asyncio.wait([second], timeout=30)
    assert second.done()
    for socket, _ in (home, tab):
        await socket.disconnect()


@BOTH
async def test_a_stop_counts_when_redis_does_not_say_how_the_run_stands(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    chat.engine = engine
    monkeypatch.setattr(consumers, "_ACTIVE_CONVERSATION_RUNS", {})
    monkeypatch.setattr(consumers, "_RUNS_BY_TURN", {})
    task = await ask(chat, "turn-1", [text("One")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    consumers._ACTIVE_CONVERSATION_RUNS.clear()
    consumers._RUNS_BY_TURN.clear()
    tab = await chat.connect()
    monkeypatch.setattr(StreamBuffer, "get_status", lambda self: None)
    stop = {"type": "stop", "conversation_id": str(chat.row.pk), "turn_id": "turn-1"}
    await tab[0].send_json_to(stop)
    await asyncio.wait([task], timeout=30)
    assert task.done()
    await tab[0].disconnect()


@BOTH
@pytest.mark.parametrize("name", ["turn-b", None])
async def test_a_page_gets_the_answer_it_asked_for_of_two(chat, engine, name):  # noqa: F811
    """It lost every word of the second one until that had as many as the first."""
    chat.engine = engine
    first = await ask(chat, "turn-a", [*text(*"abcdefghij")[:-2], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    chat.model.waiting.clear()
    home, chat.first = chat.first, await chat.connect()
    go_on, stream = asyncio.Event(), chat.model.stream

    async def waiting(payload, *args, **kwargs):
        async for chunk in stream(payload, *args, **kwargs):
            yield chunk
            if chunk["choices"] and chunk["choices"][0]["delta"].get("content") == "1":
                chat.model.waiting.set()
                await go_on.wait()

    chat.model.stream = waiting
    second = await ask(chat, "turn-b", text(*"1234"))
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    tab = await chat.connect()
    back = {"type": "reconnect", "conversation_id": str(chat.row.pk), "last_seq": 0}
    await tab[0].send_json_to({**back, **({"turn_id": name} if name else {})})
    await until(lambda: asyncio.sleep(0, tab[1]._watched_conversation_groups))
    await asyncio.sleep(0.2)
    go_on.set()
    await asyncio.wait([second], timeout=30)
    frames = await until(lambda: chat.events(tab))
    status = next(f for f in frames if f["type"] == "reconnect_status")
    assert status["data"]["turn_id"] == "turn-b"
    mine = [f for f in frames if f["data"].get("turn_id") == "turn-b"]
    assert "".join(word for _, word in words(mine)) == "1234"
    assert mine[-1]["type"] == "done"
    await home[0].send_json_to({"type": "stop"})
    await asyncio.wait([first], timeout=30)
    for socket, _ in (home, tab):
        await socket.disconnect()


@BOTH
@pytest.mark.parametrize("end", ["done", "refused", "stopped"])
async def test_the_end_of_another_answer_is_not_the_end_of_this_one(chat, engine, end):  # noqa: F811
    """A page that had come back to the first answer heard nothing more of it."""
    chat.engine = engine
    go_on, stream = asyncio.Event(), chat.model.stream

    async def waiting(payload, *args, **kwargs):
        async for chunk in stream(payload, *args, **kwargs):
            yield chunk
            if chunk["choices"] and chunk["choices"][0]["delta"].get("content") == "a":
                chat.model.waiting.set()
                await go_on.wait()

    chat.model.stream = waiting
    first = await ask(chat, "turn-a", text(*"abcd"))
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    chat.model.waiting.clear()
    tab = await chat.connect()
    back = {"type": "reconnect", "conversation_id": str(chat.row.pk), "last_seq": 0}
    await tab[0].send_json_to({**back, "turn_id": "turn-a"})
    await until(lambda: asyncio.sleep(0, tab[1]._watched_conversation_groups))
    home, chat.first = chat.first, await chat.connect()
    if end == "refused":
        allowed = chat.harness.quota.return_value
        chat.harness.quota.return_value = SimpleNamespace(allowed=False, reason="No")
    replies = {"done": [text("Two")], "stopped": [[text("Two")[0], HANG]]}
    second = await ask(chat, "turn-b", *replies.get(end, []))
    if end == "stopped":
        await asyncio.wait_for(chat.model.waiting.wait(), 60)
        await chat.first[0].send_json_to({"type": "stop"})
    await asyncio.wait([second], timeout=30)
    if end == "refused":
        chat.harness.quota.return_value = allowed
    await asyncio.sleep(0.2)
    go_on.set()
    await asyncio.wait([first], timeout=30)
    frames = []

    async def ended():
        frames.extend(await chat.events(tab))
        return any(f["type"] == "done" for f in frames)

    await until(ended)
    assert {f["data"]["turn_id"] for f in frames} == {"turn-a"}
    assert "".join(word for _, word in words(frames)) == "abcd"
    for socket, _ in (home, tab):
        await socket.disconnect()


@BOTH
@pytest.mark.parametrize("before", ["opened-again", "stopped-after-a-break"])
@pytest.mark.parametrize("worker", ["same", "other"])
async def test_a_tab_that_came_back_hears_the_stop_of_its_next_answer(
    chat,  # noqa: F811
    engine,
    before,
    worker,
    monkeypatch,
):
    """It waited for the end of the answer that it had come back to, and stayed in
    "writing" when another tab stopped the next one."""
    chat.engine = engine
    chat_id = str(chat.row.pk)
    go_on, stream = asyncio.Event(), chat.model.stream

    async def waiting(payload, *args, **kwargs):
        async for chunk in stream(payload, *args, **kwargs):
            yield chunk
            if chunk["choices"] and chunk["choices"][0]["delta"].get("content") == "a":
                chat.model.waiting.set()
                await go_on.wait()

    chat.model.stream = waiting
    first = await ask(chat, "turn-1", text(*"ab"))
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    if before == "stopped-after-a-break":
        await chat.first[0].disconnect()
        chat.first = await chat.connect()
    socket, consumer = chat.first
    back = {"type": "reconnect", "conversation_id": chat_id, "last_seq": 0}
    await socket.send_json_to({**back, "turn_id": "turn-1"})
    await until(lambda: asyncio.sleep(0, consumer._followed_turns.get(chat_id)))
    stop = {"type": "stop", "conversation_id": chat_id}
    if before == "stopped-after-a-break":
        await socket.send_json_to({**stop, "turn_id": "turn-1"})
    else:
        go_on.set()
    await asyncio.wait([first], timeout=60)
    await asyncio.sleep(0.2)
    await chat.events()
    chat.model.waiting.clear()

    second = await ask(chat, "turn-2", [text("Two")[0], HANG])
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    if worker == "other":
        monkeypatch.setattr(consumers, "_ACTIVE_CONVERSATION_RUNS", {})
        monkeypatch.setattr(consumers, "_RUNS_BY_TURN", {})
    other = await chat.connect()
    await other[0].send_json_to({**stop, "turn_id": "turn-2"})
    await asyncio.wait([second], timeout=60)
    await asyncio.sleep(0.5)  # Time for a second one.
    for tab in (chat.first, other):
        told = await _stops_of(chat, tab)
        assert [frame["data"]["turn_id"] for frame in told] == ["turn-2"]
    await other[0].disconnect()


@BOTH
async def test_a_run_is_over_though_redis_missed_its_end(chat, engine, monkeypatch):  # noqa: F811
    chat.engine = engine
    push, expire, away = chat.redis.rpush, chat.redis.expire, []

    def rpush(key, value):
        if json.loads(value)["type"] == "done":
            away.append("rpush")
            raise RedisDown("away")
        return push(key, value)

    def expire_or_not(key, seconds):
        if away == ["rpush"]:
            away.append("expire")
            raise RedisDown("away")
        return expire(key, seconds)

    monkeypatch.setattr(chat.redis, "rpush", rpush)
    monkeypatch.setattr(chat.redis, "expire", expire_or_not)
    await chat.say("Write", text("One"))
    assert StreamBuffer(chat.row.pk).get_status() == "done"


@BOTH
@pytest.mark.parametrize(
    ("how", "state"),
    [
        ("run-cancelled", "cancelled"),
        ("run-and-handler-cancelled", "cancelled"),
        ("handler-cancelled-as-it-begins", "error"),
        ("no-run", "error"),
        ("message-not-saved", "error"),
    ],
)
async def test_a_turn_without_a_run_is_ended_by_who_began_it(
    chat,  # noqa: F811
    engine,
    how,
    state,
    monkeypatch,
):
    """Between "running" and the first step of the run nobody else knows of the turn. Its
    chat read as running for five minutes, and every page that opened it waited."""
    chat.engine = engine
    socket, consumer = chat.first
    loop, handlers, states = asyncio.get_running_loop(), [], []
    handle, start = consumer._handle_chat, consumer._start_agent_run
    set_status = StreamBuffer.set_status

    async def handled(content):
        handlers.append(asyncio.ensure_future(handle(content)))
        await asyncio.wait(handlers)

    def noted(buffer, status):
        set_status(buffer, status)
        states.append(status)
        if how == "handler-cancelled-as-it-begins" and states == ["running"]:
            loop.call_soon_threadsafe(handlers[0].cancel)
            time.sleep(0.05)

    def started(coroutine):
        if how == "no-run":
            coroutine.close()
            raise RuntimeError("no task")
        task = start(coroutine)
        task.cancel()
        if how == "run-and-handler-cancelled":
            handlers[0].cancel()
        return task

    async def not_saved(*args):
        raise RuntimeError("the database is away")

    monkeypatch.setattr(StreamBuffer, "set_status", noted)
    monkeypatch.setattr(consumer, "_handle_chat", handled)
    if how in ("run-cancelled", "run-and-handler-cancelled", "no-run"):
        monkeypatch.setattr(consumer, "_start_agent_run", started)
    if how == "message-not-saved":
        monkeypatch.setattr(consumer, "_save_user_message", not_saved)
    await socket.send_json_to({**chat_frame(chat.row), "message": "Write"})
    await until(lambda: asyncio.sleep(0, len(states) > 1))
    assert states == ["running", state]
    assert consumer._turn_begun is None


@BOTH
@pytest.mark.parametrize("tab", ["same", "other"])
async def test_a_question_asked_as_a_run_is_cancelled_is_answered(
    chat,  # noqa: F811
    engine,
    tab,
    monkeypatch,
):
    """The end of the first turn is written while the second one begins."""
    chat.engine = engine
    socket, consumer = chat.first
    asked = chat.first if tab == "same" else await chat.connect()
    start, end = consumer._start_agent_run, consumer._end_unbegun_turn
    second = {**chat_frame(chat.row), "message": "Two", "turn_id": "turn-2"}
    began = []

    def cancelled_at_once(coroutine):
        monkeypatch.setattr(consumer, "_start_agent_run", start)
        task = start(coroutine)
        task.cancel()
        return task

    async def end_late(*args):
        if consumer._turn_begun and not began:
            began.append(True)
            await asked[0].send_json_to(second)
            if tab == "other":
                buffer = StreamBuffer(chat.row.pk)
                await until(lambda: asyncio.sleep(0, buffer.turn_id() == "turn-2"))
        await end(*args)

    monkeypatch.setattr(consumer, "_start_agent_run", cancelled_at_once)
    monkeypatch.setattr(consumer, "_end_unbegun_turn", end_late)
    chat.model.replies.append([text("Two")[0], HANG])
    await socket.send_json_to(
        {**chat_frame(chat.row), "message": "One", "turn_id": "turn-1"}
    )
    await asyncio.wait_for(chat.model.waiting.wait(), 60)
    assert began
    buffer = StreamBuffer(chat.row.pk)
    assert (buffer.get_status(), buffer.turn_id()) == ("running", "turn-2")
    stop = {"type": "stop", "conversation_id": str(chat.row.pk), "turn_id": "turn-2"}
    await asked[0].send_json_to(stop)
    [told] = await until(lambda: _stops_of(chat, asked))
    assert told["data"]["turn_id"] == "turn-2"
    [reply] = await chat.replies()
    assert reply.content == "Two"
    assert buffer.get_status() == "cancelled"
    if tab == "other":
        await asked[0].disconnect()


def test_a_stop_in_redis_is_for_the_turn_it_names(redis):  # noqa: F811
    buffer = StreamBuffer("chat")
    buffer.request_stop("turn-1")
    assert buffer.is_stop_requested("turn-1") is True
    # The next turn began before the request was read, with or without a name.
    assert buffer.is_stop_requested("turn-2") is False
    assert buffer.is_stop_requested() is False
    # Neither the next turn nor its Stop takes it away.
    buffer.clear()
    buffer.request_stop("turn-2")
    assert buffer.is_stop_requested("turn-1") is True
    buffer.clear()
    # A late one for an older turn is hidden from a worker that would take it for any.
    buffer.request_stop("turn-0", is_current=False)
    assert redis.get(buffer.stop_key) is None
    assert buffer.is_stop_requested("turn-0") is True
    # An older page or worker asks without one.
    buffer.request_stop()
    assert buffer.is_stop_requested("turn-2") is True
    assert buffer.is_stop_requested() is True


# ── Before the run begins, and beside an older worker ─────────────────────────


@BOTH
@pytest.mark.parametrize("then", ["wait", "stop"])
async def test_a_turn_runs_from_the_moment_its_message_is_read(
    chat,  # noqa: F811
    engine,
    then,
    monkeypatch,
):
    """While a link was fetched, a page that came back was told of the turn before, and a
    Stop was answered though the run was still to come."""
    from ee.falcon_ai import url_fetcher

    chat.engine = engine
    await asyncio.wait([await ask(chat, "turn-1", text("One"))], timeout=60)
    reading, go_on = asyncio.Event(), asyncio.Event()

    async def slowly(message):
        reading.set()
        await go_on.wait()
        return ""

    monkeypatch.setattr(url_fetcher, "fetch_urls_for_chat", slowly)
    chat.model.replies.append(text("Two"))
    frame = {**chat_frame(chat.row), "message": "Write", "turn_id": "turn-2"}
    socket, consumer = chat.first
    consumer._agent_task = None
    await socket.send_json_to(frame)
    await asyncio.wait_for(reading.wait(), 60)
    status, *replayed = await back_in_the_chat(chat)
    assert (status["data"]["status"], status["data"]["turn_id"]) == (
        "running",
        "turn-2",
    )
    assert replayed == []
    tab = await chat.connect()
    if then == "stop":
        stop = {"type": "stop", "conversation_id": str(chat.row.pk)}
        await tab[0].send_json_to({**stop, "turn_id": "turn-2"})
        await until(
            lambda: asyncio.sleep(
                0, StreamBuffer(chat.row.pk).is_stop_requested("turn-2")
            )
        )
    go_on.set()
    task = await until(lambda: asyncio.sleep(0, consumer._agent_task))
    await asyncio.wait([task], timeout=60)
    replies = await chat.replies()
    assert MessageSerializer().get_stopped(replies[-1]) is (then == "stop")
    await tab[0].disconnect()


@BOTH
async def test_a_message_that_is_refused_leaves_no_running_turn(
    chat,  # noqa: F811
    engine,
    monkeypatch,
):
    chat.engine = engine
    socket, consumer = chat.first

    async def refused(*args):
        return None

    monkeypatch.setattr(consumer, "_save_user_message", refused)
    await socket.send_json_to({**chat_frame(chat.row), "message": "Write"})
    buffer = StreamBuffer(chat.row.pk)
    await until(lambda: asyncio.sleep(0, buffer.get_status() == "error"))


def test_the_name_of_a_turn_goes_with_its_run(redis):  # noqa: F811
    buffer = StreamBuffer("chat")
    buffer.clear()
    buffer.name_turn("turn-1")
    buffer.set_status("running")
    assert buffer.turn_id() == "turn-1"
    buffer.append_event({"type": "done", "seq": 1, "data": {"turn_id": "turn-1"}})
    assert buffer.turn_id() == "turn-1"
    # An older worker does not know the key, so it stays when its run begins.
    redis.delete(buffer.stream_key)
    StreamBuffer("chat").append_event({"type": "text_delta", "seq": 1, "data": {}})
    assert buffer.turn_id() is None


def test_an_event_that_was_written_without_an_answer_is_not_written_twice(
    monkeypatch,
    redis,  # noqa: F811
):
    buffer, push = StreamBuffer("chat"), redis.rpush

    def rpush(key, value):
        push(key, value)
        if "two" in value:
            raise RedisDown("the connection broke before the answer")

    for seq, word in enumerate(("one", "two", "three"), start=1):
        monkeypatch.setattr(redis, "rpush", rpush if word == "two" else push)
        buffer.append_event({"type": "text_delta", "seq": seq, "data": {"delta": word}})
    assert words(buffer.get_all_events()) == [(1, "one"), (2, "two"), (3, "three")]


@BOTH
async def test_a_late_answer_to_a_stop_names_its_turn(chat, engine):  # noqa: F811
    """It came into the next question, which the page then took for stopped."""
    chat.engine = engine
    chat_id = str(chat.row.pk)
    await asyncio.wait([await ask(chat, "turn-1", text("One"))], timeout=60)
    tab = await chat.connect()
    tab[1]._stops_asked[chat_id] = "turn-1"
    await tab[1]._tell_when_remote_run_ends(chat_id)
    [told] = await until(lambda: _stops_of(chat, tab))
    assert told["data"] == {
        "conversation_id": chat_id,
        "turn_id": "turn-1",
        "finished": True,
    }
    # Whoever has heard the end of the run needs no answer any more.
    tab[1]._stops_asked[chat_id] = "turn-1"
    event = {"type": "done", "seq": 99, "data": {"conversation_id": chat_id}}
    await tab[1].falcon_stream_event(
        {
            "conversation_id": chat_id,
            "event": event,
            "owner_user_id": str(tab[1].user.id),
            "ends_run": True,
        }
    )
    assert tab[1]._stops_asked == {}
    await tab[0].disconnect()
