"""The agent optimisers run only templates the run's organization may use.

Optimisation rebuilds each template from exported execution data. The rebuilt
template keeps the saved row's organization, so the engine checks it as it
checks the saved one. Neither optimiser's direct fallback runs a template the
engine refused, or one that belongs to another organization when the engine
failed for another reason, including after the eval config has been
serialized for a Temporal evaluation activity. The fallback takes the
organization and workspace it runs in from the run, never from a stored config.
"""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import Organization
from evaluations.engine.instance import ForeignTemplateRefused, refuse_foreign_template
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = [pytest.mark.requires_ee, pytest.mark.django_db]

REFUSAL = "not available to this organization"


@pytest.fixture
def other_organization():
    return Organization.objects.create(name="Other Organization")


def _saved_template(organization, eval_type="LlmEvaluator"):
    return EvalTemplate.no_workspace_objects.create(
        name=f"optimiser-scope-{uuid.uuid4().hex[:8]}",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": eval_type,
            "output": "score",
            "required_keys": ["input"],
        },
    )


def _execution_data(template, mapping, stored_config=None):
    return {
        "agent_definition_prompt": {"description": "hello", "inbound": True},
        "call_executions": [
            {
                "call_execution_id": str(uuid.uuid4()),
                "input": {},
                "transcripts": [],
                "scenario_data": {"row_data": {}},
                "evaluations": [
                    {
                        "eval_template_id": str(template.id),
                        "eval_template_name": template.name,
                        "description": "",
                        "criteria": "",
                        "template_config": dict(template.config),
                        "config": {"config": stored_config or {}},
                        "mapping": mapping,
                        "model": "gpt-4o",
                        "eval_config_id": str(uuid.uuid4()),
                        "eval_name": template.name,
                    }
                ],
            }
        ],
    }


def _rebuilt_eval_configs(template, mapping, stored_config=None):
    """The eval configs optimize_from_execution hands to the optimiser."""
    pytest.importorskip("optuna")  # optional agent-optimizer extra
    from ee.agenthub.fix_your_agent.fix_your_agent import FixYourAgent

    captured = {}

    def capture(**kwargs):
        captured["eval_configs"] = kwargs["eval_configs"]
        return SimpleNamespace(best_prompt="", iterations=[])

    agent = FixYourAgent()
    with patch.object(agent, "optimize", side_effect=capture):
        agent.optimize_from_execution(
            execution_data=_execution_data(template, mapping, stored_config)
        )
    return captured["eval_configs"]


def _rebuilt_eval_config(template, mapping, stored_config=None):
    """The one eval config optimize_from_execution hands to the optimiser."""
    (eval_config,) = _rebuilt_eval_configs(template, mapping, stored_config)
    return eval_config


def _engine_checks_the_owner(**kwargs):
    """Stands in for run_eval_func: the engine's owner check, then a result."""
    refuse_foreign_template(kwargs["template"], kwargs["org"].id)
    return {"output": 1.0, "reason": "ran"}


def _simulation_evaluator(organization, workspace=None):
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    evaluator = SimulationEvaluator.__new__(SimulationEvaluator)
    evaluator.organization = organization
    evaluator.workspace = workspace
    evaluator.eval_source = "test"
    evaluator.eval_lookup = {}
    evaluator._eval_template_cache = {}
    return evaluator


def _direct_evaluator(organization, workspace=None):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    evaluator = DirectEvaluator.__new__(DirectEvaluator)
    evaluator.organization = organization
    evaluator.workspace = workspace
    evaluator.eval_source = "test"
    evaluator.execution_model = "gpt-4o"
    return evaluator


# --- the rebuilt template ------------------------------------------------------


def test_the_rebuilt_template_keeps_the_saved_templates_owner(
    organization, workspace, other_organization
):
    foreign = _saved_template(other_organization)

    eval_config = _rebuilt_eval_config(foreign, {"input": "transcript"})

    assert eval_config.eval_template.organization_id == other_organization.id
    assert eval_config.eval_template.workspace_id == foreign.workspace_id


def test_an_eval_config_whose_template_has_no_saved_row_is_left_out(
    organization, workspace
):
    unsaved = EvalTemplate(
        id=uuid.uuid4(),
        name="never-saved",
        config={
            "eval_type_id": "LlmEvaluator",
            "output": "score",
            "required_keys": ["input"],
        },
    )

    assert _rebuilt_eval_configs(unsaved, {"input": "transcript"}) == []


# --- simulation optimiser --------------------------------------------------------


