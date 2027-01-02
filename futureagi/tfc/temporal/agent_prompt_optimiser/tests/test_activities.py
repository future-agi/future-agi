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
from collections.abc import Callable

import pytest
from temporalio.exceptions import ApplicationError

import tfc.temporal.agent_prompt_optimiser.activities as activities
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
from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.utils.optimiser_limits import OptimiserSettingsError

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
def activity_env(
    monkeypatch: pytest.MonkeyPatch, optimization_license: Callable[[bool], None]
) -> None:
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


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["setup_run_activity", "run_optimization_activity"])
def test_simulation_worker_rechecks_license_before_inference(
    prompt_optimiser_run: AgentPromptOptimiserRun,
    activity_env: None,
    optimization_license: Callable[[bool], None],
    entry: str,
) -> None:
    run = prompt_optimiser_run
    _store_settings(run, "random_search", {"num_variations": 2})
    optimization_license(False)
    with pytest.raises(ApplicationError) as caught:
        asyncio.run(getattr(activities, entry)({"run_id": str(run.id)}))
    assert caught.value.non_retryable
    assert caught.value.type == "CapabilityDenied"
    assert RecordingAgent.calls == []
    run.refresh_from_db()
    assert run.status == AgentPromptOptimiserRun.Status.PENDING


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


HUGE = 10**15

OUT_OF_RANGE = [
    (
        "protegi",
        {
            "beam_size": 1,
            "num_gradients": 1,
            "errors_per_gradient": 1,
            "prompts_per_gradient": 1,
        },
        "num_rounds",
    ),
    ("promptwizard", {"mutate_rounds": 1, "beam_size": 1}, "refine_iterations"),
]


def _store_settings(run, optimiser_type, configuration):
    run.optimiser_type = optimiser_type
    run.configuration = configuration
    run.status = AgentPromptOptimiserRun.Status.PENDING
    run.save(update_fields=["optimiser_type", "configuration", "status"])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("entry", ["setup_run_activity", "run_optimization_activity"])
@pytest.mark.parametrize("value", [HUGE, 0, -1])
@pytest.mark.parametrize(("optimiser_type", "configuration", "key"), OUT_OF_RANGE)
def test_activity_fails_stored_run_outside_limits_without_retry(
    prompt_optimiser_run,
    activity_env,
    entry,
    value,
    optimiser_type,
    configuration,
    key,
):
    _store_settings(prompt_optimiser_run, optimiser_type, {**configuration, key: value})

    with pytest.raises(ApplicationError) as captured:
        asyncio.run(
            getattr(activities, entry)({"run_id": str(prompt_optimiser_run.id)})
        )

    assert captured.value.non_retryable is True
    assert captured.value.type == "InvalidOptimiserSettings"
    assert f"{key} must be a whole number" in str(captured.value)
    assert RecordingAgent.calls == []
    prompt_optimiser_run.refresh_from_db()
    assert prompt_optimiser_run.status == AgentPromptOptimiserRun.Status.PENDING


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("optimiser_type", "configuration", "expected"),
    [
        ("random_search", {"num_variations": 2}, 2),
        ("random_search", None, 3),
        (
            "promptwizard",
            {"mutate_rounds": 3, "refine_iterations": 2, "beam_size": 2},
            20,
        ),
        ("gepa", {"max_metric_calls": 40}, 40),
    ],
)
def test_valid_settings_run_with_their_trial_count(
    prompt_optimiser_run,
    activity_env,
    monkeypatch,
    optimiser_type,
    configuration,
    expected,
):
    _store_settings(prompt_optimiser_run, optimiser_type, configuration)
    monkeypatch.setattr(
        activities, "get_credentials_for_model", lambda **_kwargs: ("key", "gemini")
    )
    run_id = str(prompt_optimiser_run.id)

    setup = asyncio.run(activities.setup_run_activity({"run_id": run_id}))
    _run_activity(run_id)

    assert setup["total_trials"] == expected
    assert len(RecordingAgent.calls) == 1
    assert RecordingAgent.calls[0]["max_new_trials"] == expected
    assert RecordingAgent.calls[0]["optimizer_config"] == (configuration or {})


@pytest.fixture
def run_outside_limits(prompt_optimiser_run, monkeypatch):
    def no_data_read(_id):
        raise AssertionError("Settings are checked before execution data is read")

    monkeypatch.setattr(
        "simulate.utils.agent_prompt_optimiser.get_full_test_execution_data",
        no_data_read,
    )
    _store_settings(prompt_optimiser_run, "metaprompt", {"num_rounds": HUGE})
    return prompt_optimiser_run


@pytest.mark.django_db
def test_task_fails_run_outside_limits_without_retry(run_outside_limits):
    from simulate.tasks.agent_optimiser_tasks import run_agent_prompt_optimiser_task

    with pytest.raises(ApplicationError) as captured:
        run_agent_prompt_optimiser_task._original_func(str(run_outside_limits.id))

    assert captured.value.non_retryable is True
    assert captured.value.type == "InvalidOptimiserSettings"
    assert "num_rounds must be a whole number" in str(captured.value)
    assert isinstance(captured.value.__cause__, OptimiserSettingsError)
    run_outside_limits.refresh_from_db()
    assert run_outside_limits.status == AgentPromptOptimiserRun.Status.FAILED
    assert "num_rounds must be a whole number" in run_outside_limits.error_message


@pytest.mark.django_db
def test_direct_call_outside_limits_raises_the_settings_error(run_outside_limits):
    from simulate.utils.agent_prompt_optimiser import run_agent_prompt_optimiser

    with pytest.raises(OptimiserSettingsError, match="num_rounds must be a whole"):
        run_agent_prompt_optimiser(str(run_outside_limits.id))


@pytest.mark.django_db
def test_task_still_records_other_value_errors_without_raising(
    prompt_optimiser_run, monkeypatch
):
    from simulate.tasks import agent_optimiser_tasks as tasks

    def missing_key(_run_id):
        raise ValueError("API key not found")

    monkeypatch.setattr(tasks, "run_agent_prompt_optimiser", missing_key)

    tasks.run_agent_prompt_optimiser_task._original_func(str(prompt_optimiser_run.id))

    prompt_optimiser_run.refresh_from_db()
    assert prompt_optimiser_run.status == AgentPromptOptimiserRun.Status.FAILED
    assert prompt_optimiser_run.error_message == "API key not found"
