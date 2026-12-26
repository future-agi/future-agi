"""
Temporal activities for Imagine dynamic analysis.

These run on the tasks_xl worker (LLM-heavy).
"""

import asyncio

import structlog
from temporalio import activity

from tfc.temporal.imagine.types import (
    CONTENT_UNAVAILABLE_ERROR_TYPE,
    FetchTraceInput,
    RunAnalysisInput,
    SaveResultInput,
)

logger = structlog.get_logger(__name__)

# The spans of a trace the prompt lists, earliest first.
MAX_LISTED_SPANS = 20


def _require_full_root(root) -> None:
    """The root's input and output go into the LLM prompt: a side whose full
    content could not be read fails the analysis (never retried: the content
    is gone) instead of handing the model a preview as the trace's content."""
    from temporalio.exceptions import ApplicationError

    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryContentUnavailable,
        require_full_content,
    )

    try:
        require_full_content(root, consumer="imagine_analysis")
    except TrajectoryContentUnavailable as exc:
        raise ApplicationError(
            "Full trace content is unavailable.",
            type=CONTENT_UNAVAILABLE_ERROR_TYPE,
            non_retryable=True,
        ) from exc


@activity.defn
async def fetch_trace_data(input: FetchTraceInput) -> str:
    """Fetch trace + spans from DB and format as context string for LLM.

    The trace is read only inside the saved view's project. A trace outside
    it, or a run with no project, is refused before anything is read.
    """
    from channels.db import database_sync_to_async
    from django.core.exceptions import ValidationError
    from temporalio.exceptions import ApplicationError

    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import get_reader

    def _load_trace() -> Trace | None:
        if not input.project_id:
            return None
        try:
            found: Trace = Trace.objects.select_related("project").get(
                id=input.trace_id,
                project_id=input.project_id,
                project__organization_id=input.org_id,
                project__deleted=False,
            )
        except (Trace.DoesNotExist, ValueError, ValidationError):
            return None
        return found

    trace = await database_sync_to_async(_load_trace)()
    if trace is None:
        logger.warning(
            "imagine_trace_not_in_project",
            trace_id=input.trace_id,
            project_id=input.project_id,
        )
        raise ApplicationError(
            "Trace not found in the saved view's project.",
            type="TraceNotFound",
            non_retryable=True,
        )

    # Spans now come from ClickHouse via CHSpanReader. The legacy ORM
    # call returned `.values("id", "name", ..., "input", "output", ...)`
    # in start_time order; CHSpan exposes these as dataclass fields and
    # list_by_trace already orders by start_time. input/output are
    # JSON-string columns on CH — keep them as strings for the truncated
    # display string below (matches the prior `str(...)[:300]`).
    reader = await database_sync_to_async(get_reader)()
    trace_project_id = str(trace.project_id)

    def _fetch_spans():
        try:
            # Scoped to the verified trace's project: the same trace id can
            # exist in another project or organization.
            listed = reader.list_by_trace(
                str(input.trace_id),
                project_id=trace_project_id,
                include_heavy=False,
                limit=MAX_LISTED_SPANS,
            )
            if len(listed) < MAX_LISTED_SPANS:
                return listed, listed
            # There may be more: the count and the totals are the whole
            # trace's, read without any span's content. That read gives a span
            # stored twice as two rows; it is still one span.
            listed_ids = {s.id for s in listed}
            others = {
                s.id: s
                for s in reader.scalar_metrics_by_trace_ids(
                    [str(input.trace_id)], project_id=trace_project_id
                )
                if s.id not in listed_ids
            }
            return listed, [*listed, *others.values()]
        finally:
            reader.close()

    chspans, every_span = await database_sync_to_async(_fetch_spans)()

    project_name = trace.project.name if trace.project else "?"
    listed_only = (
        f" (the first {len(chspans)} are listed)"
        if len(every_span) > len(chspans)
        else ""
    )

    lines = [
        f"Trace ID: {trace.id}",
        f"Project: {project_name}",
        f"Spans: {len(every_span)}{listed_only}",
        "",
    ]

    # A root's time already holds its children's. Without a root the longest
    # span is the nearest to the trace's own time.
    roots = [s.latency_ms or 0 for s in every_span if not s.parent_span_id]
    total_latency = (
        sum(roots) if roots else max((s.latency_ms or 0 for s in every_span), default=0)
    )
    total_tokens = sum(s.total_tokens or 0 for s in every_span)
    for i, s in enumerate(chspans):
        lat = s.latency_ms or 0
        tok = s.total_tokens or 0
        model_str = f" model={s.model}" if s.model else ""
        lines.append(
            f"  {i + 1}. {s.name} [{s.observation_type or '?'}] "
            f"{lat}ms {tok}tok status={s.status or '?'}{model_str}"
        )

    lines.insert(3, f"Total: {total_latency}ms latency, {total_tokens} tokens")

    # Root span input/output
    if chspans:
        root = chspans[0]
        _require_full_root(root)
        inp = str(root.input or "")[:300]
        out = str(root.output or "")[:300]
        if inp:
            lines.append(f"\nInput: {inp}")
        if out:
            lines.append(f"Output: {out}")

    return "\n".join(lines)


@activity.defn
async def run_llm_analysis(input: RunAnalysisInput) -> str:
    """Run LLM analysis using Falcon's LLM client. Returns markdown."""
    from tfc.ee_gating import EEFeature, check_ee_feature

    check_ee_feature(EEFeature.FALCON_AI, org_id=input.org_id, activity=True)

    try:
        from ee.falcon_ai.llm_client import FalconLLMClient
    except ImportError:
        from temporalio.exceptions import ApplicationError

        raise ApplicationError(
            "Falcon AI module not available.",
            type="FeatureUnavailable",
            non_retryable=True,
        )

    client = FalconLLMClient()

    full_prompt = (
        f"{input.prompt}\n\n"
        f"Trace context:\n{input.trace_context}\n\n"
        f"Respond in markdown. Be specific with numbers from the trace data. "
        f"Keep it concise (3-5 paragraphs max)."
    )

    messages = [{"role": "user", "content": full_prompt}]

    content = ""
    async for chunk in client.stream_completion(messages, tools=None):
        choices = chunk.get("choices", [])
        if not choices:
            continue
        delta = choices[0].get("delta", {})
        text = delta.get("content", "")
        if text:
            content += text
        if choices[0].get("finish_reason") == "stop":
            break

    if not content.strip():
        raise Exception("LLM returned empty response")

    return content


@activity.defn
async def save_analysis_result(input: SaveResultInput) -> None:
    """Save analysis result to DB."""
    from channels.db import database_sync_to_async

    def _save():
        from tracer.models.imagine_analysis import ImagineAnalysis

        try:
            analysis = ImagineAnalysis.objects.get(id=input.analysis_id)
            analysis.content = input.content
            analysis.status = input.status
            analysis.error = input.error
            analysis.save(update_fields=["content", "status", "error", "updated_at"])
        except ImagineAnalysis.DoesNotExist:
            logger.warning("imagine_analysis_not_found", id=input.analysis_id)

    await database_sync_to_async(_save)()
