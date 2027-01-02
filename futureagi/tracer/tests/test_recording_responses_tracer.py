"""Recording URLs of simulation calls on the tracer trace responses.

The trace row list and the trace comparison serve a trace row as the trace
detail serves its header: where its trace is linked, by a span of it or by
the row's own metadata, to a simulation call whose run keeps no recordings,
the recordings of every span of the trace and the call's own are left out of
the row under any key. A row whose trace has no span in the trace store, in
an organization that has a simulation call, cannot be decided and is served
with no URL at all. The trace row list decides the traces of its page by
every span of each, with the evidence read (a size probe, then the evidence
statement), under a wall of its own: each statement goes to the store with
its own settings and what is left of the wall as its server-side cap, none is
sent once the wall has run out, and a page whose gate fails or ends past the
wall is served with no URL at all in any row; a trace comparison whose gate
fails is unavailable (503).

The trace detail serves a withheld trace without recordings in every part
of each span entry, its eval scores, annotations and eval rollup included,
and is unavailable (503) where a recording lookup fails; so is the span
detail. A trace linked only by the metadata of its trace row is withheld
too, on the trace detail, the span detail, the shared trace and the voice
call detail alike. The span detail serves the eval metrics of a withheld span
with every recording quoted in their text cut out, the rest of the text kept.

The trace detail, the span detail, the shared trace and the voice call
detail serve a withheld trace with no URL at all, in every field, also where
the organization is known and every link names a call of it: a URL that
names no recording is left out with the recordings.

Rows of a run that keeps its recordings are served as they are stored. The
trace store reads are stood in for except where the detail reads a mark
and its run reference from the stored resource attributes, and where a span
stored in two versions is read by the trace list and the trace detail.
"""

import json
import re
import time
import uuid
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_driver.errors import NetworkError, ServerException
from django.db import OperationalError
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
)
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from simulate.utils import recording_visibility
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401  (fixture)
from tracer.services import simulation_recordings
from tracer.services.clickhouse.read_budget import ReadDeadline, ReadDeadlineExceeded
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
from tracer.services.simulation_recordings import span_call_links
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    SIMULATION_RUN_ID_KEY,
)
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_simulation_call_recordings import (
    ALL_URLS,
    CALL_URL,
    CHILD_ATTRIBUTES,
    _call_with_own_urls,
    _trace_row,
    linked_attributes,
    linked_call,
    span_row,
)
from tracer.tests.test_simulation_call_recordings_lists import _Seeded

pytestmark = pytest.mark.django_db

# Every recording a trace row of ``_trace_row`` or a span of
# ``linked_attributes`` holds, and the linked call's own.
WITHHELD_URLS = (CALL_URL, *ALL_URLS)
# A URL that names no recording: served where the run keeps its recordings,
# and left out of a withheld trace with every other URL.
DOCS_URL = "https://docs.example.test/page"


def _assert_no_url(payload):
    assert "://" not in json.dumps(payload, default=str)


def _with_docs(attributes):
    """``attributes`` holding ``DOCS_URL`` too, under a key that names no
    recording and quoted in a sentence."""
    return {**attributes, "docs.page": DOCS_URL, "docs.note": f"See {DOCS_URL} now"}


def _docs_row():
    """A trace row whose metadata, input and output hold ``DOCS_URL``."""
    return {
        "metadata": {"help": DOCS_URL, "note": "kept"},
        "input": {"transcript": "hello", "page": DOCS_URL},
        "output": f"done, see {DOCS_URL}",
    }


def _evidence_element(attributes):
    """What the evidence statement extracts from a span of ``attributes``, as
    one element of its trace's ``evidence``: its links and its provider call
    id, as the link resolver reads them; ``None`` where it names neither. No
    span these tests store carries a simulation mark."""
    links, provider_call_id = span_call_links(attributes)
    if not links and not provider_call_id:
        return None
    return (tuple(sorted(links)), provider_call_id or "", 0, (), 0, (), (), (), "")


def _neutral_evidence_settings() -> dict[str, object]:
    return {
        **{name: "throw" for name, _ in simulation_recordings.PROBE_OVERFLOW_SETTINGS},
        "ev_final": 0,
        "ev_table_filters": "{}",
        "ev_limit": 0,
        "ev_offset": 0,
        "ev_result_filter": "",
    }


class _TraceStore:
    """The trace store the trace responses decide the traces of their rows
    from, with the evidence read: each trace's spans by trace id, and every
    statement sent to it (``sql``, ``params``, ``settings``, ``timeout_ms``).

    It answers the size probe with the number of spans of each trace listed,
    the resource mark probe with whether the trace is in ``resource_marked``
    (the traces a span of which has a mark in its resource attributes only),
    and the evidence statement with what the spans of each trace listed name
    (``_evidence_element``), a resource mark read as an origin mark that names
    no run, and the elements ``elements`` adds for a trace as they are given;
    a trace it holds no span of has no row in any. It stands in for
    the store's client, so each statement is sent as ``evidence_execute``
    sends it. ``error``, when set, is raised for every statement.
    """

    def __init__(self, monkeypatch):
        self.spans: dict[str, list[dict]] = {}
        self.resource_marked: set[str] = set()
        self.elements: dict[str, list[tuple]] = {}
        self.calls: list[dict] = []
        self.error: Exception | None = None
        store = self

        class _Client:
            def execute_read(self, query, params=None, timeout_ms=None, settings=None):
                if store.kind(query) != "setting_check":
                    store.calls.append(
                        {
                            "sql": query,
                            "params": params,
                            "settings": settings,
                            "timeout_ms": timeout_ms,
                        }
                    )
                if store.error is not None:
                    raise store.error
                rows = store.answer(query, params or {})
                columns = [(name, "String") for name in (rows[0] if rows else {})]
                return [tuple(row.values()) for row in rows], columns, 0.0

        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
            _Client,
        )

    def add(self, trace_id, *spans):
        self.spans[str(trace_id)] = list(spans)

    @staticmethod
    def kind(sql):
        """``resource_mark``, ``probe`` or ``evidence``: which statement of the
        evidence read ``sql`` is, read without the ``SETTINGS`` clause it is
        sent with."""
        statement = sql.rpartition("\nSETTINGS ")[0] or sql
        setting_check = (
            f"SELECT {simulation_recordings._statement_setting_scalar_columns_sql()}"
        )
        if statement == setting_check:
            return "setting_check"
        if statement == simulation_recordings.resource_mark_statement():
            return "resource_mark"
        if statement == simulation_recordings.probe_statement():
            return "probe"
        cap = simulation_recordings.EVIDENCE_CAP
        if statement == simulation_recordings.evidence_statement(cap):
            return "evidence"
        raise AssertionError("the trace store answers no other statement")

    def statements(self):
        """The kind of each statement sent, in the order sent."""
        return [self.kind(sent["sql"]) for sent in self.calls]

    def answer(self, sql, params):
        """The rows of ``sql`` over the traces ``params`` list."""
        kind = self.kind(sql)
        neutral = _neutral_evidence_settings()
        if kind == "setting_check":
            return [neutral]
        held = [
            (project_id, trace_id)
            for project_id, trace_id in params["ev_pairs"]
            if self.spans.get(trace_id)
        ]
        if kind == "resource_mark":
            return [
                {
                    "ev_project_id": project_id,
                    "ev_trace_id": trace_id,
                    "ev_resource_mark": int(trace_id in self.resource_marked),
                    **neutral,
                }
                for project_id, trace_id in held
            ]
        if kind == "probe":
            return [
                {
                    "ev_project_id": project_id,
                    "ev_trace_id": trace_id,
                    "ev_rows": len(self.spans[trace_id]),
                    **neutral,
                }
                for project_id, trace_id in held
            ]
        rows = []
        for project_id, trace_id in held:
            found = [
                element
                for attributes in self.spans[trace_id]
                if (element := _evidence_element(attributes)) is not None
            ]
            if trace_id in self.resource_marked:
                # The origin mark of a span's resource attributes, no run named.
                found.append(((), "", 1, (), 0, (), (), (), ""))
            found.extend(self.elements.get(trace_id, ()))
            rows.append(
                {
                    "ev_project_id": project_id,
                    "ev_trace_id": trace_id,
                    "evidence_rows": len(found),
                    "evidence": list(dict.fromkeys(found)),
                    **neutral,
                }
            )
        return rows


@pytest.fixture
def store(monkeypatch):
    return _TraceStore(monkeypatch)


def _add_trace(project, store, name, spans, row=None, project_version=None):
    """A trace row named ``name`` holding ``row`` (``_trace_row`` where none is
    given), whose trace holds ``spans`` in the trace store."""
    from tracer.models.trace import Trace

    trace_id = str(uuid.uuid4())
    Trace.objects.create(
        id=trace_id,
        project=project,
        project_version=project_version,
        name=name,
        **(row or _trace_row()),
    )
    store.add(trace_id, *spans)
    return trace_id


def _trace_list_response(client, project, **extra):
    return client.get(
        "/tracer/trace/", {"project_id": str(project.id), "limit": 50, **extra}
    )


def _trace_rows(client, project):
    """The trace rows of the project's list page, by name."""
    from tracer.views import trace as trace_views

    response = _trace_list_response(client, project)
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert trace_views.TRACE_LIST_RECORDING_WITHHELD_FIELD not in body
    assert trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER not in response
    return {row["name"]: row for row in body.get("result", body)["results"]}


