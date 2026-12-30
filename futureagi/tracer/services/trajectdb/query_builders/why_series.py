"""Read-only metric series for change explanations, one point per hour or day.

System metrics aggregate the project's live spans. Eval metrics read the
mirrored eval rows, bounded by one eval config and the window; that table has
no project column, so the caller checks the config belongs to the project
first. Eval series count only completed rows with an output, so a score series
can differ from the dashboard graph, which averages every live score. Buckets
are UTC hours or days.

A system series can be narrowed to the spans with given attribute or service
values (``scope_predicate``). A span counts as it now stands: TrajectDB holds
one state of it.

Pass a series' rows through ``series_rows``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from tracer.services.trajectdb.query_builders.why_events import (
    DAY_NS,
    EVAL_COUNTED,
    EVAL_ROW_VALUES,
    HOUR_NS,
    PASS_FAIL,
    SCORE,
    SPAN_SCOPE,
    STATEMENT_BOUNDS,
    Params,
    Row,
    Statement,
    bounded_params,
    bucket_sql,
    eval_rows_sql,
    eval_window_sql,
    timed_rows,
)
from tracer.utils.attribute_suggestion_contract import validate_exact_attribute_key
from tracer.utils.skill_files_read import RESERVED_KEY_MESSAGE, reserved_value_key

BUCKETS = {"hour": HOUR_NS, "day": DAY_NS}
# metric id -> (aggregate over spans, unit)
SYSTEM_METRICS = {
    "error_rate": ("countIf(status = 'ERROR') * 100.0 / count()", "%"),
    "latency_p50": ("quantile(0.5)(duration_ms)", "ms"),
    "latency_p95": ("quantile(0.95)(duration_ms)", "ms"),
    "cost": ("sum(cost_usd)", "USD"),
    "span_count": ("count()", "spans"),
}
# Scope filter keys: the service name, or a span attribute as "attr:<key>".
SERVICE_NAME = "service_name"
ATTRIBUTE_PREFIX = "attr:"
SCOPE_OPS = ("eq",)
MAX_SCOPE_FILTERS = 3


def validate_attribute_key(key: Any) -> str:
    """``key`` as sent, or ``ValueError``. It is only ever bound as data. Skill
    file-read evidence keys are refused: a filter or a breakdown over one would
    give its values away one comparison at a time."""
    validated = validate_exact_attribute_key(key)
    if reserved_value_key(validated):
        raise ValueError(RESERVED_KEY_MESSAGE)
    return validated


def scope_attribute(key: Any) -> str | None:
    """The span attribute a scope filter key names, or None for the service
    name. Raises ``ValueError`` for any other key, and for an attribute key
    the exact-key check refuses."""
    if key == SERVICE_NAME:
        return None
    if not isinstance(key, str) or not key.startswith(ATTRIBUTE_PREFIX):
        raise ValueError("Use service_name or attr:<key>.")
    return validate_attribute_key(key[len(ATTRIBUTE_PREFIX) :])


def scope_predicate(filters: Iterable[Mapping[str, Any]]) -> Statement:
    """``(predicate, params)`` over span rows for ``[{key, op, value}]``, every
    filter an equality, all of them required. Text compares without its case,
    as the span filters compare it. A span without the attribute never
    matches, not even the empty value."""
    clauses: list[str] = []
    params: Params = {}
    for index, item in enumerate(filters):
        if item.get("op") not in SCOPE_OPS or not isinstance(item.get("value"), str):
            raise ValueError("A scope filter is an equality on text.")
        attribute = scope_attribute(item.get("key"))
        value = f"scope_value_{index}"
        params[value] = item["value"].lower()
        if attribute is None:
            clauses.append(f"lowerUTF8(ifNull(service_name, '')) = {{{value}:String}}")
            continue
        key = f"scope_key_{index}"
        params[key] = attribute
        clauses.append(
            f"(mapContains(attributes, {{{key}:String}}) AND "
            f"lowerUTF8(ifNull(toString(attributes[{{{key}:String}}]), '')) "
            f"= {{{value}:String}})"
        )
    return " AND ".join(clauses), params


def system_series_query(
    project_id, metric, start, end, bucket, filters=()
) -> Statement:
    """A system metric's points: ``t``, ``value`` and ``units``, the spans in
    the bucket; with ``filters``, only over the spans that match every one."""
    value, _ = SYSTEM_METRICS[metric]
    scope, scoped = scope_predicate(filters) if filters else ("", {})
    narrowed = f"\n      AND {scope}" if scope else ""
    sql = f"""
    SELECT {bucket_sql(BUCKETS[bucket])} AS t, {value} AS value, count() AS units
    FROM spans
    WHERE {SPAN_SCOPE}{narrowed}
    GROUP BY t
    ORDER BY t{STATEMENT_BOUNDS}"""  # noqa: S608 - fragments built in code; values are bound
    return sql, {**scoped, **bounded_params(project_id, start, end)}


def eval_series_query(config_id, start, end, bucket, output) -> Statement:
    """Pass rate of a pass/fail eval, or the mean score of a score eval, as a
    percentage; ``units`` counts the completed, scored rows the value is
    computed over (``EVAL_COUNTED``). A bucket whose rows are all unscored is
    a point with no value and no units."""
    counted = EVAL_COUNTED[output]
    sql = f"""
    SELECT {bucket_sql(BUCKETS[bucket], "created_ns")} AS t,
        avgIf({EVAL_ROW_VALUES[output]}, {counted}) AS value,
        countIf({counted}) AS units
    FROM {eval_rows_sql(eval_window_sql())} AS scored
    GROUP BY t
    ORDER BY t{STATEMENT_BOUNDS}"""  # noqa: S608 - fragments built in code; values are bound
    params = bounded_params(config_id, start, end)
    params["config_id"] = params.pop("project_id")
    return sql, params


def series_rows(rows) -> list[Row]:
    """The points with ``t`` as a UTC datetime."""
    return timed_rows(rows, ("t",))


__all__ = [
    "ATTRIBUTE_PREFIX",
    "BUCKETS",
    "EVAL_COUNTED",
    "EVAL_ROW_VALUES",
    "MAX_SCOPE_FILTERS",
    "PASS_FAIL",
    "SCOPE_OPS",
    "SCORE",
    "SERVICE_NAME",
    "SYSTEM_METRICS",
    "eval_series_query",
    "scope_attribute",
    "scope_predicate",
    "series_rows",
    "system_series_query",
    "validate_attribute_key",
]
