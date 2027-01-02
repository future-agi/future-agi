"""Open-build tests for config-backed ask settings, refusals, launch gate, and summary.

Runs without the enterprise folder: exercises named settings placement, refusal codes,
lifted evaluator building (with a stub evaluator class), no-write checks with the real
resolve_version, launch gate separation, check-to-launch immutability, resolved-model
routing into size/usage checks, and summary serialization.
"""

from __future__ import annotations

import copy
import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from evaluations.engine.instance import _RUNTIME_ALLOWED_KEYS
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.views.utils import evals as evals_module
from simulate.models import (
    AgentDefinition,
    Scenarios,
    SimulateAsk,
    SimulateEvalConfig,
    SimulateEvalResult,
)
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.selectors.run_asks import ask_summary
from simulate.serializers.run_ask import AskConfiguredEvalSummarySerializer
from simulate.services import ask_engine, run_asks
from simulate.services.ask_selection import (
    AI_PROVIDERS_SETTINGS_PATH,
    FrozenSelection,
    LaunchRefused,
    SelectionKind,
    launch_gate,
)
from simulate.services.call_evidence import Kind

_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


class _StubEvaluator:
    """Minimal evaluator stand-in for open-build tests; mirrors _model and _effective_model."""

    def __init__(self, **kwargs):
        self.init_kwargs = copy.deepcopy(kwargs)
        self._model = kwargs.get("model")
        self._effective_model = self._model
        self.read_inputs_as_text = False
        self.run_calls = []

    def _evaluate(self, **_):
        raise AssertionError("run() answers for it")

    def run(self, **kwargs):
        self.run_calls.append(kwargs)
        return SimpleNamespace(
            eval_results=[
                {
                    "data": {"score": 1.0, "choice": "Yes"},
                    "failure": False,
                    "reason": "stub ok",
                    "runtime": 0.01,
                    "model": self._model,
                    "metrics": {},
                    "metadata": {},
                }
            ]
        )


def _write_queries(captured) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if q["sql"].lstrip().upper().startswith(_WRITE_PREFIXES)
    ]


def _make_template(
    organization,
    workspace,
    user,
    *,
    model="turing_large",
    config_model=None,
    criteria="Judge {{agent_prompt}}. Answer Yes or No.",
    keys=("agent_prompt",),
    output="choices",
    choices=("Yes", "No"),
    choice_scores=None,
    multi_choice=False,
    pass_threshold=0.5,
    reverse_output=False,
    version_model=None,
    versioned=True,
):
    choice_scores = {"Yes": 1.0, "No": 0.0} if choice_scores is None else choice_scores
    config = {
        "eval_type_id": "AgentEvaluator",
        "output": output,
        "required_keys": list(keys),
        "rule_prompt": criteria,
        "agent_mode": "quick",
        "reverse_output": reverse_output,
    }
    if config_model is not None:
        config["model"] = config_model
    template = EvalTemplate.no_workspace_objects.create(
        name=f"run-eval-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        config=config,
        criteria=criteria,
        choices=list(choices),
        choice_scores=choice_scores,
        multi_choice=multi_choice,
        pass_threshold=pass_threshold,
        model=model,
        visible_ui=True,
    )
    if versioned:
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            prompt_messages=[{"role": "system", "content": criteria}],
            config_snapshot=config,
            criteria=criteria,
            model=model if version_model is None else version_model,
            user=user,
            organization=organization,
            workspace=workspace,
        )
    return template


def _make_run_with_calls(organization, workspace, user, *, count=2):
    agent = AgentDefinition.objects.create(
        agent_name=f"run-eval-agent-{uuid.uuid4().hex[:6]}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="You are a refunds agent.",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = agent.create_version(
        description="You are a refunds agent. Never refund over 100.",
        commit_message="v1",
    )
    version.configuration_snapshot = {
        **(version.configuration_snapshot or {}),
        "description": "You are a refunds agent. Never refund over 100.",
    }
    version.save(update_fields=["configuration_snapshot"])
    simulator = SimulatorAgent.objects.create(
        name=f"run-eval-sim-{uuid.uuid4().hex[:6]}",
        prompt="You are a caller.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name=f"run-eval-scenario-{uuid.uuid4().hex[:6]}",
        description="Customer asks for a refund.",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.GRAPH,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    run_test = RunTest.objects.create(
        name=f"run-eval-run-test-{uuid.uuid4().hex[:6]}",
        description="Run under test",
        agent_definition=agent,
        simulator_agent=simulator,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=count,
        simulator_agent=simulator,
        agent_definition=agent,
        agent_version=version,
        scenario_ids=[str(scenario.id)],
    )
    created_calls = [
        CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            phone_number=f"+15550000{index:02d}",
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.VOICE,
            provider_call_data={"vapi": {"id": f"v{index}"}},
        )
        for index in range(count)
    ]
    return execution, created_calls


def _selection_for(execution, calls, user):
    return FrozenSelection(
        kind=SelectionKind.RUNS,
        call_ids=tuple(str(c.id) for c in calls),
        description={"run_ids": [str(execution.id)], "note": ""},
        agent_definition_id=str(execution.agent_definition_id),
        organization_id=str(execution.run_test.organization_id),
        workspace_id=str(execution.run_test.workspace_id),
        asked_by_id=str(user.id),
    )


@pytest.fixture
def stub_agent_eval():
    """Stand in for AgentEvaluator in open-build runs without reading ee/."""
    with (
        patch("simulate.ee_boundary.agent_evaluator_present", return_value=True),
        patch(
            "simulate.services.ask_engine.agent_criteria_read_context",
            return_value=False,
        ),
        patch(
            "evaluations.engine.registry.get_eval_class",
            return_value=_StubEvaluator,
        ),
        patch.dict(evals_module.__dict__, {"AgentEvaluator": _StubEvaluator}),
    ):
        yield


# --- Named settings placement table & engine-key-gain guard -------------------------


def test_condition2_placement_table_matches_engine_allowed_keys_and_binding_inputs():
    engine_keys = _RUNTIME_ALLOWED_KEYS["AgentEvaluator"]
    placements = ask_engine.AGENT_SETTING_PLACEMENTS

    assert set(placements) == engine_keys
    assert set(ask_engine.CARRIED_RUN_CONFIG_KEYS) == {
        "model",
        "agent_mode",
        "check_internet",
        "tools",
        "knowledge_base_id",
        "knowledge_bases",
        "summary",
        "model_params",
        "reasoning_effort",
    }
    assert set(ask_engine.REFUSED_DIFF_RUN_CONFIG_CODES) == {
        "output_type",
        "choices",
        "choice_scores",
        "multi_choice",
        "reverse_output",
        "pass_threshold",
    }
    assert set(ask_engine.REFUSED_ENABLED_RUN_CONFIG_CODES) == {"data_injection"}
    assert set(ask_engine.CARRIED_CONFIG_INPUTS) == {
        "eval_config.model",
        "config.model",
        "eval_config.kb_id",
    }
    from simulate.services.eval_config_repair import EVALUATOR_WRITTEN_KEYS

    nested_buckets = [
        set(ask_engine.REFUSED_PRESENT_NESTED_CONFIG_CODES),
        set(ask_engine.REFUSED_DIFF_NESTED_CONFIG_CODES),
        set(ask_engine.ENGINE_OVERWRITTEN_NESTED_CONFIG_KEYS),
        set(ask_engine.NEVER_CARRIED_NESTED_CONFIG_KEYS),
        set(ask_engine.LEGACY_IGNORED_NESTED_CONFIG_KEYS),
    ]
    assert EVALUATOR_WRITTEN_KEYS <= set().union(*nested_buckets)
    assert sum(len(b) for b in nested_buckets) == len(set().union(*nested_buckets))
    # Disjoint and exhaustive over engine keys.
    buckets = [
        set(ask_engine.CARRIED_RUN_CONFIG_KEYS),
        set(ask_engine.REFUSED_DIFF_RUN_CONFIG_CODES),
        set(ask_engine.REFUSED_ENABLED_RUN_CONFIG_CODES),
    ]
    assert set().union(*buckets) == engine_keys
    assert sum(len(b) for b in buckets) == len(engine_keys)
    for _key, (placement, reason) in placements.items():
        assert placement in (
            "carried",
            "refused_when_different",
            "refused_when_enabled",
        )
        assert isinstance(reason, str) and reason.strip()


def test_condition2_all_refusal_codes_are_distinct():
    all_codes = [
        *ask_engine.REFUSED_DIFF_RUN_CONFIG_CODES.values(),
        *ask_engine.REFUSED_ENABLED_RUN_CONFIG_CODES.values(),
        *ask_engine.REFUSED_PRESENT_NESTED_CONFIG_CODES.values(),
        *ask_engine.REFUSED_DIFF_NESTED_CONFIG_CODES.values(),
        ask_engine.REFUSAL_NESTED_CONFIG_UNSUPPORTED,
        ask_engine.REFUSAL_UNKNOWN_DECISION_MODEL,
        ask_engine.REFUSAL_ENTITLEMENT_DENIED,
        ask_engine.REFUSAL_MAPPING_ERROR,
        ask_engine.REFUSAL_MISSING_KEY,
        ask_engine.REFUSAL_DECISION_MODEL_UNSUPPORTED,
        ask_engine.REFUSAL_EVAL_BUILD_FAILED,
    ]
    assert len(all_codes) == len(set(all_codes))


def test_ruling2_simulate_has_no_model_source_precedence_logic():
    source = inspect.getsource(ask_engine) + inspect.getsource(run_asks)
    assert "resolve_binding_model" not in source
    assert "binding_model" not in source


# --- Carried settings & exact call parity with test_executor ------------------------


