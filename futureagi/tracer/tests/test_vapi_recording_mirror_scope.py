"""DB tests for organization and verified call-id scoping in Vapi URL mirroring."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from accounts.models.organization import Organization
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
from simulate.models.test_execution import TestExecution as SimTestExecution
from tracer.utils import observability_provider as op
from tracer.utils.vapi_recording import VapiRecordingService

pytestmark = pytest.mark.django_db

MONO_S3 = "https://fi-customer-data.s3.amazonaws.com/vapi/mono.mp3"
STEREO_S3 = "https://fi-customer-data.s3.amazonaws.com/vapi/stereo.mp3"
RAW_MONO = "https://storage.vapi.ai/raw-mono.mp3"
RAW_STEREO = "https://storage.vapi.ai/raw-stereo.mp3"


def _make_org(prefix: str) -> Organization:
    return Organization.objects.create(name=f"{prefix}-{uuid.uuid4().hex[:8]}")


def _make_call_execution(
    org: Organization,
    *,
    service_provider_call_id: str | None,
    provider_call_data: dict | None,
    recording_url: str | None = None,
    stereo_recording_url: str | None = None,
) -> CallExecution:
    suffix = uuid.uuid4().hex[:8]
    scenario = Scenarios.objects.create(
        name=f"Scenario {suffix}",
        source="test",
        organization=org,
    )
    run_test = RunTest.objects.create(
        name=f"Run {suffix}",
        organization=org,
    )
    test_execution = SimTestExecution.objects.create(
        run_test=run_test,
        status=SimTestExecution.ExecutionStatus.COMPLETED,
    )
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id=service_provider_call_id,
        provider_call_data=provider_call_data,
        recording_url=recording_url,
        stereo_recording_url=stereo_recording_url,
    )


def _make_snapshot(
    call: CallExecution,
    *,
    service_provider_call_id: str | None,
    provider_call_data: dict | None,
    recording_url: str | None = None,
    stereo_recording_url: str | None = None,
) -> CallExecutionSnapshot:
    return CallExecutionSnapshot.objects.create(
        call_execution=call,
        rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
        service_provider_call_id=service_provider_call_id,
        provider_call_data=provider_call_data,
        recording_url=recording_url,
        stereo_recording_url=stereo_recording_url,
    )


def test_mirror_updates_only_matching_organization_call_and_snapshot():
    org_a = _make_org("org-a")
    org_b = _make_org("org-b")
    shared_call_id = "vapi-call-shared"
    verified_payload = {"vapi": {"id": shared_call_id}}

    call_a = _make_call_execution(
        org_a,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )
    snap_a = _make_snapshot(
        call_a,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )
    call_b = _make_call_execution(
        org_b,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )
    snap_b = _make_snapshot(
        call_b,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )

    VapiRecordingService.mirror_s3_url_to_consumer_fields(
        attrs={},
        call_id=shared_call_id,
        s3_url_by_url_type={"mono_combined": MONO_S3, "stereo": STEREO_S3},
        organization_id=org_a.id,
    )

    call_a.refresh_from_db()
    snap_a.refresh_from_db()
    call_b.refresh_from_db()
    snap_b.refresh_from_db()

    assert call_a.recording_url == MONO_S3
    assert call_a.stereo_recording_url == STEREO_S3
    assert snap_a.recording_url == MONO_S3
    assert snap_a.stereo_recording_url == STEREO_S3
    assert call_b.recording_url is None
    assert call_b.stereo_recording_url is None
    assert snap_b.recording_url is None
    assert snap_b.stereo_recording_url is None


def test_mirror_never_writes_to_other_organization_when_own_org_has_no_match():
    org_a = _make_org("org-a")
    org_b = _make_org("org-b")
    shared_call_id = "vapi-call-other-org"
    verified_payload = {"vapi": {"id": shared_call_id}}

    call_b = _make_call_execution(
        org_b,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )
    snap_b = _make_snapshot(
        call_b,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )

    VapiRecordingService.mirror_s3_url_to_consumer_fields(
        attrs={},
        call_id=shared_call_id,
        s3_url_by_url_type={"mono_combined": MONO_S3, "stereo": STEREO_S3},
        organization_id=org_a.id,
    )

    call_b.refresh_from_db()
    snap_b.refresh_from_db()

    assert call_b.recording_url is None
    assert call_b.stereo_recording_url is None
    assert snap_b.recording_url is None
    assert snap_b.stereo_recording_url is None


@pytest.mark.parametrize("organization_id", [None, "", "   ", "not-a-uuid"])
def test_mirror_skips_db_when_organization_id_invalid(organization_id):
    org = _make_org("org-missing")
    call_id = "vapi-call-missing-org"
    verified_payload = {"vapi": {"id": call_id}}

    call = _make_call_execution(
        org,
        service_provider_call_id=call_id,
        provider_call_data=verified_payload,
    )
    snap = _make_snapshot(
        call,
        service_provider_call_id=call_id,
        provider_call_data=verified_payload,
    )

    out = VapiRecordingService.mirror_s3_url_to_consumer_fields(
        attrs={},
        call_id=call_id,
        s3_url_by_url_type={"mono_combined": MONO_S3, "stereo": STEREO_S3},
        organization_id=organization_id,
    )

    call.refresh_from_db()
    snap.refresh_from_db()

    assert out["recording_url"] == MONO_S3
    assert out["stereo_recording_url"] == STEREO_S3
    assert call.recording_url is None
    assert call.stereo_recording_url is None
    assert snap.recording_url is None
    assert snap.stereo_recording_url is None


@pytest.mark.parametrize(
    ("service_provider_call_id", "provider_call_data"),
    [
        pytest.param("vapi-call-1", None, id="missing-provider-data"),
        pytest.param("vapi-call-1", {}, id="empty-provider-data"),
        pytest.param(
            "vapi-call-1",
            {"livekit": {"room_name": "vapi-call-1"}},
            id="other-provider",
        ),
        pytest.param(
            "vapi-call-1",
            {"vapi": {"id": "vapi-call-other"}},
            id="mismatched-vapi-id",
        ),
        pytest.param(
            "vapi-call-other",
            {"vapi": {"id": "vapi-call-1"}},
            id="different-service-provider-call-id",
        ),
    ],
)
def test_mirror_never_writes_to_call_execution_without_verified_call_id(
    service_provider_call_id,
    provider_call_data,
):
    org = _make_org("org-unverified-call")
    call = _make_call_execution(
        org,
        service_provider_call_id=service_provider_call_id,
        provider_call_data=provider_call_data,
    )

    VapiRecordingService.mirror_s3_url_to_consumer_fields(
        attrs={},
        call_id="vapi-call-1",
        s3_url_by_url_type={"mono_combined": MONO_S3, "stereo": STEREO_S3},
        organization_id=org.id,
    )

    call.refresh_from_db()
    assert call.recording_url is None
    assert call.stereo_recording_url is None


@pytest.mark.parametrize(
    ("service_provider_call_id", "provider_call_data"),
    [
        pytest.param("vapi-call-1", None, id="missing-provider-data"),
        pytest.param("vapi-call-1", {}, id="empty-provider-data"),
        pytest.param(
            "vapi-call-1",
            {"livekit": {"room_name": "vapi-call-1"}},
            id="other-provider",
        ),
        pytest.param(
            "vapi-call-1",
            {"vapi": {"id": "vapi-call-other"}},
            id="mismatched-vapi-id",
        ),
        pytest.param(
            "vapi-call-other",
            {"vapi": {"id": "vapi-call-1"}},
            id="different-service-provider-call-id",
        ),
    ],
)
def test_mirror_never_writes_to_snapshot_without_verified_call_id(
    service_provider_call_id,
    provider_call_data,
):
    org = _make_org("org-unverified-snap")
    parent_call = _make_call_execution(
        org,
        service_provider_call_id="unrelated-parent-call",
        provider_call_data={"vapi": {"id": "unrelated-parent-call"}},
    )
    snap = _make_snapshot(
        parent_call,
        service_provider_call_id=service_provider_call_id,
        provider_call_data=provider_call_data,
    )

    VapiRecordingService.mirror_s3_url_to_consumer_fields(
        attrs={},
        call_id="vapi-call-1",
        s3_url_by_url_type={"mono_combined": MONO_S3, "stereo": STEREO_S3},
        organization_id=org.id,
    )

    snap.refresh_from_db()
    assert snap.recording_url is None
    assert snap.stereo_recording_url is None


def test_mirror_updates_verified_row_even_when_newer_unverified_row_shares_call_id():
    org = _make_org("org-mixed")
    call_id = "vapi-call-mixed"

    verified_call = _make_call_execution(
        org,
        service_provider_call_id=call_id,
        provider_call_data={"vapi": {"id": call_id}},
    )
    unverified_call = _make_call_execution(
        org,
        service_provider_call_id=call_id,
        provider_call_data={"vapi": {"id": "different-call-id"}},
    )

    VapiRecordingService.mirror_s3_url_to_consumer_fields(
        attrs={},
        call_id=call_id,
        s3_url_by_url_type={"mono_combined": MONO_S3},
        organization_id=org.id,
    )

    verified_call.refresh_from_db()
    unverified_call.refresh_from_db()

    assert verified_call.recording_url == MONO_S3
    assert unverified_call.recording_url is None


def test_process_and_store_logs_scopes_vapi_mirror_to_provider_org(monkeypatch):
    org_a = _make_org("org-poll-a")
    org_b = _make_org("org-poll-b")
    shared_call_id = "vapi-call-poll"
    verified_payload = {"vapi": {"id": shared_call_id}}

    call_a = _make_call_execution(
        org_a,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )
    call_b = _make_call_execution(
        org_b,
        service_provider_call_id=shared_call_id,
        provider_call_data=verified_payload,
    )

    def _fake_convert(*, audio_url, **_kwargs):
        mapping = {RAW_MONO: MONO_S3, RAW_STEREO: STEREO_S3}
        if audio_url in mapping:
            return mapping[audio_url], 1024
        return audio_url, 0

    monkeypatch.setattr(op, "_pii_redaction_enabled", lambda _project: False)
    monkeypatch.setattr("tracer.utils.vapi._extract_call_logs", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "tracer.utils.vapi.convert_audio_url_to_s3_sync",
        _fake_convert,
    )
    monkeypatch.setattr(op, "_create_observation_span", lambda *_args: Mock())
    monkeypatch.setattr(op, "_export_provider_call_to_collector", lambda *_args: 1)
    monkeypatch.setattr(op, "emit_span_ingestion_usage", lambda **_kwargs: None)

    project_b = SimpleNamespace(id=uuid.uuid4(), organization_id=org_b.id)
    provider_b = SimpleNamespace(
        id=uuid.uuid4(),
        provider=op.ProviderChoices.VAPI,
        project=project_b,
        organization_id=org_b.id,
    )
    log = {
        "id": shared_call_id,
        "status": "ended",
        "createdAt": "2026-07-17T12:00:00Z",
        "endedAt": "2026-07-17T12:05:00Z",
        "artifact": {
            "recording": {
                "mono": {"combinedUrl": RAW_MONO},
                "stereoUrl": RAW_STEREO,
            }
        },
        "costs": [],
        "messages": [],
        "customer": {},
    }

    outcome = op.process_and_store_logs([log], provider_b, api_key="test-key")
    assert outcome == op.StoreOutcome(stored=1, malformed=0, export_failed=0)

    call_a.refresh_from_db()
    call_b.refresh_from_db()

    assert call_a.recording_url is None
    assert call_a.stereo_recording_url is None
    assert call_b.recording_url == MONO_S3
    assert call_b.stereo_recording_url == STEREO_S3

