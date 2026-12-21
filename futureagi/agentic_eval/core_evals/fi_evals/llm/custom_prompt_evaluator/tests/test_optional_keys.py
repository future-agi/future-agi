import json
from unittest.mock import patch

import pytest

from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
    CustomPromptEvaluator,
)


def _dummy_response(result="Pass", reason="Grounded"):
    return json.dumps({"result": result, "explanation": reason})


def test_optional_key_omitted_renders_empty_while_missing_required_key_raises():
    evaluator = CustomPromptEvaluator(
        rule_prompt="<output>{{output}}</output><input>{{input}}</input><context>{{context}}</context>",
        output_type="Pass/Fail",
        model="gpt-4o-mini",
        choices=["Passed", "Failed"],
    )

    with patch.object(
        evaluator, "call_llm", return_value=_dummy_response()
    ) as mock_call:
        result = evaluator._evaluate(
            output="Paris is the capital of France.",
            context="France has Paris as its capital.",
            required_keys=["output", "input", "context"],
            optional_keys=["input"],
        )
    assert result["data"]["result"] == "Pass"
    assert mock_call.called

    with pytest.raises(
        ValueError, match=r"Missing required input\(s\) for eval: context\."
    ):
        evaluator._evaluate(
            output="Paris is the capital of France.",
            required_keys=["output", "input", "context"],
            optional_keys=["input"],
        )
