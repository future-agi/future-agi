import json

import pytest

from ai_tools.tools.tracing.render_widget import RenderWidgetTool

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
