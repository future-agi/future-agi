"""Insights evidence media enforces project scope across all recording key shapes.

Exercises the real ``InsightEvidenceView`` media endpoint, ``broker.media``,
``evidence.own_storage_in_scope``, ``_rehost_object_key_base``, and real
PostgreSQL call records across:
- Every rehost key shape (simulate Vapi, observability Vapi, Retell, Bland),
- Unrecognised ``call-recordings/`` key shapes,
- Provider call id validation in ``_rehost_object_key_base``, and
- Legacy unscoped Vapi and LiveKit ``call-recordings/<call_id>/<name>`` keys
  resolved through ``CallExecution`` and ``CallExecutionSnapshot``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import RequestFactory

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ee.agenthub.insights import broker, evidence, evidence_store
from ee.agenthub.insights.tests.test_evidence import FakeClickHouse, span
from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import (
    CallExecution,
    CallExecutionSnapshot,
    TestExecution,
)
from simulate.temporal.utils.async_storage import (
    _rehost_object_key,
    _rehost_object_key_base,
)
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.settings.settings import UPLOAD_BUCKET_NAME
from tracer.models.observability_provider import (
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import Project
from tracer.services.simulation_project import ensure_simulation_project
from tracer.views.insights_evidence import InsightEvidenceView

CREATED = datetime(2026, 10, 20, 8, 0, tzinfo=UTC)
WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24
MP3_BYTES = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 24


def _storage_url(object_key: str) -> str:
    return f"https://{UPLOAD_BUCKET_NAME}.s3.amazonaws.com/{object_key}"


def _make_org_project(label: str) -> tuple[Organization, Workspace, Project]:
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{label} Org {suffix}")
    creator = User.objects.create(
        email=f"{label.lower()}-{suffix}@example.test",
        organization=org,
    )
    ws = Workspace.no_workspace_objects.create(
        name=f"{label} WS {suffix}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=creator,
    )
    project = Project.objects.create(
        name=f"{label} Project {suffix}",
        organization=org,
        workspace=ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return org, ws, project


def _make_call_execution(
    org: Organization,
    ws: Workspace,
    *,
    project: Project | None,
    provider: str = ProviderChoices.VAPI.value,
    service_provider_call_id: str | None = None,
    link_via: str = "observability_provider",
) -> tuple[CallExecution, AgentDefinition]:
    suffix = uuid.uuid4().hex[:8]
    obs_provider = None
    production_project = None
    if project is not None and link_via == "observability_provider":
        obs_provider = ObservabilityProvider.objects.create(
            project=project,
            provider=provider,
            enabled=True,
            organization=org,
            workspace=ws,
        )
    elif project is not None and link_via == "production_project":
        production_project = project

    agent = AgentDefinition.objects.create(
        agent_name=f"Voice Agent {suffix}",
        inbound=False,
        description="Voice simulation agent",
        provider=provider,
        organization=org,
        workspace=ws,
        observability_provider=obs_provider,
        production_project=production_project,
    )
    scenario = Scenarios.objects.create(
        name=f"Scenario {suffix}",
        source="Call scenario prompt",
        organization=org,
        workspace=ws,
        agent_definition=agent,
    )
    run_test = RunTest.objects.create(
        name=f"Run {suffix}",
        agent_definition=agent,
        organization=org,
        workspace=ws,
    )
    test_exec = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
    )
    call_exec = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        service_provider_call_id=service_provider_call_id,
    )
    return call_exec, agent


@pytest.fixture
def media_view_harness(settings, tmp_path, monkeypatch):
    """Drive the real ``InsightEvidenceView`` media path with a stubbed reader."""
    settings.INSIGHTS_EVIDENCE_SECRET = "current-secret"
    settings.INSIGHTS_EVIDENCE_SECRET_PREVIOUS = ""
    settings.INSIGHTS_EVIDENCE_STORE = "local"
    settings.INSIGHTS_EVIDENCE_BUCKET = ""
    settings.INSIGHTS_EVIDENCE_CACHE_DIR = str(tmp_path / "cache")
    settings.INSIGHTS_EVIDENCE_CACHE_MAX_BYTES = 2 * 1024**3
    settings.INSIGHTS_EVIDENCE_FETCH_EXTERNAL_MEDIA = False
    cache.clear()
    evidence_store._recent.clear()
    monkeypatch.setattr(evidence_store, "_swept_at", 0.0)
    monkeypatch.setattr(evidence_store, "_arm_sweeper", lambda: None)
    clear_workspace_context()

    read_urls: list[str] = []
    runs: dict[str, SimpleNamespace] = {}
    audio_payload = {"bytes": WAV_BYTES}

    def reader_factory(_max_bytes: int):
        def read_object(url: str) -> bytes:
            read_urls.append(url)
            return audio_payload["bytes"]

        return read_object

    def load_unit(_run, key):
        if key != "17":
            return None
        return SimpleNamespace(pk=int(key), unit_id="T1")

    def run_states(ids):
        return {i: (runs[i].status, False) for i in ids if i in runs}

    monkeypatch.setattr(evidence, "_default_own_storage_reader", reader_factory)
    monkeypatch.setattr(broker, "_load_run", lambda run_id: runs.get(run_id))
    monkeypatch.setattr(broker, "_load_unit", load_unit)
    monkeypatch.setattr(broker, "_snapshot_generation", lambda _run, _row: 0)
    monkeypatch.setattr(broker, "_lookup_ids", lambda _kind, key: [key])
    monkeypatch.setattr(evidence_store, "_run_states", run_states)

    def request_media(
        *,
        project_id: uuid.UUID,
        org_id: uuid.UUID,
        object_key: str,
        payload: bytes = WAV_BYTES,
    ):
        run_id = str(uuid.uuid4())
        audio_payload["bytes"] = payload
        run = SimpleNamespace(
            id=uuid.UUID(run_id),
            organization_id=org_id,
            project_id=project_id,
            unit="traces",
            status="running",
            scope={},
            created_at=CREATED,
        )
        runs[run_id] = run
        url = _storage_url(object_key)
        rows = [
            span(
                "T1",
                "root",
                project_id=str(project_id),
                org_id=str(org_id),
                attrs_string={"conversation.recording.stereo": url},
            )
        ]
        analytics = FakeClickHouse(rows)
        monkeypatch.setattr(broker, "_analytics", lambda: analytics)

        capability = broker.mint(run, ["17"], stage="read", ttl_s=120)
        request = RequestFactory().post(
            "/tracer/internal/insights/evidence/media",
            data=json.dumps({"unit": "17", "media": "m1"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {capability}",
        )
        return InsightEvidenceView.as_view(op="media")(request)

    return SimpleNamespace(request_media=request_media, read_urls=read_urls)


class TestRehostKeyBuilderProviderCallIdValidation:
    @pytest.mark.parametrize(
        "provider_call_id",
        [
            "019bdb58-2210-7116-af45-aff84f8e7616",
            "vapi_call-123",
            "RunCall09_-",
        ],
    )
    def test_accepts_allowed_provider_call_ids_and_keeps_five_segments(
        self, provider_call_id
    ):
        base = _rehost_object_key_base(
            "exec-1", "recording", "proj-1", "vapi", provider_call_id
        )
        key = _rehost_object_key(base, "wav")
        prefix = "call-recordings/proj-1/vapi/exec-1"
        assert key == f"{prefix}/{provider_call_id}-recording.wav"
        assert len(key.split("/")) == evidence._REHOSTED_RECORDING_PARTS

    @pytest.mark.parametrize(
        "bad_id",
        [
            "a/b",
            "../other-project",
            "call.1",
            "call 1",
            "call%2f1",
            "call\n",
            "call\\1",
            "café",
            "",
        ],
    )
    def test_refuses_disallowed_provider_call_ids(self, bad_id):
        with pytest.raises(ValueError, match="provider_call_id"):
            _rehost_object_key_base("exec-1", "recording", "proj-1", "vapi", bad_id)


@pytest.mark.django_db
class TestInsightsEvidenceRecordingKeyScope:
    @pytest.mark.parametrize(
        ("provider", "call_id", "url_type", "provider_call_id", "ext"),
        [
            ("vapi", "exec-1", "recording", "vapi-call-1", "wav"),
            ("vapi", "obs-vapi-1", "mono_combined", None, "wav"),
            ("retell", "retell-call-1", "stereo", None, "mp3"),
            ("bland", "bland-call-1", "mono_combined", None, "wav"),
        ],
        ids=["simulate-vapi", "observability-vapi", "retell", "bland"],
    )
    def test_rehost_key_shapes_serve_own_project_and_refuse_other_project(
        self,
        media_view_harness,
        provider,
        call_id,
        url_type,
        provider_call_id,
        ext,
    ):
        org_a, _, project_a = _make_org_project("A")
        org_b, _, project_b = _make_org_project("B")
        payload = MP3_BYTES if ext == "mp3" else WAV_BYTES
        expected_mime = "audio/mpeg" if ext == "mp3" else "audio/wav"

        def build_key(project: Project) -> str:
            base = _rehost_object_key_base(
                call_id, url_type, str(project.id), provider, provider_call_id
            )
            return _rehost_object_key(base, ext)

        key_b = build_key(project_b)
        refused = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=key_b,
            payload=payload,
        )
        assert refused.status_code == 404
        assert json.loads(refused.content) == {"error": {"code": "not_exported"}}
        assert media_view_harness.read_urls == []

        served_b = media_view_harness.request_media(
            project_id=project_b.id,
            org_id=org_b.id,
            object_key=key_b,
            payload=payload,
        )
        assert served_b.status_code == 200
        assert served_b["Content-Type"] == expected_mime
        assert served_b.content == payload
        assert len(media_view_harness.read_urls) == 1

        key_a = build_key(project_a)
        served_a = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=key_a,
            payload=payload,
        )
        assert served_a.status_code == 200
        assert served_a["Content-Type"] == expected_mime
        assert served_a.content == payload
        assert len(media_view_harness.read_urls) == 2

    @pytest.mark.parametrize(
        "key_template",
        [
            "call-recordings/flat-recording.wav",
            "call-recordings/{proj}/vapi/recording.wav",
            "call-recordings/{proj}/vapi/exec-1/vapi-call/recording.wav",
            "call-recordings/{other}/vapi/exec-1/vapi-call/recording.wav",
            "call-recordings/unknown-project/vapi/exec-1/recording.wav",
            "call-recordings/{proj}//exec-1/recording.wav",
            "call-recordings/{proj}/vapi/exec-1/",
            "call-recordings/no-extension-call/recording",
        ],
        ids=[
            "two-segments",
            "four-segments",
            "six-segments-own",
            "six-segments-other",
            "unknown-project",
            "empty-provider",
            "trailing-slash",
            "three-segments-no-ext",
        ],
    )
    def test_unrecognised_recording_key_shapes_are_refused(
        self, media_view_harness, key_template
    ):
        org_a, _, project_a = _make_org_project("UnrecA")
        _, _, project_b = _make_org_project("UnrecB")
        key = key_template.format(proj=project_a.id, other=project_b.id)

        response = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=key,
        )

        assert response.status_code == 404
        assert json.loads(response.content) == {"error": {"code": "not_exported"}}
        assert media_view_harness.read_urls == []

    def test_legacy_vapi_key_resolves_call_project_and_refuses_other_project(
        self, media_view_harness
    ):
        org_a, _, project_a = _make_org_project("LegacyVapiA")
        org_b, ws_b, project_b = _make_org_project("LegacyVapiB")
        vapi_call_id = str(uuid.uuid4())
        _make_call_execution(
            org_b,
            ws_b,
            project=project_b,
            provider=ProviderChoices.VAPI.value,
            service_provider_call_id=vapi_call_id,
        )
        legacy_key = f"call-recordings/{vapi_call_id}/{uuid.uuid4()}.mp3"

        refused = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=legacy_key,
            payload=MP3_BYTES,
        )
        assert refused.status_code == 404
        assert json.loads(refused.content) == {"error": {"code": "not_exported"}}
        assert media_view_harness.read_urls == []

        served = media_view_harness.request_media(
            project_id=project_b.id,
            org_id=org_b.id,
            object_key=legacy_key,
            payload=MP3_BYTES,
        )
        assert served.status_code == 200
        assert served["Content-Type"] == "audio/mpeg"
        assert served.content == MP3_BYTES
        assert len(media_view_harness.read_urls) == 1

    def test_legacy_livekit_egress_and_room_keys_resolve_call_project(
        self, media_view_harness
    ):
        org_a, _, project_a = _make_org_project("LegacyLkA")
        org_b, ws_b, project_b = _make_org_project("LegacyLkB")
        room_name = f"call_{uuid.uuid4().hex[:12]}"
        call_b, agent_b = _make_call_execution(
            org_b,
            ws_b,
            project=project_b,
            provider=ProviderChoices.LIVEKIT.value,
            service_provider_call_id=room_name,
        )
        sim_project_b = ensure_simulation_project(agent_b)

        ts = "20261129T120000"
        egress_key = f"call-recordings/{call_b.id}/{ts}_stereo_recording.mp3"
        room_key = f"call-recordings/{room_name}/{ts}_recording.mp3"

        for legacy_key in (egress_key, room_key):
            refused = media_view_harness.request_media(
                project_id=project_a.id,
                org_id=org_a.id,
                object_key=legacy_key,
                payload=MP3_BYTES,
            )
            assert refused.status_code == 404
            assert json.loads(refused.content) == {"error": {"code": "not_exported"}}

        assert media_view_harness.read_urls == []

        for target_project in (project_b, sim_project_b):
            for legacy_key in (egress_key, room_key):
                served = media_view_harness.request_media(
                    project_id=target_project.id,
                    org_id=org_b.id,
                    object_key=legacy_key,
                    payload=MP3_BYTES,
                )
                assert served.status_code == 200
                assert served["Content-Type"] == "audio/mpeg"
                assert served.content == MP3_BYTES

        assert len(media_view_harness.read_urls) == 4

    def test_legacy_rerun_snapshot_and_unresolvable_or_ambiguous_keys(
        self, media_view_harness
    ):
        org_a, ws_a, project_a = _make_org_project("SnapA")
        org_b, ws_b, project_b = _make_org_project("SnapB")
        old_vapi_id = str(uuid.uuid4())
        call_b, _ = _make_call_execution(
            org_b,
            ws_b,
            project=project_b,
            provider=ProviderChoices.VAPI.value,
            service_provider_call_id=str(uuid.uuid4()),
            link_via="production_project",
        )
        CallExecutionSnapshot.objects.create(
            call_execution=call_b,
            rerun_type=CallExecutionSnapshot.RerunType.CALL_AND_EVAL,
            service_provider_call_id=old_vapi_id,
        )
        snapshot_key = f"call-recordings/{old_vapi_id}/{uuid.uuid4()}.mp3"

        refused_snap = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=snapshot_key,
            payload=MP3_BYTES,
        )
        assert refused_snap.status_code == 404
        assert media_view_harness.read_urls == []

        served_snap = media_view_harness.request_media(
            project_id=project_b.id,
            org_id=org_b.id,
            object_key=snapshot_key,
            payload=MP3_BYTES,
        )
        assert served_snap.status_code == 200
        assert served_snap.content == MP3_BYTES

        # Unknown call id cannot be resolved -> refused.
        unknown_key = f"call-recordings/{uuid.uuid4()}/{uuid.uuid4()}.mp3"
        refused_unknown = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=unknown_key,
            payload=MP3_BYTES,
        )
        assert refused_unknown.status_code == 404

        # Call record with no linked project -> refused.
        unlinked_id = str(uuid.uuid4())
        _make_call_execution(
            org_a,
            ws_a,
            project=None,
            provider=ProviderChoices.VAPI.value,
            service_provider_call_id=unlinked_id,
        )
        unlinked_key = f"call-recordings/{unlinked_id}/{uuid.uuid4()}.mp3"
        refused_unlinked = media_view_harness.request_media(
            project_id=project_a.id,
            org_id=org_a.id,
            object_key=unlinked_key,
            payload=MP3_BYTES,
        )
        assert refused_unlinked.status_code == 404

        # Shared provider call id across two projects -> fails closed for both.
        shared_id = str(uuid.uuid4())
        _make_call_execution(
            org_a,
            ws_a,
            project=project_a,
            provider=ProviderChoices.VAPI.value,
            service_provider_call_id=shared_id,
        )
        _make_call_execution(
            org_b,
            ws_b,
            project=project_b,
            provider=ProviderChoices.VAPI.value,
            service_provider_call_id=shared_id,
        )
        ambiguous_key = f"call-recordings/{shared_id}/{uuid.uuid4()}.mp3"
        for proj, org in ((project_a, org_a), (project_b, org_b)):
            refused_ambig = media_view_harness.request_media(
                project_id=proj.id,
                org_id=org.id,
                object_key=ambiguous_key,
                payload=MP3_BYTES,
            )
            assert refused_ambig.status_code == 404

        # Only the valid Project B snapshot read touched storage.
        assert len(media_view_harness.read_urls) == 1
