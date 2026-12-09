"""Attachment reads of a trace the trace and voice views serve without recordings.

Where a span of the trace, or the metadata of its Postgres trace row, links a
simulation call whose run keeps no recordings, every attachment read of the
trace answers as for an occurrence that does not exist: no occurrence in the
list, no recording preview, no manifest, no playback grant, no media byte, no
link to or from it, and no attachment metadata on the trace detail or the
voice views. A copy linked to another trace is withheld with its original,
on every read. The decision is the recording gate's
(``tracer.services.simulation_recordings``); where it cannot be reached, or a
read asks more of it than one decision reads, the reads are withheld too. A
run that keeps its recordings is served as before, and the media-session
exchange, which names no recording, is unchanged. A trace a span of which
names a call id that names no call of the organization is withheld as the
trace detail withholds it, also where the organization has no simulation
call and no Postgres trace row links one.

The trace store read and the verdict on the linked call's run are stood in
for; everything else is the F01 HTTP fixture and, for the trace and voice
views, their reader (``control_plane.ControlPlaneReader``). Where a call id
names no call, only the trace store read is stood in for.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import NetworkError
from django.db import OperationalError

from model_hub.tests.test_eval_playground_call_recording_gate import (
    evidence_execute_for,
)
from simulate.utils import recording_visibility
from tracer.models.attachment import AttachmentOccurrence, AttachmentPlaybackGrant
from tracer.models.trace import Trace
from tracer.services.attachments import control_plane, occurrences, recording_gate
from tracer.services.attachments.authority import LiveAuthority
from tracer.services.attachments.binding import Parent, Scope
from tracer.services.attachments.reads import ReadTarget
from tracer.services.attachments.view_enrichment import (
    enrich_trace_detail,
    enrich_voice_detail,
    enrich_voice_page,
)
from tracer.services.simulation_recordings import PageRecordingGate
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests import test_attachment_api as f01
from tracer.tests.test_simulation_call_recordings import (
    other_org_call,  # noqa: F401  (a call of another organization)
)

api = f01.api
pytestmark = [pytest.mark.django_db, pytest.mark.unit]

CALL_ID = str(uuid.uuid4())
OTHER_TRACE = "ffeeddccbbaa99887766554433221100"
# Where the trace links the call: a span of it, or its Postgres trace row.
PLACES = ("span", "trace-row")


def _trace_key(trace):
    return str(uuid.UUID(trace))


@pytest.fixture(params=PLACES)
def gate(api, monkeypatch, request):
    """The trace store and the verdict the recording gate reads.

    The test trace links ``CALL_ID``; ``OTHER_TRACE`` links nothing;
    ``link(trace, links)`` changes which trace does. ``withheld`` is the
    verdict on the call's run (it keeps no recordings); ``lookup_error`` and
    ``read_error``, when set, are raised by the verdict lookup and by the
    trace store read.
    """
    spans: dict = {}

    def link(trace, links=True):
        """Make ``trace`` link ``CALL_ID``, or link nothing."""
        attributes = {"call.status": "ended"}
        if request.param == "span" and links:
            attributes[SIMULATION_MARK_KEY] = CALL_ID
        spans[_trace_key(trace)] = [attributes]
        if request.param == "span":
            return
        key = uuid.UUID(trace)
        metadata = {"call_execution_id": CALL_ID} if links else {}
        updated = Trace.no_workspace_objects.filter(id=key).update(metadata=metadata)
        if links and not updated:
            Trace.objects.create(
                id=key, project=api.project, name="call", metadata=metadata
            )

    state = SimpleNamespace(
        withheld=False, lookup_error=None, read_error=None, link=link
    )
    if request.param == "span":
        # An organization a span of which links a call has one.
        monkeypatch.setattr(
            recording_visibility, "organization_has_calls", lambda *a, **k: True
        )
    link(f01.TRACE)
    link(OTHER_TRACE, links=False)

    def read(sql, params, settings, timeout_ms):
        if state.read_error is not None:
            raise state.read_error
        # Built at each statement: ``link`` changes the spans.
        answer = evidence_execute_for(
            {
                trace: [(attributes, "{}") for attributes in found]
                for trace, found in spans.items()
            }
        )
        return answer(sql, params, settings, timeout_ms)

    def verdict(call_execution_ids, organization, memo=None):
        if state.lookup_error is not None:
            raise state.lookup_error
        ids = set(map(recording_visibility.canonical_call_id, call_execution_ids))
        return {CALL_ID} & ids if state.withheld else set()

    monkeypatch.setattr(recording_gate, "execute_evidence", read)
    monkeypatch.setattr(recording_visibility, "withheld_linked_call_ids", verdict)
    return state


def listed(api, trace=f01.TRACE):
    page = f01.ok(
        api.client.get(
            f"{f01.base(api)}/occurrences",
            {"trace_id": trace, "span_id": f01.SPAN},
            **f01.auth(api.token),
        ),
        200,
        "OccurrencePage",
    )
    return [item["reference"]["occurrence_id"] for item in page["items"]]


def preview(api, occurrence_id):
    return api.client.get(
        f"{f01.base(api)}/occurrences/{occurrence_id}/recording-preview",
        {"trace_id": f01.TRACE, "span_id": f01.SPAN},
        **f01.auth(api.token),
    )


def stored_manifest(api):
    """A finalized two-segment recording on the test parent; its manifest
    path."""
    reply, session_body = f01.bootstrap(api)
    f01.ok(reply, 200, "BootstrapResponse")
    recording_id = str(uuid.uuid4())
    segments = [
        f01.ready_occurrence(
            api,
            session_body=session_body,
            recording_id=recording_id,
            segment_index=index,
        )
        for index in range(2)
    ]
    manifest = {
        "schema_version": 1,
        "recording_id": recording_id,
        "timebase": "session_relative_ms",
        "sample_format": "s16le",
        "sample_rate_hz": 24000,
        "channels": 2,
        "codec": "pcm",
        "container": "wav",
        "layout": "stereo",
        "tracks": [
            {
                "track_id": str(uuid.uuid4()),
                "channels": [0, 1],
                "direction": "mixed",
                "role": "mixed",
            }
        ],
        "segments": [
            {
                "occurrence_id": body["occurrence_id"],
                "index": index,
                "start_ms": index * 10,
                "duration_ms": 10,
            }
            for index, (_, body, _, _) in enumerate(segments)
        ],
        "gaps": [],
        "playout": [],
        "capture_complete": True,
        "duration_ms": 20,
    }
    path = f"{f01.base(api)}/recordings/{recording_id}/manifest"
    f01.ok(
        api.client.put(
            path,
            data=json.dumps(manifest),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {segments[1][0]['write_capability']}",
            HTTP_IDEMPOTENCY_KEY=f"mf-{uuid.UUID(recording_id).hex}-1",
        ),
        204,
    )
    return path


def read_manifest(api, path):
    return api.client.get(
        path, {"trace_id": f01.TRACE, "span_id": f01.SPAN}, **f01.auth(api.token)
    )


def media_handle(api):
    exchange = f01.media_exchange(api)
    f01.ok(exchange, 204)
    return exchange["X-Attachment-Media-Session"]


def resolved(api, occurrence_id, handle):
    return f01.ok(
        f01.resolve(api, occurrence_id, media_session_id=handle),
        200,
        "ResolveResponse",
    )["items"][0]


def test_a_withheld_trace_lists_no_occurrence_and_serves_no_preview(api, gate):
    _, body, _, row = f01.ready_occurrence(api, purpose="conversation_recording")
    assert listed(api) == [body["occurrence_id"]]
    assert preview(api, row.client_id).status_code == 200

    gate.withheld = True
    assert listed(api) == []
    f01.assert_error(preview(api, row.client_id), 404, "not_found")


def test_a_withheld_trace_serves_no_manifest(api, gate):
    path = stored_manifest(api)
    read = f01.ok(read_manifest(api, path), 200, "RecordingManifest")
    assert len(read["segments"]) == 2

    gate.withheld = True
    f01.assert_error(read_manifest(api, path), 404, "not_found")


def test_a_withheld_trace_issues_no_playback_grant(api, gate):
    _, body, _, row = f01.ready_occurrence(api)
    gate.withheld = True
    # The exchange names no recording: it is answered as before.
    handle = media_handle(api)
    assert resolved(api, body["occurrence_id"], handle)["status"] == "not_found"
    assert not AttachmentPlaybackGrant.objects.filter(occurrence=row).exists()

    gate.withheld = False
    assert resolved(api, body["occurrence_id"], handle)["status"] == "ready"
    assert AttachmentPlaybackGrant.objects.filter(occurrence=row).count() == 1


def test_a_withheld_trace_serves_no_media_bytes(api, gate):
    _, body, _, _ = f01.ready_occurrence(api)
    path = resolved(api, body["occurrence_id"], media_handle(api))["gateway_path"]
    full = f01.gateway(api, path)
    assert full.status_code == 200
    assert b"".join(full.streaming_content) == f01.wav_bytes()

    # A grant issued before the trace is withheld serves nothing after.
    gate.withheld = True
    assert f01.gateway(api, path).status_code == 404
    assert f01.gateway(api, path, method="head").status_code == 404


def two_trace_spans(api):
    """The span reader of the fixture, with the same retained span on
    ``OTHER_TRACE`` too."""
    plain = f01.span_double(api.state)

    def spans(project_id, parent):
        if str(parent.trace_id) != _trace_key(OTHER_TRACE):
            return plain(project_id, parent)
        if str(project_id) != str(api.state.project_id):
            return None
        if parent.span_id not in api.state.spans:
            return None
        return SimpleNamespace(
            id=parent.span_id,
            project_id=str(project_id),
            trace_id=OTHER_TRACE,
            start_time=api.state.started_at,
            is_deleted=0,
        )

    return spans


def on_two_traces(api, monkeypatch):
    """Serve the routes over ``two_trace_spans``; its span reader."""
    spans = two_trace_spans(api)
    monkeypatch.setattr(f01.views, "authority", lambda: LiveAuthority(spans))
    return spans


def link_to(api, occurrence_id, source=f01.TRACE, target=OTHER_TRACE):
    """Link ``occurrence_id`` on ``source`` to the test span of ``target``;
    the reply and the id of the new occurrence."""
    linked_id = str(uuid.uuid4())
    body = {
        "source_occurrence_id": occurrence_id,
        "source_parent": {"trace_id": source, "span_id": f01.SPAN},
        "target_parent": {"trace_id": target, "span_id": f01.SPAN},
        "occurrence_id": linked_id,
        "policy_version": str(api.scope.policy_version),
        "deletion_generation": api.scope.deletion_generation,
    }
    reply = f01.post(
        api,
        f"{f01.base(api)}/occurrences",
        body,
        {**f01.auth(api.token), **f01.key()},
    )
    return reply, linked_id


def copied(api, occurrence_id):
    """A copy of ``occurrence_id`` linked to ``OTHER_TRACE``; its id."""
    reply, linked_id = link_to(api, occurrence_id)
    f01.ok(reply, 201, "Occurrence")
    return linked_id


def test_a_copy_linked_to_another_trace_is_withheld_with_its_original(
    api, gate, monkeypatch
):
    on_two_traces(api, monkeypatch)
    _, body, _, _ = f01.ready_occurrence(api)
    linked_id = copied(api, body["occurrence_id"])
    assert listed(api, OTHER_TRACE) == [linked_id]

    gate.withheld = True
    assert listed(api, OTHER_TRACE) == []
    assert listed(api) == []


@pytest.mark.parametrize("withheld", ["source", "target"])
def test_no_link_from_or_to_a_withheld_trace(api, gate, monkeypatch, withheld):
    on_two_traces(api, monkeypatch)
    if withheld == "target":
        gate.link(f01.TRACE, links=False)
        gate.link(OTHER_TRACE)
    _, body, _, _ = f01.ready_occurrence(api)
    copied(api, body["occurrence_id"])

    # A new attachment, held by no other trace.
    _, body, _, _ = f01.ready_occurrence(api)
    gate.withheld = True
    reply, linked_id = link_to(api, body["occurrence_id"])
    f01.assert_error(reply, 404, "not_found")
    assert not AttachmentOccurrence.objects.filter(
        client_id=uuid.UUID(linked_id)
    ).exists()


@pytest.mark.parametrize("failure", ["lookup", "read"])
def test_no_link_where_the_gate_cannot_decide(api, gate, monkeypatch, failure):
    on_two_traces(api, monkeypatch)
    _, body, _, _ = f01.ready_occurrence(api)
    copied(api, body["occurrence_id"])

    if failure == "lookup":
        gate.lookup_error = OperationalError("lookup unavailable")
    else:
        gate.read_error = NetworkError("trace store unavailable")
    reply, linked_id = link_to(api, body["occurrence_id"])
    f01.assert_error(reply, 404, "not_found")
    assert not AttachmentOccurrence.objects.filter(
        client_id=uuid.UUID(linked_id)
    ).exists()


@pytest.mark.parametrize("failure", ["lookup", "read"])
def test_a_gate_that_cannot_decide_withholds(api, gate, failure):
    _, body, _, row = f01.ready_occurrence(api, purpose="conversation_recording")
    path = stored_manifest(api)
    handle = media_handle(api)
    gateway_path = resolved(api, body["occurrence_id"], handle)["gateway_path"]
    assert f01.gateway(api, gateway_path, method="head").status_code == 200

    if failure == "lookup":
        gate.lookup_error = OperationalError("lookup unavailable")
    else:
        gate.read_error = NetworkError("trace store unavailable")
    assert listed(api) == []
    f01.assert_error(preview(api, row.client_id), 404, "not_found")
    f01.assert_error(read_manifest(api, path), 404, "not_found")
    grants = AttachmentPlaybackGrant.objects.count()
    assert resolved(api, body["occurrence_id"], handle)["status"] == "not_found"
    assert AttachmentPlaybackGrant.objects.count() == grants
    assert f01.gateway(api, gateway_path).status_code == 404
    assert f01.gateway(api, gateway_path, method="head").status_code == 404


# --- The trace detail and the voice views ------------------------------------


class LiveSession(LiveAuthority):
    """The real source rule; only the application-session check is a double."""

    def session_is_live(self, viewer):
        return True


class Reader(control_plane.ControlPlaneReader):
    """The reader of the trace and voice views over the fixture's spans, as
    the fixture user reads them: the JWT step is replaced by the user's
    viewer."""

    def __init__(self, api, spans):
        super().__init__(span_reader=self.read)
        self.spans = spans
        self.project = api.project
        self.viewer = occurrences.Viewer(
            api.user.id,
            uuid.uuid4(),
            api.project.organization_id,
            api.project.workspace_id,
            api.project.id,
        )

    def read(self, project_id, span_ids, *, trace_ids=(), started=()):
        found = {}
        for trace_id in trace_ids:
            for span_id in span_ids:
                parent = occurrences.Parent(uuid.UUID(str(trace_id)), span_id)
                span = self.spans(project_id, parent)
                if span is not None:
                    found[(str(parent.trace_id), span_id)] = span
        return found

    def _viewer(self, request, scope):
        if str(scope.project_id) != str(self.project.id):
            return None
        return self.viewer

    def _memo(self, spans):
        return control_plane._MemoAuthority(
            LiveSession(
                span_reader=lambda project_id, parent: spans.get(
                    (str(parent.trace_id), parent.span_id)
                )
            )
        )


def view_request(api):
    return SimpleNamespace(
        organization=api.project.organization, workspace=api.project.workspace
    )


def read_target(api, trace):
    project = api.project
    scope = Scope(
        str(project.organization_id), str(project.workspace_id), str(project.id)
    )
    return ReadTarget(scope, Parent(_trace_key(trace), f01.SPAN))


def authorized(api, reader, trace):
    """The occurrence ids the reader authorizes on the test span of
    ``trace``."""
    page = reader.list_authorized(
        view_request(api), (read_target(api, trace),), per_parent_limit=64
    )
    return sorted(status.reference["occurrence_id"] for status in page)


def trace_detail(api, reader, trace=f01.TRACE):
    """The test span of ``trace`` as the trace detail serves it."""
    observation = {"trace": trace, "id": f01.SPAN}
    result = {
        "trace": {"project": str(api.project.id), "id": trace},
        "observation_spans": [{"observation_span": observation, "children": []}],
    }
    enrich_trace_detail(request=view_request(api), result=result, reader=reader)
    return observation


def voice_detail(api, reader, trace=f01.TRACE):
    """The call on ``trace`` as the voice-call detail serves it."""
    result = {
        "project_id": str(api.project.id),
        "observation_span": [{"trace_id": trace, "id": f01.SPAN}],
    }
    enrich_voice_detail(request=view_request(api), result=result, reader=reader)
    return result


def voice_page(api, reader, trace=f01.TRACE):
    """The root span of the call on ``trace`` as the voice-call list serves
    it."""
    root = {"id": f01.SPAN}
    enrich_voice_page(
        request=view_request(api),
        project_id=str(api.project.id),
        entries=[
            {
                "project_id": str(api.project.id),
                "trace_id": trace,
                "observation_span": [root],
            }
        ],
        reader=reader,
    )
    return root


def occurrence_ids(observation):
    return [item["reference"]["occurrence_id"] for item in observation["attachments"]]


def test_the_trace_detail_reads_through_the_gated_reader():
    from tracer.views.trace import TraceView

    assert type(TraceView.attachment_reader) is control_plane.ControlPlaneReader


def test_a_withheld_trace_detail_carries_no_attachments(api, gate):
    _, body, _, _ = f01.ready_occurrence(api, purpose="conversation_recording")
    reader = Reader(api, f01.span_double(api.state))
    assert occurrence_ids(trace_detail(api, reader)) == [body["occurrence_id"]]

    gate.withheld = True
    assert "attachments" not in trace_detail(api, reader)
    assert authorized(api, reader, f01.TRACE) == []


def test_a_withheld_call_carries_no_attachments_on_the_voice_views(api, gate):
    _, body, _, _ = f01.ready_occurrence(api, purpose="conversation_recording")
    reader = Reader(api, f01.span_double(api.state))
    detail = voice_detail(api, reader)
    assert occurrence_ids(detail["observation_span"][0]) == [body["occurrence_id"]]
    assert detail["recording_attachment"]["occurrence_id"] == body["occurrence_id"]
    assert occurrence_ids(voice_page(api, reader)) == [body["occurrence_id"]]

    gate.withheld = True
    detail = voice_detail(api, reader)
    assert "attachments" not in detail["observation_span"][0]
    assert "recording_attachment" not in detail
    assert "attachments" not in voice_page(api, reader)


def test_a_copy_of_a_withheld_recording_is_withheld_on_the_views(
    api, gate, monkeypatch
):
    spans = on_two_traces(api, monkeypatch)
    _, body, _, _ = f01.ready_occurrence(api, purpose="conversation_recording")
    copy_id = copied(api, body["occurrence_id"])
    reader = Reader(api, spans)
    copy = read_target(api, OTHER_TRACE)
    assert authorized(api, reader, OTHER_TRACE) == [copy_id]
    assert reader.standalone_recording(view_request(api), copy, copy_id) is not None
    detail = voice_detail(api, reader, OTHER_TRACE)
    assert detail["recording_attachment"]["occurrence_id"] == copy_id

    # The copy's own trace links no call; its original's is withheld.
    gate.withheld = True
    assert authorized(api, reader, OTHER_TRACE) == []
    assert reader.standalone_recording(view_request(api), copy, copy_id) is None
    assert "attachments" not in trace_detail(api, reader, OTHER_TRACE)
    detail = voice_detail(api, reader, OTHER_TRACE)
    assert "attachments" not in detail["observation_span"][0]
    assert "recording_attachment" not in detail
    assert "attachments" not in voice_page(api, reader, OTHER_TRACE)


def test_a_recording_a_segment_of_which_is_on_a_withheld_trace_serves_no_manifest(
    api, gate, monkeypatch
):
    spans = on_two_traces(api, monkeypatch)
    # The recording is on a trace that links no call; a copy of one of its
    # segments is on a trace that does.
    gate.link(f01.TRACE, links=False)
    gate.link(OTHER_TRACE)
    path = stored_manifest(api)
    manifest = f01.ok(read_manifest(api, path), 200, "RecordingManifest")
    recording_id = manifest["recording_id"]
    segments = [segment["occurrence_id"] for segment in manifest["segments"]]
    copied_segment, other_segment = segments
    copied(api, copied_segment)
    reader = Reader(api, spans)
    request = view_request(api)
    original = read_target(api, f01.TRACE)
    served = reader.recording_manifest(request, original, recording_id)
    assert served is not None and len(served["segments"]) == 2
    assert authorized(api, reader, f01.TRACE) == sorted(segments)

    gate.withheld = True
    assert reader.recording_manifest(request, original, recording_id) is None
    f01.assert_error(read_manifest(api, path), 404, "not_found")
    assert authorized(api, reader, f01.TRACE) == [other_segment]


@pytest.mark.parametrize("failure", ["lookup", "read"])
def test_the_views_carry_no_attachments_where_the_gate_cannot_decide(
    api, gate, failure
):
    _, body, _, _ = f01.ready_occurrence(api, purpose="conversation_recording")
    reader = Reader(api, f01.span_double(api.state))
    assert authorized(api, reader, f01.TRACE) == [body["occurrence_id"]]

    if failure == "lookup":
        gate.lookup_error = OperationalError("lookup unavailable")
    else:
        gate.read_error = NetworkError("trace store unavailable")
    assert "attachments" not in trace_detail(api, reader)
    detail = voice_detail(api, reader)
    assert "attachments" not in detail["observation_span"][0]
    assert "recording_attachment" not in detail
    assert "attachments" not in voice_page(api, reader)


def test_more_traces_than_one_decision_reads_are_withheld(api, gate, monkeypatch):
    spans = on_two_traces(api, monkeypatch)
    _, body, _, _ = f01.ready_occurrence(api)
    copy_id = copied(api, body["occurrence_id"])
    reader = Reader(api, spans)
    assert authorized(api, reader, f01.TRACE) == [body["occurrence_id"]]
    assert listed(api, OTHER_TRACE) == [copy_id]

    # The attachment is on two traces, neither withheld: one decision reads
    # only one.
    monkeypatch.setattr(recording_gate, "MAX_GATED_TRACES", 1)
    assert authorized(api, reader, f01.TRACE) == []
    assert authorized(api, reader, OTHER_TRACE) == []
    assert listed(api) == []
    assert listed(api, OTHER_TRACE) == []


def test_more_attachment_traces_than_one_batch_reads_withhold_the_batch(
    api, gate, monkeypatch
):
    first = f01.ready_occurrence(api)[1]["occurrence_id"]
    second = f01.ready_occurrence(api)[1]["occurrence_id"]
    reader = Reader(api, f01.span_double(api.state))
    assert authorized(api, reader, f01.TRACE) == sorted([first, second])
    assert sorted(listed(api)) == sorted([first, second])

    # Two (attachment, trace) pairs, one more than a batch reads.
    monkeypatch.setattr(recording_gate, "MAX_ATTACHMENT_TRACES", 1)
    assert authorized(api, reader, f01.TRACE) == []
    assert listed(api) == []


# --- A call id that names no call of the organization ------------------------


@pytest.fixture(params=["random", "other-org"])
def stray_link(api, monkeypatch, request):
    """The trace store, where the test trace's span names a call id that names
    no call of the organization once ``names`` is set: a random id, or the id
    of a call of another organization.

    The organization has no simulation call, and no Postgres trace row of the
    trace links one. Only the trace store read is stood in for: the lookups
    and the verdict are the gate's own. ``attributes()`` are the span's.
    """
    call_id = (
        str(request.getfixturevalue("other_org_call").id)
        if request.param == "other-org"
        else str(uuid.uuid4())
    )
    state = SimpleNamespace(names=False)

    def attributes():
        found = {"call.status": "ended"}
        if state.names:
            found[SIMULATION_MARK_KEY] = call_id
        return found

    def read(sql, params, settings, timeout_ms):
        # One span on every trace asked, the empty sentinel pair aside.
        answer = evidence_execute_for(
            {
                trace: [(attributes(), "{}")]
                for _, trace in params["ev_pairs"]
                if trace
            }
        )
        return answer(sql, params, settings, timeout_ms)

    monkeypatch.setattr(recording_gate, "execute_evidence", read)
    state.attributes = attributes
    return state


def trace_detail_withholds(api, attributes):
    """Whether the trace detail serves a trace whose one span holds
    ``attributes`` without recordings: its gate, built as it builds it."""
    gate = PageRecordingGate(
        api.project.organization, [attributes], span_metadata=[None]
    )
    return gate.withholds_any


def test_a_call_id_that_names_no_call_is_withheld_as_the_trace_detail_does(
    api, stray_link
):
    _, body, _, row = f01.ready_occurrence(api, purpose="conversation_recording")
    assert preview(api, row.client_id).status_code == 200
    path = stored_manifest(api)
    handle = media_handle(api)
    gateway_path = resolved(api, body["occurrence_id"], handle)["gateway_path"]
    reader = Reader(api, f01.span_double(api.state))
    assert not recording_visibility.organization_has_calls(api.project.organization)
    assert not trace_detail_withholds(api, stray_link.attributes())
    assert body["occurrence_id"] in listed(api)
    assert body["occurrence_id"] in authorized(api, reader, f01.TRACE)
    assert f01.gateway(api, gateway_path, method="head").status_code == 200

    stray_link.names = True
    assert trace_detail_withholds(api, stray_link.attributes())
    assert listed(api) == []
    f01.assert_error(preview(api, row.client_id), 404, "not_found")
    f01.assert_error(read_manifest(api, path), 404, "not_found")
    grants = AttachmentPlaybackGrant.objects.count()
    assert resolved(api, body["occurrence_id"], handle)["status"] == "not_found"
    assert AttachmentPlaybackGrant.objects.count() == grants
    assert f01.gateway(api, gateway_path).status_code == 404
    assert authorized(api, reader, f01.TRACE) == []
    assert "attachments" not in trace_detail(api, reader)
    detail = voice_detail(api, reader)
    assert "attachments" not in detail["observation_span"][0]
    assert "recording_attachment" not in detail
    assert "attachments" not in voice_page(api, reader)
