"""One Console agent's runs, read from its Observe project in TrajectDB (learning-service
PLAN stage 6).

One concern: the two statements, and turning their rows into ``AgentRun``. The project id is
the one the curves view took from ``Project.no_workspace_objects`` in the caller's workspace
and organization.
The arithmetic is ``aggregate.py``.

What the statements rely on is what P1-01 stamps on a Console run's export:
- ``omega.agent.id`` on every span;
- ``omega.agent.version`` and ``omega.task.approval_wait_ms``, integers;
- ``omega.task.id`` on every run's root span;
- ``gen_ai.cost.total`` on each model-call span, as a double (an OTLP double, never a string),
  which Future AGI also stores as the span's ``cost_usd``. TrajectDB keeps the type a value
  was sent with. A string stamp leaves the run unpriced: it counts in n but drops out of
  every cost figure;
- each model-call span resolves to ``observation_type = 'llm'``. That takes a span-kind
  attribute of ``LLM`` (the first present of ``fi.span.kind``, ``gen_ai.span.kind``,
  ``llm.request.type``, ``openinference.span.kind``), or, with none of those,
  ``gen_ai.operation.name`` of ``chat``, ``generate_content`` or ``text_completion``
  (fi-collector ``resolveObservationType``, which mirrors Django's ``get_observation_type``).
  A span of any other kind is not a model call here, and its cost is not counted.

The integers are numbers through the collector (an OTLP int) but strings through the Django
receiver (proto3 JSON writes an int64 as a string), so ``_integer`` reads both.

- **A run is a trace.** Its root is the trace's earliest span with no parent (ties on the
  span id), as P1-01 picks it. The run is in the window when that root began in it, so the
  read of the roots looks back ``ROOT_LOOKBACK`` to find a trace's true first root.
- **Cost reads every LLM span of those traces in this project.** The read runs up to
  ``CHILD_GRACE`` past the window's end, so a run that began near the end keeps its later
  calls. Another project's span in the same trace (tracing across tenants) is never read.
- **Each span counts once.** TrajectDB holds one row per span, its newest version, so a
  re-sent span never doubles in a sum; a deleted one is left out by ``is_deleted``.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from tracer.services.omega_agents.curves.aggregate import AgentRun
from tracer.services.trajectdb.query_builders.skill_runtime import INDEXED_IDS
from tracer.services.trajectdb.span_reader import LIVE_SQL, ROOT_SQL, from_ns, to_ns

ROOT_LOOKBACK = timedelta(days=1)
CHILD_GRACE = timedelta(days=30)
# More runs than this in one window is refused, with the reason, rather than cut short.
MAX_RUNS = 100_000
_ROOTS_PER_READ = 50_000

_KEYS = {
    "agent_key": "omega.agent.id",
    "task_key": "omega.task.id",
    "version_key": "omega.agent.version",
    "approval_key": "omega.task.approval_wait_ms",
}

ROOTS_SQL = f"""
SELECT
    trace_id,
    span_id,
    start_ns,
    duration_ms,
    status,
    attributes[{{task_key:String}}] AS task_id,
    attributes[{{version_key:String}}] AS version,
    attributes[{{approval_key:String}}] AS approval_wait_ms
FROM spans
WHERE project_id = {{project_id:String}}
    AND start_ns >= {{from_ns:Int64}}
    AND start_ns < {{end_ns:Int64}}
    AND attributes[{{agent_key:String}}] = {{agent_id:String}}
    AND {ROOT_SQL}
    AND {LIVE_SQL}
ORDER BY start_ns, span_id
LIMIT {{limit:UInt64}}
"""

LLM_COST_SQL = f"""
SELECT
    trace_id,
    count() AS llm_spans,
    countIf(
        isNull(attributes[{{cost_key:String}}])
        OR toTypeName(attributes[{{cost_key:String}}]) = 'String'
    ) AS unpriced_llm_spans,
    sum(round(cost_usd * 1000000)) AS cost_micros
