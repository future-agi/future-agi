"""``get_dataset`` as a v2 chat reads it: rows as column names and values.

The API answers a grid. It gives each cell its ID, empty metadata, its status and how it
was made, about 300 characters around a value of ten, so a question over 37 rows took a
dozen calls. Here a row is ``{"row": 3, "values": {"city": "Paris"}}``, and beside a value
stands only what says something: that the cell failed and why, or what it cost.

The same tool with the same rights runs below. Nothing else changes for it: old chats and
other clients read the grid as before.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, timedelta
from typing import Any
from uuid import UUID

from ai_tools.base import ToolContext, ToolResult
from ai_tools.generated import GeneratedAPITool
from mcp_server.api_executor import RESULT_SHAPE
from mcp_server.response_limits import ResponseTooLargeError

DATASET_TOOL = "get_dataset"
# Rows come with their IDs where they are few, and else when somebody asks for them.
MAX_ROWS_WITH_IDS = 10
# The whole page is kept for ``read_result``, so it may be longer than what MCP sends.
MAX_PAGE_CHARS = 200_000
# A page that is too long is read again in parts that start at the same row.
_PAGE_SIZES = (100, 50, 25, 5, 1)
_FAILED_TO_FIT = "Request a smaller page"

_COMPARE = {
    ">": "greater_than",
    "gt": "greater_than",
    "<": "less_than",
    "lt": "less_than",
    ">=": "greater_than_or_equal",
    "gte": "greater_than_or_equal",
    "greater_than_or_equals": "greater_than_or_equal",
    "<=": "less_than_or_equal",
    "lte": "less_than_or_equal",
    "less_than_or_equals": "less_than_or_equal",
}
_OPS = (
    "equals not_equals contains not_contains starts_with ends_with in not_in "
    "greater_than less_than greater_than_or_equal less_than_or_equal between "
    "not_between is_null is_not_null"
).split()
_SAME_OP = {
    **_COMPARE,
    **{one: one for one in _OPS},
    "=": "equals",
    "==": "equals",
    "eq": "equals",
    "is": "equals",
    "!=": "not_equals",
    "ne": "not_equals",
    "is_not": "not_equals",
    "like": "contains",
    "includes": "contains",
    "is_empty": "is_null",
    "empty": "is_null",
    "is_not_empty": "is_not_null",
    "not_empty": "is_not_null",
}
_ORDERED = {*_COMPARE.values(), "between", "not_between"}
_TWO_OR_MORE = {"in", "not_in", "between", "not_between"}
_DESCENDING = frozenset({"descending", "desc", "-", "high_to_low"})
# What an API answer says of a column when there is nothing to say.
_PLAIN_COLUMN = {
    "source_type": "text",
    "origin_type": "OTHERS",
    "status": "Completed",
    "role": "metadata",
    "is_visible": True,
}
_A_REASON = "evaluation_reason"
_NOT_OF_A_COLUMN = frozenset({"order_index", "is_frozen", "choices_map"})
# How a value was made, which its cell repeats in other fields or other cells.
_NOT_OF_A_CELL = frozenset(
    "data failure runtime model metrics metadata name reason output".split()
)

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "dataset_id": {"type": "string"},
        "filters": {
            "type": "array",
            "description": (
                "Only rows that match all of these. metadata.total_rows is then how many "
                "there are, so this also counts."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "column": {
                        "type": "string",
                        "description": "Name or ID of the column",
                    },
                    "op": {"type": "string", "enum": _OPS},
                    "value": {
                        "type": "string",
                        "description": "A text in any case, or a number",
                    },
                    "values": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "For in and not_in, and the two ends of between",
                    },
                },
                "required": ["column", "op"],
            },
        },
        "sort": {
            "type": "array",
            "description": (
                "With page_size this finds the highest or lowest without reading all rows"
            ),
            "items": {
                "type": "object",
                "properties": {
                    "column": {
                        "type": "string",
                        "description": "Name or ID of the column",
                    },
                    "order": {"type": "string", "enum": ["ascending", "descending"]},
                },
                "required": ["column"],
            },
        },
        "search": {
            "type": "string",
            "description": "Only rows with this text in any cell",
        },
        "page_size": {
            "type": "integer",
            "default": 100,
            "minimum": 1,
            "maximum": 100,
        },
        "current_page_index": {
            "type": "integer",
            "default": 0,
            "minimum": 0,
            "description": (
                "Counted in pages of page_size. Give both as next_arguments of the answer "
                "before says"
            ),
        },
        "column_config_only": {
            "type": "boolean",
            "default": False,
            "description": "Only the columns, with the average of each score",
        },
        "details": {
            "type": "boolean",
            "default": False,
            "description": (
                "Also the ID of every row, and how each value was made. Up to "
                f"{MAX_ROWS_WITH_IDS} rows have their row_id without it"
            ),
        },
    },
    "required": ["dataset_id"],
}


class _NotUnderstoodError(ValueError):
    """Arguments nobody can read. The text tells the model how to write them."""


class DatasetReader(GeneratedAPITool):
    """``get_dataset`` with plain arguments and short rows."""

    def __init__(self, tool: GeneratedAPITool):
        super().__init__(tool.generated, tool._executor)
        self._tool = tool
        self.description = (
            "Return the rows, columns, and metadata for a dataset. A row is its number "
            "and its values by column name. A value with more to say is an object: its "
            "status where it is not 'pass', and the reason. Filter, search or sort "
            "instead of reading all rows."
        )

    @property
    def input_schema(self) -> dict:
        return _SCHEMA

    def run(self, raw_params: dict | None, context: ToolContext) -> ToolResult:
        given = self._coerce_params(raw_params or {})
        details = given.pop("details", False) in (True, "true", "True")
        try:
            arguments = self._arguments(given, context)
        except _NotUnderstoodError as exc:
            return ToolResult.validation_error(str(exc))
        if isinstance(arguments, ToolResult):
            return arguments
        size = arguments.setdefault("page_size", _PAGE_SIZES[0])
        page = arguments.get("current_page_index", 0)
        result = self._read(arguments, context, details)
        if not (isinstance(size, int) and isinstance(page, int)):
            return result
        for smaller in _PAGE_SIZES:
            if not (result.is_error and _FAILED_TO_FIT in result.content):
                break
            if smaller < size and not (size * page) % smaller:
                part = {
                    "page_size": smaller,
                    "current_page_index": size * page // smaller,
                }
                result = self._read({**arguments, **part}, context, details)
        return result

    @staticmethod
    def facts_from(answer: Any) -> Any:
        """What later turns may know of an answer. The values are the customer's: what
        they call an ID is none of the platform."""
        if not isinstance(answer, dict) or not isinstance(answer.get("table"), list):
            return answer
        rows = [
            {key: value for key, value in row.items() if key != "values"}
            for row in answer["table"]
        ]
        return {**answer, "table": rows}

    def _read(
        self, arguments: dict[str, Any], context: ToolContext, details: bool
    ) -> ToolResult:
        def shape(answer: Any) -> Any:
            short = short_page(answer, details=details)
            size = len(json.dumps(short, ensure_ascii=False, default=str))
            if size > MAX_PAGE_CHARS:
                raise ResponseTooLargeError(
                    f"These rows are too long. {_FAILED_TO_FIT} or narrower filters."
                )
            return short

        token = RESULT_SHAPE.set(shape)
        try:
            return self._tool.run(arguments, context)
        finally:
            RESULT_SHAPE.reset(token)

    def _arguments(
        self, given: dict[str, Any], context: ToolContext
    ) -> dict[str, Any] | ToolResult:
        """The arguments of the API, with the ID of each column that is named."""
        arguments = {key: value for key, value in given.items() if value is not None}
        filters = _items(arguments.pop("filters", None), "filters")
        sort = _items(arguments.pop("sort", None), "sort")
        columns: list[dict[str, Any]] = []
        named = [one for one in [*filters, *sort] if not _is_of_the_api(one)]
        if named:
            looked = self._tool.run(
                # With one row: for the columns alone the API averages every score.
                {"dataset_id": given.get("dataset_id"), "page_size": 1},
                context,
            )
            if looked.is_error:
                return looked
            found = (looked.data or {}).get("column_config")
            columns = [c for c in found or [] if isinstance(c, dict)]

        def written(column: dict[str, Any]) -> str:
            return self._a_value_of(column, given.get("dataset_id"), looked, context)

        def zoned(column: dict[str, Any]) -> str:
            return self._a_time_of_a_zone(column, given.get("dataset_id"), context)

        if filters:
            arguments["filters"] = json.dumps(
                [
                    part
                    for one in filters
                    for part in _filter(one, columns, written, zoned)
                ],
                ensure_ascii=False,
            )
        if sort:
            arguments["sort"] = json.dumps([_sort(one, columns) for one in sort])
        search = arguments.pop("search", None)
        if isinstance(search, str) and (text := search.strip()):
            loaded = _loaded(text)
            search = loaded if isinstance(loaded, dict) else {"key": text}
        if isinstance(search, dict) and search:
            search.setdefault("type", ["text"])
            arguments["search"] = json.dumps(search, ensure_ascii=False)
        return arguments

    def _a_value_of(
        self,
        column: dict[str, Any],
        dataset_id: Any,
        looked: ToolResult,
        context: ToolContext,
    ) -> str:
        """How the values of a column are written. The first row tells it, and where that
        cell is empty the first one that is not. "" where there is none."""
        column_id = str(column.get("id"))
        for answer in (
            lambda: looked,
            lambda: self._tool.run(
                {
                    "dataset_id": dataset_id,
                    "page_size": 1,
                    "filters": json.dumps([_api_filter(column_id, "is_not_null")]),
                },
                context,
            ),
        ):
            if value := _first_value(answer(), column_id):
                return value
        return ""

    def _a_time_of_a_zone(
        self, column: dict[str, Any], dataset_id: Any, context: ToolContext
    ) -> str:
        """A time of this column that is not in UTC. "" where there is none. One is
        enough to make a count wrong, so the first row alone does not tell."""
        column_id = str(column.get("id"))
        for parts in _IN_A_ZONE:
            filters = [_api_filter(column_id, *part) for part in parts]
            result = self._tool.run(
                {
                    "dataset_id": dataset_id,
                    "page_size": 1,
                    "filters": json.dumps(filters),
                },
                context,
            )
            if result.is_error:
                raise _NotUnderstoodError(
                    "It could not be checked whether the times of this column are in "
                    "UTC, so nothing was counted. Try again"
                )
            if value := _first_value(result, column_id):
                return value
        return ""


def _first_value(result: ToolResult, column_id: str) -> str:
    """What the cell of this column says in the first row of an answer."""
    row = next(iter((result.data or {}).get("table") or []), None)
    cell = (row or {}).get(column_id)
    value = cell.get("cell_value") if isinstance(cell, dict) else None
    return "" if value is None else str(value).strip()


def _loaded(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _items(value: Any, name: str) -> list[Any]:
    """The filters or sorts, in whatever form: a list, one of them, or their JSON."""
    if isinstance(value, str):
        loaded = _loaded(value)
        value = value.strip() if loaded is None else loaded
    if not value:
        return []
    items = value if isinstance(value, list) else [value]
    if name == "sort":
        items = [_sort_words(one) if isinstance(one, str) else one for one in items]
    if not all(isinstance(one, dict) for one in items):
        example = (
            '[{"column": "score", "op": "less_than", "value": "0.5"}]'
            if name == "filters"
            else '[{"column": "score", "order": "ascending"}]'
        )
        raise _NotUnderstoodError(f"{name} is a list such as {example}")
    return items


def _sort_words(text: str) -> dict[str, Any]:
    """ "score:asc", "score desc", "-score"."""
    text = text.strip()
    if text.startswith("-"):
        return {"column": text[1:], "order": "descending"}
    for sign in (":", " "):
        column, _, order = text.rpartition(sign)
        if column and order.lower() in {*_DESCENDING, "asc", "ascending"}:
            return {"column": column.strip(), "order": order}
    return {"column": text}


def _first(item: dict[str, Any], *names: str) -> Any:
    return next((item[name] for name in names if item.get(name) is not None), None)


def _is_id(value: Any) -> bool:
    try:
        return bool(UUID(str(value)))
    except ValueError:
        return False


def _is_of_the_api(item: dict[str, Any]) -> bool:
    """Whether it is written as the grid writes it, which also names rows and paths."""
    column = str(item.get("column_id") or "")
    if "filter_config" in item:
        return True
    return set(item) <= {"column_id", "type"} and (
        _is_id(column) or column.startswith("system:")
    )


def _column(item: dict[str, Any], columns: list[dict[str, Any]]) -> dict[str, Any]:
    wanted = str(
        _first(item, "column", "column_id", "column_name", "field", "name", "key") or ""
    ).strip()
    for same in (
        lambda column: str(column.get("id")) == wanted.lower(),
        lambda column: column.get("name") == wanted,
        lambda column: str(column.get("name")).casefold() == wanted.casefold(),
    ):
        found = [column for column in columns if same(column)]
        if len(found) == 1:
            return found[0]
        if found:
            ids = ", ".join(str(column.get("id")) for column in found)
            raise _NotUnderstoodError(
                f"There is more than one column '{wanted[:80]}'. Give its ID: {ids}"
            )
    names = ", ".join(str(column.get("name"))[:80] for column in columns[:50])
    raise _NotUnderstoodError(
        f"There is no column '{wanted[:80]}' in this dataset. It has: {names or 'none'}"
    )


def _sort(item: dict[str, Any], columns: list[dict[str, Any]]) -> dict[str, Any]:
    if _is_of_the_api(item):
        return item
    order = str(_first(item, "order", "direction", "type", "sort") or "").lower()
    return {
        "column_id": str(_column(item, columns)["id"]),
        "type": "descending" if order in _DESCENDING else "ascending",
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# One filter of the API without its column: op, kind and value. Several must all hold.
_Part = tuple[str, str, Any]


def _api_filter(
    column_id: str, op: str, kind: str = "text", value: Any = None
) -> dict[str, Any]:
    return {
        "column_id": column_id,
        "filter_config": {"filter_type": kind, "filter_op": op, "filter_value": value},
    }


def _filter(
    item: dict[str, Any],
    columns: list[dict[str, Any]],
    written: Callable[[dict[str, Any]], str],
    zoned: Callable[[dict[str, Any]], str],
) -> list[dict[str, Any]]:
    """``written`` shows a value of a column as it stands there, and ``zoned`` a time of
    it that is not in UTC."""
    if _is_of_the_api(item):
        return [item]
    column = _column(item, columns)
    said = str(_first(item, "op", "operator", "filter_op", "condition") or "equals")
    op = _SAME_OP.get(said.strip().lower().replace(" ", "_"))
    if op is None:
        raise _NotUnderstoodError(
            f"There is no op '{said[:40]}'. Use {', '.join(_OPS)}"
        )
    values = _first(item, "values", "value", "filter_value")
    values = values if isinstance(values, list) else [values]
    values = [one for one in values if one is not None]
    parts: list[_Part] = [(op, "text", None)]
    if op not in ("is_null", "is_not_null"):
        if not values:
            raise _NotUnderstoodError(f"The filter '{op}' needs a value")
        if op in ("between", "not_between") and len(values) != 2:
            raise _NotUnderstoodError(f"'{op}' needs two values: its two ends")
        data_type = str(column.get("data_type"))
        days = None
        if data_type == "datetime" and op in {*_ORDERED, *_ON_THE_DAY}:
            if elsewhere := zoned(column):
                raise _NotUnderstoodError(_says_a_zone(op, elsewhere))
            texts = [str(one).strip() for one in values]
            days = _of_days(op, texts, written(column))
        parts = days or [_typed(op, values, data_type)]
    return [_api_filter(str(column["id"]), *part) for part in parts]


def _typed(op: str, values: list[Any], data_type: str) -> _Part:
    """The comparison, its kind, and its value in the form that kind has."""
    numbers = [_number(one) for one in values]
    several = op in _TWO_OR_MORE
    if op in _ORDERED:
        if None not in numbers:
            return op, "number", numbers if several else numbers[0]
        raise _NotUnderstoodError(f"'{op}' needs a number")
    if several:
        return op, "categorical", [_text(one) for one in values]
    if (
        op in ("equals", "not_equals")
        and data_type in ("integer", "float")
        and len(values) == 1
        and numbers[0] is not None
    ):
        return op, "number", numbers[0]
    texts = [_text(one) for one in values]
    return op, "text", texts if len(texts) > 1 else texts[0]


# ── Days and times ──
#
# The API compares a date column by its letters, and an import keeps every date as it was
# written: "2026-02-01", "2026-02-01 10:00:00" or "2026-02-01T10:00:00Z". All of these
# begin with the day. So whole days are compared by their order, and the one day at each
# edge, where the letters mislead, by how its cells begin.
#
# A time is as long as it is written: 10:30 is that minute, 10:30:05 that second and
# 10:30:05.100 that thousandth. A cell with a shorter time stands for its first moment:
# "10:30:05" is 10:30:05.000, and "10:30:05.1" is 10:30:05.100.

_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_TIME = re.compile(
    r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?)(?:Z|\+00:?00)?"
)
_LONGEST_TIME = len("10:30:05.123456789")
# What may stand behind a time that ends there: "Z", "+00:00", " UTC".
_BEHIND_A_TIME = ("Z", "+", "-", " ")
# So many values the API takes in one filter.
_VALUES_OF_A_FILTER = 64
# A time that is not in UTC: "+02:00", "-0500", "-05", "CET". No filter of the API tells
# the instant of it. Each of these is one look, and its filters must all hold. A "-05" at
# the end is also how a day ends, so that cell must have a time.
_ZONE_NAMES = (
    "CET CEST EET EEST WET WEST BST IST JST KST SGT HKT MSK EST EDT CST CDT MST MDT PST "
    "PDT AEST AEDT ET CT MT PT"
).split()
_ZONE_AREAS = "Africa America Asia Atlantic Australia Europe Pacific".split()
_IN_A_ZONE: tuple[tuple[_Part, ...], ...] = (
    (
        (
            "contains",
            "text",
            [
                *(f"+{hour}" for hour in range(1, 10)),
                *(f"+0{hour}" for hour in range(1, 10)),
                *(f"-{hour:02}:" for hour in range(1, 13)),
                *(f" {name}" for name in _ZONE_NAMES),
                *(f"{area}/" for area in _ZONE_AREAS),
            ],
        ),
    ),
    (
        ("contains", "text", ":"),
        (
            "ends_with",
            "text",
            [
                *(f"-{hour}" for hour in range(1, 10)),
                *(
                    f"-{hour:02}{rest}"
                    for hour in range(1, 13)
                    for rest in ("", "00", "30")
                ),
            ],
        ),
    ),
)
_OFFSET = re.compile(r"[+-]\d\d(?::?\d\d)?$")
# What a day is, for a column of times: every time of it.
_ON_THE_DAY = frozenset({"equals", "in", "not_equals", "not_in"})
_A_DAY = timedelta(days=1)


def _of_days(op: str, values: list[str], written: str) -> list[_Part] | None:
    """A comparison with days or times. None for one that only compares letters, because
    the values are written in a form of their own, like the cells."""
    moments = [_moment(one) for one in values]
    if written and not _DAY.match(written):
        if op in _ON_THE_DAY and None in moments:
            return None
        raise _NotUnderstoodError(
            f"The dates of this column are written like '{written[:40]}', and '{op}' "
            f"cannot compare them with {values[0][:40]}. Sort by the column, which reads "
            "them, or use equals or contains with a date in that form"
        )
    for text, moment in zip(values, moments, strict=True):
        if moment is None:
            raise _NotUnderstoodError(
                f"'{text[:40]}' is no time. Write 2026-12-31, or 2026-12-31 08:00:00"
            )
    known = [one for one in moments if one is not None]
    if op in _ON_THE_DAY:
        return _on(known) if op in ("equals", "in") else _not_on(known)
    (first, from_time), (last, to_time) = known[0], known[-1]
    try:
        if op == "not_between":
            return _not_between(first, from_time, last, to_time)
        parts: list[_Part] = []
        if op in ("greater_than", "greater_than_or_equal", "between"):
            parts += _from(first, from_time, later=op == "greater_than")
        if op in ("less_than", "less_than_or_equal", "between"):
            parts += _until(last, to_time, sooner=op == "less_than")
        return parts
    except OverflowError as exc:
        raise _NotUnderstoodError(f"'{values[0]}' is too far away") from exc


def _says_a_zone(op: str, cell: str) -> str:
    # The sort reads an offset and takes it off, and a name it does not know.
    sort = (
        "Sort by the column, which puts them in order of UTC, and read the rows. Or use "
        if _OFFSET.search(cell)
        else "Use "
    )
    return (
        f"Times of this column carry a time zone other than UTC, such as '{cell[:60]}', "
        f"and '{op}' cannot count them right. {sort}starts_with with the letters of the "
        f"cells, such as '{cell[:10]}', which finds the time as it is written there, in "
        "its own zone, and say so in the answer"
    )


def _moment(text: str) -> tuple[date, str] | None:
    """The day, and the time of it as far as it is given: "10:30"."""
    found = _TIME.fullmatch(text)
    if not (found or _DAY.fullmatch(text)):
        return None
    try:
        day = date.fromisoformat(text[:10])
    except ValueError as exc:
        raise _NotUnderstoodError(f"There is no day '{text[:10]}'") from exc
    time = found[2].replace(",", ".") if found else ""
    if len(time) > _LONGEST_TIME:
        raise _NotUnderstoodError(
            f"'{text[:60]}' is too exact. Write at most 9 digits after the second"
        )
    return day, time


def _begins(day: date, times: Iterable[str]) -> list[str]:
    """How cells with these times begin, in each form an import brings."""
    return [
        f"{day}{sign}{form}"
        for time in times
        for form in dict.fromkeys((time, time.replace(".", ",")))
        for sign in (" ", "T")
    ]


def _shorter(time: str) -> list[str]:
    """The times that this one begins with: 10:30 and 10:30:05 for 10:30:05.1."""
    return [time[:end] for end in (5, 8, *range(10, len(time))) if end < len(time)]


def _is_first_of(short: str, time: str) -> bool:
    """Whether a cell that says only ``short`` is this time: 10:30 is 10:30:00.0."""
    return time.startswith(short) and not time[len(short) :].strip(":.0")


def _by_day(known: list[tuple[date, str]]) -> tuple[list[date], dict[date, list[str]]]:
    """The whole days, and the times on the other ones."""
    whole = list(dict.fromkeys(day for day, time in known if not time))
    times: dict[date, list[str]] = {}
    for day, time in known:
        if day not in whole:
            times.setdefault(day, []).append(time)
    return whole, times


def _on(known: list[tuple[date, str]]) -> list[_Part]:
    """At one of these days or times."""
    whole, times = _by_day(known)
    begin = [f"{day}" for day in whole]
    beside: list[_Part] = []
    for day, listed in times.items():
        # Begun as its shortest form is, and then none of what else begins so.
        starts = list(
            dict.fromkeys(
                next((one for one in _shorter(time) if _is_first_of(one, time)), time)
                for time in listed
            )
        )
        begin += _begins(day, starts)
        others: list[str] = []
        alone: list[str] = []
        for start in starts:
            _others(start, listed, others, alone)
        beside += _not_at(day, others, alone)
    return [("starts_with", "text", begin if len(begin) > 1 else begin[0]), *beside]


def _others(start: str, times: list[str], others: list[str], alone: list[str]) -> None:
    """What begins with ``start`` and is none of these times: how it begins, and the
    times that end there."""
    if any(start.startswith(time) for time in times):
        return
    if len(start) in (5, 8) or len(start) > 9:
        if not any(_is_first_of(start, time) for time in times):
            alone.append(start)
    sign = {5: ":", 8: "."}.get(len(start), "")
    for digit in range(10):
        longer = f"{start}{sign}{digit}"
        if any(time.startswith(longer) for time in times):
            _others(longer, times, others, alone)
        elif not any(longer.startswith(time) for time in times):
            others.append(longer)


def _not_on(known: list[tuple[date, str]]) -> list[_Part]:
    """At none of these days and times."""
    whole, times = _by_day(known)
    parts = _in_filters("not_contains", [f"{day}" for day in whole])
    for day, listed in times.items():
        same = [
            one for time in listed for one in _shorter(time) if _is_first_of(one, time)
        ]
        parts += _not_at(day, listed, same)
    return parts


def _from(day: date, time: str, *, later: bool) -> list[_Part]:
    """From this day or time on, and with ``later`` only behind it."""
    if later and not time:
        day, later = day + _A_DAY, False
    before = day - _A_DAY
    parts: list[_Part] = [
        ("greater_than", "datetime", f"{before} 23:59:59"),
        ("not_contains", "text", f"{before}"),
    ]
    if time and (later or not _is_midnight(time)):
        short = [one for one in _shorter(time) if later or not _is_first_of(one, time)]
        parts += _not_at(day, _beside(time, earlier=True, itself=later), short)
        # A day alone is its first moment.
        parts.append(("not_equals", "text", f"{day}"))
    return parts


def _until(day: date, time: str, *, sooner: bool) -> list[_Part]:
    """Until this day or time, and with ``sooner`` only before it."""
    if sooner and _is_midnight(time):
        day, sooner, time = day - _A_DAY, False, ""
    after = day + _A_DAY
    parts: list[_Part] = [
        ("less_than", "datetime", f"{after} 00:00:00"),
        ("not_contains", "text", f"{after}"),
        ("is_not_null", "text", None),
    ]
    if time:
        short = [one for one in _shorter(time) if sooner and _is_first_of(one, time)]
        parts += _not_at(day, _beside(time, earlier=False, itself=sooner), short)
    return parts


def _not_between(first: date, from_time: str, last: date, to_time: str) -> list[_Part]:
    if from_time or to_time:
        raise _NotUnderstoodError(
            "'not_between' takes two days, without times. Or count both sides: less_than "
            "the first time, and greater_than the second one"
        )
    return [
        ("not_between", "datetime", [f"{first} 00:00:00", f"{last} 23:59:59"]),
        ("not_contains", "text", [f"{first}", f"{last}"]),
    ]


def _is_midnight(time: str) -> bool:
    return not time.strip("0:.")


def _beside(time: str, *, earlier: bool, itself: bool) -> list[str]:
    """How the times of a day begin that are earlier, or later, than this one. Earlier
    than 10:30 is all that begins with "0", "10:0", "10:1" or "10:2"."""
    found = [time] if itself else []
    for at, digit in enumerate(time):
        if digit.isdigit():
            others = range(int(digit)) if earlier else range(int(digit) + 1, 10)
            found += [f"{time[:at]}{one}" for one in others]
    return found


def _not_at(day: date, times: Iterable[str], alone: Iterable[str]) -> list[_Part]:
    """No cell of this day that begins with one of ``times``, or whose time is one of
    ``alone`` and ends there."""
    ended = _begins(day, dict.fromkeys(alone))
    begun = _begins(day, dict.fromkeys(times))
    begun += [f"{one}{sign}" for one in ended for sign in _BEHIND_A_TIME]
    return _in_filters("not_contains", begun) + _in_filters("not_equals", ended)


def _in_filters(op: str, values: list[str]) -> list[_Part]:
    """These values, in as many filters as they need."""
    size = _VALUES_OF_A_FILTER
    return [(op, "text", values[at : at + size]) for at in range(0, len(values), size)]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


# ── The answer ──


def _says_something(value: Any) -> bool:
    """Nothing is said by what is empty, and by a switch that is off. A 0 is a result: an
    eval that no row has passed has the average 0."""
    return not (value is None or value is False or value in ("", [], {}))


# Here "no" is the message: a composite eval that failed, a column that is hidden.
_NO_IS_SAID = frozenset({"aggregate_pass", "is_visible"})


def _is_said(key: str, value: Any) -> bool:
    return _says_something(value) or (value is False and key in _NO_IS_SAID)


def short_page(answer: Any, *, details: bool = False) -> Any:
    """The page of the grid, short. An answer of another form stays as it is."""
    if not isinstance(answer, dict):
        return answer
    config = answer.get("column_config")
    columns = [c for c in config or [] if isinstance(c, dict) and "id" in c]
    short = {
        key: value
        for key, value in answer.items()
        if key not in ("column_config", "table") and _says_something(value)
    }
    if not short.get("synthetic_dataset"):
        # How far a synthetic one is made. Any other says 100.
        short.pop("synthetic_dataset_percentage", None)
    if isinstance(short.get("metadata"), dict):
        short["metadata"] = _short_metadata(short["metadata"])
    if isinstance(config, list):
        short["column_config"] = [_short_column(column) for column in columns]
    table = answer.get("table")
    if not isinstance(table, list):
        return short
    metadata = answer.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    first = metadata.get("page_size", 0) * metadata.get("current_page_index", 0) + 1
    names = _names(columns)
    with_ids = details or len(table) <= MAX_ROWS_WITH_IDS
    # Such a cell repeats how the verdict beside it was made.
    reasons = {str(c["id"]) for c in columns if c.get("origin_type") == _A_REASON}
    short["table"] = [
        _short_row(
            row, number, names, reasons=reasons, with_ids=with_ids, details=details
        )
        for number, row in enumerate(table, first)
        if isinstance(row, dict)
    ]
    return short


def _short_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Counts stay, zero too. What is empty or said elsewhere goes."""
    kept = {
        key: value
        for key, value in metadata.items()
        if value not in (None, "", [], {}) and (value is not False or key == "has_more")
    }
    if kept.get("has_more") and isinstance(kept.get("next_page_index"), int):
        # Both together: a page with a number alone is counted in pages of 100, and the
        # host may have made this one smaller.
        kept["next_arguments"] = {
            "page_size": kept.get("page_size"),
            "current_page_index": kept.pop("next_page_index"),
        }
    counts = kept.get("counts")
    if isinstance(counts, dict):
        said = {
            key: {k: v for k, v in value.items() if v}
            if isinstance(value, dict)
            else value
            for key, value in counts.items()
        }
        kept["counts"] = {k: v for k, v in said.items() if v}
        if not kept["counts"]:
            del kept["counts"]
    return kept


