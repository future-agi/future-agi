"""Enterprise-backed parity and side-effect tests for config-backed asks (real AgentEvaluator & real resolve_version).

Runs where ee/ is present; skipped cleanly on OSS builds.
Never patches resolve_version; compares the ask's stored model to the grading evaluator's
_model rather than to a hardcoded value.
"""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.utils import evals as evals_module
from simulate.models import SimulateEvalConfig, SimulateEvalResult
from simulate.services import ask_engine, run_asks
from simulate.services.ask_selection import LaunchRefused
from simulate.tests import test_ask_configured_eval as configured
from simulate.tests import test_ask_engine as typed

pytest.importorskip("ee.evals.llm.agent_evaluator.evaluator")

pytestmark = pytest.mark.requires_ee

# Shared fixtures bound by name so pytest discovers them here.
agent_definition = typed.agent_definition
agent_version = typed.agent_version
simulator_agent = typed.simulator_agent
scenario = typed.scenario
run = typed.run
calls = typed.calls
selection = typed.selection
gate_passes = typed.gate_passes
queued = typed.queued
_settle_not_queued = typed._settle_not_queued
agent_model = configured.agent_model

_WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


def _write_queries(captured) -> list[str]:
    return [
        q["sql"]
        for q in captured.captured_queries
        if q["sql"].lstrip().upper().startswith(_WRITE_PREFIXES)
    ]


def _make_agent_template(
    organization,
    workspace,
    user,
    *,
    model="turing_large",
    config_model="turing_large",
    version_model=None,
    versioned=True,
):
    criteria = "Judge {{agent_prompt}}. Answer Yes or No."
    config = {
        "eval_type_id": "AgentEvaluator",
        "output": "choices",
        "required_keys": ["agent_prompt"],
        "rule_prompt": criteria,
        "agent_mode": "quick",
    }
    if config_model is not None:
        config["model"] = config_model
    template = EvalTemplate.no_workspace_objects.create(
        name=f"run-eval-ee-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        config=config,
        criteria=criteria,
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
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


# --- Parity test through stored rows for all 5 model-source shapes ------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    "shape",
    [
        "column_only",
        "version_plus_column",
        "top_level_copied_plus_different_column",
        "no_model_passed",
    ],
)
def test_ruling7_parity_through_stored_rows_non_decision_shapes(
    organization,
    workspace,
    user,
    run,
    calls,
    selection,
    gate_passes,
    queued,
    agent_model,
    shape,
):
    """For each shape where model sources disagree, the model stored by the ask equals
    the _model on the real grading evaluator built through run_eval_func (real resolve_version)."""
    if shape == "column_only":
        template = _make_agent_template(
            organization,
            workspace,
            user,
            model="turing_large",
            config_model="turing_large",
        )
        eval_config = SimulateEvalConfig.objects.create(
            eval_template=template,
            run_test=run.run_test,
            name=template.name,
            model="gpt-4o",
            config={},
        )
    elif shape == "version_plus_column":
        template = _make_agent_template(
            organization,
            workspace,
            user,
            model="turing_large",
            config_model="turing_large",
            version_model="claude-3-5-sonnet",
            versioned=True,
        )
        eval_config = SimulateEvalConfig.objects.create(
            eval_template=template,
            run_test=run.run_test,
            name=template.name,
            model="gpt-4o",
            config={},
        )
    elif shape == "top_level_copied_plus_different_column":
        template = _make_agent_template(
            organization,
            workspace,
            user,
            model="turing_large",
            config_model="gpt-4o-mini",
        )
        eval_config = SimulateEvalConfig.objects.create(
            eval_template=template,
            run_test=run.run_test,
            name=template.name,
            model="gpt-4o",
            config={"model": "gpt-4o-mini"},
        )
    elif shape == "no_model_passed":
        template = _make_agent_template(
            organization, workspace, user, model="", config_model="gpt-4o-mini"
        )
        eval_config = SimulateEvalConfig.objects.create(
            eval_template=template,
            run_test=run.run_test,
            name=template.name,
            model=None,
            config={},
        )
    else:
        raise AssertionError(f"unexpected shape {shape}")

    defn = ask_engine.configured_eval(
        "q1",
        template,
        modality="voice",
        mapping={"agent_prompt": "agent_instructions"},
        eval_config=eval_config,
        organization=organization,
        workspace=workspace,
    )
    ask = ask_engine.launch_ask(
        selection,
        [defn],
        organization=organization,
        workspace_id=workspace.id,
        asked_by=user,
        accepted_credits=None,
        accepted_answers=len(calls),
        answers_required=True,
    )
    stored_model = ask.questions[0]["model"]

    # Capture the real evaluator instance built during actual grading of the stored row.
    grading_instances = []
    real_create = EvaluationRunner._create_eval_instance

    def capture_instance(self, *args, **kwargs):
        inst = real_create(self, *args, **kwargs)
        grading_instances.append(inst)
        return inst

    row = SimulateEvalResult.objects.filter(ask=ask).first()
    with patch.object(EvaluationRunner, "_create_eval_instance", capture_instance):
        ask_engine.grade_row(str(row.id))

    assert len(grading_instances) == 1
    grading_instance = grading_instances[0]
    assert grading_instance._model == getattr(
        grading_instance, "_effective_model", grading_instance._model
    )
    assert stored_model == grading_instance._model

    # Also verify run's own executor call shape builds the exact same _model.
    run_instance = evals_module.build_eval_instance(
        eval_config.config.copy() if eval_config.config else {},
        template,
        organization,
        model=eval_config.model,
        workspace=workspace,
        kb_id=eval_config.kb_id,
    )
    assert stored_model == run_instance._model


