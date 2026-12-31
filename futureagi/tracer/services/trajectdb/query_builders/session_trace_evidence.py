"""The evidence read of a session list page.

The session list decides whether a session is served with its recordings by
what every span of every trace of it names: a simulation call, a provider's
call, the simulation origin mark and the runs beside it.
``session_trace_evidence_query`` builds the read from the request inputs the
view handed its list builder and the page's ``(project_id, session_id)``
candidates, and ``read_evidence`` runs it.

1. The page's session ids are widened to every id the session remap joins to
   them.
2. The probe lists the traces that name one of those ids with a span in the
   discovery window, and counts all live spans of each. The window finds
   traces only; a trace is then read whole. A page with more traces than
   ``MAX_PAGE_TRACES`` is served in strict mode and not read.
3. A session whose largest trace is over ``EVIDENCE_MAX_ROWS`` is served in
   strict mode. Then, while the others together exceed ``EVIDENCE_PAGE_ROWS``,
   the largest is set aside too, so every retry sets aside the same ones.
4. The traces of the other sessions are read ``INDEXED_IDS`` at a time. The
   statement selects the spans that may name something, by the keys they have
   and the words in their JSON, and returns only the fields a name can be in.
   What they name is decided by the one link resolver of every surface
   (``simulation_recordings.span_call_links``), never by the SQL. Spans that
   only mention a simulation are all returned: ``EVIDENCE_CAP`` bounds what a
   trace names, not how many texts it holds.
5. The last statement also lists the traces the page's sessions have by then.
   A session whose traces changed after the probe is served in strict mode.

Nothing here answers "names nothing" for want of an answer. Every trace asked
for must come back counted, a page session without a trace has no verdict, and
both raise ``TraceEvidenceUnavailable``: the page is not served. A trace whose
own statement passes the server's memory or the reply's size limit is withheld.

TrajectDB holds one state of a span, so an earlier state that named a call is
not evidence once the span was replaced.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

import structlog

from tracer.services import simulation_recordings as recordings
from tracer.services.simulation_recordings import (
    STRICT_CAP_OVERRUN,
    STRICT_OVERFLOW,
    SpanEvidence,
    TraceEvidence,
    TraceEvidenceUnavailable,
    TraceKey,
    trace_evidence_key,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders.skill_runtime import INDEXED_IDS
from tracer.services.trajectdb.query_builders.why_events import Statement
from tracer.services.trajectdb.skill_bounds import (
    WINDOW_BOUNDS,
    WINDOW_END,
    WINDOW_START,
    SkillEvidenceWindow,
    is_time_filter,
)

if TYPE_CHECKING:
    from tracer.services.read_deadlines.read_deadline import ReadDeadline
    from tracer.services.simulation_recordings import EvidenceExecute

logger = structlog.get_logger(__name__)

# The most sessions one page of the session list holds.
MAX_PAGE_SESSIONS: int = 200
# The most ``(session, trace)`` pairs of a page the probe lists.
MAX_PAGE_TRACES: int = 20_000
SESSION_REMAP = "trace_session_id_remap"

_ORIGIN = recordings._MARK_PREFIX + recordings._MARK_ORIGIN
_RUNS = tuple(recordings._MARK_PREFIX + run for run in recordings._RUN_REFERENCE_FIELDS)
_LINKS = recordings.SIMULATOR_CALL_EXECUTION_KEYS
# The object that holds a nested ``fi.simulator`` or ``fi.simulation``.
_NESTED = recordings._NESTED_LINK_PARENT[0]
# The attributes that hold a whole object of their own, as JSON or as text.
_CONTAINERS = (
    recordings._EVAL_ATTRIBUTES_KEY,
    recordings._RAW_LOG_KEY,
    recordings._METADATA_KEY,
)
_VALUES = (*_LINKS, _ORIGIN, *_RUNS, _NESTED)
# What a container is read for; a call log can be megabytes of transcript.
_FIELDS = (*_LINKS, *recordings.PROVIDER_CALL_ID_KEYS, _NESTED)
# Words one of which is in any JSON text that names something, nested or
# escaped. They only select what the resolver reads.
_WORDS = (*(key.rsplit(".", 1)[-1] for key in _LINKS), "simulator", "simulation")
_WINDOW = "window_start_ns", "window_end_ns"
# The spans that name one of the page's sessions in the discovery window.
_NAMED_SPANS = (
    "project_id IN {ev_projects:Array(String)} AND is_deleted = 0 "
    f"AND session_id IN {{ev_names:Array(String)}} AND {WINDOW_BOUNDS}"
)


def session_evidence_key(value: Any) -> str:
    """A session id in its one spelling, a UUID's canonical one: the evidence
    read and the session list key sessions by it."""
    text = str(value)
    try:
        return str(uuid.UUID(text))
    except (TypeError, ValueError):
        return text


def hydration_window(params: Any) -> tuple[int, int] | None:
    """The window a page hydration was read in, from its bound parameters
    (``window_start_ns``, ``window_end_ns``), in epoch nanoseconds, where it
    has both as whole numbers; ``None`` otherwise."""
    if not isinstance(params, Mapping):
        return None
    start, end = (params.get(name) for name in _WINDOW)
    if type(start) is int and type(end) is int:
        return start, end
    return None


# -- running a statement ------------------------------------------------------------


def evidence_execute(
    sql: str, params: Mapping[str, Any], settings: Mapping[str, Any], timeout_ms: int
) -> list[dict[str, Any]]:
    """Run one evidence statement on TrajectDB, stopped at ``timeout_ms``.

    The server ignores a statement's settings; ``max_result_bytes`` is held to
    by the client, which refuses a longer reply."""
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

    result = TrajectDbQueryService().execute(
        sql,
        params,
        timeout_ms=timeout_ms,
        max_response_bytes=settings.get("max_result_bytes"),
    )
    return result.as_dicts()


def is_evidence_overrun(exc: BaseException) -> bool:
    """Whether a statement passed the server's memory limit or the size its
    reply may have. A deadline and every other error are not: no verdict."""
    return isinstance(exc, TrajectDbError) and (
        exc.code == 241 or exc.error_class == "payload_too_large"
    )


# -- the SQL ---------------------------------------------------------------------------


def _text(value: str) -> str:
    """One of this module's own keys as a SQL literal."""
    if "'" in value or "\\" in value:
        raise ValueError("unexpected evidence key")
    return f"'{value}'"


