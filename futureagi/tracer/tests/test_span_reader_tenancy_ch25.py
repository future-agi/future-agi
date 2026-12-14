"""Live ClickHouse 25.3: one trace id in two tenants never crosses.

A private database gets the complete v2 schema (``040_trajectory_items.sql``
included). Two projects in different organizations hold the same trace id,
span id, item scope and item hash, each with its own item content, which is
how a replay, re-import or shared provider account lands in production. Every
span read pinned to one project returns that project's span, hydrated from
that project's items only, and an unscoped read refuses to run. The tracing
tool reads only the verified trace's project.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest
from django.test import override_settings

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2.span_reader import (
    CHSpanReader,
    UnscopedSpanReadError,
    _active_select_sql,
    _ReadScope,
    _row_to_chspan,
)
from tracer.services.clickhouse.v2.trajectory_hydration import ENCODING_ITEMS_V1
from tracer.tests.trajectory_envelope_fixtures import single_message_envelope

pytestmark = pytest.mark.integration

OWN_ORG = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
FOREIGN_ORG = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
FOREIGN = "99999999-9999-4999-8999-999999999999"
SCOPE_ID = "22222222-2222-4222-8222-222222222222"
ITEM_HASH = "c" * 32
START = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


class _ScratchClient:
    """Routes the reader's ``spans`` / ``trajectory_items`` reads to this
    test's scratch copies of those tables."""

    def __init__(self, client, spans_table, items_table):
        self._client = client
        self._spans = spans_table
        self._items = items_table

    def query(self, sql, parameters=None, settings=None):
        sql = sql.replace("FROM spans ", f"FROM {self._spans} ").replace(
            "FROM trajectory_items", f"FROM {self._items}"
        )
        return self._client.query(sql, parameters=parameters, settings=settings)

    def close(self):
        return None  # the fixture owns the client


@pytest.fixture(scope="module")
def ch_tables():
    with _ch_test_owned_database("test_span_tenancy_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            assert (
                client.query("SELECT version()").result_rows[0][0].startswith("25.3.")
            )
            yield client
        finally:
            client.close()


@pytest.fixture
def tenancy(ch_tables):
    """``(reader, insert_span)`` over fresh scratch tables."""
    suffix = uuid.uuid4().hex[:8]
    spans_table, items_table = f"tenancy_spans_{suffix}", f"tenancy_items_{suffix}"
    ch_tables.command(f"CREATE TABLE {spans_table} AS spans")
    ch_tables.command(f"CREATE TABLE {items_table} AS trajectory_items")

    def insert_span(
        project_id,
        org_id,
        *,
        trace_id,
        span_id,
        preview,
        stored_message=None,
        session_id=None,
        start=START,
        version=1,
    ):
        row = {
            "project_id": uuid.UUID(project_id),
            "org_id": uuid.UUID(org_id),
            "observation_type": "llm",
            "service_name": "svc",
            "start_time": start,
            "trace_id": trace_id,
            "id": span_id,
            "parent_span_id": "",
            "name": f"call-{project_id[:4]}",
            "input": preview,
            "output": "ok",
            "is_deleted": 0,
            "_version": version,
        }
        if session_id is not None:
            row["trace_session_id"] = uuid.UUID(session_id)
        if stored_message is not None:
            row.update(
                {
                    "input_item_hashes": [ITEM_HASH],
                    "item_scope_id": SCOPE_ID,
                    "payload_encoding": ENCODING_ITEMS_V1,
                    "payload_envelope": single_message_envelope(stored_message),
                }
            )
        ch_tables.insert(spans_table, [list(row.values())], column_names=list(row))
        if stored_message is not None:
            ch_tables.insert(
                items_table,
                [[uuid.UUID(project_id), SCOPE_ID, ITEM_HASH, stored_message]],
                column_names=["project_id", "scope_id", "item_hash", "content"],
            )

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = _ScratchClient(ch_tables, spans_table, items_table)
    try:
        yield reader, insert_span
    finally:
        ch_tables.command(f"DROP TABLE IF EXISTS {spans_table}")
        ch_tables.command(f"DROP TABLE IF EXISTS {items_table}")


def _message(text):
    return json.dumps({"role": "user", "content": text})


