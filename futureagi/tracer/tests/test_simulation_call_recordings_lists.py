"""Recording URLs of simulation calls on the tracer list read paths.

The voice-call list and its CSV export, the span list and its CSV export, the
trace lists (by session and by run) and the trace CSV export, and the public
shared trace link serve, for a call linked to a simulation call whose run
keeps no recordings, none of its recording URLs: the recording fields, the
custom attribute columns and the raw provider payload hold none, the same URL
under any other key included. The voice-call list finds the call by the
provider's call id too, and by a link held in the span metadata, as the
voice-call detail does. Rows kept at a level that keeps recordings, rows of a
run no environment owns, and rows whose link is not a call id are unchanged;
a row whose call id names no call of the caller's organization is served
without recordings, and with no URL at all. A page asks for the levels once,
and the voice list for its provider call ids once, not once per row; a shared
trace asks once however many of its spans are linked. The span list serves a
child span that links no call itself as its trace is served: it reads every
span of the page's traces once for the page, under its read deadline and read
settings, so a link held by a span off the page, the trace's root or another
child, is found, and those spans' links are asked with the page's rows, still
once for the page. Where that read fails, the span list is unavailable. It
reads them only where the organization has a call or a row of the page names
one (a provider call id alone names none in an organization with none), so a
page whose traces hold more spans than one result of the list may hold is
served without that read in an organization with none, and under the read's
own result row limit elsewhere; the span export's pages share the request's
lookups. The trace lists and the voice-call list, and their CSV exports,
decide each row's trace by every span of it too: a row whose trace links a
withheld call only on a span other than its root is served in strict mode,
with no URL at all. No list row carries an attachment reference, on any trace.

These tests seed the real ClickHouse ``spans`` table of the test database.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_LEVELS,
    STEREO_URL,
)
from simulate.models import HostedHarnessJob, RunTest
from simulate.models.test_execution import CallExecution
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_MARK_KEY,
)
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_simulation_call_recordings import (
    ALL_URLS,
    OTHER_KEY,
    RECORDING_URL,
    ROOT_ONLY_URL,
    assert_no_attachment_reference,
    linked_attributes,
    linked_call,
    with_attachment_references,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

KEPT_LEVELS = (None, *RECORDING_LEVELS)
# A child span that repeats the call's recording under a key that names none.
CHILD_ATTRIBUTES = {"tts.audio": RECORDING_URL, "tts.voice": "alloy"}


class _Seeded:
    """Voice calls seeded into one project, by trace id."""

    def __init__(self, project, project_version=None):
        self.project = project
        self.project_version = project_version
        self.start = (datetime.now(UTC) - timedelta(days=1)).replace(
            minute=0, second=0, microsecond=0
        )
        self.window = (self.start - timedelta(days=2), self.start + timedelta(days=1))
        self.trace_ids: dict[str, str] = {}

    def _span(
        self, trace_id, parent, observation_type, attributes, started, metadata=None
    ):
        return {
            "id": uuid.uuid4().hex[:16],
            "trace_id": trace_id,
            "project_id": str(self.project.id),
            "project_version_id": (
                str(self.project_version.id) if self.project_version else None
            ),
            "org_id": str(self.project.organization_id),
            "parent_span_id": parent,
            "name": "vapi Call Log",
            "observation_type": observation_type,
            "status": "OK",
            "start_time": started,
            "end_time": started + timedelta(seconds=30),
            "latency_ms": 30_000,
            "provider": "vapi",
            "cost": 0.01,
            "span_attributes": attributes,
            "metadata": metadata or {},
            "created_at": started,
            "updated_at": started,
        }

    def add(
        self,
        name,
        attributes,
        observation_type="conversation",
        children=(),
        metadata=None,
        child_types=(),
        children_started=None,
        resource_attributes=None,
        child_resource_attributes=None,
    ):
        """Seed a trace with the given attributes, metadata and resources on its root.

        Add one child span for each of ``children``, with ``child_resource_attributes``
        and the type at its place in ``child_types`` (``tts`` where none is given),
        started with the root unless ``children_started`` is given."""
        index = len(self.trace_ids)
        started = self.start + timedelta(minutes=index)
        trace_id = str(uuid.uuid4())
        self.trace_ids[name] = trace_id
        root = self._span(
            trace_id, None, observation_type, attributes, started, metadata
        )
        root["resource_attributes"] = resource_attributes or {}
        spans = [root]
        types = list(child_types) + ["tts"] * len(children)
        child_started = started if children_started is None else children_started
        for child, child_type in zip(children, types, strict=False):
            span = self._span(trace_id, root["id"], child_type, child, child_started)
            span["resource_attributes"] = child_resource_attributes or {}
            spans.append(span)
        seed_ch_spans(spans)
        cache.clear()
        return trace_id

    def time_filter(self):
        return [
            {
                "column_id": "created_at",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [bound.isoformat() for bound in self.window],
                },
            }
        ]

    def by_name(self, rows):
        names = {trace_id: name for name, trace_id in self.trace_ids.items()}
        return {
            names[str(row["trace_id"])]: row
            for row in rows
            if str(row["trace_id"]) in names
        }


@pytest.fixture
def seeded(observe_project):
    yield _Seeded(observe_project)
    cache.clear()


def _results(response, key):
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    return body.get("result", body)[key]


def voice_list(client, seeded):
    response = client.post(
        "/tracer/trace/list_voice_calls/",
        {
            "project_id": str(seeded.project.id),
            "page_size": 25,
            "cursor_mode": True,
            "filters": seeded.time_filter(),
        },
        format="json",
    )
    return seeded.by_name(_results(response, "results"))


def span_rows(client, seeded, filters=()):
    """Every row of the span list, a trace's child spans included, of the
    rows ``filters`` keep."""
    response = client.post(
        "/tracer/observation-span/list_spans_observe/",
        {
            "project_id": str(seeded.project.id),
            "page_size": 25,
            "cursor_mode": True,
            "filters": [*seeded.time_filter(), *filters],
        },
        format="json",
    )
    return _results(response, "table")


# Keeps the TTS spans of the page only, so a trace's root and its other
# spans are off the page. The span type filter as the filter matrix sends it
# (``tracer/tests/integration/_filter_matrix.py``).
TTS_ONLY = {
    "column_id": "node_type",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "categorical",
        "filter_op": "equals",
        "filter_value": "tts",
    },
}


def span_list(client, seeded):
    return seeded.by_name(span_rows(client, seeded))


def trace_list(client, seeded):
    response = client.post(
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
    return seeded.by_name(_results(response, "table"))


LISTS = {"voice": voice_list, "spans": span_list, "traces": trace_list}


def assert_no_recording(row):
    served = json.dumps(row, default=str)
    for url in ALL_URLS:
        assert url not in served


def assert_no_url_under(row, key):
    """No URL is served under ``key``: it reads absent or empty, either of
    which means no URL, and the row, served in strict mode, holds no URL at
    all."""
    assert not row.get(key)
    assert "://" not in json.dumps(row, default=str)


def _seed_three(
    seeded, organization, workspace, level, other_link, observation_type="conversation"
):
    """A call linked at ``level``, one linked at a level that keeps
    recordings, and one linked as ``other_link`` names."""
    withheld = linked_call(organization, workspace, level)
    kept = linked_call(organization, workspace, "full")
    seeded.add("linked", linked_attributes(withheld.id), observation_type)
    seeded.add("kept", linked_attributes(kept.id), observation_type)
    seeded.add("other", linked_attributes(other_link), observation_type)


@pytest.mark.parametrize("surface", list(LISTS))
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_list_serves_no_recording_of_a_linked_call_where_none_is_kept(
    auth_client, seeded, organization, workspace, level, surface
):
    _seed_three(seeded, organization, workspace, level, None)

    rows = LISTS[surface](auth_client, seeded)

    assert_no_recording(rows["linked"])
    assert rows["linked"].get("call.status") == "ended"
    assert_no_url_under(rows["linked"], OTHER_KEY)
    # The other rows of the same page are served as before.
    for name in ("kept", "other"):
        assert rows[name]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("surface", list(LISTS))
@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_a_list_keeps_the_recording_where_kept(
    auth_client, seeded, organization, workspace, level, surface
):
    call = linked_call(organization, workspace, level)
    seeded.add("linked", linked_attributes(call.id))

    rows = LISTS[surface](auth_client, seeded)

    assert rows["linked"]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("surface", list(LISTS))
@pytest.mark.parametrize("level", ["full", *NO_RECORDING_LEVELS])
def test_a_list_serves_no_attachment_reference_on_any_trace(
    auth_client, seeded, organization, workspace, level, surface
):
    # Attachments are served by the detail reads and the attachment routes
    # only; a list row carries no reference, whatever its trace keeps.
    call = linked_call(organization, workspace, level)
    seeded.add("linked", with_attachment_references(linked_attributes(call.id)))
    seeded.add("unlinked", with_attachment_references({"call.status": "ended"}))

    rows = LISTS[surface](auth_client, seeded)

    for name in ("linked", "unlinked"):
        assert_no_attachment_reference(rows[name])
        assert rows[name].get("call.status") == "ended"
    if level == "full":
        assert rows["linked"]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("surface", list(LISTS))
def test_a_list_serves_rows_that_link_no_call_of_the_organization(
    auth_client, seeded, organization, workspace, user, surface
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_org_call = linked_call(other_org, other_workspace, "traces")
    for name, link in (
        ("random", uuid.uuid4()),
        ("not-a-call-id", "not-a-call-id"),
        ("other-org", other_org_call.id),
    ):
        seeded.add(name, linked_attributes(link))

    rows = LISTS[surface](auth_client, seeded)

    # A link that is not a call id names no call: the row is served as it is.
    assert rows["not-a-call-id"]["conversation.recording.stereo"] == STEREO_URL
    # A call id that names no call of the organization cannot be checked: the
    # row is served without recordings, and with no URL at all.
    for name in ("random", "other-org"):
        assert_no_recording(rows[name])
        assert rows[name].get("call.status") == "ended"


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_linked_deleted_call_is_withheld_on_the_voice_list(
    auth_client, seeded, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    CallExecution._base_manager.filter(id=call.id).update(deleted=True)
    seeded.add("linked", linked_attributes(call.id))

    rows = voice_list(auth_client, seeded)

    assert_no_recording(rows["linked"])


# --- Voice-call CSV export ------------------------------------------------------


def voice_export(client, seeded):
    response = client.get(
        "/tracer/trace/get_trace_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
            "attribute_keys": json.dumps(
                ["conversation.recording.stereo", OTHER_KEY, "call.status"]
            ),
        },
    )
    return _csv_rows(response, "ID")


def _csv_rows(response, id_column):
    """The rows of a CSV export by ``id_column``; the truncation row has none."""
    assert response.status_code == status.HTTP_200_OK, response.content
    body = (
        b"".join(response.streaming_content)
        if getattr(response, "streaming", False)
        else response.content
    ).decode()
    rows = list(csv.DictReader(io.StringIO(body)))
    return {row[id_column]: row for row in rows if row.get(id_column)}


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_voice_export_serves_no_recording_of_a_linked_call_where_none_is_kept(
    auth_client, seeded, organization, workspace, level
):
    _seed_three(seeded, organization, workspace, level, None)

    rows = voice_export(auth_client, seeded)

    linked = rows[seeded.trace_ids["linked"]]
    assert_no_recording(linked)
    assert linked["Recording URL"] == ""
    assert linked["Stereo Recording URL"] == ""
    assert linked["call.status"] == "ended"
    for name in ("kept", "other"):
        kept = rows[seeded.trace_ids[name]]
        assert kept["conversation.recording.stereo"] == STEREO_URL


# --- Voice-call list: the call found by its provider call id --------------------


def provider_call_attributes(provider_call_id):
    """A pulled voice call's attributes with no link of its own, whose raw
    provider payload names the provider's call id."""
    attributes = linked_attributes(None)
    raw_log = json.loads(attributes["raw_log"])
    raw_log["id"] = provider_call_id
    attributes["raw_log"] = json.dumps(raw_log)
    return attributes


