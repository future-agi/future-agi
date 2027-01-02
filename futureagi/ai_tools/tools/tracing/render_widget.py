import json
import uuid
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.registry import register_tool

VALID_WIDGET_TYPES = [
    "bar_chart",
    "line_chart",
    "area_chart",
    "pie_chart",
    "donut_chart",
    "heatmap",
    "radar_chart",
    "metric_card",
    "key_value",
    "markdown",
    "code_block",
    "data_table",
    "json_tree",
    "timeline",
    "agent_graph",
    "span_tree",
    "screenshot_annotated",
]


MAX_DRAWN_WIDGETS = 100


class WidgetPosition(PydanticBaseModel):
    row: int = Field(default=0, description="Grid row (0-indexed)")
    col: int = Field(default=0, description="Grid column (0-11, 12-column grid)")
    colSpan: int = Field(default=6, description="How many columns to span (1-12)")
    rowSpan: int = Field(default=1, description="How many rows to span")


class WidgetConfig(PydanticBaseModel):
    id: Optional[str] = Field(
        default=None,
        description="Existing widget ID for update/remove. Generated for new widgets.",
    )
    type: str = Field(
        description=f"Widget type. One of: {', '.join(VALID_WIDGET_TYPES)}"
    )
    title: Optional[str] = Field(
        default=None, description="Widget title displayed above the visualization"
    )
    position: Optional[WidgetPosition] = Field(
        default=None,
        description="Grid position. Uses 12-column grid. row=0,col=0,colSpan=6 takes left half of first row.",
    )
    config: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Static widget config (data embedded directly). Use for one-off display.\n"
            "- bar_chart/line_chart/area_chart: {series: [{name, data}], categories: []}\n"
            "- pie_chart/donut_chart: {series: [numbers], labels: []}\n"
            "- metric_card: {value, subtitle?, trend?, trendDirection?}\n"
            "- key_value: {items: [{key, value}]}\n"
            "- markdown: {content: 'markdown string'}\n"
            "- data_table: {columns: [{field, headerName}], rows: [{...}]}\n"
            "- timeline/agent_graph/span_tree: {spans: 'from_trace'}\n"
        ),
    )
    dataBinding: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "PREFERRED: Dynamic data binding that resolves against any trace.\n"
            "Makes saved views reusable across traces. Use INSTEAD of static config.\n\n"
            "Binding formats by type:\n"
            "- bar_chart/line_chart/area_chart:\n"
            "  {seriesFromSpans: {name: 'Latency', valuePath: 'latency_ms'},\n"
            "   categoryPath: 'name', labelFormat: '{name} ({observation_type})'}\n"
            "- pie_chart/donut_chart:\n"
            "  {groupBy: 'observation_type', aggregate: 'count'}\n"
            "  (aggregate can be 'count' or 'sum:field_name')\n"
            "- metric_card:\n"
            "  Simple: {valuePath: 'summary.totalDurationMs', valueFormat: '{value}ms',\n"
            "   subtitlePath: 'summary.totalSpans', subtitleFormat: '{value} spans'}\n"
            "  Computed: {compute: 'max(spans.latency_ms, observation_type=llm)', valueFormat: '{value}ms'}\n"
            "  Computed: {compute: 'summary.totalDurationMs - max(spans.latency_ms, observation_type=llm)', valueFormat: '{value}ms'}\n"
            "  Aggregates: max/min/sum/avg/count(spans.field) or filtered: max(spans.field, type=llm)\n"
            "- key_value:\n"
            "  {items: [{key: 'Trace ID', valuePath: 'trace.id'},\n"
            "           {key: 'Input', valuePath: 'rootSpan.input', format: 'truncate:80'}]}\n"
            "- data_table:\n"
            "  {rowsFromSpans: true,\n"
            "   columns: [{field: 'name', headerName: 'Span'},\n"
            "             {field: 'latency_ms', headerName: 'Latency'}]}\n\n"
            "Path format: dot-separated, e.g. 'summary.totalDurationMs', 'rootSpan.input'.\n"
            "Span fields: name, observation_type, latency_ms, total_tokens, status, model, input, output.\n"
            "Summary fields: totalSpans, totalDurationMs, totalTokens, totalCost.\n"
            "Trace fields: id, name, project_name, created_at, tags."
        ),
    )
    dynamicAnalysis: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "For markdown widgets: triggers LLM re-analysis when view opens on a new trace.\n"
            "{prompt: 'Summarize key findings...', contextFields: ['summary', 'rootSpan.input']}\n"
            "Use this for analysis/summary widgets that need LLM reasoning."
        ),
    )


class WidgetReference(PydanticBaseModel, extra="forbid"):
    id: str = Field(description="ID of the existing widget to remove.")


class RenderWidgetInput(PydanticBaseModel):
    action: Literal["add", "update", "replace_all", "remove"] = Field(
        default="add",
        description=(
            "Action to perform: "
            "'add' appends widget (or replaces if same ID), "
            "'update' changes only the supplied widget fields, "
            "'replace_all' replaces entire canvas, "
            "'remove' deletes widget by ID"
        ),
    )
    widget: WidgetConfig | WidgetReference | None = Field(
        default=None,
        description="Widget configuration for add/update, or an existing ID for remove.",
    )
    widgets: Optional[List[WidgetConfig]] = Field(
        default=None,
        description="Multiple widgets. Used with replace_all to set entire canvas.",
    )


