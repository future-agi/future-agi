"""Large traces keep their permitted URLs while recording URLs stay gated.

A trace of 1,500 spans is decided by the evidence read of every physical row of
it, on every surface that serves a trace's rows: the span list and CSV, the
explorer, the value suggestions, the trace row list and
the comparison header, the trace lists (by run and by session) and the trace
CSV, the voice list and CSV, the span detail by reference, the playground span
context, the session list and the property catalog.

Each case seeds real spans (ClickHouse), in an organization that has a
simulation call whose run keeps no recordings, so the read runs and is
recorded; each asserts that the read counted all 1,500 rows. A trace with no
link keeps every URL, including where each span holds distinct ordinary
metadata, eval attributes and retrieval documents, and where that metadata
mentions the words ``simulation`` and ``simulator`` without a link. A trace
whose only link, to a run that keeps no recordings, sits on its last span is
served in strict mode: its row is there, what is not a URL is kept, and no URL
is left anywhere in it, nor under any recording-named key. A trace linked on
every span to a run that keeps its recordings keeps its URLs. Every case that
keeps URLs has a twin that differs only in the link and withholds them.

Each project, call and organization row is per test, so each large trace is
seeded once per test, with one bulk insert. A trace of another organization
that shares the trace id, and links a no-recording call, is read beside it
where the surface reads one organization's spans.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from conftest import (
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    STEREO_URL,
)
from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2.apply_schema_rewriter import split_statements
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_MARK_KEY,
)
from tracer.tests import test_current_property_catalog as catalog_tests
from tracer.tests import test_session_recording_evidence as session_tests
from tracer.tests import test_simulation_call_recordings as call_tests
from tracer.tests import test_simulation_call_recordings_lists as lists_tests
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

# Helpers and constants of the recording tests this file builds on, by name.
OTHER_KEY = call_tests.OTHER_KEY
linked_attributes = call_tests.linked_attributes
linked_call = call_tests.linked_call
span_row = call_tests.span_row
CONVERSATION_ONLY = lists_tests.CONVERSATION_ONLY
SESSION_URL = session_tests.RECORDING_URL
SESSION_START = session_tests.START
CATALOG_AT = catalog_tests._AT

# The spans of a large trace: more than the trace detail's own bound.
BIG = 1_500
SMALL = 3
LINK_KEY = "fi.simulator.call_execution_id"

# Distinct text of an ordinary span's metadata, by number: without and with the
# words the evidence read selects text by.
_DISTINCT = ('{"user": "user-', '", "turn": 1}')
_MENTIONS = ('{"source": "simulation", "simulator": {"name": "run-', '"}}')
# The text of the overflow column of a span with distinct content: eval
# attributes and a retrieval document that holds its own metadata.
_EXTRA = (
    '{"eval_attributes": {"score": ',
    '}, "retrieval.documents.0.document.metadata": {"page": 1}}',
)

_ORDINARY_SQL = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "parent_span_id, @@COLUMN@@name, attrs_string, attributes_extra, metadata, "
    "_version) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "%(trace)s, concat(%(span)s, toString(number)), %(parent)s, @@VALUE@@'span', "
    "mapFromArrays("
    "arrayConcat(CAST(%(keys)s, 'Array(String)'), "
    "if(%(distinct)s = 1, ['metadata'], CAST([], 'Array(String)'))), "
    "arrayConcat(CAST(%(values)s, 'Array(String)'), "
    "if(%(distinct)s = 1, [concat(%(head)s, toString(number), %(tail)s)], "
    "CAST([], 'Array(String)')))), "
    "if(%(distinct)s = 1, "
    "concat(%(extra_head)s, toString(number), %(extra_tail)s), '{}'), "
    "CAST(if(%(distinct)s = 1, "
    "concat(%(head)s, toString(number), %(tail)s), '{}'), 'JSON'), 1 "
    "FROM numbers(%(count)s)"
)


@dataclass(frozen=True)
class Shape:
    """One trace: its content, where it links a call, and how many spans.

    ``content`` is ``plain`` (spans that hold nothing of note), ``distinct``
    (each span holds distinct traceAI metadata, eval attributes and retrieval
    documents) or ``mentions`` (the same, and each metadata holds distinct text
    with the words ``simulation`` and ``simulator``). ``link`` is ``none``,
    ``last`` (only the last span links ``call``) or ``all`` (every span does).
    """

    content: str = "plain"
    link: str = "none"
    call: str | None = None
    spans: int = BIG


def _metadata_text(content: str, number: int) -> str:
    head, tail = _MENTIONS if content == "mentions" else _DISTINCT
    return f"{head}{number}{tail}"


def ordinary_attributes(content: str, number: int) -> dict[str, Any]:
    """The attributes of an ordinary span, distinct by ``number`` where its
    content is."""
    attributes: dict[str, Any] = {"tts.voice": "alloy"}
    if content != "plain":
        attributes["metadata"] = _metadata_text(content, number)
        attributes["retrieval.documents.0.document.content"] = f"passage {number}"
        attributes["retrieval.documents.0.document.metadata"] = {
            "page": number,
            "source": f"doc-{number}",
        }
    return attributes


class _Large(lists_tests._Seeded):
    """Voice calls seeded into one project, each a trace of ``Shape.spans``
    spans inserted at once. The children start an hour before the root, so
    the root is the newest span of its window."""

    def __init__(self, project, project_version=None):
        super().__init__(project, project_version)
        self.roots: dict[str, str] = {}
        self.root_attributes: dict[str, dict[str, Any]] = {}
        self.urls: dict[str, str] = {}

    def trace(self, name, shape, *, observation_type="conversation", recent=False):
        index = len(self.trace_ids)
        if recent:
            started = datetime.now(UTC) - timedelta(minutes=3 + index)
        else:
            started = self.start + timedelta(minutes=index)
        trace_id = str(uuid.uuid4())
        self.trace_ids[name] = trace_id
        self.urls[name] = f"https://recordings.example.test/{name}-{trace_id[:8]}.wav"
        linked_root = shape.link == "all"
        root_attributes = {
            **linked_attributes(shape.call if linked_root else None),
            OTHER_KEY: self.urls[name],
            **ordinary_attributes(shape.content, 1),
        }
        self.root_attributes[name] = root_attributes
        spans: list[dict[str, Any]] = []
        root_id: str | None = None
        for number in range(1, shape.spans + 1):
            attributes: dict[str, Any]
            parent: str | None
            if number == 1:
                attributes, parent = root_attributes, None
                kind, at = observation_type, started
            else:
                attributes = ordinary_attributes(shape.content, number)
                if shape.link == "all" or (
                    shape.link == "last" and number == shape.spans
                ):
                    attributes[SIMULATION_MARK_KEY] = str(shape.call)
                parent, kind, at = root_id, "llm", started - timedelta(hours=1)
            metadata = (
                None
                if shape.content == "plain"
                else json.loads(_metadata_text(shape.content, number))
            )
            span = self._span(trace_id, parent, kind, attributes, at, metadata)
            if shape.content != "plain":
                span["eval_attributes"] = {"score": number, "note": f"fine {number}"}
            if number == 1:
                root_id = span["id"]
                self.roots[name] = span["id"]
            spans.append(span)
        seed_ch_spans(spans)
        cache.clear()
        return trace_id

    def shadow(self, name, call_id):
        """A trace of another organization's project that shares the trace id
        of ``name`` and links ``call_id``."""
        foreign = str(uuid.uuid4())
        spans = []
        for _ in range(SMALL):
            span = self._span(
                self.trace_ids[name],
                None,
                "llm",
                {SIMULATION_MARK_KEY: str(call_id), "tts.voice": "alloy"},
                self.start,
            )
            span.update(
                project_id=foreign,
                org_id=str(uuid.uuid4()),
                project_version_id=None,
            )
            spans.append(span)
        seed_ch_spans(spans)
        cache.clear()


def _ordinary_spans(
    client,
    *,
    project,
    trace,
    at,
    count,
    content,
    session=None,
    span="ord-",
    parent="",
    link=None,
):
    """Insert ``count`` ordinary spans of a trace into the table of ``client``
    at once, distinct by number where ``content`` is, each naming ``link``
    where it is given."""
    if count <= 0:
        return
    head, tail = _MENTIONS if content == "mentions" else _DISTINCT
    sql = _ORDINARY_SQL.replace(
        "@@COLUMN@@", "trace_session_id, " if session else ""
    ).replace("@@VALUE@@", "toUUID(%(session)s), " if session else "")
    client.execute(
        sql,
        {
            "project": project,
            "start": at.strftime("%Y-%m-%d %H:%M:%S"),
            "trace": trace,
            "span": span,
            "parent": parent,
            "session": session or "",
            "keys": ["tts.voice", *([LINK_KEY] if link else [])],
            "values": ["alloy", *([link] if link else [])],
            "distinct": int(content != "plain"),
            "head": head,
            "tail": tail,
            "extra_head": _EXTRA[0],
            "extra_tail": _EXTRA[1],
            "count": count,
        },
    )


# --- What a surface answered ------------------------------------------------------


@dataclass
class _Read:
    """What a surface served for the traces asked: ``unavailable`` where it
    answered that the data is unavailable, else each trace's row (``None``
    where the surface served none), or the values served for it."""

    unavailable: bool
    rows: dict[str, Any] = field(default_factory=dict)
    body: str = ""


class _Evidence:
    """The trace store as the evidence read's executor: each statement is sent
    to ``inner`` and recorded with the rows it answered."""

    def __init__(self, inner):
        self.inner = inner
        self.sent: list[dict[str, Any]] = []

    def __call__(self, sql, params, settings, timeout_ms):
        rows = self.inner(sql, params, settings, timeout_ms)
        self.sent.append({"sql": sql, "rows": rows})
        return rows

    def counted(self) -> int:
        """The most rows the size probes counted of one trace, or one cell of
        a session."""
        return max(
            (
                int(row.get(key) or 0)
                for entry in self.sent
                for row in entry["rows"]
                for key in ("ev_rows", "ev_cell_rows")
            ),
            default=0,
        )


def _dump(value: Any) -> str:
    return json.dumps(value, default=str)


def _recording_keyed_urls(value: Any, key: str = "") -> list[str]:
    """Every URL held under a key whose name says recording."""
    found: list[str] = []
    if isinstance(value, dict):
        for name, child in value.items():
            found.extend(_recording_keyed_urls(child, str(name)))
    elif isinstance(value, (list, tuple)):
        for child in value:
            found.extend(_recording_keyed_urls(child, key))
    elif isinstance(value, str) and "recording" in key.lower() and "://" in value:
        found.append(value)
    return found


def _table_read(surface, world, response, names, key):
    """The rows of a JSON list response, by the trace of each name."""
    if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return _Read(True, {}, response.content.decode())
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    by_trace = {str(row["trace_id"]): row for row in body.get("result", body)[key]}
    seeded = surface.seeded(world)
    return _Read(False, {name: by_trace.get(seeded.trace_ids[name]) for name in names})


def _csv_read(surface, world, response, names, id_column):
    if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return _Read(True, {}, response.content.decode())
    rows = lists_tests._csv_rows(response, id_column)
    seeded = surface.seeded(world)
    return _Read(False, {name: rows.get(seeded.trace_ids[name]) for name in names})


class _Surface:
    """One surface that serves a trace's rows. ``kind`` says which store it
    reads: ``observe`` (an observe project), ``run`` (a project and its run),
    ``session`` or ``catalog``."""

    name = ""
    kind = "observe"
    root_type = "conversation"
    recent = False
    shadows = True

    def seeded(self, world):
        return world.large(self.kind)

    def inner(self, world):
        return simulation_recordings.evidence_execute

    def add(self, world, name, shape):
        self.seeded(world).trace(
            name, shape, observation_type=self.root_type, recent=self.recent
        )

    def marker(self, world, name):
        """A URL the surface serves for a trace that keeps its URLs."""
        return STEREO_URL

    def survivor_text(self, world, name):
        """Text of a withheld row that is not a URL, so the row is served."""
        return "ended"

    def read(self, world, names) -> _Read:
        raise NotImplementedError


class _SpanList(_Surface):
    name = "span-list"

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.post(
            "/tracer/observation-span/list_spans_observe/",
            {
                "project_id": str(seeded.project.id),
                "page_size": 25,
                "cursor_mode": True,
                "filters": [*seeded.time_filter(), CONVERSATION_ONLY],
            },
            format="json",
        )
        return _table_read(self, world, response, names, "table")


class _SpanCsv(_Surface):
    name = "span-csv"

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.get(
            "/tracer/observation-span/get_spans_export_data/",
            {
                "project_id": str(seeded.project.id),
                "filters": json.dumps([*seeded.time_filter(), CONVERSATION_ONLY]),
            },
        )
        return _csv_read(self, world, response, names, "trace_id")


class _Explorer(_Surface):
    name = "explorer"
    recent = True

    def read(self, world, names):
        from ai_tools.tools.web.trace_explorer import _fetch_full_span
        from tfc.middleware.workspace_context import workspace_context

        seeded = self.seeded(world)
        with workspace_context(world.workspace, organization=world.organization):
            rows = {name: _fetch_full_span(seeded.roots[name]) for name in names}
        return _Read(any(row is None for row in rows.values()), rows)


class _ValueDashboard(_Surface):
    name = "values-dashboard"
    recent = True

    def survivor_text(self, world, name):
        # A value has no row: a withheld URL is simply not among the values.
        return None

    def marker(self, world, name):
        return self.seeded(world).urls[name]

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.get(
            "/tracer/dashboard/filter_values/",
            {
                "project_ids": str(seeded.project.id),
                "metric_type": "custom_attribute",
                "metric_name": OTHER_KEY,
                "source": "traces",
            },
        )
        if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return _Read(True, {}, response.content.decode())
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        values = [row["value"] for row in body.get("result", body)["values"]]
        return _Read(
            False,
            {name: [v for v in values if v == seeded.urls[name]] for name in names},
        )


class _ValueReader(_ValueDashboard):
    name = "values-reader"

    def read(self, world, names):
        seeded = self.seeded(world)
        read = lists_tests._read_values(world.organization, seeded)
        metadata = read.metadata
        values = [row.value for row in read.rows]
        # As every production caller: an incomplete read under ``sample_limit``
        # is a sample, even an empty one (the only trace's URL withheld, so no
        # value is left). Any other code is unavailable: ``query_failed`` is
        # forced wherever no recording verdict was reached.
        return _Read(
            not metadata.query_complete and metadata.query_error_code != "sample_limit",
            {name: [v for v in values if v == seeded.urls[name]] for name in names},
            f"{metadata.query_status}/{metadata.query_error_code}",
        )


class _TraceRows(_Surface):
    """The trace row list: the rows are the Postgres trace rows, each decided
    by the spans of its trace in the trace store."""

    name = "trace-row-list"

    def survivor_text(self, world, name):
        return "kept"

    def version(self, world, name):
        return None

    def add(self, world, name, shape):
        from tracer.models.trace import Trace

        super().add(world, name, shape)
        seeded = self.seeded(world)
        Trace.objects.create(
            id=seeded.trace_ids[name],
            project=seeded.project,
            project_version=self.version(world, name),
            name=name,
            **call_tests._trace_row(),
        )

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.get(
            "/tracer/trace/", {"project_id": str(seeded.project.id), "limit": 50}
        )
        if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return _Read(True, {}, response.content.decode())
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        rows = {row["name"]: row for row in body.get("result", body)["results"]}
        return _Read(False, {name: rows.get(name) for name in names})


class _Comparison(_TraceRows):
    """The comparison header: the first trace sits in one run of the project,
    the others in a second run."""

    name = "comparison-header"
    kind = "run"

    def version(self, world, name):
        return world.versions()[0 if name == "big" else 1]

    def read(self, world, names):
        if len(names) == 1:
            self.add(world, "mate", Shape(spans=SMALL))
        first, second = world.versions()
        response = world.client.post(
            "/tracer/trace/compare_traces/",
            {"project_version_ids": [str(first.id), str(second.id)]},
            format="json",
        )
        if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            return _Read(True, {}, response.content.decode())
        assert response.status_code == status.HTTP_200_OK, response.content
        comparison = response.json()["result"]["trace_comparison"]
        return _Read(
            False,
            {name: comparison[str(self.version(world, name).id)] for name in names},
        )


class _RunTraceList(_Surface):
    """``list_traces``: the traces of one run of a project."""

    name = "list-traces"
    kind = "run"
    root_type = "chain"

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.post(
            "/tracer/trace/list_traces/",
            {
                "project_version_id": str(seeded.project_version.id),
                "page_size": 25,
                "filters": seeded.time_filter(),
            },
            format="json",
        )
        return _table_read(self, world, response, names, "table")


class _SessionTraces(_Surface):
    """The traces of a session (the trace list of a project)."""

    name = "traces-of-session"

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.post(
            "/tracer/trace/list_traces_of_session/",
            {
                "project_id": str(seeded.project.id),
                "page_size": 25,
                "cursor_mode": True,
                "filters": seeded.time_filter(),
                "simulation_filter": SIMULATION_FILTER_INCLUDE,
            },
            format="json",
        )
        return _table_read(self, world, response, names, "table")


class _TraceCsv(_Surface):
    name = "trace-csv"
    root_type = "chain"

    def read(self, world, names):
        # The trace export leaves simulated traces out by default.
        world.monkeypatch.setattr(
            "tracer.views.trace.resolve_simulation_filter",
            lambda *_args, **_kwargs: SIMULATION_FILTER_INCLUDE,
        )
        seeded = self.seeded(world)
        response = world.client.get(
            "/tracer/trace/get_trace_export_data/",
            {
                "project_id": str(seeded.project.id),
                "filters": json.dumps(seeded.time_filter()),
            },
        )
        return _csv_read(self, world, response, names, "trace_id")


class _VoiceList(_Surface):
    name = "voice-list"

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.post(
            "/tracer/trace/list_voice_calls/",
            {
                "project_id": str(seeded.project.id),
                "page_size": 25,
                "cursor_mode": True,
                "filters": seeded.time_filter(),
            },
            format="json",
        )
        return _table_read(self, world, response, names, "results")


class _VoiceCsv(_Surface):
    name = "voice-csv"

    def read(self, world, names):
        seeded = self.seeded(world)
        response = world.client.get(
            "/tracer/trace/get_trace_export_data/",
            {
                "project_id": str(seeded.project.id),
                "filters": json.dumps(seeded.time_filter()),
                "attribute_keys": json.dumps(
                    ["conversation.recording.stereo", OTHER_KEY, "call.status"]
                ),
            },
        )
        return _csv_read(self, world, response, names, "ID")


class _SpanDetail(_Surface):
    """The span detail by its physical reference. The reference read is
    answered with the row of the trace's root span; the trace is decided by
    the evidence read of its real spans."""

    name = "span-detail"

    def read(self, world, names):
        from tracer.views import observation_span as views

        seeded = self.seeded(world)
        world.monkeypatch.setattr(views, "V2AnalyticsQueryService", lambda: object())
        rows = {}
        for name in names:
            stored = {
                key: value
                for key, value in seeded.root_attributes[name].items()
                if isinstance(value, str)
            }
            row = span_row(
                seeded.project,
                stored,
                span_id=seeded.roots[name],
                trace_id=seeded.trace_ids[name],
            )
            world.monkeypatch.setattr(
                views, "read_physical_span_detail", lambda row=row, **_: row
            )
            response = world.client.get(
                f"/tracer/observation-span/{row['id']}/",
                {
                    "project_id": str(seeded.project.id),
                    "trace_id": row["trace_id"],
                    "start_hour": row["start_hour"].isoformat(),
                    "observation_type": row["observation_type"],
                    "service_name": row["service_name"],
                    "expected_start_time": row["start_time"].isoformat(),
                    "expected_version": row["_version"],
                },
            )
            if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
                return _Read(True, {}, response.content.decode())
            assert response.status_code == status.HTTP_200_OK, response.data
            rows[name] = response.data["result"]["observation_span"]
        return _Read(False, rows)


class _Playground(_Surface):
    """The playground's span context: a span of the trace, decided by the
    evidence read of its trace."""

    name = "playground-span-context"

    def read(self, world, names):
        from model_hub.utils.eval_playground_span_context import (
            TraceSpansUnavailable,
            span_for_run,
            trace_spans_for_run,
        )

        seeded = self.seeded(world)
        rows = {}
        for name in names:
            span = {
                "id": seeded.roots[name],
                "name": "conversation",
                "span_attributes": dict(seeded.root_attributes[name]),
                "metadata": {},
                "recording_url": RECORDING_URL,
                "stereo_recording_url": STEREO_URL,
            }
            memo: dict = {}
            try:
                evidence = trace_spans_for_run(
                    seeded.trace_ids[name],
                    str(seeded.project.id),
                    world.organization,
                    span=span,
                    memo=memo,
                )
            except TraceSpansUnavailable:
                return _Read(True, {}, "")
            rows[name] = span_for_run(
                span, world.organization, memo, trace_spans=evidence
            )
        return _Read(False, rows)


class _SessionList(_Surface):
    """The session list: one session of one trace for each name, its page
    selection and hydration answered by stand-ins, its evidence read run on
    the real spans table."""

    name = "session-list"
    kind = "session"
    shadows = False

    def inner(self, world):
        return world.session_store().execute

    def marker(self, world, name):
        return SESSION_URL

    def survivor_text(self, world, name):
        return world.sessions[name]

    def add(self, world, name, shape):
        client = world.session_store().client
        project = world.session_project
        session = str(uuid.uuid4())
        world.sessions[name] = session
        trace = uuid.uuid4().hex
        link = str(shape.call) if shape.call else None
        every = link if shape.link == "all" else None
        last = 1 if shape.link == "last" else 0
        common = {"project": project, "trace": trace, "at": SESSION_START}
        _ordinary_spans(
            client,
            **common,
            count=1,
            content=shape.content,
            session=session,
            span="root-",
            link=every,
        )
        _ordinary_spans(
            client,
            **common,
            count=shape.spans - 1 - last,
            content=shape.content,
            session=session,
            span="child-",
            parent="root-0",
            link=every,
        )
        if last:
            _ordinary_spans(
                client,
                **common,
                count=1,
                content=shape.content,
                session=session,
                span="linked-",
                parent="root-0",
                link=link,
            )

    def read(self, world, names):
        outcome = session_tests._serve(
            [world.sessions[name] for name in names],
            project=world.session_project,
            request=session_tests._request(world.organization),
            execute=world.evidence,
            monkeypatch=world.monkeypatch,
        )
        served = session_tests._served(outcome)
        return _Read(
            False, {name: json.loads(served[world.sessions[name]]) for name in names}
        )


class _Catalog(_Surface):
    """The property catalog's values: each trace's URL is a value whose only
    source is that trace."""

    name = "catalog"
    kind = "catalog"
    shadows = False

    def inner(self, world):
        return world.catalog_store().execute

    def marker(self, world, name):
        return world.catalog_urls[name]

    def survivor_text(self, world, name):
        return None

    def add(self, world, name, shape):
        store = world.catalog_store()
        (project,) = world.catalog_scope["project_ids"]
        trace = uuid.uuid4().hex
        url = f"https://files.example.test/{name}-{trace[:8]}.wav"
        world.catalog_urls[name] = url
        world.catalog_seen[url] = (CATALOG_AT, CATALOG_AT)
        link = str(shape.call) if shape.call else None
        every = link if shape.link == "all" else None
        last = 1 if shape.link == "last" else 0
        store.span(project, trace, at=CATALOG_AT, value=url, link=every)
        _ordinary_spans(
            store.spans,
            project=project,
            trace=trace,
            at=CATALOG_AT,
            count=shape.spans - 1 - last,
            content=shape.content,
            link=every,
        )
        if last:
            store.span(project, trace, at=CATALOG_AT, link=link)

    def read(self, world, names):
        store = world.catalog_store()
        store.index(world.catalog_scope, world.catalog_seen)
        pages = catalog_tests._read_all(
            store.reader(world.organization, trace_execute=world.evidence),
            world.catalog_scope,
            page_size=10,
        )
        served = catalog_tests._served(pages)
        return _Read(
            not all(page.complete for page in pages),
            {
                name: [v for v in served if v == world.catalog_urls[name]]
                for name in names
            },
        )


# The smart filter is not listed: it refuses a sampled value read as too broad,
# and a typed value read beside the overflow lane, or of a project holding a
# trace this large, is always a sample, so it can serve no value to compare.
SURFACES: dict[str, _Surface] = {
    surface.name: surface
    for surface in (
        _SpanList(),
        _SpanCsv(),
        _Explorer(),
        _ValueDashboard(),
        _ValueReader(),
        _TraceRows(),
        _Comparison(),
        _RunTraceList(),
        _SessionTraces(),
        _TraceCsv(),
        _VoiceList(),
        _VoiceCsv(),
        _SpanDetail(),
        _Playground(),
        _SessionList(),
        _Catalog(),
    )
}
SURFACE_IDS = list(SURFACES)


# --- The stores the session list and the catalog read -----------------------------


@pytest.fixture(scope="module")
def session_store():
    with (
        _ch_test_owned_database("test_large_sessions_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        for filename in (
            "002_spans_v2.sql",
            "013_attributes_extra_as_string.sql",
            "019_id_remap.sql",
        ):
            schema = catalog_tests._SPAN_SCHEMA / filename
            for sql in split_statements(schema.read_text()):
                client.execute(sql)
        client.execute("ALTER TABLE spans REMOVE TTL")
        client.execute("SYSTEM STOP MERGES spans")
        yield session_tests._SessionStore(client)


@pytest.fixture(scope="module")
def catalog_store():
    with (
        _ch_test_owned_database("test_large_catalog_") as database,
        _ch_test_native_client(database=database) as spans,
    ):
        for name in ("002_spans_v2.sql", "013_attributes_extra_as_string.sql"):
            schema = catalog_tests._SPAN_SCHEMA / name
            for sql in split_statements(schema.read_text()):
                spans.execute(sql)
        spans.execute("ALTER TABLE spans REMOVE TTL")
        spans.execute("SYSTEM STOP MERGES spans")
        catalog = _open_ch_test_http_client(database=database)
        try:
            for statement in catalog_tests._OBSERVED_SCHEMA.read_text().split(";"):
                if "CREATE TABLE" in statement:
                    catalog.command(statement)
            yield catalog_tests._SourceStore(database, catalog, spans)
        finally:
            catalog.close()


class _World:
    """One test's organization, the traces it seeds, and the evidence read
    recorded."""

    def __init__(self, request, client, organization, workspace, monkeypatch):
        self.request = request
        self.client = client
        self.organization = organization
        self.workspace = workspace
        self.monkeypatch = monkeypatch
        self.evidence = _Evidence(simulation_recordings.evidence_execute)
        self._seeded: dict[str, _Large] = {}
        self._versions: list[Any] = []
        self.sessions: dict[str, str] = {}
        self.session_project = str(uuid.uuid4())
        self.catalog_scope = catalog_tests._source_scope()
        self.catalog_urls: dict[str, str] = {}
        self.catalog_seen: dict[str, tuple[datetime, datetime]] = {}

    def large(self, kind):
        if kind not in self._seeded:
            if kind == "observe":
                project = self.request.getfixturevalue("observe_project")
                self._seeded[kind] = _Large(project)
            else:
                project = self.request.getfixturevalue("project")
                version = self.request.getfixturevalue("project_version")
                self._seeded[kind] = _Large(project, version)
        return self._seeded[kind]

    def versions(self):
        """The run of the project, and a second run of it."""
        if not self._versions:
            from tracer.models.project_version import ProjectVersion

            seeded = self.large("run")
            second = ProjectVersion.objects.create(
                project=seeded.project, name="Second Run", version="v2", metadata={}
            )
            self._versions = [seeded.project_version, second]
        return self._versions

    def session_store(self):
        return self.request.getfixturevalue("session_store")

    def catalog_store(self):
        return self.request.getfixturevalue("catalog_store")

    def call(self, level):
        """A call of the organization whose run keeps recordings at ``level``."""
        return linked_call(self.organization, self.workspace, level)

    def run(self, surface, shapes, *, shadow=None):
        """Seed each of ``shapes`` (name, shape), read them on ``surface`` with
        the evidence read recorded, and check that the read ran and counted
        every span of the large trace. ``shadow`` is a call a trace of
        another organization, sharing the large trace's id, links."""
        self.evidence = _Evidence(surface.inner(self))
        self.monkeypatch.setattr(
            simulation_recordings, "evidence_execute", self.evidence
        )
        for name, shape in shapes:
            surface.add(self, name, shape)
        if shadow is not None and surface.shadows:
            surface.seeded(self).shadow("big", shadow.id)
        read = surface.read(self, [name for name, _ in shapes])
        assert self.evidence.sent, "the evidence read did not run"
        assert self.evidence.counted() == BIG
        return read