def _provider_call(organization, workspace, level, field):
    call = linked_call(organization, workspace, level)
    provider_call_id = f"provider-call-{uuid.uuid4().hex}"
    CallExecution._base_manager.filter(id=call.id).update(**{field: provider_call_id})
    return provider_call_id


@pytest.mark.parametrize("field", ["customer_call_id", "service_provider_call_id"])
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_voice_list_finds_the_call_by_its_provider_call_id(
    auth_client, seeded, organization, workspace, level, field
):
    withheld = _provider_call(organization, workspace, level, field)
    kept = _provider_call(organization, workspace, "full", field)
    seeded.add("withheld", provider_call_attributes(withheld))
    seeded.add("kept", provider_call_attributes(kept))
    seeded.add("unknown", provider_call_attributes(f"provider-{uuid.uuid4().hex}"))

    rows = voice_list(auth_client, seeded)

    assert_no_recording(rows["withheld"])
    assert rows["withheld"].get("call.status") == "ended"
    for name in ("kept", "unknown"):
        assert rows[name]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_voice_export_finds_the_call_by_its_provider_call_id(
    auth_client, seeded, organization, workspace, level
):
    withheld = _provider_call(organization, workspace, level, "customer_call_id")
    seeded.add("withheld", provider_call_attributes(withheld))

    rows = voice_export(auth_client, seeded)

    row = rows[seeded.trace_ids["withheld"]]
    assert_no_recording(row)
    assert row["Recording URL"] == ""


