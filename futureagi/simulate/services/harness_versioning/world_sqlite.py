"""Read a world's SQLite file as untrusted data: read-only, with no side files and no
schema-run functions, whatever its tables are named."""

from __future__ import annotations

import sqlite3
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def open_world(path: str) -> Iterator[sqlite3.Connection]:
    """The SQLite file at ``path``, opened as written: no journal files beside it, no
    writes, and no function or virtual table called from its views or triggers."""
    connection = sqlite3.connect(
        "file:" + urllib.parse.quote(path) + "?mode=ro&immutable=1", uri=True
    )
    try:
        yield harden(connection)
    finally:
        connection.close()


def harden(connection: sqlite3.Connection) -> sqlite3.Connection:
    """``connection`` set to make no writes and call no function or virtual table from
    the file's views or triggers; for a world already open, such as one loaded into
    memory."""
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA query_only=ON")
    return connection


def quoted(name: object) -> str:
    """A name read from a world file as a quoted SQLite identifier (a crafted file can
    hold a non-text name, which is quoted as its text form)."""
    return '"' + str(name).replace('"', '""') + '"'


def table_names(connection: sqlite3.Connection, *, virtual: bool = True) -> list[str]:
    """The file's own tables, leaving out SQLite's internal ``sqlite_%`` tables.

    With ``virtual`` (the default) they come from SQLite's schema table, which a
    table or view in the file cannot take the name of. Without it, only ordinary
    tables are listed, from the ``PRAGMA table_list`` statement (a statement, so no
    file object can shadow it): virtual tables and the shadow tables a full-text or
    R-Tree index keeps behind them are left out.
    """
    if not virtual:
        rows = connection.execute("PRAGMA table_list").fetchall()
        return sorted(
            name
            for schema, name, kind, *_ in rows
            if schema == "main"
            and kind == "table"
            and not str(name).startswith("sqlite_")
        )
    query = (
        "SELECT name FROM sqlite_schema "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return [name for (name,) in connection.execute(query)]


def table_columns(connection: sqlite3.Connection, name: str) -> list[tuple]:
    """``PRAGMA table_info`` rows for a table. A PRAGMA statement, unlike the
    pragma_table_info() function, cannot be shadowed by a table or view of that name
    in the file, so the name is quoted into it rather than bound."""
    return connection.execute(f"PRAGMA table_info({quoted(name)})").fetchall()


def table_indexes(connection: sqlite3.Connection, name: str) -> list[tuple]:
    """``PRAGMA index_list`` rows for a table, as a statement for the same reason as
    :func:`table_columns`."""
    return connection.execute(f"PRAGMA index_list({quoted(name)})").fetchall()


def index_columns(connection: sqlite3.Connection, name: str) -> list[tuple]:
    """``PRAGMA index_info`` rows for an index, as a statement for the same reason as
    :func:`table_columns`."""
    return connection.execute(f"PRAGMA index_info({quoted(name)})").fetchall()
