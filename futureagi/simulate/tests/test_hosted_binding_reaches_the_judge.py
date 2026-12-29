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
from ee.jev.mapping import validate_jev_mapping
from evaluations.engine import instance
from model_hub.utils.eval_input_validation import validate_eval_inputs
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from simulate.services import harness_evals
from simulate.services.harness_call_context import (
    call_context_for,
    takes_call_context,
)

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

# A native call: the gate builds a plain context for it whenever it is on, so `is not None` reads the gate.
NATIVE_CALL = SimpleNamespace(
    id="c1",
    status="completed",
    call_type="outbound",
    simulation_call_type="text",
    phone_number=None,
    started_at=None,
    ended_at=None,
    duration_seconds=18,
    recording_url=None,
    call_summary="",
    ended_reason="",
    error_message=None,
    message_count=3,
    overall_score=None,
    call_metadata={},
    provider_call_data={},
)


def _template(config=None, eval_type="agent", model=None):
    return SimpleNamespace(
        config=config or TEMPLATE_CONFIG,
        eval_type=eval_type,
        organization=None,
        choices=None,
        choice_scores=None,
        multi_choice=False,
        pass_threshold=0.5,
        model=model,
        id="t1",
        name="t",
    )


def _auto_bound(template, model=None):
    """What bind_eval_config stores for the harness's own picks (it runs them on the template's model)."""
    created = MagicMock()
    created.all_objects.filter.return_value.first.return_value = None
    created.objects.create.side_effect = lambda **kwargs: SimpleNamespace(**kwargs)
    with patch.object(harness_evals, "SimulateEvalConfig", created):
        run_test = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")
        return harness_evals.bind_eval_config(run_test, template, {}).config


def _added(template, runtime, model):
    """What the eval group and run test add paths store on a harness run, for an eval run on ``model``."""
    with patch.object(harness_evals, "is_harness_run_test", return_value=True):
        return harness_evals.with_hosted_call_context(
            "run-1",
            normalize_eval_runtime_config(template.config, runtime),
            template,
            model,
        )