def assert_served_as_stored(row, stored=None):
    stored = stored or _trace_row()
    assert row["metadata"] == stored["metadata"]
    assert row["input"] == stored["input"]
    assert row["output"] == stored["output"]


def assert_no_recording(row):
    served = json.dumps(row, default=str)
    for url in WITHHELD_URLS:
        assert url not in served
    # Everything that is not a recording is served as before.
    assert row["metadata"]["note"] == "kept"
    assert row["input"]["transcript"] == "hello"
    assert "done" in json.dumps(row["output"], default=str)


def assert_unavailable(response):
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "service_unavailable"
    served = response.content.decode()
    for url in WITHHELD_URLS:
        assert url not in served


def assert_served_strict(response):
    """No verdict was reached: the page is still served, marked degraded,
    every row with no URL at all and the rest of it as stored."""
    from tracer.views import trace as trace_views

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response[trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER] == "true"
    body = response.json()
    assert body[trace_views.TRACE_LIST_RECORDING_WITHHELD_FIELD] is True
    rows = body.get("result", body)["results"]
    assert rows
    for row in rows:
        _assert_no_url(row)
        assert row["metadata"]["note"] == "kept"


def _fail_lookups(monkeypatch):
    """Make the lookup of the linked calls' levels fail as a lost database
    connection does."""

    def unavailable(*args, **kwargs):
        raise OperationalError("lookup unavailable")

    monkeypatch.setattr(recording_visibility, "withheld_linked_call_ids", unavailable)


# --- Trace row list --------------------------------------------------------------

# Where the trace links its call: its root span, a child span, or the trace
# row's own metadata.
LINK_PLACES = ("root", "child", "row-metadata")


def _linked_trace(project, store, name, call_id, place):
    """A trace row linked to ``call_id`` at ``place``; returns the row as
    stored."""
    spans = [linked_attributes(call_id if place == "root" else None)]
    if place == "child":
        spans.append({**CHILD_ATTRIBUTES, SIMULATION_MARK_KEY: str(call_id)})
    row = _trace_row()
    if place == "row-metadata":
        row["metadata"] = {**row["metadata"], "call_execution_id": str(call_id)}
    _add_trace(project, store, name, spans, row)
    return row


@pytest.mark.parametrize("place", LINK_PLACES)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_trace_row_list_serves_no_recording_of_a_withheld_trace(
    auth_client, observe_project, organization, workspace, store, level, place
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")
    _linked_trace(observe_project, store, "linked", withheld.id, place)
    kept_row = _linked_trace(observe_project, store, "kept", kept.id, place)
    _add_trace(observe_project, store, "other", [linked_attributes(None)])

    rows = _trace_rows(auth_client, observe_project)

    assert_no_recording(rows["linked"])
    # The other rows of the page are served as they are stored.
    assert_served_as_stored(rows["kept"], kept_row)
    assert_served_as_stored(rows["other"])


def test_the_trace_row_list_serves_a_trace_with_no_span_read_with_no_url(
    auth_client, observe_project, organization, workspace, store
):
    # The organization has a simulation call, so a trace the store holds no
    # span of may link one: it is served with no URL at all. A trace whose
    # spans were read and link no call is served as it is stored.
    linked_call(organization, workspace, "full")
    _add_trace(observe_project, store, "no-span", [])
    _add_trace(observe_project, store, "read", [{"call.status": "ended"}])

    rows = _trace_rows(auth_client, observe_project)

    unread = rows["no-span"]
    assert "://" not in json.dumps(unread, default=str)
    assert unread["metadata"]["note"] == "kept"
    assert unread["input"]["transcript"] == "hello"
    assert "done" in json.dumps(unread["output"], default=str)
    assert_served_as_stored(rows["read"])


def test_the_trace_row_list_serves_a_trace_with_no_span_as_stored_without_calls(
    auth_client, observe_project, store
):
    # The control of the test above: in an organization with no simulation
    # call no span can link one, so the trace is served as it is stored. Only
    # the resource mark probe is sent: it finds no mark, so no evidence read
    # follows.
    _add_trace(observe_project, store, "no-span", [])

    rows = _trace_rows(auth_client, observe_project)

    assert_served_as_stored(rows["no-span"])
    assert store.statements() == ["resource_mark"]


def test_the_trace_row_list_serves_a_trace_marked_in_resources_only_without_urls(
    auth_client, observe_project, store
):
    from tracer.views import trace as trace_views

    # No simulation call in the organization, and nothing in the rows or in the
    # attributes of the spans names one: one trace has a simulation mark only
    # in the resource attributes of a span. Only the resource mark probe finds
    # it, and its trace is then read and served with no URL at all.
    marked = _add_trace(observe_project, store, "marked", [{"call.status": "ended"}])
    _add_trace(observe_project, store, "plain", [{"call.status": "ended"}])
    store.resource_marked.add(marked)

    rows = _trace_rows(auth_client, observe_project)

    assert_no_recording(rows["marked"])
    _assert_no_url(rows["marked"])
    # The unflagged control is served as it is stored.
    assert_served_as_stored(rows["plain"])
    # One probe of both traces, then the evidence read of the page.
    assert store.statements() == ["resource_mark", "probe", "evidence"]
    probe = store.calls[0]
    # Sent with the settings of a probe and what is left of the page's wall.
    assert probe["settings"] == simulation_recordings.probe_statement_settings(2)
    assert "SETTINGS " in probe["sql"]
    assert 0 < probe["timeout_ms"] <= trace_views.TRACE_LIST_ENRICHMENT_TIMEOUT_MS
    assert probe["timeout_ms"] <= trace_views.TRACE_ROW_RECORDING_GATE_WALL_MS
    assert probe["timeout_ms"] <= trace_views.TRACE_LIST_RECORDING_GATE_WALL_MS


def test_the_trace_row_list_serves_unmarked_traces_as_stored_without_calls(
    auth_client, observe_project, store
):
    # The control of the test above: the same page with no mark anywhere is
    # served as it is stored, and no trace is read.
    _add_trace(observe_project, store, "first", [{"call.status": "ended"}])
    _add_trace(observe_project, store, "second", [{"call.status": "ended"}])

    rows = _trace_rows(auth_client, observe_project)

    assert_served_as_stored(rows["first"])
    assert_served_as_stored(rows["second"])
    assert store.statements() == ["resource_mark"]


@pytest.mark.parametrize(
    "error",
    [ReadDeadlineExceeded("read deadline"), NetworkError("store unavailable")],
    ids=["deadline", "network"],
)
def test_the_trace_row_list_serves_strict_where_its_resource_mark_probe_fails(
    auth_client, observe_project, store, error
):
    # No simulation call in the organization, so nothing but the probe could
    # start a read: where it fails the page is not served as if no trace were
    # marked, but with no URL at all.
    _add_trace(observe_project, store, "plain", [{"call.status": "ended"}])
    store.error = error

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)


def test_the_trace_row_list_sends_each_trace_read_with_a_server_cap(
    auth_client, observe_project, organization, workspace, store
):
    from tracer.views import trace as trace_views

    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")

    rows = _trace_rows(auth_client, observe_project)

    assert_no_recording(rows["linked"])
    # The size probe, then the evidence statement, for the page's one trace.
    assert store.statements() == ["probe", "evidence"]
    probe, evidence = store.calls
    # Each with its own settings, merged with none of the list's, in its own
    # SETTINGS clause too.
    assert probe["settings"] == simulation_recordings.probe_statement_settings(1)
    assert evidence["settings"] == simulation_recordings.evidence_statement_settings(1)
    for sent in store.calls:
        _, clause, settings_text = sent["sql"].rpartition("\nSETTINGS ")
        assert clause
        assert "max_result_rows = 1" in settings_text
        cap = sent["timeout_ms"]
        assert isinstance(cap, int)
        assert 0 < cap <= trace_views.TRACE_LIST_ENRICHMENT_TIMEOUT_MS
        assert cap <= trace_views.TRACE_ROW_RECORDING_GATE_WALL_MS
        assert cap <= trace_views.TRACE_LIST_RECORDING_GATE_WALL_MS
    assert (
        trace_views.TRACE_LIST_RECORDING_GATE_WALL_MS
        < trace_views.TRACE_LIST_WALL_DEADLINE_MS
    )


def test_the_trace_row_list_serves_strict_where_its_gate_runs_out_of_time(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    from tracer.views import trace as trace_views

    # A wall shorter than any statement may be sent with.
    monkeypatch.setattr(trace_views, "TRACE_ROW_RECORDING_GATE_WALL_MS", 1)
    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)
    # No statement is sent past the wall.
    assert store.calls == []


@pytest.mark.parametrize(
    "error",
    [ReadDeadlineExceeded("read deadline"), NetworkError("store unavailable")],
    ids=["deadline", "network"],
)
def test_the_trace_row_list_serves_strict_where_its_trace_read_fails(
    auth_client, observe_project, organization, workspace, store, error
):
    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")
    store.error = error

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)


def test_the_trace_row_list_serves_strict_where_a_recording_lookup_fails(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")
    _fail_lookups(monkeypatch)

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)


