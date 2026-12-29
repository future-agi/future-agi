"""The session list's recording gate: each session of a page is decided by
every physical row of every trace it holds, read with the page's own
statements.

The statements run on the real v2 ``spans`` table, built from
``002_spans_v2.sql``, ``013_attributes_extra_as_string.sql`` and
``019_id_remap.sql``, with merges stopped, so every version of a row stays a
physical row. The page's selection and hydration are answered by stand-ins;
each session's root attributes and both of its messages hold a recording URL.
A session with any withheld trace is served in strict mode, with no URL at
all, its messages included; every other session of the page is served as
stored. A page whose size probe overruns a per-query cap is served with every
session of it in strict mode. A read that reaches no verdict leaves the page
unavailable.

An organization the request does not name withholds every trace that names
a call, so most cases here need no Postgres: a trace with a link is withheld,
a trace with none is kept.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.db import transaction

from conftest import _ch_test_native_client, _ch_test_owned_database
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tracer.services import simulation_recordings
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.clickhouse.v2.query_builders import session_trace_evidence
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.session_trace_evidence import (
    REST_BUCKET,
    SessionCell,
    session_trace_evidence_query,
)
from tracer.services.simulation_recordings import (
    TraceEvidenceUnavailable,
    evidence_statement,
    trace_evidence_key,
)
from tracer.tests._base_list_parity import filters, old_session_builder
from tracer.tests.test_recording_evidence_sql_equivalence import (
    _legacy_evidence_aliases_sql,
)
from tracer.tests.test_session_list_bounded_view import (
    _builder_class_mock,
    _view_and_request,
)

pytestmark = pytest.mark.integration

SCHEMA = Path(__file__).parents[1] / "services" / "clickhouse" / "v2" / "schema"
START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
WALL_MS = 60_000
RECORDING_URL = "https://recordings.example.test/session-call.wav"
UNAVAILABLE = (
    "error",
    503,
    "Session data is temporarily unavailable. Please retry.",
    "service_unavailable",
)

_INSERT = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "parent_span_id, trace_session_id, name, attrs_string, _version) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "%(trace)s, concat(%(span)s, toString(number)), %(parent)s, "
    "toUUID(%(session)s), 'span', "
    "mapFromArrays(CAST(%(s_keys)s, 'Array(String)'), "
    "CAST(%(s_values)s, 'Array(String)')), 1 "
    "FROM numbers(%(count)s)"
)
# Many one-span traces of one session, each its own root.
_INSERT_TRACES = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "parent_span_id, trace_session_id, name, _version) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "concat(%(trace)s, '-', toString(1000000 + number)), 'root', '', "
    "toUUID(%(session)s), 'span', 1 "
    "FROM numbers(%(count)s)"
)


def _kind(sql):
    """Which statement of the session read ``sql`` is."""
    if "AS ev_cell_traces" in sql:
        return "probe"
    if "ev_counts.ev_rows AS ev_rows" in sql:
        return "keys"
    if "ev_named.ev_cell_sessions AS ev_sessions" in sql:
        return "cells"
    return "traces"


class _SessionStore:
    """The test ClickHouse as the evidence read's ``execute``: each statement
    is sent with its own settings and the time left, and recorded."""

    def __init__(self, client):
        self.client = client
        self.sent: list[tuple[str, dict, dict]] = []

    def execute(self, sql, params, settings, timeout_ms):
        self.sent.append((sql, params, settings))
        rows, columns = self.client.execute(
            sql,
            params,
            with_column_types=True,
            settings={**settings, "max_execution_time": timeout_ms / 1000},
        )
        names = [name for name, _type in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    def _insert(self, project, session, trace, *, span, parent, count, strings):
        self.client.execute(
            _INSERT,
            {
                "project": project,
                "start": START.strftime("%Y-%m-%d %H:%M:%S"),
                "trace": trace,
                "span": span,
                "parent": parent,
                "session": session,
                "s_keys": list(strings),
                "s_values": list(strings.values()),
                "count": count,
            },
        )

    def trace(self, project, session, *, spans=1, link=None):
        """One trace of ``session``: a root span and child spans, ``spans``
        in all; with ``link``, one child names that call. Returns its id."""
        trace = uuid.uuid4().hex
        self._insert(
            project, session, trace, span="root-", parent="", count=1, strings={}
        )
        children = spans - 1 - (1 if link else 0)
        assert children >= 0
        if children:
            self._insert(
                project,
                session,
                trace,
                span="child-",
                parent="root-0",
                count=children,
                strings={},
            )
        if link:
            self._insert(
                project,
                session,
                trace,
                span="linked-",
                parent="root-0",
                count=1,
                strings={"fi.simulator.call_execution_id": link},
            )
        return trace

    def traces(self, project, session, *, count, prefix):
        """``count`` one-span traces of ``session``, ids ``prefix-<n>``."""
        self.client.execute(
            _INSERT_TRACES,
            {
                "project": project,
                "start": START.strftime("%Y-%m-%d %H:%M:%S"),
                "trace": prefix,
                "session": session,
                "count": count,
            },
        )
        return [f"{prefix}-{1000000 + number}" for number in range(count)]


@pytest.fixture(scope="module")
def store():
    with (
        _ch_test_owned_database("test_session_evidence_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        for filename in (
            "002_spans_v2.sql",
            "013_attributes_extra_as_string.sql",
            "019_id_remap.sql",
        ):
            for sql in split_statements((SCHEMA / filename).read_text()):
                client.execute(sql)
        client.execute("ALTER TABLE spans REMOVE TTL")
        client.execute("SYSTEM STOP MERGES spans")
        yield _SessionStore(client)


def _window():
    return filters(START - timedelta(hours=1), START + timedelta(hours=1))


def _request(organization=None):
    """A request in ``organization``. With none, the request names no
    organization: every trace with evidence is withheld, and no call lookup
    is asked."""
    return SimpleNamespace(
        query_params={},
        organization=organization,
        user=SimpleNamespace(organization=organization),
    )


def _serve(sessions, *, project, request, execute, monkeypatch, attributes=None):
    """Serve one page of ``sessions`` (in page order) through the session list
    view. Its selection and hydration are answered by stand-ins: each
    session's root attributes (with ``attributes[session]``) and both of its
    messages hold ``RECORDING_URL``. Every statement of the evidence read is
    sent with ``execute``. Returns the view's outcome."""
    from tracer.views.trace_session import TraceSessionView

    view, _unused = _view_and_request()
    attributes = attributes or {}
    builder = mock.MagicMock()
    builder.supports_candidate_first_page.return_value = True
    builder.build_candidate_page_query.return_value = ("candidate page", {})
    builder.build_page_hydration_query.side_effect = lambda ids: (
        "page hydration",
        {"ids": tuple(ids)},
    )
    builder.expand_page_attribute_rows.return_value = [
        {
            "session_id": session,
            "attrs_string": {
                "recording_url": RECORDING_URL,
                **attributes.get(session, {}),
            },
            "attrs_number": {},
            "attrs_bool": {},
            "span_attributes_raw": "{}",
        }
        for session in sessions
    ]
    builder.format_sessions.side_effect = lambda rows, columns: [
        dict(zip(columns, row, strict=True)) for row in rows
    ]

    def execute_ch_query(query, params, **_kwargs):
        if query == "candidate page":
            return SimpleNamespace(
                data=[
                    {
                        "session_id": session,
                        "total_count": len(sessions),
                        "project_id": project,
                    }
                    for session in sessions
                ]
            )
        if query == "page hydration":
            return SimpleNamespace(
                data=[
                    {
                        "session_id": session,
                        "session_start": START,
                        "session_end": START,
                        "duration": 0,
                        "total_cost": 0,
                        "total_tokens": 0,
                        "traces_count": 1,
                        "first_message": f"Listen at {RECORDING_URL}",
                        "last_message": f"Listen at {RECORDING_URL}",
                    }
                    for session in params["ids"]
                ]
            )
        raise AssertionError("unexpected ClickHouse query")

    analytics = mock.MagicMock()
    analytics.execute_ch_query.side_effect = execute_ch_query
    view._fetch_session_names = mock.MagicMock(return_value={})
    view._fetch_end_user_info = mock.MagicMock(return_value={})
    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)
    with (
        mock.patch(
            "tracer.views.trace_session.SessionListQueryBuilderV2",
            _builder_class_mock(return_value=builder),
        ),
        mock.patch(
            "tracer.views.trace_session.AnnotationsLabels.objects.filter",
            return_value=[],
        ),
    ):
        return TraceSessionView._list_sessions_clickhouse(
            view,
            request,
            project_id=project,
            project=None,
            analytics=analytics,
            validated_data={
                "filters": _window(),
                "sort_params": [],
                "page_number": 0,
                "page_size": len(sessions),
            },
            read_deadline=ReadDeadline.start(WALL_MS),
        )


