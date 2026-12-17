"""An agent optimiser call or eval refused unsent is stored as nothing.

A call whose every eval was refused before anything was sent has no score;
nor has a refused eval on a graded call. Neither gets a record (it would read
as a real 0): the trial's metadata notes the call, the refused eval keeps its
own marked entry in the call's metadata, and the trial listing returns both
beside its table. A real 0 is still stored.
"""

import pytest
from rest_framework import status

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentOptimiser,
    AgentOptimiserRun,
    AgentPromptOptimiserRun,
    CallExecution,
    ComponentEvaluation,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
    TrialItemResult,
)
from simulate.utils.agent_prompt_optimiser import (
    store_optimization_results,
    store_single_trial,
)

REFUSAL = "far too long to grade"


@pytest.fixture
def case(db, organization, workspace):
    from types import SimpleNamespace

    agent = AgentOptimiser.no_workspace_objects.create(
        name="Not measured calls", configuration={}
    )
    analysis = AgentOptimiserRun.no_workspace_objects.create(
        agent_optimiser=agent, status="completed", input_data={}, result={}
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Not measured calls", organization=organization, workspace=workspace
    )
    execution = TestExecution.no_workspace_objects.create(
        run_test=run_test, agent_optimiser=agent, status="completed"
    )
    run = AgentPromptOptimiserRun.no_workspace_objects.create(
        name="Not measured calls",
        agent_optimiser=agent,
        agent_optimiser_run=analysis,
        test_execution=execution,
        optimiser_type="random_search",
        model="gpt-4o-mini",
        status="running",
        configuration={},
    )
    calls = []
    for index in range(3):
        scenario = Scenarios.no_workspace_objects.create(
            name=f"Scenario {index}",
            source="synthetic",
            organization=organization,
            workspace=workspace,
        )
        calls.append(
            str(
                CallExecution.no_workspace_objects.create(
                    test_execution=execution, scenario=scenario, status="completed"
                ).id
            )
        )
    configs = []
    for name in ("graded", "refused"):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"{name}-eval",
            organization=organization,
            workspace=workspace,
            model="gpt-4o-mini",
            config={"output": "float"},
        )
        configs.append(
            str(
                SimulateEvalConfig.no_workspace_objects.create(
                    name=name,
                    eval_template=template,
                    run_test=run_test,
                    model="gpt-4o-mini",
                    mapping={},
                    config={},
                ).id
            )
        )
    return SimpleNamespace(run=run, calls=calls, configs=configs)


def _marked():
    return {"score": None, "reason": f"Not measured: {REFUSAL}", "not_measured": True}


def _graded_zero(case):
    """A graded call scored a real 0, with its second eval refused."""
    return {
        "score": 0.0,
        "reason": "Evals: 0.00",
        "metadata": {
            "input": "the prompt",
            "output": "the transcript",
            "component_evals": {
                case.configs[0]: {"score": 0.0, "reason": "a real zero"},
                case.configs[1]: _marked(),
            },
            "not_measured": [{"eval": "refused", "reason": REFUSAL}],
        },
        "measured": True,
    }


def _not_measured(case):
    return {
        "score": 0.0,
        "reason": f"Not measured: {REFUSAL}",
        "metadata": {
            "input": "the prompt",
            "output": "",
            "component_evals": {config: _marked() for config in case.configs},
            "not_measured": [
                {"eval": "graded", "reason": REFUSAL},
                {"eval": "refused", "reason": REFUSAL},
            ],
        },
        "measured": False,
    }


def _store(case, rows, trial_number=1):
    return store_single_trial(
        prompt_optimiser_run=case.run,
        trial_data={
            "prompt": "Answer",
            "average_score": 0.0,
            "individual_results": rows,
        },
        trial_number=trial_number,
        stepper_state={},
    )


@pytest.mark.django_db
def test_a_call_not_measured_gets_no_item_and_a_real_zero_is_still_stored(case):
    trial = _store(
        case,
        {case.calls[0]: _graded_zero(case), case.calls[1]: _not_measured(case)},
    )

    items = list(TrialItemResult.objects.filter(prompt_trial=trial))
    assert [(str(item.call_execution_id), item.score) for item in items] == [
        (case.calls[0], 0.0)
    ]
    evaluations = ComponentEvaluation.objects.filter(trial_item_result=items[0])
    assert [(str(e.eval_config_id), e.score) for e in evaluations] == [
        (case.configs[0], 0.0)
    ]
    trial.refresh_from_db()
    assert set(trial.metadata["not_measured_rows"]) == {case.calls[1]}
    assert (trial.metadata["rows_run"], trial.metadata["rows_measured"]) == (2, 1)


@pytest.mark.django_db
def test_two_stores_of_one_trial_keep_each_call_not_measured(case):
    _store(
        case,
        {case.calls[0]: _graded_zero(case), case.calls[1]: _not_measured(case)},
    )
    trial = _store(case, {case.calls[2]: _not_measured(case)})

    trial.refresh_from_db()
    assert set(trial.metadata["not_measured_rows"]) == {case.calls[1], case.calls[2]}
    assert (trial.metadata["rows_run"], trial.metadata["rows_measured"]) == (3, 1)


@pytest.mark.django_db
def test_the_end_of_run_store_notes_a_call_not_measured(case):
    store_optimization_results(
        case.run,
        {
            "history": [
                {
                    "prompt": "Answer",
                    "average_score": 0.0,
                    "individual_results": {
                        case.calls[0]: _graded_zero(case),
                        case.calls[1]: _not_measured(case),
                    },
                }
            ]
        },
    )

    trial = case.run.trials.get(trial_number=0)
    assert [
        str(item.call_execution_id)
        for item in TrialItemResult.objects.filter(prompt_trial=trial)
    ] == [case.calls[0]]
    assert set(trial.metadata["not_measured_rows"]) == {case.calls[1]}


@pytest.mark.django_db
def test_the_listing_returns_what_was_not_measured_beside_an_unchanged_table(
    auth_client, case
):
    trial = _store(
        case,
        {case.calls[0]: _graded_zero(case), case.calls[1]: _not_measured(case)},
    )
    item = TrialItemResult.objects.get(prompt_trial=trial)

    response = auth_client.get(
        f"/simulate/api/agent-prompt-optimiser/{case.run.id}/"
        f"trial/{trial.id}/scenarios/"
    )

    assert response.status_code == status.HTTP_200_OK
    result = response.data["result"]
    assert [row["id"] for row in result["table"]] == [str(item.id)]
    assert set(result["table"][0]) == {
        "id",
        "input_text",
        "output_text",
        case.configs[0],
    }
    assert result["not_measured"] == [
        {
            "id": str(item.id),
            "row_id": case.calls[0],
            "eval": "refused",
            "reason": REFUSAL,
        },
        {"row_id": case.calls[1], "eval": "graded", "reason": REFUSAL},
        {"row_id": case.calls[1], "eval": "refused", "reason": REFUSAL},
    ]