def test_the_trace_row_list_serves_strict_where_its_gate_ends_past_its_wall(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    from tracer.views import trace as trace_views

    # The store answers in time; the wall runs out while the calls the spans
    # link are looked up.
    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")
    lookup = recording_visibility.withheld_linked_call_ids

    def late(*args, **kwargs):
        monkeypatch.setattr(trace_views.ReadDeadline, "elapsed_ms", lambda _: 1e9)
        return lookup(*args, **kwargs)

    monkeypatch.setattr(recording_visibility, "withheld_linked_call_ids", late)

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)
    # The evidence read of the page's one trace: its size probe, then its
    # evidence statement.
    assert len(store.calls) == 2
    assert store.statements() == ["probe", "evidence"]


BUSY_PAGE_ROWS = 20


def _busy_page(project, store, organization, workspace):
    """A page every row of which holds a URL that names no recording, in an
    organization with a simulation call: every trace needs a verdict."""
    linked_call(organization, workspace, "full")
    for index in range(BUSY_PAGE_ROWS):
        _add_trace(
            project, store, f"docs-{index}", [{"call.status": "ended"}], _docs_row()
        )


def test_the_trace_row_list_serves_a_busy_page_of_plain_urls_as_stored(
    auth_client, observe_project, organization, workspace, store
):
    _busy_page(observe_project, store, organization, workspace)

    rows = _trace_rows(auth_client, observe_project)

    assert len(rows) == BUSY_PAGE_ROWS
    for row in rows.values():
        assert_served_as_stored(row, _docs_row())
    # One read for the whole page, not one per row.
    assert store.statements() == ["probe", "evidence"]


@pytest.mark.parametrize(
    "error",
    [
        ServerException("Timeout exceeded", code=159),
        NetworkError("store unavailable"),
    ],
    ids=["clickhouse-timeout", "network"],
)
def test_the_trace_row_list_serves_a_busy_page_strict_where_its_read_fails(
    auth_client, observe_project, organization, workspace, store, error
):
    _busy_page(observe_project, store, organization, workspace)
    store.error = error

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)
    body = response.json()
    assert len(body.get("result", body)["results"]) == BUSY_PAGE_ROWS


