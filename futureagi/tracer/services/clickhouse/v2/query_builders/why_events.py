"""Read-only hourly ramps and reads for the prompt, model, agent (release),
eval and tool lanes of a change explanation, and the sample of eval rows a
re-score reads.

Every span read is bounded by project, time window and one observation type
(``'llm'``, or ``'tool'`` for the tool lane); the eval reads by the
project's own eval configs and the time window. The application read policy
clears client-side read caps, so each statement carries its own byte and
result caps.
"""

from datetime import UTC, timedelta

from tracer.services.clickhouse.eval_logger_table import (
    EVAL_COMPLETED_PREDICATE,
    eval_completed_predicate,
    eval_logger_source,
    eval_logger_version_column,
)
from tracer.services.clickhouse.v2.id_remap_sql import NIL_UUID

# Ceilings for one ramp read.
MAX_READ_BYTES = 1024**3
MAX_RESULT_ROWS = 50_000
# The eval logger columns the hash read needs beyond those every eval logger
# table has: the definition hash, and the status that tells a scored row.
EVAL_HASH_COLUMNS = ("config_hash", "status")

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


# The providers of a model are read from this long before the window, as the
# model lane reads its ramp (``lanes.LOOKBACK``), so both find the same ones.
SERVED_LOOKBACK = timedelta(days=7)
# The models that more than one provider serves. A span that names only such a
# model may be of either provider, so it is not counted as either's. Its inner
# read is answered by the ``proj_metrics_hourly`` projection on ``spans``, not
# by the span rows.
SHARED_MODELS = """(
        SELECT groupArray(shared_model) FROM (
            SELECT toString(model) AS shared_model FROM (
                SELECT model, provider FROM spans
                WHERE project_id = %(project_id)s AND observation_type = 'llm'
                  AND toStartOfHour(start_time) >= %(served_from)s
                  AND toStartOfHour(start_time) < %(served_until)s
                  AND model != '' AND provider != ''
                GROUP BY model, provider
            )
            GROUP BY model HAVING count() > 1
        )
    )"""


def shared_models_params(start, end) -> dict:
    return {
        "served_from": naive_utc(start - SERVED_LOOKBACK),
        "served_until": naive_utc(end),
    }


def bare_models(names) -> list[str]:
    """The model alone of each of ``names`` ("provider/model"), as a span that
    names no provider spells it."""
    models = [str(name).split("/", 1)[-1] for name in names]
    return [model for model in dict.fromkeys(models) if model not in names]


def ran_models(key, names, start, end) -> tuple[str, dict]:
    """The predicate of a trace whose ``models`` have one of ``names``, as the
    model lane gives them, and its params, named by ``key``. A span may name
    the model without its provider: that is the same model where one provider
    serves it (``SHARED_MODELS``)."""
    names = [str(name) for name in names]
    sql = (
        f"hasAny(models, arrayConcat(CAST(%({key})s, 'Array(String)'), "
        f"arrayFilter(bare -> NOT has({SHARED_MODELS}, bare), "
        f"CAST(%({key}_bare)s, 'Array(String)'))))"
    )
    params = {key: names, f"{key}_bare": bare_models(names)}
    return sql, {**params, **shared_models_params(start, end)}


# The voice call attributes that name its speech models.
STT_MODEL = "gen_ai.voice.stt.model"
STT_PROVIDER = "gen_ai.voice.stt.provider"
TTS_MODEL = "gen_ai.voice.tts.model"
TTS_PROVIDER = "gen_ai.voice.tts.provider"


def speech_ramp_query(project_id, start, end) -> tuple[str, dict]:
    """Voice spans per hour per speech-to-text and text-to-speech model, as
    the call's attributes name them (``gen_ai.voice.stt.model`` and
    ``gen_ai.voice.tts.model``, each with its provider), over whole hours.

    Only spans that carry either model attribute count. They are found in
    PREWHERE by the map's keys alone, so the map's values are read only for
    those spans; every attribute name is a parameter. A project with no voice
    spans returns no row.

    Each key test carries an ``indexHint`` in the form the
    ``idx_attrs_str_keys`` bloom filter on ``mapKeys(attrs_string)`` (schema
    002) answers, so granules with neither key are skipped, and the test
    itself reads only the key array of the granules left. ``has`` on
    ``attrs_string.keys`` alone does not use the index: over every span of a
    large project's window it passed ``MAX_READ_BYTES``.
    """
    sql = f"""
    SELECT toStartOfHour(start_time) AS hour,
        attrs_string[%(stt_model)s] AS stt,
        attrs_string[%(stt_provider)s] AS stt_provider,
        attrs_string[%(tts_model)s] AS tts,
        attrs_string[%(tts_provider)s] AS tts_provider,
        count() AS n
    FROM spans
    PREWHERE project_id = %(project_id)s
      AND toStartOfHour(start_time) >= %(start)s
      AND toStartOfHour(start_time) < %(end)s
      AND ((indexHint(has(mapKeys(attrs_string), %(stt_model)s))
          AND has(attrs_string.keys, %(stt_model)s))
        OR (indexHint(has(mapKeys(attrs_string), %(tts_model)s))
          AND has(attrs_string.keys, %(tts_model)s)))
    WHERE is_deleted = 0
    GROUP BY hour, stt, stt_provider, tts, tts_provider
    ORDER BY hour{STATEMENT_BOUNDS}"""
    params = bounded_params(project_id, start, end)
    params.update(
        stt_model=STT_MODEL,
        stt_provider=STT_PROVIDER,
        tts_model=TTS_MODEL,
        tts_provider=TTS_PROVIDER,
    )
    return sql, params


