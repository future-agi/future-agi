"""Large id lists travel beside a statement, not inside it.

A list narrowed to a topic carries up to 10,000 unit ids (the topic filter on
the Sessions and Trace lists), and every statement of the list binds them as
``<column> IN %(name)s``. The native driver renders a bound tuple into the
SQL text, so a topic of a few thousand sessions took the statement past
ClickHouse's ``max_query_size`` (262,144 bytes) and the list answered 500.

``externalize_id_sets`` sends such a tuple as external data instead: a
one-column table that lives for that one statement, read as ``IN (SELECT id
FROM <table>)``. It applies only to a tuple of more than EXTERNAL_IDS_MIN
strings whose every use in the statement is the right side of ``IN`` or
``NOT IN``; anything else (a smaller list, a tuple of tuples, a value also
used elsewhere) keeps the literal it always had.

The set's column is a String. ClickHouse casts the left side of ``IN`` to the
set's type, so a String column compares exactly as against the literals, and
a UUID column compares as its canonical text, which is how the ids are
written (``topics.store.canonical_unit_id``).
"""

from __future__ import annotations

import re
from typing import Any

# Above this many ids a tuple goes as external data. 1,000 canonical ids are
# about 40 KB of SQL, well inside max_query_size; smaller lists stay literal.
EXTERNAL_IDS_MIN = 1000
TABLE_PREFIX = "_ext_ids_"
ID_COLUMN = "id"
_NAME = re.compile(r"[^0-9A-Za-z_]")


def _placeholder(name: str) -> str:
    return f"%({name})s"


def _in_operand(name: str) -> re.Pattern[str]:
    """``IN %(name)s`` or ``NOT IN %(name)s``, as a whole word."""
    return re.compile(rf"(?i)\bIN\s+{re.escape(_placeholder(name))}")


def _is_id_set(value: Any) -> bool:
    return (
        isinstance(value, tuple)
        and len(value) > EXTERNAL_IDS_MIN
        and all(isinstance(item, str) for item in value)
    )


def table_name(param: str) -> str:
    """The external table a parameter's ids travel in."""
    return f"{TABLE_PREFIX}{_NAME.sub('_', param)}"


def externalize_id_sets(
    query: str, params: Any
) -> tuple[str, Any, list[dict[str, Any]]]:
    """``(query, params, external_tables)``: each large id tuple that the
    statement uses only as an ``IN`` operand moves out of ``params`` into an
    external table, and its placeholder reads that table. With none, the
    query and params come back as they were and the list is empty."""
    # An INSERT's rows (a list) are data, not bound parameters.
    if not params or not isinstance(params, dict):
        return query, params, []
    tables: list[dict[str, Any]] = []
    rest = params
    for name, value in params.items():
        if not _is_id_set(value):
            continue
        placeholder = _placeholder(name)
        operand = _in_operand(name)
        uses = query.count(placeholder)
        if not uses or len(operand.findall(query)) != uses:
            continue
        table = table_name(name)
        query = operand.sub(f"IN (SELECT {ID_COLUMN} FROM {table})", query)
        if rest is params:
            rest = dict(params)
        rest.pop(name)
        tables.append(
            {
                "name": table,
                "structure": [(ID_COLUMN, "String")],
                "data": [{ID_COLUMN: item} for item in dict.fromkeys(value)],
            }
        )
    return query, rest, tables


def external_kwargs(tables: list[dict[str, Any]]) -> dict[str, Any]:
    """The driver keyword for the tables, or none: a driver stand-in without
    ``external_tables`` is only ever called without it."""
    return {"external_tables": tables} if tables else {}


__all__ = [
    "EXTERNAL_IDS_MIN",
    "TABLE_PREFIX",
    "external_kwargs",
    "externalize_id_sets",
    "table_name",
]