@pytest.fixture
def world(request, auth_client, organization, workspace, monkeypatch):
    yield _World(request, auth_client, organization, workspace, monkeypatch)
    cache.clear()


# --- Checks ------------------------------------------------------------------------


def assert_kept(world, surface, read, name):
    """The trace's URLs are served as stored."""
    assert not read.unavailable, read.body
    row = read.rows.get(name)
    assert row, f"{surface.name} served nothing for {name}"
    assert surface.marker(world, name) in _dump(row)


def assert_strict(world, surface, read, name):
    """The trace is served in strict mode: its row is there, what is not a URL
    is kept, and no URL is left in it, under any key."""
    assert not read.unavailable, read.body
    row = read.rows.get(name)
    survivor = surface.survivor_text(world, name)
    if survivor is not None:
        assert row, f"{surface.name} served nothing for {name}"
        assert survivor in _dump(row)
    assert "://" not in _dump(row)
    assert _recording_keyed_urls(row) == []


# --- 5.1: a large ordinary trace keeps its URLs ------------------------------------


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_ordinary_trace_keeps_urls_in_an_organization_with_calls(world, surface):
    adapter = SURFACES[surface]
    elsewhere = world.call("traces")

    read = world.run(adapter, [("big", Shape())], shadow=elsewhere)

    assert_kept(world, adapter, read, "big")