def _array(values: Iterable[str]) -> str:
    return "[" + ", ".join(map(_text, values)) + "]"


def _candidate_sql() -> str:
    """Whether a span may name something: a key of its attributes does, or a
    word of a JSON text it holds. TrajectDB also lists the top-level keys of
    ``metadata`` and ``resource_attrs`` among the attributes."""
    prefixes = (recordings._LINK_PREFIX, recordings._MARK_PREFIX)
    named = " OR ".join(
        [
            f"indexOf({_array((*_LINKS, _NESTED))}, attribute) > 0",
            *(f"startsWith(attribute, {_text(prefix)})" for prefix in prefixes),
        ]
    )
    texts = [
        f"ifNull(toString(attributes[{_text(key)}]), '')"
        for key in _CONTAINERS
        if key != recordings._RAW_LOG_KEY
    ]
    texts += ["ifNull(metadata, '')", "ifNull(resource_attrs, '')"]
    words = [f"multiSearchAny({text}, {_array(_WORDS)}) > 0" for text in texts]
    # Any raw call log may hold a provider's call id.
    extra = _array((*_WORDS, recordings._RAW_LOG_KEY))
    return (
        f"(arrayExists(attribute -> {named}, mapKeys(attributes)) "
        f"OR mapContains(attributes, {_text(recordings._RAW_LOG_KEY)}) "
        f"OR multiSearchAny(ifNull(attributes_extra, ''), {extra}) > 0 "
        f"OR {' OR '.join(words)})"
    )