@pytest.mark.django_db
def test_condition1_and_3_carried_settings_match_run_executor_and_never_copy_whole_config(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    kb = KnowledgeBaseFile.objects.create(
        name="Refund Policy KB",
        organization=organization,
        workspace=workspace,
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        kb_id=kb,
        error_localizer=True,
        filters={"scenario": "vip"},
        config={
            # Simulate harness_evals copying template bloat + top-level model.
            "model": "gpt-4o-mini",
            "rule_prompt": "STALE_COPIED_TEMPLATE_PROMPT_MUST_NOT_TRAVEL",
            "few_shot_examples": [{"input": "x", "output": "Yes"}],
            "unrelated_blob": "x" * 2048,
            "run_config": {
                "model": "claude-3-5-sonnet",
                "agent_mode": "deep",
                "check_internet": False,
                "tools": {"web_search": False, "kb": True},
                "knowledge_base_id": "run-kb-id",
                "knowledge_bases": ["kb-a", "kb-b"],
                "summary": {"type": "detailed"},
                "model_params": {"temperature": 0.3, "max_tokens": 2048},
                "reasoning_effort": "low",
                "unknown_extra_key": "must-not-be-copied",
            },
        },
    )

    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )

    # Resolved model came from the lifted builder (_StubEvaluator received run_config["model"]).
    assert defn.model == "claude-3-5-sonnet"
    assert defn.eval_config_id == str(eval_config.id)

    stored = defn.as_json()
    assert "STALE_COPIED_TEMPLATE_PROMPT_MUST_NOT_TRAVEL" not in str(stored)
    assert "unrelated_blob" not in str(stored)
    assert "unknown_extra_key" not in str(stored)
    assert "few_shot_examples" not in str(stored)

    # Build BOTH calls — the run's executor and the ask — on the exact same eval_config
    # and compare their model argument, kb_id argument, and carried runtime settings.
    from simulate.services.test_executor import TestExecutor

    run_captured = {}

    def fake_executor_run_eval_func(*args, **kwargs):
        run_captured["config"] = copy.deepcopy(kwargs.get("config"))
        run_captured["model"] = kwargs.get("model")
        run_captured["kb_id"] = kwargs.get("kb_id")
        return {
            "output": {"choice": "Yes", "score": 1.0},
            "reason": "ok",
            "metadata": {},
        }

    # Scenarios without a backing Dataset return None for dataset__column_order;
    # keep scenario_ids empty for this executor call so chain.from_iterable sees [].
    execution.scenario_ids = []
    execution.save(update_fields=["scenario_ids"])
    executor = TestExecutor.__new__(TestExecutor)
    with (
        patch("simulate.services.test_executor.close_old_connections"),
        patch(
            "simulate.services.test_executor.run_eval_func", fake_executor_run_eval_func
        ),
    ):
        executor._run_single_simulate_evaluation(eval_config, calls[0], {})

    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
        patch("simulate.services.ask_engine._too_large", return_value=False),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )
        row = SimulateEvalResult.objects.get(ask=ask)
        ask_captured = {}

        def fake_ask_run_eval_func(config, mappings, template, org, **kwargs):
            ask_captured["config"] = copy.deepcopy(config)
            ask_captured["model"] = kwargs.get("model")
            ask_captured["kb_id"] = kwargs.get("kb_id")
            ask_captured["with_examples"] = kwargs.get("with_examples")
            ask_captured["read_inputs_as_text"] = kwargs.get("read_inputs_as_text")
            return {
                "output": {"choice": "Yes", "score": 1.0},
                "reason": "ok",
                "metadata": {},
            }

        with patch(
            "simulate.services.ask_engine.run_eval_func", fake_ask_run_eval_func
        ):
            ask_engine.grade_row(str(row.id))

    # Direct call-to-call comparison between the run's executor and the ask.
    assert ask_captured["model"] == run_captured["model"] == "gpt-4o"
    assert str(ask_captured["kb_id"]) == str(run_captured["kb_id"]) == str(kb.id)
    assert (
        ask_captured["config"]["model"]
        == run_captured["config"]["model"]
        == "gpt-4o-mini"
    )
    expected_carried = {
        key: run_captured["config"]["run_config"][key]
        for key in ask_engine.CARRIED_RUN_CONFIG_KEYS
    }
    assert ask_captured["config"]["run_config"] == expected_carried
    assert ask_captured["config"]["run_config"]["check_internet"] is False
    # An ask never carries examples, media as media, error_localizer, or whole config bloat.
    assert "unrelated_blob" not in ask_captured["config"]
    assert "unknown_extra_key" not in ask_captured["config"]["run_config"]
    assert ask_captured["with_examples"] is False
    assert ask_captured["read_inputs_as_text"] is True
    assert "error_localizer" not in ask_captured


# --- Unsupported settings & build refusals: one test per refusal code ---------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("config_patch", "expected_code"),
    [
        (
            {"run_config": {"output_type": "score"}},
            "eval_setting_output_type_unsupported",
        ),
        (
            {"run_config": {"choices": ["Pass", "Fail"]}},
            "eval_setting_choices_unsupported",
        ),
        (
            {"run_config": {"choice_scores": {"Yes": 0.5, "No": 0.0}}},
            "eval_setting_choice_scores_unsupported",
        ),
        (
            {"run_config": {"multi_choice": True}},
            "eval_setting_multi_choice_unsupported",
        ),
        (
            {"run_config": {"reverse_output": True}},
            "eval_setting_reverse_output_unsupported",
        ),
        (
            {"run_config": {"pass_threshold": 0.8}},
            "eval_setting_pass_threshold_unsupported",
        ),
        (
            {"pass_threshold": 0.8},
            "eval_setting_pass_threshold_unsupported",
        ),
        (
            {"run_config": {"data_injection": {"full_row": True}}},
            "eval_setting_data_injection_unsupported",
        ),
        (
            {"run_config": {"data_injection": {"span_context": True}}},
            "eval_setting_data_injection_unsupported",
        ),
        (
            {"run_config": {"data_injection": {"trace_context": True}}},
            "eval_setting_data_injection_unsupported",
        ),
        (
            {"run_config": {"data_injection": {"session_context": True}}},
            "eval_setting_data_injection_unsupported",
        ),
        (
            {
                "run_config": {
                    "data_injection": {"call_context": True, "full_row": True}
                }
            },
            "eval_setting_data_injection_unsupported",
        ),
        (
            {"run_config": {"data_injection": True}},
            "eval_setting_data_injection_unsupported",
        ),
        (
            {"data_injection": {"full_row": True}},
            "eval_setting_data_injection_unsupported",
        ),
    ],
    ids=[
        "output_type",
        "choices",
        "choice_scores",
        "multi_choice",
        "reverse_output",
        "pass_threshold_run_config",
        "pass_threshold_top_level",
        "data_injection_run_config_full_row",
        "data_injection_run_config_span_context",
        "data_injection_run_config_trace_context",
        "data_injection_run_config_session_context",
        "data_injection_run_config_call_context_plus_full_row",
        "data_injection_run_config_non_mapping",
        "data_injection_top_level_full_row",
    ],
)
def test_condition4_unsupported_settings_refused_with_distinct_codes(
    organization, workspace, user, stub_agent_eval, config_patch, expected_code
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        config=config_patch,
    )

    with pytest.raises(LaunchRefused) as refused:
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )

    assert refused.value.code == expected_code


@pytest.mark.django_db
def test_condition4_matching_template_values_and_variables_only_are_not_refused(
    organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(
        organization,
        workspace,
        user,
        choices=("Yes", "No"),
        choice_scores={"Yes": 1.0, "No": 0.0},
        multi_choice=False,
        pass_threshold=0.5,
        reverse_output=False,
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={
            "pass_threshold": 0.5,
            "data_injection": {"full_row": True},
            "run_config": {
                "output_type": "choices",
                "choices": ["Yes", "No"],
                "choice_scores": {"Yes": 1, "No": 0},
                "multi_choice": False,
                "reverse_output": False,
                "pass_threshold": 0.5,
                # Explicit run_config dict overrides top-level data_injection (matches test_executor.py).
                "data_injection": {"full_row": False, "variables_only": True},
            },
        },
    )

    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )

    assert defn.model == "gpt-4o"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("resolved_model",),
    [("jev-latest",), ("decision/openai/gpt-6-luna-decisions",), ("jev-custom",)],
    ids=["decision_model", "decision_prefix", "jev_prefix"],
)
def test_ruling4_refuses_on_model_read_back_not_evaluator_class(
    organization, workspace, user, stub_agent_eval, resolved_model
):
    """Even when a non-Jev evaluator class returns a decision/prefix _model, ask refuses it."""
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )

    stub_instance = _StubEvaluator(model=resolved_model)
    with (
        patch(
            "simulate.services.ask_engine.build_eval_instance",
            return_value=stub_instance,
        ),
        pytest.raises(LaunchRefused) as refused,
    ):
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )

    assert refused.value.code == ask_engine.REFUSAL_DECISION_MODEL_UNSUPPORTED


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("exc_factory", "described", "expected_code", "expect_settings_path"),
    [
        (
            lambda: ValueError("unknown"),
            {"code": "JEV_MODEL_UNKNOWN", "message": "Unknown decision model."},
            "eval_unknown_decision_model",
            False,
        ),
        (
            lambda: ValueError("unknown-decision"),
            {"code": "DECISION_MODEL_UNKNOWN", "message": "Unknown decision model."},
            "eval_unknown_decision_model",
            False,
        ),
        (
            lambda: _capability_denied("EE_CODE_UNAVAILABLE"),
            None,
            "JEV_UNAVAILABLE",
            False,
        ),
        (
            lambda: _capability_denied("plan_denied"),
            None,
            "eval_entitlement_denied",
            False,
        ),
        (
            lambda: PermissionError("not entitled"),
            None,
            "eval_entitlement_denied",
            False,
        ),
        (
            lambda: ValueError("bad mapping"),
            {"code": "JEV_SCORE_LEVELS_REQUIRED", "message": "Levels required."},
            "eval_mapping_error",
            False,
        ),
        (
            lambda: _missing_provider_key_error(),
            None,
            "eval_missing_key",
            True,
        ),
        (
            lambda: _invalid_custom_model_key_error(),
            None,
            "eval_missing_key",
            True,
        ),
        (
            lambda: RuntimeError("gateway missing key"),
            {"code": "DECISION_KEY_MISSING", "message": "Missing provider key."},
            "eval_missing_key",
            True,
        ),
        (
            lambda: ValueError("No API key found for organization org-1"),
            None,
            "eval_missing_key",
            True,
        ),
        (
            lambda: RuntimeError("secret-key-must-never-leak-98765"),
            None,
            "eval_build_failed",
            False,
        ),
    ],
    ids=[
        "jev_model_unknown",
        "decision_model_unknown",
        "capability_denied_ee_unavailable",
        "capability_denied_plan",
        "permission_error",
        "mapping_error",
        "missing_provider_key_error",
        "invalid_custom_model_key_error",
        "decision_key_missing",
        "no_api_key_found_value_error",
        "unexpected_build_error",
    ],
)
def test_ruling4_engine_build_refusals_translated_to_distinct_codes(
    organization,
    workspace,
    user,
    stub_agent_eval,
    exc_factory,
    described,
    expected_code,
    expect_settings_path,
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )

    patches = [
        patch(
            "simulate.services.ask_engine.build_eval_instance",
            side_effect=exc_factory(),
        )
    ]
    if described is not None:
        patches.append(
            patch(
                "simulate.services.ask_engine.describe_jev_error",
                return_value=described,
            )
        )
    with (
        patches[0],
        patches[1]
        if len(patches) > 1
        else patch.object(ask_engine.logger, "warning") as warn_spy,
        pytest.raises(LaunchRefused) as refused,
    ):
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )

    assert refused.value.code == expected_code
    if expect_settings_path:
        assert refused.value.details.get("settings_path") == AI_PROVIDERS_SETTINGS_PATH
    if expected_code == "eval_build_failed":
        assert "secret-key-must-never-leak-98765" not in refused.value.message
        warn_spy.assert_called_once()
        logged_text = str(warn_spy.call_args)
        assert "RuntimeError" in logged_text
        assert "secret-key-must-never-leak-98765" not in logged_text