def _short_column(column: dict[str, Any]) -> dict[str, Any]:
    kept = {
        key: value
        for key, value in column.items()
        if key not in _NOT_OF_A_COLUMN
        and _is_said(key, value)
        and _PLAIN_COLUMN.get(key) != value
        and key not in ("id", "name", "metadata")
    }
    made = column.get("metadata")
    if isinstance(made, dict):
        made = {key: value for key, value in made.items() if _says_something(value)}
        if made:
            kept["metadata"] = made
    return {"id": column["id"], "name": column.get("name"), **kept}


def _names(columns: Iterable[dict[str, Any]]) -> dict[str, str]:
    """What each column is called in a row. Two of one name keep a part of their ID."""
    listed = [(str(c["id"]), str(c.get("name") or c["id"])) for c in columns]
    count = Counter(name for _, name in listed)
    return {
        column_id: name if count[name] == 1 else f"{name} ({column_id[:8]})"
        for column_id, name in listed
    }


def _short_row(
    row: dict[str, Any],
    number: int,
    names: dict[str, str],
    *,
    reasons: set[str],
    with_ids: bool,
    details: bool,
) -> dict[str, Any]:
    cells = {key: cell for key, cell in row.items() if _is_cell(cell)}
    texts = Counter(
        str(cell.get("cell_value")) for cell in cells.values() if cell["cell_value"]
    )
    short: dict[str, Any] = {"row": number}
    if with_ids:
        short["row_id"] = row.get("row_id")
    for key, value in row.items():
        if key in cells or key in ("row_id", "order"):
            continue
        if key == "row_meta" and isinstance(value, dict) and not details:
            # When it was made and changed stands in every row.
            value = {k: v for k, v in value.items() if k[-3:] != "_at" and v}
        if _says_something(value):
            short[key] = value
    if details:
        short["order"] = row.get("order")
    short["values"] = {
        names.get(key, key): _short_cell(
            cell, texts, details=details, is_reason=key in reasons
        )
        for key, cell in sorted(
            cells.items(), key=lambda item: _place(item[0], tuple(names))
        )
    }
    missing = [name for key, name in names.items() if key not in cells]
    short["values"].update(dict.fromkeys(missing))
    return short