def test_the_trace_row_list_caps_evidence_reads_to_its_own_short_budget(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    from tracer.views import trace as trace_views

    assert (
        trace_views.TRACE_LIST_RECORDING_GATE_WALL_MS
        < trace_views.TRACE_LIST_WALL_DEADLINE_MS
    )
    _busy_page(observe_project, store, organization, workspace)
    monkeypatch.setattr(trace_views, "TRACE_LIST_RECORDING_GATE_WALL_MS", 750)

    rows = _trace_rows(auth_client, observe_project)

    assert len(rows) == BUSY_PAGE_ROWS
    assert store.statements() == ["probe", "evidence"]
    for sent in store.calls:
        assert 0 < sent["timeout_ms"] <= 750

    store.calls.clear()
    monkeypatch.setattr(trace_views, "TRACE_LIST_RECORDING_GATE_WALL_MS", 1)

    response = _trace_list_response(auth_client, observe_project)

    assert_served_strict(response)
    assert store.calls == []


def test_the_trace_row_list_backs_off_after_a_failed_gate_and_isolates_scopes(
    auth_client, observe_project, organization, workspace, store
):
    from django.core.cache import cache

    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    cache.clear()
    _busy_page(observe_project, store, organization, workspace)
    other_project = Project.objects.create(
        name="Other Observe Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    _add_trace(
        other_project, store, "other-docs", [{"call.status": "ended"}], _docs_row()
    )

    store.error = ServerException("Timeout exceeded", code=159)
    first = _trace_list_response(auth_client, observe_project)
    assert_served_strict(first)
    assert store.statements() == ["probe"]

    # Next page on the same project skips ClickHouse immediately during backoff.
    store.error = None
    store.calls.clear()
    second = _trace_list_response(auth_client, observe_project)
    assert_served_strict(second)
    assert store.calls == []

    # A different project in the same organization is unaffected by the backoff.
    other_rows = _trace_rows(auth_client, other_project)
    assert_served_as_stored(other_rows["other-docs"], _docs_row())
    assert store.statements() == ["probe", "evidence"]

    # Once the backoff expires, the original project reads normally again.
    cache.clear()
    store.calls.clear()
    recovered = _trace_rows(auth_client, observe_project)
    assert len(recovered) == BUSY_PAGE_ROWS
    assert store.statements() == ["probe", "evidence"]


def test_the_trace_row_list_serves_a_url_free_page_normal_during_backoff(
    auth_client, observe_project, organization, workspace, store
):
    from django.core.cache import cache

    from tracer.views import trace as trace_views

    cache.clear()
    linked_call(organization, workspace, "full")
    busy_id = _add_trace(
        observe_project, store, "busy", [{"call.status": "ended"}], _docs_row()
    )
    free_row = _url_free_row()
    free_id = _add_trace(
        observe_project, store, "free", [{"call.status": "ended"}], free_row
    )

    store.error = ServerException("Timeout exceeded", code=159)
    failed = _trace_list_response(auth_client, observe_project, trace_ids=busy_id)
    assert_served_strict(failed)

    # A page whose rows hold no URL needs no verdict and is not marked degraded.
    store.error = None
    store.calls.clear()
    clean = _trace_list_response(auth_client, observe_project, trace_ids=free_id)
    assert clean.status_code == status.HTTP_200_OK, clean.content
    body = clean.json()
    assert trace_views.TRACE_LIST_RECORDING_WITHHELD_FIELD not in body
    assert trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER not in clean
    rows = {row["name"]: row for row in body.get("result", body)["results"]}
    assert_served_as_stored(rows["free"], free_row)
    assert store.calls == []


def test_the_trace_row_list_preserves_proven_non_simulation_urls_when_lookup_fails(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    from django.core.cache import cache

    from tracer.views import trace as trace_views

    cache.clear()
    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")
    _add_trace(observe_project, store, "plain", [{"call.status": "ended"}], _docs_row())
    _fail_lookups(monkeypatch)

    response = _trace_list_response(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response[trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER] == "true"
    body = response.json()
    assert body[trace_views.TRACE_LIST_RECORDING_WITHHELD_FIELD] is True
    rows = {row["name"]: row for row in body.get("result", body)["results"]}
    _assert_no_url(rows["linked"])
    assert rows["linked"]["metadata"]["note"] == "kept"
    assert_served_as_stored(rows["plain"], _docs_row())


def test_tracer_trace_list_openapi_contract_documents_degraded_markers(
    auth_client, observe_project, organization, workspace, store
):
    from django.core.cache import cache
    from django.urls import path as url_path
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator
    from rest_framework.views import APIView

    from tracer.views import trace as trace_views

    class _RootAnchorView(APIView):
        def get(self, request):
            return None

    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="tracer trace list", default_version="v1"),
        patterns=[
            url_path("tracer/trace/", trace_views.TraceView.as_view({"get": "list"})),
            url_path("anchor/", _RootAnchorView.as_view()),
        ],
    ).get_schema(request=None, public=True)
    document = schema.as_odict() if hasattr(schema, "as_odict") else dict(schema)
    operation = document["paths"]["/tracer/trace/"]["get"]

    assert operation["operationId"] == "tracer_trace_list"
    assert operation["tags"] == ["tracer"]
    query_params = {
        param["name"] for param in operation["parameters"] if param.get("in") == "query"
    }
    assert {"page", "limit"} <= query_params

    ok_response = operation["responses"]["200"]
    assert ok_response["schema"]["$ref"] == "#/definitions/TraceListPaginatedResponse"
    header_schema = ok_response["headers"][
        trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER
    ]
    assert header_schema["type"] == "string"
    assert header_schema["description"]
    assert "503" in operation["responses"]
    assert "default" in operation["responses"]

    definitions = document["definitions"]
    envelope = definitions["TraceListPaginatedResponse"]
    assert set(envelope["required"]) == {"count", "results"}
    props = envelope["properties"]
    assert props["count"]["type"] == "integer"
    assert props["next"]["type"] == "string"
    assert props["next"]["format"] == "uri"
    assert props["next"]["x-nullable"] is True
    assert props["previous"]["type"] == "string"
    assert props["previous"]["format"] == "uri"
    assert props["previous"]["x-nullable"] is True
    assert props["results"]["type"] == "array"
    assert props["results"]["items"]["$ref"] == "#/definitions/Trace"
    assert props["total_pages"]["type"] == "integer"
    assert props["current_page"]["type"] == "integer"
    assert props["recordings_withheld"]["type"] == "boolean"
    assert "recordings_withheld" not in envelope["required"]
    assert "Trace" in definitions

    cache.clear()
    linked_call(organization, workspace, "full")
    _add_trace(observe_project, store, "plain", [{"call.status": "ended"}], _docs_row())

    normal = _trace_list_response(auth_client, observe_project)
    assert normal.status_code == status.HTTP_200_OK, normal.content
    normal_body = normal.json()
    assert set(normal_body) <= set(props)
    assert set(envelope["required"]) <= set(normal_body)
    assert trace_views.TRACE_LIST_RECORDING_WITHHELD_FIELD not in normal_body
    assert trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER not in normal

    store.error = ServerException("Timeout exceeded", code=159)
    degraded = _trace_list_response(auth_client, observe_project)
    assert degraded.status_code == status.HTTP_200_OK, degraded.content
    degraded_body = degraded.json()
    assert set(degraded_body) <= set(props)
    assert set(envelope["required"]) <= set(degraded_body)
    assert degraded_body[trace_views.TRACE_LIST_RECORDING_WITHHELD_FIELD] is True
    assert degraded[trace_views.TRACE_LIST_RECORDING_WITHHELD_HEADER] == "true"


# --- Trace row list: rows strict mode leaves as they are ---------------------------


def _url_free_row():
    """A trace row with no URL, no recording field and no attachment: strict
    mode leaves it as it is."""
    return {
        "metadata": {"note": "kept"},
        "input": {"transcript": "hello"},
        "output": "done",
    }


def _listed(sent):
    """The trace ids a statement of the evidence read lists (each list ends
    with one empty pair)."""
    return [trace_id for _, trace_id in sent["params"]["ev_pairs"] if trace_id]


def _count_organization_calls(monkeypatch):
    """Record each ask of whether the organization has a simulation call."""
    asked = []
    has_calls = recording_visibility.organization_has_calls

    def recorded(*args, **kwargs):
        asked.append(args)
        return has_calls(*args, **kwargs)

    monkeypatch.setattr(recording_visibility, "organization_has_calls", recorded)
    return asked


def test_the_trace_row_list_serves_a_url_free_row_as_stored_with_no_read(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    # The trace links a call whose run keeps no recordings, but its row holds
    # nothing strict mode would leave out: it is served alike either way, so
    # its trace is not read and nothing is looked up.
    call = _call_with_own_urls(organization, workspace, "traces")
    row = _url_free_row()
    _add_trace(observe_project, store, "linked", [linked_attributes(call.id)], row)
    asked = _count_organization_calls(monkeypatch)

    rows = _trace_rows(auth_client, observe_project)

    served = rows["linked"]
    assert_served_as_stored(served, row)
    assert simulation_recordings.strict_mode_payload(
        json.loads(json.dumps(served))
    ) == (served)
    assert store.calls == []
    assert asked == []


def test_the_trace_row_list_reads_a_url_free_rows_trace_after_a_named_call(
    auth_client, observe_project, organization, workspace, store
):
    call = _call_with_own_urls(organization, workspace, "traces")
    free_row = _url_free_row()
    free = _add_trace(
        observe_project, store, "free", [linked_attributes(call.id)], free_row
    )
    held = _add_trace(observe_project, store, "held", [linked_attributes(call.id)])

    rows = _trace_rows(auth_client, observe_project)

    assert_no_recording(rows["held"])
    _assert_no_url(rows["held"])
    assert_served_as_stored(rows["free"], free_row)
    # The URL-holding trace first; it names a call, so the other trace is read
    # too, for a mark that may withhold that call.
    assert store.statements() == ["probe", "evidence", "probe", "evidence"]
    assert [_listed(sent) for sent in store.calls] == [[held], [held], [free], [free]]


def test_the_trace_row_list_reads_only_the_url_holding_traces_where_none_names_a_call(
    auth_client, observe_project, organization, workspace, store
):
    linked_call(organization, workspace, "traces")
    free_row = _url_free_row()
    _add_trace(observe_project, store, "free", [{"call.status": "ended"}], free_row)
    held = _add_trace(observe_project, store, "held", [{"call.status": "ended"}])

    rows = _trace_rows(auth_client, observe_project)

    assert_served_as_stored(rows["held"])
    assert_served_as_stored(rows["free"], free_row)
    assert store.statements() == ["probe", "evidence"]
    assert [_listed(sent) for sent in store.calls] == [[held], [held]]


def test_the_trace_row_list_serves_a_url_holding_row_with_no_span_strict(
    auth_client, observe_project, organization, workspace, store
):
    # Beside a row that needs no verdict, a URL-holding row whose trace the
    # store holds no span of still has none: it is served with no URL at all.
    linked_call(organization, workspace, "full")
    free_row = _url_free_row()
    _add_trace(observe_project, store, "free", [{"call.status": "ended"}], free_row)
    _add_trace(observe_project, store, "no-span", [], _docs_row())

    rows = _trace_rows(auth_client, observe_project)

    _assert_no_url(rows["no-span"])
    assert rows["no-span"]["metadata"]["note"] == "kept"
    assert_served_as_stored(rows["free"], free_row)


def test_the_trace_row_list_withholds_a_call_a_url_free_traces_mark_names(
    auth_client, observe_project, organization, workspace, store
):
    # The URL-holding row's trace links a call whose run keeps its recordings.
    # A span of the URL-free row's trace links the same call and carries the
    # origin mark of a run that keeps none: the mark withholds the call for
    # every row of the page, so the URL-free trace is read after the first.
    kept = _call_with_own_urls(organization, workspace, "full")
    run_test, _, _ = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    free_row = _url_free_row()
    free = _add_trace(
        observe_project, store, "free", [{"call.status": "ended"}], free_row
    )
    store.elements[free] = [_no_recording_mark_of(run_test, str(kept.id))]
    held = _add_trace(observe_project, store, "held", [linked_attributes(kept.id)])

    rows = _trace_rows(auth_client, observe_project)

    assert_no_recording(rows["held"])
    _assert_no_url(rows["held"])
    assert_served_as_stored(rows["free"], free_row)
    assert [_listed(sent) for sent in store.calls] == [[held], [held], [free], [free]]


def _no_recording_mark_of(run_test, *links):
    """An evidence element: a span linking ``links`` that carries the origin
    mark of ``run_test``."""
    return (
        tuple(links),
        "",
        1,
        (("run_test_id", str(run_test.id)),),
        0,
        (),
        (),
        (),
        "",
    )


def test_a_provider_call_id_alone_in_the_first_read_starts_the_second(
    auth_client, observe_project, organization, workspace, store
):
    # The URL-holding row's trace names the call only by its provider call id.
    # A span of the URL-free row's trace links that call with the origin mark
    # of a run that keeps no recordings: read second, it withholds the call.
    from simulate.models.test_execution import CallExecution

    kept = _call_with_own_urls(organization, workspace, "full")
    CallExecution._base_manager.filter(id=kept.id).update(
        service_provider_call_id="provider-call-1"
    )
    run_test, _, _ = _voice_run(organization, workspace)
    _own(run_test, "traces", organization, workspace)
    free_row = _url_free_row()
    free = _add_trace(
        observe_project, store, "free", [{"call.status": "ended"}], free_row
    )
    store.elements[free] = [_no_recording_mark_of(run_test, str(kept.id))]
    held = _add_trace(observe_project, store, "held", [{"call.status": "ended"}])
    store.elements[held] = [((), "provider-call-1", 0, (), 0, (), (), (), "")]

    rows = _trace_rows(auth_client, observe_project)

    assert [_listed(sent) for sent in store.calls] == [[held], [held], [free], [free]]
    assert_no_recording(rows["held"])
    _assert_no_url(rows["held"])
    assert_served_as_stored(rows["free"], free_row)


def test_an_origin_mark_alone_in_the_first_read_starts_the_second(
    auth_client, observe_project, organization, workspace, store
):
    # The URL-holding row's trace names no call: one span carries the origin
    # mark and names no run, which withholds it. The mark may share calls
    # with other traces of the page, so the URL-free trace is read too.
    linked_call(organization, workspace, "full")
    free_row = _url_free_row()
    free = _add_trace(
        observe_project, store, "free", [{"call.status": "ended"}], free_row
    )
    held = _add_trace(observe_project, store, "held", [{"call.status": "ended"}])
    store.elements[held] = [((), "", 1, (), 0, (), (), (), "")]

    rows = _trace_rows(auth_client, observe_project)

    assert [_listed(sent) for sent in store.calls] == [[held], [held], [free], [free]]
    _assert_no_url(rows["held"])
    assert_served_as_stored(rows["free"], free_row)


def test_the_trace_headers_gate_a_row_with_no_trace_by_its_own_links(
    organization, workspace, store
):
    from tracer.views import trace as trace_views

    withheld = _call_with_own_urls(organization, workspace, "traces")
    free = {"id": str(uuid.uuid4()), "project": str(uuid.uuid4()), **_url_free_row()}
    store.add(free["id"], {"call.status": "ended"})
    keyless = {"id": None, "project": None, **_trace_row()}
    keyless["metadata"] = {**keyless["metadata"], "call_execution_id": str(withheld.id)}

    simulation_recordings.withhold_trace_headers(
        organization,
        [free, keyless],
        trace_views._trace_evidence_execute,
        {},
        deadline=ReadDeadline.start(30_000),
    )

    # Gated by its own link: the call's own recording and the recording
    # field are left out.
    served = json.dumps(keyless, default=str)
    assert CALL_URL not in served
    assert STEREO_URL not in served
    assert keyless["metadata"]["note"] == "kept"
    assert_served_as_stored(free, _url_free_row())
    # A row names the call itself: every trace of the page is read at once.
    assert [_listed(sent) for sent in store.calls] == [[free["id"]], [free["id"]]]


# --- Trace row list: one request wall -----------------------------------------------


class _ExpiringWall:
    """A request wall that runs out once ``expired`` is set."""

    def __init__(self):
        self.expired = False
        self._wall = ReadDeadline.start(30_000)

    def remaining_ms(self, cap_ms=None, *, floor_ms=25):
        if self.expired:
            raise ReadDeadlineExceeded("read deadline exceeded")
        return self._wall.remaining_ms(cap_ms, floor_ms=floor_ms)


def _is_page_count(sql):
    return "COUNT(*)" in sql and '"tracer_trace"' in sql


def _timeout_ms(text: str) -> int:
    """A ``statement_timeout`` setting, in milliseconds."""
    match = re.fullmatch(r"(\d+)\s*(ms|s|min|h)?", text.strip())
    assert match is not None, text
    value, unit = match.groups()
    return (
        int(value) * {"ms": 1, "s": 1_000, "min": 60_000, "h": 3_600_000}[unit or "ms"]
    )


def _page_count_timeouts(wrapper_connection):
    """Install on ``wrapper_connection`` a wrapper that records the
    ``statement_timeout`` in force right after the page's COUNT."""
    seen = []

    def after_count(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if _is_page_count(sql):
            with context["connection"].connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('statement_timeout')")
                seen.append(_timeout_ms(cursor.fetchone()[0]))
        return result

    return seen, wrapper_connection.execute_wrapper(after_count)


def test_the_trace_row_list_is_unavailable_where_its_wall_runs_out_in_the_page_read(
    auth_client, observe_project, organization, workspace, store, monkeypatch
):
    from django.db import connection

    from tracer.services.clickhouse import list_request_deadline as list_deadline

    call = _call_with_own_urls(organization, workspace, "traces")
    _linked_trace(observe_project, store, "linked", call.id, "root")
    wall = _ExpiringWall()
    monkeypatch.setattr(
        list_deadline, "ReadDeadline", SimpleNamespace(start=lambda _wall_ms: wall)
    )

    def expire_at_count(execute, sql, params, many, context):
        if _is_page_count(sql):
            wall.expired = True
        return execute(sql, params, many, context)

    with connection.execute_wrapper(expire_at_count):
        response = _trace_list_response(auth_client, observe_project)

    assert_unavailable(response)
    # No gate statement is sent once the wall has run out.
    assert store.calls == []


def test_the_trace_row_list_sends_its_page_read_with_what_is_left_of_its_wall(
    auth_client, observe_project, organization, workspace, store
):
    from django.db import connection

    from tracer.views import trace as trace_views

    linked_call(organization, workspace, "full")
    _add_trace(observe_project, store, "plain", [{"call.status": "ended"}])
    seen, wrapper = _page_count_timeouts(connection)

    with wrapper:
        _trace_rows(auth_client, observe_project)

    assert len(seen) == 1
    assert 0 < seen[0] <= trace_views.TRACE_LIST_WALL_DEADLINE_MS


_SLOW_COUNT_S = 30


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("routed_to_replica", [False, True], ids=["default", "replica"])
def test_the_trace_row_list_stops_a_slow_page_read_at_its_wall(
    request, auth_client, observe_project, store, monkeypatch, routed_to_replica
):
    from django.db import connection

    from tracer.services.clickhouse import list_request_deadline as list_deadline

    # The page read goes to the connection the router sends it to.
    page_connection = (
        request.getfixturevalue("lagging_replica").connection
        if routed_to_replica
        else connection
    )
    _add_trace(observe_project, store, "plain", [{"call.status": "ended"}])
    monkeypatch.setattr(
        list_deadline,
        "ReadDeadline",
        SimpleNamespace(start=lambda _wall_ms: ReadDeadline.start(3_000)),
    )
    stopped = []

    def slow_count(execute, sql, params, many, context):
        if not _is_page_count(sql):
            return execute(sql, params, many, context)
        slow = (
            f"SELECT page_count.* FROM ({sql}) AS page_count, "
            f"(SELECT pg_sleep({_SLOW_COUNT_S})) AS slow"
        )
        try:
            return execute(slow, params, many, context)
        except OperationalError as exc:
            stopped.append(exc)
            raise

    started = time.monotonic()
    with page_connection.execute_wrapper(slow_count):
        response = _trace_list_response(auth_client, observe_project)
    elapsed_s = time.monotonic() - started

    assert_unavailable(response)
    # The COUNT itself was cancelled by its statement timeout, well before it
    # would have ended, and no transaction is left open on either connection.
    assert len(stopped) == 1
    assert "statement timeout" in str(stopped[0])
    assert elapsed_s < _SLOW_COUNT_S / 3
    for used in (connection, page_connection):
        assert (used.in_atomic_block, used.get_autocommit()) == (False, True)


# --- Trace comparison ------------------------------------------------------------


def _compare(client, versions):
    return client.post(
        "/tracer/trace/compare_traces/",
        {"project_version_ids": [str(version.id) for version in versions]},
        format="json",
    )


@pytest.fixture
def compared(project, project_version, store):
    """Two versions of the project, each with one trace of the same input,
    and a function that links each version's trace to a call; ``rows`` gives
    each trace's row (``_trace_row`` where none is given)."""
    from tracer.models.project_version import ProjectVersion

    second = ProjectVersion.objects.create(
        project=project, name="Second Run", version="v2", metadata={}
    )

    def link(first_call, second_call, rows=(None, None)):
        for version, call, row in zip(
            (project_version, second), (first_call, second_call), rows, strict=True
        ):
            _add_trace(
                project,
                store,
                f"call-{version.version}",
                [linked_attributes(call.id)],
                row=row,
                project_version=version,
            )
        return project_version, second

    return link


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_trace_comparison_serves_no_recording_of_a_withheld_trace(
    auth_client, organization, workspace, compared, level
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")
    first, second = compared(withheld, kept)

    response = _compare(auth_client, [first, second])

    assert response.status_code == status.HTTP_200_OK, response.content
    comparison = response.json()["result"]["trace_comparison"]
    assert_no_recording(comparison[str(first.id)])
    assert_served_as_stored(comparison[str(second.id)])


def test_the_trace_comparison_is_unavailable_where_its_trace_read_fails(
    auth_client, organization, workspace, compared, store
):
    withheld = _call_with_own_urls(organization, workspace, "traces")
    kept = _call_with_own_urls(organization, workspace, "full")
    first, second = compared(withheld, kept)
    store.error = ReadDeadlineExceeded("read deadline")

    response = _compare(auth_client, [first, second])

    assert_unavailable(response)


def test_the_trace_comparison_serves_url_free_rows_of_a_withheld_trace_as_stored(
    auth_client, organization, workspace, compared, store
):
    withheld = _call_with_own_urls(organization, workspace, "traces")
    versions = compared(withheld, withheld, rows=(_url_free_row(), _url_free_row()))

    response = _compare(auth_client, list(versions))

    assert response.status_code == status.HTTP_200_OK, response.content
    comparison = response.json()["result"]["trace_comparison"]
    for version in versions:
        assert_served_as_stored(comparison[str(version.id)], _url_free_row())
    assert store.calls == []


def test_the_trace_comparison_still_serves_a_url_holding_row_strict(
    auth_client, organization, workspace, compared
):
    withheld = _call_with_own_urls(organization, workspace, "traces")
    # The same input, so the two traces are compared; the second row's other
    # fields hold recordings.
    first, second = compared(
        withheld,
        withheld,
        rows=(_url_free_row(), {**_trace_row(), "input": {"transcript": "hello"}}),
    )

    response = _compare(auth_client, [first, second])

    assert response.status_code == status.HTTP_200_OK, response.content
    comparison = response.json()["result"]["trace_comparison"]
    assert_served_as_stored(comparison[str(first.id)], _url_free_row())
    assert_no_recording(comparison[str(second.id)])
    _assert_no_url(comparison[str(second.id)])


# --- Trace detail ----------------------------------------------------------------

# An annotation of the root span holding a copy of the linked call's own
# recording, as a value and quoted in a note, and an eval explanation that
# quotes a recording of the root span in a sentence.
ANNOTATION_VALUE = {"audio": CALL_URL, "note": f"kept, heard at {CALL_URL}."}
EXPLANATION = f"Heard {STEREO_URL}, then silence."


@pytest.fixture
def scored_trace_detail(
    auth_client, observe_project, organization, workspace, monkeypatch
):
    """GET the trace detail of a trace whose root span has ``attributes`` and
    carries an eval score whose explanation and an annotation whose value
    hold a copy of a recording, with a trace row holding ``row`` when
    given."""
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2 import trace_detail_reads

    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    template = EvalTemplate.objects.create(
        name=f"score-{uuid.uuid4().hex[:8]}",
        description="A score",
        organization=organization,
        workspace=workspace,
        config={"output": "score"},
    )
    config = CustomEvalConfig.objects.create(
        name="score",
        project=observe_project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )

    def get(attributes, row=None):
        trace_id = str(uuid.uuid4())
        if row is not None:
            # The trace row the header is read from.
            Trace.objects.create(
                id=trace_id, project=observe_project, name="call", **row
            )
        root = span_row(observe_project, attributes, span_id="root", trace_id=trace_id)
        child = span_row(
            observe_project, CHILD_ATTRIBUTES, trace_id=trace_id, parent="root"
        )
        detail = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child),
            eval_config_ids=(str(config.id),),
            evals=(
                {
                    "span_id": "root",
                    "eval_config_id": str(config.id),
                    "output_float": 0.5,
                    "status": "completed",
                    "eval_explanation": EXPLANATION,
                    "target_type": "span",
                },
            ),
            annotations=(
                {
                    "span_id": "root",
                    "label_id": str(uuid.uuid4()),
                    "value": json.dumps(ANNOTATION_VALUE),
                },
            ),
            query_count=3,
            elapsed_ms=1.0,
        )

        def read(**kwargs):
            # The project's eval configs are resolved as the real read does.
            kwargs["eval_config_ids_resolver"](str(observe_project.id))
            return detail

        monkeypatch.setattr(trace_detail_reads, "read_trace_detail", read)
        return auth_client.get(f"/tracer/trace/{trace_id}/")

    return get


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_withholds_the_scores_and_annotations_of_a_withheld_trace(
    scored_trace_detail, organization, workspace, level
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")

    withheld_response = scored_trace_detail(linked_attributes(withheld.id))
    kept_response = scored_trace_detail(linked_attributes(kept.id))

    assert withheld_response.status_code == status.HTTP_200_OK
    result = withheld_response.json()["result"]
    served = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in served
    root = result["observation_spans"][0]
    # Only the recordings are cut out of the text that quotes them.
    assert "then silence" in root["eval_scores"][0]["explanation"]
    assert "then silence" in json.dumps(root["eval_rollup"], default=str)
    value = root["annotations"][0]["value"]
    assert "audio" not in value
    assert value["note"].startswith("kept, heard at")
    # A trace of a run that keeps its recordings is served as it is read.
    assert kept_response.status_code == status.HTTP_200_OK
    kept_root = kept_response.json()["result"]["observation_spans"][0]
    assert kept_root["eval_scores"][0]["explanation"] == EXPLANATION
    assert kept_root["annotations"][0]["value"] == ANNOTATION_VALUE
    assert EXPLANATION in json.dumps(kept_root["eval_rollup"], default=str)


@pytest.mark.integration
def test_trace_detail_decides_recordings_from_resource_attributes(
    auth_client, observe_project, organization, workspace
):
    from tracer.models.trace import Trace

    seeded = _Seeded(observe_project)
    attributes = _with_docs(linked_attributes(None))
    for level in ("traces", "full"):
        run_test, execution, _ = _voice_run(organization, workspace, calls=0)
        _own(run_test, level, organization, workspace)
        trace_id = seeded.add(
            level,
            attributes,
            children=(CHILD_ATTRIBUTES,),
            resource_attributes={
                RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
                SIMULATION_RUN_ID_KEY: str(execution.id),
            },
        )
        Trace.objects.create(
            id=trace_id, project=observe_project, name="call", **_docs_row()
        )
        response = auth_client.get(f"/tracer/trace/{trace_id}/")
        assert response.status_code == status.HTTP_200_OK, response.content
        assert str(execution.id).encode() not in response.content
        assert b'"resource_attributes"' not in response.content
        body = response.json()
        result = body["result"]
        root = result["observation_spans"][0]
        root_attributes = root["observation_span"]["span_attributes"]
        assert root_attributes["call.status"] == "ended"
        if level == "traces":
            _assert_no_url(body)
        else:
            assert root_attributes == attributes
            child = root["children"][0]["observation_span"]
            assert child["span_attributes"] == CHILD_ATTRIBUTES
            assert result["trace"]["metadata"] == _docs_row()["metadata"]


def _earlier_version_holding(place, execution, call):
    """The fields only the earlier stored version of a span holds: a call link
    in its attributes, or a simulation mark and run reference in its metadata
    or its resource attributes."""
    mark = {
        RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
        SIMULATION_RUN_ID_KEY: str(execution.id),
    }
    fields: dict[str, Any] = {
        "name": "earlier content",
        "span_attributes": linked_attributes(call.id if place == "link" else None),
        "metadata": mark if place == "metadata" else {},
        # Distinct service names keep both physical rows in the fixture even if
        # ClickHouse merges its parts between requests.
        "resource_attributes": {
            "service.name": "previous-service",
            **(mark if place == "resource" else {}),
        },
    }
    return fields


@pytest.mark.integration
@pytest.mark.parametrize("place", ["link", "metadata", "resource"])
@pytest.mark.parametrize("level", ["traces", "full"])
def test_trace_detail_and_list_decide_recordings_across_stored_span_versions(
    auth_client, observe_project, organization, workspace, level, place
):
    from django.core.cache import cache

    from tracer.models.trace import Trace

    run_test, execution, (call,) = _voice_run(organization, workspace)
    _own(run_test, level, organization, workspace)
    trace_id = str(uuid.uuid4())
    Trace.objects.create(
        id=trace_id, project=observe_project, name="versioned", **_trace_row()
    )
    seeded = _Seeded(observe_project)
    root = seeded._span(
        trace_id, None, "conversation", linked_attributes(None), seeded.start
    )
    # Same logical identity: only the earlier version links the call or holds
    # the mark; the later one drops it and is the one the detail serves.
    earlier = {**root, **_earlier_version_holding(place, execution, call)}
    latest = {
        **root,
        "name": "latest content",
        "created_at": seeded.start + timedelta(seconds=1),
        "resource_attributes": {},
    }
    seed_ch_spans([earlier, latest], version_from_created_at=True)
    cache.clear()

    listed = _trace_rows(auth_client, observe_project)["versioned"]
    response = auth_client.get(f"/tracer/trace/{trace_id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    (entry,) = body["result"]["observation_spans"]
    span = entry["observation_span"]
    assert span["name"] == "latest content"
    if level == "traces":
        _assert_no_url(listed)
        _assert_no_url(body)
    else:
        assert listed["metadata"]["recording_url"] == STEREO_URL
        assert span["span_attributes"]["recording_url"] == RECORDING_URL


def _row_linked_to(call):
    """A trace row of ``_trace_row`` whose own metadata links ``call``."""
    row = _trace_row()
    row["metadata"] = {**row["metadata"], "call_execution_id": str(call.id)}
    return row


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_withholds_a_trace_linked_in_its_trace_row_metadata_only(
    scored_trace_detail, organization, workspace, level
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")
    withheld_row, kept_row = _row_linked_to(withheld), _row_linked_to(kept)

    # No span of either trace links a call: only its trace row does.
    withheld_response = scored_trace_detail(linked_attributes(None), row=withheld_row)
    kept_response = scored_trace_detail(linked_attributes(None), row=kept_row)

    assert withheld_response.status_code == status.HTTP_200_OK
    result = withheld_response.json()["result"]
    served = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in served
    # The header and every span of the trace are served without them.
    assert_no_recording(result["trace"])
    root = result["observation_spans"][0]
    assert "then silence" in root["eval_scores"][0]["explanation"]
    # A trace of a run that keeps its recordings is served as it is read.
    assert kept_response.status_code == status.HTTP_200_OK
    kept_result = kept_response.json()["result"]
    assert kept_result["trace"]["metadata"] == kept_row["metadata"]
    assert kept_result["trace"]["input"] == kept_row["input"]
    kept_root = kept_result["observation_spans"][0]
    assert kept_root["eval_scores"][0]["explanation"] == EXPLANATION
    assert kept_root["annotations"][0]["value"] == ANNOTATION_VALUE


def test_trace_detail_is_unavailable_where_a_recording_lookup_fails(
    scored_trace_detail, organization, workspace, monkeypatch
):
    call = _call_with_own_urls(organization, workspace, "traces")
    _fail_lookups(monkeypatch)

    response = scored_trace_detail(linked_attributes(call.id))

    assert_unavailable(response)


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_trace_detail_serves_a_withheld_trace_with_no_url_at_all(
    scored_trace_detail, organization, workspace, level
):
    # The organization is known and the link names a call of it: every URL
    # is left out all the same, not only the recordings.
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")

    withheld_response = scored_trace_detail(
        _with_docs(linked_attributes(withheld.id)), row=_docs_row()
    )
    kept_response = scored_trace_detail(
        _with_docs(linked_attributes(kept.id)), row=_docs_row()
    )

    assert withheld_response.status_code == status.HTTP_200_OK
    result = withheld_response.json()["result"]
    _assert_no_url(result)
    # Only the URLs are left out: the rest is served.
    trace = result["trace"]
    assert trace["metadata"]["note"] == "kept"
    assert trace["input"]["transcript"] == "hello"
    assert trace["output"].startswith("done, see")
    served = json.dumps(result, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served
    # A trace of a run that keeps its recordings is served as it is read.
    assert kept_response.status_code == status.HTTP_200_OK
    kept_result = kept_response.json()["result"]
    assert kept_result["trace"]["metadata"] == _docs_row()["metadata"]
    assert kept_result["trace"]["input"] == _docs_row()["input"]
    assert kept_result["trace"]["output"] == _docs_row()["output"]
    kept_served = json.dumps(kept_result, default=str)
    assert f"See {DOCS_URL} now" in kept_served
    assert STEREO_URL in kept_served
    kept_root = kept_result["observation_spans"][0]
    assert kept_root["eval_scores"][0]["explanation"] == EXPLANATION


def _unknown_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hand the gate no organization; the request's project scope is still
    read with the request's own."""
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda _request: None
    )


def _provider_id_attributes() -> dict[str, Any]:
    """``_with_docs`` of a pulled voice call's attributes whose raw provider
    log names a provider call id that no call holds: no link and no mark."""
    attributes = linked_attributes(None)
    raw_log = json.loads(attributes["raw_log"])
    raw_log["id"] = f"provider-{uuid.uuid4().hex}"
    attributes["raw_log"] = json.dumps(raw_log)
    links, provider_call_id = span_call_links(attributes)
    assert not links
    assert provider_call_id
    return _with_docs(attributes)


def _recording_keys_holding_a_url(value: Any) -> list[str]:
    """The keys anywhere in ``value`` that name a recording and hold a URL;
    an empty value holds none."""
    found: list[str] = []
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                held = json.dumps(child, default=str)
                if "record" in str(key).lower() and "://" in held:
                    found.append(str(key))
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _assert_served_as_read(result: Any) -> None:
    """The trace detail served as it is read: the header of ``_docs_row``,
    the root span's recordings and other URL, its score and annotation."""
    docs_row = _docs_row()
    assert result["trace"]["metadata"] == docs_row["metadata"]
    assert result["trace"]["input"] == docs_row["input"]
    assert result["trace"]["output"] == docs_row["output"]
    served = json.dumps(result, default=str)
    assert STEREO_URL in served
    assert RECORDING_URL in served
    assert f"See {DOCS_URL} now" in served
    root = result["observation_spans"][0]
    assert root["eval_scores"][0]["explanation"] == EXPLANATION
    assert root["annotations"][0]["value"] == ANNOTATION_VALUE


@pytest.mark.parametrize("row", [_docs_row(), None], ids=["trace-row", "no-row"])
def test_trace_detail_serves_a_provider_id_trace_in_strict_mode_if_org_unknown(
    scored_trace_detail: Any,
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any] | None,
) -> None:
    # The organization is unknown, so the provider call id cannot be matched
    # to a call: the trace is withheld, in strict mode.
    _unknown_organization(monkeypatch)

    response = scored_trace_detail(_provider_id_attributes(), row=row)

    assert response.status_code == status.HTTP_200_OK
    result = response.json()["result"]
    _assert_no_url(result)
    assert _recording_keys_holding_a_url(result) == []
    # Only the URLs are left out: the rest is served.
    served = json.dumps(result, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served
    root = result["observation_spans"][0]
    assert "then silence" in root["eval_scores"][0]["explanation"]
    if row is not None:
        assert result["trace"]["metadata"]["note"] == "kept"
        assert result["trace"]["input"]["transcript"] == "hello"


def test_trace_detail_keeps_the_urls_of_an_unlinked_trace_if_org_unknown(
    scored_trace_detail: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The twin: no link, no mark and no provider call id, so the trace is
    # served as it is read where the organization is unknown.
    _unknown_organization(monkeypatch)
    attributes = _with_docs(linked_attributes(None))
    assert span_call_links(attributes) == (frozenset(), None)

    response = scored_trace_detail(attributes, row=_docs_row())

    assert response.status_code == status.HTTP_200_OK
    _assert_served_as_read(response.json()["result"])


def test_trace_detail_keeps_a_provider_id_trace_matching_no_call_if_org_known(
    scored_trace_detail: Any,
) -> None:
    # The organization is known: the provider call id is looked up there and
    # matches no call, so the trace is served as it is read.
    response = scored_trace_detail(_provider_id_attributes(), row=_docs_row())

    assert response.status_code == status.HTTP_200_OK
    _assert_served_as_read(response.json()["result"])


# --- Span detail -----------------------------------------------------------------

# The message of an eval of the span that errored, quoting the linked call's
# own recording in a sentence.
ERROR_MESSAGE = f"Could not fetch {CALL_URL}: timed out."


@pytest.fixture
def scored_span_detail(auth_client, observe_project, monkeypatch):
    """GET the span detail of a span with ``attributes`` whose eval metrics
    quote a copy of a recording: a score's explanation (``explanation``) and
    the message of an eval that errored. ``fields`` replace those of the
    span's row."""
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.views import observation_span as views

    monkeypatch.setattr(views, "V2AnalyticsQueryService", lambda: object())

    def get(attributes, explanation=EXPLANATION, **fields):
        row = {**span_row(observe_project, attributes), **fields}
        evals = [
            {
                "span_id": row["id"],
                "eval_config_id": str(uuid.uuid4()),
                "output_float": 0.5,
                "status": "completed",
                "eval_explanation": explanation,
            },
            {
                "span_id": row["id"],
                "eval_config_id": str(uuid.uuid4()),
                "error": True,
                "error_message": ERROR_MESSAGE,
                "status": "errored",
            },
        ]
        detail = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(row,),
            eval_config_ids=(),
            evals=tuple(evals),
            annotations=(),
            query_count=1,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr(
            trace_detail_reads,
            "read_span_detail",
            lambda **_: detail,
        )
        return auth_client.get(f"/tracer/observation-span/{row['id']}/")

    return get


def _explanations(result):
    return sorted(entry["explanation"] for entry in result["evals_metrics"].values())


def _metrics_but_text(result):
    """Each eval metric of a span detail with its explanation left out."""
    return sorted(
        json.dumps(
            {key: value for key, value in entry.items() if key != "explanation"},
            sort_keys=True,
        )
        for entry in result["evals_metrics"].values()
    )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_withholds_the_eval_metrics_of_a_withheld_span(
    scored_span_detail, organization, workspace, level
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")

    withheld_response = scored_span_detail(linked_attributes(withheld.id))
    kept_response = scored_span_detail(linked_attributes(kept.id))

    assert withheld_response.status_code == status.HTTP_200_OK
    result = withheld_response.json()["result"]
    served = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in served
    # Only the recordings are cut out of the text that quotes them.
    error_text, score_text = _explanations(result)
    assert error_text.startswith("Could not fetch")
    assert "timed out" in error_text
    assert score_text.startswith("Heard")
    assert "then silence" in score_text
    assert result["observation_span"]["span_attributes"]["call.status"] == "ended"
    # A span of a run that keeps its recordings is served as it is read.
    assert kept_response.status_code == status.HTTP_200_OK
    kept_result = kept_response.json()["result"]
    assert _explanations(kept_result) == sorted([EXPLANATION, ERROR_MESSAGE])
    assert _metrics_but_text(kept_result) == _metrics_but_text(result)
    kept_attributes = kept_result["observation_span"]["span_attributes"]
    assert kept_attributes["conversation.recording.stereo"] == STEREO_URL


# An eval explanation that quotes a URL that names no recording.
DOCS_EXPLANATION = f"Read {DOCS_URL} before scoring."


def _docs_span_fields():
    """The input, output and metadata of a span row, each holding
    ``DOCS_URL``."""
    return {
        "input": json.dumps({"question": f"See {DOCS_URL} first"}),
        "output": json.dumps({"answer": "booked", "page": DOCS_URL}),
        "metadata_json": json.dumps({"help": DOCS_URL}),
    }


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_serves_a_withheld_span_with_no_url_at_all(
    scored_span_detail, organization, workspace, level
):
    # The organization is known and the link names a call of it: every URL
    # is left out all the same, the eval metrics' included.
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")

    withheld_response = scored_span_detail(
        _with_docs(linked_attributes(withheld.id)),
        DOCS_EXPLANATION,
        **_docs_span_fields(),
    )
    kept_response = scored_span_detail(
        _with_docs(linked_attributes(kept.id)),
        DOCS_EXPLANATION,
        **_docs_span_fields(),
    )

    assert withheld_response.status_code == status.HTTP_200_OK
    result = withheld_response.json()["result"]
    _assert_no_url(result)
    # Only the URLs are left out: the rest is served.
    error_text, score_text = _explanations(result)
    assert error_text.startswith("Could not fetch")
    assert score_text.startswith("Read")
    assert "before scoring" in score_text
    span = result["observation_span"]
    assert span["span_attributes"]["call.status"] == "ended"
    assert span["input"]["question"].startswith("See")
    assert span["output"]["answer"] == "booked"
    # A span of a run that keeps its recordings is served as it is read.
    assert kept_response.status_code == status.HTTP_200_OK
    kept_result = kept_response.json()["result"]
    assert _explanations(kept_result) == sorted([DOCS_EXPLANATION, ERROR_MESSAGE])
    kept_span = kept_result["observation_span"]
    assert kept_span["input"] == {"question": f"See {DOCS_URL} first"}
    assert kept_span["output"] == {"answer": "booked", "page": DOCS_URL}
    assert kept_span["metadata"] == {"help": DOCS_URL}
    assert kept_span["span_attributes"]["docs.page"] == DOCS_URL
    assert kept_span["span_attributes"]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_span_detail_withholds_a_span_linked_in_its_trace_row_metadata_only(
    scored_span_detail, observe_project, organization, workspace, level
):
    from tracer.models.trace import Trace

    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")

    def trace_of(call):
        """A trace whose trace row alone links ``call``; returns its id."""
        trace_id = str(uuid.uuid4())
        Trace.objects.create(
            id=trace_id, project=observe_project, name="call", **_row_linked_to(call)
        )
        return trace_id

    # The span links no call itself: only its trace row does.
    withheld_response = scored_span_detail(
        _with_docs(linked_attributes(None)),
        DOCS_EXPLANATION,
        trace_id=trace_of(withheld),
        **_docs_span_fields(),
    )
    kept_response = scored_span_detail(
        _with_docs(linked_attributes(None)),
        DOCS_EXPLANATION,
        trace_id=trace_of(kept),
        **_docs_span_fields(),
    )

    assert withheld_response.status_code == status.HTTP_200_OK
    result = withheld_response.json()["result"]
    # The span and its eval metrics are served with no URL at all.
    _assert_no_url(result)
    error_text, score_text = _explanations(result)
    assert error_text.startswith("Could not fetch")
    assert score_text.startswith("Read")
    assert "before scoring" in score_text
    span = result["observation_span"]
    assert span["span_attributes"]["call.status"] == "ended"
    assert span["output"]["answer"] == "booked"
    # A span of a run that keeps its recordings is served as it is read.
    assert kept_response.status_code == status.HTTP_200_OK
    kept_result = kept_response.json()["result"]
    assert _explanations(kept_result) == sorted([DOCS_EXPLANATION, ERROR_MESSAGE])
    kept_span = kept_result["observation_span"]
    assert kept_span["metadata"] == {"help": DOCS_URL}
    assert kept_span["span_attributes"]["docs.page"] == DOCS_URL
    assert kept_span["span_attributes"]["conversation.recording.stereo"] == STEREO_URL


def test_span_detail_is_unavailable_where_a_recording_lookup_fails(
    auth_client, observe_project, organization, workspace, monkeypatch
):
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.views import observation_span as views

    call = _call_with_own_urls(organization, workspace, "traces")
    row = span_row(observe_project, linked_attributes(call.id))
    monkeypatch.setattr(views, "V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        trace_detail_reads,
        "read_span_detail",
        lambda **_: SimpleNamespace(spans=[row], evals=[]),
    )
    _fail_lookups(monkeypatch)

    response = auth_client.get(f"/tracer/observation-span/{row['id']}/")

    assert_unavailable(response)


# --- Shared trace ----------------------------------------------------------------


@pytest.fixture
def shared_trace(observe_project, organization, workspace, monkeypatch):
    """Resolve a shared link of the organization to a trace whose trace row
    holds ``row`` (``_docs_row`` where none is given) and whose root span,
    read from the trace store, links the given call (none for ``None``) and
    holds ``DOCS_URL``, with a child span under it."""
    from tracer.models.trace import Trace
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader
    from tracer.views import shared_link

    monkeypatch.setattr(
        shared_link, "_get_shared_trace_project_id", lambda *_: str(observe_project.id)
    )
    # The evidence read of every stored row of the trace, run for each link,
    # is stood in as naming nothing: the rows served decide.
    monkeypatch.setattr(
        shared_link, "_shared_trace_version_evidence", lambda *_: ((), False)
    )
    monkeypatch.setattr(CHSpanReader, "to_django_dict", staticmethod(lambda s: s))

    def get(call_id, row=None):
        trace_id = str(uuid.uuid4())
        Trace.objects.create(
            id=trace_id, project=observe_project, name="call", **(row or _docs_row())
        )
        root_id, child_id = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
        spans = [
            {
                "id": root_id,
                "parent_span_id": None,
                "name": "conversation",
                "input": f"See {DOCS_URL} first",
                "output": "customer-ended-call",
                "metadata": {"help": DOCS_URL},
                "span_attributes": _with_docs(linked_attributes(call_id)),
            },
            {
                "id": child_id,
                "parent_span_id": root_id,
                "name": "tts",
                "input": "Hello",
                "output": {"page": DOCS_URL, "voice": "alloy"},
                "metadata": {},
                "span_attributes": dict(CHILD_ATTRIBUTES),
            },
        ]
        reader = SimpleNamespace(list_by_trace=lambda *_, **__: spans)
        monkeypatch.setattr(
            "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)
        )
        link = SimpleNamespace(
            id=uuid.uuid4(),
            resource_type="trace",
            resource_id=trace_id,
            organization=organization,
            workspace=workspace,
        )
        return shared_link._resolve_resource(link)

    return get


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_shared_trace_serves_a_withheld_trace_with_no_url_at_all(
    shared_trace, organization, workspace, level
):
    # The link's organization is known and the link names a call of it:
    # every URL is left out all the same, the trace row's included.
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")

    data = shared_trace(withheld.id)
    kept_data = shared_trace(kept.id)

    assert data is not None
    _assert_no_url(data)
    # Only the URLs are left out: the rest is served.
    assert data["summary"]["total_spans"] == 2
    trace = data["trace"]
    assert trace["metadata"]["note"] == "kept"
    assert trace["input"]["transcript"] == "hello"
    assert trace["output"].startswith("done, see")
    served = json.dumps(data, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served
    # A trace of a run that keeps its recordings is served as it is read.
    assert kept_data is not None
    assert kept_data["trace"]["metadata"] == _docs_row()["metadata"]
    assert kept_data["trace"]["input"] == _docs_row()["input"]
    assert kept_data["trace"]["output"] == _docs_row()["output"]
    kept_root = kept_data["observation_spans"][0]["observation_span"]
    assert kept_root["input"] == f"See {DOCS_URL} first"
    assert kept_root["metadata"] == {"help": DOCS_URL}
    assert kept_root["span_attributes"]["docs.page"] == DOCS_URL
    assert STEREO_URL in json.dumps(kept_data, default=str)


def _docs_row_linked_to(call):
    """A trace row of ``_docs_row`` whose own metadata links ``call``."""
    row = _docs_row()
    row["metadata"] = {**row["metadata"], "call_execution_id": str(call.id)}
    return row


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_shared_trace_withholds_a_trace_linked_in_its_trace_row_metadata_only(
    shared_trace, organization, workspace, level
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")
    withheld_row, kept_row = _docs_row_linked_to(withheld), _docs_row_linked_to(kept)

    # No span of either trace links a call: only its trace row does.
    data = shared_trace(None, row=withheld_row)
    kept_data = shared_trace(None, row=kept_row)

    assert data is not None
    # The spans and the header are served with no URL at all.
    _assert_no_url(data)
    assert data["summary"]["total_spans"] == 2
    trace = data["trace"]
    assert trace["metadata"]["note"] == "kept"
    assert trace["metadata"]["call_execution_id"] == str(withheld.id)
    assert trace["input"]["transcript"] == "hello"
    assert trace["output"].startswith("done, see")
    served = json.dumps(data, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served
    # A trace of a run that keeps its recordings is served as it is read.
    assert kept_data is not None
    assert kept_data["trace"]["metadata"] == kept_row["metadata"]
    assert kept_data["trace"]["input"] == kept_row["input"]
    assert kept_data["trace"]["output"] == kept_row["output"]
    kept_root = kept_data["observation_spans"][0]["observation_span"]
    assert kept_root["input"] == f"See {DOCS_URL} first"
    assert kept_root["metadata"] == {"help": DOCS_URL}
    assert kept_root["span_attributes"]["docs.page"] == DOCS_URL
    assert STEREO_URL in json.dumps(kept_data, default=str)


# --- Voice call detail -----------------------------------------------------------


@pytest.fixture
def voice_call_detail(auth_client, observe_project, monkeypatch):
    """GET the voice call detail of a call whose root span has ``attributes``,
    with a child span under it, and whose trace row holds ``row``. The
    provider log is read as naming a provider call id no call holds."""
    from tracer.models.trace import Trace

    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
            "stereo_recording_url": STEREO_URL,
            "ended_reason": "customer-ended-call",
        },
    )

    def get(attributes, row):
        trace_id = str(uuid.uuid4())
        Trace.objects.create(id=trace_id, project=observe_project, name="call", **row)
        root = span_row(observe_project, attributes, span_id="root", trace_id=trace_id)
        child = span_row(
            observe_project, dict(CHILD_ATTRIBUTES), trace_id=trace_id, parent="root"
        )
        child["observation_type"] = "tts"
        detail = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        response = auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["result"]

    return get


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_voice_call_detail_withholds_a_call_linked_in_its_trace_row_metadata_only(
    voice_call_detail, organization, workspace, level
):
    withheld = _call_with_own_urls(organization, workspace, level)
    kept = _call_with_own_urls(organization, workspace, "full")
    withheld_row, kept_row = _row_linked_to(withheld), _row_linked_to(kept)

    # No span of either call links a call: only its trace row does.
    result = voice_call_detail(_with_docs(linked_attributes(None)), withheld_row)
    kept_result = voice_call_detail(_with_docs(linked_attributes(None)), kept_row)

    served = json.dumps(result, default=str)
    for url in WITHHELD_URLS:
        assert url not in served
    # Every other URL is left out too: the call is served with no URL at all.
    _assert_no_url(result)
    assert result["recording_available"] is False
    assert result["ended_reason"] == "customer-ended-call"
    root, child = result["observation_span"]
    assert root["span_attributes"]["call.status"] == "ended"
    assert "customer-ended-call" in root["span_attributes"]["raw_log"]
    assert child["span_attributes"] == {"tts.voice": "alloy"}
    # A call of a run that keeps its recordings is served as it is read.
    assert kept_result["recording_available"] is True
    assert kept_result["recording_url"] == RECORDING_URL
    assert kept_result["recording"]["stereo_url"] == STEREO_URL
    kept_root, kept_child = kept_result["observation_span"]
    assert kept_root["span_attributes"]["docs.page"] == DOCS_URL
    assert kept_root["span_attributes"]["docs.note"] == f"See {DOCS_URL} now"
    assert kept_root["span_attributes"]["conversation.recording.stereo"] == STEREO_URL
    assert kept_child["span_attributes"] == CHILD_ATTRIBUTES
