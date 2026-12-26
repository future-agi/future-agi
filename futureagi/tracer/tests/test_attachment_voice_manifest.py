"""Voice projection through real upload, validation, manifest and binding services.

PostgreSQL components with the existing explicit ClickHouse/session, immutable
storage and in-process probe doubles. Not native storage or browser evidence.
"""

import io
import uuid
import wave
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from tracer.models.attachment import (
    AttachmentOccurrence,
    AttachmentOutbox,
    AttachmentState,
)
from tracer.services.attachments import (
    control_plane,
    manifests,
    uploads,
    validation,
    wire,
)
from tracer.services.attachments.contract import AttachmentError
from tracer.services.attachments.probe import probe
from tracer.services.attachments.view_enrichment import enrich_voice_detail
from tracer.tests import test_attachment_control_plane as components
from tracer.tests import test_attachment_core as core

setup = components.setup
unlimited_retention = components.unlimited_retention
pytestmark = [pytest.mark.django_db, pytest.mark.unit]


def _segment_bytes(duration_ms):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b"\x00\x01" * (16 * duration_ms))
    return stream.getvalue()


def _recording(
    setup,
    user,
    monkeypatch,
    durations,
    *,
    reject_last=False,
    leave_last_unbound=False,
    observe=None,
):
    scope, _ = setup
    scope.record_audio, scope.policy_version = True, scope.policy_version + 1
    scope.save(update_fields=["record_audio", "policy_version"])
    session, _ = core.session(setup)
    recording_id = str(uuid.uuid4())
    rows, segments, start = [], [], 0

    def component_probe(path):
        # Match the sandbox contract: parser rejection is terminal, an unavailable
        # sandbox is retryable. Keep actual recognition of corrupt bytes.
        try:
            return probe(path)
        except ValueError:
            raise AttachmentError("validation_rejected", 422) from None

    monkeypatch.setattr(validation, "sandbox_probe", component_probe)
    for index, duration in enumerate(durations):
        data = _segment_bytes(duration)
        corrupt = reject_last and index == len(durations) - 1
        if corrupt:
            data = (
                b"BAD!" + data[4:]
            )  # Keep the full segment length; corrupt its header.
        upload, token, _, _ = core.initialized(
            setup,
            current=session,
            recording_id=recording_id,
            segment_index=index,
            purpose="conversation_recording",
            declared_bytes=len(data),
            # Client identity order must not define the playback timeline.
            occurrence_id=str(uuid.UUID(int=len(durations) - index)),
        )
        store = core.ImmutableStore()
        uploads.transfer(
            token,
            scope_id=scope.id,
            upload_id=upload.id,
            chunks=(
                data[offset : offset + uploads.CHUNK_BYTES]
                for offset in range(0, len(data), uploads.CHUNK_BYTES)
            ),
            storage=store,
        )
        uploads.complete(token, scope_id=scope.id, upload_id=upload.id)
        # Manifest publication may race asynchronous validation. Leave the bad
        # segment VALIDATING until after finalization, then let the real validator
        # reject it; never mutate immutable identities or force READY -> REJECTED.
        if not corrupt:
            validation.validate(upload.id, scope_id=scope.id, storage=store)
        upload.refresh_from_db()
        assert upload.state == (
            AttachmentState.VALIDATING if corrupt else AttachmentState.READY
        )
        row = AttachmentOccurrence.objects.select_related("attachment", "scope").get(
            pk=upload.occurrence_id
        )
        rows.append(row)
        segments.append(
            {
                "occurrence_id": str(row.client_id),
                "index": index,
                "start_ms": start,
                "duration_ms": duration,
            }
        )
        start += duration
    body = {
        "schema_version": 1,
        "recording_id": recording_id,
        "timebase": "session_relative_ms",
        "sample_format": "s16le",
        "sample_rate_hz": 16000,
        "channels": 1,
        "codec": "pcm",
        "container": "wav",
        "layout": "mixed",
        "tracks": [
            {
                "track_id": str(uuid.uuid4()),
                "channels": [0],
                "direction": "mixed",
                "role": "mixed",
            }
        ],
        "segments": segments,
        "gaps": [],
        "playout": [],
        "capture_complete": False,
        "duration_ms": start,
    }
    wire.validate("RecordingManifest", body)
    manifests.put_manifest(
        token, scope_id=scope.id, recording_id=recording_id, body=body, key="prefix"
    )
    spans = components.Spans()
    # Actual SDK recording segments bind from their authenticated parent, even
    # when the native span does not carry fi.attachments references.
    spans.put(scope.project_id, components.span_for(rows[0], refs=[]))
    with monkeypatch.context() as binding:
        if leave_last_unbound:
            binding.setattr(control_plane, "PER_SCOPE_TICK_CAP", len(rows) - 1)
        assert control_plane.reconcile_tick(span_reader=spans)["bound"] == len(
            rows
        ) - int(leave_last_unbound)
    if leave_last_unbound:
        rows[-1].refresh_from_db()
        assert rows[-1].bound_at is None
    reader = components.Reader(components.viewer_for(scope, user), spans)
    request = SimpleNamespace(
        organization=scope.organization, workspace=scope.workspace
    )

    def detail():
        result = {
            "project_id": str(scope.project_id),
            "observation_span": [
                {"trace_id": str(rows[0].trace_id), "id": rows[0].span_id}
            ],
        }
        enrich_voice_detail(request=request, result=result, reader=reader)
        return result

    # Fully uploaded and bound segments alone cannot imply SDK finalization.
    prefix = detail()
    if observe is not None:
        observe("prefix", reader, rows)
    incomplete = prefix["recording_attachment"]
    assert all(
        not item["capture_complete"]
        for item in prefix["observation_span"][0]["attachments"]
    )
    if reject_last:
        assert incomplete["state"] in ("waiting", "validating")
    else:
        assert incomplete["state"] == "waiting"
    assert "manifest" not in incomplete
    body = {**body, "capture_complete": True}
    wire.validate("RecordingManifest", body)
    recording = manifests.put_manifest(
        token, scope_id=scope.id, recording_id=recording_id, body=body, key="final"
    )
    assert recording.capture_complete is True
    # Existing aggregate state is not updated by put_manifest or validation;
    # readiness must still come from the final manifest AND every authorized row.
    assert recording.state == AttachmentState.PENDING
    if reject_last:
        assert detail()["recording_attachment"]["state"] == "validating"
        event = AttachmentOutbox.objects.get(upload=upload, event="validate")
        assert validation.consume_validation(event.pk, storage=store)
        upload.refresh_from_db()
        assert upload.state == AttachmentState.REJECTED
    if leave_last_unbound:
        incomplete = detail()["recording_attachment"]
        assert incomplete["state"] != "ready" and "manifest" not in incomplete
        assert control_plane.reconcile_tick(span_reader=spans)["bound"] == 1
        assert detail()["recording_attachment"]["state"] == "ready"
    if observe is not None:
        observe("final", reader, rows)
    return body, rows, detail


