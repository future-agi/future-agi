"""The agent prompt optimiser grades each evaluation with the saved template as of
its version, read once at the top of the call, when building from saved versions
is enabled. With it off, every route hands the engine what it does today.

Routes: the simulation activity (an object rebuilt from stored data), a scenario
task (a proxy that carries only the id), the in-process task (no organization,
so the build without the engine) and the dataset optimisation.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from django.test import override_settings

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.services.eval_template_as_of import is_template_version_copy

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

ROW_MODEL = "gpt-4o"
VERSION_MODEL = "gpt-4.1"
BINDING_MODEL = "claude-sonnet-4-5"
PROMPT_MODEL = "gpt-4o-mini"
SNAPSHOT_MODEL = "gpt-4.1-nano"
CONFIG = {
    "eval_type_id": "CustomPromptEvaluator",
    "output": "score",
    "required_keys": ["input"],
    "rule_prompt": "Judge {{input}}",
}
# What the stored data carried when the optimisation started.
STALE_CONFIG = {**CONFIG, "rule_prompt": "An older prompt {{input}}"}
SIMULATION_ENGINE = "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func"
DATASET_ENGINE = "model_hub.views.utils.evals.run_eval_func"


def saved_template(organization, workspace, *, with_version=True):
    template = EvalTemplate.objects.create(
        name=f"optimiser-version-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        model=ROW_MODEL,
        config=dict(CONFIG),
        output_type_normalized="percentage",
        choice_scores=None,
    )
    if with_version:
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot=dict(CONFIG),
            model=VERSION_MODEL,
            organization=organization,
            workspace=workspace,
            output_type_normalized="deterministic",
            choice_scores={"Pass": 1.0, "Fail": 0.0},
        )
    return template


def template_whose_version_names_its_model_in_config(
    organization, workspace, *, row_model
):
    """The version's model field is empty; only its config names the model."""
    template = EvalTemplate.objects.create(
        name=f"optimiser-config-model-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        model=row_model,
        config=dict(CONFIG),
        output_type_normalized="percentage",
        choice_scores=None,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot={**CONFIG, "model": SNAPSHOT_MODEL},
        model="",
        organization=organization,
        workspace=workspace,
    )
    return template


def rebuilt(template_id, model=ROW_MODEL):
    """The unsaved object the optimiser rebuilds from its stored data. Its model
    is the stored one: the binding's own, else the row's at the start."""
    return EvalTemplate(
        id=template_id, name="rebuilt", config=dict(STALE_CONFIG), model=model
    )


def proxy(template):
    """What a scenario task holds: its serialized template, with no owner."""
    from tfc.temporal.agent_prompt_optimiser.eval_activities import (
        EvalTemplateProxy,
    )

    return EvalTemplateProxy(
        {
            "id": str(template.id),
            "name": template.name,
            "config": dict(STALE_CONFIG),
            "model": ROW_MODEL,
        }
    )


def binding(held, model=None):
    return SimpleNamespace(
        eval_template=held, model=model, mapping={"input": "transcript"}, config={}
    )


def simulation_evaluator(organization):
    pytest.importorskip("optuna")  # optional agent-optimizer extra
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    evaluator = SimulationEvaluator.__new__(SimulationEvaluator)
    evaluator.organization = organization
    evaluator.workspace = None
    evaluator.eval_source = "test"
    evaluator.eval_lookup = {}
    evaluator._eval_template_cache = {}
    return evaluator


def dataset_evaluator(organization):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    evaluator = DirectEvaluator.__new__(DirectEvaluator)
    evaluator.organization = organization
    evaluator.workspace = None
    evaluator.eval_source = "test"
    evaluator.execution_model = PROMPT_MODEL
    return evaluator


def run_simulation(evaluator, config, enabled, output="Pass"):
    engine = Mock(return_value={"output": output, "reason": "ok"})
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled),
        patch("django.db.close_old_connections"),
        patch(SIMULATION_ENGINE, engine),
    ):
        score, reason = evaluator._run_eval_with_config(config, "hello", "prompt", {})
    return engine, score, reason


def run_dataset(evaluator, config, enabled, output="Pass"):
    engine = Mock(return_value={"output": output, "reason": "ok"})
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled),
        patch(DATASET_ENGINE, engine),
    ):
        score, reason = evaluator._run_eval_with_config(
            config, {"input": "hello"}, "an answer", "prompt"
        )
    return engine, score, reason