def _seed_shared_trace(insert_span, own_project, trace_id, *, items_v1):
    insert_span(
        own_project,
        OWN_ORG,
        trace_id=trace_id,
        span_id="shared-span",
        preview="own preview" if items_v1 else _message("own inline question"),
        stored_message=_message("own question") if items_v1 else None,
    )
    insert_span(
        FOREIGN,
        FOREIGN_ORG,
        trace_id=trace_id,
        span_id="shared-span",
        preview="foreign preview" if items_v1 else _message("foreign secret"),
        stored_message=_message("foreign secret") if items_v1 else None,
    )


@override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=True)
def test_shared_trace_id_two_projects_hydrates_only_caller_project(tenancy):
    reader, insert_span = tenancy
    own = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    _seed_shared_trace(insert_span, own, trace_id, items_v1=True)
    own_content = [{"role": "user", "content": "own question"}]

    spans = reader.list_by_trace(trace_id, project_id=own)
    assert [(s.project_id, json.loads(s.input)) for s in spans] == [(own, own_content)]

    # ``project_ids`` (the caller's projects) on the reads that gained it.
    spans = reader.list_by_trace_ids([trace_id], project_ids=[own])
    assert [(s.project_id, json.loads(s.input)) for s in spans] == [(own, own_content)]

    span = reader.get("shared-span", project_id=own)
    assert (span.project_id, json.loads(span.input)) == (own, own_content)

    span = reader.first_span_by_type(trace_id, "llm", project_ids=[own])
    assert (span.project_id, json.loads(span.input)) == (own, own_content)

    tree = reader.child_tree_spans_by_trace_ids([trace_id], project_ids=[own])
    assert [json.loads(d["input"]) for d in tree[trace_id]] == [own_content]

    assert reader.trace_ids_for_span_ids(["shared-span"], project_ids=[own]) == {
        "shared-span": trace_id
    }

    exported = reader.export_fields_by_ids(["shared-span"], {"input"}, project_id=own)
    assert json.loads(exported["shared-span"]["input"]) == own_content

    # The foreign tenant's own read sees only its own content.
    foreign_spans = reader.list_by_trace(trace_id, project_ids=[FOREIGN])
    assert [json.loads(s.input) for s in foreign_spans] == [
        [{"role": "user", "content": "foreign secret"}]
    ]

    with pytest.raises(UnscopedSpanReadError):
        reader.list_by_trace(trace_id)


def _both_tenants_rows(reader, sql_tail, trace_id):
    """Both tenants' rows for ``trace_id``, as a read with no project
    predicate returns them (the input the hydration guard exists for)."""
    return reader._client.query(sql_tail, parameters={"trace_id": trace_id})


@override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=True)
def test_hydration_guard_leaves_a_row_outside_the_scope_unfilled(tenancy):
    """Defence in depth on live ``trajectory_items``: handed both tenants'
    rows under one tenant's scope, the hydrator fills only that tenant's row;
    the other keeps its stored preview and none of its items are read."""
    reader, insert_span = tenancy
    own = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    _seed_shared_trace(insert_span, own, trace_id, items_v1=True)
    own_content = [{"role": "user", "content": "own question"}]
    scope = _ReadScope.of(project_id=own)

    rows = _both_tenants_rows(
        reader,
        f"SELECT {_active_select_sql(True)} FROM spans FINAL "
        "WHERE trace_id = %(trace_id)s ORDER BY project_id",
        trace_id,
    ).result_rows
    spans = reader._hydrate_chspans([_row_to_chspan(r) for r in rows], scope=scope)
    by_project = {s.project_id: s.input for s in spans}
    assert set(by_project) == {own, FOREIGN}
    assert json.loads(by_project[own]) == own_content
    assert by_project[FOREIGN] == "foreign preview"

    result = _both_tenants_rows(
        reader,
        "SELECT id, toString(project_id) AS project_id, input, "
        "input_item_hashes, output_item_hashes, tool_def_hashes, "
        "toString(item_scope_id) AS item_scope_id, payload_encoding, "
        "payload_envelope FROM spans FINAL WHERE trace_id = %(trace_id)s",
        trace_id,
    )
    dicts = [dict(zip(result.column_names, r, strict=True)) for r in result.result_rows]
    reader._hydrate_dict_rows(dicts, scope=scope, attr_key="attributes_extra")
    by_project = {d["project_id"]: d["input"] for d in dicts}
    assert json.loads(by_project[own]) == own_content
    assert by_project[FOREIGN] == "foreign preview"