@pytest.mark.django_db
def test_ruling7_shape5_decision_model_in_top_level_setting(
    organization, workspace, user, run
):
    """Shape 5: decision model in top-level config['model'] with a different column model.
    The ask's build path resolves the same _model as grading, and configured_eval refuses it."""
    pytest.importorskip("ee.evals.llm.jev_evaluator.evaluator")
    template = _make_agent_template(
        organization, workspace, user, model="turing_large", config_model="turing_large"
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        model="gpt-4o",
        config={"model": "jev-latest"},
    )
    with (
        patch("tfc.capabilities.service.check_or_raise"),
        patch(
            "evaluations.engine.instance._get_typesafe_api_key",
            return_value="test-typesafe-key",
        ),
    ):
        # Grading's build path and ask's lifted build path arrive at the exact same _model.
        grading_instance = evals_module.build_eval_instance(
            eval_config.config.copy(),
            template,
            organization,
            model=eval_config.model,
            workspace=workspace,
            kb_id=eval_config.kb_id,
        )
        runtime_config, _ = ask_engine._extract_eval_config_settings(
            template, eval_config
        )
        ask_instance = evals_module.build_eval_instance(
            runtime_config,
            template,
            organization,
            model=eval_config.model,
            workspace=workspace,
            kb_id=eval_config.kb_id,
        )
        assert ask_instance._model == grading_instance._model

        # And configured_eval refuses it on the model read back.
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
        assert refused.value.code == ask_engine.REFUSAL_DECISION_MODEL_UNSUPPORTED


# --- Real AgentEvaluator building does nothing that matters -------------------------


@pytest.mark.django_db
def test_ruling3_real_agent_evaluator_building_does_nothing_that_matters(
    organization, workspace, user, run, calls, selection
):
    from ee.falcon_ai.llm_client import FalconLLMClient

    template = _make_agent_template(
        organization, workspace, user, model="turing_large", version_model="gpt-4o-mini"
    )
    kb = KnowledgeBaseFile.objects.create(
        name="Real KB", organization=organization, workspace=workspace
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        model="gpt-4o",
        kb_id=kb,
        config={"run_config": {"agent_mode": "deep", "check_internet": True}},
    )

    def _fail(*args, **kwargs):
        raise AssertionError(
            "building evaluator must not call model client or usage emitter"
        )

    with (
        patch.object(FalconLLMClient, "stream_completion", side_effect=_fail),
        patch("ee.usage.services.emitter.emit", side_effect=_fail),
        patch(
            "simulate.services.ask_selection._agent_evals_allowed", return_value=True
        ),
        patch(
            "simulate.services.ask_selection._usage_check",
            return_value=type("Ok", (), {"allowed": True})(),
        ),
    ):
        # Verify _model == _effective_model straight after building.
        built = evals_module.build_eval_instance(
            {"run_config": {"agent_mode": "deep", "check_internet": True}},
            template,
            organization,
            model="gpt-4o",
            workspace=workspace,
            kb_id=kb,
        )
        assert built._model == built._effective_model == "gpt-4o"

        # Check: zero INSERT/UPDATE/DELETE with real resolve_version.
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
            checked = run_asks.check_run_ask(
                selection, [defn], organization=organization
            )
        assert checked["refusal"] is None
        assert _write_queries(check_queries) == []

        # Launch build step: zero INSERT/UPDATE/DELETE with real resolve_version.
        with CaptureQueriesContext(connection) as launch_build_queries:
            ask_engine._configured_template(defn, organization, workspace.id)
        assert _write_queries(launch_build_queries) == []


