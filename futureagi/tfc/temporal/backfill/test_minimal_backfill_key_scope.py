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