@override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=False)
def test_shared_trace_id_inline_read_returns_only_caller_project(tenancy):
    """With the trajectory store off (every deployment today), the project
    predicate alone keeps the other tenant's inline content out."""
    reader, insert_span = tenancy
    own = str(uuid.uuid4())
    trace_id = str(uuid.uuid4())
    _seed_shared_trace(insert_span, own, trace_id, items_v1=False)

    spans = reader.list_by_trace(trace_id, project_id=own)
    assert [(s.project_id, s.input) for s in spans] == [
        (own, _message("own inline question"))
    ]
    assert reader.list_by_trace(trace_id, project_ids=[]) == []
    with pytest.raises(UnscopedSpanReadError):
        reader.get("shared-span")


@pytest.mark.django_db
@override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=True)
def test_foreign_org_span_with_same_trace_id_not_returned(
    tenancy, project, monkeypatch
):
    """The tracing tool verifies the trace in the caller's organization, then
    reads only that trace's project: another organization's span under the
    same trace id is neither listed nor readable."""
    from contextlib import contextmanager

    from ai_tools.base import ToolContext
    from ai_tools.registry import registry
    from tracer.models.trace import Trace

    reader, insert_span = tenancy
    trace = Trace.objects.create(project=project, name="shared id")
    trace_id = str(trace.id)
    insert_span(
        str(project.id),
        str(project.organization_id),
        trace_id=trace_id,
        span_id="own-span",
        preview="own preview",
        stored_message=_message("own question"),
    )
    insert_span(
        FOREIGN,
        FOREIGN_ORG,
        trace_id=trace_id,
        span_id="foreign-span",
        preview="foreign preview",
        stored_message=_message("foreign secret"),
    )

    @contextmanager
    def _reader():
        yield reader

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", _reader)
    ctx = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )
    tool = registry.get("read_trace_span")

    foreign = tool.run({"trace_id": trace_id, "span_id": "foreign-span"}, ctx)
    assert foreign.is_error and foreign.error_code == "NOT_FOUND"
    assert "foreign-span" not in foreign.content.split("Valid span IDs", 1)[1]
    assert "foreign secret" not in foreign.content

    own = tool.run({"trace_id": trace_id, "span_id": "own-span"}, ctx)
    assert not own.is_error
    assert "own question" in own.content
    assert "foreign secret" not in own.content


def test_batched_session_reads_return_only_the_requested_project(tenancy):
    """The feed's batched session reads stay inside the issue's project.

    The same session id is written in two projects of different
    organizations, and one shared trace id carries a root span in both with
    different start times. Membership and root start times come back only
    for the project asked; a session that exists only in the other project
    resolves to no traces, and a read without a project returns nothing."""
    reader, insert_span = tenancy
    scratch = reader._client

    class _AliasedScratch:
        """The membership read qualifies columns with ``spans.``; keep that
        name on the scratch copy."""

        def query(self, sql, parameters=None, settings=None):
            sql = sql.replace(
                "FROM spans FINAL", f"FROM {scratch._spans} AS spans FINAL"
            )
            return scratch.query(sql, parameters=parameters, settings=settings)

        def close(self):
            return None

    reader._client = _AliasedScratch()
    own = str(uuid.uuid4())
    shared_session = str(uuid.uuid4())
    foreign_only_session = str(uuid.uuid4())
    own_trace, foreign_trace, shared_trace = (str(uuid.uuid4()) for _ in range(3))
    later = START.replace(hour=13)

    insert_span(
        own,
        OWN_ORG,
        trace_id=own_trace,
        span_id="own-root",
        preview="own",
        session_id=shared_session,
    )
    insert_span(
        own,
        OWN_ORG,
        trace_id=shared_trace,
        span_id="own-shared-root",
        preview="own",
        session_id=shared_session,
        start=later,
    )
    insert_span(
        FOREIGN,
        FOREIGN_ORG,
        trace_id=foreign_trace,
        span_id="foreign-root",
        preview="foreign",
        session_id=shared_session,
    )
    insert_span(
        FOREIGN,
        FOREIGN_ORG,
        trace_id=shared_trace,
        span_id="foreign-shared-root",
        preview="foreign",
        session_id=shared_session,
    )
    insert_span(
        FOREIGN,
        FOREIGN_ORG,
        trace_id=str(uuid.uuid4()),
        span_id="foreign-only",
        preview="foreign",
        session_id=foreign_only_session,
    )

    got = reader.session_trace_ids_map(own, [shared_session, foreign_only_session])
    assert sorted(got[shared_session]) == sorted([own_trace, shared_trace])
    assert got[foreign_only_session] == []
    assert sorted(reader.session_trace_ids(own, shared_session)) == sorted(
        [own_trace, shared_trace]
    )
    assert sorted(
        reader.session_trace_ids_map(FOREIGN, [shared_session])[shared_session]
    ) == sorted([foreign_trace, shared_trace])
    assert reader.session_trace_ids_map("", [shared_session]) == {}

    def naive(value):
        return value.replace(tzinfo=None) if value is not None else None

    starts = reader.per_trace_root_span_start_times(
        [own_trace, shared_trace, foreign_trace], [own]
    )
    # The shared trace id's foreign root starts earlier; the project pin
    # keeps it out, so the own (later) root decides.
    assert {tid: naive(st) for tid, st in starts.items()} == {
        own_trace: naive(START),
        shared_trace: naive(later),
        foreign_trace: None,
    }


