"""Regression tests for run_optimization_activity credential and issue plumbing.

The activity must fetch the org's API key and the analysis run's issues and
forward both to FixYourAgent.optimize_from_execution; historically they were
dropped and the teacher model authenticated with the worker's environment
credentials while issue-based scoring stayed disabled.

Tests are synchronous and drive the activity with asyncio.run; transaction=True
commits fixture rows so the activity's own connection can see them (Django
connections are context-local, so the coroutine escapes the test transaction).
"""

import asyncio

import pytest
from temporalio.exceptions import ApplicationError

import tfc.temporal.agent_prompt_optimiser.activities as activities
from accounts.models.workspace import Workspace
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.custom_model_credentials import (
    MODEL_PROVIDER_MISMATCH,
    PROVIDER_UNKNOWN,
)
from simulate.models import (
    AgentOptimiser,
    AgentOptimiserRun,
    AgentPromptOptimiserRun,
    RunTest,
    TestExecution,
)
from tfc.middleware.workspace_context import clear_workspace_context

ISSUES = [{"issue": "agent ignores refund policy", "priority": "high"}]


class NoopHeartbeater:
    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


class FakeResult:
    history = [{"trial": 0}]
    final_score = 0.5
    best_prompt = "improved"


class RecordingAgent:
    calls: list = []

    def optimize_from_execution(self, **kwargs):
        RecordingAgent.calls.append(kwargs)
        return FakeResult()


@pytest.fixture
def prompt_optimiser_run(organization, workspace):
    agent_optimiser = AgentOptimiser.no_workspace_objects.create(
        name="opt", configuration={}
    )
    agent_optimiser_run = AgentOptimiserRun.no_workspace_objects.create(
        agent_optimiser=agent_optimiser,
        status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
        input_data={},
        result={"agent_level": {"actionable_recommendations": ISSUES}},
    )
    run_test = RunTest.no_workspace_objects.create(
        name="rt", organization=organization, workspace=workspace
    )
    test_execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        completed_calls=1,
        agent_optimiser=agent_optimiser,
    )
    return AgentPromptOptimiserRun.no_workspace_objects.create(
        name="run",
        agent_optimiser=agent_optimiser,
        agent_optimiser_run=agent_optimiser_run,
        test_execution=test_execution,
        optimiser_type=AgentPromptOptimiserRun.OptimiserType.RANDOM_SEARCH,
        model="gemini/gemini-2.5-pro",
        status=AgentPromptOptimiserRun.Status.RUNNING,
        configuration={"num_variations": 2},
    )


@pytest.fixture
def activity_env(monkeypatch):
    monkeypatch.setenv("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(
        activities,
        "get_full_test_execution_data",
        lambda _id: {"agent_definition_prompt": {"description": "base"}},
    )
    monkeypatch.setattr(
        activities, "get_agent_prompt_optimiser_run_steps", lambda _id: []
    )
    monkeypatch.setattr(activities, "FixYourAgent", RecordingAgent)
    RecordingAgent.calls = []


def _run_activity(run_id: str):
    return asyncio.run(activities.run_optimization_activity({"run_id": run_id}))


@pytest.mark.django_db(transaction=True)
def test_activity_forwards_org_api_key_and_issues(
    prompt_optimiser_run, activity_env, monkeypatch
):
    seen = {}

    def fake_get_credentials(model_name, organization_id, workspace_id=None):
        seen["model_name"] = model_name
        seen["organization_id"] = organization_id
        seen["workspace_id"] = workspace_id
        return "sk-user-key", "gemini"

    monkeypatch.setattr(activities, "get_credentials_for_model", fake_get_credentials)

    _run_activity(str(prompt_optimiser_run.id))

    run_test = prompt_optimiser_run.test_execution.run_test
    assert seen["model_name"] == prompt_optimiser_run.model
    assert seen["organization_id"] == run_test.organization.id
    assert seen["workspace_id"] == (
        run_test.workspace.id if run_test.workspace else None
    )

    assert len(RecordingAgent.calls) == 1
    kwargs = RecordingAgent.calls[0]
    assert kwargs["api_key"] == "sk-user-key"
    assert kwargs["api_key_provider"] == "gemini"
    assert kwargs["issues"] == ISSUES