def _capability_denied(reason_code: str):
    from tfc.capabilities.errors import CapabilityDenied

    return CapabilityDenied(
        feature_id="jev_models", reason_code=reason_code, detail="Denied."
    )


def _missing_provider_key_error():
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )

    return MissingProviderKeyError("typesafe")


def _invalid_custom_model_key_error():
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        InvalidCustomModelKeyError,
    )

    return InvalidCustomModelKeyError("bad-key", "openai")


# --- Lifted build helper does nothing that matters & writes zero SQL ----------------


@pytest.mark.django_db
def test_ruling1_and_3_build_does_no_writes_with_real_resolver_and_calls_no_client_or_emitter(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=2)
    template = _make_template(
        organization, workspace, user, model="turing_large", version_model="gpt-4o-mini"
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={"run_config": {"agent_mode": "deep"}},
    )

    sel = _selection_for(execution, calls, user)
    # Billing V2 creates an org's subscription row on its first admission read;
    # create it first so the measured build writes nothing of its own.
    try:
        from ee.cloud.billing import billing_v2_views
    except ImportError:
        billing_v2_views = None
    if billing_v2_views is not None:
        billing_v2_views._subscription(organization)

    def _forbidden(*args, **kwargs):
        raise AssertionError("must not be called while building evaluator")

    with (
        patch.object(_StubEvaluator, "run", side_effect=_forbidden),
        patch(
            "model_hub.views.utils.evals.log_and_deduct_cost_for_api_request",
            side_effect=_forbidden,
        ),
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        # 1. Check: zero INSERT/UPDATE/DELETE SQL with the real resolve_version.
        with CaptureQueriesContext(connection) as check_queries:
            defn = ask_engine.configured_eval(
                "q1",
                template,
                modality="voice",
                mapping={"agent_prompt": "agent_instructions"},
                eval_config=eval_config,
                organization=organization,
                workspace=workspace,
            )
            checked = run_asks.check_run_ask(sel, [defn], organization=organization)
        assert checked["refusal"] is None
        assert _write_queries(check_queries) == []

        # 2. Build at launch (_configured_template): zero INSERT/UPDATE/DELETE SQL with real resolve_version.
        with CaptureQueriesContext(connection) as launch_build_queries:
            loaded_template, version = ask_engine._configured_template(
                defn, organization, workspace.id
            )
        assert loaded_template.id == template.id
        assert version == 1
        assert _write_queries(launch_build_queries) == []


# --- Launch gate, scoped lookup, edit between check & launch ------------------------


@pytest.mark.django_db
def test_condition6_launched_row_with_config_model_differing_from_template_passes_gate(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(
        organization,
        workspace,
        user,
        model="turing_large",
        version_model="turing_large",
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )

    question = ask.questions[0]
    assert question["model"] == "gpt-4o"
    assert question["template_model"] == "turing_large"
    assert question["version_model"] == "turing_large"
    # Gate passes even though config model != template model.
    assert ask_engine._as_launched(template, question, organization.id, workspace.id)

    # Editing version.model in place trips the launch gate.
    EvalTemplateVersion.objects.filter(eval_template=template, is_default=True).update(
        model="claude-3-5-sonnet"
    )
    assert not ask_engine._as_launched(
        template, question, organization.id, workspace.id
    )


@pytest.mark.django_db
def test_condition7_config_edited_between_check_and_launch_refused_and_immutable_after_launch(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=2)
    template = _make_template(organization, workspace, user, model="turing_large")
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={"run_config": {"agent_mode": "quick"}},
    )
    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )

    # Edit config between check and launch -> refused as question_changed, writes nothing.
    eval_config.config = {"run_config": {"agent_mode": "deep"}}
    eval_config.save(update_fields=["config"])

    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue") as queued,
        pytest.raises(LaunchRefused) as refused,
    ):
        ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=2,
            answers_required=True,
        )

    assert refused.value.code == "question_changed"
    assert "changed" in refused.value.message.lower()
    assert SimulateAsk.objects.count() == 0
    assert SimulateEvalResult.objects.count() == 0
    queued.assert_not_called()

    # Re-check with edited config, launch, THEN edit config again -> grades with stored inputs.
    fresh_defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [fresh_defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=2,
            answers_required=True,
        )

    eval_config.model = "turing_flash"
    eval_config.config = {"run_config": {"agent_mode": "quick"}}
    eval_config.save(update_fields=["model", "config"])

    seen = []

    def fake_run_eval_func(config, mappings, template, org, **kwargs):
        seen.append((copy.deepcopy(config), kwargs.get("model")))
        return {
            "output": {"choice": "Yes", "score": 1.0},
            "reason": "ok",
            "metadata": {},
        }

    rows = list(SimulateEvalResult.objects.filter(ask=ask))
    with (
        patch("simulate.services.ask_engine._too_large", return_value=False),
        patch("simulate.services.ask_engine.run_eval_func", fake_run_eval_func),
    ):
        for row in rows:
            ask_engine.grade_row(str(row.id))

    assert len(seen) == 2
    for cfg, passed_model in seen:
        assert passed_model == "gpt-4o"
        assert cfg["run_config"]["agent_mode"] == "deep"


@pytest.mark.django_db
def test_ruling5_built_once_at_check_once_at_launch_never_per_row(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=5)
    template = _make_template(organization, workspace, user)
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    sel = _selection_for(execution, calls, user)

    real_build = evals_module.build_eval_instance
    with patch(
        "simulate.services.ask_engine.build_eval_instance", side_effect=real_build
    ) as build_spy:
        defn = ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )
        assert build_spy.call_count == 1

        build_spy.reset_mock()
        with (
            patch("simulate.services.ask_engine.launch_gate"),
            patch("simulate.services.ask_engine._queue"),
        ):
            ask = ask_engine.launch_ask(
                sel,
                [defn],
                organization=organization,
                workspace_id=workspace.id,
                asked_by=user,
                accepted_credits=None,
                accepted_answers=5,
                answers_required=True,
            )
        assert build_spy.call_count == 1

        build_spy.reset_mock()
        with (
            patch("simulate.services.ask_engine._too_large", return_value=False),
            patch(
                "simulate.services.ask_engine.run_eval_func",
                return_value={
                    "output": {"choice": "Yes", "score": 1.0},
                    "reason": "ok",
                    "metadata": {},
                },
            ),
        ):
            for row in SimulateEvalResult.objects.filter(ask=ask):
                ask_engine.grade_row(str(row.id))
        assert build_spy.call_count == 0


@pytest.mark.django_db
def test_ruling5_http_check_and_launch_each_build_evaluator_once(
    auth_client, organization, workspace, user, stub_agent_eval
):
    from django.test import TestCase

    execution, _ = _make_run_with_calls(organization, workspace, user, count=2)
    template = _make_template(organization, workspace, user)
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    question = {
        "configured_eval": {
            "name": template.name,
            "eval_config_id": str(eval_config.id),
        },
        "mapping": {"agent_prompt": "agent_instructions"},
    }
    selection_body = {"kind": "runs"}
    real_build = evals_module.build_eval_instance

    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch(
            "simulate.services.ask_selection._usage_check",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch("simulate.services.ask_engine._queue"),
        patch(
            "simulate.services.ask_engine.build_eval_instance", side_effect=real_build
        ) as build_spy,
    ):
        checked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {"selection": selection_body, "questions": [question]},
            format="json",
        )
        assert checked.status_code == 200, checked.data
        assert build_spy.call_count == 1
        fingerprint = checked.data["questions"][0]["fingerprint"]

        build_spy.reset_mock()
        with TestCase.captureOnCommitCallbacks(execute=True):
            launched = auth_client.post(
                f"/simulate/v3/test-executions/{execution.id}/asks/",
                {
                    "selection": selection_body,
                    "questions": [question],
                    "accepted": {
                        "requested": 2,
                        "credits_estimate": None,
                        "answers": 2,
                        "fingerprints": [fingerprint],
                    },
                    "launch_key": str(uuid.uuid4()),
                },
                format="json",
            )
        assert launched.status_code == 201, launched.data
        assert build_spy.call_count == 1


# --- Size check and usage check receive resolved model alone ------------------------


@pytest.mark.django_db
def test_condition8_size_and_usage_checks_receive_resolved_model_alone(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="turing_small",
        config={"run_config": {"model": "turing_flash", "agent_mode": "deep"}},
    )
    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    assert defn.model == "turing_flash"

    # Usage check receives resolved model alone (no template or runtime_config).
    seen_usage_calls = []

    def capture_api_call_type(model, *args, **kwargs):
        seen_usage_calls.append((model, args, kwargs))
        return "turing_flash_evaluator"

    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch(
            "sdk.utils.helpers._get_api_call_type", side_effect=capture_api_call_type
        ),
        patch(
            "simulate.ee_boundary.eval_usage_check",
            return_value=SimpleNamespace(allowed=True),
        ) as meter,
    ):
        launch_gate(
            organization=organization,
            workspace_id=workspace.id,
            questions=[defn.as_question()],
            answers=1,
            priced_answers=0,
        )

    assert seen_usage_calls == [("turing_flash", (), {})]
    meter.assert_called_once_with(organization.id, "turing_flash_evaluator")

    # Size check during grading receives resolved model alone.
    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )
    row = SimulateEvalResult.objects.get(ask=ask)
    with patch(
        "simulate.services.ask_engine._too_large", return_value=True
    ) as too_large:
        ask_engine.grade_row(str(row.id))

    too_large.assert_called_once()
    assert too_large.call_args.args[0] == "turing_flash"
    row.refresh_from_db()
    assert (row.state, row.cause) == (SimulateEvalResult.State.UNMEASURED, "too_large")


# --- Summary serves eval_config_id together with applied_settings -------------------


