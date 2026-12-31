"""The session list's recording gate on TrajectDB: each session of a page is
decided by every live span of every trace it holds, and by what those spans
named before they were replaced.

The page is the real one: its sessions, messages and root attributes are read
from spans stored by the production writer. The root of each trace holds
``RECORDING_URL`` in an attribute and in its input, so a session served as
stored shows it three times. A session with any withheld trace is served in
strict mode, with no URL at all, its messages included; every other session of
the page is served as stored. A page that is too large to count is served with
every session of it in strict mode. A read that reaches no verdict leaves the
page unavailable.

An organization the request does not name withholds every trace that names a
call, so most cases here need no simulation run: a trace with a link is
withheld, a trace with none is kept.

The store is never reset, so every test has a project of its own. The helpers
are shared with ``test_recording_failure_paths`` and
``test_recording_large_traces``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from django.db import transaction

from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tracer.services import simulation_recordings
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.simulation_recordings import (
    PROVENANCE_TABLE,
    TraceEvidenceUnavailable,
    trace_evidence_key,
)
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbRateLimitError,
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
)
from tracer.services.trajectdb.query_builders import session_trace_evidence
from tracer.services.trajectdb.query_builders.session_trace_evidence import (
    SESSION_REMAP,
    session_trace_evidence_query,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.skill_bounds import WINDOW_END, WINDOW_START
from tracer.tests._tdb_seed import seed_spans

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

LINK_KEY = "fi.simulator.call_execution_id"
START = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(
    hours=6
)
WALL_MS = 60_000
RECORDING_URL = "https://recordings.example.test/session-call.wav"
# How often a session served as stored shows the URL: an attribute, the first
# message and the last one.
STORED = 3
UNAVAILABLE = (
    "error",
    503,
    "Session data is temporarily unavailable. Please retry.",
    "service_unavailable",
)


def statement_kind(sql: str) -> str:
    """Which statement of the session read ``sql`` is."""
    if PROVENANCE_TABLE in sql:
        return "provenance"
    if "AS ev_part" in sql:
        return "evidence"
    if "AS ev_session" in sql:
        return "probe"
    assert SESSION_REMAP in sql, sql
    return "aliases"


def memory_overrun() -> Exception:
    """A statement over the server's memory limit."""
    return TrajectDbRateLimitError("memory limit exceeded", status=400, code=241)


# Failures that say nothing about the traces, so no verdict is reached.
FAILURES: dict[str, Callable[[], Exception]] = {
    "deadline": lambda: ReadDeadlineExceeded("read deadline exceeded"),
    "server-timeout": lambda: TrajectDbTimeoutError("timeout exceeded", code=159),
    "unavailable": lambda: TrajectDbUnavailableError("draining", status=503),
    "connection": lambda: TrajectDbConnectionError("reset"),
}