FROM spans
WHERE project_id = {{project_id:String}}
    AND start_ns >= {{from_ns:Int64}}
    AND start_ns < {{end_ns:Int64}}
    AND attributes['observation_type'] = 'llm'
    AND {LIVE_SQL}
    {{traces}}
GROUP BY trace_id
"""


class TooManyRuns(Exception):
    """The window holds more than ``MAX_RUNS`` runs of the agent."""


def _integer(value) -> int:
    """An integer stamp sent as a number or as a string; 0 when absent or unreadable."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _first_roots(
    service, *, project_id: str, agent_id: str, start: datetime, end: datetime
) -> list[dict]:
    """The first root of each trace whose first root began in [start, end), oldest first."""
    params = {
        **_KEYS,
        "project_id": project_id,
        "agent_id": agent_id,
        "from_ns": to_ns(start - ROOT_LOOKBACK),
        "end_ns": to_ns(end),
        "limit": _ROOTS_PER_READ,
    }
    window_start = to_ns(start)
    first: dict[str, dict] = {}
    runs = 0
    while True:
        rows = service.execute(ROOTS_SQL, params).as_dicts()
        for row in rows:
            if row["trace_id"] not in first:
                first[row["trace_id"]] = row
                runs += int(row["start_ns"]) >= window_start
        if runs > MAX_RUNS:
            raise TooManyRuns()
        if len(rows) < params["limit"]:
            return [
                row for row in first.values() if int(row["start_ns"]) >= window_start
            ]
        # The next read starts at the last instant read, so roots that share it
        # are not lost; it grows when one instant fills a whole read.
        last = int(rows[-1]["start_ns"])
        if last == params["from_ns"]:
            params["limit"] *= 2
        params["from_ns"] = last


def _llm_costs(
    service, trace_ids: Collection[str], *, project_id: str, start: datetime, end: datetime
) -> dict[str, dict]:
    if not trace_ids:
        return {}
    params = {
        "project_id": project_id,
        "from_ns": to_ns(start - ROOT_LOOKBACK),
        "end_ns": to_ns(end + CHILD_GRACE),
        "cost_key": "gen_ai.cost.total",
    }
    traces = ""
    if len(trace_ids) <= INDEXED_IDS:
        traces = "AND trace_id IN {trace_ids:Array(String)}"
        params["trace_ids"] = list(trace_ids)
    rows = service.execute(LLM_COST_SQL.replace("{traces}", traces), params).as_dicts()
    return {row["trace_id"]: row for row in rows}


def _run(root: dict, llm: dict | None) -> AgentRun:
    version = _integer(root["version"])
    return AgentRun(
        trace_id=root["trace_id"],
        task_id=str(root["task_id"] or ""),
        # EE versions are positive integers; anything else is unversioned.
        version=version if version > 0 else None,
        started_at=from_ns(root["start_ns"]),
        latency_ms=int(root["duration_ms"] or 0),
        approval_wait_ms=max(0, _integer(root["approval_wait_ms"])),
        status=str(root["status"] or ""),
        llm_spans=int(llm["llm_spans"]) if llm else 0,
        unpriced_llm_spans=int(llm["unpriced_llm_spans"]) if llm else 0,
        cost_micros=int(llm["cost_micros"] or 0) if llm else 0,
    )


def read_agent_runs(
    *, project_id: str, agent_id: str, start: datetime, end: datetime, service=None
) -> list[AgentRun]:
    """The agent's runs whose root began in [start, end), oldest first.

    ``service`` is a ``TrajectDbQueryService`` unless a test passes its own. Raises
    ``TooManyRuns`` past ``MAX_RUNS``.
    """
    if service is None:
        from tracer.services.trajectdb.query_service import TrajectDbQueryService

        service = TrajectDbQueryService()
    roots = _first_roots(
        service, project_id=project_id, agent_id=agent_id, start=start, end=end
    )
    llm = _llm_costs(
        service,
        [root["trace_id"] for root in roots],
        project_id=project_id,
        start=start,
        end=end,
    )
    return [_run(root, llm.get(root["trace_id"])) for root in roots]
