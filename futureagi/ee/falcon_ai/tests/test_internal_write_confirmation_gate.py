"""Unit tests for turn confirmation gating of internal mutating tools."""

from __future__ import annotations

from types import SimpleNamespace

from ee.falcon_ai.agent import _is_internal_write_tool, _requires_turn_confirmation


def test_internal_mutating_tool_requires_confirmation_after_outside_content() -> None:
    tool = SimpleNamespace(
        name="update_dataset",
        category="datasets",
        annotations={"readOnlyHint": False, "destructiveHint": False},
    )

    assert _is_internal_write_tool(tool) is True
    assert _requires_turn_confirmation(tool, outside_content=False) is False
    assert _requires_turn_confirmation(tool, outside_content=True) is True


def test_internal_is_read_only_false_property_requires_confirmation() -> None:
    tool = SimpleNamespace(
        name="create_prompt",
        category="prompts",
        is_read_only=False,
    )

    assert _is_internal_write_tool(tool) is True
    assert _requires_turn_confirmation(tool, outside_content=False) is False
    assert _requires_turn_confirmation(tool, outside_content=True) is True


def test_read_only_and_trace_finding_tools_are_not_paused() -> None:
    read_tool = SimpleNamespace(
        name="get_dataset",
        category="datasets",
        annotations={"readOnlyHint": True},
    )
    unannotated_read = SimpleNamespace(
        name="read_trace_span",
        category="tracing",
    )
    finding_tool = SimpleNamespace(
        name="submit_trace_finding",
        category="error_feed",
        annotations={"readOnlyHint": False},
    )

    for tool in (read_tool, unannotated_read, finding_tool):
        assert _is_internal_write_tool(tool) is False
        assert _requires_turn_confirmation(tool, outside_content=True) is False
