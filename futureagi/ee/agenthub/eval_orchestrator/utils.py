"""
Utility functions for the EvalOrchestrator.

- build_input_summary: produce a lightweight surface-level summary for the Scout
- build_trace_outline: hierarchical span tree (structure only, no content)
- serialize_span_full: full span content dict for the Orchestrator's inspect_data tool
- gather_available_resources: collect what KB/feedback/MCP resources are connected
"""

import json
from collections import defaultdict
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Input summary builders (for Scout)
# ---------------------------------------------------------------------------


def _caller_project_ids(
    organization_id: str | None,
    workspace: Any = None,
) -> list[str]:
    """Return active project IDs visible to the caller's organization/workspace."""
    if not organization_id:
        return []
    from model_hub.utils.workspace_scope import workspace_filter
    from tracer.models.project import Project

    qs = Project.no_workspace_objects.filter(
        organization_id=organization_id,
        deleted=False,
    )
    if workspace is not None:
        qs = qs.filter(workspace_filter(workspace))
    return [str(pid) for pid in qs.values_list("id", flat=True)]


def _scope_pg_queryset(
    qs: Any,
    owner: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> Any:
    if not organization_id:
        return qs.none()
    qs = qs.filter(
        **{
            f"{owner}__organization_id": organization_id,
            f"{owner}__deleted": False,
        }
    )
    if workspace is not None:
        from model_hub.utils.workspace_scope import workspace_filter

        qs = qs.filter(workspace_filter(workspace, field_name=f"{owner}__workspace"))
    return qs


def ch_source_exists(
    scope: str,
    source_id: str,
    *,
    organization_id: str | None,
    workspace: Any = None,
) -> bool:
    """Check whether a span, trace, or session exists in ClickHouse for the caller."""
    project_ids = _caller_project_ids(organization_id, workspace)
    if not project_ids:
        return False
    try:
        from tracer.services.clickhouse.v2 import get_reader

        with get_reader() as reader:
            if scope == "span":
                return bool(reader.newest_span_projects([str(source_id)], project_ids))
            if scope == "trace":
                return (
                    reader.newest_trace_project(str(source_id), project_ids) is not None
                )
            if scope == "session":
                return bool(
                    reader.list_by_session(str(source_id), project_ids=project_ids)
                )
    except Exception as exc:
        logger.exception(
            "clickhouse_source_exists_unavailable",
            scope=scope,
            source_id=str(source_id),
            error=str(exc),
        )
    return False


def ch_fetch_span(
    span_id: str,
    *,
    organization_id: str | None,
    workspace: Any = None,
) -> Any | None:
    project_ids = _caller_project_ids(organization_id, workspace)
    if not project_ids:
        return None
    try:
        from tracer.services.clickhouse.v2 import get_reader

        with get_reader() as reader:
            return reader.get(str(span_id), project_ids=project_ids)
    except Exception as exc:
        logger.exception(
            "clickhouse_fetch_span_unavailable",
            span_id=str(span_id),
            error=str(exc),
        )
        return None


def ch_fetch_trace_and_spans(
    trace_id: str,
    *,
    organization_id: str | None,
    workspace: Any = None,
) -> tuple[Any | None, list[Any]]:
    project_ids = _caller_project_ids(organization_id, workspace)
    if not project_ids:
        return None, []
    try:
        from tracer.services.clickhouse.v2 import get_reader

        with get_reader() as reader:
            pid = reader.newest_trace_project(str(trace_id), project_ids)
            if not pid:
                return None, []
            trace_row = reader.get_trace_row(str(trace_id), project_id=pid) or {}
            spans = list(reader.list_by_trace(str(trace_id), project_id=pid))
            if not spans and not trace_row:
                return None, []
            root = spans[0] if spans else None
            trace_obj = SimpleNamespace(
                id=str(trace_id),
                name=(
                    trace_row.get("name")
                    or (getattr(root, "trace_name", None) if root else None)
                    or (getattr(root, "name", None) if root else None)
                    or str(trace_id)
                ),
                input=(
                    trace_row.get("input")
                    if "input" in trace_row
                    else (getattr(root, "input", None) if root else None)
                ),
                output=(
                    trace_row.get("output")
                    if "output" in trace_row
                    else (getattr(root, "output", None) if root else None)
                ),
            )
            return trace_obj, spans
    except Exception as exc:
        logger.exception(
            "clickhouse_fetch_trace_unavailable",
            trace_id=str(trace_id),
            error=str(exc),
        )
        return None, []


def ch_fetch_session_traces(
    session_id: str,
    *,
    organization_id: str | None,
    workspace: Any = None,
) -> list[tuple[Any, list[Any]]]:
    project_ids = _caller_project_ids(organization_id, workspace)
    if not project_ids:
        return []
    try:
        from tracer.services.clickhouse.v2 import get_reader

        with get_reader() as reader:
            spans = list(
                reader.list_by_session(str(session_id), project_ids=project_ids)
            )
        if not spans:
            return []
        grouped: dict[str, list[Any]] = defaultdict(list)
        for sp in spans:
            grouped[str(getattr(sp, "trace_id", ""))].append(sp)
        traces: list[tuple[Any, list[Any]]] = []
        for tid, tspans in grouped.items():
            root = tspans[0]
            trace_obj = SimpleNamespace(
                id=tid,
                name=getattr(root, "trace_name", None)
                or getattr(root, "name", None)
                or tid,
                input=getattr(root, "input", None),
                output=getattr(root, "output", None),
            )
            traces.append((trace_obj, tspans))
        return traces
    except Exception as exc:
        logger.exception(
            "clickhouse_fetch_session_unavailable",
            session_id=str(session_id),
            error=str(exc),
        )
        return []


def build_input_summary(
    scope: str,
    source_id: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> str:
    """
    Build a lightweight input summary for the Scout.
    Produces a surface-level view without loading full content.

    Args:
        scope: "span" | "trace" | "session" | "dataset_row" | "cell"
        source_id: ID of the object to summarise
        organization_id: Optional caller organization ID for tenant scoping
        workspace: Optional caller workspace for workspace scoping

    Returns:
        Formatted text summary suitable for the Scout prompt.
    """
    try:
        if scope == "span":
            return _summarise_span(
                source_id, organization_id=organization_id, workspace=workspace
            )
        elif scope == "trace":
            return _summarise_trace(
                source_id, organization_id=organization_id, workspace=workspace
            )
        elif scope == "session":
            return _summarise_session(
                source_id, organization_id=organization_id, workspace=workspace
            )
        elif scope == "dataset_row":
            return _summarise_dataset_row(
                source_id, organization_id=organization_id, workspace=workspace
            )
        elif scope == "cell":
            return _summarise_cell(
                source_id, organization_id=organization_id, workspace=workspace
            )
        else:
            return f"Unknown scope '{scope}' for source_id={source_id}"
    except Exception as e:
        logger.warning(
            "build_input_summary failed", scope=scope, source_id=source_id, error=str(e)
        )
        return f"[Summary unavailable for {scope} id={source_id}: {e}]"


def _summarise_span(
    span_id: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> str:
    from django.core.exceptions import ValidationError

    from tracer.models.observation_span import ObservationSpan

    qs = _scope_pg_queryset(
        ObservationSpan.no_workspace_objects.all(),
        "project",
        organization_id=organization_id,
        workspace=workspace,
    )
    try:
        span: Any = qs.get(id=span_id)
    except (ObservationSpan.DoesNotExist, ValidationError, ValueError):
        span = ch_fetch_span(
            span_id, organization_id=organization_id, workspace=workspace
        )
        if span is None:
            raise ObservationSpan.DoesNotExist(f"Span {span_id} not found") from None
    input_preview = _truncate(span.input, 500)
    output_preview = _truncate(span.output, 500)
    return (
        f"SPAN: {span.name} (type: {span.observation_type})\n"
        f"Status: {span.status}\n"
        f"Model: {getattr(span, 'model', None)}\n"
        f"Input preview: {input_preview}\n"
        f"Output preview: {output_preview}\n"
        f"Has metadata: {bool(span.metadata)}"
    )


def _summarise_trace(
    trace_id: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> str:
    from django.core.exceptions import ValidationError

    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import Trace

    qs = _scope_pg_queryset(
        Trace.no_workspace_objects.all(),
        "project",
        organization_id=organization_id,
        workspace=workspace,
    )
    try:
        trace: Any = qs.get(id=trace_id)
        spans: Any = _scope_pg_queryset(
            ObservationSpan.no_workspace_objects.filter(trace_id=trace_id),
            "project",
            organization_id=organization_id,
            workspace=workspace,
        ).order_by("start_time", "created_at")
    except (Trace.DoesNotExist, ValidationError, ValueError):
        trace, spans = ch_fetch_trace_and_spans(
            trace_id, organization_id=organization_id, workspace=workspace
        )
        if trace is None:
            raise Trace.DoesNotExist(f"Trace {trace_id} not found") from None
    outline = build_trace_outline(trace, spans)
    return f"TRACE: {trace.name or trace_id}\n{outline}"


def _summarise_session(
    session_id: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> str:
    from django.core.exceptions import ValidationError

    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession

    qs = _scope_pg_queryset(
        TraceSession.no_workspace_objects.all(),
        "project",
        organization_id=organization_id,
        workspace=workspace,
    )
    try:
        session: Any = qs.get(id=session_id)
        traces = _scope_pg_queryset(
            Trace.no_workspace_objects.filter(session_id=session_id),
            "project",
            organization_id=organization_id,
            workspace=workspace,
        ).prefetch_related("observation_spans")
        lines = [
            f"SESSION: {getattr(session, 'name', None) or session_id}",
            f"Trace count: {traces.count()}",
            "",
        ]
        for t in traces:
            span_count = t.observation_spans.count()
            error_spans = _scope_pg_queryset(
                ObservationSpan.no_workspace_objects.filter(
                    trace_id=t.id, status="error"
                ),
                "project",
                organization_id=organization_id,
                workspace=workspace,
            ).count()
            input_preview = _truncate(t.input, 200)
            lines.append(
                f"  - Trace: {t.name or t.id} | Spans: {span_count} | "
                f"Errors: {error_spans} | Input preview: {input_preview}"
            )
        return "\n".join(lines)
    except (TraceSession.DoesNotExist, ValidationError, ValueError):
        ch_traces = ch_fetch_session_traces(
            session_id, organization_id=organization_id, workspace=workspace
        )
        if not ch_traces:
            raise TraceSession.DoesNotExist(f"Session {session_id} not found") from None
        lines = [
            f"SESSION: {session_id}",
            f"Trace count: {len(ch_traces)}",
            "",
        ]
        for t, tspans in ch_traces:
            error_spans = sum(
                1 for sp in tspans if getattr(sp, "status", None) == "error"
            )
            input_preview = _truncate(t.input, 200)
            lines.append(
                f"  - Trace: {t.name or t.id} | Spans: {len(tspans)} | "
                f"Errors: {error_spans} | Input preview: {input_preview}"
            )
        return "\n".join(lines)


def _summarise_dataset_row(
    row_id: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> str:
    from model_hub.models.develop_dataset import Cell, Row

    qs = _scope_pg_queryset(
        Row.no_workspace_objects.all(),
        "dataset",
        organization_id=organization_id,
        workspace=workspace,
    )
    row = qs.get(id=row_id)
    cells = Cell.no_workspace_objects.filter(row=row).select_related("column")
    lines = [f"DATASET ROW: {row_id}", "Columns:"]
    for cell in cells:
        data_type = getattr(cell.column, "data_type", "text")
        preview = _truncate(cell.value, 200)
        lines.append(f"  - {cell.column.name} [{data_type}]: {preview}")
    return "\n".join(lines)


def _summarise_cell(
    cell_id: str,
    *,
    organization_id: str | None = None,
    workspace: Any = None,
) -> str:
    from model_hub.models.develop_dataset import Cell

    qs = _scope_pg_queryset(
        Cell.no_workspace_objects.select_related("column", "row"),
        "row__dataset",
        organization_id=organization_id,
        workspace=workspace,
    )
    cell = qs.get(id=cell_id)
    data_type = getattr(cell.column, "data_type", "text")
    preview = _truncate(cell.value, 500)
    return (
        f"DATASET CELL: {cell_id}\n"
        f"Column: {cell.column.name}\n"
        f"Data type: {data_type}\n"
        f"Row: {cell.row_id}\n"
        f"Value: {preview}"
    )


# ---------------------------------------------------------------------------
# Trace outline builder (structure only — no input/output content)
# ---------------------------------------------------------------------------


def build_trace_outline(trace: Any, spans: Any) -> str:
    """
    Build a lightweight hierarchical outline of a trace.

    Each span appears as:
        {path}  [{type}] {name} [{status}] ({latency}ms) (ID: {id})

    No input/output content is included — this is the Scout's surface view.
    Mirrors TraceErrorAnalysisAgent._build_trace_outline() / create_trace_execution_summary().
    """
    span_list = list(spans)

    # Build id → node map and parent → children map
    id_to_node: dict[str, dict] = {}
    for span in span_list:
        id_to_node[str(span.id)] = {"span": span, "children": []}

    roots: list[dict] = []
    for span in span_list:
        parent_id = str(span.parent_span_id) if span.parent_span_id else None
        if parent_id and parent_id in id_to_node:
            id_to_node[parent_id]["children"].append(id_to_node[str(span.id)])
        else:
            roots.append(id_to_node[str(span.id)])

    # Sort roots and children by start_time (fall back to created_at)
    def _sort_key(node: dict):
        sp = node["span"]
        return (
            getattr(sp, "start_time", None)
            or getattr(sp, "created_at", None)
            or datetime.max
        )

    roots.sort(key=_sort_key)
    for node in id_to_node.values():
        node["children"].sort(key=_sort_key)

    trace_name = getattr(trace, "name", None) or str(getattr(trace, "id", "unknown"))
    lines = [
        f"TRACE: {trace_name}",
        f"Total spans: {len(span_list)}",
        "",
    ]

    def walk(node: dict, path: str) -> None:
        sp = node["span"]
        latency = getattr(sp, "latency_ms", None)
        latency_str = f"{latency}ms" if latency is not None else "?"
        lines.append(
            f"{path}  [{sp.observation_type}] {sp.name or '(unnamed)'} "
            f"[{sp.status}] ({latency_str}) (ID: {sp.id})"
        )
        for i, child in enumerate(node["children"], 1):
            walk(child, f"{path}.{i}")

    for i, root in enumerate(roots, 1):
        walk(root, str(i))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Full span serializer (for Orchestrator's inspect_data detail depth)
# ---------------------------------------------------------------------------


def serialize_span_full(span: Any) -> dict:
    """Return a full content dict for a span — used in inspect_data(depth='detail')."""
    return {
        "span_id": str(span.id),
        "name": span.name,
        "type": span.observation_type,
        "status": span.status,
        "input": span.input,
        "output": span.output,
        "metadata": span.metadata,
        "model": getattr(span, "model", None),
        "latency_ms": getattr(span, "latency_ms", None),
        "parent_span_id": str(span.parent_span_id) if span.parent_span_id else None,
    }


# ---------------------------------------------------------------------------
# Resource gatherer (for Scout + Orchestrator tool list builder)
# ---------------------------------------------------------------------------


def gather_available_resources(
    organization_id: str,
    eval_template_id: str | None = None,
    kb_id: str | None = None,
) -> dict:
    """
    Collect what external resources are connected to this eval.
    Called by the BE before constructing EvalConfig / orchestrator.

    Args:
        eval_template_id: UUID of the EvalTemplate (for feedback count).
        organization_id:  Org UUID from request context.
        kb_id:            KnowledgeBaseFile UUID, or None.

    Returns:
        {
            "knowledge_bases": [{"id", "name", "description"}],
            "feedback_count":  int,
            "mcp_tools":       [],
        }
    """
    resources: dict[str, Any] = {
        "knowledge_bases": [],
        "feedback_count": 0,
        "mcp_tools": [],
    }

    # Knowledge base
    if kb_id:
        try:
            from model_hub.models.develop_dataset import KnowledgeBaseFile  # type: ignore

            kb = KnowledgeBaseFile.objects.get(id=kb_id)
            resources["knowledge_bases"].append(
                {
                    "id": str(kb.id),
                    "name": getattr(kb, "name", str(kb.id)),
                    "description": getattr(kb, "description", ""),
                }
            )
        except Exception:
            resources["knowledge_bases"].append(
                {
                    "id": str(kb_id),
                    "name": "Knowledge Base",
                    "description": "",
                }
            )

    # Feedback examples count
    if eval_template_id:
        try:
            from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager

            em = EmbeddingManager()
            try:
                count = em.get_feedback_count(
                    eval_id=eval_template_id,
                    organization_id=organization_id,
                    workspace_id=None,
                )
                resources["feedback_count"] = count or 0
            except AttributeError:
                resources["feedback_count"] = 0
            finally:
                em.close()
        except Exception as e:
            logger.debug("Could not fetch feedback count", error=str(e))

    # MCP tools — fetch from Falcon AI connectors for this org
    try:
        from ee.falcon_ai.models import MCPConnector

        connectors = MCPConnector.objects.filter(
            organization_id=organization_id,
            is_active=True,
            is_verified=True,
        )
        mcp_tools = []
        for connector in connectors:
            discovered = connector.discovered_tools or []
            enabled = connector.enabled_tool_names or []
            for tool_schema in discovered:
                tool_name = tool_schema.get("name", "")
                # If enabled list is set, only include enabled tools
                if enabled and tool_name not in enabled:
                    continue
                mcp_tools.append(
                    {
                        "name": tool_name,
                        "description": tool_schema.get("description", ""),
                    }
                )
        resources["mcp_tools"] = mcp_tools
    except Exception as e:
        logger.debug("Could not fetch MCP tools", error=str(e))

    return resources


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _truncate(value: Any, max_chars: int) -> str:
    """Convert value to string and truncate to max_chars."""
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False)
        except Exception:
            value = str(value)
    if len(value) > max_chars:
        return value[:max_chars] + f"... [{len(value) - max_chars} chars truncated]"
    return value
