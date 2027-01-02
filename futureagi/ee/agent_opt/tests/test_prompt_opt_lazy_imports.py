"""Prompt optimization in a build without the `prompt-opt` extra.

`optuna` and `gepa` are optional and only two methods use them. The other four
must run without them, and the two must fail with an error that names the
missing package, not the Enterprise Edition.
"""

import asyncio
import importlib
import sys
import types
from unittest.mock import Mock

import pytest
from temporalio.exceptions import ActivityError, ApplicationError

from tfc.capabilities.tests.optimization_fixtures import (
    optimization_license as optimization_license,
)
from tfc.ee_loader import is_missing_ee
from tfc.temporal.agent_prompt_optimiser import activities as agent_activities
from tfc.temporal.common.evaluation_denials import evaluation_denial_message
from tfc.temporal.dataset_optimization import activities as dataset_activities
from tfc.utils.optimiser_errors import missing_prompt_opt_error

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

OPTIMIZERS = "ee.agent_opt.optimizers"
AGENT = "ee.agenthub.fix_your_agent.fix_your_agent"
PACKAGES = {"bayesian": "optuna", "gepa": "gepa"}
CORE_OPTIMIZERS = {
    "random_search": "RandomSearchOptimizer",
    "metaprompt": "MetaPromptOptimizer",
    "protegi": "ProTeGi",
    "promptwizard": "PromptWizardOptimizer",
}


def assert_names_the_package(message, package):
    assert f"`{package}`" in message
    assert "`prompt-opt`" in message
    assert "Enterprise" not in message
    assert "EE" not in message
    assert "ee." not in message


@pytest.fixture
def agent_module(monkeypatch):
    """FixYourAgent, imported again with optuna and gepa absent."""
    # Load everything else first, so that only these modules are imported again.
    importlib.import_module(AGENT)
    for name in (OPTIMIZERS, AGENT):
        parent, _, child = name.rpartition(".")
        # Importing again rebinds the parent's attribute; put it back afterwards.
        monkeypatch.setattr(sys.modules[parent], child, sys.modules[name])
    for name in list(sys.modules):
        if name in (OPTIMIZERS, AGENT) or name.startswith(f"{OPTIMIZERS}."):
            monkeypatch.delitem(sys.modules, name)
    for name in ("optuna", "gepa", "gepa.optimize_anything"):
        # None makes `import <name>` raise ModuleNotFoundError.
        monkeypatch.setitem(sys.modules, name, None)

    module = importlib.import_module(AGENT)
    monkeypatch.setattr(module, "update_agent_optimiser_run_step", Mock())
    return module


def optimize(agent_module, optimizer_type, **overrides):
    kwargs = {
        "initial_agent_prompt": "Answer {{q}}",
        "scenarios": [{"call_execution_id": "synthetic-1", "input": {"q": "One?"}}],
        "eval_configs": [],
        "optimizer_type": optimizer_type,
        "optimization_model": "gpt-4o-mini",
        "api_key": "sk-synthetic-not-a-real-key",
        "api_key_provider": "openai",
        "use_direct_evaluation": True,
        "skip_baseline": True,
    }
    kwargs.update(overrides)
    return agent_module.FixYourAgent().optimize(**kwargs)


def test_optimizers_package_imports_without_the_extra(agent_module):
    optimizers = sys.modules[OPTIMIZERS]

    assert sys.modules[f"{OPTIMIZERS}.bayesian_search"].optuna is None
    assert sys.modules[f"{OPTIMIZERS}.gepa"].oa is None
    for name in optimizers.__all__:
        assert getattr(optimizers, name) is not None


@pytest.mark.parametrize("optimizer_type", sorted(CORE_OPTIMIZERS))
def test_other_methods_run_without_the_extra(monkeypatch, agent_module, optimizer_type):
    from ee.agent_opt.types import OptimizationResult

    result = OptimizationResult(best_prompt="Improved {{q}}", history=[])
    run = Mock(return_value=result)
    optimizer_class = getattr(agent_module, CORE_OPTIMIZERS[optimizer_type])
    monkeypatch.setattr(optimizer_class, "optimize", run)

    assert optimize(agent_module, optimizer_type) is result
    run.assert_called_once()


@pytest.mark.parametrize(("optimizer_type", "package"), sorted(PACKAGES.items()))
def test_missing_package_fails_before_the_baseline(
    monkeypatch, agent_module, optimizer_type, package
):
    evaluator_class = Mock()
    monkeypatch.setattr(
        "ee.agenthub.fix_your_agent.direct_evaluator.DirectEvaluator", evaluator_class
    )

    with pytest.raises(ImportError) as raised:
        optimize(agent_module, optimizer_type, skip_baseline=False)

    assert raised.value.name == package
    assert_names_the_package(str(raised.value), package)
    evaluator_class.assert_not_called()
    agent_module.update_agent_optimiser_run_step.assert_not_called()


def test_optimizers_used_directly_name_their_package(agent_module):
    with pytest.raises(ImportError) as raised:
        agent_module.BayesianSearchOptimizer()
    assert_names_the_package(str(raised.value), "optuna")

    optimizer = agent_module.GEPAOptimizer(reflection_model="gpt-4o-mini")
    with pytest.raises(ImportError) as raised:
        optimizer.optimize(
            evaluator=None, data_mapper=None, dataset=[], initial_prompts=["Hi"]
        )
    assert_names_the_package(str(raised.value), "gepa")