def _served(outcome):
    """Each session of a served page, as its row is served (JSON text)."""
    assert outcome[0] == "ok", outcome
    return {
        row["session_id"]: json.dumps(row, default=str) for row in outcome[1]["table"]
    }


class _Answers:
    """A stand-in for the trace store: records each statement; answers each
    probe with one cell of one trace per session it reads (of ``largest``
    rows where given), and each cell statement with a row that names
    nothing for each cell it reads. A statement of a kind in ``fail``
    raises that error, and a probe leaves out the sessions in ``unseen``."""

    def __init__(self, project, *, largest=None, fail=None, unseen=()):
        self.project = project
        self.largest = largest or {}
        self.fail = fail or {}
        self.unseen = set(unseen)
        self.sent: list[tuple[str, dict, dict]] = []

    def __call__(self, sql, params, settings, timeout_ms):
        self.sent.append((sql, params, settings))
        kind = _kind(sql)
        if kind in self.fail:
            raise self.fail[kind]
        if kind == "probe":
            return [
                {
                    "ev_session": session,
                    "ev_bucket": 0,
                    "ev_cell_rows": self.largest.get(session, 1),
                    "ev_cell_max_rows": self.largest.get(session, 1),
                    "ev_cell_traces": 1,
                }
                for session in params["ev_scope_sessions"]
                if session not in self.unseen
            ]
        if kind == "cells":
            return [
                {
                    "ev_project_id": self.project,
                    "ev_trace_id": f"trace-{session}",
                    "evidence_rows": 0,
                    "evidence": [],
                    "ev_bucket": bucket,
                    "ev_sessions": [session],
                }
                for session, bucket in params["ev_cells"]
                if session
            ]
        raise AssertionError("unexpected statement")


