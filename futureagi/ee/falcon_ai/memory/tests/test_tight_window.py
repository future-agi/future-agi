"""A chat that nearly fills the window: never less than the old loop shows, and never a
refusal where the old loop answers. What v2 has added gives way first."""

from __future__ import annotations

import re

import pytest
from asgiref.sync import sync_to_async

from ai_tools.generated import register_generated_tools
from ai_tools.registry import registry
from ee.agent_runtime.contracts import EngineChoice
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.models import Conversation, FalconMemory
from ee.falcon_ai.prompt_builder import MEMORY_BLOCK_CLOSE, MEMORY_BLOCK_OPEN
from ee.falcon_ai.tests.test_flag_off_golden import _managed_route  # noqa: F401
from ee.falcon_ai.tests.test_v2_turn import run_turn, text
from ee.falcon_ai.toolkit.base import schema_tokens

pytestmark = pytest.mark.django_db(transaction=True)

FILE = "plain words of a file " * 909  # as much of one as a chat reads
INDEX = "TOOL INDEX"
# The schemas of its tools take no room from the prompt, so its end can be counted.
FEW_TOOLS = "prompts"


def talk(kind):
    """What came before, as the consumer hands it on."""
    if kind == "new":
        return []
    if kind == "many tools":
        # The largest ones of other pages: their schemas come on top of this one's.
        largest = sorted(registry.list_all(), key=schema_tokens)[-12:]
        used = [{"tool_name": one.name, "status": "completed"} for one in largest]
        return [
            {"role": "user", "content": "Look at everything."},
            {"role": "assistant", "content": "Done.", "tool_calls": used},
        ]
    ids = [
        {"id": f"{n:08d}-2b7c-4d53-8f0b-6f6d0c1b7e21", "name": f"trace {n}"}
        for n in range(40)
    ]
    call = {
        "tool_name": "search_traces",
        "status": "completed",
        "result_summary": "40 traces",
        "facts": {"ids": ids},
    }
    names = " ".join(one["name"] for one in ids)
    turns = []
    for n in range(4):
        turns += [
            {"role": "user", "content": f"{n}: show me {names} " + "w" * 2_000},
            {"role": "assistant", "content": names, "tool_calls": [call, call]},
        ]
    return turns


@pytest.fixture
def ask(context):
    register_generated_tools()
    context.support_session = False
    context.asked_memories = context.replaced_memories = None

    async def one_turn(message, history, engine, page="datasets"):
        conversation = await sync_to_async(Conversation.objects.create)(
            user=context.user,
            organization=context.organization,
            workspace=context.workspace,
            title="Tight",
        )
        turn = await run_turn(
            context,
            conversation,
            message,
            text("Fine."),
            engine=EngineChoice(name=engine, reason="setting"),
            registry=registry,
            context_page=page,
            history=[dict(one) for one in history],
            expect_takeover=True,
        )
        return turn, turn.requests[0]["messages"] if turn.requests else None

    return one_turn


def shown(messages) -> str:
    """The lines of the memories in a prompt."""
    prompt = messages[0]["content"]
    if MEMORY_BLOCK_OPEN not in prompt:
        return ""
    return prompt.split(MEMORY_BLOCK_OPEN)[1].split(MEMORY_BLOCK_CLOSE)[0]


@pytest.fixture
def rules(remember):
    """Twenty that the old loop shows, and older ones that only v2 can show."""
    memories = [
        (f"rule {n}", (f"Never do thing number {n} without Ada. " * 10)[:370])
        for n in range(30)
    ]
    remember([*memories, ("prod", "Never touch prod.")])
    FalconMemory.no_workspace_objects.filter(key="prod").update(source="user")


@pytest.mark.parametrize("files", range(15, 23))
@pytest.mark.parametrize("kind", ["new", "a chat with tools", "many tools"])
async def test_never_less_than_the_old_loop(ask, rules, files, kind):
    """All three loops with 15 to 22 full text files in the message. The page of the
    agents offers so many tools that their schemas take room from the prompt."""
    message = "\n\n".join(["What do the files say?", *[FILE] * files])
    page = "agents" if kind == "many tools" else "datasets"
    history = talk(kind)
    old, before = await ask(message, history, "python", page)
    for engine in ("python_v2", "omega"):
        turn, messages = await ask(message, history, engine, page)
        if before is None:
            # Neither can answer: the message alone is too long.
            assert files >= 21 and "context budget" in old.result["content"]
            continue
        assert turn.result["content"] == "Fine.", (engine, files)
        assert messages[-1]["content"] == before[-1]["content"]
        # Every memory that the old loop shows, one of them maybe with less cut off.
        for line in shown(before).splitlines():
            assert line.removesuffix("...") in shown(messages), (engine, files, line)
        # And every message of the chat.
        assert len(messages) >= len(before), (engine, files)
        record = turn.info["memory"]
        assert ("prod" in shown(messages)) is (record["asked"] == 1)


