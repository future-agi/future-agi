"""Read-only: the prompt versions and models each of a report's sampled units
ran, so a report that compares two groups by a split (a prompt version
against the other versions of its template, a model against the others) can
put each unit in its group.

A unit ran what its LLM spans ran, never its root span's, as the change
explanations read it (``why_behaviour``): a version counts only where a span
is linked to it (``prompt_version``), and a model reads "provider/model", as
the model lane names it. The read is bounded by project, the report's window
and the units given (at most a report's sample).
"""

from __future__ import annotations

from tracer.services.trajectdb.query_builders.why_events import (
    IS_LLM,
    MODEL_NAME_SQL,
    SHARED_MODELS,
    SPAN_SCOPE,
    STATEMENT_BOUNDS,
    Statement,
    bounded_params,
    shared_models_params,
)

# The column a unit of each kind is: a trace, or the session its spans are in.
UNIT_COLUMNS = {"traces": "trace_id", "sessions": "trace_session_id"}


def ran_query(project_id, unit, unit_ids, start, end, *, shared=False) -> Statement:
    """Per unit of ``unit_ids`` with an LLM span in the window: its id
    (``unit_id``), the prompt versions (``prompts``) and the models
    (``models``) its LLM spans ran. A unit with no span there has no row.
    ``unit`` is "traces" or "sessions". ``shared`` adds the project's models
    that two providers serve to every row (``shared_models``)."""
    column = UNIT_COLUMNS[unit]
    params = bounded_params(project_id, start, end)
    params["ids"] = [str(unit_id) for unit_id in unit_ids]
    more = ""
    if shared:
        more = f"{SHARED_MODELS} AS shared_models,"
        params.update(shared_models_params(start, end))
    sql = f"""
    SELECT unit_id, {more} prompts, models
    FROM (
        SELECT {column} AS unit_id,
            groupUniqArrayIf(prompt_version, ifNull(prompt_version, '') != '')
                AS prompts,
            groupUniqArrayIf({MODEL_NAME_SQL}, ifNull(model, '') != '') AS models
        FROM spans
        WHERE {SPAN_SCOPE} AND {IS_LLM}
          AND {column} IN {{ids:Array(String)}}
        GROUP BY unit_id
    ) AS ran
    ORDER BY unit_id{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


__all__ = ["UNIT_COLUMNS", "ran_query"]
