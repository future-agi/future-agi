"""Starter-user recording and evaluator forwarding on AgentPromptOptimiserRun."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from simulate.models import (
    AgentOptimiser,
    AgentOptimiserRun,
    AgentPromptOptimiserRun,
    RunTest,
    TestExecution,
)
from simulate.serializers.agent_prompt_optimiser import (
    AgentPromptOptimiserRunCreateSerializer,
)
from simulate.views.agent_prompt_optimiser import AgentPromptOptimiserRunViewSet
from tfc.temporal.agent_prompt_optimiser.eval_activities import (
    _reconstruct_evaluator,
    serialize_evaluator_config,
)


def _seed_optimiser_prereqs(slug: str):
    org = Organization.objects.create(name=f"Starter Org {slug}")
    user = User.objects.create_user(
        email=f"starter-{slug}@example.com",
        password="test-password-123",
        organization=org,
    )
    run_test = RunTest.objects.create(
        name=f"RunTest {slug}",
        organization=org,
    )
    optimiser = AgentOptimiser.objects.create(name=f"Opt {slug}")
    optimiser_run = AgentOptimiserRun.objects.create(
        agent_optimiser=optimiser,
        status=AgentOptimiserRun.OptimiserStatus.COMPLETED,
    )
    test_execution = TestExecution.objects.create(
        run_test=run_test,
        agent_optimiser=optimiser,
    )
    return org, user, optimiser, optimiser_run, test_execution


@pytest.mark.django_db
def test_create_serializer_records_starter_and_clears_on_user_delete():
    org, starter, _opt, _opt_run, test_execution = _seed_optimiser_prereqs("set-null")
    request = SimpleNamespace(user=starter, organization=org, workspace=None)
    serializer = AgentPromptOptimiserRunCreateSerializer(
        data={
            "name": "Optimize prompt",
            "test_execution_id": str(test_execution.id),
            "optimiser_type": AgentPromptOptimiserRun.OptimiserType.RANDOM_SEARCH,
            "model": "gpt-4o",
            "configuration": {"num_variations": 2},
        },
        context={"request": request},
    )
    with patch(
        "simulate.serializers.agent_prompt_optimiser.get_api_key_for_model",
        return_value="synthetic-key",
    ):
        assert serializer.is_valid(), serializer.errors
        view = AgentPromptOptimiserRunViewSet()
        view.request = request
        view.perform_create(serializer)
        run = serializer.instance

    assert run.started_by_id == starter.id

    starter.delete()
    run.refresh_from_db()
    assert run.started_by_id is None


@pytest.mark.django_db
def test_create_serializer_rejects_client_supplied_started_by():
    org, starter, _opt, _opt_run, test_execution = _seed_optimiser_prereqs("reject")
    request = SimpleNamespace(user=starter, organization=org, workspace=None)
    serializer = AgentPromptOptimiserRunCreateSerializer(
        data={
            "name": "Spoofed starter",
            "test_execution_id": str(test_execution.id),
            "optimiser_type": AgentPromptOptimiserRun.OptimiserType.RANDOM_SEARCH,
            "model": "gpt-4o",
            "configuration": {"num_variations": 2},
            "started_by": str(starter.id),
        },
        context={"request": request},
    )
    assert not serializer.is_valid()
    assert "started_by" in serializer.errors


@pytest.mark.unit
@pytest.mark.requires_ee
def test_evaluator_config_roundtrips_actor_user_id():
    payload = serialize_evaluator_config(
        eval_configs=[],
        issues=[],
        use_synthetic=False,
        actor_user_id="starter-user-42",
    )
    assert payload["actor_user_id"] == "starter-user-42"

    reconstructed = _reconstruct_evaluator(payload)
    assert reconstructed is not None
    assert reconstructed.actor_user_id == "starter-user-42"


@pytest.mark.unit
@pytest.mark.requires_ee
def test_simulation_and_direct_evaluators_forward_actor_user_id(monkeypatch):
    from ee.agenthub.fix_your_agent.direct_evaluator import DirectEvaluator
    from ee.agenthub.fix_your_agent.fix_your_agent import SimulationEvaluator

    captured: list[dict] = []

    def _fake_run_eval_func(**kwargs):
        captured.append(kwargs)
        return {"output": 1.0, "reason": "ok"}

    monkeypatch.setattr(
        "ee.agenthub.fix_your_agent.fix_your_agent.run_eval_func", _fake_run_eval_func
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.run_eval_func", _fake_run_eval_func
    )
    monkeypatch.setattr("django.db.close_old_connections", lambda: None)

    org = SimpleNamespace(id="org-1")
    ws = SimpleNamespace(id="ws-1")
    template = SimpleNamespace(
        id="tpl-1",
        name="agent_eval",
        model="gpt-4o",
        organization=org,
        config={
            "output": "score",
            "eval_type_id": "AgentEvaluator",
            "required_keys": [],
            "user_id": "spoofed-stored-user",
        },
        choice_scores=None,
        choices=[],
        multi_choice=False,
        output_type_normalized="percentage",
    )
    eval_config = SimpleNamespace(
        id="cfg-1",
        name="agent_eval",
        eval_template=template,
        mapping={"output": "transcript"},
        config={"user_id": "spoofed-binding-user"},
        model=None,
        kb_id=None,
        error_localizer=False,
    )

    sim_eval = SimulationEvaluator(
        user_eval_configs=[eval_config],
        use_synthetic=False,
        initial_agent_prompt="prompt",
        organization=org,
        workspace=ws,
        max_parallel_evals=1,
        actor_user_id="starter-user-99",
    )
    sim_eval._run_eval_with_config(
        eval_config=eval_config,
        transcript="hello",
        agent_prompt="prompt",
        scenario={},
    )
    assert len(captured) == 1
    assert captured[-1]["actor_user_id"] == "starter-user-99"

    direct_eval = DirectEvaluator(
        user_eval_configs=[eval_config],
        initial_agent_prompt="prompt",
        organization=org,
        workspace=ws,
        actor_user_id="starter-user-99",
    )
    direct_eval._run_eval_with_config(
        eval_config=eval_config,
        input_data={},
        output="hello",
        prompt="prompt",
    )
    assert len(captured) == 2
    assert captured[-1]["actor_user_id"] == "starter-user-99"

    bare_sim = SimulationEvaluator.__new__(SimulationEvaluator)
    bare_direct = DirectEvaluator.__new__(DirectEvaluator)
    assert bare_sim.actor_user_id is None
    assert bare_direct.actor_user_id is None
