"""Number only project-authorized, run-joined trace evidence; never infer causes."""

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation

from model_hub.services.experiment_run_traces import (
    EXAMPLE_ATTRIBUTE,
    RUN_ID_ATTRIBUTE,
    TRIAL_ATTRIBUTE,
    _attributes,
)
from model_hub.services.results_catalog import ResultsReadError
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailReadUnavailable,
    read_trace_detail,
)

MAX_TRACE_READS = 32
MAX_TRACE_BYTES = 4 * 1024 * 1024
TOO_MANY_TRACES = "Too many traces to show here: open the recorded trace for steps"
TRACE_TOO_LARGE = "Trace too large to show here: open the recorded trace for steps"


class TraceBudgetExceeded(ResultsReadError):
    """One request's trace read budget is spent. A trial then shows its reason
    instead of steps; a read the page cannot do without still answers 503."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message, 503)
        self.reason = reason


def decoded(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            pass
    return value


def same_trial(value, number):
    if type(value) not in (int, float, str):
        return False
    try:
        trial = Decimal(value)
        return trial.is_finite() and trial == number
    except InvalidOperation:
        return False


def steps_of(spans):
    ids = {(s.get("trace_id"), s["id"]) for s in spans}
    children = [
        s
        for s in spans
        if (
            s.get("trace_id"),
            s.get("parent_span_id"),
        )
        in ids
    ]
    child_ids = {(s.get("trace_id"), s["id"]) for s in children}
    parents = {(s.get("trace_id"), s.get("parent_span_id")) for s in spans}
    steps = [
        s
        for s in spans
        if (s.get("trace_id"), s["id"]) in child_ids
        or (s.get("trace_id"), s["id"]) not in parents
    ]
    ordered = sorted(
        steps,
        key=lambda s: (
            str(s.get("start_time") or ""),
            str(s.get("trace_id")),
            s["id"],
        ),
    )
    steps = []
    for n, span in enumerate(ordered, 1):
        attrs = _attributes(span)
        failed = str(span.get("status", "")).upper() == "ERROR"
        kind = str(span.get("observation_type") or "unknown").lower()
        kind = {"generation": "llm", "retrieval": "retriever"}.get(kind, kind)
        start, end = span.get("start_time"), span.get("end_time")
        ms = span.get("latency_ms")
        if ms is None and isinstance(start, datetime) and isinstance(end, datetime):
            ms = (end - start).total_seconds() * 1000
        steps.append(
            {
                "n": n,
                "id": span["id"],
                "trace_id": str(span["trace_id"]),
                "type": kind,
                "name": span.get("name") or "step",
                "ms": ms,
                "input": decoded(span.get("input")),
                "output": decoded(span.get("output")),
                "status": "error" if failed else "ok",
                "error": (span.get("status_message") or "Error") if failed else None,
                "model": span.get("model"),
                "provider": span.get("provider"),
                "tokens": span.get("total_tokens"),
                "cost": span.get("cost"),
                "mode": attrs.get("tool.mode"),
            }
        )
    return steps


class TaskTraces:
    def __init__(self, request):
        self.request, self.projects = request, None
        self.deadline, self.reads = ReadDeadline.start(6000), 0
        self.bytes = 0

    def read(self, trace_id, project_ids=None):
        if self.projects is None:
            from model_hub.views.experiment_run_traces import _project_ids

            self.projects = _project_ids(self.request)
        projects = self.projects if project_ids is None else project_ids
        if not set(projects) <= set(self.projects):
            raise ResultsReadError("Trace not found", 404)
        try:
            remaining = self.deadline.remaining_ms()
        except ReadDeadlineExceeded as exc:
            raise TraceBudgetExceeded(
                "Trace read deadline exceeded", TOO_MANY_TRACES
            ) from exc
        if self.reads >= MAX_TRACE_READS:
            raise TraceBudgetExceeded(
                "Trace selection exceeds the read limit", TOO_MANY_TRACES
            )
        self.reads += 1
        try:
            detail = read_trace_detail(
                analytics=V2AnalyticsQueryService(),
                project_ids=projects,
                trace_id=trace_id,
                include_annotations=False,
                deadline_ms=remaining,
            )
        except TraceDetailNotFound:
            return None
        except TraceDetailReadUnavailable as exc:
            if exc.code == "span_limit_exceeded":
                raise TraceBudgetExceeded(
                    "Trace exceeds the span limit", TRACE_TOO_LARGE
                ) from exc
            if exc.code == "deadline_exceeded" and self.spent():
                raise TraceBudgetExceeded(
                    "Trace read deadline exceeded", TOO_MANY_TRACES
                ) from exc
            raise ResultsReadError("Traces are temporarily unavailable", 503) from exc
        size = len(json.dumps(detail.spans, default=str).encode())
        # A rejected trace is not counted, so smaller ones can still be shown.
        if self.bytes + size > MAX_TRACE_BYTES:
            raise TraceBudgetExceeded(
                "Trace selection exceeds the byte limit", TRACE_TOO_LARGE
            )
        self.bytes += size
        return detail

    def spent(self) -> bool:
        """Whether this request's shared read deadline has run out."""
        try:
            self.deadline.remaining_ms()
        except ReadDeadlineExceeded:
            return True
        return False

    def expand(self, trial, item):
        if not item or not trial["trace_id"]:
            return
        try:
            detail = self.read(trial["trace_id"])
        except TraceBudgetExceeded as exc:
            # Only this trial goes without steps; the page and the rest stay.
            trial["no_trace_reason"] = exc.reason
            return
        spans = detail.spans if detail else ()
        roots = (
            [s for s in spans if s["id"] == item.root_span_id]
            if (item.root_span_id)
            else [s for s in spans if not s.get("parent_span_id")]
        )
        attrs = _attributes(roots[0]) if len(roots) == 1 else {}
        joined = str(attrs.get(RUN_ID_ATTRIBUTE)) == str(item.run_id)
        joined &= attrs.get(EXAMPLE_ATTRIBUTE) in (None, "", str(item.example_id))
        joined &= same_trial(
            attrs.get(TRIAL_ATTRIBUTE, item.trial_number),
            item.trial_number,
        )
        joined &= all(
            _attributes(s).get(RUN_ID_ATTRIBUTE)
            in (
                None,
                "",
                str(item.run_id),
            )
            for s in spans
        )
        if not joined:
            trial.update(trace_id=None, no_trace_reason="No authorized run trace")
            return
        trial["project_id"] = detail.project_id
        self.attach(trial, spans)

    @staticmethod
    def attach(trial, spans):
        spans = list({(str(s["trace_id"]), s["id"]): s for s in spans}.values())
        steps = steps_of(spans)
        # One authorized evidence set for Steps, Graph, Timeline and inspection.
        fields = (
            "id",
            "trace_id",
            "parent_span_id",
            "name",
            "observation_type",
            "start_time",
            "end_time",
            "latency_ms",
            "input",
            "output",
            "status",
            "status_message",
            "model",
            "provider",
            "total_tokens",
            "cost",
        )
        trial["trace_spans"] = [
            {**{k: s.get(k) for k in fields}, "span_attributes": _attributes(s)}
            for s in spans
        ]
        trial.update(steps=steps, no_trace_reason=None if steps else "Trace is empty")
        trial["tool_calls"] = sum(s["type"] == "tool" for s in steps)
        trial["tool_errors"] = sum(
            s["type"] == "tool" and s["status"] == "error" for s in steps
        )
        trial["story"] = [
            {
                "beat_id": f"{s['trace_id']}:{s['id']}",
                "step_n": s["n"],
                "trace_id": s["trace_id"],
                "span_id": s["id"],
                "text": s["name"],
                "tone": "bad" if s["status"] == "error" else "neutral",
            }
            for s in steps
        ]
        answer = next(
            (
                s
                for s in reversed(steps)
                if s["type"] == "llm" and s["output"] == trial["output"]
            ),
            None,
        )
        if answer:
            trial["final_answer_step_n"] = answer["n"]