def release_ramp_query(project_id, start, end) -> tuple[str, dict]:
    """LLM spans per hour per release, over the window.

    ``release`` is the spans' own low-cardinality column (schema 028/039),
    written from ``langfuse.release``, ``release`` or ``service.version``, so
    the read never touches the attribute maps. Spans with no release count
    toward the hour's total under "".
    """
    sql = f"""
    SELECT toStartOfHour(start_time) AS hour, release, count() AS n
    FROM spans
    WHERE {_LLM_SPANS}
    GROUP BY hour, release
    ORDER BY hour{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)


def eval_hash_column_query(table) -> tuple[str, dict]:
    """How many of ``EVAL_HASH_COLUMNS`` the eval logger ``table`` has: one
    lookup in ``system.columns``. The hash read needs all of them."""
    sql = f"""
    SELECT count() AS n
    FROM system.columns
    WHERE database = currentDatabase() AND table = %(table)s
      AND name IN %(columns)s{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    params = {
        "table": table,
        "columns": EVAL_HASH_COLUMNS,
        "read_bytes": MAX_READ_BYTES,
        "result_rows": MAX_RESULT_ROWS,
    }
    return sql, params


def eval_hash_query(config_ids, start, end, table=None) -> tuple[str, dict]:
    """Scored eval rows per hour per eval config and ``config_hash``, the hash
    of the eval definition each row was scored with, and when the first of
    them was scored; rows with no hash count toward the hour as ``''``. A row
    is made when its run is queued and gets its hash when it is scored, so
    the hour is when a row was queued, and ``first_at`` the earliest last
    write of one of them (its scoring), never before that row was made.

    The eval logger table has no project column, so the read is bounded by
    the eval configs, which the caller takes from the project's own, and the
    window. ``FINAL`` keeps the newest version of each row, merging the parts
    in key order rather than sorting every row of the window by version: each
    table's sort key is the row's id, alone or after its trace, config or time
    made, which all its versions share. Only the config and the time made
    reach the merge, so the bloom index on the config, which ``FINAL`` leaves
    unused unless told to, cannot skip a row's newest version and leave an
    older one. The live and completed predicates see the winner through the
    ARRAY JOIN, so a row whose newest version is deleted in the app, pending,
    skipped or errored does not count. A row removed outright leaves a sync
    tombstone that names its id alone: with no config it is outside the
    bounds, and the version before it still counts. The table must have every
    column of ``EVAL_HASH_COLUMNS``.
    """
    if not config_ids:
        raise ValueError("an eval hash read needs at least one eval config")
    table, live = eval_logger_source(include_cdc_tombstone_guard=True, table=table)
    sql = f"""
    SELECT toStartOfHour(tupleElement(latest, 1), 'UTC') AS hour,
        toString(tupleElement(latest, 3)) AS config_id,
        ifNull(tupleElement(latest, 4), '') AS definition_hash, count() AS n,
        toTimeZone(
            min(greatest(tupleElement(latest, 2), tupleElement(latest, 1))), 'UTC'
        ) AS first_at
    FROM (
        SELECT tuple(created_at, updated_at, custom_eval_config_id, config_hash,
            ({live}), ({EVAL_COMPLETED_PREDICATE})) AS winner
        FROM {table} FINAL
        PREWHERE custom_eval_config_id IN %(config_ids)s
          AND created_at >= %(start)s AND created_at < %(end)s
    )
    ARRAY JOIN [winner] AS latest
    WHERE tupleElement(latest, 5) AND tupleElement(latest, 6)
    GROUP BY hour, config_id, definition_hash
    ORDER BY hour{STATEMENT_BOUNDS}, use_skip_indexes_if_final = 1
    """  # noqa: S608 - fragments built in code; values are bound
    params = bounded_params("", start, end)
    params.pop("project_id")
    params["config_ids"] = tuple(sorted(str(config_id) for config_id in config_ids))
    return sql, params


# The eval logger column naming each unit a re-score reads.
RESCORE_ROW_COLUMNS = {
    "traces": "trace_id",
    "spans": "observation_span_id",
    "sessions": "trace_session_id",
}


def _scored_rows(config_id, start, end, output, table=None, column=None):
    # Imported here: why_series imports this module.
    from tracer.services.clickhouse.v2.query_builders.why_series import (
        EVAL_COUNTED,
    )

    table, live = eval_logger_source(include_cdc_tombstone_guard=True, table=table)
    scored = EVAL_COUNTED[output]
    key = f", {column} AS row_key" if column else ""
    source = f"""(
        SELECT id, target_type{key}, ({live}) AS row_live,
            ({eval_completed_predicate(table)}) AS row_completed,
            ({scored}) AS row_scored
        FROM {table}
        PREWHERE custom_eval_config_id = toUUID(%(config_id)s)
          AND created_at >= %(start)s AND created_at < %(end)s
        ORDER BY {eval_logger_version_column(table)} DESC
        LIMIT 1 BY id
    )"""  # noqa: S608 - fragments built in code; values are bound
    params = bounded_params(config_id, start, end)
    params["config_id"] = params.pop("project_id")
    return source, params


def rescore_targets_query(config_id, start, end, output):
    source, params = _scored_rows(config_id, start, end, output)
    sql = f"""
    SELECT DISTINCT target_type FROM {source} WHERE row_live AND row_scored
    LIMIT 2{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, params


def rescore_sample_query(
    config_id, unit, start, end, limit, output, table=None, *, after_row=None
):
    """Distinct targets with scores for this metric, in stable sample order."""
    source, params = _scored_rows(
        config_id, start, end, output, table, RESCORE_ROW_COLUMNS[unit]
    )
    cursor = ""
    if after_row is not None:
        cursor = (
            "AND (cityHash64(row_id), row_id) > "
            "(cityHash64(%(after_row)s), %(after_row)s)"
        )
        params["after_row"] = after_row
    sql = f"""
    SELECT toString(row_key) AS row_id FROM {source}
    WHERE row_live AND row_scored AND target_type = %(target)s AND row_key IS NOT NULL
      AND toString(row_key) NOT IN ('', '{NIL_UUID}') {cursor}
    GROUP BY row_key
    ORDER BY cityHash64(row_id), row_id
    LIMIT %(limit)s{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    params.update(target=unit.removesuffix("s"), limit=int(limit))
    return sql, params


def tool_shift_query(project_id, start, end) -> tuple[str, dict]:
    """Tool spans per hour per span name: how many ran, how many failed, and
    the latency of the slowest 1 in 20.

    It reads a few columns of the project's tool spans in the window and never
    the attribute maps. FINAL keeps only each span's latest version, and only
    the immutable key bounds (project, type and whole hours) reach it. The
    deleted and unnamed checks see the winner through the ARRAY JOIN, so a
    deleted span's older live version is never counted. It returns one row per
    tool per hour, so over 31 days plus the lookback (912 hours) about 55
    tools that run every hour pass ``MAX_RESULT_ROWS`` and the read is
    refused; the same cap bounds the groups the aggregation may build.
    """
    sql = f"""
    SELECT toStartOfHour(tupleElement(latest, 1)) AS hour,
        tupleElement(latest, 2) AS tool, count() AS n,
        countIf(tupleElement(latest, 3) = 'ERROR') AS errors,
        quantile(0.95)(tupleElement(latest, 4)) AS p95_ms
    FROM (
        SELECT tuple(start_time, name, status, latency_ms, is_deleted) AS winner
        FROM spans FINAL
        PREWHERE project_id = %(project_id)s AND observation_type = 'tool'
          AND toStartOfHour(start_time) >= %(start)s
          AND toStartOfHour(start_time) < %(end)s
    )
    ARRAY JOIN [winner] AS latest
    WHERE tupleElement(latest, 5) = 0 AND tupleElement(latest, 2) != ''
    GROUP BY hour, tool
    ORDER BY hour{STATEMENT_BOUNDS},
        max_rows_to_group_by = %(group_rows)s, group_by_overflow_mode = 'throw'
    """  # noqa: S608 - fragments built in code; values are bound
    params = bounded_params(project_id, start, end)
    params["group_rows"] = MAX_RESULT_ROWS
    return sql, params
