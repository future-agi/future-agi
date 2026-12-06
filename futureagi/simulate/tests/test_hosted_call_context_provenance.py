"""An eval reads as a hosted call only when the server built its call context from a hosted harness call. The same
keys sent by a caller, as an SDK input or a playground mapping, are plain data and get the prompt they got before."""

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.web.trace_explorer import (
    TraceExploreInput,
    TraceExplorerTool,
    clear_context_data,
    load_context_data,
)
from common.utils.data_injection import HostedCallContext
from ee.evals.llm.agent_evaluator.prompts import HARNESS_CALL_PATH
from ee.evals.llm.agent_evaluator.tests.prompt_capture import (
    CASES,
    GOLDEN,
    NATIVE_CALL,
    prompt_sent,
)
from model_hub.views import separate_evals as playground
from simulate.models import SimulateEvalConfig
from simulate.tests.test_eval_resolver_behavior import (  # noqa: F401  (fixtures)
    agent_definition,
    agent_version,
    call_execution,
    dataset_for_scenario,
    eval_template,
    run_test,
    scenario,
    simulator_agent,
    test_execution,
    transcript_data,
)
from simulate.tests.test_harness_call_context import ON, _hosted

SENT = {**NATIVE_CALL, "harness": {"scenario": {"expected_outcome": "refund"}}}
OK = {"output": "8", "reason": "ok", "output_type": "score"}


def _prompt(call_context, loaded=None):
    evaluator_kwargs, inputs = CASES["explicit_call_native"]
    return prompt_sent(
        dict(evaluator_kwargs), {**inputs, "call_context": call_context}, loaded
    )


def _read(data, query):
    load_context_data("provenance", "call", data)
    try:
        return TraceExplorerTool().execute(
            TraceExploreInput(
                eval_id="provenance", root="call", action="get", query=query
            ),
            ToolContext(user=None, organization=None, workspace=None),
        )
    finally:
        clear_context_data("provenance")


def test_a_harness_key_sent_straight_to_the_evaluator_gets_the_prompt_it_got_before():
    assert _prompt(SENT) == GOLDEN["explicit_call_native"]


@pytest.mark.django_db
def test_a_harness_key_sent_in_a_playground_mapping_gets_the_prompt_it_got_before(
    auth_client, monkeypatch
):
    monkeypatch.setattr(
        playground,
        "_get_accessible_eval_template",
        lambda *a, **k: SimpleNamespace(config={}, model=None),
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(return_value={**OK, "model": "", "metadata": {}, "log_id": None})
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    response = auth_client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(uuid4()),
            "model": "",
            "mapping": {"output": "4", "call_context": SENT},
            "config": {"data_injection": {"call_context": True}},
        },
        format="json",
    )

    assert response.status_code == 200, response.data
    sent = run_eval.call_args.args[1]["call_context"]
    assert sent == SENT
    assert _prompt(sent) == GOLDEN["explicit_call_native"]


def _single_evaluation(runner, eval_config, call, transcript):
    if runner == "xl":
        from model_hub.views.utils import evals as evals_mod
        from simulate.temporal.activities.xl import _run_single_evaluation

        with patch.object(evals_mod, "run_eval_func", return_value=OK) as run_eval:
            _run_single_evaluation(eval_config, call, transcript)
    else:
        from simulate.services.test_executor import TestExecutor

        with patch(
            "simulate.services.test_executor.run_eval_func", return_value=OK
        ) as run_eval:
            TestExecutor()._run_single_simulate_evaluation(
                eval_config, call, transcript
            )
    return run_eval.call_args.kwargs["call_context"]


@pytest.mark.django_db
@pytest.mark.parametrize("runner", ["xl", "test_executor"])
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_a_hosted_call_s_runner_context_reaches_the_judge_as_hosted(
    runner,
    run_test,  # noqa: F811
    call_execution,  # noqa: F811
    transcript_data,  # noqa: F811
    eval_template,  # noqa: F811
):
    call_execution.call_metadata = {**(call_execution.call_metadata or {}), **_hosted()}
    call_execution.save(update_fields=["call_metadata"])
    eval_config = SimulateEvalConfig.objects.create(
        name=f"hosted {runner}",
        eval_template=eval_template,
        run_test=run_test,
        mapping={"t": "call.transcript"},
        config=ON,
    )

    context = _single_evaluation(runner, eval_config, call_execution, transcript_data)
    loaded = {}
    prompt = _prompt(context, loaded)

    assert isinstance(context, HostedCallContext)
    assert loaded["call"] is context
    assert HARNESS_CALL_PATH in prompt["system_prompt"]
    assert not _read(context, "harness.sub_goals[0:1]").is_error
