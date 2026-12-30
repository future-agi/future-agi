"""The traces a code agent's own process exported during one run.

A run of a ``source`` agent marks every span its process exports with the job id
as a resource attribute, and every span of a scenario with that call's id. The
collector stores them in the agent's hidden simulation project. These reads list
one call's traces, newest first, and sum each call's model calls, by the job
mark, scoped to that project and to the job's own time window.
"""

from __future__ import annotations

import math
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.db.models import Max
from django.utils import timezone

from simulate.models import CallExecution, HostedHarnessJob, TestExecution
from simulate.models.test_execution import CallExecutionSnapshot
from simulate.services.agent_setup import AgentNotFound, launched_agent_summary
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.simulation_project import agent_of_run, simulation_project_of
from tracer.services.trajectdb import TrajectDbError, TrajectDbQueryService
from tracer.utils.semantic_conventions import AttributeAliases

logger = structlog.get_logger(__name__)

RUN_MARK_KEY = "fi.simulation.job_id"
CALL_MARK_KEY = "fi.simulator.call_execution_id"
# The sandbox stamps a call some of whose model calls it could not measure.
UNMEASURED_KEY = "fi.simulation.instrumentation"
# Where a sender reports what a span cost, as the collector reads them (fi-collector
# adapter.go userCost). It prices a span from its tokens only when none of them holds
# a number.
REPORTED_COST_KEYS = (
    *AttributeAliases.COST_TOTAL,
    *AttributeAliases.COST_INPUT,
    *AttributeAliases.COST_OUTPUT,
    "gen_ai.usage.total_cost",
    "gen_ai.usage.input_cost",
    "gen_ai.usage.output_cost",
)
# How the collector priced a span: "provider_reported", "estimated" or "unknown". It
# marks only a profiled producer's or a non-additive span (converter.go trackCost);
# the others carry no marker, and their cost keys say whether a cost was reported.
COST_KIND_KEY = "fi.cost.kind"
REQUEST_MODEL_KEY = "gen_ai.request.model"
# What Go's strings.TrimSpace trims, and the text its strconv.ParseFloat takes, with
# underscores between digits (fi-collector/pkg/adapter/adapter.go).
_GO_SPACES = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2028\u2029\u202f\u205f\u3000"
    + "".join(map(chr, range(0x2000, 0x200B)))
)
_GO_DECIMAL_FLOAT = re.compile(
    r"[+-]?(?:[0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?|\.[0-9](?:_?[0-9])*)"
    r"(?:[eE][+-]?[0-9](?:_?[0-9])*)?"
)
_GO_HEX_FLOAT = re.compile(
    r"[+-]?0[xX](?:_?[0-9a-fA-F](?:_?[0-9a-fA-F])*(?:\.(?:[0-9a-fA-F](?:_?[0-9a-fA-F])*)?)?"
    r"|\.[0-9a-fA-F](?:_?[0-9a-fA-F])*)[pP][+-]?[0-9](?:_?[0-9])*"
)
_GO_SPECIAL_FLOAT = re.compile(r"nan|[+-]?inf(?:inity)?", re.IGNORECASE)
READ_TIMEOUT_MS = 2000
RUN_USAGE_MAX_TIMEOUT_MS = 15_000
_RUN_USAGE_BASE_CALLS = 50
_RUN_USAGE_MS_PER_EXTRA_CALL = 20
MAX_TRACES = 200
# Trace ids of one IN list, and branches of one UNION ALL (the server takes 32).
_IDS_PER_STATEMENT = 1_000
_TRACES_PER_STATEMENT = 30
TRACED_AGENT_KIND = "source"
ROOT_LOOKUP_WINDOW_MARGIN = timedelta(hours=24)
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class RunTrace:
    trace_id: str
    name: str | None
    start_time: datetime | None
    status: str | None
    latency_ms: int | None
    call_execution_id: str | None