def handed_the_version(engine, template):
    kwargs = engine.call_args.kwargs
    handed = kwargs["template"]
    assert is_template_version_copy(handed)
    assert handed.pk == template.pk
    assert handed.config == CONFIG
    assert kwargs["model"] == VERSION_MODEL
    assert kwargs["resolved_version"] == EvalTemplateVersion.objects.get_default(
        template
    )


# --- with the setting on ------------------------------------------------------


def test_the_simulation_activity_hands_the_engine_a_copy_of_the_row_as_of_its_version(
    organization, workspace
):
    template = saved_template(organization, workspace)
    evaluator = simulation_evaluator(organization)

    engine, _, _ = run_simulation(evaluator, binding(rebuilt(template.id)), 1)

    handed_the_version(engine, template)


def test_a_scenario_task_hands_the_engine_a_copy_of_the_row_as_of_its_version(
    organization, workspace
):
    template = saved_template(organization, workspace)
    evaluator = simulation_evaluator(organization)

    engine, _, _ = run_simulation(evaluator, binding(proxy(template)), 1)

    handed_the_version(engine, template)


def test_the_dataset_optimisation_hands_the_engine_a_copy_of_the_row_as_of_its_version(
    organization, workspace
):
    template = saved_template(organization, workspace)
    evaluator = dataset_evaluator(organization)

    engine, _, _ = run_dataset(evaluator, binding(rebuilt(template.id)), 1)

    handed_the_version(engine, template)


@pytest.mark.parametrize("route", ["simulation", "dataset"])
def test_the_score_reads_the_versions_output_type_and_choice_scores(
    organization, workspace, route
):
    template = saved_template(organization, workspace)
    config = binding(rebuilt(template.id))
    if route == "simulation":
        _, score, _ = run_simulation(simulation_evaluator(organization), config, 1)
    else:
        _, score, _ = run_dataset(dataset_evaluator(organization), config, 1)

    # "Pass" scores 1.0 by the version's choice scores; as a percentage it
    # cannot be scored at all.
    assert score == 1.0


def test_a_simulation_lookup_that_fails_is_that_evaluations_error_and_builds_nothing(
    organization, workspace
):
    template = saved_template(organization, workspace)
    evaluator = simulation_evaluator(organization)
    with (
        patch(
            "evaluations.engine.instance.resolve_version",
            side_effect=RuntimeError("version lookup failed"),
        ),
        patch("agentic_eval.core_evals.fi_evals.CustomPromptEvaluator") as fallback,
    ):
        engine, score, reason = run_simulation(
            evaluator, binding(rebuilt(template.id)), 1
        )

    engine.assert_not_called()
    fallback.assert_not_called()
    assert score == 0.0
    assert "version lookup failed" in reason


def test_a_dataset_lookup_that_fails_is_that_evaluations_error_and_builds_nothing(
    organization, workspace
):
    template = saved_template(organization, workspace)
    evaluator = dataset_evaluator(organization)
    engine = Mock()
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1),
        patch(
            "evaluations.engine.instance.resolve_version",
            side_effect=RuntimeError("version lookup failed"),
        ),
        patch(DATASET_ENGINE, engine),
        patch("agentic_eval.core_evals.fi_evals.CustomPromptEvaluator") as fallback,
        pytest.raises(RuntimeError, match="version lookup failed"),
    ):
        evaluator._run_eval_with_config(
            binding(rebuilt(template.id)), {"input": "hello"}, "an answer", "prompt"
        )

    engine.assert_not_called()
    fallback.assert_not_called()


def test_a_dataset_row_scores_a_failed_lookup_zero_and_still_scores_the_rest(
    organization, workspace
):
    from model_hub.services import optimiser_eval_template as module

    failing = saved_template(organization, workspace)
    working = saved_template(organization, workspace)
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1):
        # Read here: the row's evaluations run on the event loop, where a new
        # connection cannot see this test's rows.
        working_lookup = module.template_for_optimiser_eval(rebuilt(working.id))

    def lookup(held):
        if held.id == failing.id:
            raise RuntimeError("version lookup failed")
        return working_lookup

    evaluator = dataset_evaluator(organization)
    evaluator.user_eval_configs = [
        binding(rebuilt(failing.id)),
        binding(rebuilt(working.id)),
    ]
    evaluator.template_variables = None
    evaluator.initial_agent_prompt = ""
    evaluator.max_parallel_evals = 1
    engine = Mock(return_value={"output": "Pass", "reason": "ok"})
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1),
        patch.object(module, "template_for_optimiser_eval", side_effect=lookup),
        patch(DATASET_ENGINE, engine),
        patch.object(
            type(evaluator), "_call_llm_async", AsyncMock(return_value="an answer")
        ),
    ):
        (result,) = evaluator.evaluate(
            [{"agent_prompt": "Answer {{input}}", "input": {"input": "hello"}}]
        )

    (failed_score, failed_reason), (other_score, _) = result.metadata[
        "individual_scores"
    ]
    assert failed_score == 0.0
    assert "version lookup failed" in failed_reason
    assert other_score == 1.0
    assert result.score == 0.5
    engine.assert_called_once()
    handed_the_version(engine, working)


