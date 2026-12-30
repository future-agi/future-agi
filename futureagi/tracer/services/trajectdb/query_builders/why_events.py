"""Read-only hourly ramps and reads for the prompt, model, agent (release),
eval and tool lanes of a change explanation, and the sample of eval rows a
re-score reads. Also what every Why statement shares: its bounds, the eval
relation and how a result is checked and dated.

Every ``*_query`` returns ``(sql, params)``. Pass its rows through
``timed_rows`` (or the ``*_rows`` function beside the query): it refuses a
result that reached its cap and turns the time columns into UTC datetimes.

What TrajectDB 1.14.2 does that the statements here are written around:

* A span is one row per project, trace and span id. The newest ``_version``
  has already won and a deleted span is gone, so nothing collapses versions.
* ``SETTINGS`` are accepted and ignored. A cap is a ``LIMIT`` of one row more
  than may be returned, and ``timed_rows`` refuses that row.
* Times come back as integer nanoseconds. Buckets are plain UTC arithmetic on
  ``start_ns``; a calendar in another zone is the caller's, in Python.
* ``parent_span_id`` of a root is NULL, a missing attribute is NULL, and an
  unknown column is NULL too, never an error.
* ``has`` and ``hasAny`` ignore case. ``indexOf(values, x) > 0`` does not.
* ``(s.a, s.b) IN (SELECT ...)`` with alias-qualified columns matches nothing,
  without an error.
* ``trace_id IN (SELECT ...)`` over ``spans`` compares every row with every
  value: 10,000 traces of 80,000 spans pass 8 s. So does a tuple ``IN`` over a
  long list. Bind the values as one array of text, or join a subquery that
  reads only the columns it needs (0.1 s); joining ``spans`` itself keeps
  whole rows and runs out of memory.

Evals are written to Postgres and reach TrajectDB as ``EVAL_TABLE`` through
``trajectdb pg-mirror``. Nothing writes the built-in ``scores`` or
``tracer_eval_logger_v2``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
from tracer.services.trajectdb.consistency import mirror_target

Params = dict[str, Any]
Statement = tuple[str, Params]
Row = dict[str, Any]

HOUR_NS: Final = 3_600_000_000_000
DAY_NS: Final = 24 * HOUR_NS
HOUR = timedelta(hours=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The most rows one statement may return.
MAX_RESULT_ROWS = 50_000
NIL_UUID = "00000000-0000-0000-0000-000000000000"

EVAL_TABLE: Final = mirror_target("tracer_eval_logger")
# The columns the hash read needs beyond those a scored row always has: the
# definition hash, and the status that tells a scored row. The mirror adds a
# column when the first row that has it arrives.
EVAL_HASH_COLUMNS = ("config_hash", "status")
# Eval output types, as ``normalize_eval_output_type`` names them.
PASS_FAIL = "PASS_FAIL"
SCORE = "SCORE"
# Eval output type -> the eval rows a Why metric counts, over the columns of
# ``eval_rows_sql``: completed rows with a usable output. The series, its
# per-segment breakdown and the version sample all read these rows, so a
# point's units are the denominator of its value.
EVAL_COUNTED = {
    PASS_FAIL: "(output_bool IS NOT NULL AND row_completed)",
    SCORE: "(output_float IS NOT NULL AND isFinite(output_float) AND row_completed)",
}
# Eval output type -> the value of one counted row, in percent.
EVAL_ROW_VALUES = {
    PASS_FAIL: "if(output_bool, 100.0, 0.0)",
    SCORE: "output_float * 100",
}

STATEMENT_BOUNDS = "\n    LIMIT {result_rows:UInt64}"


# A live span of the project that starts in ``[start_ns, end_ns)``. A span sent
# without ``is_deleted`` has 0. ``ifNull`` around it would take the read off
# the columnar path: 2 s instead of 0.02 s to group 60,000 spans.
def span_scope_sql(start: str = "start_ns", end: str = "end_ns") -> str:
    return (
        f"project_id = {{project_id:String}} AND start_ns >= {{{start}:Int64}} "
        f"AND start_ns < {{{end}:Int64}} AND is_deleted = 0"
    )


SPAN_SCOPE = span_scope_sql()
# The server sets the built-in ``kind`` from ``observation_type`` when a span is
# stored. ``observation_type`` itself is an added column, and those are read
# row by row: 3.2 s instead of 0.01 s to count the LLM spans among 90,000.
IS_LLM = "kind = 'LLM'"
IS_TOOL = "kind = 'TOOL'"
_LLM_SPANS = f"{SPAN_SCOPE} AND {IS_LLM}"
# A model as the model lane names it: "provider/model", or the model alone.
MODEL_NAME_SQL = (
    "if(ifNull(provider, '') != '', concat(provider, '/', model), ifNull(model, ''))"
)


def ran_sql(scope: str = SPAN_SCOPE) -> str:
    """Per trace with an LLM span in ``scope`` (``ran_trace``), the prompt
    versions (``prompts``) and the models (``models``) its LLM spans ran.

    The spans are first grouped by those columns alone. The server does that on
    its columnar path; building the arrays from the spans themselves reads
    every span whole, 3 s instead of 0.1 s for 80,000."""
    return f"""(
        SELECT trace_id AS ran_trace,
            groupUniqArrayIf(prompt_version, ifNull(prompt_version, '') != '')
                AS prompts,
            groupUniqArrayIf({MODEL_NAME_SQL}, ifNull(model, '') != '') AS models
        FROM (
            SELECT trace_id, prompt_version, provider, model
            FROM spans
            WHERE {scope} AND {IS_LLM}
            GROUP BY trace_id, prompt_version, provider, model
        ) AS llm_spans
        GROUP BY ran_trace
    )"""  # noqa: S608 - fragments built in code; values are bound


class ResultTooLarge(ReadDeadlineExceeded):
    """A statement returned more rows than its cap, so its rows are a prefix.

    A read budget error (``errors.is_read_budget_error``): the caller answers
    it as it answers a read that ran out of time, never with the prefix.
    """


# -- times ------------------------------------------------------------------


def utc(value: datetime) -> datetime:
    """``value`` as an aware UTC datetime; a naive one is taken as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def to_ns(value: datetime) -> int:
    """Epoch nanoseconds, by integer arithmetic: a float would move a bound by
    up to 128 ns and lose or gain the span that starts on it."""
    delta = utc(value) - _EPOCH
    seconds = delta.days * 86_400 + delta.seconds
    return (seconds * 1_000_000 + delta.microseconds) * 1000


