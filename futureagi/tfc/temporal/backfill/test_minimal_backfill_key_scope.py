"""DB tests: observability backfill binds Vapi credentials to the span's org."""

from __future__ import annotations

import uuid

import pytest

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as SimTestExecution
from tfc.temporal.backfill import minimal_backfill as mb
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project
from tracer.utils.vapi_recording import VapiRecordingService

pytestmark = pytest.mark.django_db


def _org(prefix: str) -> Organization:
    return Organization.objects.create(name=f"{prefix}-{uuid.uuid4().hex[:8]}")


def _project(org: Organization) -> Project:
    return Project.objects.create(
        name=f"Voice {uuid.uuid4().hex[:8]}",
        organization=org,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _agent(org: Organization) -> AgentDefinition:
    return AgentDefinition.objects.create(
        agent_name=f"Agent {uuid.uuid4().hex[:8]}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=False,
        provider="vapi",
        organization=org,
        languages=["en"],
    )


def _call(org: Organization, call_id: str, payload: dict | None) -> CallExecution:
    suffix = uuid.uuid4().hex[:8]
    scenario = Scenarios.objects.create(
        name=f"Scenario {suffix}", source="test", organization=org
    )
    run_test = RunTest.objects.create(name=f"Run {suffix}", organization=org)
    execution = SimTestExecution.objects.create(
        run_test=run_test, status=SimTestExecution.ExecutionStatus.COMPLETED
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id=call_id,
        provider_call_data=payload,
    )


@pytest.fixture
def no_project_key(monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "platform-key")
    monkeypatch.setattr(
        VapiRecordingService, "get_api_key_for_project", classmethod(lambda c, p: None)
    )
    monkeypatch.setattr(
        VapiRecordingService,
        "_api_key_from_agent_definition",
        classmethod(lambda c, agent: f"agent-key-{agent.id}"),
    )


def test_project_organization_id_resolves_owner():
    org = _org("owner")
    project = _project(org)
    assert mb._project_organization_id(str(project.id)) == str(org.id)
    assert mb._project_organization_id(str(uuid.uuid4())) is None


def test_span_agent_from_other_org_is_refused(no_project_key):
    org_a, org_b = _org("a"), _org("b")
    project_a = _project(org_a)
    foreign_agent = _agent(org_b)
    own_agent = _agent(org_a)

    foreign = {"call.direction": "outbound", "agent.id": str(foreign_agent.id)}
    assert mb._api_key_for_attributes(foreign, str(project_a.id), "c-1") is None

    own = {"call.direction": "outbound", "agent_definition_id": str(own_agent.id)}
    assert (
        mb._api_key_for_attributes(own, str(project_a.id), "c-1")
        == f"agent-key-{own_agent.id}"
    )


def test_platform_key_only_for_call_verified_in_same_org(no_project_key):
    org_a, org_b = _org("a"), _org("b")
    project_a = _project(org_a)
    _call(org_b, "call-of-b", {"vapi": {"id": "call-of-b"}})
    _call(org_a, "call-of-a", {"vapi": {"id": "call-of-a"}})
    _call(org_a, "unverified-a", {"vapi": {"id": "something-else"}})

    pid = str(project_a.id)
    # Another org's platform call: no key, so the recording is not fetched.
    assert mb._api_key_for_attributes({}, pid, "call-of-b") is None
    # A call id the org never placed through the platform: no key.
    assert mb._api_key_for_attributes({}, pid, "never-seen") is None
    # Stored payload does not carry the same Vapi id: no key.
    assert mb._api_key_for_attributes({}, pid, "unverified-a") is None
    # The org's own verified platform call: platform key allowed.
    assert mb._api_key_for_attributes({}, pid, "call-of-a") == "platform-key"


def _vapi_observed_agent(org: Organization, project: Project) -> AgentDefinition:
    provider = ObservabilityProvider.objects.create(
        project=project,
        organization=org,
        provider=ProviderChoices.VAPI,
        enabled=True,
    )
    return AgentDefinition.objects.create(
        agent_name=f"Observed Agent {uuid.uuid4().hex[:8]}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        provider="vapi",
        organization=org,
        observability_provider=provider,
        languages=["en"],
    )


def _sim_call(
    org: Organization,
    agent: AgentDefinition,
    *,
    service_provider_call_id: str | None,
    provider_call_data: dict | None,
    call_metadata: dict | None = None,
) -> CallExecution:
    suffix = uuid.uuid4().hex[:8]
    scenario = Scenarios.objects.create(
        name=f"Sim Scenario {suffix}", source="test", organization=org
    )
    run_test = RunTest.objects.create(
        name=f"Sim Run {suffix}", organization=org, agent_definition=agent
    )
    execution = SimTestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=SimTestExecution.ExecutionStatus.COMPLETED,
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id=service_provider_call_id,
        provider_call_data=provider_call_data,
        call_metadata=call_metadata or {},
    )