EVAL_GROUP_RUNTIME = {"mapping": {}, "reason_column": True, "config": {}, "params": {}}
ADD_PATHS = {
    "auto_bind": _auto_bound,
    "eval_group": lambda template, model=None: _added(
        template, EVAL_GROUP_RUNTIME, model
    ),
    "run_test": lambda template, model=None: _added(template, {}, model),
}
# What each path stores on dev, where nothing turns call context on.
DEV_BINDING = {
    "auto_bind": lambda template: template.config,
    "eval_group": lambda template: normalize_eval_runtime_config(
        template.config, EVAL_GROUP_RUNTIME
    ),
    "run_test": lambda template: normalize_eval_runtime_config(template.config, {}),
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


JEV_TEMPLATE_CONFIG = {**TEMPLATE_CONFIG, "agent_mode": "quick"}
JEV = "jev-latest"


def _jev_accepts(template, binding):
    """The Jev mapping check on the config a Jev eval runs with: the template's, with the binding's run_config
    overrides Jev takes."""
    effective = dict(template.config)
    for key, value in (binding.get("run_config") or {}).items():
        if key in instance._RUNTIME_ALLOWED_KEYS["JevEvaluator"] and value is not None:
            effective[key] = value
    validate_jev_mapping(
        None,
        output="Pass/Fail",
        choice_scores=None,
        multi_choice=False,
        config={**effective, "model": JEV},
    )


@pytest.mark.parametrize(
    "path, model_on",
    [
        ("auto_bind", "template"),
        ("eval_group", "template"),
        ("eval_group", "request"),
        ("run_test", "template"),
        ("run_test", "request"),
    ],
)
def test_a_decision_model_agent_eval_is_bound_as_on_dev(path, model_on):
    template = _template(
        JEV_TEMPLATE_CONFIG, model=JEV if model_on == "template" else None
    )

    binding = ADD_PATHS[path](template, JEV if model_on == "request" else None)

    assert binding == DEV_BINDING[path](template)
    assert not is_enabled(
        effective_data_injection(template.config, binding), "call_context"
    )
    _jev_accepts(template, binding)


ON_IN_RUN_CONFIG = {"run_config": {"data_injection": {"call_context": True}}}


@pytest.mark.parametrize("path", ["eval_group", "run_test"])
@pytest.mark.parametrize(
    "sent",
    [ON_IN_RUN_CONFIG, {"data_injection": {"call_context": True}}],
    ids=["run_config", "top_level"],
)
def test_a_decision_model_eval_saved_with_call_context_keeps_none(path, sent):
    template = _template(JEV_TEMPLATE_CONFIG, model=JEV)
    with patch.object(harness_evals, "is_harness_run_test", return_value=True):
        binding = harness_evals.with_hosted_call_context("run-1", sent, template, None)

    assert "call_context" not in str(binding)
    _jev_accepts(template, binding)


@pytest.mark.parametrize("eval_type", ["code", "llm"])
def test_any_other_eval_saved_with_call_context_keeps_it_as_on_dev(eval_type):
    template = _template(NOT_AGENT[eval_type], eval_type=eval_type)
    with patch.object(harness_evals, "is_harness_run_test", return_value=True):
        binding = harness_evals.with_hosted_call_context(
            "run-1", ON_IN_RUN_CONFIG, template, None
        )

    assert binding == ON_IN_RUN_CONFIG


NOT_AGENT = {
    "llm": {
        "eval_type_id": "CustomPromptEvaluator",
        "rule_prompt": "Is {{output}} polite?",
        "output": "Pass/Fail",
    },
    "code": {
        "eval_type_id": "CustomCodeEval",
        "code": "def evaluate(input, output):\n    return True",
    },
}


@pytest.mark.parametrize("path", sorted(ADD_PATHS))
@pytest.mark.parametrize("eval_type", sorted(NOT_AGENT))
def test_an_eval_that_does_not_read_call_context_is_bound_as_on_dev(path, eval_type):
    template = _template(NOT_AGENT[eval_type], eval_type=eval_type)

    binding = ADD_PATHS[path](template)

    assert binding == DEV_BINDING[path](template)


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

    on = call_context_for(NATIVE_CALL, binding, template) is not None
    assert is_enabled(evaluator.data_injection, "call_context") is on
    assert ("call" in loaded) is on
    assert (HARNESS_CALL_PATH in system_prompt) is on


@pytest.mark.parametrize(
    "template",
    [
        _template(NOT_AGENT["llm"], eval_type="llm"),
        _template(NOT_AGENT["code"], eval_type="code"),
        _template(JEV_TEMPLATE_CONFIG, model=JEV),
    ],
    ids=["llm", "code", "agent_on_jev"],
)
@pytest.mark.parametrize(
    "binding",
    [
        {"run_config": {"data_injection": {"call_context": True}}},
        {"run_config": {"data_injection": {"call_context": True}, "model": JEV}},
        {},
    ],
)
def test_the_gate_is_off_for_an_eval_whose_runtime_takes_no_call_context(
    template, binding
):
    template.config = {**template.config, "data_injection": {"call_context": True}}

    assert call_context_for(NATIVE_CALL, binding, template) is None


@pytest.mark.parametrize(
    "attribute, config_model, takes",
    [("turing_large", "jev-1.14.0", False), ("jev-1.14.0", "turing_large", True)],
)
def test_the_model_is_picked_as_the_engine_picks_it(attribute, config_model, takes):
    # The template's config model comes before its model attribute, as in binding_model and create_eval_instance.
    template = _template({**TEMPLATE_CONFIG, "model": config_model}, model=attribute)

    assert takes_call_context(template, {}, None) is takes
    assert (
        call_context_for(NATIVE_CALL, ON_IN_RUN_CONFIG, template) is not None
    ) is takes


def test_an_agent_eval_bound_onto_a_decision_model_gets_no_call_context():
    binding = {"run_config": {"data_injection": {"call_context": True}, "model": JEV}}

    assert call_context_for(NATIVE_CALL, binding, _template()) is None
    assert call_context_for(NATIVE_CALL, binding, _template(), "gpt-4o") is None
    assert (
        call_context_for(
            NATIVE_CALL,
            {"run_config": {"data_injection": {"call_context": True}}},
            _template(),
            JEV,
        )
        is None
    )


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


TEMPLATE_ON = {"data_injection": {"call_context": True}}


@pytest.mark.parametrize(
    ("binding", "expected"),
    [
        ({}, {"call_context": True}),
        ({"run_config": {"data_injection": None}}, {"call_context": True}),
        (
            {"run_config": {"data_injection": {"variables_only": True}}},
            {"variables_only": True},
        ),
        ({"run_config": {"data_injection": True}}, {}),
        ({"run_config": {"data_injection": ["call_context"]}}, {}),
    ],
)
def test_the_binding_s_data_injection_wins_when_set_and_a_non_mapping_sets_no_flag(
    binding, expected
):
    assert effective_data_injection(TEMPLATE_ON, binding) == expected
