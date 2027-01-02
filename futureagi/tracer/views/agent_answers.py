"""What the trace views answer when an agent asks, through MCP or in the app.

The web app draws tables: it needs column settings, every attribute of a row and
the same text in several places. An agent pays for each byte and asks one
question, so it gets short rows with the facts. A mistake in a filter is an error
that names what is valid: an agent reads an empty list as "nothing failed".

Every function here is used only when ``for_agent(request)`` is true. The answers
of the web app and the SDKs do not pass through this module.
"""

import difflib
import json
import math
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from uuid import UUID

from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
    partition_span_filter_plans,
    partition_trace_filter_plans,
)

TRACE, SPAN, SESSION = "trace", "span", "session"


class AgentFilterError(ValueError):
    """A filter that would silently match nothing; the text says what is valid."""


def for_agent(request: Any) -> bool:
    return getattr(request, "mcp_response", False) is True


# --------------------------------------------------------------------- filters

_SHARED_COLUMNS = (
    "start_time",
    "status",
    "latency_ms",
    "cost",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "model",
    "provider",
    "observation_type",
    "span_name",
    "trace_name",
    "input_output",
    "user_id",
    "session_id",
    "trace_id",
    "tags",
    "environment",
    "release",
    "has_eval",
    "has_annotation",
)
# The names an error message offers. The compiler accepts more aliases.
_COLUMNS = {
    TRACE: _SHARED_COLUMNS,
    SPAN: (
        *(name for name in _SHARED_COLUMNS if name != "trace_name"),
        "span_id",
        "service_name",
    ),
    SESSION: (
        "start_time",
        "duration",
        "total_cost",
        "total_tokens",
        "total_traces_count",
        "first_message",
        "last_message",
        "user_id",
        "session_id",
        "status",
        "model",
        "input_output",
    ),
}
# Names the compiler accepts and the list read then fails on, or cannot answer.
_USER_COLUMN = 'Use "user_id" with your own end-user ID.'
_FAILING_COLUMNS = {
    TRACE: {},
    SPAN: {"trace_name": 'A span has no trace name. Use "span_name" or "trace_id".'},
    SESSION: {
        "end_time": 'Use "start_time".',
        "user": _USER_COLUMN,
        "end_user_id": _USER_COLUMN,
        "user_id_hash": _USER_COLUMN,
        "user_id_type": _USER_COLUMN,
        "tags": "Only search_traces and list_spans can filter on it.",
    },
}
_STATUSES = ("OK", "ERROR", "UNSET")
_VALUE_OPS = frozenset({"equals", "not_equals", "in", "not_in"})
_MAX_NAMES = 20
# Attributes of the instrumentation, not facts that the app itself recorded.
# "messages.12.role": one entry of a list, which has as many names as entries.
_LIST_ITEM = re.compile(r"\.\d+(\.|$)")
_STANDARD_ATTRIBUTES = re.compile(
    r"(input|output|llm|gen_ai|fi|openinference|embedding|retrieval|reranker"
    r"|metadata|telemetry|service|raw)\b"
)


def _values(config: dict[str, Any]) -> list[Any]:
    value = config.get("filter_value")
    return list(value) if isinstance(value, list | tuple) else [value]


def _compile(item: dict[str, Any], grain: str, project_ids: Any) -> list[Any]:
    from tracer.services.clickhouse.v2.query_builders.filters import (
        ClickHouseFilterBuilderV2,
    )

    if grain == TRACE:
        return partition_trace_filter_plans(
            [item],
            filter_builder_cls=ClickHouseFilterBuilderV2,
            project_ids=project_ids,
        )[0]
    return partition_span_filter_plans([item], project_ids=project_ids)[0]


@lru_cache(maxsize=2048)
def _is_unknown_column(column: str, grain: str) -> bool:
    """Whether no built-in column has this name.

    The compiler reads such a name as a custom attribute, so a typo matches no
    row. The same compiler is asked here, so this never lags behind its columns.
    """
    from tracer.services.clickhouse.query_builders.session_list import (
        SessionListQueryBuilder,
    )
    from tracer.services.clickhouse.v2.query_builders.filters import (
        ClickHouseFilterBuilderV2,
    )

    if column in ClickHouseFilterBuilderV2.VOICE_SYSTEM_METRIC_STR_MAP:
        return False
    if grain == SESSION and (
        column in SessionListQueryBuilder.SESSION_FILTER_MAP
        or column in SessionListQueryBuilder.MESSAGE_FILTER_MAP
    ):
        return False

    def plans(family: str) -> list[Any]:
        config = {
            "col_type": family,
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "x",
        }
        return _compile({"column_id": column, "filter_config": config}, grain, None)

    try:
        built_in = plans("SYSTEM_METRIC")
        attribute = plans("SPAN_ATTRIBUTE")
    except UnsupportedFilterShapeError:
        return False  # A built-in column of another type.
    return [plan.aggregates for plan in built_in] == [
        plan.aggregates for plan in attribute
    ] and bool(built_in)


