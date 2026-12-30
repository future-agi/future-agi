"""Production lanes are bound to the selected row's persisted Observe source."""

from model_hub.models.row_sources import RowSource
from model_hub.services.results_catalog import ResultsReadError
from model_hub.services.task_trace_steps import decoded
from model_hub.utils.span_usage import usage_row
from tracer.services.trajectdb.span_reader import (
    SESSION_REMAP,
    get_reader,
    trace_usage,
)
from tracer.services.trajectdb.trace_session_dict_reader import resolve_session_fields

MAX_SESSION_TRACES = 32


def row_session_source(request, dataset, row_id):
    from tracer.views.trace import _project_queryset_for_request

    return (
        RowSource.objects.filter(
            dataset=dataset,
            row_id=row_id,
            row__deleted=False,
            row__dataset=dataset,
            organization_id=dataset.organization_id,
            workspace_id=dataset.workspace_id,
            project_id__in=_project_queryset_for_request(request).values("id"),
            session_missing=False,
        )
        .exclude(session_id__isnull=True)
        .exclude(session_id="")
        .first()
    )


def session_source(request, dataset, row_id, lane_id, *, deadline=None):
    source = row_session_source(request, dataset, row_id)
    if source is None:
        raise ResultsReadError("Session not found on this row", 404)
    try:
        fields = resolve_session_fields(
            [source.session_id],
            project_id=str(source.project_id),
            deadline=deadline,
        ).get(source.session_id)
    except Exception as exc:
        raise ResultsReadError("Session is temporarily unavailable", 503) from exc
    if (
        not fields
        or str(fields.get("project_id")) != str(source.project_id)
        or lane_id[8:]
        not in (
            source.session_id,
            fields.get("external_session_id"),
        )
    ):
        raise ResultsReadError("Session not found on this row", 404)
    return source, fields


def _trace_output(spans):
    """The answer of one trace of a session, whose spans are in start order.

    It is the root's, or the first span's when the root is of no session. Where that
    span holds no message, the last model call that has an output gives it.
    """
    first = next((s for s in spans if not s.get("parent_span_id")), spans[0])
    if first.get("input") or first.get("output"):
        return first.get("output")
    replies = [
        s["output"] for s in spans if s["observation_type"] == "llm" and s.get("output")
    ]
    return replies[-1] if replies else None


def session_lane(request, dataset, row_id, rid, traces):
    from model_hub.services.task_comparison import text

    source, fields = session_source(
        request,
        dataset,
        row_id,
        rid,
        deadline=traces.deadline,
    )
    try:
        with get_reader(traces.deadline) as reader:
            # Every id the session is stored under.
            _, group = reader.resolve_ids(SESSION_REMAP, [source.session_id])
            trace_ids = reader.session_trace_ids(
                str(source.project_id), source.session_id
            )
    except Exception as exc:
        raise ResultsReadError("Session is temporarily unavailable", 503) from exc
    if not trace_ids:
        raise ResultsReadError("Session not found on this row", 404)
    if len(trace_ids) > MAX_SESSION_TRACES:
        raise ResultsReadError("Session exceeds the trace read limit", 503)
    by_trace = []
    for trace_id in trace_ids:
        detail = traces.read(trace_id, [str(source.project_id)])
        members = [
            s
            for s in (detail.spans if detail else ())
            if str(s.get("trace_session_id")) in group
        ]
        if not members:
            raise ResultsReadError("Session trace is unavailable", 503)
        members.sort(key=lambda s: (s["start_time"], s["id"]))
        by_trace.append(members)
    by_trace.sort(key=lambda members: (members[0]["start_time"], members[0]["trace_id"]))
    spans = [span for members in by_trace for span in members]
    totals = []
    for members in by_trace:
        usage = trace_usage([usage_row(span) for span in members])
        roots = [s["latency_ms"] for s in members if not s.get("parent_span_id")]
        totals.append(
            {
                "cost_usd": usage.cost,
                "tokens": usage.tokens,
                "wall_ms": min(roots) if roots else None,
            }
        )
    output = decoded(_trace_output(by_trace[-1]))
    trial = {
        "trial": 1,
        "outcome": "production",
        "trace_id": by_trace[0][0]["trace_id"],
        "trace_ids": [members[0]["trace_id"] for members in by_trace],
        "output": output,
        "final_answer": text(output) if output is not None else None,
        "checks": [],
        "scores": {},
        "error": None,
        "project_id": str(source.project_id),
    }
    for name in ("cost_usd", "wall_ms", "tokens"):
        values = [total[name] for total in totals]
        trial[name] = sum(values) if all(v is not None for v in values) else None
    traces.attach(trial, spans)
    return {
        "run_id": rid,
        "label": "Production",
        "name": fields["external_session_id"],
        "kind": "production",
        "color_index": 7,
        "ran_row": True,
        "selected_trial": 1,
        "trials": [trial],
        "sibling_run_ids": [rid],
        "session": {
            "id": source.session_id,
            "name": fields["external_session_id"],
            "started_at": fields.get("first_seen"),
            "user": None,
            "agent": None,
            "resolution": None,
            "resolution_reason": None,
        },
    }