@dataclass(frozen=True)
class RunTracesSource:
    job: HostedHarnessJob
    project_id: str
    # The run's agent version names no tracing, so only the sandbox's own measuring can put
    # its spans in the hidden project (the agent's exporters never reach it): any span there
    # carries the model, tokens and timing, never a prompt or a reply.
    measured_automatically: bool = False


@dataclass(frozen=True)
class RunTraces:
    project_id: str | None
    traces: list[RunTrace]


@dataclass(frozen=True)
class CallUsage:
    """One call's model calls, from the LLM spans of its traces."""

    models: list[str]
    llm_spans: int
    # None when an LLM or embedding span carried no cost.
    cost_usd: float | None
    # The models named by its spans that carried no cost, so had no price.
    unpriced_models: list[str] = field(default_factory=list)
    # The sandbox could not measure one of its model calls: its spans say so, so none
    # is lost, and its cost is unknown.
    partial: bool = False


def run_traces_source(execution: TestExecution) -> RunTracesSource | None:
    job = HostedHarnessJob.no_workspace_objects.filter(
        test_execution=execution, deleted=False
    ).first()
    if job is None:
        return None
    agent = agent_of_run(execution)
    if agent is None:
        return None
    version = execution.agent_version or execution.run_test.agent_version
    try:
        summary = launched_agent_summary(
            agent.id, agent_version_id=version.id if version else None
        )
    except AgentNotFound:
        return None
    if summary.kind != TRACED_AGENT_KIND:
        return None
    project = simulation_project_of(agent.id)
    # The helper also returns a deleted project; its spans are not served.
    if project is None or project.deleted:
        return None
    return RunTracesSource(
        job=job,
        project_id=str(project.id),
        measured_automatically=summary.instrumentation == "none",
    )


class CallNotInRun(ValueError):
    """The call asked for is not a call of this run."""


def list_run_traces(
    execution: TestExecution,
    *,
    call_execution_id: uuid.UUID,
    resolve_missing_roots: bool = False,
) -> RunTraces:
    # A trace no call owns is never shown, so a read always names one call of this run.
    if not CallExecution.objects.filter(
        id=call_execution_id, test_execution=execution
    ).exists():
        raise CallNotInRun(str(call_execution_id))
    source = run_traces_source(execution)
    if source is None:
        return RunTraces(project_id=None, traces=[])
    return RunTraces(
        project_id=source.project_id,
        traces=read_run_traces(
            source,
            call_execution_id=str(call_execution_id),
            since=call_resets(execution, call_execution_id=call_execution_id).get(
                str(call_execution_id)
            ),
            resolve_missing_roots=resolve_missing_roots,
        ),
    )


def call_resets(
    execution: TestExecution, *, call_execution_id: uuid.UUID | None = None
) -> dict[str, datetime]:
    """When each re-run call was last reset for a re-run of the call itself, by call id.
    A re-run keeps the call's id and the job's marks, so this is the only line between
    the spans of its attempts. A call never reset is missing."""
    execution_id = getattr(execution, "id", None)
    if execution_id is None:
        return {}
    snapshots = CallExecutionSnapshot.objects.filter(
        call_execution__test_execution_id=execution_id,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
    )
    if call_execution_id is not None:
        snapshots = snapshots.filter(call_execution_id=call_execution_id)
    rows = (
        snapshots.order_by()
        .values("call_execution_id")
        .annotate(reset=Max("snapshot_timestamp"))
    )
    return {str(row["call_execution_id"]): row["reset"] for row in rows}


# -- the statements -----------------------------------------------------------------
#
# TrajectDB holds one state of a span: when an agent with two exporters sends one span
# twice, the later copy is the span. It keeps a span's resource attributes in the same
# map as its own, and answers a comparison with an attribute or its value from its
# columns; any function of an attribute makes it decode whole spans, hundreds of times
# slower. So the statements only select, and Python decides.