def _unknown_column_message(column: str, grain: str) -> str:
    names = _COLUMNS[grain]
    close = difflib.get_close_matches(column.lower(), names, n=1, cutoff=0.7)
    return (
        f"There is no built-in column {column!r}."
        + (f" Did you mean {close[0]!r}?" if close else "")
        + f" Built-in columns: {', '.join(names)}. For your own span attribute "
        'add "col_type": "SPAN_ATTRIBUTE" to filter_config; for an eval score use '
        '"EVAL_METRIC" and the eval config ID. list_trace_properties lists all names.'
    )


def _eval_message(item: dict[str, Any], project_ids: list[str]) -> str | None:
    """Why an eval filter cannot match, or ``None`` when it can."""
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.services.clickhouse.query_builders.filters import (
        resolve_eval_filter_metadata,
    )

    metadata = resolve_eval_filter_metadata(item["column_id"], project_ids)
    if not metadata.config_ids:
        known = CustomEvalConfig.objects.filter(
            project_id__in=project_ids, deleted=False
        ).values_list("name", "id")[:_MAX_NAMES]
        listed = ", ".join(f"{name} = {config_id}" for name, config_id in known)
        return f"No eval with the ID {item['column_id']!r} runs on this project. " + (
            f"Evals here: {listed}." if listed else "This project has no evals."
        )
    config = item["filter_config"]
    if config.get("filter_op") in {"is_null", "is_not_null"}:
        return None
    values = _values(config)
    if metadata.output_type == "PASS_FAIL":
        if not all(str(value).strip().lower() in _VERDICTS for value in values):
            return 'This eval is pass or fail: filter_value is "Passed" or "Failed".'
    elif metadata.output_type == "SCORE" and not all(map(_is_number, values)):
        return "This eval gives a score: filter_value is a number from 0 to 100."
    return None


# Filters on who annotated, not on the value of one label.
_NOT_A_LABEL = frozenset({"annotator", "has_annotation", "my_annotations"})


def _label_message(column: str, project_ids: list[str]) -> str | None:
    """Why an annotation filter cannot match, or ``None`` when it can."""
    from tracer.utils.helper import get_annotation_labels_for_project

    if column in _NOT_A_LABEL:
        return None
    labels = get_annotation_labels_for_project(None, project_ids=project_ids)
    known = {str(label_id): name for name, label_id in labels.values_list("name", "id")}
    if column in known:
        return None
    listed = ", ".join(
        f"{name} = {label_id}" for label_id, name in list(known.items())[:_MAX_NAMES]
    )
    return f"No annotation label with the ID {column!r} is used on this project. " + (
        f"Labels here: {listed}." if listed else "This project has no labels."
    )


def _is_unsearchable_text(column: str, config: dict[str, Any]) -> bool:
    """Whether ingestion keeps this attribute out of the searchable ones.

    It does so for the names that hold whole prompts and answers. A text filter
    on one of them matches no span, whatever the text is.
    """
    from tracer.services.clickhouse.v2.adapter import _is_overflow_key

    return config.get("filter_type") == "text" and _is_overflow_key(column)


_VERDICTS = frozenset({"passed", "pass", "true", "1", "failed", "fail", "false", "0"})


