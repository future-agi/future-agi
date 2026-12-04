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
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        yield connection
    finally:
        connection.close()


def quoted(name: str) -> str:
    """A name read from a world file as a quoted SQLite identifier."""
    return '"' + name.replace('"', '""') + '"'


def table_names(connection: sqlite3.Connection, *, virtual: bool = True) -> list[str]:
    """The file's own tables, from SQLite's schema table (a table or view in the file
    cannot take its name), leaving out SQLite's internal ``sqlite_%`` tables."""
    query = (
        "SELECT name FROM sqlite_schema "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    )
    if not virtual:
        query += " AND sql NOT LIKE 'CREATE VIRTUAL TABLE %'"
    return [name for (name,) in connection.execute(query + " ORDER BY name")]


def table_columns(connection: sqlite3.Connection, name: str) -> list[tuple]:
    """``PRAGMA table_info`` rows for a table. A PRAGMA statement, unlike the
    pragma_table_info() function, cannot be shadowed by a table or view of that name
    in the file, so the name is quoted into it rather than bound."""
    return connection.execute(f"PRAGMA table_info({quoted(name)})").fetchall()