def test_the_build_without_the_engine_reads_the_copys_config_and_model(
    organization, workspace
):
    # The in-process task passes no organization, so it never uses the engine.
    template = saved_template(organization, workspace)
    evaluator = simulation_evaluator(None)
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1),
        patch("django.db.close_old_connections"),
        patch("agentic_eval.core_evals.fi_evals.CustomPromptEvaluator") as built,
    ):
        built.__name__ = "CustomPromptEvaluator"
        evaluator._run_eval_with_config(
            binding(rebuilt(template.id)), "hello", "prompt", {}
        )

    kwargs = built.call_args.kwargs
    assert kwargs["rule_prompt"] == CONFIG["rule_prompt"]
    assert kwargs["model"] == VERSION_MODEL


@pytest.mark.parametrize(
    "enabled, expected",
    [(1, ["close", "lookup", "close"]), (0, ["lookup", "close"])],
)
def test_the_simulation_route_closes_old_connections_before_the_lookup_only_when_on(
    organization, workspace, enabled, expected
):
    from model_hub.services import optimiser_eval_template as module

    template = saved_template(organization, workspace)
    real = module.template_for_optimiser_eval
    order = []

    def lookup(held):
        order.append("lookup")
        return real(held)

    evaluator = simulation_evaluator(organization)
    with (
        override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=enabled),
        patch(
            "django.db.close_old_connections",
            side_effect=lambda: order.append("close"),
        ),
        patch.object(module, "template_for_optimiser_eval", side_effect=lookup),
        patch(SIMULATION_ENGINE, Mock(return_value={"output": "Pass"})),
    ):
        evaluator._run_eval_with_config(
            binding(rebuilt(template.id)), "hello", "prompt", {}
        )
    assert order == expected


@pytest.mark.parametrize("route", ["simulation", "dataset"])
def test_each_evaluation_looks_its_template_up_once(organization, workspace, route):
    from model_hub.services import optimiser_eval_template as module

    template = saved_template(organization, workspace)
    config = binding(rebuilt(template.id))
    with patch.object(
        module,
        "template_for_optimiser_eval",
        side_effect=module.template_for_optimiser_eval,
    ) as lookup:
        if route == "simulation":
            run_simulation(simulation_evaluator(organization), config, 1)
        else:
            run_dataset(dataset_evaluator(organization), config, 1)

    lookup.assert_called_once()


def test_a_scenario_task_built_from_stored_data_hands_in_the_version(
    organization, workspace
):
    # Stored data -> rebuild -> serialised for the scenario task -> rebuilt
    # there as proxies -> graded.
    pytest.importorskip("optuna")  # optional agent-optimizer extra
    from ee.tests.test_optimize_from_execution_shell_reconstruction import (
        _eval_data,
        _execution_data,
        _reconstruct_eval_configs,
    )
    from tfc.temporal.agent_prompt_optimiser.eval_activities import (
        _reconstruct_evaluator,
        serialize_evaluator_config,
    )

    template = saved_template(organization, workspace)
    data = {
        **_eval_data(
            template_id=str(template.id),
            template_name=template.name,
            template_config=dict(STALE_CONFIG),
            model=ROW_MODEL,
            mapping={"input": "transcript"},
        ),
        "binding_model": None,
    }
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1):
        (config,) = _reconstruct_eval_configs(_execution_data(data))
        stored = serialize_evaluator_config(
            [config], [], use_synthetic=False, organization=organization
        )
        evaluator = _reconstruct_evaluator(stored)
    (held,) = evaluator.user_eval_configs

    engine, _, _ = run_simulation(evaluator, held, 1)

    handed_the_version(engine, template)