def _sessions(count):
    return [str(uuid.uuid4()) for _ in range(count)]


# --- 5.7: the session statements read every row ---------------------------------


def test_session_statements_read_every_row_and_bound_time_only_to_derive_keys():
    project = str(uuid.uuid4())
    first, second = _sessions(2)
    query = session_trace_evidence_query(
        project_id=project,
        project_ids=None,
        filters=_window(),
        candidates=[(project, first), (project, second)],
    )
    cells = [
        SessionCell(first, 3, rows=2, largest=1, traces=2),
        SessionCell(second, REST_BUCKET, counted=frozenset({5})),
    ]
    statements = [
        query.probe([first, second]),
        query.probe([first]),
        query.cells(cells),
        query.cell_keys(cells),
    ]
    fragments = query.identity_fragments()

    for sql, params in statements:
        code = re.sub(r"'(?:[^'\\]|\\.)*'", "''", sql)
        assert not re.search(r"\bLIMIT\b", code, flags=re.IGNORECASE)
        # The only version collapse is of the session id map, never of spans.
        assert set(re.findall(r"(\w+)\s+FINAL\b", sql)) == {"trace_session_id_remap"}
        assert not re.search(r"\bSETTINGS\b", sql)
        assert "GROUP BY project_id, trace_id" in sql
        # Time bounds only which keys are derived, inside the identity
        # fragments the hydration shares; the rows of a key have none.
        rest = sql
        for fragment in fragments:
            assert fragment in rest
            rest = rest.replace(fragment, "")
        assert "start_time" not in rest
        # No trace key is inlined: only the page's session ids are.
        assert "ev_pairs" not in params
        assert set(params["candidate_session_ids"]) <= {first, second}
    # Both statements over the same sessions have one text.
    assert statements[0][0] == statements[1][0]