_NO_TEXTS = "CAST([] AS Array(String))"
# The JSON texts of a value that is not there.
_NO_VALUE = ("", "null")


def _evidence_columns() -> tuple[dict[str, str], dict[str, str]]:
    """What a candidate is decided by, as JSON texts by column name: the value
    of each key of ``_VALUES`` in the attributes and in the overflow, and of
    each container either its ``_FIELDS`` or, when it is not an object itself,
    all of it. Beside them, the empty value of each column."""
    extra = "ifNull(attributes_extra, '')"
    values = ", ".join(
        f"ifNull(toJSONString(attributes[{_text(key)}]), '')" for key in _VALUES
    )
    arrays = {
        "ev_values": f"[{values}]",
        "ev_extra": f"arrayMap(key -> JSONExtractRaw({extra}, key), {_array(_VALUES)})",
    }
    texts = {}
    for index, key in enumerate(_CONTAINERS):
        for source, raw in (
            ("a", f"ifNull(toJSONString(attributes[{_text(key)}]), '')"),
            ("x", f"JSONExtractRaw({extra}, {_text(key)})"),
        ):
            is_object = f"startsWith({raw}, '{{')"
            texts[f"ev_{source}{index}_text"] = f"if({is_object}, '', {raw})"
            arrays[f"ev_{source}{index}_fields"] = (
                f"if({is_object}, arrayMap(key -> JSONExtractRaw({raw}, key), "
                f"{_array(_FIELDS)}), {_NO_TEXTS})"
            )
    for name, column in (
        ("ev_metadata", "metadata"),
        ("ev_resource", "resource_attrs"),
    ):
        text = f"ifNull({column}, '')"
        texts[name] = f"if(multiSearchAny({text}, {_array(_WORDS)}) > 0, {text}, '')"
    blanks = {**dict.fromkeys(arrays, _NO_TEXTS), **dict.fromkeys(texts, "''")}
    return {**arrays, **texts}, blanks


# -- what a span names --------------------------------------------------------------------


def _decoded(raw: Any) -> Any:
    """The value of a raw JSON text, ``None`` for none."""
    if raw is None or raw in _NO_VALUE:
        return None
    try:
        return json.loads(raw)
    except ValueError as exc:
        # The server wrote this text from a value it holds.
        raise TraceEvidenceUnavailable("unreadable span evidence") from exc


def _object(names: Sequence[str], raws: Sequence[Any]) -> dict[str, Any]:
    values = {name: _decoded(raw) for name, raw in zip(names, raws, strict=True)}
    return {
        # Every number attribute is stored as a float: 42 was sent as 42.
        name: int(value) if type(value) is float and value.is_integer() else value
        for name, value in values.items()
        if value is not None
    }


def span_evidence(row: Mapping[str, Any]) -> SpanEvidence:
    """What one candidate span names, as every surface reads it."""
    attributes = {
        **_object(_VALUES, row["ev_values"]),
        **_object(_VALUES, row["ev_extra"]),
    }
    for index, key in enumerate(_CONTAINERS):
        # The overflow is read last: where both hold the key, it wins.
        for source in ("a", "x"):
            if fields := row[f"ev_{source}{index}_fields"]:
                attributes[key] = _object(_FIELDS, fields)
            elif (value := _decoded(row[f"ev_{source}{index}_text"])) is not None:
                attributes[key] = value
    metadata, resource = row["ev_metadata"], row["ev_resource"]
    links, provider = recordings.span_call_links(attributes, metadata=metadata)
    marked, runs = recordings._mark_and_runs(attributes, metadata, resource)
    return SpanEvidence(
        links=links,
        provider_call_id=recordings._stripped(provider),
        origin=marked,
        run_references=frozenset(runs) if marked else frozenset(),
    )


