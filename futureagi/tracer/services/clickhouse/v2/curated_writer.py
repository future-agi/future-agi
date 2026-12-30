"""What ``views/trace_session.py`` still takes from here, on TrajectDB.

Nothing here writes to ClickHouse. The view marks a deleted session by
inserting a row through a client; ``_SessionRows`` takes that insert to
``curated_trace_sessions``. Goes once the view calls
``writers.dimensions.session_row(..., deleted=True)`` itself.
"""

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.params import datetime_text
from tracer.services.trajectdb.writers.adapter import as_utc, epoch_ns

_TRACE_SESSION_COLUMNS = (
    "project_id",
    "trace_session_id",
    "external_session_id",
    "first_seen",
    "version",
    "is_deleted",
)


class _SessionRows:
    def insert(self, table, rows, column_names) -> None:
        if table != "trace_sessions":
            raise ValueError(f"no TrajectDB table for {table!r}")
        converted = []
        for values in rows:
            row = dict(zip(column_names, values, strict=True))
            row["first_seen"] = datetime_text(as_utc(row["first_seen"]))
            row["version"] = epoch_ns(as_utc(row["version"]))
            converted.append(row)
        get_trajectdb_client().insert_rows("curated_trace_sessions", converted)


def _get_client() -> _SessionRows:
    return _SessionRows()


def _reset_client() -> None:
    """The TrajectDB client recovers by itself."""


__all__ = ["_TRACE_SESSION_COLUMNS", "_get_client", "_reset_client"]