_CALL_MARK = f"attributes['{CALL_MARK_KEY}']"


def _job_scope_sql() -> str:
    """The job's spans in its agent's hidden project, within the job's own window."""
    return (
        "project_id = %(project_id)s AND is_deleted = 0 "
        "AND start_ns >= %(window_start_ns)s "
        "AND start_ns <= %(window_end_ns)s "
        f"AND attributes['{RUN_MARK_KEY}'] = %(job_id)s"
    )


def _job_scope_params(source: RunTracesSource) -> dict[str, Any]:
    job = source.job
    return {
        "project_id": source.project_id,
        "job_id": str(job.id),
        "window_start_ns": _epoch_ns(job.created_at),
        "window_end_ns": _epoch_ns(job.terminal_at or timezone.now()),
    }


def call_trace_ids_sql() -> str:
    """The traces with a span of the call's current attempt that names the call."""
    return (
        "SELECT DISTINCT trace_id FROM spans "
        f"WHERE {_job_scope_sql()} "
        f"AND {_CALL_MARK} = %(call_execution_id)s "
        "AND start_ns > %(attempt_since_ns)s"
    )


def trace_calls_sql(*, of_traces: bool = False) -> str:
    """The first start of each call mark in each trace; an unmarked span's is NULL."""
    traces = " AND trace_id IN %(trace_ids)s" if of_traces else ""
    return (
        f"SELECT trace_id, {_CALL_MARK} AS call_mark, min(start_ns) AS first_start_ns "
        f"FROM spans WHERE {_job_scope_sql()}{traces} "
        "GROUP BY trace_id, call_mark"
    )


def billed_spans_sql() -> str:
    """Every LLM and embedding span of the job, with what says its model and price."""
    costs = ", ".join(
        f"attributes['{key}'] AS reported_{index}"
        for index, key in enumerate(REPORTED_COST_KEYS)
    )
    return (
        f"SELECT trace_id, {_CALL_MARK} AS call_mark, kind, model, "
        f"attributes['{REQUEST_MODEL_KEY}'] AS request_model, cost_usd, "
        f"attributes['{COST_KIND_KEY}'] AS cost_kind, {costs} "
        f"FROM spans WHERE {_job_scope_sql()} AND kind IN ('LLM', 'EMBEDDING')"
    )


def unmeasured_spans_sql() -> str:
    """The spans the sandbox stamped on a call it could not wholly measure."""
    return (
        f"SELECT trace_id, {_CALL_MARK} AS call_mark "
        f"FROM spans WHERE {_job_scope_sql()} "
        f"AND attributes['{UNMEASURED_KEY}'] = 'partial'"
    )


def trace_roots_sql(traces: int, *, in_job: bool = True) -> str:
    """The root spans of single traces, one branch per trace: only ``trace_id = ...``
    is served by an index.

    ``in_job`` keeps to the job's marked spans and window. Without it a root need not
    carry the job's mark and may start ``ROOT_LOOKUP_WINDOW_MARGIN`` outside the
    window, for traces already proven to be the call's."""
    if not 0 < traces <= _TRACES_PER_STATEMENT:
        raise ValueError("a root read takes 1 to 30 traces")
    scope = _job_scope_sql() if in_job else (
        "project_id = %(project_id)s AND is_deleted = 0 "
        "AND start_ns >= %(root_window_start_ns)s "
        "AND start_ns <= %(root_window_end_ns)s"
    )
    return " UNION ALL ".join(
        "SELECT trace_id, span_id, name, start_ns, status, duration_ms FROM spans "
        f"WHERE {scope} AND trace_id = %(trace_{index})s "
        "AND ifNull(parent_span_id, '') = ''"
        for index in range(traces)
    )


# -- reading ------------------------------------------------------------------------


