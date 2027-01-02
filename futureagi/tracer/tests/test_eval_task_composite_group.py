"""Composites of an eval task: one kind of grading for all children, or no score.

A child that fails is left out of the score of its composite, and the row keeps the
score of the others. That is no answer to a group that could not be read: such a row
ends with an error before a child is asked, and can be run again.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from model_hub.models.agent_engine import AgentEngineGroup
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from model_hub.services import agent_engine_groups
from model_hub.views.utils import evals
from tracer.models.observation_span import EvalEntryStatus
from tracer.services.eval_tasks.recalculate import (
    abandon_recalculation,
    begin_recalculation,
)
from tracer.tests.test_eval_engine_record import (  # noqa: F401 -- fixtures
    LEVELS,
    agent_template,
    entry_of,
    model,
    run,
    worlds,
)
from tracer.tests.test_eval_task_spend_limit import (  # noqa: F401 -- fixtures
    allow_usage,
    cost_log,
    fee,
)

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.integration,
    pytest.mark.usefixtures("fee", "allow_usage", "cost_log"),
]


@pytest.fixture
def composite(monkeypatch, worlds):  # noqa: F811
    """A composite of an agent judge and an LLM judge, and who of them was asked.
    ``agent_fails`` makes the agent's own run fail, as a provider would."""
    asked = []
    state = Mock(asked=asked, agent_fails=False)
    world = worlds["ours"]

    def judged(config, mapping, template, org, **_kwargs):
        kind = template.config["eval_type_id"]
        asked.append(kind)
        if kind == "AgentEvaluator":
            agent_engine_groups.engine_for_eval(org.id)
            if state.agent_fails:
                raise RuntimeError("the provider is down")
        return {"output": 1.0 if kind == "AgentEvaluator" else 0.5, "reason": "r"}

    monkeypatch.setattr(evals, "run_eval_func", judged)

    def entry(level, kinds=("AgentEvaluator", "CustomPromptEvaluator"), jury=False):
        parent = agent_template(
            world, LEVELS[level], template_type="composite", aggregation_enabled=True
        )
        seats = []
        for order, kind in enumerate(kinds):
            child = agent_template(world, LEVELS[level])
            child.config = {**child.config, "eval_type_id": kind}
            child.save()
            CompositeEvalChild.objects.create(
                parent=parent, child=child, order=order, weight=1
            )
            seats.append(
                {
                    "id": f"seat{order}",
                    "kind": "eval",
                    "child_id": str(child.id),
                    "weight": 1,
                }
            )
        if jury:
            parent.config = {**parent.config, "jury": {"seats": seats}}
            parent.save()
            # Only a composite of one's own can be a jury.
            EvalTemplate.objects.filter(id=parent.id).update(owner="user")
            EvalTemplate.objects.filter(composite_parents__parent=parent).update(
                owner="user"
            )
        return entry_of(world, level, parent)

    state.entry = entry
    return state


@pytest.mark.parametrize("level", list(LEVELS))
def test_a_composite_whose_group_cannot_be_read_asks_no_child_and_has_no_score(
    settings, monkeypatch, composite, level
):
    settings.AGENT_ENGINE_EVAL = "python_v2"
    entry = composite.entry(level)
    with monkeypatch.context() as broken:
        broken.setattr(
            agent_engine_groups,
            "_has_verdicts",
            Mock(side_effect=OperationalError("timeout")),
        )
        assert run(entry) == EvalEntryStatus.ERRORED

    assert composite.asked == []
    assert entry.output_float is None and "Please retry" in entry.error_message
    assert not AgentEngineGroup.objects.exists()

    # "Recalculate" on the failed result.
    entry = begin_recalculation(entry)
    assert run(entry) == EvalEntryStatus.COMPLETED
    assert composite.asked == ["AgentEvaluator", "CustomPromptEvaluator"]
    assert (entry.output_float, entry.error) == (0.75, False)
    assert AgentEngineGroup.objects.get().profile == "v2"


@pytest.fixture
def one_question(settings, monkeypatch):
    """On v2, and the database fails from the second question of a run on."""
    settings.AGENT_ENGINE_EVAL = "python_v2"
    real, asked = agent_engine_groups.stored_group, []

    def fails_later(*args):
        asked.append(args)
        if len(asked) > 1:
            raise OperationalError("canceling statement due to statement timeout")
        return real(*args)

    monkeypatch.setattr(agent_engine_groups, "stored_group", fails_later)
    return asked


@pytest.mark.parametrize("jury", [False, True], ids=["composite", "jury"])
@pytest.mark.parametrize("level", list(LEVELS))
def test_a_database_that_fails_later_takes_no_child_out(
    one_question, composite, level, jury
):
    kinds = ["AgentEvaluator", "AgentEvaluator", "CustomPromptEvaluator"]
    entry = composite.entry(level, kinds, jury)

    assert run(entry) == EvalEntryStatus.COMPLETED
    assert (len(one_question), composite.asked) == (1, kinds)
    assert entry.output_float == pytest.approx(2.5 / 3)
    assert entry.output_metadata["agent_metadata"] == {"profile": "v2"}


@pytest.mark.parametrize("level", list(LEVELS))
def test_a_composite_without_an_agent_does_not_fail_for_a_group(
    settings, monkeypatch, composite, level
):
    settings.AGENT_ENGINE_EVAL = "python_v2"
    group = Mock(side_effect=OperationalError("timeout"))
    monkeypatch.setattr(agent_engine_groups, "stored_group", group)
    entry = composite.entry(level, ["CustomPromptEvaluator"] * 2)

    assert run(entry) == EvalEntryStatus.COMPLETED
    assert entry.output_float == 0.5 and not group.called
    assert "agent_metadata" not in entry.output_metadata


def test_a_failed_recalculation_of_the_only_old_result_changes_nothing(
    settings,
    model,  # noqa: F811
    worlds,  # noqa: F811
):
    """The old result is away while the new run asks for the group, and comes back."""
    world, level = worlds["ours"], next(iter(LEVELS))
    old = entry_of(world, level)
    assert run(old) == EvalEntryStatus.COMPLETED

    settings.AGENT_ENGINE_EVAL = "python_v2"
    answer, model.reply = model.reply, lambda _: RuntimeError("the provider is down")
    again = begin_recalculation(old)
    outcome = abandon_recalculation(again, old, left_as=run(again))
    old.refresh_from_db()
    assert (outcome, old.deleted) == ("restored", False)
    assert AgentEngineGroup.objects.get().profile == "legacy"

    model.reply = answer
    new = entry_of(world, level)
    assert run(new) == EvalEntryStatus.COMPLETED
    assert "profile" not in new.output_metadata["agent_metadata"]


@pytest.mark.parametrize("name", ["python", "python_v2"])
@pytest.mark.parametrize("level", list(LEVELS))
def test_a_child_that_fails_makes_the_result_an_error(settings, composite, level, name):
    settings.AGENT_ENGINE_EVAL = name
    composite.agent_fails = True
    entry = composite.entry(level)

    with CaptureQueriesContext(connection) as queries:
        assert run(entry) == EvalEntryStatus.ERRORED

    assert composite.asked == ["AgentEvaluator", "CustomPromptEvaluator"]
    assert entry.error and "1 of 2 child evaluations failed" in entry.error_message
    children = entry.output_metadata["children"]
    assert [child["status"] for child in children] == ["failed", "completed"]
    # With the switch off nothing asks about groups.
    asked = [query for query in queries if "agentenginegroup" in query["sql"]]
    assert bool(asked) is (name != "python")