def test_simulation_alk_call_cannot_use_platform_key_for_other_org_recording(
    monkeypatch, no_project_key
):
    """Org B ALK call naming Org A's Vapi call id must never fetch with VAPI_API_KEY."""
    org_a, org_b = _org("sim-a"), _org("sim-b")
    project_b = _project(org_b)
    agent_b = _vapi_observed_agent(org_b, project_b)

    # Org A's real platform call exists in the database.
    _call(org_a, "call-of-org-a", {"vapi": {"id": "call-of-org-a"}})

    # Org B writes Org A's call id into customer-writable provider_call_data on an ALK call.
    vapi_url = "https://storage.vapi.ai/org-a-secret-recording.wav"
    alk_call = _sim_call(
        org_b,
        agent_b,
        service_provider_call_id=None,
        call_metadata={"external_runner": "alk"},
        provider_call_data={
            "vapi": {
                "id": "call-of-org-a",
                "artifact": {"recording": {"mono": {"combinedUrl": vapi_url}}},
            }
        },
    )

    auth_downloads: list[tuple[str, str, str]] = []

    def fake_download(call_id, artifact, api_key):
        auth_downloads.append((call_id, artifact, api_key))
        return b"RIFF....WAVEfake-audio"

    monkeypatch.setattr(
        VapiRecordingService,
        "download_artifact_sync",
        staticmethod(fake_download),
    )
    monkeypatch.setattr(
        "tfc.utils.ssrf_guard.safe_fetch",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("expired 403")),
    )
    monkeypatch.setattr(
        "simulate.temporal.utils.async_storage._existing_rehosted_audio",
        lambda base: None,
    )
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(mb.activity, "heartbeat", lambda *a, **kw: None)

    result = mb.vapi_simulation_backfill_batch(
        mb.VapiBackfillInput(
            source="simulation",
            project_id=str(project_b.id),
            batch_size=10,
        )
    )

    assert auth_downloads == []
    assert result.changed == 0
    assert result.fatal == 1
    alk_call.refresh_from_db()
    assert alk_call.recording_url in (None, "")
    assert alk_call.provider_call_data is not None
    assert (
        alk_call.provider_call_data["vapi"]["artifact"]["recording"]["mono"][
            "combinedUrl"
        ]
        == vapi_url
    )


def test_simulation_api_key_requires_verified_non_alk_call_for_platform_key(
    no_project_key,
):
    org_a, org_b = _org("key-a"), _org("key-b")
    project_a = _project(org_a)
    agent_a = _vapi_observed_agent(org_a, project_a)
    foreign_agent = _agent(org_b)
    pid = str(project_a.id)

    # 1) ALK call with no service_provider_call_id -> no platform key.
    alk_no_sp = _sim_call(
        org_a,
        agent_a,
        service_provider_call_id=None,
        call_metadata={"external_runner": "alk"},
        provider_call_data={"vapi": {"id": "call-1"}},
    )
    assert mb._api_key(alk_no_sp, pid) is None

    # 2) ALK call even if service_provider_call_id matches -> no platform key.
    alk_matching = _sim_call(
        org_a,
        agent_a,
        service_provider_call_id="call-2",
        call_metadata={"external_runner": "alk"},
        provider_call_data={"vapi": {"id": "call-2"}},
    )
    assert mb._api_key(alk_matching, pid) is None

    # 3) Non-ALK call with mismatched service_provider_call_id -> no platform key.
    mismatched = _sim_call(
        org_a,
        agent_a,
        service_provider_call_id="other-id",
        call_metadata={"call_direction": "inbound"},
        provider_call_data={"vapi": {"id": "call-3"}},
    )
    assert mb._api_key(mismatched, pid) is None

    # 4) Non-ALK call with service_provider_call_id == provider_call_data.vapi.id -> platform key allowed.
    verified = _sim_call(
        org_a,
        agent_a,
        service_provider_call_id="call-4",
        call_metadata={"call_direction": "inbound"},
        provider_call_data={"vapi": {"id": "call-4"}},
    )
    assert mb._api_key(verified, pid) == "platform-key"

    # 5) Outbound call referencing a foreign org's agent -> foreign agent key refused.
    cross_org_outbound = _sim_call(
        org_a,
        foreign_agent,
        service_provider_call_id=None,
        call_metadata={"call_direction": "outbound"},
        provider_call_data={"vapi": {"id": "call-5"}},
    )
    assert mb._api_key(cross_org_outbound, pid) is None


def test_simulation_rejects_unsafe_call_id_before_download_or_storage(
    monkeypatch, no_project_key
):
    org = _org("unsafe")
    project = _project(org)
    agent = _vapi_observed_agent(org, project)
    _sim_call(
        org,
        agent,
        service_provider_call_id="../escape",
        provider_call_data={
            "vapi": {
                "id": "../escape",
                "artifact": {
                    "recording": {
                        "mono": {"combinedUrl": "https://storage.vapi.ai/bad.wav"}
                    }
                },
            }
        },
    )

    called = []
    monkeypatch.setattr(mb, "_download", lambda *a, **kw: called.append("download"))
    monkeypatch.setattr(mb, "_stored", lambda *a, **kw: called.append("stored"))
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)
    monkeypatch.setattr(mb.activity, "heartbeat", lambda *a, **kw: None)

    result = mb.vapi_simulation_backfill_batch(
        mb.VapiBackfillInput(
            source="simulation",
            project_id=str(project.id),
            batch_size=10,
        )
    )

    assert called == []
    assert result.changed == 0
    assert result.fatal == 1
    assert any("invalid Vapi call ID" in err for err in result.errors)
