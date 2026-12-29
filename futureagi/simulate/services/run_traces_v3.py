"""The traces a code agent's own process exported during one run.

A run of a ``source`` agent marks every span its process exports with the job id
as a resource attribute, and every span of a scenario with that call's id. The
collector stores them in the agent's hidden simulation project. These reads list
one call's traces, newest first, and sum each call's model calls, by the job
mark, scoped to that project and to the job's own time window.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.db.models import Max
from django.utils import timezone

from simulate.models import CallExecution, HostedHarnessJob, TestExecution
from simulate.models.test_execution import CallExecutionSnapshot
from simulate.services.agent_setup import AgentNotFound, launched_agent_summary
from tracer.services.clickhouse.client import CHError, get_clickhouse_client
from tracer.services.clickhouse.v2.query_builders import columns as cols
from tracer.services.simulation_project import agent_of_run, simulation_project_of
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
# How the collector priced a copy: "provider_reported", "estimated" or "unknown". It
# marks only a profiled producer's or a non-additive span (converter.go trackCost);
# the other copies carry no marker, and their cost keys say whether a cost was reported.
COST_KIND_KEY = "fi.cost.kind"
# Go's unicode.IsSpace characters trimmed by strings.TrimSpace (ASCII + Unicode
# spaces U+0085, U+00A0, U+1680, U+2000-U+200A, U+2028-U+2029, U+202F, U+205F, U+3000).
# Escaped with doubled backslashes for ClickHouse SQL string literals so RE2 receives
# \x09, \x{00A0}, etc. rather than SQL-unescaped raw bytes.
_COST_TEXT_SPACE_CLASS = (
    r"[\\x09-\\x0D\\x20\\x{0085}\\x{00A0}\\x{1680}\\x{2000}-\\x{200A}"
    r"\\x{2028}\\x{2029}\\x{202F}\\x{205F}\\x{3000}]"
)
_COST_TEXT_SPACE_REGEX = f"^{_COST_TEXT_SPACE_CLASS}+|{_COST_TEXT_SPACE_CLASS}+$"
# Go strconv.ParseFloat grammar for finite decimal and hexadecimal float strings
# with underscore digit separators (matching fi-collector/pkg/adapter/adapter.go).
_GO_DECIMAL_FLOAT_SQL_REGEX = (
    r"^[+-]?(?:[0-9](?:_?[0-9])*(?:\\.(?:[0-9](?:_?[0-9])*)?)?"
    r"|\\.[0-9](?:_?[0-9])*)(?:[eE][+-]?[0-9](?:_?[0-9])*)?$"
)
_GO_HEX_FLOAT_SQL_REGEX = (
    r"^[+-]?0[xX](?:_?[0-9a-fA-F](?:_?[0-9a-fA-F])*(?:\\.(?:[0-9a-fA-F](?:_?[0-9a-fA-F])*)?)?"
    r"|\\.[0-9a-fA-F](?:_?[0-9a-fA-F])*)[pP][+-]?[0-9](?:_?[0-9])*$"
)
# Go strconv.ParseFloat also parses case-insensitive NaN and [+-]Inf(inity); preserving
# those as Float64 NaN/Inf ensures _reported_cost_sql's arrayAll(isFinite(...)) still
# flags non-finite text totals alongside valid numeric cost parts.
_GO_SPECIAL_FLOAT_SQL_REGEX = r"^(?i)(?:nan|[+-]?inf(?:inity)?)$"
READ_TIMEOUT_MS = 2000
RUN_USAGE_MAX_TIMEOUT_MS = 15_000
_RUN_USAGE_BASE_CALLS = 50
_RUN_USAGE_MS_PER_EXTRA_CALL = 20
MAX_TRACES = 200
# Reset pairs per usage read; the size the span reader uses for ids in a query.
_RESET_PAIRS_PER_READ = 2500
TRACED_AGENT_KIND = "source"
ROOT_LOOKUP_WINDOW_MARGIN = timedelta(hours=24)
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The lower bound of a call that was never reset: before any span.
_NEVER_RESET = datetime.fromtimestamp(0, UTC)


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


def _job_scope_sql() -> str:
    """The job's spans in its agent's hidden project, within the job's own window."""
    job_mark = cols.json_path(cols.RESOURCE_ATTRS, RUN_MARK_KEY, "String")
    return (
        "WHERE project_id = %(project_id)s "
        "AND start_time >= %(window_start)s "
        "AND start_time <= %(window_end)s "
        f"AND {job_mark} = %(job_id)s "
    )