def test_the_voice_list_does_not_match_a_provider_call_id_of_another_organization(
    auth_client, seeded, user
):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    suffix = uuid.uuid4().hex[:8]
    other_org = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    provider_call_id = _provider_call(
        other_org, other_workspace, "traces", "customer_call_id"
    )
    seeded.add("other-org", provider_call_attributes(provider_call_id))

    rows = voice_list(auth_client, seeded)

    assert rows["other-org"]["conversation.recording.stereo"] == STEREO_URL


# --- Voice-call list: the call linked in the span metadata only -----------------

# Spellings of the link the voice-call detail reads in the span metadata.
METADATA_LINK_KEYS = ("fi.simulator.call_execution_id", "call_execution_id")


def _metadata_linked(
    seeded, organization, workspace, level, key, observation_type="conversation"
):
    """A call linked at ``level`` whose link is in the span metadata only, and
    a call linked the same way at a level that keeps recordings."""
    withheld = linked_call(organization, workspace, level)
    kept = linked_call(organization, workspace, "full")
    for name, call in (("withheld", withheld), ("kept", kept)):
        attributes = linked_attributes(None)
        assert SIMULATION_MARK_KEY not in attributes
        seeded.add(name, attributes, observation_type, metadata={key: str(call.id)})


@pytest.mark.parametrize("key", METADATA_LINK_KEYS)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_voice_list_finds_the_call_linked_in_the_span_metadata(
    auth_client, seeded, organization, workspace, level, key
):
    _metadata_linked(seeded, organization, workspace, level, key)

    rows = voice_list(auth_client, seeded)

    assert_no_recording(rows["withheld"])
    assert rows["withheld"].get("call.status") == "ended"
    assert rows["kept"]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("key", METADATA_LINK_KEYS)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_voice_export_finds_the_call_linked_in_the_span_metadata(
    auth_client, seeded, organization, workspace, level, key
):
    _metadata_linked(seeded, organization, workspace, level, key)

    rows = voice_export(auth_client, seeded)

    withheld = rows[seeded.trace_ids["withheld"]]
    assert_no_recording(withheld)
    assert withheld["Recording URL"] == ""
    assert withheld["call.status"] == "ended"
    kept = rows[seeded.trace_ids["kept"]]
    assert kept["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("surface", ["spans", "traces"])
@pytest.mark.parametrize("key", METADATA_LINK_KEYS)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_every_list_finds_the_call_linked_in_the_span_metadata(
    auth_client, seeded, organization, workspace, level, key, surface
):
    # The span and trace lists read the link with the resolver the voice list
    # reads it with, so a link held in the span metadata only is found too.
    _metadata_linked(seeded, organization, workspace, level, key)

    rows = LISTS[surface](auth_client, seeded)

    assert_no_recording(rows["withheld"])
    assert rows["withheld"].get("call.status") == "ended"
    assert_no_url_under(rows["withheld"], OTHER_KEY)
    assert rows["kept"]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_shared_trace_finds_the_call_linked_in_the_span_metadata(
    api_client, auth_client, seeded, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    trace_id = seeded.add(
        "linked",
        linked_attributes(None),
        children=[CHILD_ATTRIBUTES],
        metadata={"call_execution_id": str(call.id)},
    )

    data = shared_trace(api_client, auth_client, trace_id)

    assert_no_recording(data)
    assert "alloy" in json.dumps(data, default=str)


# --- Span list: a child span is served as its trace is --------------------------


@pytest.mark.parametrize("level", ["traces", "full"])
def test_the_span_list_serves_a_child_span_as_its_trace_is_served(
    auth_client, seeded, organization, workspace, level
):
    # The child links no call itself and holds a copy of its trace's
    # recording under a key that names none, as a TTS span does; the trace's
    # root links the call.
    call = linked_call(organization, workspace, level)
    trace_id = seeded.add(
        "linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
    )

    rows = [
        row
        for row in span_rows(auth_client, seeded)
        if str(row["trace_id"]) == trace_id
    ]

    assert len(rows) == 2
    [child] = [row for row in rows if row.get("tts.voice") == "alloy"]
    if level == "traces":
        for row in rows:
            assert_no_recording(row)
        # Served in strict mode: the copy reads empty.
        assert not child.get("tts.audio")
    else:
        assert child["tts.audio"] == RECORDING_URL


def _tts_rows(client, seeded, trace_id):
    rows = [
        row
        for row in span_rows(client, seeded, [TTS_ONLY])
        if str(row["trace_id"]) == trace_id
    ]
    # The filter leaves the trace's other spans, its root among them, off the
    # page.
    assert [row["node_type"] for row in rows] == ["tts"]
    return rows[0]


@pytest.mark.parametrize("level", ["traces", "full"])
def test_the_span_list_serves_a_child_span_as_its_trace_whose_root_is_off_the_page(
    auth_client, seeded, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    trace_id = seeded.add(
        "linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
    )

    child = _tts_rows(auth_client, seeded, trace_id)

    assert child.get("tts.voice") == "alloy"
    if level == "traces":
        # Served in strict mode: the copy reads empty.
        assert not child.get("tts.audio")
        assert_no_recording(child)
    else:
        assert child["tts.audio"] == RECORDING_URL


@pytest.mark.parametrize("level", ["traces", "full"])
def test_the_span_list_reads_a_link_held_by_another_child_off_the_page(
    auth_client, seeded, organization, workspace, level
):
    # Neither the root nor the TTS span links the call: another child span,
    # off the page, does. The root's own recording, which the call does not
    # hold, copied under a key that names none on the TTS span, is cut with
    # the trace.
    call = linked_call(organization, workspace, level)
    trace_id = seeded.add(
        "linked",
        {**linked_attributes(None), "conversation.recording.stereo": ROOT_ONLY_URL},
        children=[{SIMULATION_MARK_KEY: str(call.id)}, {OTHER_KEY: ROOT_ONLY_URL}],
        child_types=["chain", "tts"],
    )

    child = _tts_rows(auth_client, seeded, trace_id)

    if level == "traces":
        # Served in strict mode: the copy reads empty.
        assert not child.get(OTHER_KEY)
        assert ROOT_ONLY_URL not in json.dumps(child, default=str)
        assert_no_recording(child)
    else:
        assert child[OTHER_KEY] == ROOT_ONLY_URL


def _recorded_evidence_statements(monkeypatch, *, failure=None):
    """Each probe and evidence statement the span reads send, as
    ``(sql, params, settings, timeout_ms)``, sent on to the trace store
    (``simulation_recordings.evidence_execute``). With ``failure``, each
    statement raises it instead; with ``"missing"``, each returns no row."""
    from tracer.services import simulation_recordings

    execute = simulation_recordings.evidence_execute
    sent = []

    def recorded(sql, params, settings, timeout_ms):
        sent.append((sql, params, settings, timeout_ms))
        if failure == "missing":
            return []
        if failure is not None:
            raise failure
        return execute(sql, params, settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", recorded)
    return sent


def test_the_span_list_reads_its_traces_in_their_own_evidence_statements(
    auth_client, seeded, organization, workspace, monkeypatch
):
    # Every physical row of the page's one trace is read for its recording
    # verdict: a size probe, then the evidence statement, each with its own
    # settings, never the list's, and what is left of the list's wall.
    from tracer.services import simulation_recordings
    from tracer.views.observation_span import (
        SPAN_LIST_ENRICHMENT_TIMEOUT_MS,
        SPAN_LIST_SINGLE_WORKER_READ_SETTINGS,
    )

    call = linked_call(organization, workspace, "traces")
    trace_id = seeded.add(
        "linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
    )
    sent = _recorded_evidence_statements(monkeypatch)

    rows = span_rows(auth_client, seeded)

    assert {str(row["trace_id"]) for row in rows} == {trace_id}
    for row in rows:
        assert_no_recording(row)
    cap = simulation_recordings.EVIDENCE_CAP
    assert [sql for sql, *_ in sent] == [
        simulation_recordings.probe_statement(),
        simulation_recordings.evidence_statement(cap),
    ]
    key = simulation_recordings.trace_evidence_key(seeded.project.id, trace_id)
    for _sql, params, settings, timeout_ms in sent:
        assert params["ev_pairs"] == (key, ("", ""))
        assert 0 < timeout_ms <= SPAN_LIST_ENRICHMENT_TIMEOUT_MS
        # Its own settings: one result row for the page's one trace.
        assert settings == simulation_recordings.evidence_statement_settings(1)
        assert "max_block_size" in SPAN_LIST_SINGLE_WORKER_READ_SETTINGS
        assert "max_block_size" not in settings


@pytest.mark.parametrize("failure", ["deadline", "clickhouse", "missing"])
def test_the_span_list_is_unavailable_where_its_trace_read_fails(
    auth_client, seeded, organization, workspace, monkeypatch, failure
):
    # The evidence read of the page's traces fails, or finds no row of a trace
    # the page holds: no verdict is reached, so the list serves no row and
    # answers that the data is unavailable.
    from clickhouse_driver.errors import ErrorCodes, ServerException

    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    call = linked_call(organization, workspace, "traces")
    seeded.add("linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES])
    error = {
        "deadline": ReadDeadlineExceeded("read deadline exceeded"),
        "clickhouse": ServerException(
            "Memory limit (total) exceeded", code=ErrorCodes.MEMORY_LIMIT_EXCEEDED
        ),
        "missing": "missing",
    }[failure]
    sent = _recorded_evidence_statements(monkeypatch, failure=error)

    response = auth_client.post(
        "/tracer/observation-span/list_spans_observe/",
        {
            "project_id": str(seeded.project.id),
            "page_size": 25,
            "cursor_mode": True,
            "filters": seeded.time_filter(),
        },
        format="json",
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "service_unavailable"
    assert_no_recording(response.json())
    # The evidence read was reached, and none of its rows was served.
    assert sent


# Keeps the conversation roots of the page only, one row per trace.
CONVERSATION_ONLY = {
    **TTS_ONLY,
    "filter_config": {**TTS_ONLY["filter_config"], "filter_value": "conversation"},
}


def _seed_page_over_the_row_limit(seeded):
    """Traces each well within the trace detail's bound, holding together more
    spans than one result of the span list may hold (its configured
    ``max_result_rows``). Returns how many traces there are.

    The children start an hour before every root, so the roots are the
    newest spans of the window: the list's bounded read, which reads a
    few hundred candidates for a page at most, finds every root before any
    child, and the page holds them all."""
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.views.observation_span import SPAN_LIST_SINGLE_WORKER_READ_SETTINGS

    limit = SPAN_LIST_SINGLE_WORKER_READ_SETTINGS["max_result_rows"]
    bound = trace_detail_reads._MAX_PHYSICAL_SPANS
    traces = limit // (bound // 2) + 1
    children = limit // traces + 1
    assert traces <= 25
    assert children + 1 <= bound
    assert traces * (children + 1) > limit
    for index in range(traces):
        seeded.add(
            f"big-{index}",
            {"conversation.recording.stereo": STEREO_URL, "call.status": "ended"},
            children=[{"tts.voice": "alloy"} for _ in range(children)],
            children_started=seeded.start - timedelta(hours=1),
        )
    return traces


def test_the_span_list_serves_a_page_over_the_row_limit_with_no_call(
    auth_client, seeded, monkeypatch
):
    # No call of the organization can be withheld, and no row of the page names
    # one: no evidence of the page's traces is read.
    traces = _seed_page_over_the_row_limit(seeded)
    sent = _recorded_evidence_statements(monkeypatch)

    rows = span_rows(auth_client, seeded, [CONVERSATION_ONLY])

    assert len(rows) == traces
    for row in rows:
        assert row["conversation.recording.stereo"] == STEREO_URL
    assert sent == []


def test_the_span_list_does_not_read_its_traces_for_a_provider_call_id_alone(
    auth_client, seeded, organization, monkeypatch
):
    # Each row carries the provider's call id in its raw log and names no call
    # and no simulation mark. The organization has no call, and every call
    # lookup is scoped to it, so a provider call id names none: no evidence of
    # the page's traces is read, and each row is gated by its own links.
    assert not CallExecution._base_manager.filter(
        test_execution__run_test__organization=organization
    ).exists()
    for index in range(3):
        attributes = provider_call_attributes(f"provider-{uuid.uuid4().hex}")
        assert SIMULATION_MARK_KEY not in attributes
        seeded.add(f"plain-{index}", attributes, children=[CHILD_ATTRIBUTES])
    sent = _recorded_evidence_statements(monkeypatch)

    rows = span_rows(auth_client, seeded)

    assert len(rows) == 6
    roots = [row for row in rows if row.get("tts.voice") != "alloy"]
    children = [row for row in rows if row.get("tts.voice") == "alloy"]
    assert len(roots) == len(children) == 3
    for row in roots:
        assert row["conversation.recording.stereo"] == STEREO_URL
    for row in children:
        assert row["tts.audio"] == RECORDING_URL
    assert sent == []


@pytest.mark.parametrize("level", ["traces", "full"])
def test_the_span_list_serves_a_root_as_its_trace_whose_last_span_links_the_call(
    auth_client, seeded, organization, workspace, level
):
    # Only the trace's last span, one of many ordinary children and off the
    # page, links the call: the root on the page is served as the trace is.
    call = linked_call(organization, workspace, level)
    children = [{"tts.voice": "alloy", "turn": str(index)} for index in range(30)]
    trace_id = seeded.add(
        "deep",
        linked_attributes(None),
        children=[*children, {SIMULATION_MARK_KEY: str(call.id)}],
    )

    [root] = [
        row
        for row in span_rows(auth_client, seeded, [CONVERSATION_ONLY])
        if str(row["trace_id"]) == trace_id
    ]

    assert root.get("call.status") == "ended"
    if level == "traces":
        assert_no_recording(root)
    else:
        assert root["conversation.recording.stereo"] == STEREO_URL


def test_the_span_list_serves_a_trace_over_the_evidence_bound_in_strict_mode(
    auth_client, seeded, organization, workspace, monkeypatch
):
    # A trace of more physical rows than the evidence bound is not read: its
    # rows are served with no URL at all, though its call keeps recordings,
    # and the rest of the page is served as its verdicts say.
    from tracer.services import simulation_recordings

    call = linked_call(organization, workspace, "full")
    big = seeded.add("big", linked_attributes(call.id), children=[{}, {}])
    small = seeded.add("small", linked_attributes(call.id))
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)

    rows = span_rows(auth_client, seeded)

    by_trace = {}
    for row in rows:
        by_trace.setdefault(str(row["trace_id"]), []).append(row)
    assert len(by_trace[big]) == 3
    for row in by_trace[big]:
        assert "://" not in json.dumps(row, default=str)
    [kept] = by_trace[small]
    assert kept["conversation.recording.stereo"] == STEREO_URL


# --- Span CSV export ------------------------------------------------------------


def span_export(client, seeded):
    response = client.get(
        "/tracer/observation-span/get_spans_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
        },
    )
    return _csv_rows(response, "trace_id")


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_span_export_serves_no_recording_of_a_linked_call_where_none_is_kept(
    auth_client, seeded, organization, workspace, level
):
    _seed_three(seeded, organization, workspace, level, None)

    rows = span_export(auth_client, seeded)

    linked = rows[seeded.trace_ids["linked"]]
    assert_no_recording(linked)
    assert linked["call.status"] == "ended"
    assert linked.get(OTHER_KEY, "") == ""
    for name in ("kept", "other"):
        kept = rows[seeded.trace_ids[name]]
        assert kept["conversation.recording.stereo"] == STEREO_URL


def test_the_span_export_asks_the_lookups_once_however_many_pages(
    auth_client, seeded, organization, workspace, monkeypatch
):
    # Every trace links the one call: the export's pages share the request's
    # lookups (``request_recording_memo``), so whether the organization has a
    # call, the call, its level and its own recordings are asked once for the
    # export, as for an export of one page.
    from tracer.views import observation_span as span_views

    call = linked_call(organization, workspace, "traces")
    for index in range(3):
        seeded.add(f"linked-{index}", linked_attributes(call.id))
    original = span_views.ObservationSpanView.list_spans_observe
    pages = []

    def counted(self, request, *args, **kwargs):
        pages.append(kwargs.get("export_cursor"))
        return original(self, request, *args, **kwargs)

    monkeypatch.setattr(span_views.ObservationSpanView, "list_spans_observe", counted)

    def lookups(page_size):
        monkeypatch.setattr(span_views, "BOUNDED_SPAN_EXPORT_PAGE_SIZE", page_size)
        pages.clear()
        cache.clear()
        with CaptureQueriesContext(connection) as captured:
            rows = span_export(auth_client, seeded)
        assert set(rows) == set(seeded.trace_ids.values())
        for row in rows.values():
            assert_no_recording(row)
        return len(pages), len(_lookup_queries(captured))

    one_page, once = lookups(25)
    many_pages, shared = lookups(1)

    # One row a page: the export walked a page per trace.
    assert many_pages >= 3
    assert many_pages > one_page
    assert once >= 1
    assert shared == once


def test_the_span_export_reads_each_trace_once_however_many_pages(
    auth_client, seeded, organization, workspace, monkeypatch
):
    # The export's pages share the request's evidence memo: a trace whose rows
    # fall on several pages is read once for the export.
    from tracer.views import observation_span as span_views

    call = linked_call(organization, workspace, "traces")
    for index in range(3):
        seeded.add(
            f"linked-{index}", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
        )
    monkeypatch.setattr(span_views, "BOUNDED_SPAN_EXPORT_PAGE_SIZE", 1)
    sent = _recorded_evidence_statements(monkeypatch)

    rows = span_export(auth_client, seeded)

    assert set(rows) == set(seeded.trace_ids.values())
    for row in rows.values():
        assert_no_recording(row)
    probed = [
        pair
        for sql, params, _settings, _timeout_ms in sent
        if "AS ev_rows" in sql
        for pair in params["ev_pairs"]
        if pair != ("", "")
    ]
    assert sorted(trace for _project, trace in probed) == sorted(
        seeded.trace_ids.values()
    )


def test_the_span_export_is_unavailable_where_its_trace_evidence_read_fails(
    auth_client, seeded, organization, workspace, monkeypatch
):
    # The first page's evidence read fails: the export releases no row and
    # keeps the page's unavailable answer.
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    call = linked_call(organization, workspace, "traces")
    seeded.add("linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES])
    sent = _recorded_evidence_statements(
        monkeypatch, failure=ReadDeadlineExceeded("read deadline exceeded")
    )

    response = auth_client.get(
        "/tracer/observation-span/get_spans_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
        },
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert_no_recording(response.content.decode())
    assert sent


# --- Explorer and value suggestions: a link held by another span -----------------

# The URL each recent trace's root holds under a key that names no recording.
WITHHELD_TRACE_URL = "https://recordings.example.test/withheld-trace.wav"
KEPT_TRACE_URL = "https://recordings.example.test/kept-trace.wav"


def _recent_linked_traces(seeded, organization, workspace):
    """Two recent traces whose roots hold a URL under a key that names no
    recording, in their attributes and their input, while only a child span
    links the call: one of a run that keeps no recordings, one of a run that
    keeps them. Returns the roots, ``"withheld"`` and ``"kept"``."""
    now = datetime.now(UTC)
    roots, spans = {}, []
    traces = (
        ("withheld", "traces", WITHHELD_TRACE_URL),
        ("kept", "full", KEPT_TRACE_URL),
    )
    for offset, (name, level, url) in enumerate(traces):
        call = linked_call(organization, workspace, level)
        trace_id = str(uuid.uuid4())
        started = now - timedelta(minutes=3 - offset)
        root = seeded._span(
            trace_id, None, "chain", {OTHER_KEY: url, "call.status": "ended"}, started
        )
        root["input"] = f"Listen at {url} for details"
        child = seeded._span(
            trace_id, root["id"], "tts", {SIMULATION_MARK_KEY: str(call.id)}, started
        )
        spans.extend((root, child))
        roots[name] = root
    seed_ch_spans(spans)
    cache.clear()
    return roots


def test_the_explorer_serves_a_span_as_its_trace_whose_child_links_the_call(
    seeded, organization, workspace
):
    from ai_tools.tools.web.trace_explorer import _fetch_full_span
    from tfc.middleware.workspace_context import workspace_context

    roots = _recent_linked_traces(seeded, organization, workspace)

    with workspace_context(workspace, organization=organization):
        withheld = _fetch_full_span(roots["withheld"]["id"])
        kept = _fetch_full_span(roots["kept"]["id"])

    # Strict mode: no URL at all, everything else as stored.
    assert withheld["span_attributes"]["call.status"] == "ended"
    assert "://" not in json.dumps(withheld, default=str)
    assert kept["span_attributes"][OTHER_KEY] == KEPT_TRACE_URL
    assert KEPT_TRACE_URL in kept["input"]


def test_the_explorer_serves_no_span_where_its_trace_evidence_read_fails(
    seeded, organization, workspace, monkeypatch
):
    from ai_tools.tools.web.trace_explorer import _fetch_full_span
    from tfc.middleware.workspace_context import workspace_context
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    roots = _recent_linked_traces(seeded, organization, workspace)
    sent = _recorded_evidence_statements(
        monkeypatch, failure=ReadDeadlineExceeded("read deadline exceeded")
    )

    with workspace_context(workspace, organization=organization):
        for root in roots.values():
            assert _fetch_full_span(root["id"]) is None
    assert sent


def _value_suggestions(client, seeded, surface):
    project = str(seeded.project.id)
    if surface == "dashboard":
        response = client.get(
            "/tracer/dashboard/filter_values/",
            {
                "project_ids": project,
                "metric_type": "custom_attribute",
                "metric_name": OTHER_KEY,
                "source": "traces",
            },
        )
        return response, [row["value"] for row in _results(response, "values")]
    response = client.get(
        "/api/traces/span-attribute-values/",
        {"project_id": project, "key": OTHER_KEY},
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response, [row["value"] for row in response.json()["result"]]


@pytest.mark.parametrize("surface", ["dashboard", "attribute-values"])
def test_value_suggestions_leave_out_a_url_of_a_trace_whose_child_links_the_call(
    auth_client, seeded, organization, workspace, surface
):
    _recent_linked_traces(seeded, organization, workspace)

    response, values = _value_suggestions(auth_client, seeded, surface)

    assert values == [KEPT_TRACE_URL]
    assert WITHHELD_TRACE_URL not in response.content.decode()


def _read_values(organization, seeded):
    from tracer.services.clickhouse.attribute_reads import AttributeReadSelector

    return AttributeReadSelector(
        typed_only=True,
        organization=organization,
        json_attribute_mode="arrays",
    ).read_values([str(seeded.project.id)], OTHER_KEY)


def test_value_suggestions_where_the_evidence_read_fails_serve_no_url(
    auth_client, seeded, organization, workspace, monkeypatch
):
    # No verdict is reached: every value holding a URL is left out, and the
    # read says it is incomplete; the dashboard answers it is unavailable.
    from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded

    _recent_linked_traces(seeded, organization, workspace)
    sent = _recorded_evidence_statements(
        monkeypatch, failure=ReadDeadlineExceeded("read deadline exceeded")
    )

    read = _read_values(organization, seeded)
    response = auth_client.get(
        "/tracer/dashboard/filter_values/",
        {
            "project_ids": str(seeded.project.id),
            "metric_type": "custom_attribute",
            "metric_name": OTHER_KEY,
            "source": "traces",
        },
    )

    assert sent
    assert read.metadata.query_complete is False
    assert read.metadata.query_status == "degraded"
    assert read.metadata.query_error_code == "query_failed"
    assert [row.value for row in read.rows] == []
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.content.decode()
    assert WITHHELD_TRACE_URL not in body
    assert KEPT_TRACE_URL not in body


def test_value_picker_evidence_does_not_use_the_attribute_budget(
    seeded, organization, workspace, monkeypatch
):
    # Only the statements the value read sends on its own executor count
    # toward its query budget: the probe and evidence statements are sent
    # apart from it. With the budget set to exactly the read's own
    # statements, the read still runs them all and completes as before.
    from tracer.services.clickhouse import attribute_reads

    _recent_linked_traces(seeded, organization, workspace)
    execute = attribute_reads.V2AttributeQueryExecutor.execute
    attribute_statements = []

    def counted(self, query, params, **kwargs):
        attribute_statements.append(query)
        return execute(self, query, params, **kwargs)

    monkeypatch.setattr(attribute_reads.V2AttributeQueryExecutor, "execute", counted)
    sent = _recorded_evidence_statements(monkeypatch)

    first = _read_values(organization, seeded)

    budget = len(attribute_statements)
    assert first.metadata.query_count == budget
    assert len(sent) >= 2
    for query in attribute_statements:
        assert "AS ev_rows" not in query
        assert "groupUniqArrayIf" not in query
    assert [row.value for row in first.rows] == [KEPT_TRACE_URL]

    monkeypatch.setattr(attribute_reads, "ATTRIBUTE_READ_MAX_QUERY_COUNT", budget)
    attribute_statements.clear()
    sent.clear()

    read = _read_values(organization, seeded)

    assert [row.value for row in read.rows] == [KEPT_TRACE_URL]
    assert read.metadata.query_count == len(attribute_statements) == budget
    assert read.metadata.query_complete == first.metadata.query_complete
    assert read.metadata.query_error_code == first.metadata.query_error_code
    assert read.metadata.query_error_code != "query_failed"
    assert len(sent) >= 2


def test_value_cursor_page_leaves_out_a_withheld_url_before_its_cursor(
    seeded, organization, workspace
):
    # The cursor read gates each replayed value before it is emitted or
    # remembered: the withheld URL is neither served nor in the page's seen
    # values, and the page is complete.
    from tracer.services.clickhouse.attribute_reads import (
        AttributeReadSelector,
        attribute_value_cursor_digest,
    )

    _recent_linked_traces(seeded, organization, workspace)
    end = datetime.now(UTC)
    start = end - timedelta(minutes=10)

    page = AttributeReadSelector(
        typed_only=True,
        organization=organization,
        json_attribute_mode="arrays",
    ).read_value_cursor_page(
        [str(seeded.project.id)],
        OTHER_KEY,
        page_size=10,
        attribute_type="string",
        window_start=start,
        window_end=end,
    )

    assert [row.value for row in page.rows] == [KEPT_TRACE_URL]
    withheld = attribute_value_cursor_digest("string", WITHHELD_TRACE_URL)
    assert withheld not in page.seen_value_digests
    assert withheld not in page.appended_value_digests
    assert page.metadata.query_complete is True


# --- Trace CSV export -----------------------------------------------------------


def trace_export(client, seeded):
    response = client.get(
        "/tracer/trace/get_trace_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
        },
    )
    return _csv_rows(response, "trace_id")


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_trace_export_serves_no_recording_of_a_linked_call_where_none_is_kept(
    auth_client, seeded, organization, workspace, level, monkeypatch
):
    # Roots that are not conversations, so the export is the trace export.
    _seed_three(seeded, organization, workspace, level, None, "chain")
    # The trace export leaves simulated traces out by default; read them in,
    # so the linked rows reach it.
    monkeypatch.setattr(
        "tracer.views.trace.resolve_simulation_filter",
        lambda *_args, **_kwargs: SIMULATION_FILTER_INCLUDE,
    )

    rows = trace_export(auth_client, seeded)

    linked = rows[seeded.trace_ids["linked"]]
    assert_no_recording(linked)
    assert linked["call.status"] == "ended"
    for name in ("kept", "other"):
        kept = rows[seeded.trace_ids[name]]
        assert kept["conversation.recording.stereo"] == STEREO_URL


# --- Trace list of a run --------------------------------------------------------


@pytest.fixture
def seeded_run(project, project_version):
    yield _Seeded(project, project_version)
    cache.clear()


def run_trace_list(client, seeded):
    response = client.post(
        "/tracer/trace/list_traces/",
        {
            "project_version_id": str(seeded.project_version.id),
            "page_size": 25,
            "filters": seeded.time_filter(),
        },
        format="json",
    )
    return seeded.by_name(_results(response, "table"))


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_run_trace_list_serves_no_recording_of_a_linked_call_where_none_is_kept(
    auth_client, seeded_run, organization, workspace, level
):
    _seed_three(seeded_run, organization, workspace, level, None, "chain")

    rows = run_trace_list(auth_client, seeded_run)

    assert_no_recording(rows["linked"])
    assert rows["linked"].get("call.status") == "ended"
    assert rows["linked"].get(OTHER_KEY) is None
    for name in ("kept", "other"):
        assert rows[name]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("key", METADATA_LINK_KEYS)
@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_run_trace_list_finds_the_call_linked_in_the_span_metadata(
    auth_client, seeded_run, organization, workspace, level, key
):
    _metadata_linked(seeded_run, organization, workspace, level, key, "chain")

    rows = run_trace_list(auth_client, seeded_run)

    assert_no_recording(rows["withheld"])
    assert rows["withheld"].get("call.status") == "ended"
    assert rows["kept"]["conversation.recording.stereo"] == STEREO_URL


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_the_run_trace_list_keeps_the_recording_where_kept(
    auth_client, seeded_run, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    seeded_run.add("linked", linked_attributes(call.id), "chain")

    rows = run_trace_list(auth_client, seeded_run)

    assert rows["linked"]["conversation.recording.stereo"] == STEREO_URL


# The child spans of a trace before its last one, none of which names a call.
OTHER_CHILD_SPANS = 10


def _trace_with_last_span(seeded, name, last_attributes):
    """A trace of the run whose root holds the recordings and names no call,
    with ``OTHER_CHILD_SPANS`` child spans that name none either, then a last
    child span holding ``last_attributes``.

    The children start an hour before every root, so the roots are the
    newest spans of the window and the list's bounded read finds every root
    before any child."""
    children = [{"tts.voice": "alloy"} for _ in range(OTHER_CHILD_SPANS)]
    return seeded.add(
        name,
        linked_attributes(None),
        "chain",
        children=[*children, last_attributes],
        children_started=seeded.start - timedelta(hours=1),
    )


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_the_run_trace_list_serves_a_trace_linked_only_on_its_last_span_strictly(
    auth_client, seeded_run, organization, workspace, level
):
    # Only the last of the trace's spans links a call whose run keeps no
    # recordings; its root, the row of the list, names none. The trace is
    # decided by every span of it, so its row is served in strict mode, with
    # no URL at all, and the other rows of the page as they are stored.
    withheld = linked_call(organization, workspace, level)
    kept = linked_call(organization, workspace, "full")
    _trace_with_last_span(seeded_run, "linked", {SIMULATION_MARK_KEY: str(withheld.id)})
    _trace_with_last_span(seeded_run, "kept", {SIMULATION_MARK_KEY: str(kept.id)})
    seeded_run.add("other", linked_attributes(None), "chain")

    rows = run_trace_list(auth_client, seeded_run)

    linked = rows["linked"]
    assert "://" not in json.dumps(linked, default=str)
    assert linked.get("call.status") == "ended"
    assert linked.get(OTHER_KEY) is None
    for name in ("kept", "other"):
        assert rows[name]["conversation.recording.stereo"] == STEREO_URL
        assert rows[name][OTHER_KEY] == RECORDING_URL


def test_the_run_trace_list_keeps_a_trace_whose_last_span_links_no_call(
    auth_client, seeded_run, organization, workspace, monkeypatch
):
    # The control of the test above. The organization has a call whose run
    # keeps no recordings, and the page holds a trace linked to it on its
    # last span, so every trace of the page is read; this trace's last span
    # names no call, so its row keeps its recordings and every other URL.
    from tracer.services import simulation_recordings

    withheld = linked_call(organization, workspace, "traces")
    _trace_with_last_span(seeded_run, "linked", {SIMULATION_MARK_KEY: str(withheld.id)})
    _trace_with_last_span(seeded_run, "plain", {"tts.audio": RECORDING_URL})
    execute = simulation_recordings.evidence_execute
    sent = []

    def recorded(sql, params, statement_settings, timeout_ms):
        sent.append(sql)
        return execute(sql, params, statement_settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", recorded)

    rows = run_trace_list(auth_client, seeded_run)

    # The size probe, then the evidence statements, over the page's traces.
    evidence = simulation_recordings.evidence_statement(
        simulation_recordings.EVIDENCE_CAP
    )
    assert sent[0] == simulation_recordings.probe_statement()
    assert sent[1:]
    assert all(statement == evidence for statement in sent[1:])
    plain = rows["plain"]
    assert plain["conversation.recording.stereo"] == STEREO_URL
    assert plain["recording_url"] == RECORDING_URL
    assert plain[OTHER_KEY] == RECORDING_URL
    assert "://" not in json.dumps(rows["linked"], default=str)


# --- Public shared trace link ---------------------------------------------------


def _shared_link(auth_client, trace_id):
    """The path of a public link to the trace, made by a signed-in member."""
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "trace",
            "resource_id": trace_id,
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.content
    token = response.json()["result"]["token"]
    return f"/tracer/shared/{token}/"


def shared_trace(api_client, auth_client, trace_id):
    """The trace as a signed-out visitor reads it through a public link."""
    resolved = api_client.get(_shared_link(auth_client, trace_id))
    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    return resolved.json()["data"]


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_shared_trace_serves_no_recording_of_a_linked_call_where_none_is_kept(
    api_client, auth_client, seeded, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    trace_id = seeded.add(
        "linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
    )

    data = shared_trace(api_client, auth_client, trace_id)

    assert data["summary"]["total_spans"] == 2
    assert_no_recording(data)
    served = json.dumps(data, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_a_shared_trace_keeps_the_recording_where_kept(
    api_client, auth_client, seeded, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    trace_id = seeded.add(
        "linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
    )

    data = shared_trace(api_client, auth_client, trace_id)

    served = json.dumps(data, default=str)
    for url in ALL_URLS:
        assert url in served


def test_a_shared_trace_whose_link_is_not_a_call_id_is_unchanged(
    api_client, auth_client, seeded
):
    trace_id = seeded.add(
        "not-a-call-id",
        linked_attributes("not-a-call-id"),
        children=[CHILD_ATTRIBUTES],
    )

    data = shared_trace(api_client, auth_client, trace_id)

    served = json.dumps(data, default=str)
    for url in ALL_URLS:
        assert url in served


def test_a_shared_trace_whose_call_id_names_no_call_of_the_organization_is_withheld(
    api_client, auth_client, seeded
):
    # The link cannot be checked: served without recordings, with no URL.
    trace_id = seeded.add(
        "random", linked_attributes(uuid.uuid4()), children=[CHILD_ATTRIBUTES]
    )

    data = shared_trace(api_client, auth_client, trace_id)

    assert data["summary"]["total_spans"] == 2
    assert_no_recording(data)
    served = json.dumps(data, default=str)
    assert "customer-ended-call" in served
    assert "alloy" in served


# --- One lookup per page --------------------------------------------------------


def _lookup_queries(captured):
    tables = (HostedHarnessJob._meta.db_table, CallExecution._meta.db_table)
    return [
        query
        for query in captured.captured_queries
        if any(table in query["sql"] for table in tables)
    ]


def _page_lookups(client, seeded, organization, workspace, surface, calls):
    for index in range(calls):
        for level in ("traces", None):
            call = linked_call(organization, workspace, level)
            seeded.add(f"{level}-{index}", linked_attributes(call.id))
    with CaptureQueriesContext(connection) as captured:
        LISTS[surface](client, seeded)
    return len(_lookup_queries(captured))


@pytest.mark.parametrize("surface", list(LISTS))
def test_a_list_asks_the_levels_once_however_many_rows(
    auth_client, observe_project, organization, workspace, surface
):
    few = _page_lookups(
        auth_client, _Seeded(observe_project), organization, workspace, surface, 1
    )
    cache.clear()
    many = _page_lookups(
        auth_client, _Seeded(observe_project), organization, workspace, surface, 3
    )

    assert few >= 1
    assert many == few


def test_a_span_page_of_child_spans_asks_the_levels_once_however_many_traces(
    auth_client, observe_project, organization, workspace
):
    # The links are held by the traces' roots, off the page: they are read with
    # the page's traces and asked with its rows, once for the page.
    def lookups(calls):
        seeded = _Seeded(observe_project)
        for index in range(calls):
            for level in ("traces", None):
                call = linked_call(organization, workspace, level)
                seeded.add(
                    f"{level}-{index}",
                    linked_attributes(call.id),
                    children=[CHILD_ATTRIBUTES],
                )
        with CaptureQueriesContext(connection) as captured:
            rows = span_rows(auth_client, seeded, [TTS_ONLY])
        assert rows
        assert {row["node_type"] for row in rows} == {"tts"}
        return len(_lookup_queries(captured))

    few = lookups(1)
    cache.clear()
    many = lookups(3)

    assert few >= 1
    assert many == few


def _shared_trace_queries(
    api_client, auth_client, seeded, organization, workspace, spans
):
    """The queries a signed-out visitor's read of a shared trace runs, all of
    them and the call lookups among them, for a trace of ``spans`` spans each
    linked to a call of its own whose run keeps no recordings."""
    calls = [linked_call(organization, workspace, "traces") for _ in range(spans)]
    trace_id = seeded.add(
        f"linked-{spans}",
        linked_attributes(calls[0].id),
        children=[linked_attributes(call.id) for call in calls[1:]],
    )
    link = _shared_link(auth_client, trace_id)
    cache.clear()
    with CaptureQueriesContext(connection) as captured:
        resolved = api_client.get(link)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    assert data["summary"]["total_spans"] == spans
    assert_no_recording(data)
    return len(captured.captured_queries), len(_lookup_queries(captured))


def test_a_shared_trace_asks_the_levels_once_however_many_linked_spans(
    api_client, auth_client, seeded, organization, workspace
):
    # Each span links a call of its own, so a lookup per span would show as
    # more queries for a trace of more spans.
    def queries(spans):
        return _shared_trace_queries(
            api_client, auth_client, seeded, organization, workspace, spans
        )

    few = queries(2)
    many = queries(5)

    assert few[1] >= 1
    assert many == few


def test_an_unlinked_page_asks_one_provider_lookup_however_many_rows(
    auth_client, seeded
):
    # Production voice calls carry the provider's call id in their raw log;
    # none of these names a simulation call, and none links one.
    for index in range(3):
        attributes = provider_call_attributes(f"provider-{uuid.uuid4().hex}")
        attributes[SIMULATION_MARK_KEY] = ""
        seeded.add(f"plain-{index}", attributes)
    with CaptureQueriesContext(connection) as captured:
        rows = voice_list(auth_client, seeded)

    assert len(rows) == 3
    # Whether the organization has any simulation run, asked once for the
    # page on the run table and, as it has none, on the hosted job table
    # (it has none there either, and no row names one, so no trace of the
    # page is read), and one provider-id lookup for the whole page on the
    # call table; nothing is found, so no level is asked.
    run_checks = [
        query
        for query in captured.captured_queries
        if RunTest._meta.db_table in query["sql"]
        and CallExecution._meta.db_table not in query["sql"]
    ]
    assert len(run_checks) == 1
    lookups = _lookup_queries(captured)
    job_checks = [
        lookup for lookup in lookups if HostedHarnessJob._meta.db_table in lookup["sql"]
    ]
    assert len(job_checks) == 1
    assert CallExecution._meta.db_table not in job_checks[0]["sql"]
    provider_lookups = [lookup for lookup in lookups if lookup not in job_checks]
    assert len(provider_lookups) == 1
    for lookup in provider_lookups:
        assert CallExecution._meta.db_table in lookup["sql"]
        assert HostedHarnessJob._meta.db_table not in lookup["sql"]
    [provider_lookup] = [
        lookup for lookup in provider_lookups if "customer_call_id" in lookup["sql"]
    ]
    assert "service_provider_call_id" in provider_lookup["sql"]
    for row in rows.values():
        assert row["conversation.recording.stereo"] == STEREO_URL