def _epoch_ns(at: datetime) -> int:
    value = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    delta = value - _UTC_EPOCH
    return (
        (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    ) * 1_000


def _moment(ns: int) -> datetime:
    return _UTC_EPOCH + timedelta(microseconds=int(ns) // 1_000)


def _rows(
    sql: str, params: Mapping[str, Any], deadline: ReadDeadline
) -> list[dict[str, Any]]:
    return TrajectDbQueryService().execute(sql, params, deadline=deadline).as_dicts()


@dataclass(frozen=True)
class _TraceCall:
    """When a trace began in the job, and the call it belongs to: the one named on its
    earliest span that names a non-empty one, the lesser id on a tie."""

    start_ns: int
    call_id: str | None


def _trace_calls(rows: Iterable[Mapping[str, Any]]) -> dict[str, _TraceCall]:
    starts: dict[str, int] = {}
    marks: dict[str, tuple[int, str]] = {}
    for row in rows:
        trace_id, start = str(row["trace_id"]), int(row["first_start_ns"])
        starts[trace_id] = min(start, starts.get(trace_id, start))
        if row["call_mark"]:
            mark = (start, str(row["call_mark"]))
            marks[trace_id] = min(mark, marks.get(trace_id, mark))
    return {
        trace_id: _TraceCall(start, marks[trace_id][1] if trace_id in marks else None)
        for trace_id, start in starts.items()
    }


def _trace_roots(
    trace_ids: Iterable[str],
    params: Mapping[str, Any],
    deadline: ReadDeadline,
    *,
    in_job: bool = True,
) -> dict[str, dict[str, Any]]:
    """The earliest root of each trace that has one, the lesser span id on a tie."""
    ids = list(dict.fromkeys(trace_ids))
    roots: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), _TRACES_PER_STATEMENT):
        chunk = ids[start : start + _TRACES_PER_STATEMENT]
        named = {f"trace_{index}": trace_id for index, trace_id in enumerate(chunk)}
        sql = trace_roots_sql(len(chunk), in_job=in_job)
        for row in _rows(sql, {**params, **named}, deadline):
            trace_id = str(row["trace_id"])
            held = roots.get(trace_id)
            if held is None or (int(row["start_ns"]), str(row["span_id"])) < (
                int(held["start_ns"]),
                str(held["span_id"]),
            ):
                roots[trace_id] = row
    return roots


def _run_trace(
    trace_id: str, root: Mapping[str, Any] | None, call_id: str
) -> RunTrace:
    if root is None:
        return RunTrace(trace_id, None, None, None, None, call_id)
    return RunTrace(
        trace_id=trace_id,
        name=root["name"] or "",
        start_time=_moment(root["start_ns"]),
        status=root["status"],
        latency_ms=int(root["duration_ms"] or 0),
        call_execution_id=call_id,
    )


def _trace_sort_key(trace: RunTrace) -> tuple[bool, int, str]:
    """Traces without a root first, then the newest root first, then by trace id."""
    if trace.start_time is None:
        return (False, 0, trace.trace_id)
    return (True, -_epoch_ns(trace.start_time), trace.trace_id)