def _job_scope_params(source: RunTracesSource) -> dict[str, Any]:
    job = source.job
    return {
        "project_id": source.project_id,
        "job_id": str(job.id),
        "window_start": job.created_at,
        "window_end": job.terminal_at or timezone.now(),
        "call_mark_key": CALL_MARK_KEY,
    }


_HAS_CALL_MARK = f"notEmpty({cols.ATTRS_STRING}[%(call_mark_key)s])"

# A trace belongs to the call named on its earliest span that names a non-empty one.
_CALL_OF_TRACE = (
    f"argMinIf({cols.ATTRS_STRING}[%(call_mark_key)s], start_time, "
    f"{_HAS_CALL_MARK}) AS call_execution_id"
)


def _span_call_columns() -> str:
    """A span's call, over its copies: whether a copy names a non-empty one, the greater
    id when two copies name two, and when its marked copies start. An unmarked copy or an
    empty mark is not the mark's."""
    return (
        f"max({_HAS_CALL_MARK}) AS names_call, "
        f"max({cols.ATTRS_STRING}[%(call_mark_key)s]) AS span_call, "
        f"minIf(start_time, {_HAS_CALL_MARK}) AS marked_start"
    )


def _trace_call_sql(start: str) -> str:
    """A trace's call: the call of its earliest marked span, the lesser id on a tie."""
    return f"argMinIf(span_call, ({start}, span_call), names_call)"


def run_traces_sql() -> str:
    is_root = "parent_span_id = ''"
    call_trace_ids = (
        "SELECT DISTINCT trace_id FROM spans "
        f"{_job_scope_sql()}"
        f"AND {cols.ATTRS_STRING}[%(call_mark_key)s] = %(call_execution_id)s "
        "AND start_time > %(attempt_since)s"
    )
    return (
        "SELECT trace_id, "
        f"countIf({is_root}) > 0 AS has_root, "
        f"argMinIf(name, start_time, {is_root}) AS root_name, "
        f"minIf(start_time, {is_root}) AS root_start_time, "
        f"argMinIf(status, start_time, {is_root}) AS root_status, "
        f"argMinIf(latency_ms, start_time, {is_root}) AS root_latency_ms, "
        f"{_CALL_OF_TRACE} "
        "FROM spans FINAL "
        f"{_job_scope_sql()}"
        f"AND trace_id IN ({call_trace_ids}) "
        "GROUP BY trace_id "
        "HAVING call_execution_id = %(call_execution_id)s "
        # Only the traces begun after the call's last reset: an earlier attempt's spans
        # carry the same marks.
        "AND min(start_time) > %(attempt_since)s "
        "ORDER BY has_root ASC, root_start_time DESC, trace_id "
        "LIMIT %(limit)s"
    )


def run_traces_params(
    source: RunTracesSource, call_execution_id: str, since: datetime | None = None
) -> dict[str, Any]:
    return {
        **_job_scope_params(source),
        "call_execution_id": call_execution_id,
        "attempt_since": since or _NEVER_RESET,
        "limit": MAX_TRACES,
    }


