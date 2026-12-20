"""
Tests for Phase 8: Code Evals.
"""

from types import SimpleNamespace
from unittest import mock

import pytest

from agentic_eval.core_evals.fi_evals.function.wrapper import CustomCodeEval
from evaluations.engine.instance import create_eval_instance
from model_hub.models.evals_metric import EvalTemplate

CODE = "def evaluate(**kwargs):\n    return True\n"


def test_code_evaluator_ignores_the_version_model_and_prompts():
    """A version's LLM model and prompts never reach the code-only constructor."""
    template = SimpleNamespace(
        config={"eval_type_id": "CustomCodeEval", "code": CODE},
        organization=None,
        workspace=None,
    )
    version = SimpleNamespace(
        model="gpt-4o",
        prompt_messages=[
            {"role": "system", "content": "You are a judge."},
            {"role": "user", "name": "eval_prompt", "content": "Judge it."},
        ],
    )
    with mock.patch(
        "evaluations.engine.instance.resolve_version", return_value=version
    ):
        instance, _ = create_eval_instance(CustomCodeEval, template, kb_id="kb-1")

    assert isinstance(instance, CustomCodeEval)
    assert instance._function_arguments == {"code": CODE}


@pytest.mark.e2e
@pytest.mark.django_db
class TestCodeEvalCreateAPI:
    url = "/model-hub/eval-templates/create-v2/"

    def test_create_code_eval(self, auth_client):
        response = auth_client.post(
            self.url,
            {
                "name": "my-code-eval",
                "eval_type": "code",
                "code": "def evaluate(output, expected):\n    return output == expected",
                "code_language": "python",
                "output_type": "pass_fail",
            },
            format="json",
        )
        assert response.status_code == 200
        result = response.data["result"]
        assert result["name"] == "my-code-eval"

        template = EvalTemplate.objects.get(id=result["id"])
        assert template.config["eval_type_id"] == "CustomCodeEval"
        assert "code" in template.config
        assert template.config["language"] == "python"

    def test_create_code_eval_without_code_rejected(self, auth_client):
        response = auth_client.post(
            self.url,
            {
                "name": "no-code-eval",
                "eval_type": "code",
                "output_type": "pass_fail",
            },
            format="json",
        )
        assert response.status_code == 400
        assert "code" in str(response.data["result"]).lower()

    def test_create_code_eval_javascript(self, auth_client):
        response = auth_client.post(
            self.url,
            {
                "name": "js-code-eval",
                "eval_type": "code",
                "code": "function evaluate(output, expected) { return output === expected; }",
                "code_language": "javascript",
                "output_type": "pass_fail",
            },
            format="json",
        )
        assert response.status_code == 200
        template = EvalTemplate.objects.get(id=response.data["result"]["id"])
        assert template.config["language"] == "javascript"

    def test_create_llm_eval_without_instructions_rejected(self, auth_client):
        """LLM evals still require instructions."""
        response = auth_client.post(
            self.url,
            {
                "name": "no-instructions",
                "eval_type": "llm",
                "output_type": "pass_fail",
            },
            format="json",
        )
        assert response.status_code == 400