def read_run_traces(
    source: RunTracesSource,
    *,
    call_execution_id: str,
    since: datetime | None = None,
    resolve_missing_roots: bool = False,
) -> list[RunTrace]:
    """One call's traces, at most ``MAX_TRACES``.

    A trace is the call's when the call is the one it belongs to (``_TraceCall``) and
    all of it began after ``since``, the call's last reset: an earlier attempt's spans
    carry the same marks. With ``resolve_missing_roots`` a listed trace with no root in
    the job is looked up again without the job's mark; a failure there leaves the trace
    without a root, with a warning, rather than failing the list.
    """
    deadline = ReadDeadline.start(READ_TIMEOUT_MS)
    since_ns = _epoch_ns(since) if since else 0
    params = _job_scope_params(source)
    found = _rows(
        call_trace_ids_sql(),
        {
            **params,
            "call_execution_id": call_execution_id,
            "attempt_since_ns": since_ns,
        },
        deadline,
    )
    ids = [str(row["trace_id"]) for row in found]
    owned: list[str] = []
    for start in range(0, len(ids), _IDS_PER_STATEMENT):
        chunk = tuple(ids[start : start + _IDS_PER_STATEMENT])
        calls = _trace_calls(
            _rows(
                trace_calls_sql(of_traces=True),
                {**params, "trace_ids": chunk},
                deadline,
            )
        )
        owned += [
            trace_id
            for trace_id, call in calls.items()
            if call.call_id == call_execution_id and call.start_ns > since_ns
        ]
    roots = _trace_roots(owned, params, deadline)
    traces = sorted(
        (_run_trace(tid, roots.get(tid), call_execution_id) for tid in owned),
        key=_trace_sort_key,
    )[:MAX_TRACES]
    missing = [trace.trace_id for trace in traces if trace.start_time is None]
    if not (resolve_missing_roots and missing):
        return traces
    job = source.job
    try:
        recovered = _trace_roots(
            missing,
            {
                "project_id": source.project_id,
                "root_window_start_ns": _epoch_ns(
                    job.created_at - ROOT_LOOKUP_WINDOW_MARGIN
                ),
                "root_window_end_ns": _epoch_ns(
                    (job.terminal_at or timezone.now()) + ROOT_LOOKUP_WINDOW_MARGIN
                ),
            },
            ReadDeadline.start(READ_TIMEOUT_MS),
            in_job=False,
        )
    except (TrajectDbError, TimeoutError) as exc:
        logger.warning(
            "run_trace_roots_lookup_failed",
            project_id=source.project_id,
            job_id=str(job.id),
            trace_count=len(missing),
            error=type(exc).__name__,
        )
        return traces
    return sorted(
        (
            _run_trace(trace.trace_id, recovered[trace.trace_id], call_execution_id)
            if trace.trace_id in recovered
            else trace
            for trace in traces
        ),
        key=_trace_sort_key,
    )


# -- what a span cost ---------------------------------------------------------------