@pytest.mark.django_db(transaction=True)
def test_activity_missing_api_key_is_non_retryable(
    prompt_optimiser_run, activity_env, monkeypatch
):
    def missing_key(**_kwargs):
        raise ValueError("API key not found for gemini/gemini-2.5-pro")

    monkeypatch.setattr(activities, "get_credentials_for_model", missing_key)

    with pytest.raises(ApplicationError) as captured:
        _run_activity(str(prompt_optimiser_run.id))

    assert captured.value.non_retryable is True
    assert "API key not found" in str(captured.value)
    assert RecordingAgent.calls == []


@pytest.mark.django_db(transaction=True)
def test_activity_gepa_dict_credential_without_provider_is_non_retryable(
    prompt_optimiser_run, activity_env, monkeypatch
):
    prompt_optimiser_run.optimiser_type = AgentPromptOptimiserRun.OptimiserType.GEPA
    prompt_optimiser_run.save(update_fields=["optimiser_type"])
    monkeypatch.setattr(
        activities,
        "get_credentials_for_model",
        lambda **_kwargs: (
            {"api_key": "synthetic-key", "api_base": "https://llm.example.test/v1"},
            None,
        ),
    )

    with pytest.raises(ApplicationError) as captured:
        _run_activity(str(prompt_optimiser_run.id))

    assert captured.value.non_retryable is True
    assert PROVIDER_UNKNOWN in str(captured.value)
    assert RecordingAgent.calls == []


@pytest.mark.django_db(transaction=True)
def test_activity_random_search_credential_without_provider_is_non_retryable(
    prompt_optimiser_run, activity_env, monkeypatch
):
    # The fixture run is random search: every optimizer type is checked.
    monkeypatch.setattr(
        activities,
        "get_credentials_for_model",
        lambda **_kwargs: (
            {"api_key": "synthetic-key", "api_base": "https://llm.example.test/v1"},
            None,
        ),
    )

    with pytest.raises(ApplicationError) as captured:
        _run_activity(str(prompt_optimiser_run.id))

    assert captured.value.non_retryable is True
    assert PROVIDER_UNKNOWN in str(captured.value)
    assert RecordingAgent.calls == []


@pytest.mark.django_db(transaction=True)
def test_activity_teacher_model_for_another_provider_is_non_retryable(
    prompt_optimiser_run, activity_env, monkeypatch
):
    prompt_optimiser_run.configuration = {
        "num_variations": 2,
        "teacher_model": "vertex_ai/gemini-2.5-pro",
    }
    prompt_optimiser_run.save(update_fields=["configuration"])
    monkeypatch.setattr(
        activities,
        "get_credentials_for_model",
        lambda **_kwargs: ("synthetic-key", "gemini"),
    )

    with pytest.raises(ApplicationError) as captured:
        _run_activity(str(prompt_optimiser_run.id))

    assert captured.value.non_retryable is True
    assert MODEL_PROVIDER_MISMATCH in str(captured.value)
    assert RecordingAgent.calls == []


def _make_optimiser_run(organization, target_workspace, model_name: str):
    agent_optimiser = AgentOptimiser.no_workspace_objects.create(
        name=f"opt-{target_workspace.name}", configuration={}
    )
    agent_optimiser_run = AgentOptimiserRun.no_workspace_objects.create(
        agent_optimiser=agent_optimiser,
        status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
        input_data={},
        result={"agent_level": {"actionable_recommendations": ISSUES}},
    )
    run_test = RunTest.no_workspace_objects.create(
        name=f"rt-{target_workspace.name}",
        organization=organization,
        workspace=target_workspace,
    )
    test_execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        completed_calls=1,
        agent_optimiser=agent_optimiser,
    )
    return AgentPromptOptimiserRun.no_workspace_objects.create(
        name=f"run-{target_workspace.name}",
        agent_optimiser=agent_optimiser,
        agent_optimiser_run=agent_optimiser_run,
        test_execution=test_execution,
        optimiser_type=AgentPromptOptimiserRun.OptimiserType.RANDOM_SEARCH,
        model=model_name,
        status=AgentPromptOptimiserRun.Status.RUNNING,
        configuration={"num_variations": 2},
    )


