"""The evidence read of a session list page.

The session list decides each session of a page by every physical row of
every trace the session holds (``simulation_recordings.read_trace_evidence``
with a ``SessionPageScope``). Its page hydration is a frozen statement, so
these statements are built here, by a module-level function
(``session_trace_evidence_query``), from the request inputs the view handed
its builder (the project ids and the filters) and the page's candidate
``(project_id, session_id)`` pairs. They are built from an unbound live
``SessionListQueryBuilderV2``, imported by name from its own module, so they
are the same whichever builder the view holds; a builder without the
identity fragments they use raises, and the page is not served.

Every statement derives its trace keys inside itself, from the any-version
identity fragments the hydration uses (``_candidate_root_identities_cte``
and ``_candidate_member_identities_ctes``), so no trace key is inlined: only
the page's at most 200 session ids and the cells a statement reads. The time
scope applies to deriving keys only; the rows read for a key have no time
bound, no row limit and no version collapse.

1. The page probe returns one row per ``(session, bucket)`` cell, a bucket
   being ``cityHash64(project_id, trace_id) % EVIDENCE_SESSION_BUCKETS``:
   the cell's rows, its largest trace's rows and its traces. It reads under
   ``EVIDENCE_PROBE_READ_ROWS``. Where it overruns a per-query cap
   (``is_cap_overrun``), no session of the page is counted: every session of
   the page is served in strict mode, and no other statement is sent.
2. A session whose largest trace is over ``EVIDENCE_MAX_ROWS`` is served in
   strict mode. Then, while the other sessions' rows together exceed
   ``EVIDENCE_PAGE_ROWS``, the largest is set aside in strict mode (ties by
   session id), so every retry of a page sets aside the same sessions.
3. The cells of the other sessions are read in statements of at most
   ``EVIDENCE_BATCH_ROWS`` probe rows and ``EVIDENCE_STATEMENT_BYTES`` of
   text and inlined parameters, in page order then bucket order. Each
   returns, per trace, its evidence and the page sessions that name it. A
   session's buckets the probe found no trace in are read too (a trace that
   joins it after the probe), as one more cell of it. A cell over
   ``EVIDENCE_BATCH_ROWS``, and every cell of a statement that overruns a
   per-query cap, is read by key: its keys are listed with their counts and
   read as ``read_counted_trace_evidence`` reads them, so a trace whose own
   statement overruns a per-query cap is served in strict mode. A cell
   whose keys cannot be listed within the listing's own caps serves its
   session in strict mode.

A page session a probe within its caps finds nothing of, or a cell that
returns fewer traces than the probe counted in it, has no verdict: the read
raises, and the page is unavailable.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import structlog

from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2.id_remap_sql import resolved_id_expr
from tracer.services.clickhouse.v2.query_builders.filters import rewrite_v1_sql_to_v2
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.simulation_recordings import (
    STRICT_OVERFLOW,
    SpanEvidence,
    TraceEvidence,
    TraceEvidenceUnavailable,
    TraceKey,
    _require_row_settings_safe,
    _statement_setting_columns_sql,
    _statement_setting_scalar_columns_sql,
    evidence_aggregates_sql,
    evidence_row_elements,
    evidence_row_select_sql,
    evidence_statement_settings,
    is_cap_overrun,
    probe_statement_settings,
    read_counted_trace_evidence,
    trace_evidence_key,
)

if TYPE_CHECKING:
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.simulation_recordings import EvidenceExecute

logger = structlog.get_logger(__name__)

# The buckets each session's traces are counted and read in.
EVIDENCE_SESSION_BUCKETS: int = 64
# The rows a cell statement may return beyond the traces the probe counted
# in its cells: traces that join a session between the probe and the read.
EVIDENCE_SESSION_JOIN_SLACK: int = 64
# The most sessions one page of the session list holds.
MAX_PAGE_SESSIONS: int = 200

# What the identity fragments project for the evidence read: a trace key and
# the session a version of it names.
_NAMED_COLUMNS = "project_id, trace_id, trace_session_id"
# The session list builder's methods the statements are built from.
_FRAGMENTS = (
    "_candidate_survivor_map_ctes",
    "_physical_time_scope_sql",
    "_candidate_root_identities_cte",
    "_candidate_member_identities_ctes",
    "project_filter_sql",
)
# The bucket of a cell that stands for every bucket of its session the probe
# found no trace in.
REST_BUCKET: int = -1
# A cell no trace has. Two of them close every list of cells, so a list of
# pairs is read as one whatever its length.
_NO_CELL = ("", EVIDENCE_SESSION_BUCKETS)


def session_evidence_key(value: Any) -> str:
    """A session id in its one spelling, a UUID's canonical one: the evidence
    read and the session list key sessions by it."""
    text = str(value)
    try:
        return str(uuid.UUID(text))
    except (TypeError, ValueError):
        return text


def hydration_window(params: Any) -> tuple[int, int] | None:
    """The discovery window a page hydration was read in, from its bound
    parameters (``start_date_us``, ``end_date_us``), where it has both as
    whole numbers; ``None`` otherwise."""
    if not isinstance(params, Mapping):
        return None
    start, end = params.get("start_date_us"), params.get("end_date_us")
    if (
        isinstance(start, int)
        and isinstance(end, int)
        and not isinstance(start, bool)
        and not isinstance(end, bool)
    ):
        return start, end
    return None


def _fragment(builder: Any, name: str) -> Callable[..., str]:
    method = getattr(builder, name, None)
    if not callable(method):
        raise TypeError("session list builder has no identity fragment")
    return cast(Callable[..., str], method)


@dataclass(frozen=True)
class SessionCell:
    """One ``(session, bucket)`` cell of a page, as the probe counted it:
    its rows, its largest trace's rows and its traces. A cell whose bucket
    is ``REST_BUCKET`` stands for every bucket of its session but those in
    ``counted``, the buckets the probe counted for it."""

    session: str
    bucket: int
    rows: int = 0
    largest: int = 0
    traces: int = 0
    counted: frozenset[int] = frozenset()


@dataclass
class _Found:
    """What the cell statements decided so far, merged across statements: a
    trace read twice (two sessions of the page name it) keeps the stricter
    outcome, and the union of its tuples."""

    elements: dict[TraceKey, tuple[SpanEvidence, ...]] = field(default_factory=dict)
    strict: dict[TraceKey, str] = field(default_factory=dict)
    traces: dict[str, set[TraceKey]] = field(default_factory=dict)
    strict_sessions: set[str] = field(default_factory=set)

    def name(self, session: str, key: TraceKey) -> None:
        self.traces.setdefault(session, set()).add(key)

    def decide(self, key: TraceKey, found: tuple[SpanEvidence, ...] | str) -> None:
        if isinstance(found, str):
            self.elements.pop(key, None)
            self.strict.setdefault(key, found)
            return
        if key in self.strict:
            return
        merged = tuple(dict.fromkeys((*self.elements.get(key, ()), *found)))
        if len(merged) > simulation_recordings.EVIDENCE_CAP:
            self.elements.pop(key, None)
            self.strict[key] = STRICT_OVERFLOW
            return
        self.elements[key] = merged


def _run(
    sql: str,
    params: dict[str, Any],
    settings: dict[str, Any],
    *,
    execute: EvidenceExecute,
    deadline: ReadDeadline,
    kind: str,
) -> list[dict[str, Any]] | None:
    """The rows of one statement, or ``None`` where it overran a per-query
    cap (``is_cap_overrun``). Any other failure is raised."""
    try:
        rows = execute(sql, params, settings, deadline.remaining_ms())
    except Exception as exc:  # noqa: BLE001 - only a cap overrun is kept
        if not is_cap_overrun(exc):
            raise
        logger.info(
            "session_evidence_cap_overrun",
            statement=kind,
            error_type=type(exc).__name__,
        )
        return None
    for row in rows:
        _require_row_settings_safe(row)
    return rows


def _inlined_bytes(value: Any) -> int:
    """At most the bytes ``value`` adds to a statement's text, inlined."""
    if isinstance(value, str):
        return 2 * len(value.encode()) + 2
    if isinstance(value, Mapping):
        return sum(_inlined_bytes(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return 2 + sum(_inlined_bytes(item) + 2 for item in value)
    return len(str(value)) + 2


def _cell_bytes(cell: SessionCell) -> int:
    """At most the bytes a cell adds to its statement's parameters."""
    pair = _inlined_bytes(cell.session) + 8
    if cell.bucket == REST_BUCKET:
        return pair * (1 + len(cell.counted))
    return pair


def _session_bytes(session: str, project: str) -> int:
    """At most the bytes a session adds to the parameters of a statement
    that reads it: its id in each of its lists, and its project."""
    return 4 * (_inlined_bytes(session) + 2) + _inlined_bytes(project) + 2


class SessionTraceEvidenceQuery:
    """The evidence statements of one session list page, and its read.

    Built by ``session_trace_evidence_query``. ``read_evidence`` makes it a
    ``simulation_recordings.SessionPageScope``: the session list hands it to
    ``read_trace_evidence`` with the statements' executor and the list's
    one deadline.
    """

    def __init__(
        self, builder: SessionListQueryBuilderV2, pairs: Sequence[tuple[str, str]]
    ) -> None:
        for name in _FRAGMENTS:
            _fragment(builder, name)
        self._builder = builder
        self._sessions = list(dict.fromkeys(session for _, session in pairs))
        self._projects = {session: project for project, session in pairs}

    @property
    def sessions(self) -> list[str]:
        """The page's sessions, in page order."""
        return list(self._sessions)

    # --- Statements ----------------------------------------------------------

    def identity_fragments(self) -> tuple[str, str]:
        """The two identity fragments every statement derives its keys from,
        as they stand in it: the only place a time predicate stands."""
        builder = self._builder
        time_scope = _fragment(builder, "_physical_time_scope_sql")()
        roots = _fragment(builder, "_candidate_root_identities_cte")(
            physical_time_scope=time_scope, select=_NAMED_COLUMNS
        )
        members = _fragment(builder, "_candidate_member_identities_ctes")(
            session_source="ev_page_sessions",
            physical_time_scope=time_scope,
            select=_NAMED_COLUMNS,
        )
        return rewrite_v1_sql_to_v2(roots), rewrite_v1_sql_to_v2(members)

    def _keys_prefix(self, sessions: Sequence[str]) -> tuple[str, dict[str, Any]]:
        """The ``WITH`` of a statement over ``sessions``: their candidate
        pairs, the survivor map, the identity fragments, and
        ``ev_session_keys``, each trace key of them with the session a
        version of it names and its bucket, computed once."""
        builder = self._builder
        ids = tuple(sessions)
        if not ids or len(ids) > MAX_PAGE_SESSIONS:
            raise ValueError("session evidence scope out of bounds")
        params: dict[str, Any] = dict(builder.params)
        params["candidate_session_ids"] = ids
        params["ev_scope_projects"] = [self._projects[session] for session in ids]
        params["ev_scope_sessions"] = list(ids)
        survivor_map = _fragment(builder, "_candidate_survivor_map_ctes")(params, ids)
        roots, members = self.identity_fragments()
        resolved = resolved_id_expr("ev_named.trace_session_id", "ev_remap")
        sql = f"""WITH
        {rewrite_v1_sql_to_v2(survivor_map)},
        {roots},
        ev_page_sessions AS (
            SELECT
                toUUID(tupleElement(ev_pair, 1)) AS project_id,
                toNullable(toUUID(tupleElement(ev_pair, 2))) AS session_id
            FROM (
                SELECT arrayJoin(arrayZip(
                    CAST(%(ev_scope_projects)s AS Array(String)),
                    CAST(%(ev_scope_sessions)s AS Array(String))
                )) AS ev_pair
            )
        ),
        {members},
        (
            SELECT groupArray(tuple(project_id, trace_id, ev_session_id))
            FROM (
                SELECT DISTINCT
                    ev_named.project_id AS project_id,
                    ev_named.trace_id AS trace_id,
                    {resolved} AS ev_session_id
                FROM (
                    SELECT project_id, trace_id, trace_session_id
                    FROM candidate_root_identities
                    UNION ALL
                    SELECT project_id, trace_id, trace_session_id
                    FROM candidate_member_identities
                ) AS ev_named
                LEFT JOIN ts_survivor_map AS ev_remap
                    ON ev_named.trace_session_id = ev_remap.any_id
                WHERE {resolved} IN %(candidate_session_ids)s
            )
        ) AS ev_named_rows,
        ev_session_keys AS (
            SELECT
                tupleElement(ev_row, 1) AS project_id,
                tupleElement(ev_row, 2) AS trace_id,
                ifNull(toString(tupleElement(ev_row, 3)), '') AS ev_session,
                modulo(
                    cityHash64(tupleElement(ev_row, 1), tupleElement(ev_row, 2)),
                    {EVIDENCE_SESSION_BUCKETS}
                ) AS ev_bucket
            FROM (SELECT arrayJoin(ev_named_rows) AS ev_row)
        )"""  # noqa: S608 - fragments built in code; values are bound
        return sql, params

    def _key_rows_sql(self, *, grouped: bool = True) -> str:
        """Where a statement reads the rows of every key of ``ev_cell_keys``:
        every version of it, with no row limit and no time bound."""
        project_filter = _fragment(self._builder, "project_filter_sql")()
        scan = f"""FROM {self._builder.TABLE}
            PREWHERE {project_filter}
                AND trace_id IN (SELECT trace_id FROM ev_cell_keys)
            WHERE (project_id, trace_id) IN (
                SELECT project_id, trace_id FROM ev_cell_keys
            )"""  # noqa: S608 - fragments built in code; values are bound
        if not grouped:
            return scan
        return f"{scan}\n            GROUP BY project_id, trace_id"

    def probe(self, sessions: Sequence[str]) -> tuple[str, dict[str, Any]]:
        """The size probe of ``sessions`` (the page's): one row per
        ``(session, bucket)`` cell, with ``ev_cell_rows`` (every physical row
        of its traces), ``ev_cell_max_rows`` (its largest trace's) and
        ``ev_cell_traces``."""
        prefix, params = self._keys_prefix(sessions)
        project_filter = _fragment(self._builder, "project_filter_sql")()
        sql = f"""{prefix}
        SELECT
            ev_keys.ev_session AS ev_session,
            ev_keys.ev_bucket AS ev_bucket,
            sum(ev_counts.ev_rows) AS ev_cell_rows,
            max(ev_counts.ev_rows) AS ev_cell_max_rows,
            count() AS ev_cell_traces,
            {_statement_setting_columns_sql()}
        FROM ev_session_keys AS ev_keys
        INNER JOIN (
            SELECT project_id, trace_id, count() AS ev_rows
            FROM {self._builder.TABLE}
            PREWHERE {project_filter}
                AND trace_id IN (SELECT trace_id FROM ev_session_keys)
            WHERE (project_id, trace_id) IN (
                SELECT project_id, trace_id FROM ev_session_keys
            )
            GROUP BY project_id, trace_id
        ) AS ev_counts
            ON ev_keys.project_id = ev_counts.project_id
            AND ev_keys.trace_id = ev_counts.trace_id
        GROUP BY ev_session, ev_bucket"""  # noqa: S608 - fragments built in code; values are bound
        return sql, params

    def _cells_prefix(self, cells: Sequence[SessionCell]) -> tuple[str, dict[str, Any]]:
        """``_keys_prefix`` of the cells' sessions, and ``ev_cell_keys``: each
        trace key of the cells, its bucket and the sessions that name it in
        them."""
        sessions = list(dict.fromkeys(cell.session for cell in cells))
        prefix, params = self._keys_prefix(sessions)
        named = [(c.session, c.bucket) for c in cells if c.bucket != REST_BUCKET]
        rests = [c for c in cells if c.bucket == REST_BUCKET]
        counted = [(c.session, bucket) for c in rests for bucket in sorted(c.counted)]
        params["ev_cells"] = (*named, _NO_CELL, _NO_CELL)
        params["ev_rest_sessions"] = (*(c.session for c in rests), "", "")
        params["ev_rest_counted"] = (*counted, _NO_CELL, _NO_CELL)
        sql = f"""{prefix},
        ev_cell_keys AS (
            SELECT
                project_id,
                trace_id,
                any(ev_bucket) AS ev_cell_bucket,
                groupUniqArray(ev_session) AS ev_cell_sessions
            FROM ev_session_keys
            WHERE (ev_session, ev_bucket) IN %(ev_cells)s
                OR (
                    ev_session IN %(ev_rest_sessions)s
                    AND (ev_session, ev_bucket) NOT IN %(ev_rest_counted)s
                )
            GROUP BY project_id, trace_id
        )"""  # noqa: S608 - fragments built in code; values are bound
        return sql, params

    def cells(self, cells: Sequence[SessionCell]) -> tuple[str, dict[str, Any]]:
        """The evidence statement of ``cells``: one row per trace key of them,
        ``evidence_rows`` and ``evidence`` as the core's evidence statement
        reads them, over every physical row of the trace, with its bucket and
        the sessions of the cells that name it (``ev_sessions``)."""
        prefix, params = self._cells_prefix(cells)
        aggregates = evidence_aggregates_sql(simulation_recordings.EVIDENCE_CAP)
        rows_sql = evidence_row_select_sql(self._key_rows_sql(grouped=False))
        sql = f"""{prefix}
        SELECT
            ev_read.ev_project_id AS ev_project_id,
            ev_read.ev_trace_id AS ev_trace_id,
            ev_read.evidence_rows AS evidence_rows,
            ev_read.evidence AS evidence,
            ev_named.ev_cell_bucket AS ev_bucket,
            ev_named.ev_cell_sessions AS ev_sessions,
            {_statement_setting_scalar_columns_sql()}
        FROM (
            SELECT
                project_id,
                trace_id,
                toString(project_id) AS ev_project_id,
                trace_id AS ev_trace_id,
                {aggregates}
            FROM (
                {rows_sql}
            )
            GROUP BY project_id, trace_id
        ) AS ev_read
        INNER JOIN ev_cell_keys AS ev_named
            ON ev_read.project_id = ev_named.project_id
            AND ev_read.trace_id = ev_named.trace_id"""  # noqa: S608 - fragments built in code; values are bound
        return sql, params

    def cell_keys(self, cells: Sequence[SessionCell]) -> tuple[str, dict[str, Any]]:
        """The key listing of ``cells``: one row per trace key of them, with
        ``ev_rows`` (every physical row of it), its bucket and the sessions
        of the cells that name it."""
        prefix, params = self._cells_prefix(cells)
        sql = f"""{prefix}
        SELECT
            ev_counts.ev_project_id AS ev_project_id,
            ev_counts.ev_trace_id AS ev_trace_id,
            ev_counts.ev_rows AS ev_rows,
            ev_named.ev_cell_bucket AS ev_bucket,
            ev_named.ev_cell_sessions AS ev_sessions,
            {_statement_setting_scalar_columns_sql()}
        FROM (
            SELECT
                project_id,
                trace_id,
                toString(project_id) AS ev_project_id,
                trace_id AS ev_trace_id,
                count() AS ev_rows
            {self._key_rows_sql()}
        ) AS ev_counts
        INNER JOIN ev_cell_keys AS ev_named
            ON ev_counts.project_id = ev_named.project_id
            AND ev_counts.trace_id = ev_named.trace_id"""  # noqa: S608 - fragments built in code; values are bound
        return sql, params

    # --- The read ------------------------------------------------------------

    def read_evidence(
        self, *, execute: EvidenceExecute, deadline: ReadDeadline
    ) -> TraceEvidence:
        """The page's evidence (``TraceEvidence``): each trace read within the
        bounds and its tuples (``elements``) or strict-mode reason
        (``strict``), the traces of each session (``session_traces``), and
        the sessions served in strict mode as a whole (``strict_sessions``).
        Every statement runs with ``execute`` under what is left of
        ``deadline``. A failure other than a per-query cap overrun, and a
        page session or cell with no verdict, raises."""
        cells, strict_sessions = self._probe_page(execute=execute, deadline=deadline)
        missing = [
            session
            for session in self._sessions
            if session not in cells and session not in strict_sessions
        ]
        if missing:
            logger.warning("session_evidence_row_missing", sessions=len(missing))
            raise TraceEvidenceUnavailable("session evidence row missing")
        strict_sessions.update(_set_aside(cells))
        kept = [s for s in self._sessions if s not in strict_sessions]
        found = _Found()
        self._read_cells(kept, cells, found, execute=execute, deadline=deadline)
        strict_sessions.update(found.strict_sessions)
        unread = [
            session
            for session in kept
            if session not in strict_sessions and not found.traces.get(session)
        ]
        if unread:
            logger.warning("session_evidence_row_missing", sessions=len(unread))
            raise TraceEvidenceUnavailable("session evidence row missing")
        if strict_sessions:
            logger.info("session_evidence_set_aside", sessions=len(strict_sessions))
        return TraceEvidence(
            elements=found.elements,
            strict=found.strict,
            session_traces={
                session: frozenset(keys)
                for session, keys in found.traces.items()
                if session not in strict_sessions
            },
            strict_sessions=frozenset(strict_sessions),
        )

    def _probe_page(
        self, *, execute: EvidenceExecute, deadline: ReadDeadline
    ) -> tuple[dict[str, dict[int, SessionCell]], set[str]]:
        """The page's cells, by session then bucket, and the sessions the
        probe serves in strict mode: every session of the page where the
        page probe overran a per-query cap, else none."""
        sessions = self._sessions
        sql, params = self.probe(sessions)
        settings = probe_statement_settings(
            len(sessions) * EVIDENCE_SESSION_BUCKETS,
            max_rows_to_read=simulation_recordings.EVIDENCE_PROBE_READ_ROWS,
        )
        rows = _run(
            sql, params, settings, execute=execute, deadline=deadline, kind="probe"
        )
        if rows is None:
            # The page cannot be counted within the probe's caps: no session
            # of it has a verdict within the bounds, so none is read.
            return {}, set(sessions)
        return _cells_of(rows, set(sessions)), set()

    def _read_cells(
        self,
        kept: Sequence[str],
        cells: Mapping[str, Mapping[int, SessionCell]],
        found: _Found,
        *,
        execute: EvidenceExecute,
        deadline: ReadDeadline,
    ) -> None:
        """Read the cells of the ``kept`` sessions into ``found``."""
        batch_rows = simulation_recordings.EVIDENCE_BATCH_ROWS
        ordered: list[SessionCell] = []
        for session in kept:
            by_bucket = cells[session]
            ordered.extend(by_bucket[bucket] for bucket in sorted(by_bucket))
            if len(by_bucket) < EVIDENCE_SESSION_BUCKETS:
                ordered.append(
                    SessionCell(session, REST_BUCKET, counted=frozenset(by_bucket))
                )
        by_key = [cell for cell in ordered if cell.rows > batch_rows]
        packed = [cell for cell in ordered if cell.rows <= batch_rows]
        for batch in self._batches(packed):
            sql, params = self.cells(batch)
            settings = evidence_statement_settings(
                sum(cell.traces for cell in batch) + EVIDENCE_SESSION_JOIN_SLACK
            )
            rows = _run(
                sql,
                params,
                settings,
                execute=execute,
                deadline=deadline,
                kind="session_cells",
            )
            if rows is None:
                by_key.extend(batch)
                continue
            _take_rows(rows, batch, found, with_evidence=True)
        for cell in by_key:
            self._read_by_key(cell, found, execute=execute, deadline=deadline)

    def _read_by_key(
        self,
        cell: SessionCell,
        found: _Found,
        *,
        execute: EvidenceExecute,
        deadline: ReadDeadline,
    ) -> None:
        """Read one cell by key: list its keys with their counts, then read
        them as ``read_counted_trace_evidence`` reads listed keys."""
        sql, params = self.cell_keys([cell])
        settings = evidence_statement_settings(
            cell.traces + EVIDENCE_SESSION_JOIN_SLACK
        )
        rows = _run(
            sql,
            params,
            settings,
            execute=execute,
            deadline=deadline,
            kind="session_cell_keys",
        )
        if rows is None:
            # The cell's keys cannot be listed within the listing's own caps:
            # its session has no verdict within the bounds.
            found.strict_sessions.add(cell.session)
            return
        counts = _take_rows(rows, [cell], found, with_evidence=False)
        evidence = read_counted_trace_evidence(
            counts,
            execute=execute,
            deadline=deadline,
            missing="unavailable",
            page_budget=False,
        )
        for key, reason in evidence.strict.items():
            found.decide(key, reason)
        for key, elements in evidence.elements.items():
            found.decide(key, elements)

    def _batches(self, cells: Sequence[SessionCell]) -> list[list[SessionCell]]:
        """``cells`` in statements of at most ``EVIDENCE_BATCH_ROWS`` probe
        rows and ``EVIDENCE_STATEMENT_BYTES`` of text and inlined
        parameters, in order; at least one cell per statement."""
        if not cells:
            return []
        batch_rows = simulation_recordings.EVIDENCE_BATCH_ROWS
        text = self.cells(cells[:1])[0]
        room = (
            simulation_recordings.EVIDENCE_STATEMENT_BYTES
            - len(text.encode())
            - _inlined_bytes(self._builder.params)
        )
        batches: list[list[SessionCell]] = []
        current: list[SessionCell] = []
        seen: set[str] = set()
        rows = size = 0
        for cell in cells:
            cost = _cell_bytes(cell)
            opening = _session_bytes(cell.session, self._projects[cell.session])
            more = cost if cell.session in seen else cost + opening
            if current and (rows + cell.rows > batch_rows or size + more > room):
                batches.append(current)
                current, seen, rows, size = [], set(), 0, 0
                more = cost + opening
            current.append(cell)
            seen.add(cell.session)
            rows += cell.rows
            size += more
        if current:
            batches.append(current)
        return batches


def _cells_of(
    rows: Iterable[Mapping[str, Any]], wanted: set[str]
) -> dict[str, dict[int, SessionCell]]:
    cells: dict[str, dict[int, SessionCell]] = {}
    for row in rows:
        session = session_evidence_key(row["ev_session"])
        if session not in wanted:
            continue
        bucket = int(row["ev_bucket"])
        cells.setdefault(session, {})[bucket] = SessionCell(
            session,
            bucket,
            rows=int(row["ev_cell_rows"]),
            largest=int(row["ev_cell_max_rows"]),
            traces=int(row["ev_cell_traces"]),
        )
    return cells


def _set_aside(cells: Mapping[str, Mapping[int, SessionCell]]) -> set[str]:
    """The sessions served in strict mode by the size rules: each whose
    largest trace is over ``EVIDENCE_MAX_ROWS``, then the largest of the
    rest (ties by session id) until the rest fit ``EVIDENCE_PAGE_ROWS``. A
    session's total is never compared with ``EVIDENCE_MAX_ROWS``."""
    bound = simulation_recordings.EVIDENCE_MAX_ROWS
    strict: set[str] = set()
    totals: dict[str, int] = {}
    for session, by_bucket in cells.items():
        if any(cell.largest > bound for cell in by_bucket.values()):
            strict.add(session)
        else:
            totals[session] = sum(cell.rows for cell in by_bucket.values())
    rest = sorted(totals, key=lambda session: (-totals[session], session))
    total = sum(totals.values())
    while rest and total > simulation_recordings.EVIDENCE_PAGE_ROWS:
        session = rest.pop(0)
        strict.add(session)
        total -= totals[session]
    return strict


def _take_rows(
    rows: Iterable[Mapping[str, Any]],
    cells: Sequence[SessionCell],
    found: _Found,
    *,
    with_evidence: bool,
) -> dict[TraceKey, int]:
    """Enter the rows of a cell statement (``with_evidence``) or of a key
    listing into ``found``: each trace with the sessions of ``cells`` that
    name it, and, from a cell statement, its evidence. Returns the counted
    rows of each listed key. A cell the rows hold fewer traces of than the
    probe counted in it raises."""
    named = {(c.session, c.bucket) for c in cells if c.bucket != REST_BUCKET}
    rests = {c.session: c.counted for c in cells if c.bucket == REST_BUCKET}
    traces: dict[tuple[str, int], int] = {}
    counts: dict[TraceKey, int] = {}
    for row in rows:
        key = trace_evidence_key(row["ev_project_id"], row["ev_trace_id"])
        bucket = int(row["ev_bucket"])
        sessions: list[str] = []
        for item in row["ev_sessions"]:
            session = session_evidence_key(item)
            rest = session in rests and bucket not in rests[session]
            if rest or (session, bucket) in named:
                sessions.append(session)
        if not sessions:
            continue
        for session in sessions:
            found.name(session, key)
            traces[(session, bucket)] = traces.get((session, bucket), 0) + 1
        if with_evidence:
            found.decide(key, evidence_row_elements(row))
        else:
            counts[key] = int(row["ev_rows"])
    for cell in cells:
        if cell.bucket == REST_BUCKET:
            continue
        if traces.get((cell.session, cell.bucket), 0) < cell.traces:
            logger.warning("session_evidence_row_missing", cells=1)
            raise TraceEvidenceUnavailable("session evidence row missing")
    return counts


def session_trace_evidence_query(
    *,
    project_id: str | None,
    project_ids: Sequence[str] | None,
    filters: Sequence[Mapping[str, Any]],
    candidates: Sequence[tuple[str, str]],
    window: tuple[int, int] | None = None,
) -> SessionTraceEvidenceQuery:
    """The evidence statements of one session list page.

    Built from the request inputs the view handed its builder (``project_id``
    or the organization's ``project_ids``, and ``filters``), the page's
    candidate ``(project_id, session_id)`` pairs in page order, and, where
    given, the discovery ``window`` the page's hydration was read in
    (``hydration_window``): keys are derived over the wider of it and the
    window the filters give, so they hold every trace the hydration could.
    An unbound live ``SessionListQueryBuilderV2`` builds them, so they are
    the same whichever builder the view holds. Anything that keeps the
    statements from being built, a builder without the identity fragments
    included, raises ``TraceEvidenceUnavailable``: the page is not served.
    """
    try:
        pairs = [
            (session_evidence_key(project), session_evidence_key(session))
            for project, session in candidates
        ]
        if not pairs or len(pairs) > MAX_PAGE_SESSIONS:
            raise ValueError("session evidence scope out of bounds")
        if any(not project or not session for project, session in pairs):
            raise ValueError("session evidence scope without a project")
        builder = SessionListQueryBuilderV2(
            project_id=None if project_ids else project_id,
            project_ids=[str(item) for item in project_ids] if project_ids else None,
            filters=[dict(item) for item in filters],
        )
        if window is not None:
            start, end = window
            builder.params["start_date_us"] = min(
                int(builder.params["start_date_us"]), int(start)
            )
            builder.params["end_date_us"] = max(
                int(builder.params["end_date_us"]), int(end)
            )
        return SessionTraceEvidenceQuery(builder, pairs)
    except Exception as exc:  # noqa: BLE001 - no statements: no verdict
        logger.warning(
            "session_evidence_statements_unavailable",
            error_type=type(exc).__name__,
        )
        raise TraceEvidenceUnavailable("session evidence unavailable") from exc


__all__ = [
    "EVIDENCE_SESSION_BUCKETS",
    "EVIDENCE_SESSION_JOIN_SLACK",
    "MAX_PAGE_SESSIONS",
    "REST_BUCKET",
    "SessionCell",
    "SessionTraceEvidenceQuery",
    "hydration_window",
    "session_evidence_key",
    "session_trace_evidence_query",
]