def from_ns(value: Any) -> datetime | None:
    """An aware UTC datetime from epoch nanoseconds, ``None`` for none."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return utc(value)
    return _EPOCH + timedelta(microseconds=int(value) // 1000)


def ceil_ns(value: int, step: int) -> int:
    return -(-value // step) * step


def bucket_sql(step: int, column: str = "start_ns") -> str:
    """The start of ``column``'s UTC bucket of ``step`` nanoseconds, in epoch
    nanoseconds. Hours and days only: both are whole multiples of the epoch."""
    return f"intDiv({column}, {step}) * {step}"


# -- statements and results ---------------------------------------------------


def text_attribute_sql(param: str) -> str:
    """The span attribute named by the bound ``param`` as text, ``''`` for a
    missing one."""
    return f"ifNull(toString(attributes[{{{param}:String}}]), '')"


def bounded_params(project_id: Any, start: datetime, end: datetime) -> Params:
    return {
        "project_id": str(project_id),
        "start_ns": to_ns(start),
        "end_ns": to_ns(end),
        "result_rows": MAX_RESULT_ROWS + 1,
    }


def whole_hours(params: Params) -> Params:
    """``params`` over the whole UTC hours that start in the window, as the
    hourly ramps count them."""
    return {
        **params,
        "start_ns": ceil_ns(params["start_ns"], HOUR_NS),
        "end_ns": ceil_ns(params["end_ns"], HOUR_NS),
    }


def touched_hours(params: Params) -> Params:
    """``params`` over every whole UTC hour the window touches."""
    return {
        **params,
        "start_ns": params["start_ns"] // HOUR_NS * HOUR_NS,
        "end_ns": ceil_ns(params["end_ns"], HOUR_NS),
    }


def complete(
    rows: Iterable[Mapping[str, Any]], cap: int = MAX_RESULT_ROWS
) -> list[Row]:
    """``rows`` as dicts, or ``ResultTooLarge`` when they are only a prefix."""
    found = [dict(row) for row in rows]
    if len(found) > cap:
        raise ResultTooLarge(f"the read returned more than {cap} rows")
    return found


def timed_rows(
    rows: Iterable[Mapping[str, Any]],
    columns: Sequence[str] = ("hour",),
    *,
    cap: int = MAX_RESULT_ROWS,
) -> list[Row]:
    """The complete ``rows`` with each of ``columns`` as a UTC datetime."""
    found = complete(rows, cap)
    for row in found:
        for column in columns:
            if column in row:
                row[column] = from_ns(row[column])
    return found


# -- evals ----------------------------------------------------------------------


def _eval_time_sql(column: str) -> str:
    # The mirror stores a timestamptz as text, with its offset.
    return f"toUnixTimestamp64Nano(parseDateTime64BestEffortOrNull({column}, 6))"


# A completed, non-errored eval row. An empty status is a completed one.
EVAL_COMPLETED_PREDICATE = (
    "(NOT ifNull(error, false) AND ifNull(output_str, '') != 'ERROR' "
    "AND ifNull(status, '') NOT IN ('pending', 'running', 'skipped', 'errored'))"
)
EVAL_LIVE_PREDICATE = "(NOT ifNull(deleted, false))"


def eval_rows_sql(where: str) -> str:
    """The app's live eval rows that match ``where`` (over the stored columns),
    as one relation: ``log_id``, ``config_id``, the text ids ``eval_trace``,
    ``eval_span`` and ``eval_session`` (``''`` for none), ``target_type``,
    ``created_ns`` and ``updated_ns``, ``output_bool``, ``output_float``,
    ``output_str``, ``output_str_list``, ``definition_hash`` and ``row_completed``.

    The mirror keeps one row per Postgres row and applies its deletes. A row
    the app soft-deleted is an ordinary row with ``deleted`` set. The table has
    no project: the caller takes the eval configs from the project's own.
    """
    created = _eval_time_sql("created_at")
    updated = _eval_time_sql("updated_at")
    return f"""(
        SELECT id AS log_id, ifNull(custom_eval_config_id, '') AS config_id,
            ifNull(trace_id, '') AS eval_trace,
            ifNull(observation_span_id, '') AS eval_span,
            ifNull(trace_session_id, '') AS eval_session,
            ifNull(target_type, 'span') AS target_type,
            {created} AS created_ns, {updated} AS updated_ns,
            output_bool, output_float, output_str, output_str_list,
            ifNull(config_hash, '') AS definition_hash,
            {EVAL_COMPLETED_PREDICATE} AS row_completed
        FROM {EVAL_TABLE}
        WHERE {EVAL_LIVE_PREDICATE} AND {where}
    )"""  # noqa: S608 - fragments built in code; values are bound


def eval_window_sql(start: str = "start_ns", end: str = "end_ns") -> str:
    """The rows of the bound ``config_id`` made in ``[start, end)``."""
    created = _eval_time_sql("created_at")
    return (
        "custom_eval_config_id = {config_id:String} "
        f"AND {created} >= {{{start}:Int64}} AND {created} < {{{end}:Int64}}"
    )


# -- the prompt, model and agent lanes ----------------------------------------


def prompt_linked_query(project_id, start, end) -> Statement:
    """LLM spans per hour per prompt version, for spans linked at ingest."""
    sql = f"""
    SELECT {bucket_sql(HOUR_NS)} AS hour, prompt_version AS version_id,
        '' AS template_name, '' AS template_version, count() AS n
    FROM spans
    WHERE {_LLM_SPANS} AND ifNull(prompt_version, '') != ''
    GROUP BY hour, version_id
    ORDER BY hour, version_id{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)