def test_staged_session_cells_match_legacy_evidence(store):
    project = str(uuid.uuid4())
    first, second = _sessions(2)
    linked = store.trace(project, first)
    plain = store.trace(project, second)
    document = json.dumps({"call_execution_id": str(uuid.uuid4())})
    store._insert(
        project,
        first,
        linked,
        span="child-",
        parent="root-0",
        count=1,
        strings={"metadata": "\n" + json.dumps("\t" + document)},
    )
    query = session_trace_evidence_query(
        project_id=project,
        project_ids=None,
        filters=_window(),
        candidates=[(project, first), (project, second)],
    )
    cells = [SessionCell(first, REST_BUCKET), SessionCell(second, REST_BUCKET)]
    prefix, params = query._cells_prefix(cells)
    aggregates = simulation_recordings.evidence_aggregates_sql(
        simulation_recordings.EVIDENCE_CAP
    )
    # Freeze the former grouped read against the same cell identities.
    legacy_sql = f"""{prefix}
        SELECT
            ev_read.ev_project_id AS ev_project_id,
            ev_read.ev_trace_id AS ev_trace_id,
            ev_read.evidence_rows AS evidence_rows,
            ev_read.evidence AS evidence,
            ev_named.ev_cell_bucket AS ev_bucket,
            ev_named.ev_cell_sessions AS ev_sessions
        FROM (
            WITH {_legacy_evidence_aliases_sql()}
            SELECT
                project_id,
                trace_id,
                toString(project_id) AS ev_project_id,
                trace_id AS ev_trace_id,
                {aggregates}
            {query._key_rows_sql()}
        ) AS ev_read
        INNER JOIN ev_cell_keys AS ev_named
            ON ev_read.project_id = ev_named.project_id
            AND ev_read.trace_id = ev_named.trace_id"""  # noqa: S608
    settings = simulation_recordings.evidence_statement_settings(2)

    def read(sql, bindings):
        rows = store.execute(sql, bindings, settings, WALL_MS)
        assert len(rows) == 2
        return {
            row["ev_trace_id"]: (
                row["ev_project_id"],
                row["evidence_rows"],
                sorted(row["evidence"]),
                row["ev_bucket"],
                sorted(row["ev_sessions"]),
            )
            for row in rows
        }

    expected = read(legacy_sql, params)
    assert expected[linked][1] == 1 and expected[linked][-1] == [first]
    assert expected[plain][1] == 0 and expected[plain][-1] == [second]
    assert read(*query.cells(cells)) == expected


# --- I11: the statements never depend on the builder the view holds -------------


def test_a_builder_without_the_identity_fragments_leaves_the_page_unavailable(
    monkeypatch,
):
    # The frozen native builder has no identity fragment method: the
    # statements cannot be built, and the gate is not skipped.
    monkeypatch.setattr(
        session_trace_evidence, "SessionListQueryBuilderV2", old_session_builder()
    )
    project = str(uuid.uuid4())
    (session,) = _sessions(1)
    with pytest.raises(TraceEvidenceUnavailable) as raised:
        session_trace_evidence_query(
            project_id=project,
            project_ids=None,
            filters=_window(),
            candidates=[(project, session)],
        )
    assert isinstance(raised.value.__cause__, TypeError)
    answers = _Answers(project)

    outcome = _serve(
        [session],
        project=project,
        request=_request(),
        execute=answers,
        monkeypatch=monkeypatch,
    )

    assert outcome == UNAVAILABLE
    assert answers.sent == []