def run_trace_roots_sql() -> str:
    """Resolve root spans for trace ids already proven owned by Pass 1.

    Deliberately unscoped by ``fi.simulation.job_id`` so unmarked roots still
    resolve, and bounded to the job's window plus ``ROOT_LOOKUP_WINDOW_MARGIN``
    for partition pruning and reused-trace-id isolation. Collapses
    ReplacingMergeTree versions by the table's exact ``ORDER BY`` key via
    single-tuple ``argMax((start_time, name, status, latency_ms,
    parent_span_id, is_deleted), _version)``, filters live roots
    (``is_deleted = 0`` and ``parent_span_id = ''``), and picks the earliest
    root deterministically by ``(start_time, id, observation_type,
    service_name)``. ClickHouse failures are handled by ``read_run_traces``
    degrading to Pass-1 rows.
    """
    return (
        "SELECT trace_id, "
        "root.1 AS root_name, "
        "root.2 AS root_start_time, "
        "root.3 AS root_status, "
        "root.4 AS root_latency_ms "
        "FROM ("
        "SELECT trace_id, "
        "argMin(tuple(latest.2, latest.1, latest.3, latest.4), "
        "tuple(latest.1, id, observation_type, service_name)) AS root "
        "FROM ("
        "SELECT trace_id, id, observation_type, service_name, "
        "argMax(tuple(start_time, name, status, latency_ms, parent_span_id, is_deleted), _version) AS latest "
        "FROM spans "
        "PREWHERE project_id = %(project_id)s "
        "AND start_time >= %(root_window_start)s "
        "AND start_time <= %(root_window_end)s "
        "AND trace_id IN %(trace_ids)s "
        "GROUP BY project_id, observation_type, service_name, toStartOfHour(start_time), trace_id, id"
        ") "
        "WHERE latest.6 = 0 AND latest.5 = '' "
        "GROUP BY trace_id"
        ")"
    )


def run_trace_roots_params(
    source: RunTracesSource, trace_ids: Iterable[str]
) -> dict[str, Any]:
    """Build Pass-2 parameters: deduplicated trace ids and padded job-window bounds.

    Deliberately omits ``job_id`` and ``call_execution_id``; pads the job's
    window by ``ROOT_LOOKUP_WINDOW_MARGIN`` on both sides. Raises
    ``ValueError`` when ``trace_ids`` has no non-empty values.
    """
    unique_ids = tuple(dict.fromkeys(str(tid) for tid in trace_ids if tid))
    if not unique_ids:
        raise ValueError("trace_ids must be non-empty")
    job = source.job
    window_end = job.terminal_at or timezone.now()
    return {
        "project_id": source.project_id,
        "root_window_start": job.created_at - ROOT_LOOKUP_WINDOW_MARGIN,
        "root_window_end": window_end + ROOT_LOOKUP_WINDOW_MARGIN,
        "trace_ids": unique_ids,
    }


def _start_us(dt: datetime | None) -> int:
    if dt is None:
        return 0
    value = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    delta = value - _UTC_EPOCH
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


def _trace_sort_key(trace: RunTrace) -> tuple[bool, int, str]:
    """Order traces by ``(has_root, -start_us_utc, trace_id)`` to match Pass 1.

    Rootless rows (``start_time is None``) sort first with ``0`` microseconds,
    followed by rooted rows newest-first using exact integer UTC microseconds.
    """
    has_root = trace.start_time is not None
    return (has_root, -_start_us(trace.start_time), trace.trace_id)


def _price_sql(value: str) -> str:
    """Whether a value is a price: a finite number, zero or more."""
    return f"(isFinite({value}) AND {value} >= 0)"


def _cost_kind_sql() -> str:
    return f"{cols.ATTRS_STRING}['{COST_KIND_KEY}']"


def _cost_text_float_sql(expr: str) -> str:
    """Parse a cost text value in ClickHouse SQL as Go's ``strconv.ParseFloat(strings.TrimSpace(s), 64)``."""
    trimmed = f"replaceRegexpAll({expr}, '{_COST_TEXT_SPACE_REGEX}', '')"
    # Strip valid Go underscore digit separators only after validating Go's decimal or
    # hex-float grammar (ClickHouse toFloat64OrNull supports both decimal and 0x...p... hex
    # floats once underscores are removed, and rejects non-matching strings as NULL).
    valid_go_float = (
        f"(match({trimmed}, '{_GO_DECIMAL_FLOAT_SQL_REGEX}') "
        f"OR match({trimmed}, '{_GO_HEX_FLOAT_SQL_REGEX}') "
        f"OR match({trimmed}, '{_GO_SPECIAL_FLOAT_SQL_REGEX}'))"
    )
    normalized = f"replaceAll({trimmed}, '_', '')"
    return f"if({valid_go_float}, toFloat64OrNull({normalized}), CAST(NULL, 'Nullable(Float64)'))"


