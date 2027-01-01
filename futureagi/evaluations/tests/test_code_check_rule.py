"""Every place that bills an evaluation calls the same templates a code check."""

from types import SimpleNamespace

import pytest

from evaluations.engine.billing import is_code_check
from sdk.utils.helpers import _get_billing_event_type
from tracer.utils.eval import _tracer_eval_api_call_type
from tracer.utils.external_eval import _is_code_check

JUDGE = "turing_large_evaluator"
CHECK = "code_evaluator"


@pytest.mark.parametrize(
    ("eval_type", "config", "billed_as"),
    [
        ("code", {}, CHECK),
        ("llm", {"eval_type_id": "CustomCodeEval"}, CHECK),
        # A copy of a system function keeps the type that a template has by default.
        ("llm", {"eval_type_id": "ToolCallLoopRepetition"}, CHECK),
        (
            "llm",
            {"eval_type_id": "ToolCallLoopRepetition", "function_eval": True},
            CHECK,
        ),
        ("llm", {"eval_type_id": "AnswerSimilarity"}, CHECK),
        ("llm", {"function_eval": True}, CHECK),
        # So does a copy of a judge, and that one asks a model.
        ("llm", {"eval_type_id": "AgentEvaluator", "function_eval": True}, JUDGE),
        (
            "llm",
            {"eval_type_id": "CustomPromptEvaluator", "function_eval": True},
            JUDGE,
        ),
        ("llm", {"eval_type_id": "DeterministicEvaluator"}, JUDGE),
        # The type is left from a version of the template that was code.
        ("code", {"eval_type_id": "DeterministicEvaluator"}, JUDGE),
        ("llm", {}, JUDGE),
        ("llm", None, JUDGE),
    ],
)
def test_the_places_agree(eval_type, config, billed_as):
    template = SimpleNamespace(
        name="contains",
        eval_type=eval_type,
        config=config,
        template_type="single",
        model="turing_large",
    )
    is_check = billed_as == CHECK

    assert is_code_check(template, evaluator=None) is is_check
    assert _is_code_check(template) is is_check
    assert _get_billing_event_type(JUDGE, eval_template=template) == billed_as
    assert _tracer_eval_api_call_type("turing_large", template=template) == billed_as