# -- the read -----------------------------------------------------------------------------


class SessionTraceEvidenceQuery:
    """The evidence statements of one session list page, and its read.

    A ``simulation_recordings.SessionPageScope``: the session list hands it to
    ``read_trace_evidence`` with the statements' executor and the list's one
    deadline.
    """

    def __init__(
        self,
        pairs: Sequence[tuple[str, str]],
        project_ids: Sequence[str],
        window: tuple[int, int],
    ) -> None:
        self._sessions = list(dict.fromkeys(session for _, session in pairs))
        self._pairs = frozenset(pairs)
        self._params = {
            "ev_projects": list(project_ids),
            WINDOW_START: window[0],
            WINDOW_END: window[1],
        }

    @property
    def sessions(self) -> list[str]:
        """The page's sessions, in page order."""
        return list(self._sessions)

    # --- Statements ----------------------------------------------------------

    def aliases(self) -> Statement:
        """``old_id`` and ``new_id`` of every remap group that has a page
        session."""
        sql = f"""
        SELECT old_id, new_id FROM {SESSION_REMAP}
        WHERE new_id IN (
            SELECT new_id FROM {SESSION_REMAP}
            WHERE old_id IN {{ev_sessions:Array(String)}}
               OR new_id IN {{ev_sessions:Array(String)}}
        )
        ORDER BY new_id, old_id
        """  # noqa: S608 - fragments built in code; values are bound
        return sql, {"ev_sessions": self._sessions}

    def probe(self, names: Iterable[str]) -> Statement:
        """Per session id of ``names`` and trace that names it in the window:
        ``ev_rows``, all live spans of the trace."""
        sql = f"""
        SELECT named.project_id AS ev_project_id, named.trace_id AS ev_trace_id,
            named.session AS ev_session, sizes.span_rows AS ev_rows
        FROM (
            SELECT DISTINCT project_id, trace_id, session_id AS session
            FROM spans
            WHERE {_NAMED_SPANS}
        ) AS named
        INNER JOIN (
            SELECT project_id, trace_id, count() AS span_rows
            FROM spans
            WHERE project_id IN {{ev_projects:Array(String)}} AND is_deleted = 0
            GROUP BY project_id, trace_id
        ) AS sizes ON sizes.trace_id = named.trace_id
            AND sizes.project_id = named.project_id
        ORDER BY ev_session, ev_project_id, ev_trace_id
        LIMIT {MAX_PAGE_TRACES + 1}
        """  # noqa: S608 - fragments built in code; values are bound
        return sql, {**self._params, "ev_names": list(names)}

    def evidence(
        self, keys: Sequence[TraceKey], names: Iterable[str] = ()
    ) -> Statement:
        """Two kinds of row (``ev_part``) of the traces ``keys``: one 'trace'
        row each, which says it was read, and its distinct candidate spans.

        Of the candidates that differ only in their first link, the value of
        ``_LINKS[0]``, at most ``EVIDENCE_CAP`` and one more are returned.
        Every other candidate is, so a cut always leaves more than
        ``EVIDENCE_CAP`` first links, which ``_decide`` withholds. With
        ``names``, one 'session' row more for each session id of ``names`` and
        project: ``ev_traces``, the traces that name it in the window."""
        scope = (
            "project_id IN {ev_key_projects:Array(String)} "
            "AND trace_id IN {ev_key_traces:Array(String)} AND is_deleted = 0"
        )
        columns, blanks = _evidence_columns()
        # A LIMIT BY on an arm of the UNION would cut the whole of it, so it
        # stays inside the arm's own subquery.
        alike = ", ".join(
            [
                "ev_project_id",
                "ev_trace_id",
                f"indexOf({_array(_NO_VALUE)}, ev_values[1]) > 0",
                "arraySlice(ev_values, 2)",
                *(name for name in columns if name != "ev_values"),
            ]
        )
        params: dict[str, Any] = {
            "ev_key_projects": sorted({project for project, _ in keys}),
            "ev_key_traces": list(dict.fromkeys(trace for _, trace in keys)),
        }
        no_session = listing = ""
        if names := list(names):
            params |= {**self._params, "ev_names": names}
            no_session = f", '' AS ev_session, {_NO_TEXTS} AS ev_traces"
            listing = f"""
            UNION ALL
            SELECT 'session' AS ev_part, project_id AS ev_project_id,
                '' AS ev_trace_id, {", ".join(f"{v} AS {n}" for n, v in blanks.items())},
                session_id AS ev_session, groupUniqArray(trace_id) AS ev_traces
            FROM spans WHERE {_NAMED_SPANS}
            GROUP BY project_id, session_id"""  # noqa: S608 - as below

        def listed(values: Mapping[str, str]) -> str:
            return ",\n                ".join(
                f"{value} AS {name}" for name, value in values.items()
            )

        sql = f"""
        SELECT * FROM (
            SELECT 'trace' AS ev_part, project_id AS ev_project_id,
                trace_id AS ev_trace_id, {listed(blanks)}{no_session}
            FROM spans WHERE {scope}
            GROUP BY project_id, trace_id
            UNION ALL
            SELECT 'span' AS ev_part, ev_project_id, ev_trace_id,
                {", ".join(columns)}{no_session}
            FROM (
                SELECT * FROM (
                    SELECT DISTINCT project_id AS ev_project_id,
                    trace_id AS ev_trace_id,
                {listed(columns)}
                    FROM spans WHERE {scope} AND {_candidate_sql()}
                ) AS found
                LIMIT {recordings.EVIDENCE_CAP + 1} BY {alike}
            ) AS candidates{listing}
        ) AS parts
        """  # noqa: S608 - fragments built in code; values are bound
        return sql, params

    # --- The read ------------------------------------------------------------

    def read_evidence(
        self, *, execute: EvidenceExecute, deadline: ReadDeadline
    ) -> TraceEvidence:
        """The page's evidence (``TraceEvidence``): what each trace names
        (``elements``) or why it is withheld unread (``strict``), the traces of
        each session (``session_traces``), and the sessions withheld as a whole
        (``strict_sessions``). A failure other than a statement's own overrun,
        and a page session or trace with no verdict, raises."""

        def run(statement: Statement) -> list[dict[str, Any]] | None:
            """The rows, or ``None`` where the statement overran."""
            sql, params = statement
            settings = {"max_result_bytes": recordings.EVIDENCE_MAX_RESULT_BYTES}
            try:
                return execute(sql, params, settings, deadline.remaining_ms())
            except Exception as exc:
                if not is_evidence_overrun(exc):
                    raise
                logger.info("session_evidence_overrun", error_type=type(exc).__name__)
                return None

        names = self._names(run(self.aliases()))
        probed = run(self.probe(names))
        if probed is None or len(probed) > MAX_PAGE_TRACES:
            # The page cannot be counted: no session of it is read.
            logger.info("session_evidence_set_aside", sessions=len(self._sessions))
            return TraceEvidence(strict_sessions=frozenset(self._sessions))
        traces = self._traces(probed, names)
        strict_sessions = _set_aside(traces)
        if strict_sessions:
            logger.info("session_evidence_set_aside", sessions=len(strict_sessions))
        kept = {
            session: frozenset(sizes)
            for session, sizes in traces.items()
            if session not in strict_sessions
        }
        keys = sorted({key for found in kept.values() for key in found})
        elements: dict[TraceKey, tuple[SpanEvidence, ...]] = {}
        strict: dict[TraceKey, str] = {}
        # The traces each session has when the last trace is read.
        latest: dict[str, set[TraceKey]] = {}
        for start in range(0, len(keys), INDEXED_IDS):
            part = keys[start : start + INDEXED_IDS]
            last = start + INDEXED_IDS >= len(keys)
            rows = run(self.evidence(part, names if last else ()))
            if rows is not None:
                _decide(rows, part, elements, strict)
                if last:
                    latest = self._listed(rows, names)
                continue
            for key in part:
                rows = run(self.evidence([key]))
                if rows is None:
                    strict[key] = STRICT_CAP_OVERRUN
                else:
                    _decide(rows, [key], elements, strict)
            if last:
                # Its listing was lost with it: ask the probe once more.
                probed = run(self.probe(names))
                if probed is None or len(probed) > MAX_PAGE_TRACES:
                    return TraceEvidence(strict_sessions=frozenset(self._sessions))
                latest = {
                    session: set(sizes)
                    for session, sizes in self._traces(probed, names).items()
                }
        # A trace that joined a session after the first probe was not read. One
        # that is gone is no reason to trust the list, so it counts as well.
        changed = {
            session for session, found in kept.items() if latest[session] != found
        }
        if changed:
            logger.info("session_evidence_traces_changed", sessions=len(changed))
        return TraceEvidence(
            elements=elements,
            strict=strict,
            session_traces={
                session: found
                for session, found in kept.items()
                if session not in changed
            },
            strict_sessions=frozenset(strict_sessions | changed),
        )

    def _names(self, remapped: Iterable[Mapping[str, Any]] | None) -> dict[str, str]:
        """Every id a span of the page can name its session by -> that page
        session. The ids of one remap group are one session, known by the
        smallest old id; a page session that is not its group's own id gets no
        name, so it is found missing."""
        if remapped is None:
            raise TraceEvidenceUnavailable("session remap unavailable")
        groups: dict[str, set[str]] = {}
        for row in remapped:
            groups.setdefault(str(row["new_id"]), set()).add(str(row["old_id"]))
        names: dict[str, str] = {}
        for new, olds in groups.items():
            names.update(dict.fromkeys((new, *olds), min(olds)))
        wanted = set(self._sessions)
        names.update({one: one for one in wanted if one not in names})
        return {name: session for name, session in names.items() if session in wanted}

    def _traces(
        self, rows: Iterable[Mapping[str, Any]], names: Mapping[str, str]
    ) -> dict[str, dict[TraceKey, int]]:
        """The rows of each trace of each page session."""
        traces: dict[str, dict[TraceKey, int]] = {}
        for row in rows:
            session = names[str(row["ev_session"])]
            key = trace_evidence_key(row["ev_project_id"], row["ev_trace_id"])
            # A session id of one project can be in use in another.
            if (key[0], session) in self._pairs:
                traces.setdefault(session, {})[key] = int(row["ev_rows"])
        if missing := [one for one in self._sessions if one not in traces]:
            logger.warning("session_evidence_row_missing", sessions=len(missing))
            raise TraceEvidenceUnavailable("session evidence row missing")
        return traces

    def _listed(
        self, rows: Iterable[Mapping[str, Any]], names: Mapping[str, str]
    ) -> dict[str, set[TraceKey]]:
        """The traces of each page session, by the 'session' rows of ``rows``."""
        traces: dict[str, set[TraceKey]] = {one: set() for one in self._sessions}
        for row in rows:
            if row["ev_part"] != "session":
                continue
            session = names[str(row["ev_session"])]
            for trace in row["ev_traces"]:
                key = trace_evidence_key(row["ev_project_id"], trace)
                if (key[0], session) in self._pairs:
                    traces[session].add(key)
        return traces