def _cost_values_sql() -> str:
    """The numbers a span row's cost keys hold, as the collector reads them (adapter.go
    firstNumber: a number, or text with Unicode whitespace trimmed and Go float syntax)."""
    attrs, numbers = cols.ATTRS_STRING, cols.ATTRS_NUMBER
    text = _cost_text_float_sql("value")
    return (
        f"arrayConcat(mapValues(mapFilter((key, value) -> has(%(reported_cost_keys)s, key), {numbers})), "
        "arrayMap(value -> assumeNotNull(value), arrayFilter(value -> isNotNull(value), "
        f"arrayMap(value -> {text}, mapValues(mapFilter((key, value) -> has(%(reported_cost_keys)s, key), "
        f"{attrs}))))))"
    )


def _reported_cost_sql() -> str:
    """Whether a span row's cost is a price its sender reported, a zero too. The cost
    column holds what the collector made of the report (adapter.go userCost: the
    total, else input plus output), and it must be a price.

    The collector's marker decides when the copy has one (converter.go trackCost).
    A copy without one was reported when a cost key holds a number, and every such
    key is a price: a negative side summed into a zero is none."""
    values = _cost_values_sql()
    return (
        f"({_price_sql('cost')} AND multiIf("
        f"{_cost_kind_sql()} = 'provider_reported', true, "
        f"{_cost_kind_sql()} IN ('estimated', 'unknown'), false, "
        f"notEmpty({values}) AND arrayAll(value -> {_price_sql('value')}, {values})))"
    )


