"""Attachment reads of a trace the trace and voice views serve without recordings.

Where a span of the trace, or the metadata of its Postgres trace row, links a
simulation call whose run keeps no recordings, every attachment read of the
trace answers as for an occurrence that does not exist: no occurrence in the
list, no recording preview, no manifest, no playback grant and no media byte.
A copy linked to another trace is withheld with its original. The decision is
the recording gate's (``tracer.services.simulation_recordings``); where it
cannot be reached, the reads are withheld too. A run that keeps its recordings
is served as before, and the media-session exchange, which names no
recording, is unchanged.

The trace store read and the verdict on the linked call's run are stood in
for; everything else is the F01 HTTP fixture.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import NetworkError
from django.db import OperationalError

from simulate.utils import recording_visibility
from tracer.models.attachment import AttachmentPlaybackGrant
from tracer.models.trace import Trace
from tracer.services.attachments import recording_gate
from tracer.services.attachments.authority import LiveAuthority
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests import test_attachment_api as f01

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

    The test trace links ``CALL_ID``; ``OTHER_TRACE`` links nothing.
    ``withheld`` is the verdict on the call's run (it keeps no recordings);
    ``lookup_error`` and ``read_error``, when set, are raised by the verdict
    lookup and by the trace store read.
    """
    state = SimpleNamespace(withheld=False, lookup_error=None, read_error=None)
    span = {"call.status": "ended"}
    if request.param == "span":
        span[SIMULATION_MARK_KEY] = CALL_ID
        # An organization a span of which links a call has one.
        monkeypatch.setattr(
            recording_visibility, "organization_has_calls", lambda *a, **k: True
        )
    else:
        Trace.objects.create(
            id=uuid.UUID(f01.TRACE),
            project=api.project,
            name="call",
            metadata={"call_execution_id": CALL_ID},
        )
    spans = {
        _trace_key(f01.TRACE): [span],
        _trace_key(OTHER_TRACE): [{"call.status": "ended"}],
    }

    def read(sql, params, settings):
        if state.read_error is not None:
            raise state.read_error
        return [
            {
                "trace_id": trace_id,
                "attrs_string": attributes,
                "attrs_number": {},
                "attrs_bool": {},
                "attributes_extra": "{}",
                "metadata": "{}",
            }
            for trace_id in params["tids"]
            for attributes in spans.get(str(trace_id), ())
        ]

    def verdict(call_execution_ids, organization, memo=None):
        if state.lookup_error is not None:
            raise state.lookup_error
        ids = set(map(recording_visibility.canonical_call_id, call_execution_ids))
        return {CALL_ID} & ids if state.withheld else set()

    monkeypatch.setattr(recording_gate, "read_trace_spans", read)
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


def test_a_copy_linked_to_another_trace_is_withheld_with_its_original(
    api, gate, monkeypatch
):
    plain = f01.span_double(api.state)

    def spans(project_id, parent):
        # The same retained span on ``OTHER_TRACE`` too.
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

    monkeypatch.setattr(f01.views, "authority", lambda: LiveAuthority(spans))
    _, body, _, _ = f01.ready_occurrence(api)
    linked_id = str(uuid.uuid4())
    link = {
        "source_occurrence_id": body["occurrence_id"],
        "source_parent": {"trace_id": f01.TRACE, "span_id": f01.SPAN},
        "target_parent": {"trace_id": OTHER_TRACE, "span_id": f01.SPAN},
        "occurrence_id": linked_id,
        "policy_version": str(api.scope.policy_version),
        "deletion_generation": api.scope.deletion_generation,
    }
    f01.ok(
        f01.post(
            api,
            f"{f01.base(api)}/occurrences",
            link,
            {**f01.auth(api.token), **f01.key()},
        ),
        201,
        "Occurrence",
    )
    assert listed(api, OTHER_TRACE) == [linked_id]

    gate.withheld = True
    assert listed(api, OTHER_TRACE) == []
    assert listed(api) == []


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
