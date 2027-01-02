from __future__ import annotations

from types import SimpleNamespace

import pytest

from ai_tools.generated import register_generated_tools
from ai_tools.registry import registry
from ee.agent_runtime.tool_effects import NATIVE_EFFECTS, effect_of
from ee.falcon_ai.agent import _is_destructive_tool, _is_internal_write_tool

# Written out a second time on purpose. ``read`` switches off the hold, the plan
# check and the refusal in a support session, and no mark on these hand-written
# tools would show a mistake in the table.
CHANGES = {
    "create_workspace": "write",
    "update_workspace": "write",
    "create_error_feed_alert_rule": "write",
    "update_error_feed_alert_rule": "write",
    "test_error_feed_alert_rule": "write",
    "start_slack_alert_install": "write",
    "submit_trace_finding": "write",
    "submit_trace_scores": "write",
    "save_memory": "write",
    "delete_memory": "write",
    "delete_error_feed_alert_rule": "delete",
    "add_workspace_member": "access",
    "invite_users": "access",
    "update_user_role": "access",
    "remove_user": "access",
    "deactivate_user": "access",
    "revoke_api_key": "access",
    "evaluate_with_agent": "spend",
}


def _all_tools():
    register_generated_tools()
    return list(registry.list_all())


def _native_tools():
    return [t for t in _all_tools() if getattr(t, "generated", None) is None]


def test_every_registered_native_tool_has_an_effect():
    missing = sorted(t.name for t in _native_tools() if t.name not in NATIVE_EFFECTS)
    assert not missing, f"native tools missing from NATIVE_EFFECTS: {missing}"


def test_the_hand_written_tools_that_change_something():
    """In the table, and as ``effect_of`` answers for the registered tool."""
    table = {name: e for name, e in NATIVE_EFFECTS.items() if e != "read"}
    assert table == CHANGES
    effects = {tool.name: effect_of(tool) for tool in _native_tools()}
    assert {name: e for name, e in effects.items() if e != "read"} == CHANGES


def test_tools_marked_as_writes_or_destructive_are_not_reads():
    """Reaches the generated tools: the old checks know none of ``CHANGES``."""
    marked = [
        t for t in _all_tools() if _is_internal_write_tool(t) or _is_destructive_tool(t)
    ]
    assert marked
    violations = sorted(t.name for t in marked if effect_of(t) == "read")
    assert not violations, f"changing tools classified as read: {violations}"


def tool(name="new_tool", category="", method=None, **annotations):
    generated = SimpleNamespace(request={"method": method}) if method else None
    return SimpleNamespace(
        name=name, category=category, generated=generated, annotations=annotations
    )


@pytest.mark.parametrize(
    ("made", "effect"),
    [
        pytest.param(tool(), "write", id="unknown tool"),
        pytest.param(tool(readOnlyHint=True), "write", id="unknown tool, own word"),
        pytest.param(tool(category="mcp_external"), "write", id="connector"),
        pytest.param(
            tool(category="mcp_external", readOnlyHint=True),
            "read",
            id="connector read",
        ),
        pytest.param(
            tool(category="mcp_external", readOnlyHint=True, destructiveHint=True),
            "delete",
            id="connector delete",
        ),
        # Somebody else's server chooses the name, so the table is not for it.
        pytest.param(
            tool("search", category="mcp_external"), "write", id="connector, our name"
        ),
        pytest.param(tool(method="GET"), "read", id="generated GET"),
        pytest.param(tool(method="POST"), "write", id="generated POST"),
        pytest.param(
            tool(method="POST", readOnlyHint=True), "read", id="generated query by POST"
        ),
        pytest.param(
            tool(method="DELETE", destructiveHint=True), "delete", id="generated delete"
        ),
    ],
)
def test_effects_of_other_tools(made, effect):
    assert effect_of(made) == effect
