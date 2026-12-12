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
from simulate.models import CallExecution, SimulateEvalConfig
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
        "_get_accessible_eval_template_for_request",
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
            "config": ON,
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
    return run_eval.call_args.kwargs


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
    eval_template.eval_type = "agent"
    eval_template.save(update_fields=["eval_type"])
    eval_config = SimulateEvalConfig.objects.create(
        name=f"hosted {runner}",
        eval_template=eval_template,
        run_test=run_test,
        mapping={"t": "call.transcript"},
        config=ON,
    )

    context = _single_evaluation(runner, eval_config, call_execution, transcript_data)[
        "call_context"
    ]
    loaded = {}
    prompt = _prompt(context, loaded)

    assert isinstance(context, HostedCallContext)
    assert loaded["call"] is context
    assert HARNESS_CALL_PATH in prompt["system_prompt"]
    assert not _read(context, "harness.sub_goals[0:1]").is_error


# Evals that turned call context on but do not read the hosted context: each gets dev's plain call block.
OPTED_IN_NON_TAKERS = {
    "code": ("code", ON),
    "llm": ("llm", ON),
    "agent_on_jev": (
        "agent",
        {
            "run_config": {
                "data_injection": {"call_context": True},
                "model": "jev-latest",
            }
        },
    ),
    # The judge reads run_config.data_injection only, but dev's block reads the top-level flag too.
    "agent_top_level_only": ("agent", {"data_injection": {"call_context": True}}),
}


@pytest.mark.django_db
@pytest.mark.parametrize("runner", ["xl", "test_executor"])
@pytest.mark.parametrize("case", sorted(OPTED_IN_NON_TAKERS))
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_an_opted_in_eval_that_reads_no_hosted_context_gets_dev_s_block(
    runner,
    case,
    run_test,  # noqa: F811
    call_execution,  # noqa: F811
    transcript_data,  # noqa: F811
    eval_template,  # noqa: F811
):
    eval_type, config = OPTED_IN_NON_TAKERS[case]
    eval_template.eval_type = eval_type
    eval_template.save(update_fields=["eval_type"])

    def handed():
        eval_config = SimulateEvalConfig.objects.create(
            name=f"{case} {runner} {uuid4().hex[:6]}",
            eval_template=eval_template,
            run_test=run_test,
            mapping={"t": "call.transcript"},
            config=config,
        )
        return _single_evaluation(runner, eval_config, call_execution, transcript_data)[
            "call_context"
        ]

    # A native call runs dev's own block, untouched by this change.
    on_dev = handed()
    call_execution.call_metadata = {**(call_execution.call_metadata or {}), **_hosted()}
    call_execution.save(update_fields=["call_metadata"])
    on_hosted = handed()

    assert on_dev is not None
    assert type(on_hosted) is dict
    assert on_hosted == on_dev
    assert "harness" not in on_hosted


# What the picker saves when call context is unticked.
UNTICKED = {"run_config": {"data_injection": {"call_context": False}}}


def _unticked_judge_prompt(runner, run, call, transcript, template):
    eval_config = SimulateEvalConfig.objects.create(
        name=f"unticked {runner} {uuid4().hex[:6]}",
        eval_template=template,
        run_test=run,
        mapping={"t": "call.transcript"},
        config=UNTICKED,
    )
    kwargs = _single_evaluation(runner, eval_config, call, transcript)
    # run_eval_func hands the eval its mapped inputs, plus call_context only when it is not None.
    handed = dict(kwargs["mappings"])
    if kwargs["call_context"] is not None:
        handed["call_context"] = kwargs["call_context"]
    prompt = prompt_sent(
        {"rule_prompt": "Judge {{t}}", "data_injection": {"call_context": False}},
        {**handed, "required_keys": ["t"]},
    )
    return kwargs["call_context"], prompt


@pytest.mark.django_db
@pytest.mark.parametrize("runner", ["xl", "test_executor"])
@patch("simulate.services.test_executor.close_old_connections", lambda: None)
@patch("simulate.temporal.activities.xl.close_old_connections", lambda: None)
def test_an_unticked_eval_on_a_hosted_call_is_judged_exactly_as_on_a_native_call(
    runner,
    run_test,  # noqa: F811
    call_execution,  # noqa: F811
    transcript_data,  # noqa: F811
    eval_template,  # noqa: F811
):
    native_context, native = _unticked_judge_prompt(
        runner, run_test, call_execution, transcript_data, eval_template
    )
    call_execution.call_metadata = {**(call_execution.call_metadata or {}), **_hosted()}
    call_execution.save(update_fields=["call_metadata"])
    hosted_context, hosted = _unticked_judge_prompt(
        runner, run_test, call_execution, transcript_data, eval_template
    )

    assert native_context is None
    assert hosted_context is None
    assert hosted == native
    assert HARNESS_CALL_PATH not in hosted["system_prompt"]


@pytest.mark.django_db
def test_an_unticked_eval_in_the_playground_gets_the_call_as_on_dev(
    auth_client, monkeypatch, user, workspace, storage, settings
):
    from simulate.tests.test_harness_versioning_picks import _create, _environment

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    run = _create(_environment(user, workspace, "playground-untick", storage), key="u")
    call = CallExecution.objects.filter(test_execution_id=run.test_execution_id).first()
    monkeypatch.setattr(
        playground,
        "_get_accessible_eval_template_for_request",
        lambda *a, **k: SimpleNamespace(config={}, model=None, eval_type="agent"),
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)

    def sent(config):
        run_eval = Mock(
            return_value={**OK, "model": "", "metadata": {}, "log_id": None}
        )
        monkeypatch.setattr(playground, "run_eval_func", run_eval)
        response = auth_client.post(
            "/model-hub/eval-playground/",
            {
                "template_id": str(uuid4()),
                "call_id": str(call.id),
                "run_test_id": str(call.test_execution.run_test_id),
                "model": "",
                "config": config,
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        return run_eval.call_args.kwargs["call_context"]

    native = sent(UNTICKED)
    call.call_metadata = {**(call.call_metadata or {}), **_hosted()}
    call.save(update_fields=["call_metadata"])
    hosted = sent(UNTICKED)

    # The playground's own call block, as on dev: not the hosted context, nothing from the harness.
    assert type(hosted) is dict
    assert "harness" not in hosted
    assert set(hosted) == set(native)
    assert isinstance(sent(ON), HostedCallContext)
