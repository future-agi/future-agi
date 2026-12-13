"""An eval whose input is empty on a call is stored and counted as missing.

The shared evaluator refuses an empty required input with
``MissingEvalInputError``. Both simulation writers (the native executor and
the Temporal activity) store that refusal as a skipped result with the fixed
reason code ``input_missing`` and the names of the empty fields, instead of
an evaluator error. The run page counts it on its own: not evaluated, not
errored, and the per-eval counts still add up to the run's calls.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.choices import DatasetSourceChoices, StatusType
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_input_validation import (
    MissingEvalInputError,
    validate_eval_inputs,
)
from simulate.models import AgentDefinition, Scenarios
from simulate.models.eval_config import SimulateEvalConfig
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution

INPUT_MISSING = "input_missing"

# --- fixtures (copied, not imported, from the other simulate tests) ------------


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Agent under test",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Simulator",
        prompt="You are a caller.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def scenario(db, organization, user, workspace, agent_definition):
    dataset = Dataset.no_workspace_objects.create(
        name="Scenario rows",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    return Scenarios.objects.create(
        name="Scenario",
        description="Scenario under test",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    run_test = RunTest.objects.create(
        name="Run",
        description="Run under test",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test


@pytest.fixture
def test_execution(db, run_test, simulator_agent, agent_definition, scenario):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
        scenario_ids=[str(scenario.id)],
    )


@pytest.fixture
def call_execution(db, test_execution, scenario):
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15551230000",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        call_summary="",
    )


@pytest.fixture
def eval_template(db, organization):
    return EvalTemplate.objects.create(
        name="Summary is grounded",
        config={"prompt": "Judge the summary", "required_keys": ["summary"]},
        organization=organization,
    )


@pytest.fixture
def eval_config(db, run_test, eval_template):
    return SimulateEvalConfig.objects.create(
        name=f"Eval {uuid.uuid4().hex[:6]}",
        eval_template=eval_template,
        run_test=run_test,
        mapping={"summary": "call.call_summary"},
        config={},
        status=StatusType.COMPLETED.value,
    )


TRANSCRIPT_DATA = {
    "transcript": "Hello.",
    "voice_recording": "",
    "assistant_recording": "",
    "customer_recording": "",
    "stereo_recording": "",
    "user_chat_transcript": "",
    "assistant_chat_transcript": "",
}


# --- the error names the empty fields ----------------------------------------


def _template(config):
    return EvalTemplate(name="t", config=config)


@pytest.mark.parametrize(
    ("config", "values", "mapped", "fields"),
    [
        pytest.param(
            {"required_keys": ["summary", "transcript"]},
            {"summary": "", "transcript": "Hello."},
            None,
            ("summary",),
            id="one-required-input-empty",
        ),
        pytest.param(
            {"required_keys": ["a", "b"], "custom_eval": True},
            {"a": "", "b": None},
            None,
            ("a", "b"),
            id="custom-eval-every-input-empty",
        ),
        pytest.param(
            {"required_keys": ["b", "a"], "custom_eval": True},
            {"a": "x"},
            [],
            ("a", "b"),
            id="custom-eval-nothing-mapped",
        ),
    ],
)
def test_missing_input_error_names_the_empty_fields(config, values, mapped, fields):
    with pytest.raises(MissingEvalInputError) as raised:
        validate_eval_inputs(_template(config), values, mapped_keys=mapped)
    assert raised.value.fields == fields


# --- both writers store it as missing, not as an error ------------------------


def _native(eval_config, call_execution):
    from simulate.services.test_executor import TestExecutor

    with (
        patch("simulate.services.test_executor.close_old_connections", lambda: None),
        patch(
            "simulate.services.test_executor.run_eval_func",
            side_effect=_refuse_empty_summary,
        ) as evaluator,
    ):
        TestExecutor()._run_single_simulate_evaluation(
            eval_config, call_execution, dict(TRANSCRIPT_DATA)
        )
    return evaluator


def _activity(eval_config, call_execution):
    from simulate.temporal.activities.xl import _run_single_evaluation

    # The activity imports the evaluator inside the function.
    with (
        patch("simulate.temporal.activities.xl.close_old_connections", lambda: None),
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=_refuse_empty_summary,
        ) as evaluator,
    ):
        _run_single_evaluation(eval_config, call_execution, dict(TRANSCRIPT_DATA))
    return evaluator


def _refuse_empty_summary(*, template, mappings, **_):
    """The shared evaluator's own check, on the inputs the writer sent."""
    validate_eval_inputs(template, mappings)
    raise AssertionError("the empty input should have been refused")


