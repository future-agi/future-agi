"""Large id lists travel beside a statement, not inside it.

A list narrowed to a topic carries up to 10,000 unit ids (the topic filter on
the Sessions and Trace lists), and the list's statements bind them as
``<column> IN %(name)s`` (a tuple) and, for the session seed, as
``arrayJoin(CAST(%(name)s AS Array(UUID)))`` (a list). The native driver
renders bound values into the SQL text, so a topic of a few thousand
sessions took the statement past ClickHouse's ``max_query_size`` (262,144
bytes) and the list answered 500.

``externalize_id_sets`` sends such a value as external data instead: a
one-column table that lives for that one statement. An ``IN`` operand reads
it as ``IN (SELECT id FROM <table>)``; an array expanded by ``arrayJoin``
reads it as ``(SELECT groupArray(id) FROM <table>)``, whose rows are the same
set. It applies only to more than EXTERNAL_IDS_MIN strings whose every use
in the statement is one of those two shapes; anything else (a smaller list,
a tuple of tuples, a value also used elsewhere) keeps the literal it always
had. A large id list the statement never reads is dropped from the bound
values, so the driver does not escape it for nothing.

The table's column is a String. ClickHouse casts the left side of ``IN`` to
the set's type, so a String column compares exactly as against the literals,
and a UUID column compares as its canonical text, which is how the ids are
written (``topics.store.canonical_unit_id``). The array keeps its own
``CAST``, so its element type is what the literal's was.
"""

from __future__ import annotations

import re
from typing import Any

# Above this many ids a value goes as external data. 1,000 canonical ids are
# about 40 KB of SQL, well inside max_query_size; smaller lists stay literal.
EXTERNAL_IDS_MIN = 1000
TABLE_PREFIX = "_ext_ids_"
ID_COLUMN = "id"
_NAME = re.compile(r"[^0-9A-Za-z_]")


def _placeholder(name: str) -> str:
    return re.escape(f"%({name})s")


def _in_operand(name: str) -> re.Pattern[str]:
    """``IN %(name)s`` or ``NOT IN %(name)s``, as a whole word."""
    return re.compile(rf"(?i)\bIN\s+{_placeholder(name)}")


def _joined_array(name: str) -> re.Pattern[str]:
    """``arrayJoin(CAST(%(name)s AS Array(`` with any spacing."""
    return re.compile(
        rf"(?i)\barrayJoin\(\s*CAST\(\s*{_placeholder(name)}(\s+AS\s+Array\()"
    )


def _is_id_list(value: Any) -> bool:
    return (
        isinstance(value, tuple | list)
        and len(value) > EXTERNAL_IDS_MIN
        and all(isinstance(item, str) for item in value)
    )


def table_name(param: str) -> str:
    """The external table a parameter's ids travel in."""
    return f"{TABLE_PREFIX}{_NAME.sub('_', param)}"


def _table(name: str, values) -> dict[str, Any]:
    return {
        "name": name,
        "structure": [(ID_COLUMN, "String")],
        "data": [{ID_COLUMN: item} for item in values],
    }


def _is_read(query: str) -> bool:
    """One read statement (SELECT, WITH … SELECT, EXPLAIN). A mutation runs
    in the background, after its statement's external tables are gone, so
    it always keeps its literals."""
    from tracer.services.clickhouse.server_readonly import ensure_read_statement

    try:
        ensure_read_statement(query)
    except RuntimeError:
        return False
    return True


def externalize_id_sets(
    query: str, params: Any
) -> tuple[str, Any, list[dict[str, Any]]]:
    """``(query, params, external_tables)``: in a read statement, each large
    id list used only as an ``IN`` operand (a tuple) or an ``arrayJoin``
    array (a list) moves out of ``params`` into an external table, and its
    placeholder reads that table. With none, the query and params come back
    as they were and the table list is empty."""
    # An INSERT's rows (a list) are data, not bound parameters.
    if not params or not isinstance(params, dict):
        return query, params, []
    if not any(_is_id_list(value) for value in params.values()):
        return query, params, []
    if not _is_read(query):
        return query, params, []
    tables: list[dict[str, Any]] = []
    rest = params
    for name, value in params.items():
        if not _is_id_list(value):
            continue
        uses = len(re.findall(_placeholder(name), query))
        operand, joined = _in_operand(name), _joined_array(name)
        if isinstance(value, tuple):
            shaped = len(operand.findall(query))
        else:
            shaped = len(joined.findall(query))
        if uses and shaped != uses:
            continue
        if rest is params:
            rest = dict(params)
        rest.pop(name)
        if not uses:
            continue
        table = table_name(name)
        if isinstance(value, tuple):
            query = operand.sub(f"IN (SELECT {ID_COLUMN} FROM {table})", query)
            tables.append(_table(table, dict.fromkeys(value)))
        else:
            query = joined.sub(
                rf"arrayJoin(CAST((SELECT groupArray({ID_COLUMN}) FROM {table})\1",
                query,
            )
            tables.append(_table(table, value))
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