def prompt_unlinked_query(project_id, start, end) -> Statement:
    """LLM spans per hour per template name and version, for spans left
    unlinked at ingest. Spans that sent no template still count toward the
    hour's total, under ''."""
    sql = f"""
    SELECT {bucket_sql(HOUR_NS)} AS hour, '' AS version_id,
        {text_attribute_sql("template_name_key")} AS template_name,
        {text_attribute_sql("template_version_key")} AS template_version,
        count() AS n
    FROM spans
    WHERE {_LLM_SPANS} AND ifNull(prompt_version, '') = ''
    GROUP BY hour, template_name, template_version
    ORDER BY hour, template_name, template_version{STATEMENT_BOUNDS}"""
    return sql, {
        **bounded_params(project_id, start, end),
        "template_name_key": "gen_ai.prompt.template.name",
        "template_version_key": "gen_ai.prompt.template.version",
    }


def model_ramp_query(project_id, start, end) -> Statement:
    """LLM spans per hour per model and provider, over whole hours."""
    sql = f"""
    SELECT {bucket_sql(HOUR_NS)} AS hour, ifNull(model, '') AS model_name,
        ifNull(provider, '') AS provider_name, count() AS n
    FROM spans
    WHERE {_LLM_SPANS}
    GROUP BY hour, model_name, provider_name
    ORDER BY hour, model_name, provider_name{STATEMENT_BOUNDS}"""
    return sql, whole_hours(bounded_params(project_id, start, end))