@pytest.mark.parametrize("durations", [(30000, 6467), (30000, 30000, 6467)])
def test_completed_multisegment_recording_projects_the_full_validated_timeline(
    setup, user, monkeypatch, durations
):
    body, rows, detail = _recording(setup, user, monkeypatch, durations)
    result = detail()
    projection = result["recording_attachment"]
    assert projection == {
        "occurrence_id": str(rows[0].client_id),
        "parent": {"trace_id": str(rows[0].trace_id), "span_id": rows[0].span_id},
        "state": "ready",
        "manifest": body,
    }
    assert projection["manifest"]["duration_ms"] == sum(durations)
    assert len(projection["manifest"]["segments"]) == len(durations)
    assert [s["start_ms"] for s in body["segments"]] == [
        sum(durations[:i]) for i in range(len(durations))
    ]
    assert body["tracks"][0]["direction"] == "mixed"
    assert (body["codec"], body["container"], body["sample_rate_hz"]) == (
        "pcm",
        "wav",
        16000,
    )
    assert len(result["observation_span"][0]["attachments"]) == len(durations)


@pytest.mark.parametrize(
    "fence",
    [
        "deleted",
        "expired",
        "policy",
        "generation",
        "unbound",
        "blob_deleted",
        "rejected",
    ],
)
def test_authority_fences_prevent_a_complete_voice_projection(
    setup, user, monkeypatch, fence
):
    _, rows, detail = _recording(
        setup,
        user,
        monkeypatch,
        (30000, 6467),
        reject_last=fence == "rejected",
        leave_last_unbound=fence == "unbound",
    )
    if fence == "unbound":
        return  # Exercised before the final immutable bind in _recording.
    if fence == "rejected":
        projection = detail()["recording_attachment"]
        assert projection["state"] != "ready"
        assert "manifest" not in projection
        return
    assert detail()["recording_attachment"]["state"] == "ready"
    if fence in ("policy", "generation"):
        # These are scope-wide authorities; per-occurrence snapshots are
        # immutable. Invalidate through the live authority, not an illegal row edit.
        scope, _ = setup
        field = "policy_version" if fence == "policy" else "deletion_generation"
        setattr(scope, field, getattr(scope, field) + 1)
        scope.save(update_fields=[field])
        assert "recording_attachment" not in detail()
        return
    row = rows[1]
    if fence == "deleted":
        row.deleted_at = timezone.now()
    elif fence == "expired":
        row.expires_at = timezone.now() - timedelta(seconds=1)
    elif fence == "blob_deleted":
        row.attachment.deleted_at = timezone.now()
        row.attachment.save(update_fields=["deleted_at"])
    # Change only this fence; binding populated source authority after row load.
    changed = {
        "deleted": "deleted_at",
        "expired": "expires_at",
    }.get(fence)
    if changed:
        row.save(update_fields=[changed])
    projection = detail()["recording_attachment"]
    assert projection["state"] != "ready"
    assert "manifest" not in projection