def test_simulation_optimiser_does_not_run_a_template_the_engine_refused(
    organization, workspace, other_organization
):
    foreign = _saved_template(other_organization)
    eval_config = _rebuilt_eval_config(foreign, {"input": "transcript"})
    evaluator = _simulation_evaluator(organization)

    with (
        patch("django.db.close_old_connections"),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=_engine_checks_the_owner,
        ) as engine,
        patch("agentic_eval.core_evals.fi_evals.LlmEvaluator") as fallback,
    ):
        fallback.__name__ = "LlmEvaluator"
        score, reason = evaluator._run_eval_with_config(
            eval_config, "hello", "prompt", {}
        )

    engine.assert_called_once()
    fallback.assert_not_called()
    assert score == 0.0
    assert REFUSAL in reason


def test_simulation_optimiser_fallback_refuses_another_organizations_template(
    organization, workspace, other_organization
):
    foreign = _saved_template(other_organization)
    eval_config = _rebuilt_eval_config(foreign, {"input": "transcript"})
    evaluator = _simulation_evaluator(organization)

    with (
        patch("django.db.close_old_connections"),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch("agentic_eval.core_evals.fi_evals.LlmEvaluator") as fallback,
    ):
        fallback.__name__ = "LlmEvaluator"
        score, reason = evaluator._run_eval_with_config(
            eval_config, "hello", "prompt", {}
        )

    fallback.assert_not_called()
    assert score == 0.0
    assert REFUSAL in reason


def test_simulation_optimiser_fallback_runs_in_the_runs_scope_not_the_stored_one(
    organization, workspace, other_organization
):
    own = _saved_template(organization, eval_type="AgentEvaluator")
    eval_config = _rebuilt_eval_config(
        own,
        {"input": "transcript"},
        stored_config={
            "organization_id": str(other_organization.id),
            "workspace_id": str(uuid.uuid4()),
            "user_id": str(uuid.uuid4()),
        },
    )
    evaluator = _simulation_evaluator(organization, workspace)

    with (
        patch("django.db.close_old_connections"),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch(
            "agentic_eval.core_evals.fi_evals.AgentEvaluator", create=True
        ) as fallback,
    ):
        fallback.__name__ = "AgentEvaluator"
        evaluator._run_eval_with_config(eval_config, "hello", "prompt", {})

    fallback.assert_called_once()
    built_with = fallback.call_args.kwargs
    assert built_with["organization_id"] == str(organization.id)
    assert built_with["workspace_id"] == str(workspace.id)
    assert "user_id" not in built_with


def _own_template_naming_another_scope(organization, other_organization):
    """An own-organization agent template whose stored config names another
    organization's ids and a user."""
    own = _saved_template(organization, eval_type="AgentEvaluator")
    own.config = {
        **own.config,
        "rule_prompt": "Judge {{input}}",
        "organization_id": str(other_organization.id),
        "workspace_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
    }
    own.save(update_fields=["config"])
    return own


def test_simulation_optimiser_fallback_ignores_the_scope_a_template_config_names(
    organization, workspace, other_organization
):
    own = _own_template_naming_another_scope(organization, other_organization)
    eval_config = _rebuilt_eval_config(own, {"input": "transcript"})
    evaluator = _simulation_evaluator(organization, workspace)

    with (
        patch("django.db.close_old_connections"),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch(
            "agentic_eval.core_evals.fi_evals.AgentEvaluator", create=True
        ) as fallback,
    ):
        fallback.__name__ = "AgentEvaluator"
        evaluator._run_eval_with_config(eval_config, "hello", "prompt", {})

    fallback.assert_called_once()
    built_with = fallback.call_args.kwargs
    assert built_with["organization_id"] == str(organization.id)
    assert built_with["workspace_id"] == str(workspace.id)
    assert "user_id" not in built_with


# --- simulation optimiser on the Temporal evaluation path -------------------------
#
# Agent prompt optimisation evaluates scenarios in Temporal activities by
# default. The eval config is serialized there and rebuilt as proxies; the
# fallback checks the owner the proxy carries, or reads it from the saved row.


def _soft_delete(template):
    EvalTemplate._base_manager.filter(pk=template.pk).update(deleted=True)


def _serialized(eval_config, keep_owner=True):
    """The eval config as an evaluation activity rebuilds it."""
    from tfc.temporal.agent_prompt_optimiser.eval_activities import (
        EvalConfigProxy,
        serialize_eval_config,
    )

    serialized = json.loads(json.dumps(serialize_eval_config(eval_config)))
    if not keep_owner:
        # Data serialized before the owner was carried.
        del serialized["eval_template"]["organization_id"]
        del serialized["eval_template"]["workspace_id"]
    return EvalConfigProxy(serialized)


