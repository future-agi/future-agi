"""Fix-your-agent builds an eval class straight from the template and binding
configuration on two paths. A user, organization or workspace id stored in
either never reaches the evaluator. An agent evaluator's tools act as the run's
own member, in the run's organization and workspace, and as no one when that
member is not an active user and an active member of the organization.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

STORED_IDENTITY = {
    "user_id": "stored-user",
    "organization_id": "stored-organization",
    "workspace_id": "stored-workspace",
}
RUN_ORGANIZATION = SimpleNamespace(id="run-organization")
RUN_WORKSPACE = SimpleNamespace(id="run-workspace")


class _Member:
    """Stands in for the user recorded on the run."""

    def __init__(self, is_active=True, organization_ids=("run-organization",)):
        self.id = "run-member"
        self.is_active = is_active
        self.organization_ids = set(organization_ids)

    def get_membership_level(self, organization):
        return 1 if organization.id in self.organization_ids else None


WITHOUT_AN_ACTIVE_MEMBER = [
    pytest.param(_Member(is_active=False), id="inactive-user"),
    pytest.param(_Member(organization_ids=()), id="removed-member"),
    pytest.param(None, id="no-member-recorded"),
]


class _RecordingEval:
    """Stands in for the eval class and records the configuration it is built
    with."""

    configs = []

    def __init__(self, **config):
        type(self).configs.append(config)

    def run(self, **mapping):
        return SimpleNamespace(
            eval_results=[{"reason": "good", "metrics": [{"value": 1.0}]}]
        )


@pytest.fixture(autouse=True)
def recording_eval(monkeypatch):
    import agentic_eval.core_evals.fi_evals as fi_evals

    _RecordingEval.configs = []
    monkeypatch.setattr(
        fi_evals, "RecordingIdentityEval", _RecordingEval, raising=False
    )
    return _RecordingEval


@pytest.fixture
def agent_eval(monkeypatch, recording_eval):
    import agentic_eval.core_evals.fi_evals as fi_evals

    monkeypatch.setattr(fi_evals, "AgentEvaluator", recording_eval)
    return recording_eval


def _template(**config):
    return SimpleNamespace(
        id="tpl-identity",
        name="identity_eval",
        model=None,
        config={
            "output": "score",
            "eval_type_id": "RecordingIdentityEval",
            "required_keys": [],
            "rule_prompt": "Check the answer",
            **config,
        },
        choice_scores=None,
        choices=[],
        multi_choice=False,
        output_type_normalized="percentage",
    )


def test_direct_eval_is_built_without_a_stored_identity(recording_eval):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    evaluator = DirectEvaluator.__new__(DirectEvaluator)

    evaluator._run_eval_direct(
        _template(**STORED_IDENTITY), {"output": "the transcript"}
    )

    [config] = recording_eval.configs
    assert config["rule_prompt"] == "Check the answer"
    assert not set(STORED_IDENTITY) & set(config)


def test_simulation_eval_is_built_without_a_stored_identity(recording_eval):
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    eval_config = SimpleNamespace(
        id="cfg-identity",
        name="identity_eval",
        eval_template=_template(**STORED_IDENTITY),
        mapping={"output": "transcript"},
        # The binding's own configuration is merged over the template's.
        config={"user_id": "binding-user", "workspace_id": "binding-workspace"},
        model=None,
    )
    evaluator = SimulationEvaluator(
        user_eval_configs=[eval_config],
        use_synthetic=False,
        initial_agent_prompt="the prompt",
        organization=None,
        max_parallel_evals=1,
    )

    evaluator._run_eval_with_config(
        eval_config=eval_config,
        transcript="the transcript",
        agent_prompt="the prompt",
        scenario={},
    )

    [config] = recording_eval.configs
    assert config["rule_prompt"] == "Check the answer"
    assert not set(STORED_IDENTITY) & set(config)


def _agent_template():
    return _template(**STORED_IDENTITY, eval_type_id="AgentEvaluator")


def _direct_evaluator(member):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator

    return DirectEvaluator(
        user_eval_configs=[],
        organization=RUN_ORGANIZATION,
        workspace=RUN_WORKSPACE,
        member=member,
    )


def _simulation_evaluator(member):
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    return SimulationEvaluator(
        user_eval_configs=[],
        use_synthetic=False,
        initial_agent_prompt="the prompt",
        organization=RUN_ORGANIZATION,
        workspace=RUN_WORKSPACE,
        max_parallel_evals=1,
        member=member,
    )


def _run_simulation_eval(evaluator):
    """Runs one agent eval whose runner fails, so the eval class is built
    directly, and returns the users the runner was asked to act as."""
    template = _agent_template()
    eval_config = SimpleNamespace(
        id="cfg-identity",
        name="identity_eval",
        eval_template=template,
        mapping={"output": "transcript"},
        config={
            "user_id": "binding-user",
            "organization_id": "binding-organization",
            "workspace_id": "binding-workspace",
        },
        model=None,
    )
    runner_users = []

    def runner_fails(**kwargs):
        runner_users.append(kwargs.get("user"))
        raise RuntimeError("runner unavailable")

    with (
        patch("django.db.close_old_connections"),
        patch.object(evaluator, "_should_use_eval_runner", return_value=True),
        patch.object(
            evaluator, "_resolve_eval_template_for_runner", return_value=template
        ),
        patch(
            "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func",
            side_effect=runner_fails,
        ),
    ):
        evaluator._run_eval_with_config(
            eval_config=eval_config,
            transcript="the transcript",
            agent_prompt="the prompt",
            scenario={},
        )
    return runner_users


def _run_direct_eval(evaluator):
    """Runs one agent eval on a dataset row whose runner fails, so the eval
    class is built directly, and returns the users the runner was asked to
    act as."""
    eval_config = SimpleNamespace(
        id="cfg-identity",
        name="identity_eval",
        eval_template=_agent_template(),
        mapping={"output": "output"},
        config={
            "user_id": "binding-user",
            "organization_id": "binding-organization",
            "workspace_id": "binding-workspace",
        },
        model=None,
    )
    runner_users = []

    def runner_fails(**kwargs):
        runner_users.append(kwargs.get("user"))
        raise RuntimeError("runner unavailable")

    with (
        patch("model_hub.views.utils.evals.run_eval_func", side_effect=runner_fails),
        patch(
            "model_hub.models.evals_metric.EvalTemplate.objects.get",
            side_effect=Exception("skip DB fetch"),
        ),
    ):
        evaluator._run_eval_with_config(
            eval_config, {"q": "why"}, "the answer", "the prompt"
        )
    return runner_users


def test_direct_agent_eval_acts_as_the_run_member(agent_eval):
    member = _Member()

    runner_users = _run_direct_eval(_direct_evaluator(member))

    assert runner_users == [member]
    [config] = agent_eval.configs
    assert config["user_id"] == "run-member"
    assert config["organization_id"] == "run-organization"
    assert config["workspace_id"] == "run-workspace"


@pytest.mark.parametrize("member", WITHOUT_AN_ACTIVE_MEMBER)
def test_direct_agent_eval_without_an_active_member_acts_as_no_one(agent_eval, member):
    runner_users = _run_direct_eval(_direct_evaluator(member))

    assert runner_users == [None]
    [config] = agent_eval.configs
    assert config["user_id"] is None
    assert config["organization_id"] == "run-organization"
    assert config["workspace_id"] == "run-workspace"


def test_simulation_agent_eval_acts_as_the_run_member(agent_eval):
    member = _Member()

    runner_users = _run_simulation_eval(_simulation_evaluator(member))

    assert runner_users == [member]
    [config] = agent_eval.configs
    assert config["user_id"] == "run-member"
    assert config["organization_id"] == "run-organization"
    assert config["workspace_id"] == "run-workspace"


@pytest.mark.parametrize("member", WITHOUT_AN_ACTIVE_MEMBER)
def test_simulation_agent_eval_without_an_active_member_acts_as_no_one(
    agent_eval, member
):
    runner_users = _run_simulation_eval(_simulation_evaluator(member))

    assert runner_users == [None]
    [config] = agent_eval.configs
    assert config["user_id"] is None
    assert config["organization_id"] == "run-organization"
    assert config["workspace_id"] == "run-workspace"


def test_scenario_tasks_carry_the_run_member():
    from tfc.temporal.agent_prompt_optimiser.eval_activities import (
        serialize_evaluator_config,
    )

    stored = serialize_evaluator_config(
        [],
        [],
        organization=RUN_ORGANIZATION,
        workspace=RUN_WORKSPACE,
        member=_Member(),
    )

    assert stored["member_id"] == "run-member"
    assert stored["organization_id"] == "run-organization"
    assert stored["workspace_id"] == "run-workspace"
