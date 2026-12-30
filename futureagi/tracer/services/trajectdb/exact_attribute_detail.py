"""The exact distribution of one span attribute, for the background worker.

A request never waits for this. It shows the last published snapshot, and a
worker computes the next one here with its own time limit.

Scalars are grouped by ``attributes['key']`` and lists, objects and nulls by the
member of ``attributes_extra`` (see ``attribute_reads``). A span holds a key in
one of the two, so their counts add up to the spans that carry it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any

from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb.attribute_reads import (
    AttributeReadSelector,
    V2AttributeQueryExecutor,
    validate_value_attribute_key,
)
from tracer.services.trajectdb.span_reader import to_ns
from tracer.services.trajectdb.value_recording_gate import (
    decide_url_values,
    value_holds_a_url,
)
from tracer.utils.skill_files_read import stored_attribute_value

if TYPE_CHECKING:
    from tracer.services.simulation_recordings import EvidenceExecute

EXACT_ATTRIBUTE_DETAIL_HORIZON_DAYS = 365
EXACT_ATTRIBUTE_DETAIL_TOP_VALUES = 100
EXACT_ATTRIBUTE_DETAIL_QUERY_TIMEOUT_MS = 30_000

_TYPE_PRIORITY = {
    "string": 0,
    "number": 1,
    "boolean": 2,
    "array": 3,
    "map": 4,
    "json": 5,
}
_NUMBER = "toTypeName(v) NOT IN ('String', 'Bool')"
_TYPE_OF_VALUE = f"multiIf(toTypeName(v) = 'String', 'string', {_NUMBER}, 'number', 'boolean')"
_TYPE_OF_JSON = (
    "multiIf(startsWith(v, '['), 'array', startsWith(v, '{'), 'map', 'json')"
)
_MEMBER = "JSONExtractRaw(attributes['attributes_extra'], {{{name}:String}})"
_RANK = "indexOf(['string','number','boolean','array','map','json'], t)"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _utc_iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


class _Detail:
    """The statements about one key, all under one deadline."""

    def __init__(
        self,
        executor: V2AttributeQueryExecutor,
        project_id: str,
        key: str,
        start: datetime,
        end: datetime,
    ) -> None:
        self._executor = executor
        self._deadline = ReadDeadline.start(EXACT_ATTRIBUTE_DETAIL_QUERY_TIMEOUT_MS)
        self._scope = (
            "project_id = {project_id:String} AND is_deleted = 0 "
            "AND start_ns >= {from_ns:Int64} AND start_ns < {to_ns:Int64}"
        )
        self._params = {
            "project_id": project_id,
            "attribute_key": key,
            "from_ns": to_ns(start),
            "to_ns": to_ns(end),
            "top": EXACT_ATTRIBUTE_DETAIL_TOP_VALUES,
        }
        self.statements = 0

    def _run(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements += 1
        return self._executor.execute(
            sql, params, timeout_ms=self._deadline.remaining_ms(), settings={}
        ).data

    def read(
        self, column: Any, value_sql: str, type_sql: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, dict[str, Any]]:
        """``({t, spans, uniq} of each type, the most frequent values, the
        grouped values as a derived table, its parameters)``."""
        params = {**self._params, **column.params}
        where = " AND ".join([self._scope, *column.where])
        spans = self._run(f"SELECT count() AS n FROM spans WHERE {where}", params)  # noqa: S608
        if not int(spans[0]["n"]):
            return [], [], "", params
        grouped = (
            f"(SELECT {value_sql} AS v, count() AS n FROM spans "  # noqa: S608
            f"WHERE {where} GROUP BY v)"
        )
        # The member of a JSON text that lacks the key is ''. As a scalar, '' is a
        # value like any other.
        kept = "v != ''" if column.overflow else "isNotNull(v)"
        typed = f"(SELECT {type_sql} AS t, v, n FROM {grouped} WHERE {kept})"
        summaries = self._run(
            f"SELECT t, sum(n) AS spans, count() AS uniq FROM {typed} GROUP BY t",  # noqa: S608
            params,
        )
        top = self._run(
            f"SELECT t, v, n FROM {typed} "  # noqa: S608
            f"ORDER BY n DESC, {_RANK}, toString(v) LIMIT {{top:UInt32}}",
            params,
        )
        return summaries, top, grouped, params

    def numbers(self, grouped: str, params: dict[str, Any]) -> dict[str, Any]:
        row = self._run(
            "SELECT min(x) AS low, max(x) AS high, sum(x * n) / sum(n) AS mean, "  # noqa: S608
            "quantileExactWeighted(0.5)(x, n) AS p50, "
            "quantileExactWeighted(0.95)(x, n) AS p95 "
            f"FROM (SELECT toFloat64(v) AS x, n FROM {grouped} WHERE {_NUMBER})",
            params,
        )[0]
        return {
            "min": row["low"],
            "max": row["high"],
            "avg": row["mean"],
            "p50": row["p50"],
            "p95": row["p95"],
        }


def _without_withheld(
    entries: list[tuple[dict[str, Any], str | None]],
    *,
    project_id: str,
    attribute_key: str,
    window: tuple[datetime, datetime],
    organization: Any,
    trace_execute: EvidenceExecute | None,
) -> tuple[list[dict[str, Any]], bool]:
    """The entries that may be shown, and whether a check failed. ``raw`` is the
    JSON of a list or object, None for a scalar."""
    held = [value_holds_a_url(entry["value"]) for entry, _ in entries]
    if not any(held):
        return [entry for entry, _ in entries], False
    deadline = ReadDeadline.start(EXACT_ATTRIBUTE_DETAIL_QUERY_TIMEOUT_MS)
    memo: dict[Any, Any] = {}
    served: dict[bool, frozenset[str]] = {}
    errored = False
    for nested in (False, True):
        asked = {
            entry["value"] if raw is None else raw: entry["value"]
            for (entry, raw), url in zip(entries, held, strict=True)
            if url and (raw is not None) is nested
        }
        verdicts = decide_url_values(
            list(asked),
            project_ids=[project_id],
            value_sql=(
                _MEMBER.format(name="sv_key") if nested else "attributes[{sv_key:String}]"
            ),
            held_sql="attributes['attributes_extra'] != '{}'" if nested else "",
            attribute_key=attribute_key,
            window_start=window[0],
            window_end=window[1],
            organization=organization,
            deadline=deadline,
            trace_execute=trace_execute,
            memo=memo,
            value_to_attribute=asked,
        )
        served[nested] = verdicts.served
        errored = errored or verdicts.errored
    return [
        entry
        for (entry, raw), url in zip(entries, held, strict=True)
        if not url
        or (entry["value"] if raw is None else raw) in served[raw is not None]
    ], errored


def read_exact_attribute_detail(
    *,
    project_id: str,
    attribute_key: str,
    executor: V2AttributeQueryExecutor | None = None,
    window_end: datetime | None = None,
    horizon_days: int = EXACT_ATTRIBUTE_DETAIL_HORIZON_DAYS,
    organization: Any = None,
    trace_execute: EvidenceExecute | None = None,
) -> dict[str, Any]:
    """The types, the most frequent values and, for numbers, the statistics of a
    key over the horizon.

    A value with a URL is left out unless one of its traces keeps its recordings.
    Where that check fails the payload is ``degraded``, so the worker does not
    publish it and tries again. A read that fails or runs out of time raises.
    """
    started = monotonic()
    key = validate_value_attribute_key(attribute_key)
    end = _utc(window_end or datetime.now(UTC))
    start = end - timedelta(days=max(1, min(int(horizon_days), 365)))
    detail = _Detail(
        executor or V2AttributeQueryExecutor(), str(project_id), key, start, end
    )
    typed = AttributeReadSelector.typed_column(key)
    summaries: list[dict[str, Any]] = []
    top: list[dict[str, Any]] = []
    stats: dict[str, Any] | None = None
    if typed is not None:
        summaries, top, grouped, params = detail.read(typed, typed.sql, _TYPE_OF_VALUE)
        if any(row["t"] == "number" for row in summaries):
            stats = detail.numbers(grouped, params)
    nested, nested_top, *_ = detail.read(
        AttributeReadSelector.overflow_column(key),
        _MEMBER.format(name="attribute_key"),
        _TYPE_OF_JSON,
    )
    summaries += nested
    common = {
        "key": key,
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        "query_window_start": _utc_iso(start),
        "query_window_end": _utc_iso(end),
        "query_count": detail.statements,
        "query_elapsed_ms": round((monotonic() - started) * 1000, 3),
    }
    if not summaries:
        return {
            **common,
            "type": None,
            "count": 0,
            "unique_values": 0,
            "top_values": [],
        }
    types = sorted(
        (
            {"type": row["t"], "count": int(row["spans"]), "unique_values": int(row["uniq"])}
            for row in summaries
        ),
        key=lambda row: (-row["count"], _TYPE_PRIORITY[row["type"]]),
    )
    total = sum(row["count"] for row in types)
    ranked = sorted(
        [*((row, None) for row in top), *((row, row["v"]) for row in nested_top)],
        key=lambda item: (
            -int(item[0]["n"]),
            _TYPE_PRIORITY[item[0]["t"]],
            str(item[0]["v"]),
        ),
    )[:EXACT_ATTRIBUTE_DETAIL_TOP_VALUES]
    entries: list[tuple[dict[str, Any], str | None]] = []
    for row, raw in ranked:
        value = row["v"] if raw is None else json.loads(raw)
        if stored_attribute_value(value, key=key) != value:
            continue
        count = int(row["n"])
        entries.append(
            (
                {
                    "value": value,
                    "type": row["t"],
                    "count": count,
                    "percentage": count * 100.0 / total,
                },
                raw,
            )
        )
    shown, errored = _without_withheld(
        entries,
        project_id=str(project_id),
        attribute_key=key,
        window=(start, end),
        organization=organization,
        trace_execute=trace_execute,
    )
    payload: dict[str, Any] = {
        **common,
        "type": types[0]["type"],
        "types": types,
        "count": total,
        "unique_values": sum(row["unique_values"] for row in types),
        "top_values": shown,
    }
    if errored:
        payload["query_complete"] = False
        payload["query_status"] = "degraded"
        payload["query_error_code"] = "query_failed"
    if stats is not None:
        payload.update(stats)
        payload["stats"] = stats
    return payload


__all__ = [
    "EXACT_ATTRIBUTE_DETAIL_HORIZON_DAYS",
    "EXACT_ATTRIBUTE_DETAIL_QUERY_TIMEOUT_MS",
    "read_exact_attribute_detail",
]