@pytest.mark.django_db
@pytest.mark.parametrize("writer", [_native, _activity], ids=["native", "activity"])
def test_an_empty_input_is_stored_as_missing_not_as_an_error(
    writer, eval_config, call_execution
):
    """The call's summary is empty, so the eval's only input is empty. The
    writer stores a skipped result with the reason code and the field, does
    not raise, and does not mark the eval itself as failed."""
    evaluator = writer(eval_config, call_execution)

    evaluator.assert_called_once()
    call_execution.refresh_from_db()
    stored = call_execution.eval_outputs[str(eval_config.id)]
    assert stored["status"] == "skipped"
    assert stored["reason_code"] == INPUT_MISSING
    assert stored["missing_fields"] == ["summary"]
    assert "summary" in stored["reason"]
    assert stored["output"] is None
    assert "error" not in stored
    assert stored["name"] == eval_config.name
    eval_config.refresh_from_db()
    assert eval_config.status == StatusType.COMPLETED.value


# What the hosted harness filed for this call under a result column.
HARNESS_ROW = {
    "source": "harness",
    "name": "harness verdict",
    "output": "Passed",
    "output_type": "Pass/Fail",
    "reason": "the harness graded it",
}


@pytest.mark.django_db
@pytest.mark.parametrize(
    "held", [False, True], ids=["over_harness_row", "over_placeholder_holding_one"]
)
@pytest.mark.parametrize("writer", [_native, _activity], ids=["native", "activity"])
def test_an_empty_input_on_a_regrade_keeps_the_harness_verdict(
    writer, held, eval_config, call_execution
):
    """A regrade of a harness result column whose input is empty grades
    nothing, so the harness's own verdict stays: under the row itself, and
    put back from a regrade's pending placeholder that holds it."""
    from simulate.utils.verdicts import pending_placeholder

    key = str(eval_config.id)
    call_execution.eval_outputs = {
        key: pending_placeholder(dict(HARNESS_ROW)) if held else dict(HARNESS_ROW)
    }
    call_execution.save(update_fields=["eval_outputs"])

    evaluator = writer(eval_config, call_execution)

    evaluator.assert_called_once()
    call_execution.refresh_from_db()
    assert call_execution.eval_outputs[key] == HARNESS_ROW


@pytest.mark.django_db
@pytest.mark.parametrize(
    "before", ["nothing", "harness_row", "placeholder_holding_one"]
)
def test_record_missing_eval_input_returns_what_it_stored(
    before, eval_config, call_execution
):
    """It returns the row the call now holds for the eval when it wrote one (its
    own row, or the harness row put back from a placeholder), and None when the
    harness row kept its place and nothing was written."""
    from simulate.utils.processing_outcomes import record_missing_eval_input
    from simulate.utils.verdicts import pending_placeholder

    key = str(eval_config.id)
    call_execution.eval_outputs = {
        "nothing": {},
        "harness_row": {key: dict(HARNESS_ROW)},
        "placeholder_holding_one": {key: pending_placeholder(dict(HARNESS_ROW))},
    }[before]
    call_execution.save(update_fields=["eval_outputs"])
    with pytest.raises(MissingEvalInputError) as refused:
        validate_eval_inputs(eval_config.eval_template, {"summary": ""})

    returned = record_missing_eval_input(call_execution, eval_config, refused.value)

    call_execution.refresh_from_db()
    stored = call_execution.eval_outputs[key]
    if before == "nothing":
        assert stored["reason_code"] == INPUT_MISSING
        assert returned == stored
    elif before == "harness_row":
        assert stored == HARNESS_ROW
        assert returned is None
    else:
        assert stored == HARNESS_ROW
        assert returned == HARNESS_ROW