@pytest.mark.parametrize(
    ("step", "on_top", "index", "gave_up"),
    [("fits", True, True, None), ("near", False, True, 1), ("full", False, False, 2)],
)
async def test_what_v2_has_added_gives_way_in_its_order(
    ask, rules, step, on_top, index, gave_up
):
    """First the memories on top, then the index of the tools."""
    await FalconMemory.no_workspace_objects.filter(
        key__in=[f"rule {n}" for n in range(20, 24)]
    ).aupdate(source="user")
    _, messages = await ask("Hello", [], "python_v2", FEW_TOOLS)
    longest = 420_000 - len(messages[0]["content"])
    added = len(shown(messages).split("- rule 19: ")[1]) - 370
    assert added > 1_500
    length = {"fits": -500, "near": added // 2, "full": added + 500}[step]
    message = "w" * (longest + length)
    turn, messages = await ask(message, [], "python_v2", FEW_TOOLS)
    prompt = messages[0]["content"]
    assert ("- prod: " in prompt) is on_top
    assert (INDEX in prompt) is index
    assert len(re.findall(r"(?m)^- rule", prompt)) == 20 + 4 * on_top
    # The record says what the model has read, and not what was found for it.
    record = turn.info["memory"]
    assert (record["newest"], record["asked"]) == (20, 5 * on_top)
    names = "rule 20, rule 21, rule 22, rule 23, prod"
    assert (f"(A person asked to save: {names})" in prompt) is on_top
    assert turn.info.get("gave_up") == gave_up
    assert turn.finished[0].get("gave_up") == gave_up
    # Without the index the prompt does not send the model there.
    assert ("The index below names" in prompt) is index
    assert "tool_search" in prompt


@pytest.mark.parametrize("engine", ["python_v2", "omega"])
async def test_an_old_message_goes_only_where_the_old_loop_drops_it(ask, engine):
    history = [
        {"role": "user" if n % 2 == 0 else "assistant", "content": f"{n} " + "w" * 3900}
        for n in range(11)
    ]
    counts = []
    for length in (300_000, 360_000, 380_000, 400_000):
        message = "Compare my datasets. " + "z" * length
        _, before = await ask(message, history, "python")
        _, messages = await ask(message, history, engine)
        assert len(messages) >= len(before)
        counts.append(len(before))
    assert counts[0] == 13 > counts[-1]


async def test_it_answers_up_to_the_last_character_that_the_old_loop_does(ask, rules):
    """On the page with the most tools, where v2 has the least room."""
    history = talk("many tools")
    _, messages = await ask("Hello", history, "python", "agents")
    base = len(messages[0]["content"].replace(shown(messages), ""))
    refused = 0
    for left in (9_000, 4_000, 1_000, 100, 0, -100, -2_000):
        message = "w" * (420_000 - base - left)
        _, before = await ask(message, history, "python", "agents")
        for engine in ("python_v2", "omega"):
            _, messages = await ask(message, history, engine, "agents")
            if before is None:
                continue
            assert messages is not None, (engine, left)
            for line in shown(before).splitlines():
                assert line.removesuffix("...") in shown(messages), (engine, left)
        refused += before is None
    assert 1 <= refused <= 4


async def test_the_note_on_open_changes_takes_its_room_from_no_answer(
    ask, rules, monkeypatch
):
    """What v2 must say of changes without an outcome comes after the memories were
    counted, so it has to be in that count."""
    _, messages = await ask("Hello", [], "python", FEW_TOOLS)
    base = len(messages[0]["content"].replace(shown(messages), ""))
    monkeypatch.setattr(
        AgentLoop, "_open_changes_note", lambda loop, turn: "\n\n" + "n" * 7_000
    )
    for left in (5_000, 2_000, 500):
        message = "w" * (420_000 - base - left)
        _, before = await ask(message, [], "python", FEW_TOOLS)
        _, messages = await ask(message, [], "python_v2", FEW_TOOLS)
        assert "n" * 7_000 in messages[0]["content"]
        for line in shown(before).splitlines():
            assert line.removesuffix("...") in shown(messages), left
