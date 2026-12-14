"""The template Test endpoint takes an LLM judge model from the request."""

import uuid
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.django_db
RUNNER = "model_hub.views.separate_evals.run_eval_func"


def post_llm_test(client, model):
    payload = {
        "name": "llm-config-fixture",
        "template_type": "Llm",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "criteria": "Grade {{input}}",
        "model": model,
        "config": {"mapping": {"input": "Synthetic content"}},
    }
    result = {"output": "Passed", "reason": "", "metadata": {}, "log_id": uuid.uuid4()}
    with patch(RUNNER, return_value=result) as run:
        response = client.post("/model-hub/test-evaluation/", payload, format="json")
    return response, run


def test_llm_template_uses_top_level_model_when_config_has_none(auth_client):
    response, run = post_llm_test(auth_client, "gpt-4o-mini")
    assert response.status_code == 200, response.data
    config = run.call_args.args[0]["config"]
    assert (config["model"], config["provider"]) == ("gpt-4o-mini", "openai")


def test_llm_template_without_any_model_is_a_clear_bad_request(auth_client):
    response, run = post_llm_test(auth_client, "")
    assert response.status_code == 400
    run.assert_not_called()
    assert "judge model is required" in str(response.data)
