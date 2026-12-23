"""
explore_trace — the Chauffeur step as a Falcon tool.

Reads a trace's spans, the first EXPLORE_TRACE_MAX_SPANS of a larger one, builds
a trace outline, calls Haiku to summarize sub-flows, and returns a compact report.
This is what the old TraceErrorAnalysisAgent's Chauffeur + outline builder did —
one cheap tool call that replaces dozens of get_trace + read_trace_span calls.
"""

import copy
import json
import os
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, NamedTuple
from uuid import UUID

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field

from agentic_eval.core.utils.json_utils import strip_code_fence
from ai_tools.base import BaseTool, ToolContext, ToolResult
from ai_tools.formatting import section
from ai_tools.registry import register_tool
from ai_tools.tools.tracing._scope import project_scope_q, resolve_ch_trace_project

# The most spans one call reads and summarizes, the earliest first. The summary
# prompt holds the content of each, so a larger trace could not be summarized
# in one model call anyway.
EXPLORE_TRACE_MAX_SPANS = 500


class ExploreTraceInput(PydanticBaseModel):
    trace_id: UUID = Field(description="The UUID of the trace to explore")


class _SpanGateRow(NamedTuple):
    span: Any
    attributes: dict[str, Any]
    metadata: dict[str, Any]
    resources: Any
    trace_key: tuple[str, str]


def _span_attributes(span: Any) -> dict[str, Any]:
    from tracer.services.clickhouse.v2.span_reader import merge_span_attributes

    span_input = getattr(span, "input", None)
    span_output = getattr(span, "output", None)
    attributes = merge_span_attributes(
        getattr(span, "attrs_string", None),
        getattr(span, "attrs_number", None),
        getattr(span, "attrs_bool", None),
        getattr(span, "attributes_extra", None),
        span_input=span_input if isinstance(span_input, str) else None,
        span_output=span_output if isinstance(span_output, str) else None,
    )
    if not attributes:
        fallback = getattr(span, "span_attributes", None)
        if isinstance(fallback, dict):
            return {str(k): v for k, v in fallback.items()}
    return attributes


def _spans_content_as_served(
    spans: Sequence[Any], trace: Any, organization: Any, *, partial: bool = False
) -> dict[int, dict[str, Any]]:
    """Gate every span's input, output and metadata through the trace's
    recording gate before anything summarizes them.

    ``partial`` is set where ``spans`` are not the whole trace: a span left
    out may hold the mark that withholds it, so the trace's evidence is then
    read whatever the given spans name."""
    from model_hub.utils.eval_playground_span_context import (
        TRACE_SPAN_EVIDENCE_WALL_MS,
    )
    from tracer.services import simulation_recordings as recordings
    from tracer.services.clickhouse.read_budget import ReadDeadline

    trace_key = recordings.trace_evidence_key(trace.project_id, trace.id)
    span_rows: list[_SpanGateRow] = []
    for span in spans:
        attributes = _span_attributes(span)
        metadata = recordings.span_metadata_object(getattr(span, "metadata", None))
        resources = getattr(span, "resource_attrs", None)
        key = recordings.trace_evidence_key(
            getattr(span, "project_id", None) or trace.project_id,
            getattr(span, "trace_id", None) or trace.id,
        )
        span_rows.append(_SpanGateRow(span, attributes, metadata, resources, key))

    gate_attributes = [row.attributes for row in span_rows]
    gate_metadata: list[Any] = [row.metadata for row in span_rows]
    gate_resources = [row.resources for row in span_rows]
    gate_keys = [row.trace_key for row in span_rows]

    trace_metadata = recordings.span_metadata_object(getattr(trace, "metadata", None))
    if trace_metadata:
        gate_attributes.append({})
        gate_metadata.append(trace_metadata)
        gate_resources.append(None)
        gate_keys.append(trace_key)

    memo: dict[Any, Any] = {}
    triples = list(zip(gate_attributes, gate_metadata, gate_resources, strict=True))
    evidence: recordings.TraceEvidence | None = None
    unique_keys = list(dict.fromkeys(gate_keys))
    if unique_keys and (
        partial or recordings.spans_may_link_a_call(organization, triples, memo)
    ):
        evidence = recordings.read_trace_evidence(
            unique_keys,
            execute=recordings.evidence_execute,
            deadline=ReadDeadline.start(TRACE_SPAN_EVIDENCE_WALL_MS),
            memo=memo,
        )
    gate = recordings.TracePageRecordingGate(
        organization,
        gate_attributes,
        gate_keys,
        span_metadata=gate_metadata,
        span_resources=gate_resources,
        evidence=evidence,
        memo=memo,
    )
    served: dict[int, dict[str, Any]] = {}
    for row in span_rows:
        content: dict[str, Any] = {
            "input": getattr(row.span, "input", None),
            "output": getattr(row.span, "output", None),
            "metadata": copy.deepcopy(row.metadata),
        }
        served[id(row.span)] = gate.payload(content, row.attributes, row.trace_key)
    return served