# --- 5.8: a read that fails serves nothing --------------------------------------


@pytest.mark.parametrize("statement", ["probe", "cells"])
@pytest.mark.parametrize(
    "error",
    [
        lambda: ReadDeadlineExceeded("read deadline exceeded"),
        lambda: ServerException("Timeout exceeded", code=ErrorCodes.TIMEOUT_EXCEEDED),
        lambda: ServerException(
            "DB::Exception: Memory limit (total) exceeded",
            code=ErrorCodes.MEMORY_LIMIT_EXCEEDED,
        ),
    ],
    ids=["deadline", "clickhouse", "server-memory"],
)
def test_session_evidence_failure_never_serves_urls(statement, error, monkeypatch):
    project = str(uuid.uuid4())
    sessions = _sessions(2)
    answers = _Answers(project, fail={statement: error()})

    outcome = _serve(
        sessions,
        project=project,
        request=_request(),
        execute=answers,
        monkeypatch=monkeypatch,
    )

    assert outcome == UNAVAILABLE
    assert [_kind(sql) for sql, _params, _settings in answers.sent][-1] == statement


def test_a_page_session_the_probe_finds_nothing_of_leaves_the_page_unavailable(
    monkeypatch,
):
    project = str(uuid.uuid4())
    kept, unseen = _sessions(2)
    answers = _Answers(project, unseen=[unseen])

    outcome = _serve(
        [kept, unseen],
        project=project,
        request=_request(),
        execute=answers,
        monkeypatch=monkeypatch,
    )

    assert outcome == UNAVAILABLE
    assert [_kind(sql) for sql, _params, _settings in answers.sent] == ["probe"]


# --- 5.17: the read condition ----------------------------------------------------


@pytest.mark.django_db
def test_organization_without_calls_reads_no_evidence(organization, monkeypatch):
    project = str(uuid.uuid4())
    (session,) = _sessions(1)
    answers = _Answers(project, fail={"probe": AssertionError("no read")})

    served = _served(
        _serve(
            [session],
            project=project,
            request=_request(organization),
            execute=answers,
            monkeypatch=monkeypatch,
        )
    )

    assert answers.sent == []
    assert served[session].count(RECORDING_URL) == 3


@pytest.mark.django_db
def test_page_row_naming_a_link_reads_evidence_in_an_organization_without_calls(
    organization, monkeypatch
):
    project = str(uuid.uuid4())
    linked, other = _sessions(2)
    answers = _Answers(project)

    served = _served(
        _serve(
            [linked, other],
            project=project,
            request=_request(organization),
            execute=answers,
            monkeypatch=monkeypatch,
            # A link naming no call of the organization: it cannot be
            # checked, so its session is withheld.
            attributes={linked: {"fi.simulator.call_execution_id": str(uuid.uuid4())}},
        )
    )

    assert [_kind(sql) for sql, _params, _settings in answers.sent] == [
        "probe",
        "cells",
    ]
    assert RECORDING_URL not in served[linked]
    assert served[other].count(RECORDING_URL) == 3


# --- 5.15b: the frozen builder's run takes the same evidence path ----------------


def _hydrated(session):
    return {
        "session_id": session,
        "session_start": START,
        "session_end": START,
        "duration": 0,
        "total_cost": 0.0,
        "total_tokens": 0,
        "traces_count": 1,
        "first_message": f"Listen at {RECORDING_URL}",
        "last_message": f"Listen at {RECORDING_URL}",
        "session_attribute_json_list": ["{}"],
        "session_attribute_string_list": [{"recording_url": RECORDING_URL}],
        "session_attribute_number_list": [{}],
        "session_attribute_bool_list": [{}],
    }


