"""One user or session under several ids.

The ClickHouse migration merged end users and sessions. A span keeps the id it
was written with, so the spans of one user can hold several.
``end_user_id_remap`` and ``trace_session_id_remap`` name the old ids and the
new one of each group, and the smallest old id stands for all of it.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

USER_REMAP: Final = "end_user_id_remap"
SESSION_REMAP: Final = "trace_session_id_remap"
NIL_ID: Final = "00000000-0000-0000-0000-000000000000"


def stored_id(value: Any) -> str:
    """An id as the writers store it."""
    text = str(value).strip()
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def has_id_sql(column: str) -> str:
    """Two comparisons: ``NOT IN`` and ``ifNull`` would read every span whole."""
    return f"{column} != '' AND {column} != '{NIL_ID}'"


def is_no_id_sql(column: str) -> str:
    return f"{column} IS NULL OR {column} = '' OR {column} = '{NIL_ID}'"


def survivor_map_sql(table: str, project: str) -> str:
    """``any_id`` and the ``survivor`` of every merged id of the projects that
    ``project`` selects. A row older than the column has no project."""
    return f"""(
        SELECT any_id, min(first_id) AS survivor FROM (
            SELECT arrayJoin(arrayConcat(groupArray(old_id), [new_id])) AS any_id,
                min(old_id) AS first_id
            FROM {table} WHERE {project} OR project_id = '' GROUP BY new_id
        ) AS merged_ids
        GROUP BY any_id
    )"""  # noqa: S608 - fixed SQL


def every_id_sql(table: str, ids: str) -> str:
    """Every id of the users (sessions) with one of ``ids``, a bound array or a
    subquery of the one column ``asked_id``. The server does not refuse another
    name: it finds nothing."""
    asked = f"(SELECT arrayJoin({ids}) AS asked_id)" if ids.startswith("{") else ids
    return f"""(
        SELECT asked_id FROM {asked} AS asked
        UNION ALL SELECT new_id AS asked_id FROM {table} WHERE old_id IN {ids}
        UNION ALL SELECT old_id AS asked_id FROM {table} WHERE new_id IN (
            SELECT new_id FROM {table} WHERE old_id IN {ids} OR new_id IN {ids})
    )"""  # noqa: S608 - fixed SQL


def ids_of_users_sql(asked: str | None, named: str = "1 = 0") -> str:
    """Every id of the users whose id or name is in the bound array ``asked``,
    or whose name meets ``named``, a condition on ``user_id``."""
    names = "SELECT end_user_id AS asked_id FROM curated_end_users WHERE "
    if asked is None:
        return every_id_sql(USER_REMAP, f"({names}{named})")
    return every_id_sql(
        USER_REMAP,
        f"(SELECT arrayJoin({asked}) AS asked_id UNION ALL {names}user_id IN {asked})",
    )


__all__ = [
    "NIL_ID",
    "SESSION_REMAP",
    "USER_REMAP",
    "every_id_sql",
    "has_id_sql",
    "ids_of_users_sql",
    "is_no_id_sql",
    "stored_id",
    "survivor_map_sql",
]