def drawn_widgets(sent: Any) -> dict[str, dict[str, str]] | None:
    """The widgets the page says it shows, by ID. None when it does not say."""
    if not isinstance(sent, list):
        return None
    drawn = {}
    for widget in sent[:MAX_DRAWN_WIDGETS]:
        if isinstance(widget, dict) and isinstance(widget.get("id"), str):
            drawn[widget["id"][:200]] = _about(widget)
    return drawn


def _about(widget: dict[str, Any]) -> dict[str, str]:
    kind, title = widget.get("type"), widget.get("title")
    return {
        "type": kind if kind in VALID_WIDGET_TYPES else "widget",
        "title": " ".join(title.split())[:80] if isinstance(title, str) else "",
    }


def drawn_lines(drawn: dict[str, dict[str, str]]) -> str:
    """One line per widget. The titles are somebody's text: the caller frames them."""
    return "\n".join(
        f"{widget_id} | {about['type']} | {about['title'] or 'no title'}"
        for widget_id, about in drawn.items()
    )


@register_tool
class RenderWidgetTool(BaseTool):
    name = "render_widget"
    description = (
        "Render a visualization widget in the user's Imagine view. "
        "Call this after analyzing trace data to create visual representations. "
        "You can call this multiple times to build a multi-widget dashboard.\n\n"
        "IMPORTANT: Always fetch trace data first (get_trace, get_span, etc.).\n\n"
        "PREFER using dataBinding over static config — it makes views reusable across traces. "
        "Use dataBinding for charts, metrics, tables, key-value cards. "
        "Use static config only for one-off markdown analysis.\n\n"
        "Available widget types: bar_chart, line_chart, area_chart, pie_chart, "
        "donut_chart, heatmap, radar_chart, metric_card, key_value, markdown, "
        "code_block, data_table, json_tree, timeline, agent_graph, span_tree\n\n"
        "Position uses a 12-column grid. Example layouts:\n"
        "- Two equal columns: col=0,colSpan=6 and col=6,colSpan=6\n"
        "- Three equal: col=0/4/8,colSpan=4\n"
        "- Full width: col=0,colSpan=12\n"
        "- Sidebar + main: col=0,colSpan=4 and col=4,colSpan=8"
    )
    category = "visualization"
    input_model = RenderWidgetInput

    def execute(self, params: RenderWidgetInput, context: ToolContext) -> ToolResult:
        action = params.action
        if action in ("update", "remove") and (
            params.widget is None or not (params.widget.id or "").strip()
        ):
            return ToolResult.validation_error(
                f"A nonblank widget ID is required for {action}"
            )
        if isinstance(params.widget, WidgetReference) and action != "remove":
            return ToolResult.validation_error(f"Widget type is required for {action}")
        drawn = context.drawn_widgets
        if (
            action in ("update", "remove")
            and params.widget is not None
            and drawn is not None
            and params.widget.id not in drawn
        ):
            # The page would ignore it, and the user would be told that it was done.
            return ToolResult.validation_error(
                f"The view has no widget '{params.widget.id}', so nothing was changed. "
                + (
                    f"Its widgets, as ID | type | title:\n{drawn_lines(drawn)}"
                    if drawn
                    else "It has no widgets."
                )
            )

        if action == "replace_all":
            widgets_data = []
            # A widget reference was refused above for every action but remove.
            single = params.widget if isinstance(params.widget, WidgetConfig) else None
            source = params.widgets or ([single] if single else [])
            for w in source:
                wd = w.model_dump()
                if not wd.get("id"):
                    wd["id"] = f"w-{uuid.uuid4().hex[:8]}"
                if wd["type"] not in VALID_WIDGET_TYPES:
                    return ToolResult.error(
                        f"Invalid widget type: {wd['type']}. "
                        f"Valid types: {', '.join(VALID_WIDGET_TYPES)}"
                    )
                widgets_data.append(wd)
            if drawn is not None:
                drawn.clear()
                drawn.update({wd["id"]: _about(wd) for wd in widgets_data})
            return ToolResult(
                content=json.dumps({"action": "replace_all", "widgets": widgets_data})
            )

        if not params.widget:
            return ToolResult.error("Widget configuration is required")

        # An update sends only the supplied fields, nested position keys
        # included; the client merges them into the widget it holds.
        widget_data = params.widget.model_dump(exclude_unset=action != "add")
        if action == "add" and not widget_data.get("id"):
            widget_data["id"] = f"w-{uuid.uuid4().hex[:8]}"

        if "type" in widget_data and widget_data["type"] not in VALID_WIDGET_TYPES:
            return ToolResult.error(
                f"Invalid widget type: {widget_data['type']}. "
                f"Valid types: {', '.join(VALID_WIDGET_TYPES)}"
            )

        if action == "add" and not widget_data.get("position"):
            widget_data["position"] = {"row": 0, "col": 0, "colSpan": 12, "rowSpan": 1}

        if drawn is not None:
            if action == "remove":
                drawn.pop(widget_data["id"], None)
            else:
                before = drawn.get(widget_data["id"], {})
                drawn[widget_data["id"]] = _about({**before, **widget_data})
        return ToolResult(content=json.dumps({"action": action, "widget": widget_data}))
