"""SQL that says which projects hold a trace, to join to rows that only name the
trace.

A trace is held by a project with a live span of it, or a row of its own in
``curated_traces``. A deleted trace has neither. TrajectDB stores ids as text,
so ``trace_id`` and ``project_id`` are strings here.
"""

from __future__ import annotations

import re

_PARAMETER = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


def _parameter(name: str) -> str:
    if not _PARAMETER.match(name):
        raise ValueError(f"not a parameter name: {name!r}")
    return f"%({name})s"


def _held_traces_sql(project_ids_param: str) -> str:
    """``(trace_id, project_id)`` of every live trace of the projects, once.

    One pass over the narrow columns: a list of trace ids next to them would be
    compared with every span.
    """
    projects = _parameter(project_ids_param)
    return f"""
        SELECT trace_id, project_id
        FROM (
            SELECT trace_id, project_id, count() AS stored
            FROM spans
            WHERE project_id IN {projects} AND is_deleted = 0
            GROUP BY trace_id, project_id
            UNION ALL
            SELECT trace_id, project_id, count() AS stored
            FROM curated_traces
            WHERE project_id IN {projects} AND is_deleted = 0
            GROUP BY trace_id, project_id
        ) AS trace_sources
        GROUP BY trace_id, project_id
    """


def latest_live_project_traces_sql(*, project_ids_param: str = "project_ids") -> str:
    """``(trace_id, project_id)`` of the traces that exactly one of the projects
    holds. A trace id that two of them hold is left out: nothing says whose the
    joined row is."""
    return f"""
        SELECT trace_id, min(project_id) AS project_id
        FROM ({_held_traces_sql(project_ids_param)}) AS held_traces
        GROUP BY trace_id
        HAVING count() = 1
    """


def _candidates_sql(candidate_trace_ids_sql: str) -> str:
    if not candidate_trace_ids_sql.strip():
        raise ValueError("a query for the trace ids is required")
    return f"""
        SELECT DISTINCT trace_id AS candidate_id
        FROM ({candidate_trace_ids_sql}) AS candidate_source
    """


def latest_live_trace_projects_sql(
    *, candidate_trace_ids_sql: str, project_ids_param: str = "project_ids"
) -> str:
    """``latest_live_project_traces_sql`` for the ``trace_id`` rows of
    ``candidate_trace_ids_sql`` only."""
    return f"""
        SELECT held.trace_id AS trace_id, held.project_id AS project_id
        FROM ({latest_live_project_traces_sql(project_ids_param=project_ids_param)})
            AS held
        INNER JOIN ({_candidates_sql(candidate_trace_ids_sql)}) AS candidates
            ON held.trace_id = candidates.candidate_id
    """


def live_trace_project_sets_sql(
    *,
    candidate_trace_ids_sql: str,
    project_ids_param: str = "project_ids",
    configured_project_ids_param: str | None = None,
) -> str:
    """``(trace_id, live_project_ids)`` for the ``trace_id`` rows of
    ``candidate_trace_ids_sql``: every one of the projects that holds the trace,
    as an array.

    ``configured_project_ids_param`` names a part of those projects and adds
    ``configured_live``: 1 when exactly one of that part holds the trace.
    """
    configured = ""
    if configured_project_ids_param is not None:
        projects = _parameter(configured_project_ids_param)
        configured = (
            f",\n            if(countIf(held.project_id IN {projects}) = 1, 1, 0) "
            "AS configured_live"
        )
    return f"""
        SELECT
            held.trace_id AS trace_id,
            groupUniqArray(held.project_id) AS live_project_ids{configured}
        FROM ({_held_traces_sql(project_ids_param)}) AS held
        INNER JOIN ({_candidates_sql(candidate_trace_ids_sql)}) AS candidates
            ON held.trace_id = candidates.candidate_id
        GROUP BY held.trace_id
    """


__all__ = [
    "latest_live_project_traces_sql",
    "latest_live_trace_projects_sql",
    "live_trace_project_sets_sql",
]