def _run_fallback(evaluator, eval_config):
    with (
        patch("django.db.close_old_connections"),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch("agentic_eval.core_evals.fi_evals.LlmEvaluator") as fallback,
    ):
        fallback.__name__ = "LlmEvaluator"
        score, reason = evaluator._run_eval_with_config(
            eval_config, "hello", "prompt", {}
        )
    return fallback, score, reason


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "soft-deleted"])
@pytest.mark.parametrize("keep_owner", [True, False], ids=["owner", "no-owner"])
def test_simulation_optimiser_fallback_refuses_a_serialized_foreign_template(
    organization, workspace, other_organization, deleted, keep_owner
):
    foreign = _saved_template(other_organization)
    if deleted:
        _soft_delete(foreign)
    proxy_config = _serialized(
        _rebuilt_eval_config(foreign, {"input": "transcript"}),
        keep_owner=keep_owner,
    )
    if keep_owner:
        owner = proxy_config.eval_template.organization_id
        assert owner == str(other_organization.id)
    else:
        assert proxy_config.eval_template.organization_id is None
    evaluator = _simulation_evaluator(organization)

    fallback, score, reason = _run_fallback(evaluator, proxy_config)

    fallback.assert_not_called()
    assert score == 0.0
    assert REFUSAL in reason


def test_simulation_optimiser_fallback_refuses_when_the_owner_cannot_be_read(
    organization, workspace
):
    own = _saved_template(organization)
    _soft_delete(own)
    proxy_config = _serialized(
        _rebuilt_eval_config(own, {"input": "transcript"}), keep_owner=False
    )
    evaluator = _simulation_evaluator(organization)

    with patch(
        "ee.agenthub.fix_your_agent.fix_your_agent._saved_template_scope",
        side_effect=RuntimeError("the database is unavailable"),
    ):
        fallback, score, reason = _run_fallback(evaluator, proxy_config)

    fallback.assert_not_called()
    assert score == 0.0
    assert REFUSAL in reason


def test_simulation_optimiser_fallback_still_runs_a_serialized_own_template(
    organization, workspace
):
    own = _saved_template(organization)
    proxy_config = _serialized(_rebuilt_eval_config(own, {"input": "transcript"}))
    assert proxy_config.eval_template.organization_id == str(organization.id)
    evaluator = _simulation_evaluator(organization)

    fallback, _, _ = _run_fallback(evaluator, proxy_config)

    fallback.assert_called_once()


# --- simulation optimiser: owner unknown or no organization -----------------------
#
# The fallback runs a template only when its owner is the run's organization
# or it is positively a built-in: a saved row with no organization. A run
# with no organization (none given, or its lookup failed when the activity
# rebuilt the evaluator) runs built-in templates only.


def _built_in_template():
    template = EvalTemplate.no_workspace_objects.create(
        name=f"optimiser-built-in-{uuid.uuid4().hex[:8]}",
        owner=OwnerChoices.SYSTEM.value,
        config={
            "eval_type_id": "LlmEvaluator",
            "output": "score",
            "required_keys": ["input"],
        },
    )
    # Saving under the fixtures' context may fill in an organization or
    # workspace; a built-in template has neither.
    EvalTemplate._base_manager.filter(pk=template.pk).update(
        organization=None, workspace=None
    )
    template.refresh_from_db()
    assert template.organization_id is None
    return template


def _unsaved_template_config():
    """A serialized eval config whose template id has no saved row."""
    from tfc.temporal.agent_prompt_optimiser.eval_activities import EvalConfigProxy

    return EvalConfigProxy(
        {
            "id": str(uuid.uuid4()),
            "name": "never-saved",
            "config": {},
            "mapping": {"input": "transcript"},
            "model": "gpt-4o",
            "error_localizer": False,
            "kb_id": None,
            "eval_template": {
                "id": str(uuid.uuid4()),
                "name": "never-saved",
                "type_id": "never-saved",
                "config": {
                    "eval_type_id": "LlmEvaluator",
                    "output": "score",
                    "required_keys": ["input"],
                },
                "model": "gpt-4o",
            },
        }
    )


@pytest.mark.parametrize("shape", ["rebuilt", "serialized", "serialized-no-owner"])
def test_simulation_optimiser_without_an_organization_refuses_an_owned_template(
    organization, workspace, shape
):
    own = _saved_template(organization)
    eval_config = _rebuilt_eval_config(own, {"input": "transcript"})
    if shape != "rebuilt":
        eval_config = _serialized(eval_config, keep_owner=shape == "serialized")
    evaluator = _simulation_evaluator(None)

    fallback, score, reason = _run_fallback(evaluator, eval_config)

    fallback.assert_not_called()
    assert score == 0.0
    assert REFUSAL in reason


