"""Write end users and sessions to ``curated_end_users`` and
``curated_trace_sessions``.

Spans carry only the ids, which are computed from the names
(``deterministic_id``) and cannot be turned back, so these rows are where the
names are. ``version`` is epoch nanoseconds: a date written as text into that
column is accepted and beats every number.
"""

from __future__ import annotations

import dataclasses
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
    first_seen: datetime | None = None


@dataclass(frozen=True)
class CuratedSession:
    """A session as a span names it. ``trace_session_id`` is
    ``deterministic_trace_session_id`` of the project and the name."""

    project_id: uuid.UUID
    trace_session_id: uuid.UUID
    external_session_id: str
    first_seen: datetime | None = None


_LOOKUP_BATCH = 500


def _normalize_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return None


def _earlier(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a <= b else b


def _clamped_first_seen(earliest: datetime | None, now: datetime) -> datetime:
    if earliest is None or earliest > now:
        return now
    return earliest


def _metadata_text(value: Any) -> str:
    if value is None:
        return "{}"
    return value if isinstance(value, str) else json_text(value)


def end_user_carries_hash(user_id_hash: Any) -> bool:
    return (user_id_hash or "") != ""


def end_user_carries_metadata(metadata: Any) -> bool:
    return _metadata_text(metadata) not in ("", "{}")


def end_user_row(
    user: CuratedEndUser,
    *,
    version_ns: int,
    first_seen: datetime | None = None,
    force_version: bool = False,
    force_version_zero: bool = False,
) -> dict[str, Any]:
    """A row without a hash or metadata gets version 0: it creates the user but
    never replaces a stored row, whose values the span did not repeat."""
    carries = (
        not force_version_zero
        and (
            force_version
            or end_user_carries_hash(user.user_id_hash)
            or end_user_carries_metadata(user.metadata)
        )
    )
    now_dt = datetime.now(UTC)
    seen = _clamped_first_seen(
        _normalize_dt(first_seen) or _normalize_dt(user.first_seen), now_dt
    )
    return {
        "project_id": str(user.project_id),
        "org_id": str(user.organization_id),
        "end_user_id": str(user.end_user_id),
        "user_id": str(user.user_id or ""),
        "user_id_type": user.user_id_type or "",
        "user_id_hash": str(user.user_id_hash or ""),
        "metadata": _metadata_text(user.metadata),
        "first_seen": datetime_text(seen),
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
    now_dt = datetime.now(UTC)
    seen = _clamped_first_seen(
        _normalize_dt(first_seen) or _normalize_dt(session.first_seen), now_dt
    )
    return {
        "project_id": str(session.project_id),
        "trace_session_id": str(session.trace_session_id),
        "external_session_id": str(session.external_session_id or ""),
        "first_seen": datetime_text(seen),
        "version": version_ns,
        "is_deleted": int(deleted),
    }


def _dedup_end_users(users: Iterable[CuratedEndUser | None]) -> list[CuratedEndUser]:
    deduped: list[CuratedEndUser] = []
    index: dict[str, int] = {}
    for user in users:
        if user is None:
            continue
        key = str(user.end_user_id)
        if key not in index:
            index[key] = len(deduped)
            deduped.append(user)
            continue
        prev = deduped[index[key]]
        changes: dict[str, Any] = {}
        if end_user_carries_hash(user.user_id_hash):
            changes["user_id_hash"] = user.user_id_hash
        if end_user_carries_metadata(user.metadata):
            changes["metadata"] = user.metadata
        earliest = _earlier(
            _normalize_dt(prev.first_seen), _normalize_dt(user.first_seen)
        )
        if earliest != prev.first_seen:
            changes["first_seen"] = earliest
        if changes:
            deduped[index[key]] = dataclasses.replace(prev, **changes)
    return deduped


def _dedup_sessions(sessions: Iterable[CuratedSession | None]) -> list[CuratedSession]:
    deduped: list[CuratedSession] = []
    index: dict[str, int] = {}
    for session in sessions:
        if session is None:
            continue
        key = str(session.trace_session_id)
        if key not in index:
            index[key] = len(deduped)
            deduped.append(session)
            continue
        prev = deduped[index[key]]
        earliest = _earlier(
            _normalize_dt(prev.first_seen), _normalize_dt(session.first_seen)
        )
        if earliest != prev.first_seen:
            deduped[index[key]] = dataclasses.replace(prev, first_seen=earliest)
    return deduped


def _stored_dimensions(
    client: Any,
    table: str,
    id_column: str,
    ids: list[str],
    *,
    with_user_fields: bool = False,
    timeout_seconds: float | None = None,
) -> dict[str, dict[str, Any]]:
    if not ids or not hasattr(client, "query"):
        return {}
    extra = ", user_id_hash AS hash, metadata AS traits" if with_user_fields else ""
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), _LOOKUP_BATCH):
        chunk = ids[start : start + _LOOKUP_BATCH]
        # Let TrajectDbError escape unchanged. In particular, do not return
        # the rows collected from earlier pages and let the caller insert them
        # as if the lookup had succeeded.
        result = client.query(
            f"SELECT {id_column} AS id, toString(first_seen) AS seen, "  # noqa: S608
            f"is_deleted AS deleted{extra} "
            f"FROM {table} FINAL WHERE {id_column} IN {{ids:Array(String)}}",
            {"ids": chunk},
            timeout_seconds=timeout_seconds,
        )
        for row in result.as_dicts():
            seen = _normalize_dt(row.get("seen"))
            if seen is None:
                raise TrajectDbError(
                    f"invalid first_seen returned for {table} {row.get('id', '')}"
                )
            found[str(row["id"])] = {
                "first_seen": seen,
                "deleted": bool(int(row.get("deleted") or 0)),
                "user_id_hash": str(row.get("hash") or ""),
                "metadata": row.get("traits") or "{}",
            }
    return found