@pytest.mark.django_db
def test_the_explanation_summary_leaves_out_a_call_whose_input_was_missing(
    eval_config, call_execution
):
    """The run's explanation summary clusters the reasons graded calls were given. A
    call whose input was missing has no value to explain, so it is left out, as the
    error row stored for it before was."""
    from simulate.utils.eval_explaination_summary import (
        _collect_eval_data_by_call_execution,
    )
    from simulate.utils.processing_outcomes import (
        build_missing_input_eval_output_payload,
    )

    key, call = str(eval_config.id), str(call_execution.id)
    call_execution.eval_outputs = {
        key: {"output": "Passed", "reason": "grounded", "name": eval_config.name}
    }
    graded = _collect_eval_data_by_call_execution([eval_config], [call_execution])
    assert graded[call][eval_config.name]["eval_value"] == "Passed"

    call_execution.eval_outputs = {
        key: build_missing_input_eval_output_payload(
            eval_name=eval_config.name,
            reason="No input received for 'summary'. Please check your input.",
            fields=["summary"],
            output_type="Pass/Fail",
        )
    }
    missing = _collect_eval_data_by_call_execution([eval_config], [call_execution])
    assert eval_config.name not in missing.get(call, {})


@pytest.mark.django_db
@pytest.mark.parametrize("writer", ["native", "activity"])
def test_another_evaluator_error_is_still_an_error(writer, eval_config, call_execution):
    """Only an empty input is missing. Any other refusal stays an error."""
    target = (
        "simulate.services.test_executor.run_eval_func"
        if writer == "native"
        else "model_hub.views.utils.evals.run_eval_func"
    )
    with (
        patch("simulate.services.test_executor.close_old_connections", lambda: None),
        patch("simulate.temporal.activities.xl.close_old_connections", lambda: None),
        patch(target, side_effect=RuntimeError("model timed out")),
        pytest.raises(RuntimeError),
    ):
        if writer == "native":
            from simulate.services.test_executor import TestExecutor

            TestExecutor()._run_single_simulate_evaluation(
                eval_config, call_execution, dict(TRANSCRIPT_DATA)
            )
        else:
            from simulate.temporal.activities.xl import _run_single_evaluation

            _run_single_evaluation(eval_config, call_execution, dict(TRANSCRIPT_DATA))

    call_execution.refresh_from_db()
    stored = call_execution.eval_outputs[str(eval_config.id)]
    assert stored["status"] == StatusType.FAILED.value
    assert stored["error"] == "error"
    assert "reason_code" not in stored


# --- the run page counts it on its own ----------------------------------------


