"""Fix-your-agent builds an eval class straight from the template and binding
configuration on two paths. A user, organization or workspace id stored in
either never reaches the evaluator: an agent evaluator's tools would otherwise
act as that member, in that organization and workspace.
"""

from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.requires_ee]

STORED_IDENTITY = {
    "user_id": "stored-user",
    "organization_id": "stored-organization",
    "workspace_id": "stored-workspace",
}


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