def test_metadata_page_cannot_prove_recording_uniqueness(setup, user, monkeypatch):
    scope, _ = setup
    scope.record_audio, scope.policy_version = True, scope.policy_version + 1
    scope.save(update_fields=["record_audio", "policy_version"])
    spans = components.Spans()
    reader = components.Reader(components.viewer_for(scope, user), spans)
    request = SimpleNamespace(
        organization=scope.organization, workspace=scope.workspace
    )
    monkeypatch.setattr(control_plane, "MAX_READ_ROWS", 1)
    for count in (1, 2):
        row = components.occurrence(
            setup, monkeypatch, purpose="conversation_recording"
        )
        if count == 1:
            spans.put(scope.project_id, components.span_for(row, refs=[]))
        assert control_plane.reconcile_tick(span_reader=spans)["bound"] == 1
        result = {
            "project_id": str(scope.project_id),
            "observation_span": [{"trace_id": str(row.trace_id), "id": row.span_id}],
        }
        enrich_voice_detail(request=request, result=result, reader=reader)
        assert len(result["observation_span"][0]["attachments"]) == 1
        if count == 1:
            assert result["recording_attachment"]["state"] == "ready"
        else:
            assert result["recording_attachment"] == {"state": "rejected"}

    # A failed read of the alternative is not proof it doesn't exist.
    calls = 0

    def unavailable_on_rescan(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("reader unavailable")
        return spans(*args, **kwargs)

    reader.span_reader = unavailable_on_rescan
    enrich_voice_detail(request=request, result=result, reader=reader)
    assert calls == 2 and result["recording_attachment"] == {"state": "rejected"}

    # A known, revoked alternative grants no recording selection and does not
    # suppress the authorized candidate. Each upload has its own capture session.
    first, second = AttachmentOccurrence.objects.filter(scope=scope).order_by("id")
    type(second.capture_session).objects.filter(pk=second.capture_session_id).update(
        revoked_at=timezone.now()
    )
    reader.span_reader = spans
    enrich_voice_detail(request=request, result=result, reader=reader)
    assert result["recording_attachment"]["state"] == "ready"
    assert result["recording_attachment"]["occurrence_id"] == str(first.client_id)


def test_second_recording_past_the_display_window_still_rejects(
    setup, user, monkeypatch
):
    """A call longer than the display window plays only while the whole call
    has one recording; a second one on a span past the window still counts."""
    from tracer.services.attachments.reads import MAX_PARENTS

    scope, _ = setup
    scope.record_audio, scope.policy_version = True, scope.policy_version + 1
    scope.save(update_fields=["record_audio", "policy_version"])
    spans = components.Spans()
    reader = components.Reader(components.viewer_for(scope, user), spans)
    request = SimpleNamespace(
        organization=scope.organization, workspace=scope.workspace
    )
    first = components.occurrence(setup, monkeypatch, purpose="conversation_recording")
    spans.put(scope.project_id, components.span_for(first, refs=[]))
    assert control_plane.reconcile_tick(span_reader=spans)["bound"] == 1
    window = [{"trace_id": str(first.trace_id), "id": first.span_id}] + [
        {"trace_id": str(first.trace_id), "id": f"{i + 1:016x}"}
        for i in range(MAX_PARENTS)
    ]

    def detail():
        result = {"project_id": str(scope.project_id), "observation_span": window}
        enrich_voice_detail(request=request, result=result, reader=reader)
        return result["recording_attachment"]

    assert detail()["state"] == "ready"

    far_span = f"{MAX_PARENTS * 2:016x}"
    current, _ = core.session(setup)
    second = components.occurrence(
        setup,
        monkeypatch,
        current=current,
        association={
            "capture_session_id": str(current.client_id),
            "correlation_nonce": str(current.correlation_nonce),
            "parent": {"trace_id": core.TRACE, "span_id": far_span},
        },
        purpose="conversation_recording",
    )
    assert second.span_id == far_span and second.trace_id == first.trace_id
    spans.put(scope.project_id, components.span_for(second, refs=[]))
    assert control_plane.reconcile_tick(span_reader=spans)["bound"] == 1
    assert detail() == {"state": "rejected"}


def test_long_recording_stays_playable_when_metadata_page_is_short(
    setup, user, monkeypatch
):
    body, _, detail = _recording(setup, user, monkeypatch, (1000, 1500))
    monkeypatch.setattr(control_plane, "MAX_READ_ROWS", 1)
    result = detail()
    assert len(result["observation_span"][0]["attachments"]) == 1
    assert result["recording_attachment"]["state"] == "ready"
    assert result["recording_attachment"]["manifest"] == body


def test_trace_preview_of_nonanchor_segment_requires_the_entire_finalized_recording(
    setup, user, monkeypatch
):
    import json

    from rest_framework.test import APIRequestFactory

    from tracer.views import attachments as views

    scope, _ = setup
    monkeypatch.setattr(control_plane, "MAX_READ_ROWS", 1)

    def observe(stage, reader, rows):
        selected = rows[1]
        monkeypatch.setattr(
            views.RecordingPreviewView,
            "viewer",
            lambda self, request, project_id: reader.viewer,
        )
        monkeypatch.setattr(
            views,
            "authority",
            lambda: reader._authority(
                reader.viewer, {selected.span_id}, trace_ids={selected.trace_id}
            ),
        )

        def preview():
            request = APIRequestFactory().get(
                "/recording-preview",
                {"trace_id": str(selected.trace_id), "span_id": selected.span_id},
            )
            reply = views.RecordingPreviewView.as_view()(
                request,
                project_id=str(scope.project_id),
                occurrence_id=str(selected.client_id),
            )
            assert reply.status_code == 200
            return json.loads(reply.content)

        if stage == "prefix":
            projection = preview()
            assert projection["state"] == "waiting" and "manifest" not in projection
        else:
            projection = preview()
            assert projection["occurrence_id"] == str(rows[0].client_id)
            assert projection["state"] == "ready"
            assert [s["occurrence_id"] for s in projection["manifest"]["segments"]] == [
                str(row.client_id) for row in rows
            ]
            # Outside the one-item discovery page and not the selected segment.
            last = rows[-1]
            last.deleted_at = timezone.now()
            last.save(update_fields=["deleted_at"])
            refused = preview()
            assert refused["state"] != "ready" and "manifest" not in refused

    _recording(setup, user, monkeypatch, (1000, 1500, 1000), observe=observe)
