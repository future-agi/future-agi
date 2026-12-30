"""Write end users and sessions to ``curated_end_users`` and
``curated_trace_sessions``.

Spans carry only the ids, which are computed from the names
(``deterministic_id``) and cannot be turned back, so these rows are where the
names are. ``version`` is epoch nanoseconds: a date written as text into that
column is accepted and beats every number.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.params import datetime_text
from tracer.services.trajectdb.writers.adapter import json_text

if TYPE_CHECKING:
    from tracer.services.trajectdb.client import TrajectDbClient

logger = structlog.get_logger(__name__)

REQUEST_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class CuratedEndUser:
    """An end user as a span names it.

    ``end_user_id`` is ``deterministic_end_user_id`` of the other fields, so
    ``user_id_type`` must be the normalized value that went into it.
    """

    project_id: uuid.UUID
    end_user_id: uuid.UUID
    organization_id: Any
    user_id: str
    user_id_type: str | None = None
    user_id_hash: str | None = None
    metadata: Any = None


@dataclass(frozen=True)
class CuratedSession:
    """A session as a span names it. ``trace_session_id`` is
    ``deterministic_trace_session_id`` of the project and the name."""

    project_id: uuid.UUID
    trace_session_id: uuid.UUID
    external_session_id: str


def _metadata_text(value: Any) -> str:
    if value is None:
        return "{}"
    return value if isinstance(value, str) else json_text(value)


def end_user_carries_hash(user_id_hash: Any) -> bool:
    return (user_id_hash or "") != ""


def end_user_carries_metadata(metadata: Any) -> bool:
    return _metadata_text(metadata) not in ("", "{}")


def end_user_row(
    user: CuratedEndUser, *, version_ns: int, first_seen: datetime | None = None
) -> dict[str, Any]:
    """A row without a hash or metadata gets version 0: it creates the user but
    never replaces a stored row, whose values the span did not repeat."""
    # TODO: a later span with only one of hash and metadata still blanks the
    # other; see the strict xfail in test_end_users_keep_hash_metadata.py.
    carries = end_user_carries_hash(user.user_id_hash) or end_user_carries_metadata(
        user.metadata
    )
    return {
        "project_id": str(user.project_id),
        "org_id": str(user.organization_id),
        "end_user_id": str(user.end_user_id),
        "user_id": str(user.user_id or ""),
        "user_id_type": user.user_id_type or "",
        "user_id_hash": str(user.user_id_hash or ""),
        "metadata": _metadata_text(user.metadata),
        "first_seen": datetime_text(first_seen or datetime.now(UTC)),
        "version": version_ns if carries else 0,
        "is_deleted": 0,
    }


def session_row(
    session: CuratedSession,
    *,
    version_ns: int,
    first_seen: datetime | None = None,
    deleted: bool = False,
) -> dict[str, Any]:
    return {
        "project_id": str(session.project_id),
        "trace_session_id": str(session.trace_session_id),
        "external_session_id": str(session.external_session_id or ""),
        "first_seen": datetime_text(first_seen or datetime.now(UTC)),
        "version": version_ns,
        "is_deleted": int(deleted),
    }


def write_dimensions(
    end_users: Iterable[CuratedEndUser | None] | None = None,
    sessions: Iterable[CuratedSession | None] | None = None,
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Write the rows and return how many. Raises ``TrajectDbError``."""
    now = time.time_ns()
    batches = (
        (
            "curated_end_users",
            [end_user_row(u, version_ns=now) for u in end_users or () if u],
        ),
        (
            "curated_trace_sessions",
            [session_row(s, version_ns=now) for s in sessions or () if s],
        ),
    )
    written = 0
    for table, rows in batches:
        if rows:
            client = client or get_trajectdb_client()
            written += client.insert_rows(table, rows, timeout_seconds=timeout_seconds)
    return written


def store_dimensions(
    end_users: Iterable[CuratedEndUser | None] | None = None,
    sessions: Iterable[CuratedSession | None] | None = None,
) -> bool:
    """``write_dimensions`` after a commit; a failure is logged, not raised.

    No job is queued, because its arguments would hold user ids. The next span
    of the user or session writes the row again, and the stored spans keep the
    names in their ``user.id`` and ``session.id`` attributes.
    """
    end_users, sessions = list(end_users or ()), list(sessions or ())
    try:
        write_dimensions(end_users, sessions, timeout_seconds=REQUEST_TIMEOUT_SECONDS)
        return True
    except TrajectDbError as error:
        logger.error(
            "trajectdb_dimensions_not_stored",
            n_end_users=len(end_users),
            n_sessions=len(sessions),
            error_type=type(error).__name__,
        )
        return False


def store_dimensions_on_commit(
    end_users: Iterable[CuratedEndUser | None] | None = None,
    sessions: Iterable[CuratedSession | None] | None = None,
) -> None:
    """``store_dimensions`` once the caller's transaction commits."""
    from django.db import transaction

    users = [user for user in end_users or () if user]
    named = [session for session in sessions or () if session]
    if users or named:
        transaction.on_commit(lambda: store_dimensions(users, named))


__all__ = [
    "CuratedEndUser",
    "CuratedSession",
    "end_user_carries_hash",
    "end_user_carries_metadata",
    "end_user_row",
    "session_row",
    "store_dimensions",
    "store_dimensions_on_commit",
    "write_dimensions",
]
