"""An older checked version can prepare its missing contract before ready-world fit."""

import copy
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services import agent_contracts, ready_agent_reading
from simulate.services.agent_reading_sandbox import ReadOutcome
from simulate.services.harness_fit import agent_of
from simulate.tasks import harness_agent_versions as tasks
from simulate.tests.test_harness_code_agents import CONTRACT  # noqa: F401
from simulate.tests.test_harness_code_agents import northwind as northwind
from simulate.tests.test_harness_code_agents import suite as suite
from simulate.tests.test_harness_release_fit import fitted, retail  # noqa: F401

pytestmark = pytest.mark.django_db
FIT = "/simulate/api/harness-releases/fit/"


@pytest.fixture
def old_agent(northwind, monkeypatch):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=northwind
    ).update(
        preflight_status="passed",
        preflight_report={"checks": [{"name": "existing", "status": "ok"}]},
    )
    available = {}
    monkeypatch.setattr(
        agent_contracts,
        "stored_version_contract",
        lambda _id: available.get("contract"),
    )
    scheduled = []
    monkeypatch.setattr(
        tasks,
        "schedule_agent_contract_reading",
        lambda vid, **kw: scheduled.append((vid, kw)),
    )
    monkeypatch.setattr(tasks, "close_old_connections", lambda: None)
    return northwind, available, scheduled


def _note(version):
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=version)
    return runtime, (runtime.preflight_report or {}).get(ready_agent_reading.NOTE, {})


def _fit(client, suite, version, **extra):
    return client.post(
        FIT,
        {"suite_id": str(suite.id), "agent_version_id": str(version.id), **extra},
        format="json",
    )


def test_old_ready_agent_reads_once_then_reaches_tool_mapping(
    auth_client, suite, old_agent, django_capture_on_commit_callbacks, monkeypatch
):
    version, available, scheduled = old_agent
    with django_capture_on_commit_callbacks(execute=True):
        first = _fit(auth_client, suite, version)
        second = _fit(auth_client, suite, version)
    assert first.status_code == second.status_code == 409
    assert first.json()["error"] == "agent_reading_pending"
    assert len(scheduled) == 1
    runtime, note = _note(version)
    assert runtime.preflight_status == "passed"
    assert runtime.preflight_report["checks"] == [{"name": "existing", "status": "ok"}]
    assert not HostedHarnessJob.no_workspace_objects.exists()

    def read(version_id):
        assert version_id == str(version.id)
        available["contract"] = copy.deepcopy(CONTRACT)
        return ReadOutcome("stored")

    monkeypatch.setattr(tasks, "_read_contract", read)
    assert (
        tasks.read_harness_agent_version_contract._original_func(
            str(version.id), note["attempt"]
        )
        == "stored"
    )
    result = _fit(auth_client, suite, version)
    assert result.status_code == 200, result.content
    assert {tool["name"] for tool in result.json()["agent_tools"]} == {
        "lookup_order",
        "check_return",
    }
    assert len(scheduled) == 1
    assert _note(version)[0].preflight_status == "passed"


def test_failure_stops_polling_work_until_explicit_retry(
    auth_client, suite, old_agent, django_capture_on_commit_callbacks, monkeypatch
):
    version, _, scheduled = old_agent
    with django_capture_on_commit_callbacks(execute=True):
        _fit(auth_client, suite, version)
    attempt = _note(version)[1]["attempt"]
    monkeypatch.setattr(
        tasks,
        "_read_contract",
        lambda _: ReadOutcome(
            "failed",
            code="source_missing",
            message="The source archive is unavailable.",
        ),
    )
    tasks.read_harness_agent_version_contract._original_func(str(version.id), attempt)
    for _ in range(3):
        response = _fit(auth_client, suite, version)
        assert response.json()["error"] == "agent_reading_failed"
        assert "source archive" in response.json()["message"]
    assert len(scheduled) == 1
    with django_capture_on_commit_callbacks(execute=True):
        retry = _fit(auth_client, suite, version, retry_reading=True)
    assert retry.json()["error"] == "agent_reading_pending"
    assert len(scheduled) == 2
    current = _note(version)[1]
    assert current["attempt"] != attempt
    ready_agent_reading.finish_ready_agent_reading(
        str(version.id), attempt, failed=True, message="late result"
    )
    assert _note(version)[1] == current


def test_lost_reader_times_out_without_automatic_restart(auth_client, suite, old_agent):
    version, _, scheduled = old_agent
    runtime, _ = _note(version)
    runtime.preflight_report = {
        ready_agent_reading.NOTE: {
            "state": "pending",
            "attempt": "lost",
            "started_at": (timezone.now() - timedelta(days=1)).isoformat(),
        }
    }
    runtime.save(update_fields=["preflight_report"])
    response = _fit(auth_client, suite, version)
    assert response.json()["error"] == "agent_reading_failed"
    assert "timed out" in response.json()["message"]
    assert _note(version)[1]["state"] == "failed"
    assert scheduled == []


