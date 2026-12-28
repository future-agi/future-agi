"""
Temporal activities for Imagine dynamic analysis.

These run on the tasks_xl worker (LLM-heavy).
"""

import asyncio
import uuid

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

    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import collector_tombstones, get_reader
    from tracer.services.clickhouse.v2.query_builders.trace_detail import (
        trace_summary_from_spans,
    )

    def _load_project_and_trace() -> tuple[Project | None, str | None, bool]:
        if not input.project_id:
            return None, None, False
        try:
            trace_uuid = uuid.UUID(str(input.trace_id))
            project = Project.no_workspace_objects.get(
                id=input.project_id,
                organization_id=input.org_id,
                deleted=False,
            )
        except (Project.DoesNotExist, ValueError, ValidationError):
            return None, None, False
        has_pg_trace = Trace.no_workspace_objects.filter(
            id=trace_uuid,
            project_id=project.id,
        ).exists()
        return project, str(trace_uuid), has_pg_trace

    def _collector_trace_exists(project_id: str, trace_id: str) -> bool:
        if not collector_tombstones.clickhouse_reads_enabled():
            return False
        try:
            live = collector_tombstones.live_span_counts(
                project_id,
                [trace_id],
                server_execution_cap_ms=collector_tombstones._READ_TIMEOUT_MS,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on ClickHouse read
            logger.warning(
                "imagine_collector_trace_lookup_failed",
                trace_id=trace_id,
                project_id=project_id,
                error=str(exc),
            )
            return False
        return bool(live.get(trace_id))

    project, canonical_trace_id, has_pg_trace = await database_sync_to_async(
        _load_project_and_trace
    )()
    trace_exists = has_pg_trace
    if project is not None and canonical_trace_id is not None and not trace_exists:
        trace_exists = await database_sync_to_async(_collector_trace_exists)(
            str(project.id), canonical_trace_id
        )
    if project is None or canonical_trace_id is None or not trace_exists:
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
    # list_by_trace_ids orders one trace's spans by start_time. input/output
    # are JSON-string columns on CH — keep them as strings for the truncated
    # display string below (matches the prior `str(...)[:300]`).
    reader = await database_sync_to_async(get_reader)()
    trace_project_id = str(project.id)

    def _fetch_spans():
        try:
            # Scoped to the verified trace's project: the same trace id can
            # exist in another project or organization.
            listed = reader.list_by_trace_ids(
                [canonical_trace_id],
                project_id=trace_project_id,
                include_heavy=False,
                limit=MAX_LISTED_SPANS,
            )
            if len(listed) < MAX_LISTED_SPANS:
                return listed, listed
            # There may be more: the count and the totals are the whole
            # trace's, read without any span's content.
            return listed, reader.scalar_metrics_by_trace_ids(
                [canonical_trace_id], project_id=trace_project_id
            )
        finally:
            reader.close()

    chspans, every_span = await database_sync_to_async(_fetch_spans)()
    if not has_pg_trace and not chspans:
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

    summary = trace_summary_from_spans(every_span)
    total_spans = summary["total_spans"] if summary is not None else len(every_span)

    project_name = project.name or "?"
    listed_only = (
        f" (the first {len(chspans)} are listed)" if total_spans > len(chspans) else ""
    )

    lines = [
        f"Trace ID: {canonical_trace_id}",
        f"Project: {project_name}",
        f"Spans: {total_spans}{listed_only}",
    ]
    if summary is not None:
        lines.append(
            f"Total: {summary['total_duration_ms']}ms latency, "
            f"{summary['total_tokens']} tokens"
        )
    else:
        logger.warning(
            "imagine_trace_summary_unavailable",
            trace_id=input.trace_id,
            project_id=trace_project_id,
            reason="ambiguous_span_identity",
        )
    lines.append("")

    for i, s in enumerate(chspans):
        lat = s.latency_ms or 0
        tok = s.total_tokens or 0
        model_str = f" model={s.model}" if s.model else ""
        lines.append(
            f"  {i + 1}. {s.name} [{s.observation_type or '?'}] "
            f"{lat}ms {tok}tok status={s.status or '?'}{model_str}"
        )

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