def _set_aside(traces: Mapping[str, Mapping[TraceKey, int]]) -> set[str]:
    """The sessions served in strict mode by the size rules: each whose
    largest trace is over ``EVIDENCE_MAX_ROWS``, then the largest of the rest
    (ties by session id) until the rest fit ``EVIDENCE_PAGE_ROWS``."""
    strict = {
        session
        for session, sizes in traces.items()
        if max(sizes.values()) > recordings.EVIDENCE_MAX_ROWS
    }
    totals = {
        session: sum(sizes.values())
        for session, sizes in traces.items()
        if session not in strict
    }
    total = sum(totals.values())
    for session in sorted(totals, key=lambda one: (-totals[one], one)):
        if total <= recordings.EVIDENCE_PAGE_ROWS:
            break
        strict.add(session)
        total -= totals[session]
    return strict


def _decide(
    rows: Iterable[Mapping[str, Any]],
    keys: Sequence[TraceKey],
    elements: dict[TraceKey, tuple[SpanEvidence, ...]],
    strict: dict[TraceKey, str],
) -> None:
    """Enter what each of ``keys`` names, or that it names too much to hold: more
    than ``EVIDENCE_CAP`` things, or first links, where the statement may have
    left some out."""
    wanted = set(keys)
    read: set[TraceKey] = set()
    spans: dict[TraceKey, list[Mapping[str, Any]]] = {}
    for row in rows:
        key = trace_evidence_key(row["ev_project_id"], row["ev_trace_id"])
        # Trace ids repeat across projects; only the asked pairs are decided.
        if key not in wanted:
            continue
        if row["ev_part"] == "trace":
            read.add(key)
        else:
            spans.setdefault(key, []).append(row)
    if read != wanted:
        logger.warning("session_evidence_row_missing", traces=len(wanted - read))
        raise TraceEvidenceUnavailable("trace evidence row missing")
    for key in keys:
        found = spans.get(key, ())
        first_links = {row["ev_values"][0] for row in found}.difference(_NO_VALUE)
        named = {
            one: None
            for one in map(span_evidence, found)
            if one.links or one.provider_call_id or one.origin
        }
        if max(len(first_links), len(named)) > recordings.EVIDENCE_CAP:
            strict[key] = STRICT_OVERFLOW
        else:
            elements[key] = tuple(named)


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
    given, the ``window`` the page's hydration was read in
    (``hydration_window``): traces are found over the wider of it and the
    window the filters give, so they hold every trace the hydration could.
    Anything that keeps the statements from being built raises
    ``TraceEvidenceUnavailable``: the page is not served.
    """
    try:
        pairs = [
            (session_evidence_key(project), session_evidence_key(session))
            for project, session in candidates
        ]
        if not pairs or len(pairs) > MAX_PAGE_SESSIONS:
            raise ValueError("session evidence scope out of bounds")
        projects = [
            session_evidence_key(item) for item in project_ids or (project_id,) if item
        ]
        if any(project not in projects or not session for project, session in pairs):
            raise ValueError("session evidence scope outside its projects")
        filtered = SkillEvidenceWindow.from_filters(
            [
                item
                for item in filters
                if is_time_filter(item)
                # What a request excludes narrows its rows, not where to look.
                and (item.get("filter_config") or {}).get("filter_op")
                not in {"not_between", "not_equals"}
            ]
        ).params
        start, end = filtered[WINDOW_START], filtered[WINDOW_END]
        if window is not None:
            start, end = min(start, int(window[0])), max(end, int(window[1]))
        return SessionTraceEvidenceQuery(pairs, projects, (start, end))
    except Exception as exc:  # noqa: BLE001 - no statements: no verdict
        logger.warning(
            "session_evidence_statements_unavailable", error_type=type(exc).__name__
        )
        raise TraceEvidenceUnavailable("session evidence unavailable") from exc


__all__ = [
    "MAX_PAGE_SESSIONS",
    "MAX_PAGE_TRACES",
    "SessionTraceEvidenceQuery",
    "evidence_execute",
    "hydration_window",
    "is_evidence_overrun",
    "session_evidence_key",
    "session_trace_evidence_query",
    "span_evidence",
]