def test_dispatch_failure_is_visible(
    auth_client, suite, old_agent, monkeypatch, django_capture_on_commit_callbacks
):
    version, _, _ = old_agent

    def down(*args, **kwargs):
        raise RuntimeError("scheduler unavailable")

    monkeypatch.setattr(tasks, "schedule_agent_contract_reading", down)
    with django_capture_on_commit_callbacks(execute=True):
        _fit(auth_client, suite, version)
    response = _fit(auth_client, suite, version)
    assert response.json()["error"] == "agent_reading_failed"
    assert "could not start" in response.json()["message"]


@pytest.mark.parametrize(
    "status, code",
    [("pending", "agent_reading_pending"), ("failed", "agent_reading_failed")],
)
def test_existing_readiness_work_is_not_restarted(
    auth_client, suite, old_agent, status, code
):
    version, _, scheduled = old_agent
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=status)
    assert _fit(auth_client, suite, version, retry_reading=True).json()["error"] == code
    assert scheduled == []


def test_missing_or_out_of_scope_suite_never_schedules_reading(
    auth_client, suite, old_agent
):
    from uuid import uuid4

    version, _, scheduled = old_agent
    response = auth_client.post(
        FIT,
        {"suite_id": str(uuid4()), "agent_version_id": str(version.id)},
        format="json",
    )
    assert response.status_code == 404
    assert scheduled == []


def test_agent_from_another_workspace_never_schedules(
    auth_client, suite, old_agent, organization, user
):
    from accounts.models.workspace import Workspace

    version, _, scheduled = old_agent
    elsewhere = Workspace.objects.create(
        organization=organization, name="Other", is_default=False, created_by=user
    )
    definition = version.agent_definition
    definition.workspace = elsewhere
    definition.save(update_fields=["workspace"])
    assert _fit(auth_client, suite, version).status_code == 404
    assert scheduled == []


def test_a_valid_reading_with_zero_tools_does_not_loop(auth_client, suite, old_agent):
    version, available, scheduled = old_agent
    available["contract"] = {**CONTRACT, "tools": []}
    assert agent_of(version)["tools"] == []
    assert _fit(auth_client, suite, version).status_code == 200
    assert scheduled == []


@pytest.mark.parametrize("tools", [None, "omitted"])
def test_completed_reading_without_tools_is_not_read_again(
    auth_client, suite, old_agent, tools
):
    version, available, scheduled = old_agent
    contract = {**CONTRACT, "reading_inputs": {"version": 1}}
    if tools == "omitted":
        contract.pop("tools", None)
    else:
        contract["tools"] = tools
    available["contract"] = contract
    assert agent_of(version)["tools"] == []
    assert _fit(auth_client, suite, version, retry_reading=True).status_code == 200
    assert scheduled == []


def test_preparation_details_are_not_public(auth_client, suite, old_agent):
    from simulate.services.harness_agent_versions import public_preflight_report

    version, _, _ = old_agent
    _fit(auth_client, suite, version)
    runtime, note = _note(version)
    assert note["attempt"]
    assert public_preflight_report(runtime.preflight_report) == {
        "checks": [{"name": "existing", "status": "ok"}]
    }


def test_contract_reading_workflow_deduplicates_each_attempt(monkeypatch):
    from unittest.mock import Mock

    from temporalio.common import WorkflowIDConflictPolicy

    dispatch = Mock()
    monkeypatch.setattr(
        tasks.read_harness_agent_version_contract, "apply_async", dispatch
    )
    tasks.schedule_agent_contract_reading("version")
    tasks.schedule_agent_contract_reading("version", preparation_id="attempt")
    first, retry = dispatch.call_args_list
    assert first.kwargs["args"] == ["version"]
    assert first.kwargs["task_id"] == "harness-agent-contract-version"
    assert retry.kwargs["args"] == ["version", "attempt"]
    assert retry.kwargs["task_id"] == "harness-agent-contract-version-attempt"
    assert retry.kwargs["id_conflict_policy"] == WorkflowIDConflictPolicy.USE_EXISTING


def test_direct_adaptation_prepares_before_creating_a_job(
    auth_client, suite, old_agent, django_capture_on_commit_callbacks
):
    version, _, scheduled = old_agent
    with django_capture_on_commit_callbacks(execute=True):
        response = auth_client.post(
            "/simulate/api/harness-adaptations/",
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(version.id),
                "name": "Ready world",
                "idempotency_key": "old-agent-preparation",
            },
            format="json",
        )
    assert response.status_code == 409
    assert response.json()["error"] == "agent_reading_pending"
    assert len(scheduled) == 1
    assert not HostedHarnessJob.no_workspace_objects.exists()