# --- 5.2: a link on the last span withholds it -------------------------------------


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_with_a_link_on_its_last_span_is_withheld(world, surface):
    adapter = SURFACES[surface]
    call = world.call("traces")

    big = Shape(link="last", call=str(call.id))

    read = world.run(adapter, [("big", big), ("small", Shape(spans=SMALL))])

    assert_strict(world, adapter, read, "big")
    # The other trace of the page is served as stored.
    assert_kept(world, adapter, read, "small")


# --- 5.1b: distinct ordinary metadata ----------------------------------------------


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_with_distinct_ordinary_metadata_keeps_urls(world, surface):
    adapter = SURFACES[surface]
    elsewhere = world.call("traces")

    read = world.run(adapter, [("big", Shape("distinct"))], shadow=elsewhere)

    assert_kept(world, adapter, read, "big")


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_with_distinct_ordinary_metadata_and_a_link_is_withheld(
    world, surface
):
    adapter = SURFACES[surface]
    call = world.call("traces")

    read = world.run(
        adapter, [("big", Shape("distinct", link="last", call=str(call.id)))]
    )

    assert_strict(world, adapter, read, "big")


# --- 5.1c: metadata that mentions the words, with no link --------------------------


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_whose_metadata_mentions_simulation_keeps_urls(world, surface):
    adapter = SURFACES[surface]
    elsewhere = world.call("traces")

    read = world.run(adapter, [("big", Shape("mentions"))], shadow=elsewhere)

    assert_kept(world, adapter, read, "big")


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_whose_metadata_mentions_simulation_and_a_link_is_withheld(
    world, surface
):
    adapter = SURFACES[surface]
    call = world.call("traces")

    read = world.run(
        adapter, [("big", Shape("mentions", link="last", call=str(call.id)))]
    )

    assert_strict(world, adapter, read, "big")