def test_missing_package_during_the_run_keeps_its_name(monkeypatch, agent_module):
    error = missing_prompt_opt_error("optuna")
    monkeypatch.setattr(
        agent_module.RandomSearchOptimizer, "optimize", Mock(side_effect=error)
    )

    with pytest.raises(ImportError) as raised:
        optimize(agent_module, "random_search")

    assert raised.value is error


def test_other_import_errors_during_the_run_stay_neutral(monkeypatch, agent_module):
    error = ImportError("synthetic internal detail", name="synthetic_sdk")
    monkeypatch.setattr(
        agent_module.RandomSearchOptimizer, "optimize", Mock(side_effect=error)
    )

    with pytest.raises(RuntimeError) as raised:
        optimize(agent_module, "random_search")

    assert "synthetic internal detail" not in str(raised.value)


class NoopHeartbeater:
    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


def run_activity(monkeypatch, activities, error):
    """Run the activity with its database work replaced by `error`."""

    def fake_sync_to_async(func, **_kwargs):
        async def call():
            if func.__name__ == "_sync":
                raise error

        return call

    monkeypatch.setattr(activities, "Heartbeater", NoopHeartbeater)
    monkeypatch.setattr(activities, "_safe_close_db", lambda: None)
    monkeypatch.setattr(activities, "sync_to_async", fake_sync_to_async)
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *_a, **_kw: None)
    asyncio.run(activities.run_optimization_activity({"run_id": "synthetic-run"}))


@pytest.mark.parametrize(
    "activities", [dataset_activities, agent_activities], ids=["dataset", "agent"]
)
@pytest.mark.parametrize("package", ["optuna", "gepa"])
def test_activity_names_the_missing_package_once(monkeypatch, activities, package):
    with pytest.raises(ApplicationError) as raised:
        run_activity(monkeypatch, activities, missing_prompt_opt_error(package))

    assert raised.value.non_retryable is True
    assert raised.value.type == "FeatureUnavailable"
    assert_names_the_package(raised.value.message, package)


@pytest.mark.parametrize(
    "activities", [dataset_activities, agent_activities], ids=["dataset", "agent"]
)
def test_activity_leaves_other_import_errors_alone(monkeypatch, activities):
    error = ImportError("synthetic", name="synthetic_sdk")

    with pytest.raises(ImportError) as raised:
        run_activity(monkeypatch, activities, error)

    assert raised.value is error


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("ee", "Dataset optimization requires ee.agenthub (EE)."),
        ("ee.agenthub", "Dataset optimization requires ee.agenthub (EE)."),
        (None, "Dataset optimization requires ee.agenthub (EE)."),
        ("numpy", "Dataset optimization could not load the `numpy` package."),
    ],
)
def test_dataset_import_failure_blames_ee_only_when_ee_is_missing(name, expected):
    failure = dataset_activities._import_failure(
        ImportError("synthetic", name=name), "ee.agenthub"
    )

    assert failure.message == expected
    assert failure.type == "FeatureUnavailable"
    assert failure.non_retryable is True


@pytest.mark.parametrize("package", ["optuna", "gepa"])
def test_dataset_import_failure_names_the_extra(package):
    failure = dataset_activities._import_failure(
        missing_prompt_opt_error(package), "ee.agenthub"
    )

    assert_names_the_package(failure.message, package)
    assert failure.non_retryable is True


def test_run_shows_the_missing_package_instead_of_activity_task_failed():
    cause = ApplicationError(
        str(missing_prompt_opt_error("optuna")),
        type="FeatureUnavailable",
        non_retryable=True,
    )
    failure = ActivityError(
        "Activity task failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="dataset_optimization_run_activity",
        activity_id="1",
        retry_state=None,
    )
    failure.__cause__ = cause

    assert evaluation_denial_message(failure) == cause.message
    assert_names_the_package(cause.message, "optuna")


@pytest.fixture
def stored_run(monkeypatch):
    run = Mock(optimiser_type="random_search", configuration={"num_variations": 1})
    monkeypatch.setattr(
        "simulate.utils.prompt_optimizer_scope.load_scoped_prompt_run", lambda _id: run
    )
    return run


@pytest.mark.usefixtures("optimization_license")
def test_agent_run_is_skipped_only_when_ee_is_missing(monkeypatch, stored_run):
    from simulate.utils.agent_prompt_optimiser import run_agent_prompt_optimiser

    monkeypatch.setitem(sys.modules, AGENT, None)
    with pytest.raises(ImportError) as missing:
        importlib.import_module(AGENT)
    assert is_missing_ee(missing.value)
    assert run_agent_prompt_optimiser("synthetic-run") is None

    error = missing_prompt_opt_error("optuna")
    broken = types.ModuleType(AGENT)
    broken.__getattr__ = Mock(side_effect=error)
    monkeypatch.setitem(sys.modules, AGENT, broken)
    with pytest.raises(ImportError) as raised:
        run_agent_prompt_optimiser("synthetic-run")
    assert raised.value is error


def test_agent_task_fails_once_and_names_the_package(monkeypatch, stored_run):
    from simulate.tasks import agent_optimiser_tasks as tasks

    monkeypatch.setattr(
        tasks,
        "run_agent_prompt_optimiser",
        Mock(side_effect=missing_prompt_opt_error("gepa")),
    )

    with pytest.raises(ApplicationError) as raised:
        tasks.run_agent_prompt_optimiser_task._original_func("synthetic-run")

    assert raised.value.non_retryable is True
    assert raised.value.type == "FeatureUnavailable"
    assert_names_the_package(raised.value.message, "gepa")
    stored_run.mark_as_failed.assert_called_once_with(
        error_message=raised.value.message
    )