def run_usage_sql() -> str:
    """Each call's model calls: the models its LLM spans named, how many there were,
    what its LLM and embedding spans cost, and how many of those had no price. A span
    counts for the call it names, else for the call of its trace's earliest marked
    span. The list names a trace's call from its rows, not its spans, so the two can
    differ when a span's copies disagree on the call or on when the mark started.

    An agent with two exporters sends one span twice, and the table keeps the copies
    apart, by service name or by kind. They are counted and priced as the one span they
    are, each fact from whichever copy carries it, so no copy is chosen and none is
    lost. The model names are each LLM copy's own, as when every copy was read
    alone."""
    attrs = cols.ATTRS_STRING
    reported = _reported_cost_sql()
    # The collector's own estimate: a price, on a copy it marked estimated, or on an
    # unmarked copy whose cost keys hold no number. The collector prices from tokens
    # only then, so a rejected report's sum is no estimate.
    estimated = (
        f"({_price_sql('cost')} AND multiIf("
        f"{_cost_kind_sql()} = 'estimated', true, "
        f"{_cost_kind_sql()} IN ('provider_reported', 'unknown'), false, "
        f"empty({_cost_values_sql()})))"
    )
    # The request model a copy names, else the model column, for an instrumentor that
    # names its model in another convention.
    model = f"if({cols.LLM_REQUEST_MODEL} != '', {cols.LLM_REQUEST_MODEL}, model)"
    spans = (
        "SELECT trace_id, "
        f"{_span_call_columns()}, "
        "min(start_time) AS span_start, "
        "max(observation_type = 'llm') AS is_llm, "
        "max(observation_type IN ('llm', 'embedding')) AS is_billed, "
        f"max({attrs}['{UNMEASURED_KEY}'] = 'partial') AS is_partial, "
        f"groupUniqArrayIf({model}, observation_type = 'llm' AND {model} != '') "
        "AS llm_models, "
        f"groupUniqArrayIf({model}, observation_type IN ('llm', 'embedding') "
        f"AND {model} != '') AS billed_models, "
        # A price the sender reported, a zero too, before one the collector estimated.
        f"max({reported}) AS span_reported, "
        f"if(span_reported, maxIf(cost, {reported}), maxIf(cost, {estimated})) "
        "AS span_cost, "
        # A zero is a price when reported, or when the collector marked it its estimate
        # (a catalogued free model); an unmarked default zero is none.
        f"span_reported OR span_cost > 0 OR max({_cost_kind_sql()} = 'estimated' AND "
        f"{_price_sql('cost')}) AS span_priced "
        "FROM spans FINAL "
        f"{_job_scope_sql()}"
        "GROUP BY trace_id, id"
    )
    return (
        "SELECT call_execution_id, groupUniqArrayArray(models), sum(llm_spans), "
        "sum(billed_spans), sum(cost), sum(unpriced), "
        "groupUniqArrayArray(unpriced_models), sum(partial) "
        "FROM ("
        "SELECT if(names_call, span_call, "
        f"{_trace_call_sql('first_start')} "
        "OVER (PARTITION BY trace_id)) AS call_execution_id, "
        "min(any_start) OVER (PARTITION BY trace_id) AS trace_start, "
        "models, llm_spans, billed_spans, cost, unpriced, unpriced_models, partial "
        "FROM ("
        # Summed by trace and named call first: finding a trace's call sorts its rows,
        # and these are far fewer than its spans.
        "SELECT trace_id, names_call, span_call, min(marked_start) AS first_start, "
        "min(span_start) AS any_start, "
        "groupUniqArrayArray(llm_models) AS models, "
        "countIf(is_llm) AS llm_spans, "
        "countIf(is_billed) AS billed_spans, "
        "sumIf(span_cost, is_billed) AS cost, "
        "countIf(is_billed AND NOT span_priced) AS unpriced, "
        "groupUniqArrayArrayIf(billed_models, is_billed AND NOT span_priced) "
        "AS unpriced_models, "
        "countIf(is_partial) AS partial "
        f"FROM ({spans}) "
        "GROUP BY trace_id, names_call, span_call"
        ")) "
        "WHERE call_execution_id != '' "
        # A re-run keeps the call's id, so a trace begun before the call's last reset
        # belongs to an earlier attempt.
        "AND toUnixTimestamp64Milli(toDateTime64(trace_start, 3, 'UTC')) > "
        "transform(call_execution_id, %(reset_calls)s, %(reset_times)s, 0) "
        "GROUP BY call_execution_id"
    )


def _reset_params(resets: dict[str, datetime]) -> dict[str, Any]:
    """The resets as parallel arrays, in milliseconds. The first pair matches no call,
    so the arrays are never empty."""
    return {
        "reset_calls": ["", *resets],
        "reset_times": [0, *(int(_epoch_ms(at)) for at in resets.values())],
    }


def _epoch_ms(at: datetime) -> float:
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp() * 1000


def _run_usage_timeout_ms(
    execution: TestExecution, *, call_count: int | None = None
) -> int:
    """Scale the ClickHouse usage read budget with the run's call count.

    Small runs keep ``READ_TIMEOUT_MS``; larger runs scale linearly up to
    ``RUN_USAGE_MAX_TIMEOUT_MS`` so high-volume jobs do not fail with a 503
    before ClickHouse finishes aggregating their spans.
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
    embedding span, and that the sandbox did not flag partial, is missing. None when the run's agent is not traced, so none of its
    calls can be seen. A span with no price leaves its call's cost unknown: it may be an
    unpriced model, and an unpriced model is not free. A cost its sender reported is a
    price, a zero too, when it is a finite number and not negative. A call the sandbox could not wholly
    measure (a span stamped partial) reads unknown too: some of its model calls sent no
    span."""
    source = run_traces_source(execution)
    if source is None:
        return None
    timeout_ms = _run_usage_timeout_ms(execution)
    resets = call_resets(execution)
    calls = list(resets)
    rows: list[Any] = []
    # The reset pairs go into the query text, so a long run's are sent in chunks to
    # stay under the server's query size limit.
    for start in range(0, max(len(calls), 1), _RESET_PAIRS_PER_READ):
        chunk = {
            call: resets[call] for call in calls[start : start + _RESET_PAIRS_PER_READ]
        }
        read, _columns, _elapsed_ms = get_clickhouse_client().execute_read(
            run_usage_sql(),
            {
                **_job_scope_params(source),
                **_reset_params(chunk),
                "reported_cost_keys": list(REPORTED_COST_KEYS),
            },
            timeout_ms=timeout_ms,
        )
        # A reset call is bound only by the chunk that holds its reset; in another
        # chunk it reads unbounded. A call never reset reads the same in every chunk.
        rows.extend(
            row for row in read if str(row[0]) in chunk or str(row[0]) not in resets
        )
    return {
        str(call_id): CallUsage(
            models=sorted(models),
            llm_spans=int(llm_spans),
            cost_usd=None if unpriced or partial else float(cost),
            unpriced_models=sorted(unpriced_models),
            partial=bool(partial),
        )
        for (
            call_id,
            models,
            llm_spans,
            billed_spans,
            cost,
            unpriced,
            unpriced_models,
            partial,
        ) in rows
        # A call the sandbox flagged partial is kept with no billed span: its model call
        # went unmeasured, so it is not a call that exported nothing.
        if billed_spans or partial
    }