@pytest.mark.django_db
def test_condition9_summary_serves_config_id_and_applied_settings(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    kb = KnowledgeBaseFile.objects.create(
        name="Refund KB", organization=organization, workspace=workspace
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        kb_id=kb,
        config={
            "run_config": {
                "agent_mode": "deep",
                "check_internet": True,
                "summary": {"type": "concise"},
            }
        },
    )
    with_cfg = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    by_name = ask_engine.configured_eval(
        "q2",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        organization=organization,
        workspace=workspace,
    )
    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [with_cfg, by_name],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=2,
            answers_required=True,
        )

    summary = ask_summary(ask)
    q1_cfg = summary["questions"][0]["configured_eval"]
    q2_cfg = summary["questions"][1]["configured_eval"]

    assert q1_cfg == {
        "name": template.name,
        "eval_config_id": str(eval_config.id),
        "mapping": {"agent_prompt": "agent_instructions"},
        "applied_settings": {
            "model": "gpt-4o",
            "agent_mode": "deep",
            "check_internet": True,
            "summary": {"type": "concise"},
            "kb_id": str(kb.id),
        },
    }
    assert q2_cfg == {
        "name": template.name,
        "eval_config_id": None,
        "mapping": {"agent_prompt": "agent_instructions"},
        "applied_settings": None,
    }
    # Serializer round-trip validates the contract shape.
    serialized_q1 = AskConfiguredEvalSummarySerializer(q1_cfg).data
    assert serialized_q1["eval_config_id"] == str(eval_config.id)
    assert serialized_q1["applied_settings"] == q1_cfg["applied_settings"]
    serialized_q2 = AskConfiguredEvalSummarySerializer(q2_cfg).data
    assert serialized_q2["eval_config_id"] is None
    assert serialized_q2["applied_settings"] is None


@pytest.mark.django_db
def test_condition7_and_9_launch_key_retry_distinguishes_eval_config_id(
    organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    cfg_a = SimulateEvalConfig.objects.create(
        eval_template=template, run_test=execution.run_test, name=template.name
    )
    cfg_b = SimulateEvalConfig.objects.create(
        eval_template=template, run_test=execution.run_test, name=template.name
    )
    (sent_a,) = run_asks.sent_questions(
        [
            {
                "configured_eval": {"name": template.name, "eval_config_id": cfg_a.id},
                "mapping": {"agent_prompt": "agent_instructions"},
            }
        ]
    )
    (sent_b,) = run_asks.sent_questions(
        [
            {
                "configured_eval": {"name": template.name, "eval_config_id": cfg_b.id},
                "mapping": {"agent_prompt": "agent_instructions"},
            }
        ]
    )
    (sent_none,) = run_asks.sent_questions(
        [
            {
                "configured_eval": {"name": template.name},
                "mapping": {"agent_prompt": "agent_instructions"},
            }
        ]
    )
    defn_a = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg_a,
        organization=organization,
        workspace=workspace,
    ).as_json()
    assert run_asks.same_question(defn_a, sent_a)
    assert not run_asks.same_question(defn_a, sent_b)
    assert not run_asks.same_question(defn_a, sent_none)


@pytest.mark.django_db
def test_open_build_without_ee_refuses_config_backed_eval(
    organization, workspace, user
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    with (
        patch("simulate.ee_boundary.agent_evaluator_present", return_value=False),
        pytest.raises(LaunchRefused) as refused,
    ):
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )
    assert refused.value.code == "AGENT_EVALUATOR_UNAVAILABLE"


# --- HTTP check-to-launch fingerprint guard ------------------------------------------


@pytest.mark.django_db
def test_http_check_returns_fingerprint_and_launch_refuses_edited_config_with_409(
    auth_client, organization, workspace, user, stub_agent_eval
):
    from django.test import TestCase

    execution, _ = _make_run_with_calls(organization, workspace, user, count=2)
    template = _make_template(organization, workspace, user)
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={"run_config": {"agent_mode": "quick"}},
    )
    question = {
        "configured_eval": {
            "name": template.name,
            "eval_config_id": str(eval_config.id),
        },
        "mapping": {"agent_prompt": "agent_instructions"},
    }
    selection_body = {"kind": "runs"}

    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch(
            "simulate.services.ask_selection._usage_check",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch("simulate.services.ask_engine._queue") as queued,
    ):
        checked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {"selection": selection_body, "questions": [question]},
            format="json",
        )
        assert checked.status_code == 200, checked.data
        fingerprint = checked.data["questions"][0]["fingerprint"]
        assert isinstance(fingerprint, str) and len(fingerprint) == 64

        # Omitting fingerprints on a config-backed launch is refused with 400.
        missing_fp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                "selection": selection_body,
                "questions": [question],
                "accepted": {
                    "requested": 2,
                    "credits_estimate": None,
                    "answers": 2,
                },
                "launch_key": str(uuid.uuid4()),
            },
            format="json",
        )
        assert missing_fp.status_code == 400, missing_fp.data
        assert missing_fp.data["code"] == "fingerprints_required"
        assert SimulateAsk.objects.count() == 0

        # Editing the config between HTTP check and HTTP launch refuses with 409 question_changed.
        eval_config.config = {"run_config": {"agent_mode": "deep"}}
        eval_config.save(update_fields=["config"])

        stale_launch = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                "selection": selection_body,
                "questions": [question],
                "accepted": {
                    "requested": 2,
                    "credits_estimate": None,
                    "answers": 2,
                    "fingerprints": [fingerprint],
                },
                "launch_key": str(uuid.uuid4()),
            },
            format="json",
        )
        assert stale_launch.status_code == 409, stale_launch.data
        assert stale_launch.data["code"] == "question_changed"
        assert "changed" in stale_launch.data["message"].lower()
        assert SimulateAsk.objects.count() == 0
        assert SimulateEvalResult.objects.count() == 0
        queued.assert_not_called()

        # Re-checking yields a new fingerprint; launching with it succeeds.
        rechecked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {"selection": selection_body, "questions": [question]},
            format="json",
        )
        assert rechecked.status_code == 200, rechecked.data
        fresh_fp = rechecked.data["questions"][0]["fingerprint"]
        assert fresh_fp != fingerprint

        launch_key = str(uuid.uuid4())
        launch_body = {
            "selection": selection_body,
            "questions": [question],
            "accepted": {
                "requested": 2,
                "credits_estimate": None,
                "answers": 2,
                "fingerprints": [fresh_fp],
            },
            "launch_key": launch_key,
        }
        with TestCase.captureOnCommitCallbacks(execute=True):
            launched = auth_client.post(
                f"/simulate/v3/test-executions/{execution.id}/asks/",
                launch_body,
                format="json",
            )
        assert launched.status_code == 201, launched.data
        queued.assert_called_once()

        # Replaying the same launch_key after another config edit still returns the ask (200).
        eval_config.model = "turing_flash"
        eval_config.save(update_fields=["model"])
        replayed = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            launch_body,
            format="json",
        )
        assert replayed.status_code == 200, replayed.data
        assert replayed.data["id"] == launched.data["id"]


# --- Nested config["config"] prompt/format refusals & init_kwargs parity ------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("nested_patch", "expected_code"),
    [
        (
            {"rule_prompt": "Different prompt {{agent_prompt}}"},
            "eval_setting_rule_prompt_unsupported",
        ),
        (
            {"system_prompt": "You are a strict auditor."},
            "eval_setting_system_prompt_unsupported",
        ),
        (
            {"messages": [{"role": "user", "content": "Evaluate {{agent_prompt}}"}]},
            "eval_setting_messages_unsupported",
        ),
        (
            {"template_format": "jinja2"},
            "eval_setting_template_format_unsupported",
        ),
        (
            {"user_id": "override-user"},
            "eval_setting_nested_config_unsupported",
        ),
        (
            {"unknown_nested_setting": True},
            "eval_setting_nested_config_unsupported",
        ),
    ],
    ids=[
        "rule_prompt",
        "system_prompt_even_when_matching_template",
        "messages_even_when_matching_template",
        "template_format",
        "unknown_nested_user_id",
        "unknown_nested_setting",
    ],
)
def test_nested_config_prompt_or_format_overrides_refused_with_distinct_codes(
    organization, workspace, user, stub_agent_eval, nested_patch, expected_code
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, versioned=False)
    # Put matching system_prompt and messages on template.config too so equality
    # cannot bypass refusal (AgentEvaluator never falls back to template for either).
    template.config = {
        **template.config,
        "system_prompt": "You are a strict auditor.",
        "messages": [{"role": "user", "content": "Evaluate {{agent_prompt}}"}],
    }
    template.save(update_fields=["config"])
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={"config": nested_patch},
    )

    with pytest.raises(LaunchRefused) as refused:
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )

    assert refused.value.code == expected_code


