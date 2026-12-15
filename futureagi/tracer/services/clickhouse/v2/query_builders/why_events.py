"""Read-only hourly ramps for the prompt and model lanes of a change explanation.

Every read is bounded by project, time window and ``observation_type = 'llm'``.
The application read policy clears client-side read caps, so each statement
carries its own byte and result caps.
"""

from datetime import UTC

# Ceilings for one ramp read.
MAX_READ_BYTES = 1024**3
MAX_RESULT_ROWS = 50_000

STATEMENT_BOUNDS = """
    SETTINGS max_bytes_to_read = %(read_bytes)s, read_overflow_mode = 'throw',
        max_result_rows = %(result_rows)s, result_overflow_mode = 'throw'"""

_LLM_SPANS = """project_id = %(project_id)s
      AND start_time >= %(start)s AND start_time < %(end)s
      AND observation_type = 'llm' AND is_deleted = 0"""


def naive_utc(value):
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def bounded_params(project_id, start, end) -> dict:
    return {
        "project_id": str(project_id),
        "start": naive_utc(start),
        "end": naive_utc(end),
        "read_bytes": MAX_READ_BYTES,
        "result_rows": MAX_RESULT_ROWS,
    }


def prompt_linked_query(project_id, start, end) -> tuple[str, dict]:
    """LLM spans per hour per prompt version, for spans linked at ingest.

    It never reads the attribute map, so it costs a few columns per span.
    """
    sql = f"""
    SELECT toStartOfHour(start_time) AS hour,
        toString(prompt_version_id) AS version_id,
        '' AS template_name, '' AS template_version, count() AS n
    FROM spans
    WHERE {_LLM_SPANS}
      AND prompt_version_id IS NOT NULL
    GROUP BY hour, version_id
    ORDER BY hour{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)


def prompt_unlinked_query(project_id, start, end) -> tuple[str, dict]:
    """LLM spans per hour per template name and version, for spans left
    unlinked at ingest.

    PREWHERE keeps the attribute map, kilobytes per row, to the granules that
    hold unlinked spans. Spans that sent no template still count toward the
    hour's total.
    """
    sql = f"""
    SELECT toStartOfHour(start_time) AS hour, '' AS version_id,
        attrs_string['gen_ai.prompt.template.name'] AS template_name,
        attrs_string['gen_ai.prompt.template.version'] AS template_version,
        count() AS n
    FROM spans
    PREWHERE {_LLM_SPANS}
      AND prompt_version_id IS NULL
    GROUP BY hour, template_name, template_version
    ORDER BY hour{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)


def model_ramp_query(project_id, start, end) -> tuple[str, dict]:
    """LLM spans per hour per model and provider, over whole hours.

    The inner read has the shape of the ``proj_metrics_hourly`` projection on
    ``spans``, so it reads aggregate states, not span rows. The projection has
    no ``is_deleted`` key, so soft-deleted spans count here. Like every
    hourly-state read it is approximate until parts merge
    (``hourly_aggregate_states``).
    """
    sql = f"""
    SELECT hour, model, provider, countMerge(spans_state) AS n
    FROM (
        SELECT project_id, toStartOfHour(start_time) AS hour, observation_type,
            status, model, provider, countState() AS spans_state
        FROM spans
        WHERE project_id = %(project_id)s AND observation_type = 'llm'
          AND toStartOfHour(start_time) >= %(start)s
          AND toStartOfHour(start_time) < %(end)s
        GROUP BY project_id, hour, observation_type, status, model, provider
    )
    GROUP BY hour, model, provider
    ORDER BY hour{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)
