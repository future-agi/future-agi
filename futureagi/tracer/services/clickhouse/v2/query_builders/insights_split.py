"""Read-only: the prompt versions and models each of a report's sampled units
ran, so a report that compares two groups by a split (a prompt version
against the other versions of its template, a model against the others) can
put each unit in its group.

A unit ran what its LLM spans ran, never its root span's, as the change
explanations read it (``why_behaviour``): a version counts only where a span
is linked to it (``prompt_version_id``), and a model reads "provider/model",
as the model lane names it. The read is bounded by project, the report's
window and the units given (at most a report's sample), takes each span's
newest stored copy and leaves out spans whose newest copy is deleted. The
statement carries its own byte and result caps.
"""

from tracer.services.clickhouse.v2.query_builders.why_events import (
    SHARED_MODELS,
    STATEMENT_BOUNDS,
    bounded_params,
    shared_models_params,
)

# The column a unit of each kind is: a trace, or the session its spans are in.
UNIT_COLUMNS = {"traces": "trace_id", "sessions": "trace_session_id"}


def ran_query(
    project_id, unit, unit_ids, start, end, *, shared=False
) -> tuple[str, dict]:
    """Per unit of ``unit_ids`` with an LLM span in the window: its id
    (``unit_id``), the prompt versions (``prompts``) and the models
    (``models``) its LLM spans ran. A unit with no span there has no row.
    ``unit`` is "traces" or "sessions". ``shared`` adds the project's models
    that two providers serve to every row (``shared_models``)."""
    column = UNIT_COLUMNS[unit]
    params = bounded_params(project_id, start, end)
    params["ids"] = tuple(str(unit_id) for unit_id in unit_ids)
    more = ""
    if shared:
        more = f"{SHARED_MODELS} AS shared_models,"
        params.update(shared_models_params(start, end))
    sql = f"""
    SELECT unit_id, {more}
        groupUniqArrayIf(toString(assumeNotNull(prompt_version_id)),
            prompt_version_id IS NOT NULL) AS prompts,
        groupUniqArrayIf(
            CAST(if(provider != '', concat(provider, '/', model), model)
                AS String),
            model != '') AS models
    FROM (
        SELECT toString({column}) AS unit_id, trace_id, id, prompt_version_id,
            provider, model, is_deleted
        FROM spans
        WHERE project_id = %(project_id)s
          AND start_time >= %(start)s AND start_time < %(end)s
          AND observation_type = 'llm'
          AND toString({column}) IN %(ids)s
        ORDER BY _version DESC
        LIMIT 1 BY trace_id, id
    )
    WHERE is_deleted = 0
    GROUP BY unit_id
    ORDER BY unit_id{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params
