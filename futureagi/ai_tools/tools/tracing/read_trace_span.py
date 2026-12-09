from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import (
    format_datetime,
    key_value_block,
    section,
)
from ai_tools.registry import register_tool
from ai_tools.tools.tracing._scope import project_scope_q

# Spans larger than this are truncated (head+tail) unless exact=True
LARGE_SPAN_THRESHOLD = 3000


class ReadTraceSpanInput(PydanticBaseModel):
    trace_id: UUID = Field(description="The UUID of the trace")
    span_id: str = Field(description="The ID of the span to read")
    exact: bool = Field(
        default=False,
        description=(
            "If True, return the FULL raw content regardless of size. "
            "Use this when you need verbatim quotes for evidence in submit_trace_finding. "
            "If False (default), large spans are truncated to save context."
        ),
    )


def _format_content(raw, max_len: int) -> str:
    """Format span content (input/output/metadata) with truncation."""
    if raw is None:
        return ""
    text = str(raw)
    if len(text) <= max_len:
        return text
    # Head + tail pattern for large content
    head = text[: max_len - 500]
    tail = text[-400:]
    omitted = len(text) - (max_len - 100)
    return f"{head}\n\n... [{omitted} chars omitted] ...\n\n{tail}"


@register_tool
class ReadTraceSpanTool(BaseTool):
    name = "read_trace_span"
    description = (
        "Reads the content of a specific span in a trace, including input, "
        "output, metadata, and model info. Use exact=true only when you need "
        "verbatim quotes for evidence in submit_trace_finding."
    )
    category = "tracing"
    input_model = ReadTraceSpanInput

    def run(self, raw_params, context):
        if getattr(context, "background_analysis", None) is not None:
            from ee.agenthub.traceerroragent.background_payload_tools import (
                run_background_tool,
            )

            return run_background_tool(self, raw_params, context)
        return super().run(raw_params, context)

    def execute(self, params: ReadTraceSpanInput, context: ToolContext) -> ToolResult:
        from tracer.models.trace import Trace
        from tracer.services.clickhouse.v2 import get_reader

        guard = getattr(context, "background_analysis", None)
        if guard is not None:
            from ee.agenthub.traceerroragent.background_payload_tools import (
                require_tool_parameters,
            )

            require_tool_parameters(params, guard, "read_trace_span")

        def checkpoint():
            if guard is not None:
                guard.check()

        checkpoint()
        # Verify trace access
        try:
            trace = Trace.objects.get(
                id=params.trace_id,
                project__organization=context.organization,
            )
        except Trace.DoesNotExist:
            if guard is not None:
                from ee.agenthub.traceerroragent.background_tools import (
                    reject_chauffeur,
                )

                reject_chauffeur(guard)
            return ToolResult.not_found("Trace", str(params.trace_id))

        # Read all spans for the trace from CH 25.3 — was
        # ObservationSpan.objects.filter(trace_id=, deleted=False)
        # .values_list("id", "name") + multiple subsequent .get() calls.
        # Loading once and indexing in Python avoids 1-4 extra CH round-trips
        # for the id/exact-name/case-insensitive-name fallback chain.
        checkpoint()
        with get_reader() as reader:
            checkpoint()
            ch_spans = reader.list_by_trace(
                str(params.trace_id), project_id=str(trace.project_id)
            )
        checkpoint()
        all_spans = [(s.id, s.name) for s in ch_spans]
        valid_ids = {str(sid) for sid, _ in all_spans}
        valid_names = {name: str(sid) for sid, name in all_spans if name}
        by_id = {str(s.id): s for s in ch_spans}

        span = None

        # 1. Exact ID match
        if params.span_id in valid_ids:
            span = by_id[params.span_id]

        # 2. Exact name match
        if not span and params.span_id in valid_names:
            span = by_id[valid_names[params.span_id]]

        # 3. Case-insensitive name match
        if not span:
            for name, sid in valid_names.items():
                if params.span_id.lower() == name.lower():
                    span = by_id[sid]
                    break

        # 4. Not found — return error with valid IDs so LLM can self-correct
        if not span:
            if guard is not None:
                from ee.agenthub.traceerroragent.background_tools import (
                    reject_chauffeur,
                )

                reject_chauffeur(guard)
            hint_lines = [f"  `{s[0]}` — {s[1] or '(unnamed)'}" for s in all_spans[:20]]
            return ToolResult.error(
                f"Span `{params.span_id}` not found in trace `{params.trace_id}`.\n\n"
                f"Valid span IDs for this trace:\n" + "\n".join(hint_lines),
                error_code="NOT_FOUND",
            )

        # Build header
        info = key_value_block(
            [
                ("Span ID", f"`{span.id}`"),
                ("Name", span.name or "—"),
                ("Type", span.observation_type or "—"),
                ("Status", span.status or "—"),
                ("Model", span.model or "—"),
                ("Latency", f"{span.latency_ms}ms" if span.latency_ms else "—"),
                ("Tokens", str(span.total_tokens) if span.total_tokens else "—"),
                (
                    "Parent",
                    f"`{span.parent_span_id}`" if span.parent_span_id else "root",
                ),
                ("Time", format_datetime(span.start_time)),
            ]
        )

        content = section(f"Span: {span.name or span.id}", info)

        # Content size limit depends on exact flag
        max_len = 50000 if params.exact else LARGE_SPAN_THRESHOLD
        if guard is not None:
            from ee.agenthub.traceerroragent.background_tool_validation import (
                validate_span_content,
            )

            validate_span_content(span, max_len, guard)

        # Offloaded media tokens become data URIs (this trace's project only);
        # media that does not fit the printed length becomes a short placeholder.
        from tracer.utils.media_offload import resolve_media

        fields = {"input": span.input, "output": span.output}
        media = resolve_media(fields, trace.project_id, max_bytes=max_len * 3 // 4)
        if guard is not None:
            # A background read never cuts a field. When inlined media makes a
            # field longer than its limit, that field's media becomes the
            # explicit "media omitted" placeholder instead.
            from ee.agenthub.traceerroragent.background_tools import (
                reject_chauffeur,
            )

            for name, raw in fields.items():
                if raw and len(str(media[name])) > max_len:
                    media[name] = resolve_media(raw, trace.project_id, max_bytes=0)
                    if len(str(media[name])) > max_len:
                        reject_chauffeur(guard)

        # Input
        if span.input:
            formatted = _format_content(media["input"], max_len)
            content += f"\n\n### Input\n\n```\n{formatted}\n```"

        # Output
        if span.output:
            formatted = _format_content(media["output"], max_len)
            content += f"\n\n### Output\n\n```\n{formatted}\n```"

        # Metadata
        if span.metadata and str(span.metadata) != "{}":
            formatted = _format_content(span.metadata, min(max_len, 1000))
            content += f"\n\n### Metadata\n\n```\n{formatted}\n```"

        # Span events (errors, logs, etc.)
        if span.span_events and str(span.span_events) != "[]":
            formatted = _format_content(span.span_events, min(max_len, 1000))
            content += f"\n\n### Events\n\n```\n{formatted}\n```"

        data = {
            "span_id": str(span.id),
            "name": span.name,
            "type": span.observation_type,
            "status": span.status,
            "model": span.model,
            "latency_ms": span.latency_ms,
            "total_tokens": span.total_tokens,
            "parent_span_id": span.parent_span_id,
        }

        return ToolResult(content=content, data=data)