@pytest.mark.django_db
def test_nested_shape_init_kwargs_match_between_run_and_ask(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(
        organization, workspace, user, model="turing_large", versioned=False
    )
    template.config = {
        **template.config,
        "system_prompt": "Template system prompt.",
        "messages": [{"role": "user", "content": "Check {{agent_prompt}}"}],
    }
    template.save(update_fields=["config"])
    kb = KnowledgeBaseFile.objects.create(
        name="Nested KB", organization=organization, workspace=workspace
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        kb_id=kb,
        config={
            "model": "gpt-4o-mini",
            "config": {
                # Matches template defaults, engine-overwritten keys, legacy leaked/restored keys,
                # and never-carried examples/mapping.
                "rule_prompt": template.criteria,
                "template_format": "mustache",
                "agent_mode": "ignored-nested-value",
                "mapping": {"agent_prompt": "transcript"},
                "few_shot_examples": [{"input": "x", "output": "Yes"}],
                "custom_eval": True,
                "required_keys": ["agent_prompt"],
                "param_modalities": {"agent_prompt": "text"},
                "provider": "openai",
                "api_key": "leaked-key-must-never-travel",
                "model_type": "turing_large",
            },
            "run_config": {
                "model": "claude-3-5-sonnet",
                "agent_mode": "deep",
                "check_internet": False,
                "tools": {"kb": True},
                "knowledge_bases": ["kb-1"],
                "summary": {"type": "detailed"},
            },
        },
    )

    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )
    stored_q = ask.questions[0]

    from simulate.models.eval_config import resolve_eval_config_kb_id

    run_instance = evals_module.build_eval_instance(
        copy.deepcopy(eval_config.config),
        template,
        organization,
        model=eval_config.model,
        workspace=workspace,
        kb_id=resolve_eval_config_kb_id(eval_config),
    )
    ask_instance = evals_module.build_eval_instance(
        copy.deepcopy(stored_q["runtime_config"]),
        template,
        organization,
        model=stored_q["config_model"],
        workspace=workspace,
        kb_id=stored_q["kb_arg"],
        with_examples=False,
    )

    # Examples and legacy leaked/restored keys are never carried by an ask; every other
    # evaluator init kwarg matches between run and ask.
    run_kwargs = dict(run_instance.init_kwargs)
    assert "leaked-key-must-never-travel" not in str(stored_q)
    for ignored_key in (
        "few_shot_examples",
        "custom_eval",
        "required_keys",
        "param_modalities",
        "provider",
        "api_key",
        "model_type",
    ):
        assert ignored_key in run_kwargs
        assert ignored_key not in ask_instance.init_kwargs
        run_kwargs.pop(ignored_key)
    assert ask_instance.init_kwargs == run_kwargs

    # Nested system_prompt/messages equal to template.config and truly unknown nested keys
    # reach the run's evaluator init_kwargs (not the ask's), so each must be refused. A
    # nested user_id never names the member the run's evaluator acts as, and the ask
    # refuses it too.
    for nested_key, nested_val, expected_code in (
        (
            "system_prompt",
            "Template system prompt.",
            "eval_setting_system_prompt_unsupported",
        ),
        (
            "messages",
            [{"role": "user", "content": "Check {{agent_prompt}}"}],
            "eval_setting_messages_unsupported",
        ),
        (
            "user_id",
            "override-user",
            "eval_setting_nested_config_unsupported",
        ),
        (
            "unknown_nested_setting",
            True,
            "eval_setting_nested_config_unsupported",
        ),
    ):
        diverging_cfg = SimulateEvalConfig.objects.create(
            eval_template=template,
            run_test=execution.run_test,
            name=f"{template.name}-{nested_key}",
            model="gpt-4o",
            config={"config": {nested_key: nested_val}},
        )
        run_with_nested = evals_module.build_eval_instance(
            copy.deepcopy(diverging_cfg.config),
            template,
            organization,
            model=diverging_cfg.model,
            workspace=workspace,
        )
        if nested_key == "user_id":
            assert run_with_nested.init_kwargs.get(nested_key) is None
        else:
            assert nested_key in run_with_nested.init_kwargs
        assert nested_key not in ask_instance.init_kwargs
        with pytest.raises(LaunchRefused) as refused:
            ask_engine.configured_eval(
                "q1",
                template,
                modality="voice",
                mapping={"agent_prompt": "agent_instructions"},
                eval_config=diverging_cfg,
                organization=organization,
                workspace=workspace,
            )
        assert refused.value.code == expected_code


# --- By-name path stays on template.model without building an evaluator -------------


@pytest.mark.django_db
def test_by_name_eval_skips_evaluator_build_and_keeps_template_model(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    sel = _selection_for(execution, calls, user)

    def _forbidden(*args, **kwargs):
        raise AssertionError("by-name eval must not build an evaluator")

    with (
        patch(
            "simulate.services.ask_engine.build_eval_instance", side_effect=_forbidden
        ),
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        defn = ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            organization=organization,
            workspace=workspace,
        )
        assert defn.model == "turing_large"
        assert defn.eval_config_id is None
        assert defn.applied_settings is None

        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )
    assert ask.questions[0]["model"] == "turing_large"
    assert ask.questions[0]["applied_settings"] is None
    assert "version_model" not in ask.questions[0]


@pytest.mark.django_db
def test_by_name_eval_matches_base_decision_check_and_ignores_version_model(
    settings, organization, workspace, user, stub_agent_eval
):
    # Switch off: the row decides. Switch on: the twin below.
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 0
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    # By-name uses _is_decision_model (not prefix check), matching base behaviour.
    prefix_template = _make_template(
        organization, workspace, user, model="jev-custom-unregistered"
    )
    prefix_defn = ask_engine.configured_eval(
        "q1",
        prefix_template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        organization=organization,
        workspace=workspace,
    )
    assert prefix_defn.model == "jev-custom-unregistered"

    # By-name rows neither store nor compare version_model in _as_launched.
    template = _make_template(
        organization,
        workspace,
        user,
        model="turing_large",
        version_model="turing_large",
    )
    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        organization=organization,
        workspace=workspace,
    )
    assert defn.version_model is None
    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )

    stored_question = ask.questions[0]
    assert "version_model" not in stored_question

    EvalTemplateVersion.objects.filter(eval_template=template, is_default=True).update(
        model="claude-3-5-sonnet"
    )
    assert ask_engine._as_launched(
        template, stored_question, organization.id, workspace.id
    )
    # Even if a by-name dict carries version_model, _as_launched ignores it.
    assert ask_engine._as_launched(
        template,
        {**stored_question, "version_model": "turing_large"},
        organization.id,
        workspace.id,
    )