@register_tool
class ExploreTraceTool(BaseTool):
    # Renamed from ``explore_trace`` → ``explore_trace_legacy``. The name
    # ``explore_trace`` now belongs to ``TraceExplorerTool`` in
    # ``ai_tools.tools.web.trace_explorer``, which is the navigator the
    # eval agent uses (load/get/search/tree actions). Both modules
    # import at app-ready, so they used to fight for the same name and
    # crashed backend startup on every cold boot. Keeping this tool
    # under a distinct name preserves the older "read-all-spans +
    # Chauffeur summary" workflow for anything that explicitly looks
    # it up, while letting the canonical navigator keep the short name.
    name = "explore_trace_legacy"
    description = (
        "Explores a trace by reading its spans (the first 500 of a larger trace) "
        "and producing a compact summary. "
        "Returns a span tree outline and a Chauffeur analysis that identifies "
        "logical sub-flows, flags anomalies, and summarizes what each part of "
        "the trace did. Prefer ``explore_trace`` (the on-demand navigator) "
        "for most eval workflows — use this legacy tool only when you want "
        "the one-shot summary."
    )
    category = "tracing"
    input_model = ExploreTraceInput

    def execute(self, params: ExploreTraceInput, context: ToolContext) -> ToolResult:
        from tracer.models.trace import Trace
        from tracer.services import simulation_recordings as recordings
        from tracer.services.clickhouse.v2 import get_reader

        # Verify trace access. Check PG Trace first for legacy traces; for
        # collector traces (stored only in ClickHouse), resolve the authorized
        # project from ClickHouse within the caller's project scope.
        try:
            trace: Any = Trace.objects.select_related("project").get(
                project_scope_q(context), id=params.trace_id
            )
            project_id = trace.project_id
        except Trace.DoesNotExist:
            project, ambig_err = resolve_ch_trace_project(params.trace_id, context)
            if ambig_err is not None:
                return ToolResult.validation_error(ambig_err)
            if project is None:
                return ToolResult.not_found("Trace", str(params.trace_id))
            project_id = project.id
            trace = SimpleNamespace(
                id=params.trace_id, project_id=project_id, metadata=None
            )

        # Load the spans from CH 25.3 scoped to the verified project: the
        # same trace id can exist in another project or organization.
        omitted: list[Any] = []
        with get_reader() as reader:
            spans = reader.list_by_trace(
                str(params.trace_id),
                project_id=str(project_id),
                limit=EXPLORE_TRACE_MAX_SPANS + 1,
            )
            truncated = len(spans) > EXPLORE_TRACE_MAX_SPANS
            if truncated:
                spans = spans[:EXPLORE_TRACE_MAX_SPANS]
                # Names and statuses only. A span stored twice is listed
                # twice, so the ones left out are told apart by their id.
                read_ids = {str(s.id) for s in spans}
                listed = reader.scalar_metrics_by_trace_ids(
                    [str(params.trace_id)], project_id=str(project_id)
                )
                omitted = list(
                    {str(s.id): s for s in listed if str(s.id) not in read_ids}.values()
                )
        total_spans = len(spans) + len(omitted)

        # Every span's input and output goes to an LLM and back to the agent
        # as the trace's content: a side whose full content could not be read
        # (only its stored preview is there) refuses the whole tool call,
        # never reaching the summary as if it were the span's text.
        from tracer.services.clickhouse.v2.trajectory_hydration import (
            TrajectoryContentUnavailable,
            require_full_content,
        )

        try:
            require_full_content(spans, consumer="falcon_explore_trace_legacy")
        except TrajectoryContentUnavailable as exc:
            return ToolResult.error(
                f"The full content of {len(exc.span_ids)} span(s) in trace "
                f"`{params.trace_id}` is unavailable (their stored trajectory "
                "content could not be read). Do not quote or infer their input "
                "or output.",
                error_code="CONTENT_UNAVAILABLE",
            )

        if not spans:
            return ToolResult(
                content=section(
                    "Trace Exploration",
                    f"Trace `{params.trace_id}` has no spans.",
                ),
                data={"trace_id": str(params.trace_id), "total_spans": 0},
            )

        # The content is read out only after the recording gate of the trace;
        # a trace whose recording state cannot be decided is not summarized.
        try:
            served_by_span = _spans_content_as_served(
                spans, trace, context.organization, partial=truncated
            )
        except (
            recordings.RecordingLookupUnavailable,
            recordings.TraceEvidenceUnavailable,
        ):
            return ToolResult.error(
                f"Trace `{params.trace_id}` is unavailable right now. Try again later.",
                error_code="EXTERNAL_SERVICE_ERROR",
            )

        roots = self._build_tree(spans)

        # Build outline (lightweight, no content)
        outline = self._build_outline(roots, str(params.trace_id), total_spans)

        # Build full execution summary (with content for Chauffeur)
        execution_summary = self._build_execution_summary(
            roots, str(params.trace_id), total_spans, spans, served_by_span
        )

        # Run Chauffeur (Haiku) for sub-flow identification
        chauffeur_report = self._run_chauffeur(execution_summary)

        # Build the output
        content = section("Trace Exploration", outline)

        if omitted:
            content += (
                f"\n\n_Only the first {len(spans)} of {total_spans} spans are "
                f"outlined and summarized; the other {len(omitted)} are not._\n"
            )
            failed = [str(s.id) for s in omitted if s.status == "ERROR"]
            if failed:
                shown = ", ".join(f"`{sid}`" for sid in failed[:20])
                content += (
                    f"_{len(failed)} of the spans left out failed (ids: {shown}). "
                    "Use read_trace_span to read them._\n"
                )

        if chauffeur_report.get("sub_flows"):
            content += "\n\n### Chauffeur Analysis\n\n"
            content += f"**Overview:** {chauffeur_report.get('trace_overview', '')}\n\n"
            for sf in chauffeur_report["sub_flows"]:
                content += f"**{sf.get('name', 'Unnamed')}** "
                content += f"(spans: {', '.join(sf.get('spans', []))})\n"
                content += f"> {sf.get('summary', '')}\n"
                if sf.get("flags"):
                    content += f"> Flags: {', '.join(sf['flags'])}\n"
                content += "\n"
        else:
            content += (
                "\n\n_Chauffeur analysis unavailable. "
                "Use read_trace_span to investigate spans directly._\n"
            )

        # Add span ID reference table — explicit mapping for read_trace_span
        content += "\n\n### Span ID Reference\n"
        content += "Use these EXACT IDs with read_trace_span. Do NOT invent IDs.\n\n"
        content += "| Name | ID | Type | Status |\n"
        content += "|------|------|------|--------|\n"
        for s in spans:
            name = getattr(s, "name", "") or ""
            sid = str(s.id)
            stype = getattr(s, "observation_type", "") or ""
            status = getattr(s, "status", "") or ""
            content += f"| {name} | `{sid}` | {stype} | {status} |\n"

        return ToolResult(
            content=content,
            data={
                "trace_id": str(params.trace_id),
                "total_spans": total_spans,
                "sub_flows": chauffeur_report.get("sub_flows", []),
                "trace_overview": chauffeur_report.get("trace_overview", ""),
            },
        )

    @staticmethod
    def _build_tree(spans):
        """The top-level nodes of ``spans``, each ``{"span", "children"}``.

        A span whose parent is not among ``spans`` is top-level, as is one span
        of each loop of parent links, so every span is in the tree once. The
        spans come in start-time order, and nodes and children keep it.
        """
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            _cycle_cut_span_ids,
        )

        nodes: list[dict[str, Any]] = [{"span": s, "children": []} for s in spans]
        node_by_id = {str(node["span"].id): node for node in nodes}
        parents = {
            sid: str(getattr(node["span"], "parent_span_id", None) or "") or None
            for sid, node in node_by_id.items()
        }
        loop_starts = _cycle_cut_span_ids(parents)
        roots = []
        for node in nodes:
            sid = str(node["span"].id)
            parent = node_by_id.get(parents[sid] or "")
            if parent is None or sid in loop_starts:
                roots.append(node)
            else:
                parent["children"].append(node)
        return roots

    @staticmethod
    def _walk(roots):
        """``(span, path)`` of every node, a parent before its children.

        The stack is explicit: a chain of spans can be deeper than the
        interpreter's recursion limit."""
        stack = [(node, str(i)) for i, node in enumerate(roots, start=1)][::-1]
        while stack:
            node, path = stack.pop()
            yield node["span"], path
            children = enumerate(node["children"], start=1)
            stack.extend([(child, f"{path}.{i}") for i, child in children][::-1])

    def _build_outline(self, roots, trace_id, total_spans):
        """Build lightweight outline — same as TraceErrorAnalysisAgent._build_trace_outline."""
        lines = [
            f"TRACE OUTLINE (Trace ID: {trace_id}, Total Spans: {total_spans})",
            "",
        ]

        for span, path_str in self._walk(roots):
            sid = str(span.id)
            name = getattr(span, "name", "") or ""
            stype = getattr(span, "observation_type", "") or ""
            status = getattr(span, "status", "") or ""
            latency = getattr(span, "latency_ms", None)
            model = getattr(span, "model", "") or ""
            lat = f" ({latency}ms)" if latency else ""
            st = f" [{status}]" if status else ""
            mdl = f" model={model}" if model else ""
            lines.append(f"{path_str}  [{stype}] {name}{st}{lat}{mdl}  (ID: {sid})")

        return "\n".join(lines)

    def _build_execution_summary(
        self, roots, trace_id, total_spans, spans, served_by_span
    ):
        """Build full execution summary — same as TraceErrorAnalysisAgent.create_trace_execution_summary."""
        lines = [
            "TRACE EXECUTION TREE:",
            f"Trace ID: {trace_id}",
            f"Total Spans: {total_spans}",
            "",
        ]

        # User query from first span
        if spans:
            first_input = served_by_span[id(spans[0])].get("input") or ""
            if not isinstance(first_input, str):
                try:
                    first_input = json.dumps(first_input, ensure_ascii=False)
                except Exception:
                    first_input = str(first_input)
            lines.append(f"USER QUERY: {first_input}")
            lines.append("")

        outline_lines = []
        detail_lines = []

        for step, (span, path_str) in enumerate(self._walk(roots), start=1):
            sid = str(span.id)
            name = getattr(span, "name", "") or ""
            stype = getattr(span, "observation_type", "") or ""
            served = served_by_span[id(span)]
            sinput = served.get("input") or ""
            soutput = served.get("output") or ""
            smetadata = served.get("metadata")

            outline_lines.append(f"{path_str}  {name}  [Span ID: {sid}]")

            detail_lines.append(f"STEP {step} [Path {path_str}]:")
            detail_lines.append(f"Span ID: {sid}")
            detail_lines.append(f"Span Name: {name}")
            detail_lines.append(f"Span Type: {stype}")
            if sinput:
                sinput_str = str(sinput)
                if len(sinput_str) > 2000:
                    sinput_str = (
                        sinput_str[:1500]
                        + f"\n... [{len(sinput_str) - 1500} chars truncated]"
                    )
                detail_lines.append(f"Input: {sinput_str}")
            if soutput:
                soutput_str = str(soutput)
                if len(soutput_str) > 2000:
                    soutput_str = (
                        soutput_str[:1500]
                        + f"\n... [{len(soutput_str) - 1500} chars truncated]"
                    )
                detail_lines.append(f"Output: {soutput_str}")
            if isinstance(smetadata, dict) and smetadata:
                relevant = {
                    k: v
                    for k, v in smetadata.items()
                    if v
                    and k
                    in [
                        "tool_result",
                        "tool_call",
                        "expected_format",
                        "goal",
                        "subtasks",
                    ]
                }
                if relevant:
                    detail_lines.append(f"Metadata: {json.dumps(relevant, indent=2)}")
            detail_lines.append("=" * 50)
            detail_lines.append("")

        lines.append("OUTLINE (Path → Span):")
        lines.extend(outline_lines)
        lines.append("")
        lines.append("DETAILS (Follow paths to reference spans):")
        lines.extend(detail_lines)

        return "\n".join(lines)

    def _run_chauffeur(self, trace_execution_summary):
        """Identify sub-flows in the trace using an LLM call.

        Uses litellm directly with the model configured.
        """
        import re

        import litellm
        import structlog

        logger = structlog.get_logger(__name__)

        CHAUFFEUR_PROMPT = (
            "You are a trace exploration assistant. Your job is to read a complete "
            "execution trace of an AI agent and identify the logical sub-flows within it.\n\n"
            "A sub-flow is a sequence of related spans that together accomplish one logical "
            "step in the agent's execution. Examples:\n"
            "- 'Retrieval sub-flow': embedding → vector search → reranker → result\n"
            "- 'Tool execution sub-flow': planning LLM → tool call → tool response → parsing\n"
            "- 'Response generation sub-flow': context assembly → LLM call → guardrail check → final output\n"
            "- 'Error handling sub-flow': failed call → retry → fallback\n\n"
            "For each sub-flow you identify:\n"
            "1. List the span IDs that belong to it (in execution order)\n"
            "2. Summarize what happened factually — what data went in, what each span did, what came out\n"
            "3. Flag any factual observations that seem unusual (but do NOT interpret or judge them)\n\n"
            "IMPORTANT RULES:\n"
            "1. You do NOT interpret errors or assign blame. You only describe what happened.\n"
            "2. Summarize content factually — what was the input, what was the output, what did each span do.\n"
            "3. A span can belong to multiple sub-flows if it bridges them.\n"
            "4. Focus on data flow: what data entered each span and what came out.\n"
            "5. Always include span IDs exactly as they appear in the trace.\n"
            "6. Cover ALL spans in the trace — every span should appear in at least one sub-flow.\n\n"
            "OUTPUT FORMAT (strict JSON):\n"
            "{\n"
            '  "sub_flows": [\n'
            "    {\n"
            '      "name": "short descriptive name",\n'
            '      "spans": ["span_id_1", "span_id_2", "span_id_3"],\n'
            '      "summary": "Factual description: user asked X, span_1 received Y...",\n'
            '      "flags": ["factual observation about something unusual, if any"]\n'
            "    }\n"
            "  ],\n"
            '  "trace_overview": "One paragraph factual summary of what the entire trace does end-to-end"\n'
            "}"
        )

        HAIKU_MODEL = os.environ.get("BEDROCK_HAIKU_ARN", "")

        try:
            response = litellm.completion(
                model=HAIKU_MODEL,
                messages=[
                    {"role": "system", "content": CHAUFFEUR_PROMPT},
                    {"role": "user", "content": trace_execution_summary},
                ],
                max_tokens=16000,
                temperature=0.2,
            )
            raw = response.choices[0].message.content

            # Parse JSON from response — unwrap any ``` fence, else fall back
            # to grabbing the first {...} object.
            parsed = None
            unwrapped = strip_code_fence(raw)
            if unwrapped:
                try:
                    parsed = json.loads(unwrapped)
                except json.JSONDecodeError:
                    parsed = None

            if not parsed:
                match = re.search(r"\{.*\}", raw, re.DOTALL)
                if match:
                    try:
                        parsed = json.loads(match.group(0))
                    except (json.JSONDecodeError, ValueError):
                        pass

            if not parsed:
                return {"sub_flows": [], "trace_overview": ""}

            # Normalize format
            if "sub_flows" in parsed:
                return {
                    "sub_flows": parsed["sub_flows"],
                    "trace_overview": parsed.get("trace_overview", ""),
                }
            elif "span_groups" in parsed:
                sub_flows = []
                for g in parsed["span_groups"]:
                    sub_flows.append(
                        {
                            "name": g.get("signal", "unnamed"),
                            "spans": g.get("spans", []),
                            "summary": g.get("signal", ""),
                            "flags": [],
                        }
                    )
                return {"sub_flows": sub_flows, "trace_overview": ""}

            return {"sub_flows": [], "trace_overview": ""}

        except Exception as e:
            logger.warning(f"Chauffeur analysis failed: {e}")
            return {"sub_flows": [], "trace_overview": ""}