def model_ramp_rows(rows) -> list[Row]:
    """``model_ramp_query``'s rows: ``hour``, ``model``, ``provider``, ``n``."""
    return [
        {
            "hour": row["hour"],
            "model": row["model_name"],
            "provider": row["provider_name"],
            "n": row["n"],
        }
        for row in timed_rows(rows)
    ]


# The providers of a model are read from this long before the window, as the
# model lane reads its ramp (``lanes.LOOKBACK``), so both find the same ones.
SERVED_LOOKBACK = timedelta(days=7)
# The models that more than one provider serves. A span that names only such a
# model may be of either provider, so it is not counted as either's.
SHARED_MODELS = """(
        SELECT groupArray(shared_model) FROM (
            SELECT model AS shared_model FROM spans
            WHERE project_id = {project_id:String} AND kind = 'LLM'
              AND start_ns >= {served_from_ns:Int64}
              AND start_ns < {served_until_ns:Int64}
              AND is_deleted = 0
              AND ifNull(model, '') != '' AND ifNull(provider, '') != ''
            GROUP BY shared_model HAVING uniqExact(provider) > 1
            ORDER BY shared_model
        )
    )"""


def shared_models_params(start, end) -> Params:
    return {
        "served_from_ns": ceil_ns(to_ns(start - SERVED_LOOKBACK), HOUR_NS),
        "served_until_ns": ceil_ns(to_ns(end), HOUR_NS),
    }


def bare_models(names) -> list[str]:
    """The model alone of each of ``names`` ("provider/model"), as a span that
    names no provider spells it."""
    models = [str(name).split("/", 1)[-1] for name in names]
    return [model for model in dict.fromkeys(models) if model not in names]


def any_of_sql(values: str, param: str) -> str:
    """Whether the array ``values`` holds one of the bound ``param``, by exact
    case."""
    return f"arrayExists(ran -> indexOf({{{param}:Array(String)}}, ran) > 0, {values})"


def ran_models(key, names, start, end, *, shared: str = SHARED_MODELS) -> Statement:
    """The predicate of a trace whose ``models`` have one of ``names``, as the
    model lane gives them, and its params, named by ``key``. A span may name
    the model without its provider: that is the same model where one provider
    serves it (``SHARED_MODELS``). ``shared`` names a column that already holds
    those models."""
    names = [str(name) for name in names]
    sql = (
        f"arrayExists(ran -> indexOf({{{key}:Array(String)}}, ran) > 0 "
        f"OR (indexOf({{{key}_bare:Array(String)}}, ran) > 0 "
        f"AND indexOf({shared}, ran) = 0), models)"
    )
    params = {key: names, f"{key}_bare": bare_models(names)}
    return sql, {**params, **shared_models_params(start, end)}


# The voice call attributes that name its speech models.
STT_MODEL = "gen_ai.voice.stt.model"
STT_PROVIDER = "gen_ai.voice.stt.provider"
TTS_MODEL = "gen_ai.voice.tts.model"
TTS_PROVIDER = "gen_ai.voice.tts.provider"