def _serve_with_builder(builder_type, sessions, *, project, execute, monkeypatch):
    """Serve one page through the session list view holding ``builder_type``:
    its own selection and hydration statements are answered by stand-ins, in
    an organization with simulation calls, and the evidence read is sent with
    ``execute``."""
    from tracer.views import trace_session

    view, request = _view_and_request()
    monkeypatch.setattr(trace_session, "SessionListQueryBuilderV2", builder_type)
    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda organization, memo=None: True,
    )

    def execute_ch_query(sql, params, **_kwargs):
        if "AS root_total_cost" in sql:
            page = params["candidate_session_ids"]
            return SimpleNamespace(data=[_hydrated(session) for session in page])
        if "total_count" in sql:
            return SimpleNamespace(
                data=[
                    {
                        "session_id": session,
                        "session_start": START,
                        "total_count": len(sessions),
                        "project_id": project,
                    }
                    for session in sessions
                ]
            )
        return SimpleNamespace(data=[])

    view._fetch_session_names = mock.Mock(return_value={})
    view._fetch_end_user_info = mock.Mock(return_value={})
    with mock.patch(
        "tracer.views.trace_session.AnnotationsLabels.objects.filter",
        return_value=[],
    ):
        return view._list_sessions_clickhouse(
            request,
            project,
            None,
            SimpleNamespace(execute_ch_query=execute_ch_query),
            {
                "filters": _window(),
                "sort_params": [],
                "page_number": 0,
                "page_size": len(sessions),
            },
            read_deadline=ReadDeadline.start(WALL_MS),
        )


def _gated(outcome):
    """How many times each session of a served page holds ``RECORDING_URL``."""
    return {
        session: row.count(RECORDING_URL) for session, row in _served(outcome).items()
    }


def test_frozen_builder_run_issues_the_same_evidence_statements(monkeypatch):
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 5)
    project = str(uuid.uuid4())
    over, kept = _sessions(2)
    runs = []
    for builder_type in (old_session_builder(), SessionListQueryBuilderV2):
        # ``over`` holds a trace over the per-trace bound.
        answers = _Answers(project, largest={over: 6})
        outcome = _serve_with_builder(
            builder_type,
            [over, kept],
            project=project,
            execute=answers,
            monkeypatch=monkeypatch,
        )
        runs.append((answers.sent, _gated(outcome)))

    (frozen_sent, frozen), (live_sent, live) = runs
    assert frozen_sent == live_sent
    assert [_kind(sql) for sql, _params, _settings in live_sent] == ["probe", "cells"]
    assert frozen == live == {over: 0, kept: 3}