def test_the_rebuild_gives_the_binding_its_own_model_and_the_template_the_stored_one():
    pytest.importorskip("optuna")  # optional agent-optimizer extra
    from ee.tests.test_optimize_from_execution_shell_reconstruction import (
        _eval_data,
        _execution_data,
        _reconstruct_eval_configs,
    )

    data = {**_eval_data(model=ROW_MODEL), "binding_model": None}
    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1):
        (config,) = _reconstruct_eval_configs(_execution_data(data))

    assert config.model is None
    assert config.eval_template.model == ROW_MODEL


@pytest.mark.parametrize("row_model", [ROW_MODEL, None])
@pytest.mark.parametrize("route", ["simulation", "dataset"])
def test_the_engine_gets_the_versions_config_model_when_its_model_field_is_empty(
    organization, workspace, route, row_model
):
    template = template_whose_version_names_its_model_in_config(
        organization, workspace, row_model=row_model
    )
    config = binding(rebuilt(template.id, model=row_model))
    if route == "simulation":
        engine, _, _ = run_simulation(simulation_evaluator(organization), config, 1)
    else:
        engine, _, _ = run_dataset(dataset_evaluator(organization), config, 1)

    assert engine.call_args.kwargs["model"] == SNAPSHOT_MODEL


# --- in both states -----------------------------------------------------------


@pytest.mark.parametrize("enabled", [0, 1])
@pytest.mark.parametrize("route", ["simulation", "dataset"])
def test_a_bindings_own_model_is_the_model_handed_in(
    organization, workspace, route, enabled
):
    template = saved_template(organization, workspace)
    # Both stored values are the binding's own model when it has one.
    config = binding(rebuilt(template.id, model=BINDING_MODEL), model=BINDING_MODEL)
    if route == "simulation":
        engine, _, _ = run_simulation(
            simulation_evaluator(organization), config, enabled
        )
    else:
        engine, _, _ = run_dataset(dataset_evaluator(organization), config, enabled)

    assert engine.call_args.kwargs["model"] == BINDING_MODEL


def test_a_template_with_no_version_runs_from_its_row(organization, workspace):
    template = saved_template(organization, workspace, with_version=False)
    evaluator = simulation_evaluator(organization)

    engine, _, _ = run_simulation(evaluator, binding(rebuilt(template.id)), 1)

    kwargs = engine.call_args.kwargs
    assert is_template_version_copy(kwargs["template"])
    assert kwargs["template"].config == CONFIG
    assert kwargs["model"] == ROW_MODEL
    assert kwargs["resolved_version"] is None


@pytest.mark.parametrize("route", ["simulation", "dataset"])
def test_a_template_whose_row_is_gone_runs_as_today(organization, route):
    held = rebuilt(uuid.uuid4())
    config = binding(held)
    if route == "simulation":
        engine, _, _ = run_simulation(simulation_evaluator(organization), config, 1)
    else:
        engine, _, _ = run_dataset(dataset_evaluator(organization), config, 1)

    kwargs = engine.call_args.kwargs
    assert kwargs["template"] is held
    assert kwargs["model"] == ROW_MODEL
    assert "resolved_version" not in kwargs


# --- with the setting off -----------------------------------------------------


@pytest.mark.parametrize(
    "route, queries", [("activity", 0), ("scenario task", 1), ("dataset", 1)]
)
def test_with_the_setting_off_each_route_hands_in_todays_template_and_model(
    organization, workspace, route, queries, django_assert_num_queries
):
    template = saved_template(organization, workspace)
    held = proxy(template) if route == "scenario task" else rebuilt(template.id)
    # With the setting off the binding holds the stored model, as today.
    config = binding(held, model=ROW_MODEL)
    # Only today's row read: the scenario task and the dataset read it, the
    # activity holds it already.
    with (
        patch(
            "evaluations.engine.instance.resolve_version",
            side_effect=AssertionError("a version was looked up"),
        ),
        django_assert_num_queries(queries),
    ):
        if route == "dataset":
            engine, _, _ = run_dataset(dataset_evaluator(organization), config, 0)
        else:
            engine, _, _ = run_simulation(simulation_evaluator(organization), config, 0)

    kwargs = engine.call_args.kwargs
    if route == "activity":
        assert kwargs["template"] is held
    else:
        # The scenario task and the dataset read the row, as they do today.
        assert kwargs["template"].pk == template.pk
        assert not is_template_version_copy(kwargs["template"])
    assert kwargs["model"] == ROW_MODEL
    assert "resolved_version" not in kwargs