def speech_ramp_query(project_id, start, end) -> Statement:
    """Voice spans per hour per speech-to-text and text-to-speech model, as
    the call's attributes name them, each with its provider, over whole hours.
    Only spans that carry either model attribute count."""
    sql = f"""
    SELECT {bucket_sql(HOUR_NS)} AS hour,
        {text_attribute_sql("stt_model")} AS stt,
        {text_attribute_sql("stt_provider")} AS stt_provider,
        {text_attribute_sql("tts_model")} AS tts,
        {text_attribute_sql("tts_provider")} AS tts_provider,
        count() AS n
    FROM spans
    WHERE {SPAN_SCOPE}
      AND (mapContains(attributes, {{stt_model:String}})
        OR mapContains(attributes, {{tts_model:String}}))
    GROUP BY hour, stt, stt_provider, tts, tts_provider
    ORDER BY hour, stt, stt_provider, tts, tts_provider{STATEMENT_BOUNDS}"""
    return sql, {
        **whole_hours(bounded_params(project_id, start, end)),
        "stt_model": STT_MODEL,
        "stt_provider": STT_PROVIDER,
        "tts_model": TTS_MODEL,
        "tts_provider": TTS_PROVIDER,
    }


def release_ramp_query(project_id, start, end) -> Statement:
    """LLM spans per hour per release, over the window. Spans with no release
    count toward the hour's total under ''."""
    sql = f"""
    SELECT {bucket_sql(HOUR_NS)} AS hour, ifNull(release, '') AS release_name,
        count() AS n
    FROM spans
    WHERE {_LLM_SPANS}
    GROUP BY hour, release_name
    ORDER BY hour, release_name{STATEMENT_BOUNDS}"""
    return sql, bounded_params(project_id, start, end)


def release_ramp_rows(rows) -> list[Row]:
    """``release_ramp_query``'s rows: ``hour``, ``release``, ``n``."""
    return [
        {"hour": row["hour"], "release": row["release_name"], "n": row["n"]}
        for row in timed_rows(rows)
    ]


# -- the eval lane and the re-score ---------------------------------------------


def eval_hash_column_query(table: str = EVAL_TABLE) -> Statement:
    """How many of ``EVAL_HASH_COLUMNS`` the eval table has. The hash read
    needs all of them: a missing one reads as NULL, not as an error."""
    sql = """
    SELECT count() AS n
    FROM system.columns
    WHERE table = {table:String} AND name IN {columns:Array(String)}"""
    return sql, {"table": table, "columns": list(EVAL_HASH_COLUMNS)}


def eval_hash_query(config_ids, start, end) -> Statement:
    """Scored eval rows per hour per eval config and ``definition_hash``, the
    hash of the eval definition each row was scored with, and when the first
    of them was scored; rows with no hash count toward the hour as ''. A row
    is made when its run is queued and gets its hash when it is scored, so
    ``hour`` is when a row was queued, and ``first_at`` the earliest last
    write of one of them (its scoring), never before that row was made."""
    if not config_ids:
        raise ValueError("an eval hash read needs at least one eval config")
    created = _eval_time_sql("created_at")
    source = eval_rows_sql(
        "custom_eval_config_id IN {config_ids:Array(String)} "
        f"AND {created} >= {{start_ns:Int64}} AND {created} < {{end_ns:Int64}}"
    )
    sql = f"""
    SELECT {bucket_sql(HOUR_NS, "created_ns")} AS hour, config_id,
        definition_hash, count() AS n,
        min(greatest(ifNull(updated_ns, created_ns), created_ns)) AS first_at
    FROM {source} AS scored
    WHERE row_completed
    GROUP BY hour, config_id, definition_hash
    ORDER BY hour, config_id, definition_hash{STATEMENT_BOUNDS}
    """  # noqa: S608 - fragments built in code; values are bound
    params = bounded_params("", start, end)
    params.pop("project_id")
    params["config_ids"] = sorted(str(config_id) for config_id in config_ids)
    return sql, params


def eval_hash_rows(rows) -> list[Row]:
    return timed_rows(rows, ("hour", "first_at"))


# The eval column naming each unit a re-score reads, over ``eval_rows_sql``.
RESCORE_ROW_COLUMNS = {
    "traces": "eval_trace",
    "spans": "eval_span",
    "sessions": "eval_session",
}


def _scored_params(config_id, start, end) -> Params:
    params = bounded_params(config_id, start, end)
    params["config_id"] = params.pop("project_id")
    return params