class SessionStore:
    """Sessions in the test's TrajectDB, and the executor of their evidence
    read: each statement goes to the store and is recorded, unless a fault acts
    on it.

    ``fail`` raises an error for each statement of a kind. ``overrun`` answers
    every statement that lists one of these traces with a memory overrun, and
    ``unseen`` takes the sessions out of the probe's answer.
    """

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.fail: dict[str, Exception] = {}
        self.overrun: set[str] = set()
        self.unseen: set[str] = set()

    # --- Rows ---------------------------------------------------------------

    @staticmethod
    def span(
        project: str,
        session: str,
        trace: str,
        *,
        parent: str | None = None,
        attributes: dict[str, Any] | None = None,
        at: datetime = START,
        **values: Any,
    ) -> dict[str, Any]:
        return {
            "id": uuid.uuid4().hex[:16],
            "trace_id": trace,
            "project_id": project,
            "org_id": str(uuid.uuid4()),
            "parent_span_id": parent,
            "trace_session_id": session,
            "name": "span",
            "observation_type": "span",
            "status": "OK",
            "start_time": at,
            "end_time": at + timedelta(seconds=1),
            "latency_ms": 1_000,
            "span_attributes": attributes or {},
            "metadata": {},
            "created_at": at,
            "updated_at": at,
            **values,
        }

    def root(self, project: str, session: str, trace: str, **values: Any) -> dict:
        """A trace's root, which holds the recording in both places."""
        attributes = {"recording_url": RECORDING_URL, **values.pop("attributes", {})}
        values.setdefault("input", f"Listen at {RECORDING_URL}")
        return self.span(project, session, trace, attributes=attributes, **values)

    def trace(
        self,
        project: str,
        session: str,
        *,
        spans: int = 1,
        link: Any = None,
        root_attributes: dict[str, Any] | None = None,
        child: dict[str, Any] | None = None,
    ) -> str:
        """One trace of ``session``: a root and child spans, ``spans`` in all.
        With ``link`` the last child names that call; ``child`` holds fields of
        one more span. Returns the trace id."""
        trace = str(uuid.uuid4())
        root = self.root(project, session, trace, attributes=root_attributes or {})
        children = [
            self.span(project, session, trace, parent=root["id"])
            for _ in range(spans - 1)
        ]
        if link is not None:
            assert children, "the link sits on a child"
            children[-1]["span_attributes"] = {LINK_KEY: str(link)}
        if child is not None:
            children.append(
                self.span(project, session, trace, parent=root["id"], **child)
            )
        seed_spans([root, *children])
        return trace

    def traces(self, project: str, session: str, *, count: int) -> list[str]:
        """``count`` one-span traces of ``session``."""
        ids = [str(uuid.uuid4()) for _ in range(count)]
        seed_spans([self.root(project, session, trace) for trace in ids])
        return ids

    # --- The executor ---------------------------------------------------------

    def execute(
        self, sql: str, params: Any, settings: Any, timeout_ms: int
    ) -> list[dict[str, Any]]:
        kind = statement_kind(sql)
        self.sent.append((sql, dict(params), dict(settings)))
        if kind in self.fail:
            raise self.fail[kind]
        if self.overrun.intersection(params.get("ev_key_traces", ())):
            raise memory_overrun()
        rows = session_trace_evidence.evidence_execute(
            sql, params, settings, timeout_ms
        )
        if kind == "probe":
            return [row for row in rows if row["ev_session"] not in self.unseen]
        return rows

    def kinds(self) -> list[str]:
        return [statement_kind(sql) for sql, _params, _settings in self.sent]

    def read_traces(self) -> list[list[str]]:
        """The traces each evidence statement listed, in the order sent."""
        return [
            params["ev_key_traces"]
            for sql, params, _settings in self.sent
            if statement_kind(sql) == "evidence"
        ]


@pytest.fixture
def store() -> SessionStore:
    return SessionStore()


def new_ids(count: int) -> list[str]:
    return [str(uuid.uuid4()) for _ in range(count)]


def window() -> list[dict[str, Any]]:
    bounds = (START - timedelta(hours=1), START + timedelta(hours=1))
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [bound.isoformat() for bound in bounds],
            },
        }
    ]


def request_of(organization: Any = None) -> Any:
    """A request in ``organization``. With none, the request names no
    organization: every trace with evidence is withheld, and no call lookup
    is asked."""
    return SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )


def serve(
    sessions: list[str],
    *,
    project: str,
    execute: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    organization: Any = None,
) -> Any:
    """Serve one page of all of ``project`` through the session list view, whose
    evidence read runs with ``execute``. Returns the view's outcome."""
    from tracer.views.trace_session import TraceSessionView

    view = TraceSessionView.__new__(TraceSessionView)
    view._gm = SimpleNamespace(
        success_response=lambda payload: ("ok", payload),
        custom_error_response=lambda status, message, code: (
            "error",
            status,
            message,
            code,
        ),
        bad_request=lambda message: ("bad_request", message),
    )
    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)
    return view._list_sessions_page(
        request_of(organization),
        project,
        None,
        TrajectDbQueryService(),
        {
            "filters": window(),
            "sort_params": [],
            "page_number": 0,
            "page_size": len(sessions),
        },
        read_deadline=ReadDeadline.start(WALL_MS),
    )


def served(outcome: Any) -> dict[str, str]:
    """Each session of a served page, as its row is served (JSON text)."""
    assert outcome[0] == "ok", outcome
    return {
        row["session_id"]: json.dumps(row, default=str) for row in outcome[1]["table"]
    }


def recordings(outcome: Any) -> dict[str, int]:
    """How often each session of a served page shows the recording."""
    return {
        session: row.count(RECORDING_URL) for session, row in served(outcome).items()
    }


def assert_strict(outcome: Any, sessions: Iterable[str]) -> None:
    """These sessions are served, and with no URL of any kind."""
    rows = served(outcome)
    for session in sessions:
        assert json.loads(rows[session])["session_id"] == session
        assert "://" not in rows[session]


# --- The statements read every span ----------------------------------------------


