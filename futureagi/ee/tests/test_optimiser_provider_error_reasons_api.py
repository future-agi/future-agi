"""Real-DB and HTTP integration tests for neutral optimiser provider error reasons.

Verifies that provider failures in DirectEvaluator and FixYourAgent persist
fixed neutral failure reasons into PostgreSQL run steps, run error messages,
and trial records, and return those neutral reasons over the real JWT-authed
agent prompt optimiser and dataset optimization HTTP endpoints without
forwarding raw provider error text.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import litellm
import pytest
from django.db import connection
from rest_framework import status
from rest_framework.test import APIClient

from model_hub.models.dataset_optimization_trial_item import (
    DatasetOptimizationItemEvaluation,
    DatasetOptimizationTrialItem,
)
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.utils.dataset_optimization import store_single_trial
from simulate.models import (
    AgentOptimiser,
    AgentOptimiserRun,
    AgentPromptOptimiserRun,
    AgentPromptOptimiserRunStep,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.utils.agent_prompt_optimiser import (
    create_agent_prompt_optimiser_run_steps,
    get_agent_prompt_optimiser_run_steps,
)
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.requires_ee]

SYNTHETIC_SECRET = "sk-synthetic-not-a-real-key-9999"
SYNTHETIC_ARN = "arn:aws:iam::000000000000:user/synthetic-caller"
PROMPT = "Answer {{q}}"


def _permission_denied_error(message: str) -> litellm.PermissionDeniedError:
    return litellm.PermissionDeniedError(
        message=message,
        llm_provider="bedrock",
        model="bedrock/claude-3-5-sonnet",
        response=httpx.Response(
            status_code=403,
            request=httpx.Request("POST", "https://example.invalid"),
        ),
    )


def _auth_error_with_secret() -> litellm.AuthenticationError:
    return litellm.AuthenticationError(
        message=f"Incorrect API key provided: {SYNTHETIC_SECRET}",
        llm_provider="openai",
        model="gpt-4o",
    )


def _wrapped_permission_error() -> RuntimeError:
    wrapper = RuntimeError(f"Reflection failed with {SYNTHETIC_SECRET}")
    wrapper.__cause__ = _permission_denied_error(
        f"User: {SYNTHETIC_ARN} is not authorized"
    )
    return wrapper


@pytest.fixture
def jwt_client(user, organization, workspace):
    """Real JWT-authenticated client using /accounts/token/ and workspace headers."""
    client = APIClient()
    login_resp = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login_resp.status_code == status.HTTP_200_OK, login_resp.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login_resp.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    clear_workspace_context()
    return client


@pytest.fixture
def agent_run_case(organization, workspace):
    agent = AgentOptimiser.no_workspace_objects.create(
        name="Provider error reasons",
        configuration={},
    )
    analysis = AgentOptimiserRun.no_workspace_objects.create(
        agent_optimiser=agent,
        status="completed",
        input_data={},
        result={},
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Provider error reasons",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
        agent_optimiser=agent,
        status="completed",
    )
    run = AgentPromptOptimiserRun.no_workspace_objects.create(
        name="Provider error reasons",
        agent_optimiser=agent,
        agent_optimiser_run=analysis,
        test_execution=execution,
        optimiser_type="random_search",
        model="gpt-4o-mini",
        status="running",
        configuration={"num_variations": 1},
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Scenario 0",
        source="synthetic",
        organization=organization,
        workspace=workspace,
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="Relevance",
        organization=organization,
        workspace=workspace,
        model="gpt-4o-mini",
        config={"output": "score", "eval_type_id": "LlmEvaluator"},
        output_type_normalized="percentage",
    )
    eval_config = SimulateEvalConfig.no_workspace_objects.create(
        name="Relevance",
        eval_template=template,
        run_test=run_test,
        model="gpt-4o-mini",
        mapping={"question": "q"},
        config={},
    )
    create_agent_prompt_optimiser_run_steps(str(run.id))
    return SimpleNamespace(
        run=run,
        call_id=str(call.id),
        eval_config=eval_config,
        eval_template=template,
    )


@pytest.fixture
def dataset_run_case(organization, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="Provider error dataset",
        organization=organization,
        workspace=workspace,
    )
    column = Column.no_workspace_objects.create(
        name="Answer",
        dataset=dataset,
        data_type="text",
        source="OTHERS",
    )
    run = OptimizeDataset.no_workspace_objects.create(
        name="Provider error dataset",
        organization=organization,
        workspace=workspace,
        column=column,
        optimizer_algorithm=OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
        optimizer_config={"num_variations": 1},
        status=OptimizeDataset.StatusType.RUNNING,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="Relevance",
        organization=organization,
        workspace=workspace,
        model="bedrock/claude-3-5-sonnet",
        config={"output": "score", "eval_type_id": "LlmEvaluator"},
        output_type_normalized="percentage",
    )
    metric = UserEvalMetric.no_workspace_objects.create(
        name="Relevance metric",
        organization=organization,
        workspace=workspace,
        template=template,
        dataset=dataset,
        config={"mapping": {"output": "output"}},
    )
    run.user_eval_template_ids.add(metric)
    eval_config = SimpleNamespace(
        id=str(metric.id),
        name="Relevance",
        eval_template=template,
        mapping={"output": "output"},
        config={},
    )
    return SimpleNamespace(
        run=run,
        metric=metric,
        template=template,
        eval_config=eval_config,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error_factory", "marker"),
    [
        (_auth_error_with_secret, SYNTHETIC_SECRET),
        (
            lambda: _permission_denied_error(
                f"AccessDeniedException: User: {SYNTHETIC_ARN} is not "
                "authorized to perform: bedrock:InvokeModel"
            ),
            SYNTHETIC_ARN,
        ),
    ],
    ids=["auth-error-with-secret", "permission-denied-with-arn"],
)
def test_execution_model_provider_failure_persists_neutral_step_and_run_over_http(
    monkeypatch, jwt_client, agent_run_case, error_factory, marker
):
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")

    from ee.agenthub.fix_your_agent import fix_your_agent
    from ee.agenthub.fix_your_agent.direct_evaluator import ExecutionModelCallFailed

    error = error_factory()

    async def failing_acompletion(**_kwargs):
        raise error

    monkeypatch.setattr(litellm, "acompletion", failing_acompletion)
    monkeypatch.setattr(
        "simulate.views.agent_prompt_optimiser.get_provider_logo_url",
        lambda *_args, **_kwargs: "mock-logo",
    )

    step_dicts = get_agent_prompt_optimiser_run_steps(str(agent_run_case.run.id))
    scenarios = [{"call_execution_id": agent_run_case.call_id, "input": {"q": "hi"}}]
    with pytest.raises(ExecutionModelCallFailed) as failed:
        fix_your_agent.FixYourAgent().optimize(
            initial_agent_prompt=PROMPT,
            scenarios=scenarios,
            eval_configs=[agent_run_case.eval_config],
            optimizer_type="random_search",
            optimizer_config={"num_variations": 1},
            optimization_model="gpt-4o-mini",
            api_key="sk-synthetic-not-a-real-key",
            api_key_provider="openai",
            use_direct_evaluation=True,
            execution_model="gpt-4o",
            agent_optimiser_run_steps=step_dicts,
        )

    assert "provider credentials rejected" in str(failed.value)
    assert marker not in str(failed.value)

    agent_run_case.run.mark_as_failed(error_message=str(failed.value))

    step_2_db = AgentPromptOptimiserRunStep.no_workspace_objects.get(
        agent_prompt_optimiser_run=agent_run_case.run,
        step_number=2,
    )
    assert step_2_db.status == AgentPromptOptimiserRunStep.Status.FAILED
    assert "provider credentials rejected" in (step_2_db.description or "")
    assert marker not in (step_2_db.description or "")

    agent_run_case.run.refresh_from_db()
    assert agent_run_case.run.status == AgentPromptOptimiserRun.Status.FAILED
    assert "provider credentials rejected" in (agent_run_case.run.error_message or "")
    assert marker not in (agent_run_case.run.error_message or "")

    steps_resp = jwt_client.get(
        f"/simulate/api/agent-prompt-optimiser/{agent_run_case.run.id}/steps/"
    )
    assert steps_resp.status_code == status.HTTP_200_OK
    steps_by_num = {row["step_number"]: row for row in steps_resp.data["result"]}
    assert steps_by_num[2]["status"] == "failed"
    assert "provider credentials rejected" in steps_by_num[2]["description"]
    assert marker not in steps_resp.content.decode("utf-8")

    detail_resp = jwt_client.get(
        f"/simulate/api/agent-prompt-optimiser/{agent_run_case.run.id}/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK
    detail = detail_resp.data["result"]
    assert detail["status"] == "failed"
    assert "provider credentials rejected" in detail["error_message"]
    assert marker not in detail_resp.content.decode("utf-8")


@pytest.mark.django_db
def test_baseline_and_step_3_provider_failures_persist_neutral_steps_and_run_over_http(
    monkeypatch, jwt_client, agent_run_case
):
    pytest.importorskip("optuna")
    pytest.importorskip("gepa")

    from ee.agenthub.fix_your_agent import fix_your_agent
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    monkeypatch.setattr(
        DirectEvaluator,
        "evaluate",
        MagicMock(
            side_effect=_permission_denied_error(
                f"User: {SYNTHETIC_ARN} is not authorized"
            )
        ),
    )
    monkeypatch.setattr(
        fix_your_agent.RandomSearchOptimizer,
        "optimize",
        MagicMock(side_effect=_wrapped_permission_error()),
    )
    monkeypatch.setattr(
        "simulate.views.agent_prompt_optimiser.get_provider_logo_url",
        lambda *_args, **_kwargs: "mock-logo",
    )

    step_dicts = get_agent_prompt_optimiser_run_steps(str(agent_run_case.run.id))
    scenarios = [{"call_execution_id": agent_run_case.call_id, "input": {"q": "hi"}}]
    with pytest.raises(RuntimeError) as exc_info:
        fix_your_agent.FixYourAgent().optimize(
            initial_agent_prompt=PROMPT,
            scenarios=scenarios,
            eval_configs=[agent_run_case.eval_config],
            optimizer_type="random_search",
            optimizer_config={"num_variations": 1},
            optimization_model="gpt-4o-mini",
            api_key="sk-synthetic-not-a-real-key",
            api_key_provider="openai",
            use_direct_evaluation=True,
            execution_model="gpt-4o",
            agent_optimiser_run_steps=step_dicts,
        )

    assert "provider credentials rejected" in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    assert SYNTHETIC_SECRET not in str(exc_info.value)
    assert SYNTHETIC_ARN not in str(exc_info.value)

    agent_run_case.run.mark_as_failed(error_message=str(exc_info.value))

    steps_resp = jwt_client.get(
        f"/simulate/api/agent-prompt-optimiser/{agent_run_case.run.id}/steps/"
    )
    assert steps_resp.status_code == status.HTTP_200_OK
    steps_by_num = {row["step_number"]: row for row in steps_resp.data["result"]}
    assert steps_by_num[2]["status"] == "failed"
    assert "provider credentials rejected" in steps_by_num[2]["description"]
    assert steps_by_num[3]["status"] == "failed"
    assert "provider credentials rejected" in steps_by_num[3]["description"]
    steps_wire = steps_resp.content.decode("utf-8")
    assert SYNTHETIC_SECRET not in steps_wire
    assert SYNTHETIC_ARN not in steps_wire

    detail_resp = jwt_client.get(
        f"/simulate/api/agent-prompt-optimiser/{agent_run_case.run.id}/"
    )
    assert detail_resp.status_code == status.HTTP_200_OK
    detail = detail_resp.data["result"]
    assert detail["status"] == "failed"
    assert "provider credentials rejected" in detail["error_message"]
    detail_wire = detail_resp.content.decode("utf-8")
    assert SYNTHETIC_SECRET not in detail_wire
    assert SYNTHETIC_ARN not in detail_wire


@pytest.mark.django_db
def test_direct_evaluator_execution_failure_persists_neutral_not_measured_over_http(
    monkeypatch, jwt_client, dataset_run_case
):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    async def failing_acompletion(**_kwargs):
        raise _auth_error_with_secret()

    monkeypatch.setattr(litellm, "acompletion", failing_acompletion)
    monkeypatch.setattr(
        "tfc.ee_gating.check_ee_feature",
        lambda *_args, **_kwargs: None,
    )

    evaluator = DirectEvaluator(
        user_eval_configs=[dataset_run_case.eval_config],
        execution_model="gpt-4o",
    )
    results = evaluator.evaluate([{"agent_prompt": PROMPT, "input": {"q": "hi"}}])

    assert results[0].measured is False
    expected_reason = "model call failed: provider credentials rejected"
    assert expected_reason in results[0].reason
    assert SYNTHETIC_SECRET not in results[0].reason

    trial = store_single_trial(
        optimization_run=dataset_run_case.run,
        trial_data={
            "prompt": PROMPT,
            "average_score": 0.0,
            "individual_results": {"row-1": results[0].dict()},
        },
        trial_number=0,
        stepper_state={},
        is_baseline=True,
        user_eval_metrics=[dataset_run_case.metric],
    )

    assert not DatasetOptimizationTrialItem.objects.filter(trial=trial).exists()
    trial.refresh_from_db()
    assert SYNTHETIC_SECRET not in repr(trial.metadata)
    assert trial.metadata["not_measured_rows"]["row-1"][0]["reason"] == expected_reason

    scenarios_resp = jwt_client.get(
        f"/model-hub/dataset-optimization/{dataset_run_case.run.id}/"
        f"trial/{trial.id}/scenarios/"
    )
    assert scenarios_resp.status_code == status.HTTP_200_OK
    scenarios_result = scenarios_resp.data["result"]
    assert scenarios_result["table"] == []
    assert scenarios_result["not_measured"] == [
        {"row_id": "row-1", "eval": "Relevance", "reason": expected_reason}
    ]
    assert SYNTHETIC_SECRET not in scenarios_resp.content.decode("utf-8")

    trial_resp = jwt_client.get(
        f"/model-hub/dataset-optimization/{dataset_run_case.run.id}/trial/{trial.id}/"
    )
    assert trial_resp.status_code == status.HTTP_200_OK
    stored_rows = trial_resp.data["result"]["trial"]["metadata"]["not_measured_rows"]
    assert stored_rows["row-1"][0]["reason"] == expected_reason
    assert SYNTHETIC_SECRET not in trial_resp.content.decode("utf-8")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("failure", "expected_reason"),
    [
        ("provider", "provider credentials rejected"),
        ("function", "evaluation failed"),
    ],
)
def test_direct_evaluator_fallback_error_persists_neutral_reason_and_serves_http(
    monkeypatch,
    jwt_client,
    organization,
    workspace,
    dataset_run_case,
    failure,
    expected_reason,
):
    import agentic_eval.core_evals.fi_evals as fi_evals
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    if failure == "provider":
        error = _permission_denied_error(f"User: {SYNTHETIC_ARN} is not authorized")
    else:
        error = ValueError(f"function input: {SYNTHETIC_ARN}")
    fallback_eval = MagicMock()
    fallback_eval.return_value.run.side_effect = error
    monkeypatch.setattr(fi_evals, "LlmEvaluator", fallback_eval, raising=False)
    monkeypatch.setattr(
        "tfc.ee_gating.check_ee_feature",
        lambda *_args, **_kwargs: None,
    )

    real_run_eval = DirectEvaluator._run_eval_with_config

    def _run_eval_closing_connection(self, *args, **kwargs):
        try:
            return real_run_eval(self, *args, **kwargs)
        finally:
            connection.close()

    evaluator = DirectEvaluator(
        user_eval_configs=[dataset_run_case.eval_config],
        execution_model="gpt-4o",
        organization=organization,
        workspace=workspace,
    )
    with (
        patch.object(
            DirectEvaluator,
            "_run_eval_with_config",
            _run_eval_closing_connection,
        ),
        patch("model_hub.views.utils.evals.run_eval_func", side_effect=error),
        patch.object(
            DirectEvaluator,
            "_call_llm_async",
            AsyncMock(return_value="an answer"),
        ),
    ):
        results = evaluator.evaluate([{"agent_prompt": PROMPT, "input": {"q": "hi"}}])

    assert results[0].measured is True
    assert results[0].reason == expected_reason
    assert SYNTHETIC_ARN not in results[0].reason
    assert SYNTHETIC_ARN not in repr(results[0].metadata)

    trial = store_single_trial(
        optimization_run=dataset_run_case.run,
        trial_data={
            "prompt": PROMPT,
            "average_score": results[0].score,
            "individual_results": {"row-1": results[0].dict()},
        },
        trial_number=0,
        stepper_state={},
        is_baseline=True,
        user_eval_metrics=[dataset_run_case.metric],
    )

    item = DatasetOptimizationTrialItem.objects.get(trial=trial, row_id="row-1")
    assert item.reason == expected_reason
    assert SYNTHETIC_ARN not in (item.reason or "")
    assert SYNTHETIC_ARN not in repr(item.metadata)

    item_eval = DatasetOptimizationItemEvaluation.objects.get(
        trial_item=item,
        eval_metric=dataset_run_case.metric,
    )
    assert item_eval.score == 0.0
    assert item_eval.reason == expected_reason
    assert SYNTHETIC_ARN not in (item_eval.reason or "")

    scenarios_resp = jwt_client.get(
        f"/model-hub/dataset-optimization/{dataset_run_case.run.id}/"
        f"trial/{trial.id}/scenarios/"
    )
    assert scenarios_resp.status_code == status.HTTP_200_OK
    scenarios_result = scenarios_resp.data["result"]
    assert [row["id"] for row in scenarios_result["table"]] == [str(item.id)]
    assert scenarios_result["table"][0][str(dataset_run_case.metric.id)] == 0.0
    assert SYNTHETIC_ARN not in scenarios_resp.content.decode("utf-8")

    evals_resp = jwt_client.get(
        f"/model-hub/dataset-optimization/{dataset_run_case.run.id}/"
        f"trial/{trial.id}/evaluations/"
    )
    assert evals_resp.status_code == status.HTTP_200_OK
    eval_table = evals_resp.data["result"]["table"]
    assert eval_table[0]["id"] == str(dataset_run_case.metric.id)
    assert eval_table[0]["score"] == 0.0
    assert SYNTHETIC_ARN not in evals_resp.content.decode("utf-8")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("stage", "expected_reason", "score"),
    [
        ("component", "provider credentials rejected", 0.0),
        ("batch", "evaluation failed", 0.5),
        ("scenario", "evaluation failed", 0.0),
        ("activity", "evaluation failed", 0.0),
        ("collection", "evaluation failed", 0.0),
    ],
)
def test_temporal_simulation_stores_only_neutral_failure_reasons(
    monkeypatch, agent_run_case, stage, expected_reason, score
):
    """Run the actual activity and trial writer with in-process dispatch."""
    from structlog.testing import capture_logs

    import agentic_eval.core_evals.fi_evals as fi_evals
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator
    from simulate.models import ComponentEvaluation, TrialItemResult
    from simulate.utils.agent_prompt_optimiser import store_single_trial as save_trial
    from tfc.temporal.agent_prompt_optimiser import eval_activities

    marker = "synthetic-failed-eval-input"

    class FailingEval:
        def __init__(self, **config):
            pass

        def run(self, **inputs):
            raise _permission_denied_error(marker)

    def unexpected(*args, **kwargs):
        raise ValueError(marker)

    monkeypatch.setattr(fi_evals, "LlmEvaluator", FailingEval, raising=False)
    monkeypatch.setattr(
        SimulationEvaluator,
        "_optimiser_eval_template",
        staticmethod(lambda held: SimpleNamespace(template=held, built_from_row=False)),
    )
    if stage == "batch":
        monkeypatch.setattr(SimulationEvaluator, "_run_eval_with_config", unexpected)
    elif stage == "scenario":
        monkeypatch.setattr(SimulationEvaluator, "_run_evals_batch", unexpected)
    elif stage == "activity":
        monkeypatch.setattr(eval_activities, "_reconstruct_evaluator", unexpected)

    history = {}

    def dispatch(scenario, config):
        result = eval_activities.evaluate_scenario_task(scenario, config)
        workflow_id = scenario["call_execution_id"]
        history[workflow_id] = json.loads(json.dumps(result))
        return SimpleNamespace(id=workflow_id)

    def collect(workflow_id, *, timeout):
        if stage == "collection":
            raise ValueError(marker)
        return {"result": {"result": history[workflow_id], "status": "completed"}}

    monkeypatch.setattr(eval_activities.evaluate_scenario_task, "delay", dispatch)
    monkeypatch.setattr(eval_activities, "get_workflow_result_sync", collect)
    evaluator = SimulationEvaluator(
        user_eval_configs=[agent_run_case.eval_config],
        initial_agent_prompt=PROMPT,
        use_synthetic=False,
        use_temporal_evaluation=True,
    )
    # The optimiser dispatches to Temporal only for a multi-scenario batch.
    inputs = [
        {
            "agent_prompt": PROMPT,
            "existing_transcript": "synthetic conversation",
            "call_execution_id": call_id,
        }
        for call_id in (agent_run_case.call_id, "second-scenario")
    ]
    with capture_logs() as logs:
        result, _ = evaluator.evaluate(inputs)
    assert len(history) == 2
    assert marker not in repr(history)
    assert marker not in repr(logs)
    assert result.score == score
    trial = save_trial(
        prompt_optimiser_run=agent_run_case.run,
        trial_data={
            "prompt": PROMPT,
            "average_score": result.score,
            "individual_results": {agent_run_case.call_id: result.dict()},
        },
        trial_number=0,
        stepper_state={},
        is_baseline=True,
    )
    item = TrialItemResult.objects.get(prompt_trial=trial)
    assert marker not in (item.reason or "")
    assert marker not in repr(item.metadata)
    activity = history[agent_run_case.call_id]
    if stage in ("component", "batch"):
        component = activity["component_evals"][str(agent_run_case.eval_config.id)]
        assert component == {"score": score, "reason": expected_reason}
        stored = ComponentEvaluation.objects.get(trial_item_result=item)
        assert stored.reason == expected_reason
    else:
        if stage != "collection":
            assert activity["reason"] == expected_reason
        assert item.reason == expected_reason
