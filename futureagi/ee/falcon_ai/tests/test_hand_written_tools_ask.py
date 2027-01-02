"""Seven hand-written tools that change something for good ask like the generated ones."""

from __future__ import annotations

import pytest

from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ee.falcon_ai.agent import _requires_turn_confirmation
from ee.falcon_ai.tests.test_one_question_per_request import LOOK, _turn
from ee.falcon_ai.tests.test_one_question_per_request import calls as calls

ALWAYS = ["delete_memory", "delete_error_feed_alert_rule"]
AFTER_READING = [
    "save_memory",
    "create_error_feed_alert_rule",
    "update_error_feed_alert_rule",
    "create_workspace",
    "update_workspace",
]


@pytest.mark.parametrize("name", ALWAYS + AFTER_READING)
def test_when_a_tool_asks(name):
    tool = registry.get(name)
    assert _requires_turn_confirmation(tool, outside_content=True)
    always = _requires_turn_confirmation(tool, outside_content=False)
    assert always is (name in ALWAYS)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "read_before", "asks"),
    [
        ("delete_memory", {"key": "deploys"}, False, True),
        ("save_memory", {"key": "deploys", "value": "On Fridays"}, False, False),
        ("save_memory", {"key": "deploys", "value": "On Fridays"}, True, True),
    ],
)
async def test_a_memory_is_not_changed_by_what_was_read(
    falcon_context, conversation, calls, monkeypatch, name, arguments, read_before, asks
):
    ran = []

    def run(params, _context):
        ran.append(params)
        return ToolResult(content="Done")

    monkeypatch.setattr(registry.get(name), "run", run, raising=False)
    call, done = (name, arguments), ("Done.", [])
    script = [*([("", [LOOK])] if read_before else []), ("", [call])]
    reply, _, history = await _turn(
        falcon_context, conversation, "Tidy up", [], *script, done
    )
    assert (reply["finish_reason"] == "confirmation_required") is asks
    assert ran == ([] if asks else [arguments])
    if asks:
        assert "the memory deploys" in reply["content"]
        agreed = f"yes, {name.partition('_')[0]} the memory deploys"
        await _turn(falcon_context, conversation, agreed, history, ("", [call]), done)
        assert ran == [arguments]