def _is_number(value: Any) -> bool:
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def checked_filters(
    filters: Iterable[dict[str, Any]], grain: str, project_ids: Iterable[Any]
) -> list[dict[str, Any]]:
    """The filters of an agent's list call, or an error that says what is valid.

    They already passed the serializer. This refuses the ones that are well
    formed and match nothing: a misspelled column, status or eval ID.
    """
    scope = [str(project_id) for project_id in project_ids if project_id]
    checked = []
    for index, original in enumerate(filters or []):
        config = dict(original.get("filter_config") or {})
        item = {**original, "filter_config": config}
        column = item["column_id"]
        family = str(config.get("col_type") or "").upper()
        if family in {"", "NORMAL"} and not BaseQueryBuilder.is_datetime_filter(item):
            family = config["col_type"] = "SYSTEM_METRIC"
        problem = None
        if family == "EVAL_METRIC":
            problem = _eval_message(item, scope)
        elif family == "ANNOTATION":
            problem = _label_message(column, scope)
        elif family == "SPAN_ATTRIBUTE" and _is_unsearchable_text(column, config):
            problem = (
                "This attribute holds a whole prompt or answer and cannot be "
                'filtered. Use the column "input_output" with "contains".'
            )
        elif family == "SYSTEM_METRIC" and column in _FAILING_COLUMNS[grain]:
            problem = _FAILING_COLUMNS[grain][column]
        elif family == "SYSTEM_METRIC" and not BaseQueryBuilder.is_datetime_filter(
            item
        ):
            if _is_unknown_column(column, grain):
                problem = _unknown_column_message(column, grain)
            elif column == "status" and config.get("filter_op") in _VALUE_OPS:
                wrong = [
                    value
                    for value in _values(config)
                    if str(value).upper() not in _STATUSES
                ]
                if wrong:
                    problem = (
                        f"{wrong[0]!r} is not a status. Use {', '.join(_STATUSES)}."
                    )
            elif column == "trace_id" and config.get("filter_op") in _VALUE_OPS:
                # Stored as a UUID; OpenTelemetry writes it without the dashes.
                value = config.get("filter_value")
                config["filter_value"] = (
                    [canonical_trace_id(one) for one in value]
                    if isinstance(value, list | tuple)
                    else canonical_trace_id(value)
                )
            elif column == "tags" and config.get("filter_type") != "array":
                problem = (
                    'Tags are a list: use "filter_type": "array", "filter_op": '
                    '"contains", "filter_value": ["prod"].'
                )
        # Session totals and messages have a compiler of their own. A skill filter can
        # need another one beside it, so the list read checks those as a group.
        if (
            problem is None
            and family != "SKILL"
            and not (grain == SESSION and family == "SYSTEM_METRIC")
        ):
            try:
                _compile(item, grain, scope)
            except UnsupportedFilterShapeError as exc:
                problem = f"{exc}."
        if problem:
            raise AgentFilterError(f"filters[{index}] ({column}): {problem}")
        checked.append(item)
    return checked


def list_query(
    query: dict[str, Any], grain: str, project_ids: Iterable[Any]
) -> dict[str, Any]:
    """An agent's list call: filters checked, continued with a cursor.

    A filtered read over more than an hour works only with a cursor, so an agent
    always gets one and never has to ask. A sorted list has numbered pages.
    """
    query = {**query, "filters": checked_filters(query["filters"], grain, project_ids)}
    if BaseQueryBuilder.analyze_bounded_datetime_filters(query["filters"]).empty:
        raise AgentFilterError(
            "The start_time filters leave no time to search. A range without a start "
            "begins 30 days ago and one without an end stops now: for older data use "
            "between with two times."
        )
    query["cursor_mode"] = not query.get("sort_params") and not query["page_number"]
    return query


# ------------------------------------------------------------------ small rows


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str | list | dict) and not value)


def _without_empty(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if not _empty(value)}


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def preview(value: Any, limit: int) -> Any:
    """``value``, or the start and the end of its text when it is longer.

    Both ends matter: a chat input starts with the system prompt and ends with
    the question, and an error is often in the last line.
    """
    if _empty(value):
        return None
    text = _text(value)
    if len(text) <= limit:
        if isinstance(value, str) and value[0] in '[{"':
            # Stored as JSON text: without this every quote is escaped twice.
            try:
                return json.loads(value)
            except (ValueError, RecursionError):
                return value
        return value
    half = limit // 2
    return (
        f"{text[:half]}… [{len(text) - 2 * half} characters left out] …{text[-half:]}"
    )