def test_session_statements_read_every_row_and_bound_time_only_to_derive_keys() -> None:
    project = str(uuid.uuid4())
    first, second = new_ids(2)
    query = session_trace_evidence_query(
        project_id=project,
        project_ids=None,
        filters=window(),
        candidates=[(project, first), (project, second)],
    )
    keys = [(project, trace) for trace in new_ids(2)]
    probe, probe_params = query.probe([first, second])
    evidence, evidence_params = query.evidence(keys)

    # Time bounds only which traces are found. How large one is, and what its
    # spans name, is read over all of its live spans.
    named, counted = probe.split("INNER JOIN")
    assert "start_ns" in named
    assert "start_ns" not in counted and "start_ns" not in evidence
    assert not {WINDOW_START, WINDOW_END} & set(evidence_params)
    assert {WINDOW_START, WINDOW_END} < set(probe_params)
    # Every read asks for one row more than it accepts, so a cut answer is seen.
    assert f"LIMIT {session_trace_evidence.MAX_PAGE_TRACES + 1}" in probe
    assert f"LIMIT {simulation_recordings.EVIDENCE_CAP + 1} BY" in evidence
    # Ids are bound, never written into the text.
    for one in (project, first, second, *(trace for _, trace in keys)):
        assert one not in probe and one not in evidence
    assert query.probe([first])[0] == probe