def test_frozen_builder_run_reads_the_same_evidence_on_the_v2_schema(
    store, monkeypatch
):
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 5)
    project = str(uuid.uuid4())
    over, kept = _sessions(2)
    store.trace(project, over, spans=6)
    store.trace(project, kept, spans=1)
    runs = []
    for builder_type in (old_session_builder(), SessionListQueryBuilderV2):
        store.sent.clear()
        outcome = _serve_with_builder(
            builder_type,
            [over, kept],
            project=project,
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
        runs.append((list(store.sent), _gated(outcome)))

    (frozen_sent, frozen), (live_sent, live) = runs
    assert frozen_sent == live_sent
    assert [_kind(sql) for sql, _params, _settings in live_sent] == ["probe", "cells"]
    assert frozen == live == {over: 0, kept: 3}


# --- 5.14: sessions on the real schema --------------------------------------------


@pytest.mark.django_db
def test_session_with_one_withheld_trace_is_strict(
    store, organization, workspace, monkeypatch
):
    run_test, _, (call,) = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    project = str(uuid.uuid4())
    mixed, plain = _sessions(2)
    store.trace(project, mixed, spans=2)
    store.trace(project, mixed, spans=3, link=str(call.id))
    store.trace(project, plain, spans=2)

    served = _served(
        _serve(
            [mixed, plain],
            project=project,
            request=_request(organization),
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
    )

    assert RECORDING_URL not in served[mixed]
    assert served[plain].count(RECORDING_URL) == 3


def test_large_session_with_no_evidence_keeps_urls(store, monkeypatch):
    # Each trace is under the per-trace bound; the session's traces together
    # are over it, the page is within its budget and the probe within its cap.
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    project = str(uuid.uuid4())
    large, small = _sessions(2)
    for _ in range(3):
        store.trace(project, large, spans=3)
    store.trace(project, small, spans=1)
    store.sent.clear()

    served = _served(
        _serve(
            [large, small],
            project=project,
            request=_request(),
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
    )

    assert served[large].count(RECORDING_URL) == 3
    assert served[small].count(RECORDING_URL) == 3
    probes = [settings for sql, _p, settings in store.sent if _kind(sql) == "probe"]
    read_cap = simulation_recordings.EVIDENCE_PROBE_READ_ROWS
    assert [settings["max_rows_to_read"] for settings in probes] == [read_cap]


def test_session_page_over_the_page_budget_sets_aside_the_largest_session(
    store, monkeypatch
):
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 6)
    project = str(uuid.uuid4())
    largest, middle, smallest = _sessions(3)
    store.trace(project, largest, spans=5)
    store.trace(project, middle, spans=3)
    store.trace(project, smallest, spans=2)

    for _ in range(2):
        store.sent.clear()
        served = _served(
            _serve(
                [middle, largest, smallest],
                project=project,
                request=_request(),
                execute=store.execute,
                monkeypatch=monkeypatch,
            )
        )

        # Every retry sets aside the same session, before any is read.
        assert RECORDING_URL not in served[largest]
        assert served[middle].count(RECORDING_URL) == 3
        assert served[smallest].count(RECORDING_URL) == 3
        read = {
            session
            for sql, params, _settings in store.sent
            if _kind(sql) == "cells"
            for session in params["candidate_session_ids"]
        }
        assert read == {middle, smallest}


def test_session_cell_over_the_batch_rows_is_read_by_key(store, monkeypatch):
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_BATCH_ROWS", 3)
    project = str(uuid.uuid4())
    dense, sparse = _sessions(2)
    linked = store.trace(project, dense, spans=4, link=str(uuid.uuid4()))
    store.trace(project, sparse, spans=1)
    store.sent.clear()

    served = _served(
        _serve(
            [dense, sparse],
            project=project,
            request=_request(),
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
    )

    assert RECORDING_URL not in served[dense]
    assert served[sparse].count(RECORDING_URL) == 3
    kinds = [_kind(sql) for sql, _params, _settings in store.sent]
    assert "keys" in kinds
    key = trace_evidence_key(project, linked)
    assert any(
        sql == evidence_statement(simulation_recordings.EVIDENCE_CAP)
        and key in params["ev_pairs"]
        for sql, params, _settings in store.sent
    )


def test_trace_joining_a_session_between_reads_is_gated(store, monkeypatch):
    project = str(uuid.uuid4())
    joined_session, other = _sessions(2)
    store.trace(project, joined_session, spans=1)
    store.trace(project, other, spans=1)
    joined: list[str] = []
    read: set[str] = set()

    def execute(sql, params, settings, timeout_ms):
        rows = store.execute(sql, params, settings, timeout_ms)
        if _kind(sql) == "probe" and not joined:
            # A trace with a link joins the session after its probe.
            joined.append(
                store.trace(project, joined_session, spans=2, link=str(uuid.uuid4()))
            )
        if _kind(sql) == "cells":
            read.update(row["ev_trace_id"] for row in rows)
        return rows

    served = _served(
        _serve(
            [joined_session, other],
            project=project,
            request=_request(),
            execute=execute,
            monkeypatch=monkeypatch,
        )
    )

    assert joined and joined[0] in read
    assert RECORDING_URL not in served[joined_session]
    assert served[other].count(RECORDING_URL) == 3


def test_session_page_with_more_trace_keys_than_one_statement_can_hold_is_gated(
    store, monkeypatch
):
    project = str(uuid.uuid4())
    crowded, other = _sessions(2)
    prefix = uuid.uuid4().hex + uuid.uuid4().hex
    traces = store.traces(project, crowded, count=2400, prefix=prefix)
    store.trace(project, crowded, spans=2, link=str(uuid.uuid4()))
    store.trace(project, other, spans=1)
    # Inlined, the page's trace keys alone would pass ClickHouse's
    # ``max_query_size`` (256 KiB).
    assert sum(len(project) + len(trace) + 8 for trace in traces) > 256 * 1024
    store.sent.clear()

    served = _served(
        _serve(
            [crowded, other],
            project=project,
            request=_request(),
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
    )

    assert RECORDING_URL not in served[crowded]
    assert served[other].count(RECORDING_URL) == 3
    # The page probe counted the whole page, and one cell statement read it:
    # no cell was read by key.
    kinds = [_kind(sql) for sql, _params, _settings in store.sent]
    assert kinds == ["probe", "cells"]
    # Keys are derived in each statement, never inlined.
    assert not any(
        prefix in json.dumps(params, default=str)
        for _sql, params, _settings in store.sent
    )


# --- 5.14b: a page too large for its probe ----------------------------------------


def test_session_whose_probe_overruns_its_read_cap_is_strict(store, monkeypatch):
    # The page probe overruns its read cap on the server: no session of the
    # page is counted, so every session of it is served in strict mode.
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PROBE_READ_ROWS", 1)
    project = str(uuid.uuid4())
    sessions = _sessions(3)
    for session in sessions:
        store.trace(project, session, spans=2)
    store.sent.clear()

    served = _served(
        _serve(
            sessions,
            project=project,
            request=_request(),
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
    )

    # The page is served, every session's row included, with no URL in any.
    assert set(served) == set(sessions)
    for session in sessions:
        assert "://" not in served[session]
    # The page probe, at its read cap, is the only statement: no session is
    # probed alone, and nothing is read after it.
    assert [_kind(sql) for sql, _params, _settings in store.sent] == ["probe"]
    ((_sql, params, settings),) = store.sent
    assert params["ev_scope_sessions"] == sessions
    assert settings["max_rows_to_read"] == 1


def test_session_page_whose_probe_fits_its_read_cap_serves_sessions_as_stored(
    store, monkeypatch
):
    # Keep twin of the test above: the same page, its probe within its read
    # cap, is counted and read, and every session is served as stored.
    project = str(uuid.uuid4())
    sessions = _sessions(3)
    for session in sessions:
        store.trace(project, session, spans=2)
    store.sent.clear()

    served = _served(
        _serve(
            sessions,
            project=project,
            request=_request(),
            execute=store.execute,
            monkeypatch=monkeypatch,
        )
    )

    for session in sessions:
        assert served[session].count(RECORDING_URL) == 3
    kinds = [_kind(sql) for sql, _params, _settings in store.sent]
    assert kinds == ["probe", "cells"]
    probes = [
        (params["ev_scope_sessions"], settings["max_rows_to_read"])
        for sql, params, settings in store.sent
        if _kind(sql) == "probe"
    ]
    assert probes == [(sessions, simulation_recordings.EVIDENCE_PROBE_READ_ROWS)]


# --- 5.16: Postgres lookups on the request thread ---------------------------------


@pytest.mark.django_db(transaction=True)
def test_session_link_on_a_child_span_to_a_call_made_in_the_request_transaction_is_read_on_the_request_thread(
    store, organization, workspace, monkeypatch
):
    project = str(uuid.uuid4())
    (session,) = _sessions(1)
    with transaction.atomic():
        # The call, whose run keeps its recordings, exists only in this
        # transaction: a lookup on another connection does not see it.
        _run_test, _, (call,) = _voice_run(organization, workspace)
        store.trace(project, session, spans=2, link=str(call.id))
        store.sent.clear()

        served = _served(
            _serve(
                [session],
                project=project,
                request=_request(organization),
                execute=store.execute,
                monkeypatch=monkeypatch,
            )
        )

    # The organization's call was seen, so the session's traces were read.
    kinds = [_kind(sql) for sql, _params, _settings in store.sent]
    assert kinds[:2] == ["probe", "cells"]
    # The child span's link resolved to the call, whose run keeps recordings.
    assert served[session].count(RECORDING_URL) == 3
