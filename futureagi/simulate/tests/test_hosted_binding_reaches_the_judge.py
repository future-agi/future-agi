"""A harness-bound eval's judge sees the hosted call. Each add path's stored binding config goes through the real
`create_eval_instance` and the real `AgentEvaluator.run` with the context the runner builds, and the hosted gate
and the judge read the same `data_injection`, so they cannot disagree. A hosted context also keeps its type through
the steps between the runner and the judge."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ai_tools.tools.web import trace_explorer
from common.utils.data_injection import (
    HostedCallContext,
    effective_data_injection,
    is_enabled,
)
from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.evals.llm.agent_evaluator.prompts import HARNESS_CALL_PATH
from ee.falcon_ai.agent import AgentLoop
from evaluations.engine import instance
from model_hub.utils.eval_input_validation import validate_eval_inputs
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from simulate.services import harness_evals

pytestmark = pytest.mark.unit

TEMPLATE_CONFIG = {
    "eval_type_id": "AgentEvaluator",
    "rule_prompt": "Judge {{conversation}}",
    "output": "Pass/Fail",
    "required_keys": ["conversation"],
}
HOSTED = {
    "id": "c1",
    "status": "completed",
    "transcript": [{"speaker": "agent", "text": "Hi"}],
    "harness": {"scenario": {"expected_outcome": "refund"}, "sub_goals": ["g1"]},
}


def _template(config=None):
    return SimpleNamespace(
        config=config or TEMPLATE_CONFIG,
        organization=None,
        choices=None,
        choice_scores=None,
        multi_choice=False,
        pass_threshold=0.5,
        model=None,
        id="t1",
        name="t",
    )


def _auto_bound(template):
    """What bind_eval_config stores for the harness's own picks."""
    created = MagicMock()
    created.all_objects.filter.return_value.first.return_value = None
    created.objects.create.side_effect = lambda **kwargs: SimpleNamespace(**kwargs)
    with patch.object(harness_evals, "SimulateEvalConfig", created):
        run_test = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")
        return harness_evals.bind_eval_config(run_test, template, {}).config


def _added(template, runtime):
    """What the eval group and run test add paths store on a harness run."""
    with patch.object(harness_evals, "is_harness_run_test", return_value=True):
        return harness_evals.with_hosted_call_context(
            "run-1",
            normalize_eval_runtime_config(template.config, runtime),
            template.config,
        )


ADD_PATHS = {
    "auto_bind": _auto_bound,
    "eval_group": lambda template: _added(
        template, {"mapping": {}, "reason_column": True, "config": {}, "params": {}}
    ),
    "run_test": lambda template: _added(template, {}),
}


def _judge(template, binding, call_context):
    """The real create_eval_instance and run, stopped at the model call: the prompt and what was loaded."""
    with patch.object(instance, "resolve_version", return_value=None):
        evaluator, _ = instance.create_eval_instance(
            AgentEvaluator,
            template,
            config={},
            runtime_config=binding,
            organization_id=None,
            workspace_id=None,
        )
    seen, loaded = {}, {}

    async def fake_run(self, *args, **kwargs):
        seen.update(kwargs)
        loaded.update(
            {
                root: data
                for (eval_id, root), data in trace_explorer._context_store.items()
                if eval_id == evaluator._current_eval_id
            }
        )
        raise RuntimeError("stop at the model call")

    tool_context = SimpleNamespace(organization=None, workspace=None, user=None)
    with (
        patch.object(AgentLoop, "run", fake_run),
        patch.object(AgentEvaluator, "_build_tool_context", return_value=tool_context),
        pytest.raises(ValueError),
    ):
        evaluator.run(
            conversation="agent: Hi",
            call_context=call_context,
            required_keys=["conversation"],
        )
    return evaluator, seen.get("system_prompt_override", ""), loaded


@pytest.mark.parametrize("path", sorted(ADD_PATHS))
@pytest.mark.parametrize(
    "template_config",
    [TEMPLATE_CONFIG, {**TEMPLATE_CONFIG, "data_injection": {"full_row": True}}],
)
def test_each_add_path_s_binding_reaches_the_judge_as_a_hosted_call(
    path, template_config
):
    template = _template(template_config)
    binding = ADD_PATHS[path](template)
    hosted = HostedCallContext(HOSTED)

    evaluator, system_prompt, loaded = _judge(template, binding, hosted)

    assert is_enabled(
        effective_data_injection(template.config, binding), "call_context"
    )
    assert is_enabled(evaluator.data_injection, "call_context")
    assert loaded["call"] is hosted
    assert HARNESS_CALL_PATH in system_prompt


@pytest.mark.parametrize(
    "binding, template_config",
    [
        ({"run_config": {"data_injection": {"call_context": True}}}, TEMPLATE_CONFIG),
        ({"run_config": {"data_injection": {"call_context": False}}}, TEMPLATE_CONFIG),
        (
            {"run_config": {"data_injection": {"call_context": False}}},
            {**TEMPLATE_CONFIG, "data_injection": {"call_context": True}},
        ),
        ({}, {**TEMPLATE_CONFIG, "data_injection": {"call_context": True}}),
        ({"data_injection": {"call_context": True}}, TEMPLATE_CONFIG),
    ],
)
def test_the_gate_and_the_judge_read_the_same_data_injection(binding, template_config):
    template = _template(template_config)

    evaluator, system_prompt, loaded = _judge(
        template, binding, HostedCallContext(HOSTED)
    )

    on = is_enabled(effective_data_injection(template.config, binding), "call_context")
    assert is_enabled(evaluator.data_injection, "call_context") is on
    assert ("call" in loaded) is on
    assert (HARNESS_CALL_PATH in system_prompt) is on


def _chain(call_context, custom_eval):
    """run_eval_func's steps between the runner and the judge: its kwargs, validate_eval_inputs, then run."""
    template = SimpleNamespace(
        config={"required_keys": ["output"], "custom_eval": custom_eval}
    )
    run_kwargs = {"output": "4"}
    if call_context is not None:
        run_kwargs["call_context"] = call_context
    run_kwargs["required_keys"] = ["output"]
    _warning, run_kwargs = validate_eval_inputs(template, run_kwargs)
    evaluator = AgentEvaluator(
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
        rule_prompt="Judge {{output}}",
        data_injection={"call_context": True},
    )
    seen, loaded = {}, {}

    async def fake_run(self, *args, **kwargs):
        seen.update(kwargs)
        loaded.update(
            {
                root: data
                for (eval_id, root), data in trace_explorer._context_store.items()
                if eval_id == evaluator._current_eval_id
            }
        )
        raise RuntimeError("stop at the model call")

    tool_context = SimpleNamespace(organization=None, workspace=None, user=None)
    with (
        patch.object(AgentLoop, "run", fake_run),
        patch.object(AgentEvaluator, "_build_tool_context", return_value=tool_context),
        pytest.raises(ValueError),
    ):
        evaluator.run(**run_kwargs)
    return loaded.get("call"), HARNESS_CALL_PATH in seen.get(
        "system_prompt_override", ""
    )


@pytest.mark.parametrize("custom_eval", [False, True])
def test_a_hosted_context_reaches_the_store_as_the_same_object(custom_eval):
    hosted = HostedCallContext(HOSTED)

    stored, hosted_text = _chain(hosted, custom_eval)

    assert stored is hosted
    assert hosted_text


@pytest.mark.parametrize("custom_eval", [False, True])
def test_the_same_keys_as_plain_json_never_read_as_hosted(custom_eval):
    stored, hosted_text = _chain(dict(HOSTED), custom_eval)

    assert type(stored) is dict
    assert not hosted_text