def read_run_traces(
    source: RunTracesSource,
    *,
    call_execution_id: str,
    since: datetime | None = None,
    resolve_missing_roots: bool = False,
) -> list[RunTrace]:
    """Read one call's traces from Pass 1; optionally recover unmarked or out-of-window roots.

    Pass 2 runs only when ``resolve_missing_roots=True`` and Pass 1 returns
    rootless rows. A ClickHouse failure in Pass 2 degrades back to the Pass-1
    rows with a warning log rather than failing the whole list.
    """
    client = get_clickhouse_client()
    rows, _columns, _elapsed_ms = client.execute_read(
        run_traces_sql(),
        run_traces_params(source, call_execution_id, since),
        timeout_ms=READ_TIMEOUT_MS,
    )
    missing_root_trace_ids = (
        tuple(
            dict.fromkeys(
                str(trace_id)
                for trace_id, has_root, *_ in rows
                if not has_root and trace_id
            )
        )
        if resolve_missing_roots
        else ()
    )
    recovered: dict[str, tuple[str, datetime, str, int]] = {}
    if missing_root_trace_ids:
        try:
            root_rows, _root_cols, _root_elapsed_ms = client.execute_read(
                run_trace_roots_sql(),
                run_trace_roots_params(source, missing_root_trace_ids),
                timeout_ms=READ_TIMEOUT_MS,
            )
        except (CHError, TimeoutError) as exc:
            logger.warning(
                "run_trace_roots_lookup_failed",
                project_id=source.project_id,
                job_id=str(source.job.id),
                trace_count=len(missing_root_trace_ids),
                error=type(exc).__name__,
            )
            root_rows = []
        recovered = {
            str(tid): (name, start_time, status, latency_ms)
            for tid, name, start_time, status, latency_ms in root_rows
        }
    traces: list[RunTrace] = []
    for trace_id, has_root, name, start_time, status, latency_ms, call_id in rows:
        tid = str(trace_id)
        if has_root:
            traces.append(
                RunTrace(
                    trace_id=tid,
                    name=name,
                    start_time=start_time,
                    status=status,
                    latency_ms=latency_ms,
                    call_execution_id=call_id or None,
                )
            )
        elif tid in recovered:
            r_name, r_start_time, r_status, r_latency_ms = recovered[tid]
            traces.append(
                RunTrace(
                    trace_id=tid,
                    name=r_name,
                    start_time=r_start_time,
                    status=r_status,
                    latency_ms=r_latency_ms,
                    call_execution_id=call_id or None,
                )
            )
        else:
            traces.append(
                RunTrace(
                    trace_id=tid,
                    name=None,
                    start_time=None,
                    status=None,
                    latency_ms=None,
                    call_execution_id=call_id or None,
                )
            )
    if recovered:
        traces.sort(key=_trace_sort_key)
    return traces
