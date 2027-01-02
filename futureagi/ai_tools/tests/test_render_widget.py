import json

import pytest

from ai_tools.tools.tracing.render_widget import RenderWidgetTool, drawn_widgets

pytestmark = pytest.mark.django_db


def test_rename_emits_only_supplied_fields(tool_context):
    widget = {"id": "w-lat", "type": "bar_chart", "title": "P95 latency"}
    event = {"action": "update", "widget": widget}
    result = RenderWidgetTool().run(event, tool_context)

    assert not result.is_error
    assert json.loads(result.content) == event


def test_move_emits_only_supplied_position_keys(tool_context):
    # Unsent position keys stay out of the event, so their defaults never
    # overwrite the row and spans the client already holds.
    widget = {"id": "w-lat", "type": "bar_chart", "position": {"col": 6}}
    event = {"action": "update", "widget": widget}
    result = RenderWidgetTool().run(event, tool_context)

    assert not result.is_error
    assert json.loads(result.content) == event


@pytest.mark.parametrize("action", ["update", "remove"])
@pytest.mark.parametrize("identity", [{}, {"id": ""}, {"id": "  "}])
def test_existing_widget_requires_nonblank_id(action, identity, tool_context):
    result = RenderWidgetTool().run(
        {"action": action, "widget": {"type": "bar_chart", **identity}}, tool_context
    )

    assert result.is_error
    assert result.error_code == "VALIDATION_ERROR"


@pytest.mark.parametrize("action", ["add", "replace_all"])
def test_new_widgets_keep_creation_defaults(action, tool_context):
    result = RenderWidgetTool().run(
        {"action": action, "widget": {"type": "bar_chart"}}, tool_context
    )

    assert not result.is_error
    event = json.loads(result.content)
    if action == "replace_all":
        [widget] = event["widgets"]
        assert widget["position"] is None
    else:
        widget = event["widget"]
        assert widget["position"] == {"row": 0, "col": 0, "colSpan": 12, "rowSpan": 1}
    assert widget["id"].startswith("w-")
    assert widget["config"] == {}


def test_remove_accepts_id_alone(tool_context):
    event = {"action": "remove", "widget": {"id": "w-lat"}}
    result = RenderWidgetTool().run(event, tool_context)

    assert not result.is_error
    assert json.loads(result.content) == event


# ── What the view holds ──


def drawn(tool_context, *widgets):
    tool_context.drawn_widgets = drawn_widgets(list(widgets))
    return tool_context


BARS = {"id": "w-44b893da", "type": "bar_chart", "title": "Span latency"}
PIE = {"id": "w-77aa01bc", "type": "pie_chart", "title": "Span types"}


@pytest.mark.parametrize("action", ["update", "remove"])
def test_an_unknown_widget_is_refused_with_the_known_ones(action, tool_context):
    """The page ignored it, and the user read "I have removed the pie chart"."""
    context = drawn(tool_context, BARS, PIE)
    result = RenderWidgetTool().run(
        {"action": action, "widget": {"id": "pie_chart", "type": "pie_chart"}}, context
    )
    assert result.is_error
    assert result.error_code == "VALIDATION_ERROR"
    assert "nothing was changed" in result.content
    assert "w-44b893da | bar_chart | Span latency" in result.content
    assert "w-77aa01bc | pie_chart | Span types" in result.content


def test_a_known_widget_changes_and_goes(tool_context):
    context, tool = drawn(tool_context, BARS, PIE), RenderWidgetTool()
    change = {"action": "update", "widget": {"id": BARS["id"], "type": "pie_chart"}}
    assert not tool.run(change, context).is_error
    assert context.drawn_widgets[BARS["id"]] == {
        "type": "pie_chart",
        "title": "Span latency",
    }
    gone = {"action": "remove", "widget": {"id": PIE["id"]}}
    assert not tool.run(gone, context).is_error
    assert tool.run(gone, context).is_error


def test_what_this_turn_draws_is_known(tool_context):
    context, tool = drawn(tool_context), RenderWidgetTool()
    refused = tool.run({"action": "remove", "widget": {"id": "w-1"}}, context)
    assert "no widgets" in refused.content
    added = tool.run({"action": "add", "widget": {"type": "bar_chart"}}, context)
    new = json.loads(added.content)["widget"]["id"]
    assert not tool.run({"action": "remove", "widget": {"id": new}}, context).is_error
    tool.run({"action": "replace_all", "widgets": [{**BARS, "config": {}}]}, context)
    assert list(context.drawn_widgets) == [BARS["id"]]


def test_a_page_that_says_nothing_changes_nothing(tool_context):
    assert drawn_widgets(None) is None
    assert tool_context.drawn_widgets is None
    result = RenderWidgetTool().run(
        {"action": "remove", "widget": {"id": "any"}}, tool_context
    )
    assert not result.is_error


def test_what_the_page_sends_is_bounded():
    sent = [{"id": f"w-{n}", "type": "evil", "title": "x\ny " * 90} for n in range(900)]
    known = drawn_widgets([*sent, "no", {"id": 7}])
    assert len(known) == 100
    assert known["w-0"]["type"] == "widget"
    assert len(known["w-0"]["title"]) <= 80 and "\n" not in known["w-0"]["title"]