def test_simulation_optimiser_without_an_organization_runs_a_built_in_template(
    organization, workspace
):
    eval_config = _serialized(
        _rebuilt_eval_config(_built_in_template(), {"input": "transcript"})
    )
    assert eval_config.eval_template.organization_id is None
    evaluator = _simulation_evaluator(None)

    fallback, _, _ = _run_fallback(evaluator, eval_config)

    fallback.assert_called_once()


@pytest.mark.parametrize("with_organization", [True, False], ids=["org", "no-org"])
def test_simulation_optimiser_fallback_refuses_a_template_with_no_saved_row(
    organization, workspace, with_organization
):
    evaluator = _simulation_evaluator(organization if with_organization else None)

    fallback, score, reason = _run_fallback(evaluator, _unsaved_template_config())

    fallback.assert_not_called()
    assert score == 0.0
    assert REFUSAL in reason


# --- direct (dataset) optimiser --------------------------------------------------


def test_direct_optimiser_does_not_run_a_template_the_engine_refused(
    organization, workspace, other_organization
):
    foreign = _saved_template(other_organization)
    eval_config = _rebuilt_eval_config(foreign, {"input": "input"})
    evaluator = _direct_evaluator(organization)

    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=_engine_checks_the_owner,
        ) as engine,
        patch.object(
            evaluator,
            "_run_eval_direct",
            side_effect=AssertionError("the direct path ran"),
        ) as direct,
        pytest.raises(ForeignTemplateRefused, match=REFUSAL),
    ):
        evaluator._run_eval_with_config(
            eval_config, {"input": "hello"}, "output", "prompt"
        )

    engine.assert_called_once()
    direct.assert_not_called()


def test_direct_optimiser_fallback_refuses_another_organizations_template(
    organization, workspace, other_organization
):
    foreign = _saved_template(other_organization)
    eval_config = _rebuilt_eval_config(foreign, {"input": "input"})
    evaluator = _direct_evaluator(organization)

    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch.object(
            evaluator,
            "_run_eval_direct",
            side_effect=AssertionError("the direct path ran"),
        ) as direct,
        pytest.raises(ForeignTemplateRefused, match=REFUSAL),
    ):
        evaluator._run_eval_with_config(
            eval_config, {"input": "hello"}, "output", "prompt"
        )

    direct.assert_not_called()


def test_direct_optimiser_fallback_still_runs_the_organizations_own_template(
    organization, workspace
):
    own = _saved_template(organization)
    eval_config = _rebuilt_eval_config(own, {"input": "input"})
    evaluator = _direct_evaluator(organization)

    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch.object(
            evaluator, "_run_eval_direct", return_value=(0.5, "direct")
        ) as direct,
    ):
        result = evaluator._run_eval_with_config(
            eval_config, {"input": "hello"}, "output", "prompt"
        )

    direct.assert_called_once()
    assert result == (0.5, "direct")


def test_direct_optimiser_fallback_runs_in_the_runs_scope_not_the_stored_one(
    organization, workspace, other_organization
):
    own = _own_template_naming_another_scope(organization, other_organization)
    eval_config = _rebuilt_eval_config(own, {"input": "input"})
    stored = eval_config.eval_template.config
    assert stored["organization_id"] == str(other_organization.id)
    evaluator = _direct_evaluator(organization, workspace)

    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch(
            "agentic_eval.core_evals.fi_evals.AgentEvaluator", create=True
        ) as fallback,
    ):
        evaluator._run_eval_with_config(
            eval_config, {"input": "hello"}, "output", "prompt"
        )

    fallback.assert_called_once()
    built_with = fallback.call_args.kwargs
    assert built_with["organization_id"] == str(organization.id)
    assert built_with["workspace_id"] == str(workspace.id)
    assert "user_id" not in built_with
    assert built_with["rule_prompt"] == "Judge {{input}}"


def test_direct_optimiser_without_an_organization_refuses_an_owned_template(
    organization, workspace
):
    own = _saved_template(organization)
    eval_config = _rebuilt_eval_config(own, {"input": "input"})
    evaluator = _direct_evaluator(None)

    with (
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=RuntimeError("the runner failed"),
        ),
        patch.object(
            evaluator,
            "_run_eval_direct",
            side_effect=AssertionError("the direct path ran"),
        ) as direct,
        pytest.raises(ForeignTemplateRefused, match=REFUSAL),
    ):
        evaluator._run_eval_with_config(
            eval_config, {"input": "hello"}, "output", "prompt"
        )

    direct.assert_not_called()