def _cost_number(value: Any) -> float | None:
    """The number a cost attribute holds, as the collector reads it (adapter.go
    firstNumber: a number, or text that Go's ``ParseFloat`` takes once trimmed)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip(_GO_SPACES)
    if _GO_DECIMAL_FLOAT.fullmatch(text) or _GO_SPECIAL_FLOAT.fullmatch(text):
        return float(text.replace("_", ""))
    if _GO_HEX_FLOAT.fullmatch(text):
        try:
            return float.fromhex(text.replace("_", ""))
        except OverflowError:
            return -math.inf if text.startswith("-") else math.inf
    return None


def _is_price(value: float | None) -> bool:
    """Whether a value is a price: a finite number, zero or more."""
    return value is not None and math.isfinite(value) and value >= 0


def _span_price(row: Mapping[str, Any]) -> float | None:
    """What a span cost, or None when it had no price.

    The cost column holds what the collector made of the sender's report (adapter.go
    userCost: the total, else input plus output) or its own estimate, and it must be a
    price. The collector's marker says which, when the span has one (converter.go
    trackCost). A span without one was reported when a cost key holds a number and every
    such key is a price: a negative side summed into a zero is none. A zero is a price
    when it was reported or marked an estimate (a catalogued free model); an unmarked
    default zero is none."""
    cost = _cost_number(row["cost_usd"])
    if cost is None or not _is_price(cost):
        return None
    kind = row["cost_kind"] or ""
    if kind in ("provider_reported", "estimated"):
        return cost
    if kind == "unknown":
        return None
    reported = [
        number
        for index in range(len(REPORTED_COST_KEYS))
        if (number := _cost_number(row[f"reported_{index}"])) is not None
    ]
    if reported:
        return cost if all(map(_is_price, reported)) else None
    return cost if cost > 0 else None


@dataclass
class _Usage:
    models: set[str] = field(default_factory=set)
    llm_spans: int = 0
    costs: list[float] = field(default_factory=list)
    unpriced: bool = False
    unpriced_models: set[str] = field(default_factory=set)
    partial: bool = False

    def add(self, row: Mapping[str, Any]) -> None:
        # The request model the span names, else its model column, for an instrumentor
        # that names its model in another convention.
        model = str(row["request_model"] or row["model"] or "")
        if row["kind"] == "LLM":
            self.llm_spans += 1
            if model:
                self.models.add(model)
        price = _span_price(row)
        if price is not None:
            self.costs.append(price)
            return
        self.unpriced = True
        if model:
            self.unpriced_models.add(model)

    def result(self) -> CallUsage:
        unknown = self.unpriced or self.partial
        return CallUsage(
            models=sorted(self.models),
            llm_spans=self.llm_spans,
            cost_usd=None if unknown else math.fsum(self.costs),
            unpriced_models=sorted(self.unpriced_models),
            partial=self.partial,
        )


def _run_usage_timeout_ms(
    execution: TestExecution, *, call_count: int | None = None
) -> int:
    """Scale the usage read budget with the run's call count.

    Small runs keep ``READ_TIMEOUT_MS``; larger runs scale linearly up to
    ``RUN_USAGE_MAX_TIMEOUT_MS`` so high-volume jobs do not fail with a 503
    before their spans are read.
    """
    if call_count is None:
        execution_id = getattr(execution, "id", None)
        if execution_id is None:
            return READ_TIMEOUT_MS
        call_count = CallExecution.objects.filter(
            test_execution_id=execution_id
        ).count()
    extra_calls = max(int(call_count) - _RUN_USAGE_BASE_CALLS, 0)
    return min(
        READ_TIMEOUT_MS + extra_calls * _RUN_USAGE_MS_PER_EXTRA_CALL,
        RUN_USAGE_MAX_TIMEOUT_MS,
    )


def run_usage(execution: TestExecution) -> dict[str, CallUsage] | None:
    """Each call's model calls in a run, by call id; a call that exported no LLM or
    embedding span, and that the sandbox did not flag partial, is missing. None when the
    run's agent is not traced, so none of its calls can be seen.

    A span counts for the call it names, else for the call of its trace. A trace that
    began before its call's last reset belongs to an earlier attempt and is left out. A
    span with no price leaves its call's cost unknown: it may be an unpriced model, and
    an unpriced model is not free. A call the sandbox could not wholly measure (a span
    stamped partial) reads unknown too: some of its model calls sent no span."""
    source = run_traces_source(execution)
    if source is None:
        return None
    deadline = ReadDeadline.start(_run_usage_timeout_ms(execution))
    resets = {call: _epoch_ns(at) for call, at in call_resets(execution).items()}
    params = _job_scope_params(source)
    # The spans first: a trace that begins between the reads is then known to the
    # second one, never a span of a trace without a call or a start.
    billed = _rows(billed_spans_sql(), params, deadline)
    unmeasured = _rows(unmeasured_spans_sql(), params, deadline)
    if not (billed or unmeasured):
        return {}
    traces = _trace_calls(_rows(trace_calls_sql(), params, deadline))

    def call_of(row: Mapping[str, Any]) -> str | None:
        trace = traces.get(str(row["trace_id"]))
        if trace is None:
            return None  # deleted between the reads
        call_id = str(row["call_mark"] or trace.call_id or "")
        return call_id if call_id and trace.start_ns > resets.get(call_id, 0) else None

    usage: dict[str, _Usage] = defaultdict(_Usage)
    for row in billed:
        if call_id := call_of(row):
            usage[call_id].add(row)
    for row in unmeasured:
        # Kept with no billed span too: its model call went unmeasured, so it is not a
        # call that exported nothing.
        if call_id := call_of(row):
            usage[call_id].partial = True
    return {call_id: found.result() for call_id, found in usage.items()}

