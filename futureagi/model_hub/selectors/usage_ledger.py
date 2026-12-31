"""The usage ledger (``APICallLog``) as TrajectDB holds it.

``trajectdb pg-mirror`` keeps one row per Postgres row in ``USAGE_TABLE``: its newest
version, and none for a row that was deleted. A row the application soft-deleted is an
ordinary row with ``deleted`` set. Ids, JSON and timestamps are text there.
"""

from __future__ import annotations

from typing import Any, Final

from tracer.services.trajectdb import is_read_budget_error
from tracer.services.trajectdb.consistency import USAGE_TABLE as _POSTGRES_TABLE
from tracer.services.trajectdb.consistency import mirror_target

USAGE_TABLE: Final = mirror_target(_POSTGRES_TABLE)

CREATED_NS: Final = (
    "toUnixTimestamp64Nano(parseDateTime64BestEffortOrNull(created_at, 6))"
)

# ``config`` has existed in two encodings: a JSON object, and a JSON string that
# contains that object. A string is only read as a member of something.
CONFIG_JSON: Final = (
    "if(JSONType(config) = 'String', "
    "JSONExtractString(concat('{\"v\":', config, '}'), 'v'), config)"
)


_MEMORY_LIMIT_CODE = 241


def is_ledger_budget_error(error: BaseException) -> bool:
    """Whether a read ran out of time, or of the memory one statement may use."""
    return (
        is_read_budget_error(error)
        or getattr(error, "code", None) == _MEMORY_LIMIT_CODE
    )


def ledger_scope(
    *,
    organization_id: str,
    workspace_id: str | None,
    include_unassigned: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Live ledger rows of an organization, or of one workspace in it.

    ``include_unassigned`` adds the rows without a workspace, which belong to the
    organization's default one.
    """
    predicates = [
        "organization_id = {organization_id:String}",
        "NOT ifNull(deleted, false)",
    ]
    params: dict[str, Any] = {"organization_id": organization_id}
    if workspace_id is not None:
        params["workspace_id"] = workspace_id
        predicates.append(
            "(workspace_id = {workspace_id:String} OR ifNull(workspace_id, '') = '')"
            if include_unassigned
            else "workspace_id = {workspace_id:String}"
        )
    return predicates, params


__all__ = [
    "CONFIG_JSON",
    "CREATED_NS",
    "USAGE_TABLE",
    "is_ledger_budget_error",
    "ledger_scope",
]