@pytest.mark.django_db(transaction=True)
def test_activity_worker_never_picks_up_sibling_workspace_custom_model_key(
    organization, user, activity_env
):
    ws_a = Workspace.objects.create(
        name="Optimizer WS A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="Optimizer WS B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_a_creds = {
        "api_key": "sk-synthetic-ws-a-opt-key",
        "api_base": "https://ws-a.example.test/v1",
    }
    CustomAIModel.no_workspace_objects.create(
        user_model_id="ws-a-optimizer-model",
        provider="openai",
        input_token_cost=0.01,
        output_token_cost=0.02,
        organization=organization,
        workspace=ws_a,
        user=user,
        key_config=dict(ws_a_creds),
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key="sk-synthetic-ws-b-provider-key",
        user=user,
    )
    run_a = _make_optimiser_run(organization, ws_a, "ws-a-optimizer-model")
    run_b = _make_optimiser_run(organization, ws_b, "ws-a-optimizer-model")

    clear_workspace_context()
    try:
        with pytest.raises(ApplicationError) as captured:
            _run_activity(str(run_b.id))
        assert captured.value.non_retryable is True
        assert RecordingAgent.calls == []

        _run_activity(str(run_a.id))
    finally:
        clear_workspace_context()

    assert len(RecordingAgent.calls) == 1
    assert RecordingAgent.calls[0]["api_key"] == ws_a_creds
    assert RecordingAgent.calls[0]["api_key_provider"] == "openai"


@pytest.mark.django_db(transaction=True)
def test_activity_worker_sibling_custom_model_cannot_shadow_catalog_model(
    organization, user, activity_env
):
    ws_a = Workspace.objects.create(
        name="Shadow WS A",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_b = Workspace.objects.create(
        name="Shadow WS B",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    ws_a_creds = {
        "api_key": "sk-synthetic-ws-a-shadow-key",
        "api_base": "https://ws-a-shadow.example.test/v1",
    }
    CustomAIModel.no_workspace_objects.create(
        user_model_id="gpt-4o",
        provider="openai",
        input_token_cost=0.01,
        output_token_cost=0.02,
        organization=organization,
        workspace=ws_a,
        user=user,
        key_config=dict(ws_a_creds),
    )
    ApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws_b,
        provider="openai",
        key="sk-synthetic-ws-b-openai-key",
        user=user,
    )
    run_a = _make_optimiser_run(organization, ws_a, "gpt-4o")
    run_b = _make_optimiser_run(organization, ws_b, "gpt-4o")

    clear_workspace_context()
    try:
        _run_activity(str(run_b.id))
        _run_activity(str(run_a.id))
    finally:
        clear_workspace_context()

    assert len(RecordingAgent.calls) == 2
    assert RecordingAgent.calls[0]["api_key"] == "sk-synthetic-ws-b-openai-key"
    assert RecordingAgent.calls[0]["api_key_provider"] == "openai"
    assert RecordingAgent.calls[1]["api_key"] == ws_a_creds
    assert RecordingAgent.calls[1]["api_key_provider"] == "openai"


@pytest.mark.django_db(transaction=True)
def test_activity_worker_org_level_custom_model_requires_active_workspace(
    organization, user, activity_env
):
    active_ws = Workspace.objects.create(
        name="Active Opt WS",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    inactive_ws = Workspace.objects.create(
        name="Inactive Opt WS",
        organization=organization,
        is_default=False,
        is_active=False,
        created_by=user,
    )
    org_creds = {
        "api_key": "sk-synthetic-org-shared-opt-key",
        "api_base": "https://org-shared.example.test/v1",
    }
    row = CustomAIModel.no_workspace_objects.create(
        user_model_id="org-shared-optimizer-model",
        provider="openai",
        input_token_cost=0.01,
        output_token_cost=0.02,
        organization=organization,
        workspace=active_ws,
        user=user,
        key_config=dict(org_creds),
    )
    CustomAIModel.no_workspace_objects.filter(pk=row.pk).update(workspace=None)
    assert CustomAIModel.no_workspace_objects.filter(
        pk=row.pk, workspace__isnull=True
    ).exists()

    run_active = _make_optimiser_run(
        organization, active_ws, "org-shared-optimizer-model"
    )
    run_inactive = _make_optimiser_run(
        organization, inactive_ws, "org-shared-optimizer-model"
    )

    clear_workspace_context()
    try:
        with pytest.raises(ApplicationError) as captured:
            _run_activity(str(run_inactive.id))
        assert captured.value.non_retryable is True
        assert RecordingAgent.calls == []

        _run_activity(str(run_active.id))
    finally:
        clear_workspace_context()

    assert len(RecordingAgent.calls) == 1
    assert RecordingAgent.calls[0]["api_key"] == org_creds
    assert RecordingAgent.calls[0]["api_key_provider"] == "openai"