def rescore_targets_query(config_id, start, end, output) -> Statement:
    """The kinds of target the eval scored in the window, at most two."""
    sql = f"""
    SELECT DISTINCT target_type
    FROM {eval_rows_sql(eval_window_sql())} AS scored
    WHERE {EVAL_COUNTED[output]}
    LIMIT 2
    """  # noqa: S608 - fragments built in code; values are bound
    return sql, _scored_params(config_id, start, end)


def rescore_sample_query(
    config_id, unit, start, end, limit, output, *, after_row=None
) -> Statement:
    """Distinct targets with scores for this metric, in stable sample order:
    ``row_id``, by its hash and then the id. The hash is TrajectDB's own, so
    the order is stable here and not the order an earlier store gave."""
    params = _scored_params(config_id, start, end)
    cursor = ""
    if after_row is not None:
        cursor = (
            "AND (cityHash64(row_id), row_id) > "
            "(cityHash64({after_row:String}), {after_row:String})"
        )
        params["after_row"] = str(after_row)
    sql = f"""
    SELECT row_id FROM (
        SELECT DISTINCT {RESCORE_ROW_COLUMNS[unit]} AS row_id
        FROM {eval_rows_sql(eval_window_sql())} AS scored
        WHERE {EVAL_COUNTED[output]} AND target_type = {{target:String}}
    ) AS targets
    WHERE row_id NOT IN ('', '{NIL_UUID}') {cursor}
    ORDER BY cityHash64(row_id), row_id
    LIMIT {{limit:UInt64}}
    """  # noqa: S608 - fragments built in code; values are bound
    params.update(target=unit.removesuffix("s"), limit=int(limit))
    return sql, params


# -- the tool lane --------------------------------------------------------------


def tool_shift_query(project_id, start, end) -> Statement:
    """Tool spans per hour per span name: how many ran, how many failed, and
    the latency of the slowest 1 in 20. One row per tool per hour, so about 55
    tools that run every hour of 31 days and the lookback pass
    ``MAX_RESULT_ROWS``, and ``timed_rows`` refuses the read."""
    sql = f"""
    SELECT {bucket_sql(HOUR_NS)} AS hour, name AS tool, count() AS n,
        countIf(status = 'ERROR') AS errors,
        quantile(0.95)(duration_ms) AS p95_ms
    FROM spans
    WHERE {SPAN_SCOPE} AND {IS_TOOL} AND ifNull(name, '') != ''
    GROUP BY hour, tool
    ORDER BY hour, tool{STATEMENT_BOUNDS}"""
    return sql, whole_hours(bounded_params(project_id, start, end))


__all__ = [
    "DAY_NS",
    "EVAL_COMPLETED_PREDICATE",
    "EVAL_COUNTED",
    "EVAL_HASH_COLUMNS",
    "EVAL_LIVE_PREDICATE",
    "EVAL_ROW_VALUES",
    "EVAL_TABLE",
    "HOUR_NS",
    "IS_LLM",
    "IS_TOOL",
    "MAX_RESULT_ROWS",
    "MODEL_NAME_SQL",
    "NIL_UUID",
    "PASS_FAIL",
    "RESCORE_ROW_COLUMNS",
    "SCORE",
    "SHARED_MODELS",
    "SPAN_SCOPE",
    "STATEMENT_BOUNDS",
    "ResultTooLarge",
    "any_of_sql",
    "bare_models",
    "bounded_params",
    "bucket_sql",
    "ceil_ns",
    "complete",
    "eval_hash_column_query",
    "eval_hash_query",
    "eval_hash_rows",
    "eval_rows_sql",
    "eval_window_sql",
    "from_ns",
    "model_ramp_query",
    "model_ramp_rows",
    "prompt_linked_query",
    "prompt_unlinked_query",
    "ran_models",
    "ran_sql",
    "release_ramp_query",
    "release_ramp_rows",
    "rescore_sample_query",
    "rescore_targets_query",
    "shared_models_params",
    "span_scope_sql",
    "speech_ramp_query",
    "text_attribute_sql",
    "timed_rows",
    "to_ns",
    "tool_shift_query",
    "touched_hours",
    "utc",
    "whole_hours",
]
