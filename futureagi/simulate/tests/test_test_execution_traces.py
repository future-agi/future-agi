import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from simulate.models import (
    AgentDefinition,
    CallExecution,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    SimulatorAgent,
    TestExecution,
)
from simulate.services import run_traces_v3
from simulate.services.agent_setup import store_agent
from simulate.tests.test_agent_setup_service import source_agent
from tracer.models.project import Project
from tracer.services.simulation_project import ensure_simulation_project

URL = "/simulate/v3/test-executions/{}/traces/"
NOTHING = {"project_id": None, "traces": []}


class FakeClickHouse:
    """Spans as (project id, job id, row); the read keeps one project's rows of one job and call."""

    def __init__(self):
        self.rows = []
        self.root_rows = []
        self.error = None
        self.root_error = None
        self.calls = []

    def execute_read(self, query, params=None, timeout_ms=None, settings=None):
        self.calls.append(
            SimpleNamespace(query=query, params=params, timeout_ms=timeout_ms)
        )
        if params and "trace_ids" in params:
            if self.root_error is not None:
                raise self.root_error
            wanted = set(params["trace_ids"])
            found = [
                row
                for project_id, row in self.root_rows
                if project_id == params["project_id"] and row[0] in wanted
            ]
            return found, [], 1.0
        if self.error is not None:
            raise self.error
        kept = [
            row
            for project_id, job_id, row in self.rows
            if project_id == params["project_id"] and job_id == params["job_id"]
        ]
        kept = [row for row in kept if row[6] == params["call_execution_id"]]
        kept.sort(key=lambda row: (bool(row[1]), -row[3].timestamp(), row[0]))
        return kept[: params["limit"]], [], 1.0


@pytest.fixture
def agent(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="code agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Traces simulator",
        prompt="You are a test simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def version(agent):
    return agent.create_version(description="", commit_message="first", status="active")


def _execution(organization, workspace, agent, simulator_agent, version=None):
    run_test = RunTest.no_workspace_objects.create(
        name="Traces run",
        agent_definition=agent,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        simulator_agent=simulator_agent,
        agent_definition=agent,
        agent_version=version,
    )


@pytest.fixture
def execution(db, organization, workspace, agent, simulator_agent, version):
    return _execution(organization, workspace, agent, simulator_agent, version)


@pytest.fixture
def scenario(db, organization, workspace, agent):
    return Scenarios.objects.create(
        name="Book a ride",
        description="Test scenario",
        source="Test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )


@pytest.fixture
def call(db, execution, scenario):
    return CallExecution.objects.create(test_execution=execution, scenario=scenario)


def _job(organization, workspace, **fields):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest="digest",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={},
        **fields,
    )


@pytest.fixture
def job(db, organization, workspace, execution):
    return _job(
        organization, workspace, test_execution=execution, terminal_at=timezone.now()
    )


def _project(organization, workspace, user, name):
    return Project.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        name=name,
        trace_type="observe",
    )


@pytest.fixture
def hidden_project(db, agent):
    # Made the way the platform makes it, so the run's project lookup is the real one.
    return ensure_simulation_project(agent)


@pytest.fixture
def clickhouse(monkeypatch):
    fake = FakeClickHouse()
    monkeypatch.setattr(run_traces_v3, "get_clickhouse_client", lambda: fake)
    return fake


def _store(version, kind):
    store_agent(
        agent_version_id=version.id, agent=source_agent(kind=kind), sdk_version="0.2.3"
    )


@pytest.fixture
def source_setup(version):
    _store(version, "source")


def _row(
    trace_id, start_time, *, name="turn", status_text="OK", latency_ms=12, call_id=""
):
    return (trace_id, True, name, start_time, status_text, latency_ms, call_id)


def _rootless(trace_id, start_time, call_id=""):
    return (trace_id, False, "", start_time, "", 0, call_id)


def _get(client, execution, call):
    return client.get(URL.format(execution.id), {"call_execution_id": str(call.id)})


def _parsed(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _own_agent_execution(organization, workspace, run_agent, simulator_agent, own):
    """A run of ``run_agent``'s run test whose execution names ``own`` instead."""
    run_test = RunTest.no_workspace_objects.create(
        name="Own agent run",
        agent_definition=run_agent,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        simulator_agent=simulator_agent,
        agent_definition=own,
        agent_version=own.create_version(
            description="", commit_message="own", status="active"
        ),
    )


@pytest.mark.parametrize(
    "instrumentation, measured",
    [("none", True), ("traceai", False), ("opentelemetry", False)],
)
def test_a_run_is_measured_automatically_only_when_its_agent_names_no_tracing(
    execution, job, version, hidden_project, instrumentation, measured
):
    # A self-traced agent's own spans can carry prompt and reply text, so a notice that
    # promises none must never show for it.
    store_agent(
        agent_version_id=version.id,
        agent=source_agent(instrumentation=instrumentation),
        sdk_version="0.2.3",
    )

    source = run_traces_v3.run_traces_source(execution)

    assert source is not None
    assert source.measured_automatically is measured