# --- 5.3: a recording-level link on every span -------------------------------------


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_of_a_recording_run_keeps_urls(world, surface):
    adapter = SURFACES[surface]
    elsewhere = world.call("traces")
    kept = world.call("full")

    read = world.run(
        adapter, [("big", Shape(link="all", call=str(kept.id)))], shadow=elsewhere
    )

    assert_kept(world, adapter, read, "big")


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_of_a_no_recording_run_withholds_urls(world, surface):
    adapter = SURFACES[surface]
    withheld = world.call("traces")
    world.call("full")

    read = world.run(adapter, [("big", Shape(link="all", call=str(withheld.id)))])

    assert_strict(world, adapter, read, "big")


# --- 5.3b: as 5.3, with metadata that mentions the words ---------------------------


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_of_a_recording_run_with_metadata_mentioning_simulation_keeps_urls(
    world, surface
):
    adapter = SURFACES[surface]
    elsewhere = world.call("traces")
    kept = world.call("full")

    read = world.run(
        adapter,
        [("big", Shape("mentions", link="all", call=str(kept.id)))],
        shadow=elsewhere,
    )

    assert_kept(world, adapter, read, "big")


@pytest.mark.parametrize("surface", SURFACE_IDS)
def test_large_trace_of_a_no_recording_run_with_mentioning_metadata_is_withheld(
    world, surface
):
    adapter = SURFACES[surface]
    withheld = world.call("traces")
    world.call("full")

    read = world.run(
        adapter, [("big", Shape("mentions", link="all", call=str(withheld.id)))]
    )

    assert_strict(world, adapter, read, "big")