@pytest.mark.django_db
def test_legacy_nested_keys_ignored_by_real_agent_evaluator_preserve_run_ask_parity(
    organization, workspace, user, run, calls, selection, gate_passes, queued
):
    import copy

    template = _make_agent_template(
        organization, workspace, user, model="turing_large", versioned=False
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        model="gpt-4o",
        config={
            "config": {
                "custom_eval": True,
                "required_keys": ["agent_prompt"],
                "param_modalities": {"agent_prompt": "text"},
                "provider": "openai",
                "api_key": "leaked-key-must-never-travel",
                "model_type": "turing_large",
            },
            "run_config": {"agent_mode": "deep", "check_internet": True},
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
    ask = ask_engine.launch_ask(
        selection,
        [defn],
        organization=organization,
        workspace_id=workspace.id,
        asked_by=user,
        accepted_credits=None,
        accepted_answers=len(calls),
        answers_required=True,
    )
    stored_q = ask.questions[0]
    assert "leaked-key-must-never-travel" not in str(stored_q)

    run_built = evals_module.build_eval_instance(
        copy.deepcopy(eval_config.config),
        template,
        organization,
        model=eval_config.model,
        workspace=workspace,
    )
    ask_built = evals_module.build_eval_instance(
        copy.deepcopy(stored_q["runtime_config"]),
        template,
        organization,
        model=stored_q["config_model"],
        workspace=workspace,
        with_examples=False,
    )
    assert ask_built.__dict__ == run_built.__dict__


@pytest.mark.django_db
def test_binding_call_context_accepted_while_template_context_stays_refused(
    organization, workspace, user, run
):
    import copy

    from common.utils.data_injection import is_enabled

    template = _make_agent_template(
        organization, workspace, user, model="gpt-4o", versioned=False
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        model="gpt-4o-mini",
        config={
            "run_config": {
                "agent_mode": "quick",
                "data_injection": {"variables_only": True, "call_context": True},
            }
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
    assert defn.model == "gpt-4o-mini"
    assert "data_injection" not in (defn.runtime_config.get("run_config") or {})
    ask_built = evals_module.build_eval_instance(
        copy.deepcopy(dict(defn.runtime_config)),
        template,
        organization,
        model=defn.config_model,
        workspace=workspace,
        with_examples=False,
    )
    assert not is_enabled(ask_built.data_injection, "call_context")

    # Template-level data_injection remains refused as eval_not_offered.
    template.config = {**template.config, "data_injection": {"call_context": True}}
    template.save(update_fields=["config"])
    with pytest.raises(LaunchRefused) as di_refused:
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )
    assert di_refused.value.code == "eval_not_offered"

    # Template-level {{call.*}} reference remains refused as eval_not_offered.
    criteria_with_call = (
        "Judge {{agent_prompt}} with {{call.ended_reason}}. Answer Yes or No."
    )
    template.config = {
        **template.config,
        "data_injection": {"variables_only": True},
        "rule_prompt": criteria_with_call,
    }
    template.criteria = criteria_with_call
    template.save(update_fields=["config", "criteria"])
    with pytest.raises(LaunchRefused) as call_refused:
        ask_engine.configured_eval(
            "q1",
            template,
            modality="voice",
            mapping={"agent_prompt": "agent_instructions"},
            eval_config=eval_config,
            organization=organization,
            workspace=workspace,
        )
    assert call_refused.value.code == "eval_not_offered"


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", [0, 1])
def test_a_config_backed_ask_stores_the_model_of_the_version_it_grades(
    organization,
    workspace,
    user,
    run,
    calls,
    selection,
    gate_passes,
    queued,
    agent_model,
    settings,
    enabled,
):
    """The template model a config-backed ask stores is the one its evaluator is built
    from, so a grading with the switch on is not closed as changed: the saved version's
    model when evaluators build from it, the row's otherwise."""
    settings.EVAL_BUILD_FROM_VERSION_ENABLED = enabled
    template = _make_agent_template(
        organization,
        workspace,
        user,
        model="turing_large",
        config_model="turing_large",
        version_model="claude-3-5-sonnet",
    )
    eval_config = SimulateEvalConfig.objects.create(
        eval_template=template,
        run_test=run.run_test,
        name=template.name,
        model="gpt-4o",
        config={},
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
    ask = ask_engine.launch_ask(
        selection,
        [defn],
        organization=organization,
        workspace_id=workspace.id,
        asked_by=user,
        accepted_credits=None,
        accepted_answers=len(calls),
        answers_required=True,
    )

    expected = "claude-3-5-sonnet" if enabled else "turing_large"
    assert ask.questions[0]["template_model"] == expected

    row = SimulateEvalResult.objects.filter(ask=ask).first()
    ask_engine.grade_row(str(row.id))
    row.refresh_from_db()
    assert row.cause != "question_changed", (row.state, row.cause)