@pytest.mark.django_db
def test_run_analytics_count_missing_inputs_apart_and_the_counts_add_up(
    test_execution, scenario, eval_config
):
    """Six calls: one passed, one failed, one errored, two with the input
    missing, one never graded. The eval's row shows each on its own, keeps
    the missing inputs out of the evaluated and errored counts, and the
    counts add up to the six calls."""
    from simulate.services.run_results_v3_queries import build_run_analytics

    key = str(eval_config.id)
    missing = {
        "status": "skipped",
        "reason_code": INPUT_MISSING,
        "missing_fields": ["summary"],
        "reason": "No input received for 'summary'. Please check your input.",
        "output": None,
        "output_type": "Pass/Fail",
        "name": eval_config.name,
    }
    stored = [
        {key: {"status": "completed", "output": "Passed", "output_type": "Pass/Fail"}},
        {key: {"status": "completed", "output": "Failed", "output_type": "Pass/Fail"}},
        {key: {"status": "failed", "error": "error", "output": None}},
        {key: missing},
        {key: dict(missing)},
        {},
    ]
    for index, outputs in enumerate(stored):
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            phone_number=f"+1555000000{index}",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            eval_outputs=outputs,
            call_metadata={"eval_started": True, "eval_completed": True},
        )

    analytics = build_run_analytics(test_execution)

    (row,) = [item for item in analytics["evaluations"] if item["id"] == key]
    assert (row["passed"], row["failed"], row["measured"]) == (1, 1, 2)
    assert row["errored"] == 1
    assert row["input_missing"] == 2
    assert row["missing"] == 1
    assert row["measured"] + row["errored"] + row["input_missing"] + row[
        "missing"
    ] == len(stored)


# --- the call is not "passed" when one of its evals never ran ------------------


@pytest.mark.django_db
def test_a_call_with_an_eval_that_never_ran_stays_inconclusive(
    test_execution, scenario, run_test, eval_template, eval_config
):
    """On dev the empty input was an evaluator error, so the call read
    "inconclusive". Stored as missing, it must still not read "passed" because
    another eval passed: the call's outcome, the eval-only outcome and the
    scanned outcome all agree."""
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_queries import run_calls_queryset
    from simulate.services.run_results_v3_scan import scan_call_values

    other = SimulateEvalConfig.objects.create(
        name=f"Eval {uuid.uuid4().hex[:6]}",
        eval_template=eval_template,
        run_test=run_test,
        mapping={"summary": "call.call_summary"},
        config={},
        status=StatusType.COMPLETED.value,
    )
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15550000001",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        eval_outputs={
            str(other.id): {
                "status": "completed",
                "output": "Passed",
                "output_type": "Pass/Fail",
            },
            str(eval_config.id): {
                "status": "skipped",
                "reason_code": INPUT_MISSING,
                "missing_fields": ["summary"],
                "output": None,
                "output_type": "Pass/Fail",
            },
        },
    )

    live = {str(config.id): config for config in (eval_config, other)}
    assert call_outcome(call, live) == "inconclusive"
    row = run_calls_queryset(test_execution).get(id=call.id)
    assert (row.result_outcome, row.result_eval_outcome) == (
        "inconclusive",
        "inconclusive",
    )
    (scanned,) = scan_call_values(test_execution, [], "-started_at")
    assert scanned["result_outcome"] == "inconclusive"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("required_rule", "required"),
    [(False, False), (True, False), (True, True)],
    ids=["rule-off", "rule-on-not-required", "rule-on-required"],
)
def test_a_passed_trial_with_an_eval_that_never_ran_stays_inconclusive(
    settings, test_execution, scenario, eval_config, required_rule, required
):
    """The trial itself passed, but an eval's input was empty, so it never ran.
    Under the required-eval rule too, the call is not scored "passed" without
    it, just as when that eval errored: all three readers say inconclusive."""
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_queries import run_calls_queryset
    from simulate.services.run_results_v3_scan import scan_call_values

    settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
    eval_config.config = {"required": True} if required else {}
    eval_config.save(update_fields=["config"])
    call = CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+15550000002",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        call_metadata={"harness_outcome_status": "passed"},
        eval_outputs={
            str(eval_config.id): {
                "status": "skipped",
                "reason_code": INPUT_MISSING,
                "missing_fields": ["summary"],
                "output": None,
                "output_type": "Pass/Fail",
            },
        },
    )

    assert call_outcome(call, {str(eval_config.id): eval_config}) == "inconclusive"
    row = run_calls_queryset(test_execution).get(id=call.id)
    assert row.result_outcome == "inconclusive"
    (scanned,) = scan_call_values(test_execution, [], "-started_at")
    assert scanned["result_outcome"] == "inconclusive"
