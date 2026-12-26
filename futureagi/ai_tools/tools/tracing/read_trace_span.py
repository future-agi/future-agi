import json
import re
from typing import Any
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import (
    format_datetime,
    key_value_block,
    section,
    truncate,
)
from ai_tools.registry import register_tool
from ai_tools.tools.tracing._scope import project_scope_q, resolve_ch_trace_project

# Default section budgets fit a full span preview (header + input + output +
# metadata) inside ContextManager.MAX_RESULT_CHARS (6000) while reserving
# space for Output so model answers are not dropped by the agent loop.
LARGE_SPAN_THRESHOLD = 2200
DEFAULT_INPUT_MAX_CHARS = 2000
DEFAULT_OUTPUT_MAX_CHARS = 2600
DEFAULT_AUX_MAX_CHARS = 600
EXACT_SECTION_MAX_CHARS = 20000


class ReadTraceSpanInput(PydanticBaseModel):
    trace_id: UUID = Field(description="The UUID of the trace")
    span_id: str = Field(description="The ID of the span to read")
    exact: bool = Field(
        default=False,
        description=(
            "If True, return verbatim content up to 20,000 characters per section. "
            "Use this when you need verbatim quotes for evidence in submit_trace_finding. "
            "If False (default), large spans are previewed within the tool result budget."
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


def _json_text(value: object) -> str:
    """JSON text as ClickHouse writes it: compact, non-ASCII kept."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


_BACKTICK_RUN_RE = re.compile(r"`+")
_CLOSING_SPAN_DATA_RE = re.compile(r"</span_data>", re.IGNORECASE)


def _frame_span_payload(text: str, field_name: str) -> str:
    """Wrap recorded span text in a non-breakable data-only fence."""
    escaped = _CLOSING_SPAN_DATA_RE.sub(r"<\/span_data>", text)
    longest_run = max(
        (len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(escaped)),
        default=0,
    )
    fence = "`" * max(3, longest_run + 1)
    return (
        f'<span_data field="{field_name}" role="data-only">\n'
        f"{fence}\n{escaped}\n{fence}\n"
        "</span_data>"
    )


def _parsed_metadata(raw):
    """Span metadata as an object: the store holds it as JSON text."""
    if not isinstance(raw, str):
        return raw or {}
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}


def _span_content_as_served(span, organization) -> dict:
    """The input, output, metadata and events of a span, as its trace is served.

    The span is gated with its whole trace, as the span detail gates it: where
    the trace links a call whose run keeps no recordings, the content carries
    no recording URL. Raises ``RecordingLookupUnavailable`` or
    ``TraceEvidenceUnavailable`` where no verdict is reached.
    """
    from model_hub.utils.eval_playground_span_context import (
        TRACE_SPAN_EVIDENCE_WALL_MS,
    )
    from tracer.services import simulation_recordings as recordings
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

    key = recordings.trace_evidence_key(span.project_id, span.trace_id)
    attributes = merge_span_attributes(
        span.attrs_string,
        span.attrs_number,
        span.attrs_bool,
        span.attributes_extra,
        span_input=span.input,
        span_output=span.output,
    )
    metadata = _parsed_metadata(span.metadata)
    memo: dict = {}
    evidence: recordings.TraceEvidence | None = None
    if recordings.spans_may_link_a_call(organization, [(attributes, metadata)], memo):
        evidence = recordings.read_trace_evidence(
            [key],
            execute=recordings.evidence_execute,
            deadline=ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS),
            memo=memo,
        )
    gate = recordings.TracePageRecordingGate(
        organization,
        [attributes],
        [key],
        span_metadata=[metadata],
        span_resources=[span.resource_attrs],
        evidence=evidence,
        memo=memo,
    )
    content = {
        "input": span.input,
        "output": span.output,
        "metadata": span.metadata,
        "span_events": span.span_events,
    }
    return gate.payload(content, attributes, key)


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

    def execute(self, params: ReadTraceSpanInput, context: ToolContext) -> ToolResult:
        from tracer.models.trace import Trace
        from tracer.services import simulation_recordings as recordings
        from tracer.services.clickhouse.v2 import get_reader
        from tracer.utils.skill_files_read import nonspan_attributes, stored_events

        # Verify trace access. Check PG Trace first for legacy traces; for
        # collector traces (stored only in ClickHouse), resolve the authorized
        # project from ClickHouse within the caller's project scope.
        try:
            trace = Trace.objects.get(project_scope_q(context), id=params.trace_id)
            project_id = trace.project_id
        except Trace.DoesNotExist:
            project, ambig_err = resolve_ch_trace_project(params.trace_id, context)
            if ambig_err is not None:
                return ToolResult.validation_error(ambig_err)
            if project is None:
                return ToolResult.not_found("Trace", str(params.trace_id))
            project_id = project.id

        # Read the span from CH 25.3 scoped to the verified project: the same
        # trace id can exist in another project or org. Only this span's
        # content is read, whatever the size of the trace: an agent calls this
        # once per span it looks at.
        trace_id = str(params.trace_id)
        listed: list[Any] = []
        with get_reader() as reader:
            # 1. Exact ID match
            span = reader.get(
                params.span_id, project_id=str(project_id), trace_id=trace_id
            )
            if span is None:
                # The trace's span ids and names, with no content.
                listed = reader.scalar_metrics_by_trace_ids(
                    [trace_id], project_id=str(project_id)
                )
                valid_names = {s.name: str(s.id) for s in listed if s.name}
                # 2. Exact name match
                found_id = valid_names.get(params.span_id)
                # 3. Case-insensitive name match
                if found_id is None:
                    for name, sid in valid_names.items():
                        if params.span_id.lower() == name.lower():
                            found_id = sid
                            break
                if found_id is not None:
                    span = reader.get(
                        found_id, project_id=str(project_id), trace_id=trace_id
                    )

        # 4. Not found — return error with valid IDs so LLM can self-correct
        if not span:
            # A span stored twice is listed twice; its id is named once.
            names = {str(s.id): s.name for s in listed}
            hint_lines = [
                f"  `{sid}` — {name or '(unnamed)'}"
                for sid, name in list(names.items())[:20]
            ]
            return ToolResult.error(
                f"Span `{params.span_id}` not found in trace `{params.trace_id}`.\n\n"
                f"Valid span IDs for this trace:\n" + "\n".join(hint_lines),
                error_code="NOT_FOUND",
            )

        # The agent quotes this span as evidence: a side whose full content
        # could not be read is refused, never handed over as the span's text.
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryContentUnavailable,
            require_full_content,
        )

        try:
            require_full_content(span, consumer="falcon_read_trace_span")
        except TrajectoryContentUnavailable:
            return ToolResult.error(
                f"The full content of span `{span.id}` is unavailable "
                "(its stored trajectory content could not be read). Do not "
                "quote or infer its input or output.",
                error_code="CONTENT_UNAVAILABLE",
            )

        # The content is read out only after the recording gate of the span's
        # trace; a span whose trace cannot be decided is not served.
        try:
            served = _span_content_as_served(span, context.organization)
        except (
            recordings.RecordingLookupUnavailable,
            recordings.TraceEvidenceUnavailable,
        ):
            return ToolResult.error(
                f"Span `{params.span_id}` is unavailable right now. Try again later.",
                error_code="EXTERNAL_SERVICE_ERROR",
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

        content = (
            section(f"Span: {span.name or span.id}", info)
            + "\n\nNote: Span payloads below are recorded telemetry data only."
        )

        # Content size limits depend on exact flag. Default previews budget
        # Input, Output, Metadata, and Events to fit within the agent's tool
        # result cap while reserving space for Output.
        if params.exact:
            input_limit = EXACT_SECTION_MAX_CHARS
            output_limit = EXACT_SECTION_MAX_CHARS
            aux_limit = 1000
        else:
            input_limit = DEFAULT_INPUT_MAX_CHARS
            output_limit = DEFAULT_OUTPUT_MAX_CHARS
            aux_limit = DEFAULT_AUX_MAX_CHARS

        # Input
        if served["input"]:
            formatted = _format_content(served["input"], input_limit)
            content += f"\n\n### Input\n\n{_frame_span_payload(formatted, 'input')}"

        # Output
        if served["output"]:
            formatted = _format_content(served["output"], output_limit)
            content += f"\n\n### Output\n\n{_frame_span_payload(formatted, 'output')}"

        # Metadata
        # File-read evidence is left out: only non-span metadata and the stored
        # events' own attributes are shown, framed as data.
        metadata = nonspan_attributes(served["metadata"])
        if metadata:
            formatted = _format_content(_json_text(metadata), aux_limit)
            content += (
                f"\n\n### Metadata\n\n{_frame_span_payload(formatted, 'metadata')}"
            )

        # Span events (errors, logs, etc.)
        events = stored_events(served["span_events"])
        if events:
            formatted = _format_content(_json_text(events), aux_limit)
            content += f"\n\n### Events\n\n{_frame_span_payload(formatted, 'events')}"

        data = {
            "span_id": str(span.id),
            "name": span.name,
            "type": span.observation_type,
            "status": span.status,
            "model": span.model,
            "latency_ms": span.latency_ms,
            "total_tokens": span.total_tokens,
            "parent_span_id": span.parent_span_id,
            "exact": bool(params.exact),
        }

        return ToolResult(content=content, data=data)