@pytest.mark.django_db
def test_by_name_eval_graded_on_its_saved_version_when_the_switch_is_on(
    settings, organization, workspace, user, stub_agent_eval
):
    """With the switch on the evaluator builds from the saved version, so an edit to
    the row's model is not a change, and an edit to the version's model is."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = 1
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(
        organization,
        workspace,
        user,
        model="turing_large",
        version_model="turing_large",
    )
    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        organization=organization,
        workspace=workspace,
    )
    assert defn.version_model is None
    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=1,
            answers_required=True,
        )
    stored_question = ask.questions[0]
    assert "version_model" not in stored_question

    EvalTemplate.no_workspace_objects.filter(id=template.id).update(
        model="claude-3-5-sonnet"
    )
    template.refresh_from_db()
    assert ask_engine._as_launched(
        template, stored_question, organization.id, workspace.id
    )

    EvalTemplateVersion.objects.filter(eval_template=template, is_default=True).update(
        model="claude-3-5-sonnet"
    )
    assert not ask_engine._as_launched(
        template, stored_question, organization.id, workspace.id
    )


# --- Lifted eval setup keeps verbatim lines from run_eval_func ----------------------


def test_build_eval_instance_preserves_verbatim_setup():
    source = inspect.getsource(evals_module._build_eval_setup)
    assert "organization_id=org.id," in source
    assert "org.id if org is not None" not in source
    assert 'call_type = config.get("call_type", None)\n' in source
    assert 'call_type = config.get("call_type", None) if config else None' not in source


@pytest.mark.django_db
def test_http_launch_fingerprint_wrong_length_returns_400_and_swapped_returns_409(
    auth_client, organization, workspace, user, stub_agent_eval
):
    from django.test import TestCase

    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    cfg_a = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-a",
        model="gpt-4o",
        config={"run_config": {"agent_mode": "quick"}},
    )
    cfg_b = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-b",
        model="gpt-4o",
        config={"run_config": {"agent_mode": "deep"}},
    )
    q_a = {
        "configured_eval": {"name": template.name, "eval_config_id": str(cfg_a.id)},
        "mapping": {"agent_prompt": "agent_instructions"},
    }
    q_b = {
        "configured_eval": {"name": template.name, "eval_config_id": str(cfg_b.id)},
        "mapping": {"agent_prompt": "agent_instructions"},
    }
    q_by_name = {
        "configured_eval": {"name": template.name},
        "mapping": {"agent_prompt": "agent_instructions"},
    }
    selection_body = {"kind": "runs"}

    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch(
            "simulate.services.ask_selection._usage_check",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch("simulate.services.ask_engine._queue"),
    ):
        checked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {"selection": selection_body, "questions": [q_a, q_b]},
            format="json",
        )
        assert checked.status_code == 200, checked.data
        fp_a = checked.data["questions"][0]["fingerprint"]
        fp_b = checked.data["questions"][1]["fingerprint"]
        assert fp_a != fp_b

        # Wrong length on a config-backed two-question ask -> 400 fingerprints_required.
        short_resp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                "selection": selection_body,
                "questions": [q_a, q_b],
                "accepted": {
                    "requested": 1,
                    "credits_estimate": None,
                    "answers": 2,
                    "fingerprints": [fp_a],
                },
                "launch_key": str(uuid.uuid4()),
            },
            format="json",
        )
        assert short_resp.status_code == 400, short_resp.data
        assert short_resp.data["code"] == "fingerprints_required"
        assert SimulateAsk.objects.count() == 0

        # Wrong length on a by-name single-question ask -> 400 fingerprints_required.
        extra_resp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                "selection": selection_body,
                "questions": [q_by_name],
                "accepted": {
                    "requested": 1,
                    "credits_estimate": None,
                    "answers": 1,
                    "fingerprints": [fp_a, fp_b],
                },
                "launch_key": str(uuid.uuid4()),
            },
            format="json",
        )
        assert extra_resp.status_code == 400, extra_resp.data
        assert extra_resp.data["code"] == "fingerprints_required"
        assert SimulateAsk.objects.count() == 0

        # Swapped fingerprints in a two-question ask -> 409 question_changed.
        swapped_resp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                "selection": selection_body,
                "questions": [q_a, q_b],
                "accepted": {
                    "requested": 1,
                    "credits_estimate": None,
                    "answers": 2,
                    "fingerprints": [fp_b, fp_a],
                },
                "launch_key": str(uuid.uuid4()),
            },
            format="json",
        )
        assert swapped_resp.status_code == 409, swapped_resp.data
        assert swapped_resp.data["code"] == "question_changed"
        assert SimulateAsk.objects.count() == 0

        # In-order fingerprints succeed -> 201.
        with TestCase.captureOnCommitCallbacks(execute=True):
            ok_resp = auth_client.post(
                f"/simulate/v3/test-executions/{execution.id}/asks/",
                {
                    "selection": selection_body,
                    "questions": [q_a, q_b],
                    "accepted": {
                        "requested": 1,
                        "credits_estimate": None,
                        "answers": 2,
                        "fingerprints": [fp_a, fp_b],
                    },
                    "launch_key": str(uuid.uuid4()),
                },
                format="json",
            )
        assert ok_resp.status_code == 201, ok_resp.data


@pytest.mark.django_db
def test_null_fingerprint_element_for_config_backed_question_returns_400_fingerprints_required(
    auth_client, organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    cfg_a = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-null-a",
        model="gpt-4o",
        config={"run_config": {"agent_mode": "quick"}},
    )
    cfg_b = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-null-b",
        model="gpt-4o",
        config={"run_config": {"agent_mode": "deep"}},
    )
    defn_a = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg_a,
        organization=organization,
        workspace=workspace,
    )
    defn_b = ask_engine.configured_eval(
        "q2",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg_b,
        organization=organization,
        workspace=workspace,
    )
    defn_by_name = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        organization=organization,
        workspace=workspace,
    )
    fp_a = defn_a.launch_fingerprint()
    fp_b = defn_b.launch_fingerprint()
    sel = _selection_for(execution, calls, user)

    # Service-level: None element on any config-backed question -> fingerprints_required (not question_changed).
    for defs, fps in (
        ([defn_a], [None]),
        ([defn_a, defn_b], [None, fp_b]),
        ([defn_a, defn_b], [fp_a, None]),
        ([defn_by_name, defn_b], ["stale-non-config-fp", None]),
    ):
        with (
            patch("simulate.services.ask_engine.launch_gate"),
            patch("simulate.services.ask_engine._queue") as queued,
            pytest.raises(LaunchRefused) as refused,
        ):
            run_asks.launch_run_ask(
                sel,
                defs,
                accepted={
                    "requested": 1,
                    "credits_estimate": None,
                    "answers": len(defs),
                    "fingerprints": fps,
                },
                organization=organization,
                asked_by=user,
                definitions_built=True,
            )
        assert refused.value.code == "fingerprints_required"
        queued.assert_not_called()

    # Service-level: None element on a non-config question beside a valid config fingerprint succeeds.
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = run_asks.launch_run_ask(
            sel,
            [defn_by_name, defn_b],
            accepted={
                "requested": 1,
                "credits_estimate": None,
                "answers": 2,
                "fingerprints": [None, fp_b],
            },
            organization=organization,
            asked_by=user,
            definitions_built=True,
        )
    assert ask is not None

    # HTTP view-level: JSON null inside fingerprints is rejected with 400 and writes nothing.
    count_before = SimulateAsk.objects.count()
    resp = auth_client.post(
        f"/simulate/v3/test-executions/{execution.id}/asks/",
        {
            "selection": {"kind": "runs"},
            "questions": [
                {
                    "configured_eval": {
                        "name": template.name,
                        "eval_config_id": str(cfg_a.id),
                    },
                    "mapping": {"agent_prompt": "agent_instructions"},
                }
            ],
            "accepted": {
                "requested": 1,
                "credits_estimate": None,
                "answers": 1,
                "fingerprints": [None],
            },
            "launch_key": str(uuid.uuid4()),
        },
        format="json",
    )
    assert resp.status_code == 400, resp.data
    assert SimulateAsk.objects.count() == count_before


# --- HTTP refusal tests for override codes, missing key settings_path, build errors -


@pytest.mark.django_db
def test_http_check_refuses_config_overrides_and_build_errors_with_409(
    auth_client, organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    override_cfg = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={"run_config": {"pass_threshold": 0.9}},
    )
    plain_cfg = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-plain",
        model="gpt-4o",
    )
    selection_body = {"kind": "runs"}

    # Unsupported pass_threshold override returns 409 with its own code.
    override_resp = auth_client.post(
        f"/simulate/v3/test-executions/{execution.id}/asks/check/",
        {
            "selection": selection_body,
            "questions": [
                {
                    "configured_eval": {
                        "name": template.name,
                        "eval_config_id": str(override_cfg.id),
                    },
                    "mapping": {"agent_prompt": "agent_instructions"},
                }
            ],
        },
        format="json",
    )
    assert override_resp.status_code == 409, override_resp.data
    assert override_resp.data["code"] == "eval_setting_pass_threshold_unsupported"

    # Missing provider key returns 409 with settings_path.
    with patch(
        "simulate.services.ask_engine.build_eval_instance",
        side_effect=_missing_provider_key_error(),
    ):
        missing_key_resp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {
                "selection": selection_body,
                "questions": [
                    {
                        "configured_eval": {
                            "name": template.name,
                            "eval_config_id": str(plain_cfg.id),
                        },
                        "mapping": {"agent_prompt": "agent_instructions"},
                    }
                ],
            },
            format="json",
        )
    assert missing_key_resp.status_code == 409, missing_key_resp.data
    assert missing_key_resp.data["code"] == "eval_missing_key"
    assert missing_key_resp.data["settings_path"] == AI_PROVIDERS_SETTINGS_PATH

    # Untranslated build exception returns 409 eval_build_failed (never 500 or raw message).
    with patch(
        "simulate.services.ask_engine.build_eval_instance",
        side_effect=RuntimeError("raw-secret-provider-token"),
    ):
        generic_resp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {
                "selection": selection_body,
                "questions": [
                    {
                        "configured_eval": {
                            "name": template.name,
                            "eval_config_id": str(plain_cfg.id),
                        },
                        "mapping": {"agent_prompt": "agent_instructions"},
                    }
                ],
            },
            format="json",
        )
    assert generic_resp.status_code == 409, generic_resp.data
    assert generic_resp.data["code"] == "eval_build_failed"
    assert "raw-secret-provider-token" not in str(generic_resp.data)


# --- Legacy rows stored with eval_config_id but without runtime_config --------------


@pytest.mark.django_db
def test_legacy_pre_stopgap_row_with_eval_config_id_without_runtime_config(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    legacy_question = {
        "key": "q1",
        "name": template.name,
        "criteria": template.criteria,
        "own_criteria": template.criteria,
        "model": "turing_large",
        "answer_type": "yes_no",
        "labels": ["Yes", "No"],
        "descriptions": {},
        "inputs": [["agent_prompt", "agent_instructions"]],
        "eval_template_id": str(template.id),
        "eval_config_id": str(eval_config.id),
        "modality": "voice",
        "configured": True,
        "template_version": 1,
        "template_digest": ask_engine.template_digest(template),
        "version": "legacy-v",
    }
    ask = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection=_selection_for(execution, calls, user).as_json(),
        questions=[legacy_question],
        shown={"requested": 1, "answers": 1, "credits_estimate": None},
        credits_estimate=None,
        asked_by=user,
    )
    row = SimulateEvalResult.objects.create(
        organization=organization,
        workspace=workspace,
        origin=SimulateEvalResult.Origin.ASK,
        ask=ask,
        call_execution=calls[0],
        question_key="q1",
        question_definition=legacy_question,
        state=SimulateEvalResult.State.PENDING,
    )

    seen = {}

    def fake_run_eval_func(config, mappings, tpl, org, **kwargs):
        seen["config"] = copy.deepcopy(config)
        seen["model"] = kwargs.get("model")
        seen["kb_id"] = kwargs.get("kb_id")
        return {
            "output": {"choice": "Yes", "score": 1.0},
            "reason": "ok",
            "metadata": {},
        }

    with (
        patch("simulate.services.ask_engine._too_large", return_value=False),
        patch("simulate.services.ask_engine.run_eval_func", fake_run_eval_func),
    ):
        ask_engine.grade_row(str(row.id))

    assert seen["model"] == "turing_large"
    assert seen["kb_id"] is None
    assert seen["config"]["run_config"] == {"model": "turing_large"}

    summary = ask_summary(ask)
    assert summary["questions"][0]["configured_eval"] == {
        "name": template.name,
        "eval_config_id": None,
        "mapping": {"agent_prompt": "agent_instructions"},
        "applied_settings": None,
    }


# --- Mixed configured eval + typed question in one launch ---------------------------


@pytest.mark.django_db
def test_mixed_configured_and_typed_launch_isolates_template_model_and_reuses_typed_template(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="turing_large")
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
        config={"run_config": {"agent_mode": "deep"}},
    )
    cfg_defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    typed_defn = ask_engine.typed_question(
        "q2",
        "Did the agent apologize before explaining the policy?",
        kinds=(Kind.AGENT_INSTRUCTIONS,),
    )
    sel = _selection_for(execution, calls, user)
    expected_cfg_digest = ask_engine.template_digest(template)

    with (
        patch(
            "model_hub.utils.jev_templates.validate_jev_template_save",
            return_value=None,
        ),
        patch("simulate.services.ask_selection._credits", return_value=None),
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        first_ask = ask_engine.launch_ask(
            sel,
            [cfg_defn, typed_defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=2,
            answers_required=True,
        )

        first_cfg_q, first_typed_q = first_ask.questions
        assert first_cfg_q["eval_template_id"] == str(template.id)
        assert first_cfg_q["template_version"] == 1
        assert first_cfg_q["template_digest"] == expected_cfg_digest
        assert first_cfg_q["template_model"] == "turing_large"
        assert first_cfg_q["model"] == "gpt-4o"
        assert first_cfg_q["eval_config_id"] == str(eval_config.id)

        typed_template = EvalTemplate.no_workspace_objects.get(
            id=first_typed_q["eval_template_id"]
        )
        assert first_typed_q["eval_template_id"] == str(typed_template.id)
        assert first_typed_q["eval_template_id"] != str(template.id)
        assert first_typed_q["template_version"] == 1
        assert first_typed_q["template_digest"] == ask_engine.template_digest(
            typed_template
        )
        assert "template_model" not in first_typed_q

        assert (
            EvalTemplate.no_workspace_objects.filter(
                organization=organization,
                eval_tags__contains=[ask_engine.TEMPLATE_TAG],
            ).count()
            == 1
        )
        assert ask_engine._as_launched(
            template, first_cfg_q, organization.id, workspace.id
        )
        assert ask_engine._as_launched(
            typed_template, first_typed_q, organization.id, workspace.id
        )

        # Second identical mixed launch must reuse the saved typed template.
        second_ask = ask_engine.launch_ask(
            sel,
            [cfg_defn, typed_defn],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=2,
            answers_required=True,
        )

    second_cfg_q, second_typed_q = second_ask.questions
    assert second_cfg_q["eval_template_id"] == str(template.id)
    assert second_cfg_q["template_version"] == 1
    assert second_cfg_q["template_digest"] == expected_cfg_digest
    assert second_cfg_q["template_model"] == "turing_large"

    assert second_typed_q["eval_template_id"] == first_typed_q["eval_template_id"]
    assert second_typed_q["template_version"] == 1
    assert second_typed_q["template_digest"] == first_typed_q["template_digest"]
    assert "template_model" not in second_typed_q

    assert (
        EvalTemplate.no_workspace_objects.filter(
            organization=organization,
            eval_tags__contains=[ask_engine.TEMPLATE_TAG],
        ).count()
        == 1
    )
    assert ask_engine._as_launched(
        template, second_cfg_q, organization.id, workspace.id
    )
    assert ask_engine._as_launched(
        typed_template, second_typed_q, organization.id, workspace.id
    )


def _workspace_queries(captured) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if 'FROM "accounts_workspace"' in q["sql"]
    ]


def _organization_queries(captured) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if 'FROM "accounts_organization"' in q["sql"]
    ]


@pytest.mark.django_db
def test_configured_eval_without_eval_config_runs_zero_queries_when_version_provided(
    organization, workspace, user, stub_agent_eval
):
    template = _make_template(organization, workspace, user)
    fresh_template = EvalTemplate.no_workspace_objects.get(id=template.id)
    version = EvalTemplateVersion.objects.get_default(fresh_template)

    with CaptureQueriesContext(connection) as queries:
        defn = ask_engine.configured_eval(
            "q1",
            fresh_template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            current_version=version,
        )

    assert len(queries) == 0, [q["sql"] for q in queries.captured_queries]
    assert defn.model == template.model
    assert defn.eval_config_id is None


@pytest.mark.django_db
def test_configured_eval_with_eval_config_and_resolve_model_false_skips_workspace_query(
    organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    cfg = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    fresh_template = EvalTemplate.no_workspace_objects.get(id=template.id)
    version = EvalTemplateVersion.objects.get_default(fresh_template)
    eval_config = ask_engine.scoped_eval_config(
        cfg.id, run_test_id=execution.run_test_id
    )

    with CaptureQueriesContext(connection) as queries:
        defn = ask_engine.configured_eval(
            "q1",
            fresh_template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            current_version=version,
            eval_config=eval_config,
            organization=organization,
            _resolve_model=False,
        )

    assert len(queries) == 0, [q["sql"] for q in queries.captured_queries]
    assert defn.model is None
    assert defn.eval_config_id == str(cfg.id)


@pytest.mark.django_db
def test_question_definitions_skips_workspace_query_for_by_name_and_loads_once_for_eval_configs(
    organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    templates = [_make_template(organization, workspace, user) for _ in range(3)]
    configs = [
        SimulateEvalConfig.objects.create(
            eval_template=t,
            run_test=execution.run_test,
            name=t.name,
            model="gpt-4o",
        )
        for t in templates
    ]

    by_name_questions = [
        {
            "configured_eval": {"name": t.name},
            "mapping": {"agent_prompt": "agent_instructions"},
        }
        for t in templates
    ]
    with CaptureQueriesContext(connection) as by_name_queries:
        by_name_defs = run_asks.question_definitions(
            by_name_questions,
            execution=execution,
            organization=organization,
            workspace_id=workspace.id,
        )
    assert len(by_name_defs) == 3
    assert _workspace_queries(by_name_queries) == []

    config_questions = [
        {
            "configured_eval": {"name": t.name, "eval_config_id": str(c.id)},
            "mapping": {"agent_prompt": "agent_instructions"},
        }
        for t, c in zip(templates, configs, strict=True)
    ]
    with CaptureQueriesContext(connection) as config_queries:
        config_defs = run_asks.question_definitions(
            config_questions,
            execution=execution,
            organization=organization,
            workspace_id=workspace.id,
        )
    assert len(config_defs) == 3
    assert [d.model for d in config_defs] == ["gpt-4o", "gpt-4o", "gpt-4o"]
    assert len(_workspace_queries(config_queries)) == 1
    assert len(_organization_queries(config_queries)) == 3


@pytest.mark.django_db
def test_configured_template_skips_workspace_query_when_not_rebuilding_or_by_name(
    organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    cfg = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    by_name_defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
    )
    cfg_defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg,
        organization=organization,
        workspace=workspace,
    )

    with CaptureQueriesContext(connection) as by_name_queries:
        ask_engine._configured_template(
            by_name_defn, organization, workspace.id, rebuild=True
        )
    assert _workspace_queries(by_name_queries) == []

    with CaptureQueriesContext(connection) as no_rebuild_queries:
        ask_engine._configured_template(
            cfg_defn, organization, workspace.id, rebuild=False
        )
    assert _workspace_queries(no_rebuild_queries) == []

    with CaptureQueriesContext(connection) as rebuild_queries:
        ask_engine._configured_template(
            cfg_defn, organization, workspace.id, rebuild=True
        )
    assert len(_workspace_queries(rebuild_queries)) == 1
    assert len(_organization_queries(rebuild_queries)) == 1
    assert len(rebuild_queries) <= 7


@pytest.mark.django_db
def test_configured_eval_with_eval_config_falls_back_to_template_workspace_when_omitted(
    organization, workspace, user, stub_agent_eval
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user)
    cfg = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o",
    )
    fresh_template = EvalTemplate.no_workspace_objects.get(id=template.id)
    seen_workspaces = []
    real_build = ask_engine.build_eval_instance

    def spy_build(*args, **kwargs):
        seen_workspaces.append(kwargs.get("workspace"))
        return real_build(*args, **kwargs)

    with patch(
        "simulate.services.ask_engine.build_eval_instance", side_effect=spy_build
    ):
        defn = ask_engine.configured_eval(
            "q1",
            fresh_template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=cfg,
            organization=organization,
        )

    assert defn.model == "gpt-4o"
    assert len(seen_workspaces) == 1
    assert seen_workspaces[0] is not None
    assert seen_workspaces[0].id == workspace.id


def _make_hosted_harness_run_with_call(user, workspace):
    """Create a hosted harness environment, its run_test, a completed run, and one call."""
    from rest_framework.test import APIClient

    from simulate.services.hosted_harness import create_hosted_job, register_attempt
    from simulate.tests.test_hosted_harness_channels import _headers, _payload

    job, _ = create_hosted_job(
        user.organization,
        _payload(),
        idempotency_key=f"ask-hosted-{uuid.uuid4().hex[:8]}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    provisioned = APIClient().post(
        f"/simulate/api/harness/attempts/{capability.attempt.id}/scenarios/",
        {
            "operation": "provision",
            "name": "Refunds",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "refund-request",
                    "name": "Customer",
                    "situation": "Asks for a refund",
                    "outcome": "Agent follows policy",
                }
            ],
        },
        format="json",
        **_headers(capability),
    )
    assert provisioned.status_code == 200, provisioned.content
    job.refresh_from_db()
    run_test = job.run_test
    scenario = run_test.scenarios.first()
    assert scenario is not None
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=run_test.agent_definition,
        simulator_agent=run_test.simulator_agent,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        scenario_ids=[str(scenario.id)],
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+1555000099",
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={
            "row_data": {
                "situation": "Asks for a refund",
                "outcome": "Agent follows policy",
            }
        },
    )
    return run_test, execution, call


@pytest.mark.django_db
def test_hosted_run_applied_eval_via_create_v2_and_add_eval_configs_check_accepts(
    auth_client, user, workspace, stub_agent_eval
):
    """Reproduces SIM-E2E-064 on a hosted harness run where AddEvalConfigsView defaults call_context on."""
    run_test, execution, call = _make_hosted_harness_run_with_call(user, workspace)
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    input_key = f"e2e_input_{uuid.uuid4().hex[:6]}"
    tpl_name = f"e2e-ask-hosted-{uuid.uuid4().hex[:6]}"
    instructions = (
        'Reply with JSON: {"result": "Yes", '
        f'"explanation": "saw {{{{{input_key}}}}} and {{{{tool_calls}}}}"}}'
    )

    created = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": tpl_name,
            "description": f"{tpl_name} description",
            "eval_type": "agent",
            "mode": "quick",
            "output_type": "deterministic",
            "pass_threshold": 0.5,
            "choice_scores": {"Yes": 1, "No": 0},
            "model": "gpt-4o",
            "instructions": instructions,
            "check_internet": False,
            "error_localizer_enabled": False,
        },
        format="json",
        **headers,
    )
    assert created.status_code == 200, created.data
    template_id = created.data["result"]["id"]

    # SIM-E2E-064 applyRoute payload: no data_injection sent, so hosted default sets call_context=True.
    added_listing = auth_client.post(
        f"/simulate/run-tests/{run_test.id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": template_id,
                    "name": f"{tpl_name}-cfg",
                    "mapping": {input_key: "transcript"},
                }
            ]
        },
        format="json",
        **headers,
    )
    assert added_listing.status_code == 201, added_listing.data
    eval_config_id = added_listing.data["created_eval_configs"][0]["id"]
    stored_config = SimulateEvalConfig.objects.get(id=eval_config_id).config
    assert stored_config["run_config"]["data_injection"] == {
        "variables_only": True,
        "call_context": True,
    }

    listed = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/asks/evaluations/",
        **headers,
    )
    assert listed.status_code == 200, listed.data
    matched = [e for e in listed.data["evaluations"] if e["name"] == tpl_name]
    assert len(matched) == 1, listed.data
    assert matched[0]["eval_config_id"] == eval_config_id

    allowed = SimpleNamespace(allowed=True)
    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch("simulate.services.ask_selection._usage_check", return_value=allowed),
    ):
        checked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            {
                "selection": {"kind": "calls", "call_ids": [str(call.id)]},
                "questions": [
                    {
                        "configured_eval": {
                            "name": tpl_name,
                            "eval_config_id": eval_config_id,
                        },
                        "mapping": {input_key: "scenario", "tool_calls": "scenario"},
                    }
                ],
            },
            format="json",
            **headers,
        )
    assert checked.status_code == 200, (
        f"status={checked.status_code} body={checked.data} "
        f"stored_config={stored_config}"
    )
    assert checked.data["refusal"] is None
    assert checked.data["questions"][0]["ready"] == 1


@pytest.mark.django_db
def test_hosted_run_eval_config_check_edit_stale_fingerprint_and_launch(
    auth_client, user, workspace, stub_agent_eval
):
    """Reproduces SIM-E2E-080 Checks 9-11 on a hosted harness run."""
    run_test, execution, call = _make_hosted_harness_run_with_call(user, workspace)
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    input_key = f"e2e_input_{uuid.uuid4().hex[:6]}"
    tpl_name = f"e2e-ask-cfg-{uuid.uuid4().hex[:6]}"
    instructions = (
        'Reply with JSON: {"result": "Yes", '
        f'"explanation": "saw {{{{{input_key}}}}}"}}'
    )

    created = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": tpl_name,
            "description": f"{tpl_name} description",
            "eval_type": "agent",
            "mode": "quick",
            "output_type": "deterministic",
            "pass_threshold": 0.5,
            "choice_scores": {"Yes": 1, "No": 0},
            "model": "gpt-4o",
            "instructions": instructions,
            "check_internet": False,
            "error_localizer_enabled": False,
        },
        format="json",
        **headers,
    )
    assert created.status_code == 200, created.data
    template_id = created.data["result"]["id"]

    # Check 9 payload: hosted default injects call_context=True alongside agent_mode & check_internet.
    added = auth_client.post(
        f"/simulate/run-tests/{run_test.id}/eval-configs/",
        {
            "evaluations_config": [
                {
                    "template_id": template_id,
                    "name": tpl_name,
                    "model": "gpt-4o-mini",
                    "config": {
                        "run_config": {"agent_mode": "quick", "check_internet": False}
                    },
                }
            ]
        },
        format="json",
        **headers,
    )
    assert added.status_code == 201, added.data
    eval_config_id = added.data["created_eval_configs"][0]["id"]
    stored_config = SimulateEvalConfig.objects.get(id=eval_config_id).config
    assert stored_config["run_config"]["data_injection"] == {
        "variables_only": True,
        "call_context": True,
    }

    question_payload = {
        "selection": {"kind": "calls", "call_ids": [str(call.id)]},
        "questions": [
            {
                "configured_eval": {
                    "name": tpl_name,
                    "eval_config_id": eval_config_id,
                },
                "mapping": {input_key: "scenario"},
            }
        ],
    }

    allowed = SimpleNamespace(allowed=True)
    with (
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch("simulate.services.ask_selection._usage_check", return_value=allowed),
        patch("simulate.services.ask_engine._queue"),
    ):
        initial_checked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            question_payload,
            format="json",
            **headers,
        )
        assert initial_checked.status_code == 200, (
            f"status={initial_checked.status_code} body={initial_checked.data} "
            f"stored_config={stored_config}"
        )
        assert initial_checked.data["refusal"] is None
        stale_fingerprint = initial_checked.data["questions"][0]["fingerprint"]

        missing_fp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                **question_payload,
                "launch_key": str(uuid.uuid4()),
                "accepted": {
                    "requested": initial_checked.data["requested"],
                    "credits_estimate": initial_checked.data["credits_estimate"],
                    "answers": initial_checked.data["answers"],
                },
            },
            format="json",
            **headers,
        )
        assert missing_fp.status_code == 400
        assert missing_fp.data["code"] == "fingerprints_required"

        # Check 10: edit via UpdateEvalConfigView -> stale fingerprint refused with 409 question_changed.
        updated = auth_client.post(
            f"/simulate/run-tests/{run_test.id}/eval-configs/{eval_config_id}/update/",
            {
                "config": {
                    "run_config": {"agent_mode": "deep", "check_internet": True}
                },
                "run": False,
            },
            format="json",
            **headers,
        )
        assert updated.status_code == 200, updated.data

        stale_launch = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                **question_payload,
                "launch_key": str(uuid.uuid4()),
                "accepted": {
                    "requested": initial_checked.data["requested"],
                    "credits_estimate": initial_checked.data["credits_estimate"],
                    "answers": initial_checked.data["answers"],
                    "fingerprints": [stale_fingerprint],
                },
            },
            format="json",
            **headers,
        )
        assert stale_launch.status_code == 409
        assert stale_launch.data["code"] == "question_changed"

        # Check 11: re-check -> launch -> applied_settings has carried keys only (never data_injection).
        fresh_checked = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/check/",
            question_payload,
            format="json",
            **headers,
        )
        assert fresh_checked.status_code == 200, fresh_checked.data
        fresh_fingerprint = fresh_checked.data["questions"][0]["fingerprint"]
        assert fresh_fingerprint != stale_fingerprint

        launched = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/asks/",
            {
                **question_payload,
                "launch_key": str(uuid.uuid4()),
                "accepted": {
                    "requested": fresh_checked.data["requested"],
                    "credits_estimate": fresh_checked.data["credits_estimate"],
                    "answers": fresh_checked.data["answers"],
                    "fingerprints": [fresh_fingerprint],
                },
            },
            format="json",
            **headers,
        )
        assert launched.status_code == 201, launched.data
        ask = SimulateAsk.objects.get(id=launched.data["id"])
        stored_q = ask.questions[0]
        assert "data_injection" not in (stored_q.get("runtime_config") or {}).get(
            "run_config", {}
        )
        assert stored_q["applied_settings"] == {
            "model": "gpt-4o-mini",
            "agent_mode": "deep",
            "check_internet": True,
        }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "config_patch",
    [
        {"run_config": {"data_injection": {"call_context": True}}},
        {"run_config": {"data_injection": {"callContext": True}}},
        {
            "run_config": {
                "data_injection": {"call_context": True, "variables_only": True}
            }
        },
        {"data_injection": {"call_context": True}},
    ],
    ids=[
        "run_config_call_context",
        "run_config_call_context_camel",
        "run_config_call_context_with_variables_only",
        "top_level_call_context",
    ],
)
def test_binding_call_context_is_accepted_and_not_carried_into_runtime_config(
    organization, workspace, user, stub_agent_eval, config_patch
):
    execution, _ = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(organization, workspace, user, model="gpt-4o")
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-4o-mini",
        config=config_patch,
    )

    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )

    assert defn.model == "gpt-4o-mini"
    assert "data_injection" not in defn.runtime_config
    assert "data_injection" not in (defn.runtime_config.get("run_config") or {})
    assert "data_injection" not in (defn.applied_settings or {})


@pytest.mark.django_db
def test_carried_model_params_and_reasoning_effort_including_explicit_auto_none_override(
    organization, workspace, user, stub_agent_eval
):
    execution, calls = _make_run_with_calls(organization, workspace, user, count=1)
    template = _make_template(
        organization, workspace, user, model="gpt-5.2", versioned=False
    )
    template.config = {
        **template.config,
        "model": "gpt-5.2",
        "model_params": {"temperature": 0.2, "reasoning_effort": "high"},
        "reasoning_effort": "high",
    }
    template.save(update_fields=["config"])

    # 1. Carried non-null model_params and reasoning_effort survive ask config + launch,
    #    while non-nullable carried keys set to None (e.g. summary: None) stay omitted.
    cfg_explicit = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=template.name,
        model="gpt-5.2",
        config={
            "run_config": {
                "model_params": {"temperature": 0.4, "max_tokens": 2048},
                "reasoning_effort": "low",
                "summary": None,
            }
        },
    )
    defn_explicit = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg_explicit,
        organization=organization,
        workspace=workspace,
    )
    assert defn_explicit.runtime_config["run_config"] == {
        "model_params": {"temperature": 0.4, "max_tokens": 2048},
        "reasoning_effort": "low",
    }
    assert "summary" not in defn_explicit.runtime_config["run_config"]
    assert defn_explicit.applied_settings == {
        "model": "gpt-5.2",
        "model_params": {"temperature": 0.4, "max_tokens": 2048},
        "reasoning_effort": "low",
    }

    # 2. Explicit reasoning_effort: None (Auto) in run_config must survive extraction,
    #    JSON persistence on SimulateAsk, and evaluator build so it clears the
    #    template-level "high" effort instead of reverting back to "high".
    cfg_auto = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-auto",
        model="gpt-5.2",
        config={
            "run_config": {
                "reasoning_effort": None,
                "model_params": {"temperature": 0.5},
            }
        },
    )
    defn_auto = ask_engine.configured_eval(
        "q2",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg_auto,
        organization=organization,
        workspace=workspace,
    )
    assert "reasoning_effort" in defn_auto.runtime_config["run_config"]
    assert defn_auto.runtime_config["run_config"]["reasoning_effort"] is None
    assert defn_auto.runtime_config["run_config"]["model_params"] == {
        "temperature": 0.5
    }
    assert defn_auto.applied_settings == {
        "model": "gpt-5.2",
        "reasoning_effort": None,
        "model_params": {"temperature": 0.5},
    }

    # Inherited (omitted reasoning_effort) must stay distinct from explicit Auto (None).
    cfg_inherited = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=execution.run_test,
        name=f"{template.name}-inherited",
        model="gpt-5.2",
        config={"run_config": {"model_params": {"temperature": 0.5}}},
    )
    defn_inherited = ask_engine.configured_eval(
        "q3",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=cfg_inherited,
        organization=organization,
        workspace=workspace,
    )
    assert "reasoning_effort" not in defn_inherited.runtime_config["run_config"]
    assert defn_auto.launch_fingerprint() != defn_inherited.launch_fingerprint()
    assert defn_auto.launch_fingerprint() != defn_explicit.launch_fingerprint()

    sel = _selection_for(execution, calls, user)
    with (
        patch("simulate.services.ask_engine.launch_gate"),
        patch("simulate.services.ask_engine._queue"),
    ):
        ask = ask_engine.launch_ask(
            sel,
            [defn_explicit, defn_auto],
            organization=organization,
            workspace_id=workspace.id,
            asked_by=user,
            accepted_credits=None,
            accepted_answers=2,
            answers_required=True,
        )

    reloaded = SimulateAsk.objects.get(id=ask.id)
    stored_explicit, stored_auto = reloaded.questions[0], reloaded.questions[1]
    assert stored_explicit["runtime_config"]["run_config"] == {
        "model_params": {"temperature": 0.4, "max_tokens": 2048},
        "reasoning_effort": "low",
    }
    assert "reasoning_effort" in stored_auto["runtime_config"]["run_config"]
    assert stored_auto["runtime_config"]["run_config"]["reasoning_effort"] is None

    # Compare build_eval_instance kwargs between the run and the persisted ask.
    explicit_inst = evals_module.build_eval_instance(
        copy.deepcopy(stored_explicit["runtime_config"]),
        template,
        organization,
        model=stored_explicit["config_model"],
        workspace=workspace,
        with_examples=False,
    )
    assert explicit_inst.init_kwargs["reasoning_effort"] == "low"
    assert explicit_inst.init_kwargs["model_params"]["temperature"] == 0.4
    assert explicit_inst.init_kwargs["model_params"]["max_tokens"] == 2048

    auto_run_inst = evals_module.build_eval_instance(
        copy.deepcopy(cfg_auto.config),
        template,
        organization,
        model=cfg_auto.model,
        workspace=workspace,
    )
    auto_ask_inst = evals_module.build_eval_instance(
        copy.deepcopy(stored_auto["runtime_config"]),
        template,
        organization,
        model=stored_auto["config_model"],
        workspace=workspace,
        with_examples=False,
    )
    assert auto_run_inst.init_kwargs["reasoning_effort"] is None
    assert auto_ask_inst.init_kwargs["reasoning_effort"] is None
    assert "reasoning_effort" not in auto_run_inst.init_kwargs["model_params"]
    assert "reasoning_effort" not in auto_ask_inst.init_kwargs["model_params"]
    assert auto_ask_inst.init_kwargs["model_params"] == {"temperature": 0.5}

    # Also verify real AgentEvaluator (not stubbed) resolves reasoning_effort=None
    # rather than reverting to template.config["model_params"]["reasoning_effort"]="high".
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

    real_auto = AgentEvaluator(**auto_ask_inst.init_kwargs)
    assert real_auto.reasoning_effort is None
    assert real_auto._model_params == {"temperature": 0.5}

    real_explicit = AgentEvaluator(**explicit_inst.init_kwargs)
    assert real_explicit.reasoning_effort == "low"
    assert real_explicit._model_params == {
        "temperature": 0.4,
        "max_tokens": 2048,
        "reasoning_effort": "low",
    }
