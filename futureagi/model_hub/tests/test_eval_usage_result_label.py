"""The Usage table names the choice a judge picked, for every stored shape."""

import uuid
from types import SimpleNamespace

import pytest

from ee.usage.models.usage import APICallLog, APICallStatusChoices
from evaluations.engine.formatting import format_eval_value
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate


def _graded(data, *, scores=None, multi_choice=False):
    """What a run stores for this answer: the value every writer formats."""
    return format_eval_value(
        {"output": "choices", "data": data},
        SimpleNamespace(
            config={}, choice_scores=scores, multi_choice=multi_choice, choices=None
        ),
    )


@pytest.mark.django_db
def test_every_stored_answer_names_its_result(auth_client, organization, workspace):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"usage-result-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "choices", "eval_type_id": "CustomPromptEvaluator"},
        criteria="Rate {{response}}",
        visible_ui=True,
    )
    scores = {"Good": 1.0, "Polite": 0.5, "Bad": 0.0}
    stored = [
        (_graded({"result": "Good"}, scores=scores), "Good", 1.0),
        (_graded({"result": "Bad"}, scores=scores), "Bad", 0.0),
        (
            _graded(["Good", "Polite"], scores=scores, multi_choice=True),
            "Good, Polite",
            0.75,
        ),
        # Several choices without scores, as the built-in Tone stores them.
        (_graded(["joy", "love"], multi_choice=True), "joy, love", None),
        (_graded([], multi_choice=True), "", None),
        ("neutral", "neutral", None),
        # The older shape, and the ones without a choice.
        ({"label": "Passed", "score": 1.0}, "Passed", 1.0),
        ({"score": 0.4}, "", 0.4),
        ("Failed", "Failed", 0.0),
        (0.25, "", 0.25),
        (None, "", None),
    ]
    assert stored[0][0] == {"score": 1.0, "choice": "Good"}
    assert stored[2][0] == {"score": 0.75, "choices": ["Good", "Polite"]}
    assert stored[3][0] == ["joy", "love"]
    expected = {}
    for output, label, score in stored:
        row = APICallLog.objects.create(
            organization=organization,
            workspace=workspace,
            status=APICallStatusChoices.SUCCESS.value,
            cost=0.01,
            deducted_cost=0,
            source="dataset_evaluation",
            source_id=str(template.id),
            config={"output": {"output": output, "reason": "because"}},
        )
        expected[str(row.log_id)] = (label, score)

    response = auth_client.get(
        f"/model-hub/eval-templates/{template.id}/usage/",
        {"page": 0, "page_size": 25, "period": "30d"},
    )

    assert response.status_code == 200, response.content
    assert {
        row["row_id"]: (row["result"]["cell_value"], row["score"]["cell_value"])
        for row in response.json()["result"]["table"]
    } == expected
