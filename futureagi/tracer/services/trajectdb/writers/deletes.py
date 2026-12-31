"""Erase spans and traces, and answer what was erased.

A deleted trace leaves nothing in ``spans``: TrajectDB hides a deleted row from
every read, so no query can find it there again. What must be known afterwards
is written to ``deleted_traces`` first, one row per trace and session it was
part of. The table is append-only. The collector asks it before it stores a
late span of a deleted trace, and the cascade in Postgres asks it which traces
a deleted session had.

``PURGE TRACE`` takes a trace id and nothing else, so it also erases what
another project stored under that id. Trace ids are chosen by the sender. It is
used only for an id that no other project holds; a shared one is deleted with a
statement that names the project. TrajectDB 1.14.2 cannot delete ``scores`` of
one project only, so those of a shared id stay.

The tags people saved on a deleted trace and on its spans (``saved_tags``) go
with it. So does the copy of its texts in ``span_search_index``, with every way
to erase a span here.

What the spans of a trace named of a simulation call
(``simulation_recording_provenance``) goes with the whole trace only
(``delete_traces``). ``clear_traces`` and ``delete_spans`` keep it: the trace
stays, or is written again, perhaps without the name.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.params import datetime_text
from tracer.services.trajectdb.writers.adapter import (
    SEARCH_INDEX_TABLE,
    epoch_ns,
    trace_key,
)

if TYPE_CHECKING:
    from tracer.services.trajectdb.client import TrajectDbClient

logger = structlog.get_logger(__name__)

REASON_DELETED = "deleted"
REASON_RETENTION = "retention"
_SESSION_PREFIX = "session:"

READ_TIMEOUT_MS = 10_000
# Traces per statement; the ids travel in it.
_TRACE_CHUNK = 500
# Traces per statement where each is named with its spans.
_INDEX_TRACES = 50
_UNKNOWN_TABLE = 60
_KEYS_PAGE = 5_000
_MAX_UINT64 = (1 << 64) - 1
# Traces per queued job, so its arguments stay a small payload.
_TASK_TRACES = 5_000
_QUEUE_TIMEOUT_SECONDS = 5


class SpansStillLive(RuntimeError):
    """Spans of deleted traces were still readable after the delete."""


def _trace_ids(trace_ids: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(trace_key(value) for value in trace_ids if value))


def _trace_forms(trace_ids: Iterable[str]) -> list[str]:
    """The ids, and each UUID's 32 digits. In ``spans`` the server finds a trace
    under either form; in a table of ours an id is only its text."""
    forms: dict[str, None] = {}
    for trace_id in trace_ids:
        forms[trace_id] = None
        if len(trace_id) == 36 and trace_id.count("-") == 4:
            forms[trace_id.replace("-", "")] = None
    return list(forms)


def _session_id(value: Any) -> str:
    """A stored session id, ``""`` for none. The all-zero id is none too: every
    span without a session can carry it."""
    text = str(value or "")
    return text if text.strip("0-") else ""


def _ids(values: Iterable[Any]) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values if value))


def _chunks(values: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


# -- reads -------------------------------------------------------------------


def _live_keys(
    client: TrajectDbClient,
    project_id: str,
    trace_ids: Sequence[str],
    timeout_ms: int,
) -> Iterator[tuple[str, str, str]]:
    """``(trace id, span id, session id)`` of each live span, in pages. The
    trace id is its ``trace_key``, whichever form the span holds."""
    after = ("", "")
    while True:
        rows = client.query(
            """
            SELECT trace_id, span_id, trace_session_id
            FROM spans
            WHERE project_id = {project_id:String}
              AND trace_id IN {trace_ids:Array(String)}
              AND (trace_id > {after_trace:String}
                   OR (trace_id = {after_trace:String}
                       AND span_id > {after_span:String}))
            ORDER BY trace_id, span_id
            LIMIT {page:UInt32}
            """,
            {
                "project_id": project_id,
                "trace_ids": list(trace_ids),
                "after_trace": after[0],
                "after_span": after[1],
                "page": _KEYS_PAGE,
            },
            timeout_seconds=timeout_ms / 1000,
        ).rows
        for trace_id, span_id, session_id in rows:
            yield trace_key(trace_id), str(span_id), _session_id(session_id)
        if len(rows) < _KEYS_PAGE:
            return
        after = (str(rows[-1][0]), str(rows[-1][1]))


def live_span_counts(
    project_id: Any,
    trace_ids: Iterable[Any],
    *,
    timeout_ms: int = READ_TIMEOUT_MS,
    client: TrajectDbClient | None = None,
) -> dict[str, int]:
    """``{trace id: live spans}`` of the project's traces. One with none (never
    stored, deleted, or of another project) is absent."""
    client = client or get_trajectdb_client()
    counts: dict[str, int] = {}
    for chunk in _chunks(_trace_ids(trace_ids), _TRACE_CHUNK):
        rows = client.query(
            """
            SELECT trace_id, count() AS n_spans
            FROM spans
            WHERE project_id = {project_id:String}
              AND trace_id IN {trace_ids:Array(String)}
            GROUP BY trace_id
            """,
            {"project_id": str(project_id), "trace_ids": list(chunk)},
            timeout_seconds=timeout_ms / 1000,
        ).rows
        for trace_id, n in rows:
            if n:
                key = trace_key(trace_id)
                counts[key] = counts.get(key, 0) + int(n)
    return counts


def _tombstones(
    client: TrajectDbClient,
    project_id: str,
    *,
    trace_ids: Sequence[str] = (),
    session_ids: Sequence[str] = (),
    after: str = "",
    limit: int | None = None,
) -> list[tuple[str, str]]:
    """``(trace id, session id or "")`` of traces a person deleted, by trace id
    or by session. What retention removed is not one of them."""
    if trace_ids:
        column, values = "trace_id", list(trace_ids)
    else:
        column = "source"
        values = [_SESSION_PREFIX + session_id for session_id in session_ids]
    if not values:
        return []
    bounded = "LIMIT {page:UInt32}" if limit is not None else ""
    rows = client.query(
        f"""
        SELECT DISTINCT trace_id, source
        FROM deleted_traces
        WHERE project_id = {{project_id:String}}
          AND reason != {{retention:String}}
          AND {column} IN {{ids:Array(String)}}
          AND trace_id > {{after:String}}
        ORDER BY trace_id, source
        {bounded}
        """,
        {
            "project_id": project_id,
            "retention": REASON_RETENTION,
            "ids": values,
            "after": after,
            **({"page": limit} if limit is not None else {}),
        },
        timeout_seconds=READ_TIMEOUT_MS / 1000,
    ).rows
    return [
        (
            str(trace_id),
            _session_id(source[len(_SESSION_PREFIX) :])
            if str(source).startswith(_SESSION_PREFIX)
            else "",
        )
        for trace_id, source in rows
    ]


def tombstoned_traces(
    identities: Iterable[tuple[Any, Any]],
    *,
    timeout_ms: int = READ_TIMEOUT_MS,
    client: TrajectDbClient | None = None,
) -> set[tuple[str, str]]:
    """Those of the ``(project, trace)`` pairs that were deleted, as ``(project
    id, trace_key)``. A span that arrives later must not be stored.

    This is the rule the collector has (``deletedTracesQuery``): whatever the
    reason, and also when a span of the trace is there again, or one that got
    through would let in every span after it. ``deleted_trace_ids`` answers a
    narrower question. Raises what the read raises, so a failed read is never
    taken for "not deleted".
    """
    by_project: dict[str, list[Any]] = {}
    for project_id, trace_id in identities:
        if project_id and trace_id:
            by_project.setdefault(str(project_id), []).append(trace_id)
    if not by_project:
        return set()
    client = client or get_trajectdb_client()
    found: set[tuple[str, str]] = set()
    for project_id, trace_ids in by_project.items():
        for chunk in _chunks(_trace_ids(trace_ids), _TRACE_CHUNK):
            rows = client.query(
                "SELECT DISTINCT trace_id FROM deleted_traces"
                " WHERE project_id = {project_id:String}"
                " AND trace_id IN {trace_ids:Array(String)}",
                {"project_id": project_id, "trace_ids": _trace_forms(chunk)},
                timeout_seconds=timeout_ms / 1000,
            ).rows
            found.update((project_id, trace_key(row[0])) for row in rows)
    return found


def deleted_trace_ids(
    project_id: Any,
    trace_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
) -> set[str]:
    """Those of ``trace_ids`` a person deleted and nobody stored again.

    For a producer that sends the same trace on every poll (a voice call): it
    must skip these. Raises what the read raises, so a failed read is never
    taken for "not deleted".
    """
    client = client or get_trajectdb_client()
    deleted: set[str] = set()
    for chunk in _chunks(_trace_ids(trace_ids), _TRACE_CHUNK):
        deleted |= {
            trace_id
            for trace_id, _ in _tombstones(client, str(project_id), trace_ids=chunk)
        }
    if not deleted:
        return set()
    return deleted - set(live_span_counts(project_id, deleted, client=client))


def session_ids_of_traces(
    project_id: Any,
    trace_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
) -> list[str]:
    """The sessions these traces are or, once deleted, were part of, sorted.
    The answer is the same before and after ``delete_traces``."""
    client = client or get_trajectdb_client()
    sessions: set[str] = set()
    for chunk in _chunks(_trace_ids(trace_ids), _TRACE_CHUNK):
        rows = client.query(
            """
            SELECT DISTINCT trace_session_id
            FROM spans
            WHERE project_id = {project_id:String}
              AND trace_id IN {trace_ids:Array(String)}
              AND trace_session_id != ''
            """,
            {"project_id": str(project_id), "trace_ids": list(chunk)},
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        sessions.update(_session_id(row[0]) for row in rows)
        sessions.update(
            session_id
            for _, session_id in _tombstones(client, str(project_id), trace_ids=chunk)
        )
    return sorted(sessions - {""})


def deleted_traces_of_sessions(
    project_id: Any,
    session_ids: Iterable[Any],
    *,
    after: str = "",
    limit: int,
    client: TrajectDbClient | None = None,
) -> list[str]:
    """Up to ``limit`` ids, in order from ``after``, of traces that were part of
    these sessions and were deleted. One with a live span is left out: it was
    stored again. A shorter answer means there are no more."""
    client = client or get_trajectdb_client()
    sessions = _ids(session_ids)
    found: list[str] = []
    while sessions and len(found) < limit:
        # A trace has one row per session it was in, so ask by rows.
        page = _tombstones(
            client, str(project_id), session_ids=sessions, after=after, limit=limit
        )
        if not page:
            break
        ids = list(dict.fromkeys(trace_id for trace_id, _ in page))
        live = live_span_counts(project_id, ids, client=client)
        found.extend(trace_id for trace_id in ids if trace_id not in live)
        after = ids[-1]
    return found[:limit]


def span_counts(
    project_id: Any,
    *,
    trace_ids: Iterable[Any] = (),
    session_ids: Iterable[Any] = (),
    client: TrajectDbClient | None = None,
) -> dict[str, tuple[int, int]]:
    """``{id: (spans, live spans)}`` of these traces, or of these sessions.

    A deleted trace counts as one span that is not live. An id with neither a
    live span nor a deleted trace is absent.
    """
    client = client or get_trajectdb_client()
    traces, sessions = _trace_ids(trace_ids), _ids(session_ids)
    live: dict[str, int] = {}
    gone: dict[str, int] = {}
    if traces:
        live = live_span_counts(project_id, traces, client=client)
        for chunk in _chunks(traces, _TRACE_CHUNK):
            deleted = _tombstones(client, str(project_id), trace_ids=chunk)
            gone.update({trace_id: 1 for trace_id, _ in deleted})
    else:
        for chunk in _chunks(sessions, _TRACE_CHUNK):
            rows = client.query(
                """
                SELECT trace_session_id, count() AS n_spans
                FROM spans
                WHERE project_id = {project_id:String}
                  AND trace_session_id IN {session_ids:Array(String)}
                GROUP BY trace_session_id
                """,
                {"project_id": str(project_id), "session_ids": list(chunk)},
                timeout_seconds=READ_TIMEOUT_MS / 1000,
            ).rows
            live.update((str(session_id), int(n)) for session_id, n in rows)
            for _, session_id in _tombstones(
                client, str(project_id), session_ids=chunk
            ):
                gone[session_id] = gone.get(session_id, 0) + 1
    return {
        unit: (live.get(unit, 0) + gone.get(unit, 0), live.get(unit, 0))
        for unit in live.keys() | gone.keys()
    }


def every_span_deleted(counts: Iterable[tuple[int, int]]) -> bool:
    """Whether a unit whose ids have these ``span_counts`` was deleted. False
    when there are none: retention leaves none behind either."""
    counts = list(counts)
    return bool(counts) and not any(live for _, live in counts)


# -- deletes -----------------------------------------------------------------


def _search_index_tombstone(
    project_id: str, trace_id: str, span_id: str, version: int
) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "trace_id": trace_id,
        "span_id": span_id,
        "start_ns": 0,
        "parent_span_id": "",
        "is_root": 0,
        "tags_text": "",
        "input_text": "",
        "output_text": "",
        "_version": version,
        "is_deleted": 1,
    }


def _delete_indexed(
    client: TrajectDbClient,
    where: str,
    params: dict[str, Any],
    *,
    timeout_seconds: float | None = None,
) -> None:
    """Tombstone the rows of ``span_search_index`` that meet ``where``.

    ``span_search_index`` is ``ReplacingMergeTree(_version, is_deleted)``:
    inserting ``is_deleted = 1`` rows with empty texts and a newer ``_version``
    hides them immediately across plain ``SELECT``, ``FINAL``, and text-index
    (``ILIKE``) reads without acquiring the table-wide ``DELETE`` rewrite lock.
    It runs on every call, also when no span was found, so a repeated call
    finishes this too. An older server without the table holds no copy.
    """
    read_timeout = (
        timeout_seconds if timeout_seconds is not None else READ_TIMEOUT_MS / 1000
    )
    after: tuple[str, str, str] | None = None
    while True:
        cursor = ""
        query_params: dict[str, Any] = {**params, "_tomb_page": _KEYS_PAGE}
        if after is not None:
            cursor = (
                " AND (project_id > {_tomb_after_project:String}"
                " OR (project_id = {_tomb_after_project:String}"
                " AND trace_id > {_tomb_after_trace:String})"
                " OR (project_id = {_tomb_after_project:String}"
                " AND trace_id = {_tomb_after_trace:String}"
                " AND span_id > {_tomb_after_span:String}))"
            )
            query_params |= {
                "_tomb_after_project": after[0],
                "_tomb_after_trace": after[1],
                "_tomb_after_span": after[2],
            }
        try:
            rows = client.query(
                f"SELECT project_id, trace_id, span_id, _version"
                f" FROM {SEARCH_INDEX_TABLE}"
                f" WHERE ({where}) AND is_deleted = 0{cursor}"
                f" ORDER BY project_id, trace_id, span_id"
                f" LIMIT {{_tomb_page:UInt32}}",
                query_params,
                timeout_seconds=read_timeout,
            ).rows
        except TrajectDbError as error:
            if error.code == _UNKNOWN_TABLE:
                return
            raise
        if not rows:
            return
        now = time.time_ns()
        versions: dict[tuple[str, str, str], int] = {}
        for project_id, trace_id, span_id, version in rows:
            key = (str(project_id), str(trace_id), str(span_id))
            candidate = min(max(int(version or 0) + 1, now), _MAX_UINT64)
            if candidate > versions.get(key, 0):
                versions[key] = candidate
        tombstones = [
            _search_index_tombstone(project_id, trace_id, span_id, version)
            for (project_id, trace_id, span_id), version in versions.items()
        ]
        client.insert_rows(
            SEARCH_INDEX_TABLE, tombstones, timeout_seconds=timeout_seconds
        )
        if len(rows) < _KEYS_PAGE:
            return
        last = rows[-1]
        after = (str(last[0]), str(last[1]), str(last[2]))


def _held_elsewhere(
    client: TrajectDbClient, project_id: str, trace_ids: Sequence[str]
) -> set[str]:
    """Those of ``trace_ids`` another project has spans or scores under.

    The server finds a trace id in any of its forms and answers with the one
    stored, so the answer is normalised: ``PURGE TRACE`` would erase the other
    project's spans under either form."""
    held: set[str] = set()
    for table in ("spans", "scores"):
        rows = client.query(
            f"""
            SELECT DISTINCT trace_id
            FROM {table}
            WHERE trace_id IN {{trace_ids:Array(String)}}
              AND project_id NOT IN ('', {{project_id:String}})
            """,
            {"project_id": project_id, "trace_ids": list(trace_ids)},
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        held.update(trace_key(row[0]) for row in rows)
    return held


def _scored(client: TrajectDbClient, trace_ids: Sequence[str]) -> set[str]:
    rows = client.query(
        "SELECT DISTINCT trace_id FROM scores"
        " WHERE trace_id IN {trace_ids:Array(String)}",
        {"trace_ids": list(trace_ids)},
        timeout_seconds=READ_TIMEOUT_MS / 1000,
    ).rows
    return {trace_key(row[0]) for row in rows}


def _delete_saved_tags(
    client: TrajectDbClient,
    project_id: str,
    trace_ids: Sequence[str],
    span_ids: Iterable[str],
) -> None:
    """Erase the tags people saved on these traces and on their spans. A tag is
    text a person typed, so it goes with what it was typed on.

    A span's tags are kept under its id alone: they stay when another trace of
    the project has a live span with that id.
    """

    def erase(entity_type: str, ids: Sequence[str]) -> None:
        if ids:
            client.command(
                "DELETE FROM saved_tags WHERE project_id = {project_id:String}"
                " AND entity_type = {entity_type:String}"
                " AND entity_id IN {ids:Array(String)}",
                {"project_id": project_id, "entity_type": entity_type, "ids": list(ids)},
            )

    erase("trace", _trace_forms(trace_ids))
    gone = set(trace_ids)
    for chunk in _chunks(_ids(span_ids), _KEYS_PAGE):
        # Few spans are tagged: ask which, rather than delete by every id.
        tagged = client.query(
            "SELECT DISTINCT entity_id FROM saved_tags"
            " WHERE project_id = {project_id:String} AND entity_type = 'span'"
            " AND entity_id IN {ids:Array(String)}",
            {"project_id": project_id, "ids": list(chunk)},
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        for ids in _chunks([str(row[0]) for row in tagged], _TRACE_CHUNK):
            holders = client.query(
                "SELECT DISTINCT span_id, trace_id FROM spans"
                " WHERE project_id = {project_id:String}"
                " AND span_id IN {ids:Array(String)}",
                {"project_id": project_id, "ids": list(ids)},
                timeout_seconds=READ_TIMEOUT_MS / 1000,
            ).rows
            kept = {str(span) for span, trace in holders if trace_key(trace) not in gone}
            erase("span", [span_id for span_id in ids if span_id not in kept])


def record_deleted_traces(
    project_id: Any,
    sessions_of: dict[str, set[str]],
    *,
    reason: str = REASON_DELETED,
    client: TrajectDbClient | None = None,
) -> int:
    """Append to ``deleted_traces``: one row per trace and session it was in."""
    client = client or get_trajectdb_client()
    now = datetime_text(datetime.now(UTC))
    return client.insert_rows(
        "deleted_traces",
        [
            {
                "project_id": str(project_id),
                "trace_id": trace_id,
                "deleted_at": now,
                "reason": reason,
                "source": _SESSION_PREFIX + session_id if session_id else "",
            }
            for trace_id, sessions in sessions_of.items()
            for session_id in sorted(sessions) or [""]
        ],
    )


def delete_traces(
    project_id: Any,
    trace_ids: Iterable[Any],
    *,
    reason: str = REASON_DELETED,
    collect: dict[str, set[str]] | None = None,
    client: TrajectDbClient | None = None,
) -> int:
    """Erase the project's spans of these traces and return how many there were.

    The ``deleted_traces`` rows go first, also for a trace with no span yet: a
    late one must not bring it back. ``collect`` receives ``{trace id: span
    ids}`` of every span found, for what points at a span by id.

    Raises when a read or write fails, or ``SpansStillLive``. Repeating the call
    finishes what is left.
    """
    client = client or get_trajectdb_client()
    project = str(project_id)
    removed = 0
    for chunk in _chunks(_trace_ids(trace_ids), _TRACE_CHUNK):
        sessions_of: dict[str, set[str]] = {trace_id: set() for trace_id in chunk}
        live: set[str] = set()
        span_ids: set[str] = set()
        for trace_id, span_id, session_id in _live_keys(
            client, project, chunk, READ_TIMEOUT_MS
        ):
            live.add(trace_id)
            span_ids.add(span_id)
            removed += 1
            if session_id:
                sessions_of[trace_id].add(session_id)
            if collect is not None:
                collect.setdefault(trace_id, set()).add(span_id)
        record_deleted_traces(project, sessions_of, reason=reason, client=client)
        # Before the spans: a repeated call can no longer find which they were.
        _delete_saved_tags(client, project, chunk, span_ids)
        held = _held_elsewhere(client, project, chunk)
        for trace_id in sorted(live | _scored(client, chunk)):
            # An all-zero id is the one every malformed trace shares.
            if trace_id not in held and trace_id.strip("0-"):
                client.command("PURGE TRACE {trace_id:String}", {"trace_id": trace_id})
            else:
                held.add(trace_id)
        _delete_trace_spans(client, project, sorted(held & live))
        if live_span_counts(project, sorted(live), client=client):
            raise SpansStillLive("spans of deleted traces are still live")
        _delete_indexed(
            client,
            "project_id = {project_id:String} AND trace_id IN {trace_ids:Array(String)}",
            {"project_id": project, "trace_ids": _trace_forms(chunk)},
        )
        # Last, so a recording is never served from a span still there. Every
        # trace asked for, so a repeated call finishes this too.
        client.command(
            "DELETE FROM simulation_recording_provenance"
            " WHERE project_id = {project_id:String}"
            " AND trace_id IN {trace_ids:Array(String)}",
            {"project_id": project, "trace_ids": _trace_forms(chunk)},
        )
    return removed


def _delete_trace_spans(
    client: TrajectDbClient, project_id: str, trace_ids: Sequence[str]
) -> None:
    if trace_ids:
        client.command(
            "DELETE FROM spans WHERE project_id = {project_id:String}"
            " AND trace_id IN {trace_ids:Array(String)}",
            {"project_id": project_id, "trace_ids": list(trace_ids)},
        )


def clear_traces(
    project_id: Any,
    trace_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
) -> int:
    """Erase the project's spans of traces the caller is about to write again,
    and return how many there were. Nothing is added to ``deleted_traces``."""
    client = client or get_trajectdb_client()
    removed = 0
    for chunk in _chunks(_trace_ids(trace_ids), _TRACE_CHUNK):
        removed += sum(live_span_counts(project_id, chunk, client=client).values())
        _delete_trace_spans(client, str(project_id), chunk)
        _delete_indexed(
            client,
            "project_id = {project_id:String} AND trace_id IN {trace_ids:Array(String)}",
            {"project_id": str(project_id), "trace_ids": _trace_forms(chunk)},
        )
    return removed


def delete_spans(
    identities: Iterable[Sequence[str]], *, client: TrajectDbClient | None = None
) -> None:
    """Erase single spans, each named by project, trace and span id. The rest
    of their traces stay, so nothing is added to ``deleted_traces``."""
    by_trace: dict[tuple[str, str], list[str]] = {}
    for project_id, trace_id, span_id in identities:
        key = (str(project_id), trace_key(trace_id))
        by_trace.setdefault(key, []).append(str(span_id))
    if not by_trace:
        return
    client = client or get_trajectdb_client()
    for (project_id, trace_id), span_ids in by_trace.items():
        for chunk in _chunks(_ids(span_ids), _TRACE_CHUNK):
            client.command(
                "DELETE FROM spans WHERE project_id = {project_id:String}"
                " AND trace_id = {trace_id:String}"
                " AND span_id IN {span_ids:Array(String)}",
                {
                    "project_id": project_id,
                    "trace_id": trace_id,
                    "span_ids": list(chunk),
                },
            )
    # Several traces per lookup, covering both dashed and 32-digit trace ids.
    # A span is named with its trace, for its id can be of two traces.
    named = [
        (project_id, trace_id, list(chunk))
        for (project_id, trace_id), span_ids in by_trace.items()
        for chunk in _chunks(_ids(span_ids), _TRACE_CHUNK)
    ]
    for start in range(0, len(named), _INDEX_TRACES):
        tests, params = [], {}
        for n, (project_id, trace_id, span_ids) in enumerate(
            named[start : start + _INDEX_TRACES]
        ):
            params |= {
                f"p{n}": project_id,
                f"t{n}": _trace_forms([trace_id]),
                f"s{n}": span_ids,
            }
            tests.append(
                f"(project_id = {{p{n}:String}} AND trace_id IN {{t{n}:Array(String)}}"
                f" AND span_id IN {{s{n}:Array(String)}})"
            )
        _delete_indexed(client, " OR ".join(tests), params)


def retire_trace_rows(
    project_id: Any,
    trace_ids: Iterable[Any],
    *,
    written_before: datetime | None = None,
    client: TrajectDbClient | None = None,
) -> int:
    """Hide the traces' own ``curated_traces`` rows.

    A row written after ``written_before`` (the deletion time) is newer than
    this and stays: it is of a trace that was stored again.

    A migrated row can hold its id in another form. Only a row with the same
    text replaces it, so the forms that are stored are hidden as well.
    """
    ids = _trace_ids(trace_ids)
    if not ids:
        return 0
    client = client or get_trajectdb_client()
    for chunk in _chunks(tuple(ids), _TRACE_CHUNK):
        others = [form for form in _trace_forms(chunk) if form not in chunk]
        if not others:
            continue
        stored = client.query(
            "SELECT DISTINCT trace_id FROM curated_traces"
            " WHERE project_id = {project_id:String}"
            " AND trace_id IN {trace_ids:Array(String)}",
            {"project_id": str(project_id), "trace_ids": others},
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        ids.extend(str(row[0]) for row in stored if str(row[0]) not in chunk)
    version = epoch_ns(written_before) if written_before else time.time_ns()
    return client.insert_rows(
        "curated_traces",
        (
            {
                "project_id": str(project_id),
                "trace_id": trace_id,
                "version": version,
                "is_deleted": 1,
            }
            for trace_id in ids
        ),
    )


def expire_project(
    project_id: Any,
    cutoff: datetime,
    *,
    timeout_seconds: float,
    client: TrajectDbClient | None = None,
) -> int:
    """Erase the project's spans that started before ``cutoff``, and hide the
    traces' own rows created before it. Returns how many spans there were.

    One statement by age, not a purge per trace: each delete holds the server's
    write lock while it scans. It leaves nothing in ``deleted_traces``, because
    nobody deleted these traces.
    """
    client = client or get_trajectdb_client()
    project, before = str(project_id), epoch_ns(cutoff.astimezone(UTC))
    due = {"project_id": project, "before": before}
    where = "WHERE project_id = {project_id:String} AND start_ns < {before:Int64}"
    found = int(
        client.query(
            f"SELECT count() FROM spans {where}", due, timeout_seconds=timeout_seconds
        ).scalar(0)
    )
    if found:
        client.command(
            f"DELETE FROM spans {where}", due, timeout_seconds=timeout_seconds
        )
    _delete_indexed(
        client,
        "project_id = {project_id:String} AND start_ns < {before:Int64}",
        due,
        timeout_seconds=timeout_seconds,
    )
    while True:
        rows = client.query(
            """
            SELECT trace_id
            FROM curated_traces FINAL
            WHERE project_id = {project_id:String} AND is_deleted = 0
              AND created_at < {before:String}
            ORDER BY trace_id
            LIMIT {page:UInt32}
            """,
            {
                "project_id": project,
                "before": datetime_text(cutoff),
                "page": _KEYS_PAGE,
            },
            timeout_seconds=timeout_seconds,
        ).rows
        if not rows:
            return found
        retire_trace_rows(project, [row[0] for row in rows], client=client)


def _session_members(client: TrajectDbClient, session_ids: list[str]) -> list[str]:
    """The ids and those a migration merged them with, either way round."""
    survivors = set(session_ids)
    query = (
        "SELECT old_id, new_id FROM trace_session_id_remap"
        " WHERE {column} IN {{ids:Array(String)}}"
    )
    for column in ("old_id", "new_id"):
        rows = client.query(
            query.format(column=column),
            {"ids": sorted(survivors)},
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        survivors.update(str(value) for row in rows for value in row if value)
    return sorted(survivors)


def spans_only_in_sessions(
    project_id: Any,
    span_ids: Iterable[Any],
    session_ids: Iterable[Any],
    *,
    client: TrajectDbClient | None = None,
) -> set[str]:
    """Those of ``span_ids`` that only traces of these sessions have a live span
    of, so that ``delete_sessions`` will leave none."""
    client = client or get_trajectdb_client()
    spans, sessions = _ids(span_ids), _ids(session_ids)
    if not spans or not sessions:
        return set()
    traces_of: dict[str, set[str]] = {}
    for chunk in _chunks(spans, _TRACE_CHUNK):
        for span_id, trace_id in client.query(
            """
            SELECT DISTINCT span_id, trace_id
            FROM spans
            WHERE project_id = {project_id:String}
              AND span_id IN {span_ids:Array(String)}
            """,
            {"project_id": str(project_id), "span_ids": list(chunk)},
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows:
            traces_of.setdefault(str(span_id), set()).add(str(trace_id))
    members = _session_members(client, sessions)
    in_sessions: set[str] = set()
    for chunk in _chunks(sorted(set().union(*traces_of.values())), _TRACE_CHUNK):
        # One span with the session takes its whole trace along.
        rows = client.query(
            """
            SELECT DISTINCT trace_id
            FROM spans
            WHERE project_id = {project_id:String}
              AND trace_id IN {trace_ids:Array(String)}
              AND trace_session_id IN {session_ids:Array(String)}
            """,
            {
                "project_id": str(project_id),
                "trace_ids": list(chunk),
                "session_ids": members,
            },
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        in_sessions.update(str(row[0]) for row in rows)
    return {span_id for span_id, of in traces_of.items() if of <= in_sessions}


def delete_sessions(
    project_id: Any,
    session_ids: Iterable[Any],
    *,
    collect: dict[str, set[str]] | None = None,
    client: TrajectDbClient | None = None,
) -> int:
    """Erase every trace with a live span in these sessions, whole. Returns how
    many spans there were. Raises as ``delete_traces`` does; a repeat goes on
    with the traces that are left."""
    client = client or get_trajectdb_client()
    ids = _ids(session_ids)
    if not ids:
        return 0
    members = _session_members(client, ids)
    removed = 0
    while True:
        rows = client.query(
            """
            SELECT DISTINCT trace_id
            FROM spans
            WHERE project_id = {project_id:String}
              AND trace_session_id IN {session_ids:Array(String)}
            ORDER BY trace_id
            LIMIT {page:UInt32}
            """,
            {
                "project_id": str(project_id),
                "session_ids": members,
                "page": _TRACE_CHUNK,
            },
            timeout_seconds=READ_TIMEOUT_MS / 1000,
        ).rows
        if not rows:
            return removed
        removed += delete_traces(
            project_id, [row[0] for row in rows], collect=collect, client=client
        )


# -- after a Postgres delete ---------------------------------------------------


def _queue_or_run(task: Any, args: list[Any], run: Callable[[], Any]) -> None:
    """Queue ``task``, whose retries outlast an outage; ``run`` it here when the
    queue does not answer, rather than leave deleted data on screen."""
    try:
        task.apply_async(args=args, dispatch_timeout_seconds=_QUEUE_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - run here instead
        logger.error(
            "trajectdb_delete_not_queued",
            task=task.name,
            error_type=type(exc).__name__,
        )
        run()


def delete_traces_on_commit(project_id: Any, trace_ids: Iterable[Any]) -> None:
    """Erase these traces once the caller's Postgres delete commits, in a
    retried job: nothing is read or written here on the request."""
    from django.db import transaction

    ids = _trace_ids(trace_ids)

    def queue() -> None:
        from tracer.tasks.span_tombstones import tombstone_trace_spans_task

        for chunk in _chunks(ids, _TASK_TRACES):
            _queue_or_run(
                tombstone_trace_spans_task,
                [str(project_id), list(chunk)],
                partial(delete_traces, project_id, chunk),
            )

    if ids:
        transaction.on_commit(queue)


def delete_sessions_on_commit(project_id: Any, session_ids: Iterable[Any]) -> None:
    """Erase these sessions' traces once the caller's delete commits, in a
    retried job that also reads which traces they are."""
    from django.db import transaction

    ids = _ids(session_ids)

    def queue() -> None:
        from tracer.tasks.span_tombstones import tombstone_session_spans_task

        _queue_or_run(
            tombstone_session_spans_task,
            [str(project_id), ids],
            partial(delete_sessions, project_id, ids),
        )

    if ids:
        transaction.on_commit(queue)


__all__ = [
    "REASON_DELETED",
    "REASON_RETENTION",
    "SpansStillLive",
    "clear_traces",
    "delete_sessions",
    "delete_sessions_on_commit",
    "delete_spans",
    "delete_traces",
    "delete_traces_on_commit",
    "deleted_trace_ids",
    "deleted_traces_of_sessions",
    "every_span_deleted",
    "expire_project",
    "live_span_counts",
    "record_deleted_traces",
    "retire_trace_rows",
    "session_ids_of_traces",
    "span_counts",
    "spans_only_in_sessions",
    "tombstoned_traces",
]