def test_a_span_that_left_the_session_is_not_brought_back_by_another_project(tenancy):
    """The membership read's outer FINAL predicate is pinned to the project.

    The project's own span of a shared trace id first belonged to the session,
    then a newer version moved it out. Another organization's span of the same
    trace id still carries the session. The candidate subquery reads without
    FINAL, so it still finds the trace through the old version; only the outer
    read's project pin keeps the other project's span from answering for it."""
    reader, insert_span = tenancy
    scratch = reader._client

    class _AliasedScratch:
        """The membership read qualifies columns with ``spans.``; keep that
        name on the scratch copy."""

        def query(self, sql, parameters=None, settings=None):
            sql = sql.replace(
                "FROM spans FINAL", f"FROM {scratch._spans} AS spans FINAL"
            )
            return scratch.query(sql, parameters=parameters, settings=settings)

        def close(self):
            return None

    reader._client = _AliasedScratch()
    own = str(uuid.uuid4())
    session, elsewhere, trace = (str(uuid.uuid4()) for _ in range(3))

    insert_span(
        own,
        OWN_ORG,
        trace_id=trace,
        span_id="own-moved",
        preview="own",
        session_id=session,
        version=1,
    )
    insert_span(
        own,
        OWN_ORG,
        trace_id=trace,
        span_id="own-moved",
        preview="own",
        session_id=elsewhere,
        version=2,
    )
    insert_span(
        FOREIGN,
        FOREIGN_ORG,
        trace_id=trace,
        span_id="foreign-kept",
        preview="foreign",
        session_id=session,
    )

    assert reader.session_trace_ids_map(own, [session]) == {session: []}
    assert reader.session_trace_ids_map(own, [elsewhere]) == {elsewhere: [trace]}
    assert reader.session_trace_ids_map(FOREIGN, [session]) == {session: [trace]}


# Text-level on purpose: while the outer pin holds, no query result can show the subquery pin.
def test_both_membership_reads_carry_the_project_pin():
    """The candidate subquery's own project predicate cannot change the answer:
    every span the outer read accepts has a raw session id in the alias set, so
    the outer pin already decides membership. It bounds what the subquery reads.
    Assert the statement keeps both pins, on every batch."""
    from types import SimpleNamespace

    project = str(uuid.uuid4())
    sessions = [str(uuid.uuid4()) for _ in range(3)]
    seen = []

    class Client:
        def query(self, sql, parameters=None, settings=None):
            seen.append((sql, parameters))
            return SimpleNamespace(result_rows=[])

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = Client()
    reader.session_trace_ids_map(project, sessions)

    membership = [(sql, p) for sql, p in seen if "FROM spans FINAL" in sql]
    assert membership, "no membership statement was sent"
    for sql, params in membership:
        assert "WHERE spans.project_id = %(p)s" in sql
        assert "WHERE project_id = %(p)s AND trace_session_id IN %(aliases)s" in sql
        assert params["p"] == project