def _share(total: int, parts: int, low: int, high: int) -> int:
    """Characters for each of ``parts`` texts when all of them get ``total``."""
    return max(low, min(high, total // max(1, parts)))


def _iso(value: Any) -> Any:
    if not isinstance(value, datetime):
        return value
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.isoformat(timespec="milliseconds") + "Z"


_ROW_KEYS = {
    TRACE: (
        "trace_id",
        "trace_name",
        "start_time",
        "status",
        "latency_ms",
        "cost",
        "cost_status",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "model",
        "provider",
        "user_id",
        "session_id",
        "tags",
        "input",
        "output",
        "issues",
    ),
    SPAN: (
        "span_id",
        "trace_id",
        "span_name",
        "node_type",
        "start_time",
        "status",
        "latency_ms",
        "cost",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "model",
        "provider",
        "user_id",
        "input",
        "output",
    ),
    SESSION: (
        "session_id",
        "session_name",
        "start_time",
        "end_time",
        "duration",
        "total_traces_count",
        "total_cost",
        "total_tokens",
        "user_id",
        "first_message",
        "last_message",
    ),
}
_PREVIEWS = ("input", "output", "first_message", "last_message")
_ISSUE_KEYS = ("cluster_id", "title", "status", "severity")
_PAGE_KEYS = (
    "total_rows",
    "total_rows_is_lower_bound",
    "has_more",
    "next_cursor",
    "topic_filter",
    "bookmark_filter_truncated",
)


def _score(value: Any) -> Any:
    """An annotation value without the record of who gave it.

    A thumbs or category label has no score, but a count for each choice.
    """
    if isinstance(value, dict) and "annotators" in value:
        if "score" in value:
            return value["score"]
        return {key: count for key, count in value.items() if key != "annotators"}
    return value


def _passed_or_failed(passed: Any, failed: Any) -> Any:
    """The words a filter on a pass or fail eval takes; counts when steps differ."""
    if passed and failed:
        return {"Passed": passed, "Failed": failed}
    if passed or failed:
        return "Passed" if passed else "Failed"
    return None


def _cell(value: Any, choices: bool = False) -> Any:
    """One eval result or annotation of a list row.

    ``choices``: the eval answers with one of its own words. They stay as they are,
    also when they are "pass" and "fail", because its filter takes exactly those.
    """
    if not choices and isinstance(value, dict) and value.keys() == {"pass", "fail"}:
        return _passed_or_failed(value["pass"], value["fail"])
    return _score(value)


def _attribute_filters(filters: Iterable[dict[str, Any]]) -> list[str]:
    return [
        item["column_id"]
        for item in filters
        if (item.get("filter_config") or {}).get("col_type") == "SPAN_ATTRIBUTE"
    ]


# Characters of each text in a list row, the longest that fits first. The size is
# measured in bytes: a character of Japanese text or an escaped quote takes more.
_ROW_TEXTS = (400, 300, 200, 150, 100, 60)
_LIST_BYTES = 24_000
_ROW_BYTES = 800
_PAGE_BYTES = 60_000  # Above 64 KB MCP drops rows of the page.


def list_page(
    result: dict[str, Any],
    grain: str,
    *,
    query: dict[str, Any],
    names: dict[str, str],
    output_types: Mapping[str, str | None] | None = None,
    window: tuple[Any, Any] | None = None,
) -> dict[str, Any]:
    """A list answer for an agent: facts per row, no column settings.

    ``names`` maps the eval config and annotation label IDs of the project to
    their names; those IDs are keys of the rows and ``column_id`` in filters.
    ``output_types`` maps the eval config IDs to the kind of their results.
    """
    table = result["table"]
    choices = {
        key
        for key, kind in (output_types or {}).items()
        if (kind or "").lower() == "choices"
    }
    attributes = list(
        dict.fromkeys(
            [
                *(query.get("attribute_keys") or []),
                *_attribute_filters(query.get("filters") or []),
            ]
        )
    )
    room = min(_PAGE_BYTES, max(_LIST_BYTES, _ROW_BYTES * len(table)))
    for limit in _ROW_TEXTS:
        rows = [
            _list_row(entry, grain, limit, query, attributes, names, choices)
            for entry in table
        ]
        if sum(map(_bytes, rows)) <= room:
            break

    metadata = {
        key: result["metadata"][key]
        for key in _PAGE_KEYS
        if result["metadata"].get(key) is not None
    }
    if metadata.get("total_rows_is_lower_bound"):
        metadata.pop("total_rows", None)
    if window and all(window):
        metadata["searched_from"], metadata["searched_to"] = map(_iso, window)
    note = _empty_page_note(rows, metadata, query)
    if note:
        metadata["note"] = note
    used = {key: name for key, name in names.items() if any(key in r for r in rows)}
    return {
        "metadata": metadata,
        **({"names": used} if used else {}),
        "table": rows,
    }


def _list_row(
    entry: dict[str, Any],
    grain: str,
    limit: int,
    query: dict[str, Any],
    attributes: list[str],
    names: dict[str, str],
    choices: set[str],
) -> dict[str, Any]:
    if "latency" in entry and "latency_ms" not in entry:
        entry = {**entry, "latency_ms": entry["latency"]}
    row = {key: entry.get(key) for key in _ROW_KEYS[grain]}
    if not query.get("project_id"):
        row["project_id"] = entry.get("project_id")
    if entry.get("cost_status") != "unknown":
        row.pop("cost_status", None)
    for key in _PREVIEWS:
        if key in row:
            row[key] = preview(row[key], limit)
    for key in ("start_time", "end_time"):
        if key in row:
            row[key] = _iso(row[key])
    if row.get("issues"):
        row["issues"] = [
            {key: issue.get(key) for key in _ISSUE_KEYS}
            for issue in row["issues"] or []
        ]
    if isinstance(row.get("tags"), str):
        # Some reads serve the stored JSON text.
        row["tags"] = preview(row["tags"], 1000)
    row.update({key: entry[key] for key in attributes if key in entry})
    row.update(
        {key: _cell(entry[key], key in choices) for key in names if key in entry}
    )
    return _without_empty(row)


def _empty_page_note(
    rows: list[dict[str, Any]],
    metadata: dict[str, Any],
    query: dict[str, Any],
) -> str | None:
    if rows:
        return None
    if query.get("page_number") and metadata.get("total_rows"):
        return "This page is after the last one. The first page is page_number 0."
    if metadata.get("has_more"):
        return (
            "No match yet: only the newest part of the time range was read. Repeat "
            "the call with cursor = next_cursor to read on."
        )
    note = "No match in this time range. Filter on start_time to search another one."
    attributes = _attribute_filters(query.get("filters") or [])
    if attributes:
        note += (
            f" Check the spelling of {', '.join(attributes)} with "
            "list_trace_properties."
        )
    return note


# ----------------------------------------------------------------- one trace

_TRACE_BYTES = 38_000
_MAX_FAILED = 20
_PROMPT_NAME_KEYS = (
    "gen_ai.prompt.template.name",
    "gen_ai.prompt.name",
    "fi.prompt.template.name",
    "fi.prompt.name",
    "llm.prompt_template.name",
    "prompt.name",
    "prompt_name",
)
_PROMPT_VERSION_KEYS = (
    "gen_ai.prompt.template.version",
    "gen_ai.prompt.version",
    "fi.prompt.template.version",
    "fi.prompt.version",
    "llm.prompt_template.version",
    "prompt.version",
    "prompt_version",
)
_PROMPT_LABEL_KEYS = (
    "gen_ai.prompt.template.label",
    "fi.prompt.template.label",
    "fi.prompt.label",
)


_MAX_METADATA_JSON_CHARS = 16_384
_MAX_METADATA_DEPTH = 32
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _safe_utf8(text: str) -> str:
    return _SURROGATE.sub("\ufffd", text)


def _is_utf8_safe(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _is_safe_metadata_value(
    value: Any, *, max_depth: int = _MAX_METADATA_DEPTH
) -> bool:
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            if depth >= max_depth:
                return False
            for key, child in item.items():
                if isinstance(key, str) and not _is_utf8_safe(key):
                    return False
                stack.append((child, depth + 1))
        elif isinstance(item, list | tuple):
            if depth >= max_depth:
                return False
            for child in item:
                stack.append((child, depth + 1))
        elif isinstance(item, str):
            if not _is_utf8_safe(item):
                return False
        elif isinstance(item, float) and not math.isfinite(item):
            return False
    return True


def _bounded_text(value: Any, limit: int) -> str:
    try:
        text = _text(value)
    except RecursionError:
        return ""
    if len(text) <= limit:
        return _safe_utf8(text)
    half = limit // 2
    clipped = (
        f"{text[:half]}… [{len(text) - 2 * half} characters left out] …{text[-half:]}"
    )
    return _safe_utf8(clipped)


def _scalar_attr(attrs: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = attrs.get(key)
        if isinstance(value, str):
            if not value.strip():
                continue
            if len(value) <= 200:
                return _safe_utf8(value)
            half = 100
            clipped = (
                f"{value[:half]}… [{len(value) - 2 * half} characters left out] …"
                f"{value[-half:]}"
            )
            return _safe_utf8(clipped)
        if isinstance(value, bool | int):
            return value
        if isinstance(value, float) and math.isfinite(value):
            return value
    return None


def _prompt_info(span: Mapping[str, Any]) -> dict[str, Any]:
    attrs = span.get("span_attributes")
    if not isinstance(attrs, Mapping):
        return {}
    return _without_empty(
        {
            "name": _scalar_attr(attrs, _PROMPT_NAME_KEYS),
            "version": _scalar_attr(attrs, _PROMPT_VERSION_KEYS),
            "label": _scalar_attr(attrs, _PROMPT_LABEL_KEYS),
        }
    )


def _format_metadata_candidate(candidate: Any) -> Any:
    if candidate is None:
        return None
    if isinstance(candidate, str):
        stripped = candidate.strip()
        if not stripped:
            return None
        if stripped[0] in '[{"' and len(stripped) <= _MAX_METADATA_JSON_CHARS:
            try:
                parsed = json.loads(stripped, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                return _bounded_text(candidate, 1000)
            if _empty(parsed):
                return None
            if not _is_safe_metadata_value(parsed):
                return _bounded_text(candidate, 1000)
            if len(_text(parsed)) <= 1000:
                return parsed
            return _bounded_text(parsed, 1000)
        return _bounded_text(candidate, 1000)
    if _empty(candidate):
        return None
    if not _is_safe_metadata_value(candidate):
        return _bounded_text(candidate, 1000)
    if len(_text(candidate)) <= 1000:
        return candidate
    return _bounded_text(candidate, 1000)


def _trace_metadata(trace: Mapping[str, Any], spans: list[dict[str, Any]]) -> Any:
    direct = _format_metadata_candidate(trace.get("metadata"))
    if not _empty(direct):
        return direct
    ordered = [span for span in spans if not span.get("parent_span_id")] + [
        span for span in spans if span.get("parent_span_id")
    ]
    for span in ordered:
        attrs = span.get("span_attributes")
        for candidate in (
            span.get("metadata"),
            attrs.get("metadata") if isinstance(attrs, Mapping) else None,
        ):
            formatted = _format_metadata_candidate(candidate)
            if not _empty(formatted):
                return formatted
    return None


def _walk(entries: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    """Every entry of a span tree, parents first, whatever its depth."""
    pending = list(reversed(entries))
    while pending:
        entry = pending.pop()
        yield entry
        pending.extend(reversed(entry.get("children") or []))


def _verdict(score: dict[str, Any]) -> Any:
    """What an eval answered. A pass or fail eval stores true or false, or a score of
    100 or 0; the words are what a filter takes."""
    if score.get("score_label"):
        return score["score_label"]
    result = score.get("result")
    if isinstance(result, bool | int):  # ClickHouse gives a verdict as 1 or 0.
        return "Passed" if result else "Failed"
    if result is None and score.get("output_type") in _PASS_FAIL_TYPES:
        verdicts: dict[Any, str] = {100: "Passed", 0: "Failed"}
        return verdicts.get(score.get("score"))
    return result


# How the trace, the span and the session read name a pass or fail eval.
_PASS_FAIL_TYPES = frozenset({"Pass/Fail", "pass_fail", "PASS_FAIL", "bool"})


def _eval_rows(scores: Iterable[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    rows = []
    for score in scores or []:
        row = _without_empty(
            {
                "name": score.get("eval_name") or score.get("name"),
                "score": score.get("score"),
                "result": _verdict(score),
                "explanation": preview(score.get("explanation"), limit),
            }
        )
        if score.get("status") not in (None, "", "completed"):
            row["status"] = score["status"]
        elif score.get("error"):
            row["status"] = "errored"
        rows.append(row)
    return rows


def _milliseconds(start: Any, at: Any) -> int | None:
    if not isinstance(start, datetime) or not isinstance(at, datetime):
        return None
    if (start.tzinfo is None) != (at.tzinfo is None):
        return None
    return round((at - start).total_seconds() * 1000)


def _failed(span: dict[str, Any]) -> bool:
    return str(span.get("status") or "").upper() == "ERROR"


def _span_row(
    entry: dict[str, Any], began: Any, limit: int, *, first: bool = False
) -> dict[str, Any]:
    span = entry.get("observation_span") or {}
    row = {
        "id": span.get("id"),
        "parent_id": span.get("parent_span_id"),
        "name": span.get("name"),
        "type": span.get("observation_type"),
        "status": span.get("status"),
        "status_message": preview(span.get("status_message"), 400),
        "start_ms": _milliseconds(began, span.get("start_time")),
        "latency_ms": span.get("latency_ms"),
        "model": span.get("model"),
        # Zero on a tool or chain step says nothing.
        "prompt_tokens": span.get("prompt_tokens") or None,
        "completion_tokens": span.get("completion_tokens") or None,
        "total_tokens": span.get("total_tokens") or None,
        "cost": span.get("cost") or None,
    }
    if limit:
        # The first span holds the user's question and the final answer.
        own = max(limit, 1000) if first else limit
        row["input"] = preview(span.get("input"), own)
        row["output"] = preview(span.get("output"), own)
    is_llm = str(span.get("observation_type") or "").lower() == "llm"
    if first or is_llm:
        cap = 2 * _MAX_NAMES if first else _MAX_NAMES
        names = [
            name
            for name in sorted(span.get("span_attributes") or {})
            if not _STANDARD_ATTRIBUTES.match(name) and not _LIST_ITEM.search(name)
        ]
        row["attribute_names"] = [_safe_utf8(name) for name in names[:cap]]
        row["attribute_names_left_out"] = len(names[cap:]) or None
    prompt = _prompt_info(span)
    if prompt:
        row["prompt"] = prompt
    row["evals"] = _eval_rows(entry.get("eval_scores") or [], min(limit, 200))
    row["annotations"] = [
        {"name": note.get("label_name"), "value": _score(note.get("value"))}
        for note in entry.get("annotations") or []
    ]
    row["error_feed"] = span.get("error_feed")
    return _without_empty(row)


def _bytes(value: Any) -> int:
    return len(json.dumps(value, default=str, ensure_ascii=False).encode()) + 2


def compact_trace(result: Mapping[str, Any]) -> dict[str, Any]:
    """One trace as a flat list of its spans, parents first, with short texts.

    The full text, attributes and events of a span are in get_span. Apps record their
    own facts on the first span and LLM spans, so those attributes (and any prompt
    name, version or label) are named here.
    """
    entries = list(_walk(result.get("observation_spans") or []))
    spans = [entry.get("observation_span") or {} for entry in entries]
    began = min(
        (span["start_time"] for span in spans if span.get("start_time")), default=None
    )
    trace = dict(result.get("trace") or {})
    text = {key: trace.pop(key, None) for key in ("input", "output")}
    if not spans:
        trace.update({key: preview(value, 2000) for key, value in text.items()})
    trace["metadata"] = _trace_metadata(trace, spans)
    trace["start_time"] = _iso(began)
    answer: dict[str, Any] = {
        "trace": _without_empty(trace),
        "summary": dict(result.get("summary") or {}),
    }
    failed = [span.get("id") for span in spans if _failed(span)]
    if failed:
        answer["summary"]["failed_span_ids"] = failed[:_MAX_FAILED]
    if result.get("issues"):
        answer["issues"] = result["issues"]
        # The issue that the error_feed marks on the spans belong to.
        if result.get("active_cluster_id"):
            answer["active_cluster_id"] = result["active_cluster_id"]

    limit = _share(24_000, 2 * len(entries), 60, 1500)
    room = _TRACE_BYTES - _bytes(answer)
    while True:
        rows = [
            _span_row(entry, began, limit, first=not index)
            for index, entry in enumerate(entries)
        ]
        if limit <= 60 or sum(map(_bytes, rows)) <= room:
            break
        limit = max(60, limit * 3 // 4)
    notes = []
    if sum(map(_bytes, rows)) > room:
        # A very long trace: the steps stay, and the texts of those that failed.
        rows = [
            _span_row(entry, began, 200 if _failed(span) else 0, first=not index)
            for index, (entry, span) in enumerate(zip(entries, spans, strict=True))
        ]
        notes.append("input and output are shown only for failed spans.")
    kept, size = [], 0
    for row in rows:
        size += _bytes(row)
        if size > room:
            break
        kept.append(row)
    total = result.get("trace_span_count") or len(rows)
    if len(kept) < total:
        notes.append(
            f"This lists the first {len(kept)} of {total} spans. list_spans with a "
            "filter on trace_id pages through all of them."
        )
    unread = [
        what
        for what, missing in (
            (
                "Eval results",
                any((entry.get("eval_rollup") or {}).get("error") for entry in entries),
            ),
            (
                "Annotations",
                any(entry.get("annotation_unavailable") for entry in entries),
            ),
        )
        if missing
    ]
    notes.extend(
        f"{what} could not be read now; that none are shown does not mean that there "
        "are none. Repeat the call."
        for what in unread
    )
    if result.get("spans_truncated"):
        answer["summary"]["spans_truncated"] = True
        notes.append(
            f"summary and failed_span_ids cover only the first {len(entries)} of {total} "
            "spans. search_traces with a filter on trace_id has cost and tokens of the "
            "whole trace; list_spans with trace_id and status ERROR has every failed "
            "step."
        )
    if notes:
        answer["note"] = " ".join(notes)
    answer["spans"] = kept
    return answer


# ------------------------------------------------------------------ one span


def canonical_trace_id(value: Any) -> str:
    """OpenTelemetry writes a trace ID as 32 hex digits; it is stored as a UUID."""
    text = str(value).strip()
    try:
        return str(UUID(text))
    except ValueError:
        return text


_REPEAT_CHARS = 200
# A picture, and the reference fields that repeat id, trace and project.
_SPAN_EXTRAS = frozenset(
    {"provider_logo", "project_id", "trace_id", "span_id", "start_hour", "_version"}
)
_SPAN_BYTES = 60_000  # Leaves room under the MCP answer limit of 64 KB.


def _longest_texts_cut(value: Any) -> Any:
    """``value`` with its longest texts cut in the middle, only as far as needed.

    The general limit of MCP cuts every text to 2,000 characters as soon as the
    answer is too large, so a prompt of 70 KB would come back as 2 KB.
    """

    def cut(item: Any, limit: int) -> Any:
        if isinstance(item, dict):
            return {key: cut(child, limit) for key, child in item.items()}
        if isinstance(item, list):
            return [cut(child, limit) for child in item]
        if isinstance(item, str) and len(item) > limit:
            half = limit // 2
            left_out = len(item) - 2 * half
            return f"{item[:half]}… [{left_out} characters left out] …{item[-half:]}"
        return item

    limit = _SPAN_BYTES
    shorter = value
    while _bytes(shorter) > _SPAN_BYTES and limit > 2000:
        shorter = cut(value, limit)
        limit = limit * 4 // 5
    return shorter


def compact_span(result: dict[str, Any]) -> dict[str, Any]:
    """One span in full, without empty fields and without the same text twice.

    Instrumentation stores the prompt again in the attributes, often several
    times. Such a copy is left out by name, so a long prompt still fits.
    """
    span = {
        key: value
        for key, value in (result.get("observation_span") or {}).items()
        if not _empty(value) and key not in _SPAN_EXTRAS
    }
    span.update(
        {key: _iso(span[key]) for key in ("start_time", "end_time") if key in span}
    )
    whole = [_text(span[key]) for key in ("input", "output") if key in span]
    attributes, repeated = {}, []
    for key, value in (span.get("span_attributes") or {}).items():
        text = _text(value)
        if len(text) > _REPEAT_CHARS and _is_part_of(value, text, whole):
            repeated.append(key)
        else:
            attributes[key] = value
    if attributes:
        span["span_attributes"] = attributes
    else:
        span.pop("span_attributes", None)
    if repeated:
        span["attributes_same_as_input_or_output"] = repeated[:_MAX_NAMES]
    answer: dict[str, Any] = {"observation_span": span}
    # The read returns the evals of every span of the trace.
    own = [
        score
        for key, score in (result.get("evals_metrics") or {}).items()
        if key.rpartition("**")[2] == str(span.get("id"))
    ]
    if own:
        answer["evals"] = _eval_rows(own, 2000)
    if result.get("enrichment"):
        answer["note"] = (
            "Eval results are not included for a span of so long a trace. list_spans "
            "with a filter on span_id shows them."
        )
    shortened: dict[str, Any] = _longest_texts_cut(answer)
    return shortened


def _is_part_of(value: Any, text: str, whole: list[str]) -> bool:
    forms = [text]
    if isinstance(value, str):
        # The same words inside a JSON text have escaped quotes and line ends.
        forms.append(json.dumps(value, ensure_ascii=False)[1:-1])
        try:
            forms.append(_text(json.loads(value)))
        except ValueError:
            pass
    return any(form in content for form in forms for content in whole)


# --------------------------------------------------------------- one session


def compact_session(result: dict[str, Any]) -> dict[str, Any]:
    """The turns of one conversation, each text cut so that a page fits."""
    turns = result.get("response") or []
    limit = _share(36_000, 2 * len(turns), 200, 8000)
    rows = []
    for turn in turns:
        metrics = turn.get("system_metrics") or {}
        rows.append(
            _without_empty(
                {
                    "trace_id": turn.get("trace_id"),
                    "start_time": metrics.get("start_time"),
                    "input": preview(turn.get("input"), limit),
                    "output": preview(turn.get("output"), limit),
                    "latency_ms": metrics.get("total_latency_ms"),
                    "cost": metrics.get("total_cost"),
                    "total_tokens": metrics.get("total_tokens"),
                    "input_tokens": metrics.get("input_tokens"),
                    "output_tokens": metrics.get("output_tokens"),
                    "tool_count": turn.get("tool_count") or None,
                    "failed_tools": turn.get("failed_tools"),
                    "run_failed": turn.get("run_failed") or None,
                    "evals": _eval_rows(
                        (turn.get("evals_metrics") or {}).values(), 400
                    ),
                }
            )
        )
    session = _without_empty(result.get("session_metadata") or {})
    if session.get("name") == session.get("session_name"):
        session.pop("name", None)
    # Counts only the evals of the session itself: 0 beside turns with results.
    session.pop("total_evals", None)
    return {
        "session_metadata": session,
        "response": rows,
        "next": result.get("next", False),
    }
