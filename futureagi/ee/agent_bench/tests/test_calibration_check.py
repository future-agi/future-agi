"""Frozen corrections against the live search, on real rows and real vectors."""

import json
import math
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from agentic_eval.core.embeddings import embedding_manager
from ee.agent_bench.calibration_check import (
    MIN_CORRECTIONS,
    add_up,
    check_template,
    model_judge,
    questions,
    split_by_time,
)
from ee.agent_bench.recorder import Recorder
from ee.agent_bench.scripted import Reply, ScriptedModel, text_of
from model_hub.models.agent_engine import EvalCalibrationSet
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, Feedback
from model_hub.tests.test_feedback_vector_lifecycle import (  # noqa: F401 -- fixture
    vector_manager,
)


def at_angle(text):
    """'12 degrees' is 12 degrees away from '0 degrees'."""
    angle = math.radians(float(str(text).split()[0]))
    return [math.cos(angle), math.sin(angle)]


@pytest.fixture
def corrected(organization, workspace, user, vector_manager, monkeypatch):  # noqa: F811
    monkeypatch.setattr(embedding_manager.model_manager, "text_model", at_angle)
    template = EvalTemplate.objects.create(
        name="polite",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "rule_prompt": "Is this polite? {{prompt}}",
            "required_keys": ["prompt"],
        },
    )
    started = timezone.now() - timedelta(days=100)

    def add(degrees, value="Failed"):
        """One correction a day, in the order of the calls."""
        feedback = Feedback.objects.create(
            source="eval_playground",
            source_id=str(uuid.uuid4()),
            eval_template=template,
            organization=organization,
            workspace=workspace,
            user=user,
            value=value,
            explanation=f"note {degrees}",
        )
        day = Feedback.no_workspace_objects.filter(eval_template=template).count()
        Feedback.no_workspace_objects.filter(id=feedback.id).update(
            created_at=started + timedelta(days=day)
        )
        vectors, _ = vector_manager.data_formatter(
            row_dict={
                "feedback_id": str(feedback.id),
                "feedback_comment": feedback.explanation,
                "feedback_value": value,
                "prompt": f"{degrees} degrees",
            },
            inputs_formater=["prompt"],
            insert=True,
            eval_id=str(template.id),
            organization_id=str(organization.id),
            workspace_id=str(workspace.id),
        )
        assert vectors
        return str(feedback.id)

    return template, str(organization.id), add


pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def test_too_few_corrections_are_not_measured(corrected):
    template, organization_id, add = corrected
    for degrees in range(MIN_CORRECTIONS - 1):
        add(degrees)
    assert check_template(template, organization_id) is None


def test_a_question_sees_only_what_was_there_before_it(corrected):
    template, organization_id, add = corrected
    ids = [add(degrees) for degrees in range(12)]
    frozen, asked = questions(template, organization_id)
    assert frozen == ids[:6] == ids[: split_by_time(ids)]
    assert [one.feedback_id for one in asked] == ids[6:]
    for position, one in enumerate(asked, start=6):
        assert one.before == ids[:position]
        assert one.inputs == {"prompt": f"{position} degrees"}


def test_the_same_corrections_are_chosen_when_nothing_newer_is_near(corrected):
    template, organization_id, add = corrected
    # Five near ones first; what came later is far away from every question.
    for degrees in (0, 1, 2, 3, 4):
        add(degrees)
    for degrees in (20, 30, 40, 50, 60):
        add(degrees)
    # The last question is close to the old ones again.
    add(2)
    found = check_template(template, organization_id)
    assert (found["set_size"], found["questions"]) == (5, 6)
    # 20: only old ones exist. 2: the old ones are nearer. In between, new ones win.
    assert 2 <= found["same_choice"] < 6
    assert 0 < found["shared_examples"] < 1
    assert EvalCalibrationSet.objects.count() == 0
    assert "note" not in json.dumps(found)


def test_what_freezing_costs_is_measured_with_the_judge(corrected):
    """People changed their mind on day 8: before it they failed such texts, since then
    they pass them. The set was frozen before that. A judge that passes a text as soon
    as it is shown a passed one is right only with the live search, and there from the
    second question on: before the first nobody had passed anything."""
    template, organization_id, add = corrected
    for degrees in range(7):
        add(degrees * 0.1, "Failed")
    for degrees in range(7):
        add(10 + degrees * 0.1, "Passed")

    def follow_the_examples(run_id, request):
        shown = "\n".join(text_of(message) for message in request["messages"])
        verdict = "Pass" if "Passed" in shown else "Fail"
        return Reply(json.dumps({"explanation": "As shown.", "result": verdict}))

    with (
        ScriptedModel(follow_the_examples) as model,
        Recorder(upstream=model.address, per_minute=10_000, name_runs=True) as relay,
    ):
        judge = model_judge(relay, organization_id)
        found = check_template(template, organization_id, judge)
    verdicts = found["verdicts"]
    assert verdicts["judged"] == found["questions"] == 7
    assert verdicts["without_verdict"] == 0
    assert verdicts["right"] == {"live": 6, "frozen": 0}
    assert verdicts["only_right_in"] == {"live": 6, "frozen": 0}
    total = add_up([found, found])
    assert total["verdicts"]["loss_by_freezing"] == pytest.approx(12 / 14)
    assert total["verdicts"]["p"] == pytest.approx(2 / 2**12)
    # Two questions to the model for each correction, and no more.
    assert len(model.requests) == 14