def _place(key: str, order: tuple[str, ...]) -> int:
    return order.index(key) if key in order else len(order)


def _is_cell(value: Any) -> bool:
    return isinstance(value, dict) and "cell_value" in value


def _short_cell(
    cell: dict[str, Any], texts: Counter, *, details: bool, is_reason: bool = False
) -> Any:
    """The value alone, or with what is beside it. A failed cell always says so."""
    value, status = cell.get("cell_value"), cell.get("status")
    if details:
        kept = {k: v for k, v in cell.items() if _says_something(v)}
        made = kept.get("metadata")
        if isinstance(made, dict):
            kept["metadata"] = {k: v for k, v in made.items() if v is not None}
            if not kept["metadata"]:
                del kept["metadata"]
        kept.pop("cell_value", None)
        if kept.get("status") == "pass":
            del kept["status"]
        return {"value": value, **kept}
    beside: dict[str, Any] = {}
    if status not in (None, "", "pass"):
        beside["status"] = status
    made = cell.get("value_infos")
    made = _loaded(made) if isinstance(made, str) else made
    reason = made.get("reason") if isinstance(made, dict) else None
    # The reason of a verdict has a column of its own in most datasets, and the value of
    # that column is the reason.
    if _says_something(reason) and (
        str(reason) != str(value) if "status" in beside else not texts[str(reason)]
    ):
        beside["reason"] = reason
    if not is_reason and (reason is None or str(reason) != str(value)):
        beside.update(_made_with(cell.get("metadata"), made))
    if isinstance(made, dict):
        beside.update(
            {
                key: item
                for key, item in made.items()
                if key not in _NOT_OF_A_CELL and _is_said(key, item)
            }
        )
    elif _says_something(made):
        beside["value_infos"] = made
    if _says_something(cell.get("feedback_info")):
        beside["feedback_info"] = cell["feedback_info"]
    return {"value": value, **beside} if beside else value


def _made_with(metadata: Any, made: Any) -> dict[str, Any]:
    """Time, tokens and cost of a generated value, as far as they are known."""
    found = {
        key: value
        for key, value in (metadata if isinstance(metadata, dict) else {}).items()
        if value is not None
    }
    inside = made.get("metadata") if isinstance(made, dict) else None
    cost = inside.get("cost") if isinstance(inside, dict) else None
    total = cost.get("total_cost") if isinstance(cost, dict) else None
    return found if total is None else {**found, "cost": round(total, 6)}
