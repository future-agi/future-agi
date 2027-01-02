"""A v2 chat does not wait for a job by reading it again and again."""

from __future__ import annotations

import json

import pytest

from ee.agent_runtime.policy import MAX_SAME_LOOKS, Looks
from ee.falcon_ai.agent import SAME_AS_BEFORE, STILL_RUNNING_NOTE
from ee.falcon_ai.tests.test_flag_off_golden import (
    Tool,
    _managed_route,  # noqa: F401 - the managed client, whatever the machine is set to
    calls,
    generated,
    text,
)
from ee.falcon_ai.tests.test_v2_turn import (
    bare_catalogue,
    is_final,
    run_turn,
    tool_messages,
)

chat = pytest.mark.django_db(transaction=True)
RUN = ("list_run_calls", {"item": "e85290b5"})
CALL = ("get_call_execution", {"item": "eebb3ac7"})


def _job(name, *answers):
    """A read that answers one after the other, and the last one for ever."""
    left = list(answers)

    def answer(_params):
        return json.dumps(left.pop(0) if len(left) > 1 else left[0])

    return Tool(name, answer, "datasets", generated=generated("GET"))


def _at(minute, **state):
    return {"id": "e85290b5", "last_updated": f"2027-01-01T08:{minute:02}:00Z", **state}


@chat
@pytest.mark.asyncio
async def test_a_job_that_does_not_move_is_read_three_times_at_most(
    falcon_context, conversation
):
    run = _job("list_run_calls", _at(1, status="pending", calls=[]))
    turn = await run_turn(
        falcon_context,
        conversation,
        "Run it, wait until it is finished and tell me whether it passed",
        *[calls(RUN)] * 3,
        text("It is still queued. Ask me again in a few minutes."),
        registry=bare_catalogue(run),
    )
    assert len(run.ran) == MAX_SAME_LOOKS + 1 == 3
    # From the second time on the model knows that waiting does not help.
    first, second, third = tool_messages(turn.requests[-1])
    assert SAME_AS_BEFORE.strip() not in first
    assert SAME_AS_BEFORE.strip() in second and SAME_AS_BEFORE.strip() in third
    # Then it answers, with the state it has.
    assert is_final(turn.requests[-1])
    assert turn.requests[-1]["messages"][-1]["content"] == STILL_RUNNING_NOTE
    assert turn.result["content"].startswith("It is still queued.")
    assert turn.loop.run_info["finish"] == "waiting"


@chat
@pytest.mark.asyncio
async def test_a_clock_that_moves_is_no_progress(falcon_context, conversation):
    run = _job(
        "list_run_calls",
        *[
            {**_at(at, status="running"), "elapsed_seconds": at * 60}
            for at in range(1, 20)
        ],
    )
    turn = await run_turn(
        falcon_context,
        conversation,
        "Is it finished?",
        *[calls(RUN)] * 3,
        text("Still running."),
        registry=bare_catalogue(run),
    )
    assert len(run.ran) == 3 and is_final(turn.requests[-1])
    assert turn.result["content"] == "Still running."


@chat
@pytest.mark.asyncio
async def test_real_progress_may_be_followed_to_its_end(falcon_context, conversation):
    """Another state, or more rows, and it goes on."""
    run = _job(
        "list_run_calls",
        _at(1, status="queued", calls=[]),
        _at(2, status="running", calls=[]),
        _at(3, status="running", calls=["a"]),
        _at(4, status="running", calls=["a"]),
        _at(5, status="running", calls=["a", "b"]),
        _at(6, status="running", calls=["a", "b"]),
        _at(7, status="completed", calls=["a", "b"]),
    )
    turn = await run_turn(
        falcon_context,
        conversation,
        "Tell me when it is finished",
        *[calls(RUN)] * 7,
        text("It passed."),
        registry=bare_catalogue(run),
    )
    assert len(run.ran) == 7
    assert turn.result["content"] == "It passed."
    assert not is_final(turn.requests[-1])


@chat
@pytest.mark.asyncio
async def test_looks_in_turn_at_two_sides_of_it_do_not_get_around_this(
    falcon_context, conversation
):
    run = _job("list_run_calls", _at(1, status="pending"))
    call = _job("get_call_execution", {"id": "eebb3ac7", "status": "pending"})
    turn = await run_turn(
        falcon_context,
        conversation,
        "Did it pass?",
        *[calls(RUN), calls(CALL)] * 2,
        calls(RUN),
        text("Not yet."),
        registry=bare_catalogue(run, call),
    )
    assert (len(run.ran), len(call.ran)) == (3, 2)
    assert turn.result["content"] == "Not yet."


@chat
@pytest.mark.asyncio
async def test_what_is_not_at_work_and_what_was_changed_may_be_read_again(
    falcon_context, conversation
):
    done = _job("list_run_calls", _at(1, status="completed"))
    turn = await run_turn(
        falcon_context,
        conversation,
        "Look at it",
        *[calls(RUN)] * 4,
        text("Finished."),
        registry=bare_catalogue(done),
    )
    assert len(done.ran) == 4 and turn.result["content"] == "Finished."
    looks, one = Looks(), ("get_call_execution", "eebb3ac7")
    state = '{"status": "pending"}'
    assert [looks.note(one, state) for _ in range(3)] == [1, 2, 3]
    # The turn has changed something, so it may look at what came of it.
    looks.forget()
    assert looks.note(one, state) == 1


@pytest.mark.parametrize(
    ("answer", "at_work"),
    [
        ('{"status":"queued"}', True),
        ('{"execution": {"state": "RUNNING"}}', True),
        ('{"build_stage":"building"}', True),
        ("**Status:** running", True),
        ("| status | in progress |", True),
        ("Status: in progress", True),
        ('{"status":"completed"}', False),
        ('{"status":"failed","note":"still running late"}', False),
        ('{"title":"running shoes"}', False),
    ],
)
def test_what_counts_as_at_work(answer, at_work):
    assert bool(Looks().note(("read", None), answer)) is at_work
