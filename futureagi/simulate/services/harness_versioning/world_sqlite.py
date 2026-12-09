"""Read SQLite world files without writes or side files, with trusted schema off.

Schema expressions may use functions SQLite marks innocuous.
"""

from __future__ import annotations

import sqlite3
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def open_world(path: str) -> Iterator[sqlite3.Connection]:
    """Open an immutable, read-only world file with trusted schema disabled."""
    connection = sqlite3.connect(
        "file:" + urllib.parse.quote(path) + "?mode=ro&immutable=1", uri=True
    )
    try:
        yield harden(connection)
    finally:
        connection.close()


def harden(connection: sqlite3.Connection) -> sqlite3.Connection:
    """Bound value size and table width, reject writes and restrict schema functions."""
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024)
    connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 64)
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA query_only=ON")
    return connection


class UnquotableNameError(sqlite3.DatabaseError):
    """A name read from a world file holds a NUL character. SQL text ends at a NUL, so
    no statement can name it, and the file reads as malformed."""


def quoted(name: object) -> str:
    """A name read from a world file as a quoted SQLite identifier (a crafted file can
    hold a non-text name, which is quoted as its text form). A name holding a NUL
    character raises :class:`UnquotableNameError`."""
    text = str(name)
    if "\x00" in text:
        # The name stays out of the message: it is the file's own text.
        raise UnquotableNameError("a name in the world file holds a NUL character")
    return '"' + text.replace('"', '""') + '"'


def table_names(connection: sqlite3.Connection, *, virtual: bool = True) -> list[str]:
    """List world tables in name order, optionally omitting virtual and shadow tables.

    Both modes preserve the release reader's SQL LIKE rule: ``sqlite`` alone is
    visible, but ``sqlite`` followed by any character (such as ``SqliteX``) is not.
    """
    query = (
        "SELECT name FROM sqlite_schema "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    names = [name for (name,) in connection.execute(query)]
    if virtual:
        return names
    # A PRAGMA statement cannot be shadowed by a table or view in the world.
    ordinary = {
        name
        for schema, name, kind, *_ in connection.execute("PRAGMA table_list")
        if schema == "main" and kind == "table"
    }
    return [name for name in names if name in ordinary]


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