_BULK_TRACES_SQL = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
    "name, attrs_string, attributes_extra, metadata, _version) "
    "SELECT toUUID(%(project)s), 'span', toDateTime64(%(start)s, 6, 'UTC'), "
    "arrayElement(splitByChar(',', %(trace_ids)s), "
    "intDiv(number, %(per_trace)s) + 1), "
    "concat('ord-', toString(number)), 'span', "
    "mapFromArrays(['tts.voice', %(link_key)s], ['alloy', %(call_id)s]), "
    "'{}', CAST('{}', 'JSON'), 1 "
    "FROM numbers(%(total)s)"
)


def test_200_large_traces_with_no_url_cause_no_decode(world):
    from tracer.models.trace import Trace
    from tracer.tests._ch_seed import _get_ch_client

    page_size = 200
    call = world.call("traces")
    seeded = world.large("observe")
    trace_ids = [str(uuid.uuid4()) for _ in range(page_size)]
    plain_metadata = {"note": "kept"}
    plain_input = {"transcript": "hello"}
    plain_output = json.dumps({"summary": "done"})
    Trace.objects.bulk_create(
        [
            Trace(
                id=trace_id,
                project=seeded.project,
                name=f"plain-{index}",
                metadata=plain_metadata,
                input=plain_input,
                output=plain_output,
            )
            for index, trace_id in enumerate(trace_ids)
        ]
    )
    client = _get_ch_client()
    try:
        client.command(
            _BULK_TRACES_SQL,
            parameters={
                "project": str(seeded.project.id),
                "start": seeded.start.strftime("%Y-%m-%d %H:%M:%S"),
                "trace_ids": ",".join(trace_ids),
                "per_trace": BIG,
                "link_key": LINK_KEY,
                "call_id": str(call.id),
                "total": page_size * BIG,
            },
        )
    finally:
        client.close()

    evidence = _Evidence(simulation_recordings.evidence_execute)
    world.monkeypatch.setattr(simulation_recordings, "evidence_execute", evidence)
    cache.clear()

    response = world.client.get(
        "/tracer/trace/",
        {"project_id": str(seeded.project.id), "limit": page_size, "page": 1},
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    results = body.get("result", body)["results"]
    assert len(results) == page_size
    assert evidence.sent == []
    assert all(row["metadata"] == plain_metadata for row in results)

    Trace.objects.filter(id=trace_ids[0]).update(**call_tests._trace_row())
    cache.clear()

    control = world.client.get(
        "/tracer/trace/",
        {"project_id": str(seeded.project.id), "limit": page_size, "page": 1},
    )

    assert control.status_code == status.HTTP_200_OK, control.content
    control_body = control.json()
    control_results = control_body.get("result", control_body)["results"]
    assert len(control_results) == page_size
    probed = {
        row["ev_trace_id"]
        for entry in evidence.sent
        for row in entry["rows"]
        if "ev_rows" in row
    }
    assert probed == {trace_ids[0]}
    assert evidence.counted() == BIG
    by_id = {str(row["id"]): row for row in control_results}
    assert "://" not in _dump(by_id[trace_ids[0]])
    assert by_id[trace_ids[0]]["metadata"]["note"] == "kept"
