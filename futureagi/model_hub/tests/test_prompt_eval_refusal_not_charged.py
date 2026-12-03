"""A prompt-template evaluation refused as too large to grade is not charged.

The agent evaluator refuses an input over its first-message cap before any
model call. On the prompt-template path the call's ledger row is opened before
the evaluator runs; this drives the real ``run_evaluation`` and shows the row
ends as an error with the refusal's own reason and no usage event (the only
charge) is emitted. The evaluator instance is replaced; synthetic data only.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.views import prompt_template as prompt_template_module
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.prompt_template import PromptTemplateViewSet
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]


class RefusingEvaluator:
    def __init__(self):
        self.calls = 0

    def run(self, **kwargs):
        from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

        self.calls += 1
        raise InputTooLargeNotSent()


def test_prompt_eval_refused_as_too_large_is_recorded_and_not_charged(
    organization, workspace, prompt_template, prompt_version, monkeypatch
):
    from ee.evals.llm.agent_evaluator.evaluator import InputTooLargeNotSent

    eval_template = EvalTemplate.no_workspace_objects.create(
        name="refusal-fixture",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        config={
            "output": "Pass/Fail",
            "eval_type_id": "DeterministicEvaluator",
            "required_keys": ["input"],
            "custom_eval": False,
        },
        criteria="Grade {{input}}",
        model="turing_large",
    )
    evaluator = RefusingEvaluator()
    monkeypatch.setattr(
        EvaluationRunner, "_create_eval_instance", lambda self, **kw: evaluator
    )
    log = SimpleNamespace(
        status=APICallStatusChoices.PROCESSING.value,
        config="{}",
        deducted_cost=0,
        save=MagicMock(),
    )
    monkeypatch.setattr(
        prompt_template_module,
        "log_and_deduct_cost_for_api_request",
        lambda **kw: log,
    )
    # The binding is not a saved metric here; its dict form is not under test.
    monkeypatch.setattr(prompt_template_module, "model_to_dict", lambda obj: {})
    monkeypatch.setattr(
        "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
        lambda *a, **kw: None,
    )
    emitted = []
    monkeypatch.setattr(
        "ee.usage.services.emitter.emit",
        lambda event, *a, **kw: emitted.append(event),
    )
    evaluation = SimpleNamespace(
        eval_template=eval_template,
        config={},
        mapping={"input": "input_prompt"},
        kb_id=None,
        prompt_template=prompt_template,
    )

    with pytest.raises(InputTooLargeNotSent):
        PromptTemplateViewSet().run_evaluation(
            evaluation,
            "Synthetic response",
            [{"role": "user", "content": "Synthetic question"}],
            {},
            organization.id,
            template=prompt_template,
        )

    assert evaluator.calls == 1
    assert log.status == APICallStatusChoices.ERROR.value
    assert log.deducted_cost == 0
    assert json.loads(log.config)["output"]["reason"] == str(InputTooLargeNotSent())
    assert emitted == []
