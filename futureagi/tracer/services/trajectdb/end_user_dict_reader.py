"""Names of end users, from ``curated_end_users``.

A span holds only the user's id. Ids are looked up through
``end_user_id_remap`` first: a migrated user has old ids and a new one, and one
row. A failed read raises; it never looks like an unknown user.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from tracer.services.trajectdb.span_reader import (
    USER_REMAP,
    TrajectDbSpanReader,
    batches,
    get_reader,
)

_ANY_TYPE: Any = object()
_BATCH = 2000


def _reader(timeout_ms: int | None) -> TrajectDbSpanReader:
    if timeout_ms is not None and timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")
    reader = get_reader()
    reader.timeout_ms = timeout_ms
    return reader


def _user_rows(
    reader: TrajectDbSpanReader,
    end_user_ids: Iterable[object],
    project_ids: Iterable[object] | None,
) -> dict[str, tuple[Any, ...] | None]:
    """``{id asked for: (user_id, type, hash)}``, None for an unknown one."""
    askers, _ = reader.resolve_ids(USER_REMAP, end_user_ids)
    projects = sorted({str(value) for value in project_ids or () if value})
    found: dict[str, tuple[Any, ...]] = {}
    for batch in batches(list(askers), _BATCH):
        params: dict[str, Any] = {"ids": batch}
        scope = ""
        if projects:
            scope = " AND project_id IN {projects:Array(String)}"
            params["projects"] = projects
        for end_user_id, *fields in reader.query(
            "SELECT end_user_id, user_id, user_id_type, user_id_hash "
            "FROM curated_end_users WHERE end_user_id IN {ids:Array(String)}"
            f"{scope} AND is_deleted = 0",
            params,
        ):
            found[str(end_user_id)] = tuple(fields)
    return {
        caller: found.get(survivor)
        for survivor, callers in askers.items()
        for caller in callers
    }


def resolve_user_ids(
    end_user_ids: Iterable[object], *, project_ids: Iterable[object] | None = None
) -> dict[str, str | None]:
    """``{end_user_id: user_id}``, None for an unknown one. Without
    ``project_ids`` the ids may belong to any project."""
    ids = {str(value) for value in end_user_ids if value}
    if not ids:
        return {}
    rows = _user_rows(_reader(None), ids, project_ids)
    return {key: row[0] if row else None for key, row in rows.items()}


def resolve_end_user_fields(
    end_user_ids: Iterable[object],
    *,
    timeout_ms: int | None = None,
    project_ids: Iterable[object] | None = None,
) -> dict[str, dict[str, str | None]]:
    """``{end_user_id: {user_id, user_id_type, user_id_hash}}``. An unknown user
    has None for each, and so has a field that was never set."""
    ids = {str(value) for value in end_user_ids if value}
    if not ids:
        return {}
    rows = _user_rows(_reader(timeout_ms), ids, project_ids)
    names = ("user_id", "user_id_type", "user_id_hash")
    return {
        key: {name: value or None for name, value in zip(names, row, strict=True)}
        if row
        else dict.fromkeys(names)
        for key, row in rows.items()
    }


def resolve_end_user_ids_by_user_id(
    user_id: object,
    *,
    project_id: object | None = None,
    organization_id: object | None = None,
    user_id_type: object | None = _ANY_TYPE,
    timeout_ms: int | None = None,
) -> list[str]:
    """The end user ids that carry this ``user_id``, of every type unless one is
    given; None and ``""`` are the type of a user without one.

    ``project_id`` or ``organization_id`` is required: the same name exists in
    other tenants. A migrated user's ids are the one of its row; spans under its
    other ids are found through ``TrajectDbSpanReader.resolve_ids``.
    """
    if project_id is None and organization_id is None:
        raise ValueError("a user lookup needs project_id or organization_id")
    if user_id is None or str(user_id) == "":
        return []
    where = ["user_id = {user_id:String}", "is_deleted = 0"]
    params = {"user_id": str(user_id)}
    for column, value in (("project_id", project_id), ("org_id", organization_id)):
        if value is not None:
            where.append(f"{column} = {{{column}:String}}")
            params[column] = str(value)
    if user_id_type is not _ANY_TYPE:
        where.append("ifNull(user_id_type, '') = {user_type:String}")
        params["user_type"] = str(user_id_type or "")
    rows = _reader(timeout_ms).query(
        "SELECT DISTINCT end_user_id FROM curated_end_users "
        f"WHERE {' AND '.join(where)}",  # noqa: S608 - fixed SQL
        params,
    )
    return sorted(str(row[0]) for row in rows if row[0])


__all__ = [
    "resolve_end_user_fields",
    "resolve_end_user_ids_by_user_id",
    "resolve_user_ids",
]