def test_a_link_outside_the_page_window_still_withholds_the_session(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    linked, plain = sessions = new_ids(2)
    long_before = START - timedelta(days=40)
    for session, attributes in (
        (linked, {LINK_KEY: str(uuid.uuid4())}),
        (plain, {}),
    ):
        store.trace(
            project,
            session,
            spans=2,
            child={"attributes": attributes, "at": long_before},
        )

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert_strict(outcome, [linked])
    assert recordings(outcome) == {linked: 0, plain: STORED}


def test_session_evidence_matches_the_evidence_read_by_trace_key(
    store: SessionStore,
) -> None:
    # The session page and every other surface decide a trace alike, also by a
    # link in JSON text that was quoted once more.
    project = str(uuid.uuid4())
    first, second = new_ids(2)
    call = str(uuid.uuid4())
    document = json.dumps({"call_execution_id": call})
    linked = store.trace(
        project,
        first,
        child={"attributes": {"metadata": "\n" + json.dumps("\t" + document)}},
    )
    plain = store.trace(project, second)
    query = session_trace_evidence_query(
        project_id=project,
        project_ids=None,
        filters=window(),
        candidates=[(project, first), (project, second)],
    )
    keys = [trace_evidence_key(project, trace) for trace in (linked, plain)]

    by_session, by_key = (
        simulation_recordings.read_trace_evidence(
            scope,
            execute=session_trace_evidence.evidence_execute,
            deadline=ReadDeadline.start(WALL_MS),
        )
        for scope in (query, keys)
    )

    assert by_session.elements == by_key.elements
    assert by_session.strict == by_key.strict == {}
    (named,) = by_session.elements[keys[0]]
    assert named.links == {call}
    assert by_session.elements[keys[1]] == ()
    assert by_session.session_traces == {
        first: frozenset({keys[0]}),
        second: frozenset({keys[1]}),
    }


# --- A read that fails serves nothing ----------------------------------------------


def test_statements_that_cannot_be_built_leave_the_page_unavailable(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    (session,) = sessions = new_ids(1)
    # A session outside the projects of the request is never looked up.
    with pytest.raises(TraceEvidenceUnavailable) as raised:
        session_trace_evidence_query(
            project_id=project,
            project_ids=None,
            filters=window(),
            candidates=[(str(uuid.uuid4()), session)],
        )
    assert isinstance(raised.value.__cause__, ValueError)

    store.trace(project, session)

    def unbuildable(*_args: Any) -> Any:
        raise TypeError("no statements")

    monkeypatch.setattr(
        session_trace_evidence.SkillEvidenceWindow, "from_filters", unbuildable
    )
    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    # The gate is not skipped.
    assert outcome == UNAVAILABLE
    assert store.sent == []


@pytest.mark.parametrize("statement", ["aliases", "probe", "evidence", "provenance"])
@pytest.mark.parametrize("failure", list(FAILURES))
def test_session_evidence_failure_never_serves_urls(
    store: SessionStore,
    monkeypatch: pytest.MonkeyPatch,
    statement: str,
    failure: str,
) -> None:
    project = str(uuid.uuid4())
    sessions = new_ids(2)
    for session in sessions:
        store.trace(project, session)
    # Keep twin: with no fault every session is served as stored.
    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )
    assert recordings(outcome) == dict.fromkeys(sessions, STORED)
    assert store.kinds() == ["aliases", "probe", "evidence", "provenance"]

    store.sent.clear()
    store.fail = {statement: FAILURES[failure]()}
    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert outcome == UNAVAILABLE
    assert store.kinds()[-1] == statement


def test_a_page_session_the_probe_finds_nothing_of_leaves_the_page_unavailable(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    kept, unseen = sessions = new_ids(2)
    for session in sessions:
        store.trace(project, session)
    store.unseen = {unseen}

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert outcome == UNAVAILABLE
    assert store.kinds() == ["aliases", "probe"]


# --- When the evidence is read --------------------------------------------------------


def test_organization_without_calls_reads_no_evidence(
    store: SessionStore, organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    (session,) = sessions = new_ids(1)
    store.trace(project, session)

    outcome = serve(
        sessions,
        project=project,
        execute=store.execute,
        monkeypatch=monkeypatch,
        organization=organization,
    )

    assert store.sent == []
    assert recordings(outcome) == {session: STORED}


def test_page_row_naming_a_link_reads_evidence_in_an_organization_without_calls(
    store: SessionStore, organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    linked, other = sessions = new_ids(2)
    # A link naming no call of the organization: it cannot be checked, so its
    # session is withheld.
    store.trace(project, linked, root_attributes={LINK_KEY: str(uuid.uuid4())})
    store.trace(project, other)

    outcome = serve(
        sessions,
        project=project,
        execute=store.execute,
        monkeypatch=monkeypatch,
        organization=organization,
    )

    assert store.kinds() == ["aliases", "probe", "evidence", "provenance"]
    assert_strict(outcome, [linked])
    assert recordings(outcome) == {linked: 0, other: STORED}


# --- What withholds a session -----------------------------------------------------------


def test_session_with_one_withheld_trace_is_strict(
    store: SessionStore,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    project = str(uuid.uuid4())
    mixed, plain = sessions = new_ids(2)
    store.trace(project, mixed, spans=2)
    store.trace(project, mixed, spans=3, link=call.id)
    store.trace(project, plain, spans=2)

    outcome = serve(
        sessions,
        project=project,
        execute=store.execute,
        monkeypatch=monkeypatch,
        organization=organization,
    )

    assert_strict(outcome, [mixed])
    assert recordings(outcome) == {mixed: 0, plain: STORED}


def test_session_whose_link_was_overwritten_stays_strict(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # TrajectDB keeps one state of a span: the name its earlier state had is
    # found in what was recorded with it.
    project = str(uuid.uuid4())
    replaced, plain = sessions = new_ids(2)
    trace = str(uuid.uuid4())
    first = store.root(project, replaced, trace, attributes={LINK_KEY: new_ids(1)[0]})
    seed_spans([first])
    seed_spans([{**store.root(project, replaced, trace), "id": first["id"]}])
    store.trace(project, plain)

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert_strict(outcome, [replaced])
    assert recordings(outcome) == {replaced: 0, plain: STORED}


def test_session_holding_a_trace_over_the_bound_is_strict(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    over, kept = sessions = new_ids(2)
    store.trace(project, over, spans=6)
    store.trace(project, kept)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 5)

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert_strict(outcome, [over])
    assert recordings(outcome) == {over: 0, kept: STORED}


def test_large_session_with_no_evidence_keeps_urls(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each trace is under the per-trace bound; the session's traces together
    # are over it, and the page is within its budget.
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    project = str(uuid.uuid4())
    large, small = sessions = new_ids(2)
    for _ in range(3):
        store.trace(project, large, spans=3)
    store.trace(project, small)

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert recordings(outcome) == {large: STORED, small: STORED}
    assert store.kinds() == ["aliases", "probe", "evidence", "provenance"]


def test_session_page_over_the_page_budget_sets_aside_the_largest_session(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 6)
    project = str(uuid.uuid4())
    largest, middle, smallest = sessions = new_ids(3)
    store.trace(project, largest, spans=5)
    fitting = {
        store.trace(project, middle, spans=3),
        store.trace(project, smallest, spans=2),
    }

    for _ in range(2):
        store.sent.clear()
        outcome = serve(
            sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
        )

        # Every retry sets aside the same session, before any is read.
        assert_strict(outcome, [largest])
        assert recordings(outcome) == {largest: 0, middle: STORED, smallest: STORED}
        (read,) = store.read_traces()
        assert set(read) == fitting


def test_an_overrunning_statement_is_read_again_one_trace_at_a_time(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    dense, linked, sparse = sessions = new_ids(3)
    store.overrun = {store.trace(project, dense, spans=4)}
    named = store.trace(project, linked, spans=2, link=uuid.uuid4())
    plain = store.trace(project, sparse)

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    # The trace that overruns alone is withheld; the others are still decided.
    assert_strict(outcome, [dense, linked])
    assert recordings(outcome) == {dense: 0, linked: 0, sparse: STORED}
    together, *alone = store.read_traces()
    assert set(together) == {*store.overrun, named, plain}
    assert sorted(alone) == sorted([one] for one in together)


@pytest.mark.parametrize("joins", ["span", "trace"])
def test_trace_joining_a_session_between_reads_is_gated(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch, joins: str
) -> None:
    project = str(uuid.uuid4())
    joined, other = sessions = new_ids(2)
    known = store.trace(project, joined)
    store.trace(project, other)
    link = {LINK_KEY: str(uuid.uuid4())}
    added: list[str] = []

    def execute(sql: str, params: Any, settings: Any, timeout_ms: int) -> Any:
        rows = store.execute(sql, params, settings, timeout_ms)
        if statement_kind(sql) == "probe" and not added:
            # A link joins the session after its probe.
            added.append(known if joins == "span" else str(uuid.uuid4()))
            seed_spans([store.span(project, joined, added[0], attributes=link)])
        return rows

    outcome = serve(sessions, project=project, execute=execute, monkeypatch=monkeypatch)

    assert added
    assert_strict(outcome, [joined])
    assert recordings(outcome) == {joined: 0, other: STORED}


def test_session_page_with_more_trace_keys_than_one_statement_can_hold_is_gated(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = str(uuid.uuid4())
    crowded, other = sessions = new_ids(2)
    traces = store.traces(project, crowded, count=2_400)
    linked = store.trace(project, crowded, spans=2, link=uuid.uuid4())
    kept = store.trace(project, other)

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert_strict(outcome, [crowded])
    assert recordings(outcome) == {crowded: 0, other: STORED}
    # Every trace of the page was read, each once, in statements short enough
    # to use the index.
    batches = store.read_traces()
    assert len(batches) > 1
    assert max(map(len, batches)) <= session_trace_evidence.INDEXED_IDS
    assert sorted(one for batch in batches for one in batch) == sorted(
        [*traces, linked, kept]
    )


def test_crowded_session_with_no_evidence_keeps_urls(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep twin of the test above.
    project = str(uuid.uuid4())
    (crowded,) = sessions = new_ids(1)
    store.traces(project, crowded, count=2_400)

    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    assert recordings(outcome) == {crowded: STORED}


# --- A page too large for its probe -----------------------------------------------------


@pytest.mark.parametrize("reason", ["memory", "too-many-traces"])
def test_a_page_whose_probe_overruns_is_strict(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    project = str(uuid.uuid4())
    sessions = new_ids(3)
    for session in sessions:
        store.trace(project, session, spans=2)
    # Keep twin: counted, the page is read and served as stored.
    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )
    assert recordings(outcome) == dict.fromkeys(sessions, STORED)
    assert store.kinds() == ["aliases", "probe", "evidence", "provenance"]

    store.sent.clear()
    if reason == "memory":
        store.fail = {"probe": memory_overrun()}
    else:
        monkeypatch.setattr(session_trace_evidence, "MAX_PAGE_TRACES", 2)
    outcome = serve(
        sessions, project=project, execute=store.execute, monkeypatch=monkeypatch
    )

    # The page is served, every session's row included, with no URL in any, and
    # no session is probed or read alone.
    assert set(served(outcome)) == set(sessions)
    assert_strict(outcome, sessions)
    assert store.kinds() == ["aliases", "probe"]


# --- Postgres lookups on the request thread -----------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_session_link_on_a_child_span_to_a_call_made_in_the_request_transaction_is_read_on_the_request_thread(
    store: SessionStore,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = str(uuid.uuid4())
    (session,) = sessions = new_ids(1)
    with transaction.atomic():
        # The call, whose run keeps its recordings, exists only in this
        # transaction: a lookup on another connection does not see it.
        _run_test, _, (call,) = _voice_run(organization, workspace)
        store.trace(project, session, spans=2, link=call.id)

        outcome = serve(
            sessions,
            project=project,
            execute=store.execute,
            monkeypatch=monkeypatch,
            organization=organization,
        )

    # The organization's call was seen, so the session's traces were read.
    assert store.kinds() == ["aliases", "probe", "evidence", "provenance"]
    # The child span's link resolved to the call, whose run keeps recordings.
    assert recordings(outcome) == {session: STORED}