def write_dimensions(
    end_users: Iterable[CuratedEndUser | None] | None = None,
    sessions: Iterable[CuratedSession | None] | None = None,
    *,
    client: TrajectDbClient | None = None,
    timeout_seconds: float | None = None,
) -> int:
    """Write the rows and return how many. Raises ``TrajectDbError``."""
    deduped_users = _dedup_end_users(end_users or ())
    deduped_sessions = _dedup_sessions(sessions or ())
    if not deduped_users and not deduped_sessions:
        return 0
    now = time.time_ns()
    now_dt = datetime.now(UTC)
    client = client or get_trajectdb_client()
    user_rows: list[dict[str, Any]] = []
    if deduped_users:
        stored_users = _stored_dimensions(
            client,
            "curated_end_users",
            "end_user_id",
            [str(u.end_user_id) for u in deduped_users],
            with_user_fields=True,
            timeout_seconds=timeout_seconds,
        )
        for u in deduped_users:
            own = _clamped_first_seen(_normalize_dt(u.first_seen), now_dt)
            known = stored_users.get(str(u.end_user_id))
            force_version = False
            force_version_zero = False
            if known and not known["deleted"]:
                carries_hash = end_user_carries_hash(u.user_id_hash)
                carries_metadata = end_user_carries_metadata(u.metadata)
                # Every missing field is merged from the current live row. A
                # partial update therefore never blanks the other field.
                if not carries_hash:
                    u = dataclasses.replace(u, user_id_hash=known["user_id_hash"])
                if not carries_metadata:
                    u = dataclasses.replace(u, metadata=known["metadata"])
                if (
                    own < known["first_seen"]
                    and not carries_hash
                    and not carries_metadata
                ):
                    force_version = True
                elif not carries_hash and not carries_metadata:
                    # Preserve the existing bare-span contract. The merged
                    # output contains the stored fields for replay safety, but
                    # version zero cannot replace the current row.
                    force_version_zero = True
                seen = _earlier(own, known["first_seen"])
            else:
                seen = own
            user_rows.append(
                end_user_row(
                    u,
                    version_ns=now,
                    first_seen=seen,
                    force_version=force_version,
                    force_version_zero=force_version_zero,
                )
            )
    session_rows: list[dict[str, Any]] = []
    if deduped_sessions:
        stored_sessions = _stored_dimensions(
            client,
            "curated_trace_sessions",
            "trace_session_id",
            [str(s.trace_session_id) for s in deduped_sessions],
            timeout_seconds=timeout_seconds,
        )
        for s in deduped_sessions:
            own = _clamped_first_seen(_normalize_dt(s.first_seen), now_dt)
            known = stored_sessions.get(str(s.trace_session_id))
            seen = (
                _earlier(own, known["first_seen"])
                if known and not known["deleted"]
                else own
            )
            session_rows.append(session_row(s, version_ns=now, first_seen=seen))
    written = 0
    for table, rows in (
        ("curated_end_users", user_rows),
        ("curated_trace_sessions", session_rows),
    ):
        if rows:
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
