"""Regression tests for POST /model-hub/test-evaluation/ on self-hosted/OSS setups."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from model_hub.models.custom_models import CustomAIModel

pytestmark = pytest.mark.django_db

TEST_EVAL_URL = "/model-hub/test-evaluation/"
RUNNER = "model_hub.views.separate_evals.run_eval_func"


def test_futureagi_unsupported_judge_model_returns_400_naming_model(auth_client):
    payload = {
        "name": "unsupported-futureagi-judge",
        "template_type": "Futureagi",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "criteria": "Grade {{input}}",
        "model": "gpt-4o-mini",
        "config": {"mapping": {"input": "Synthetic content"}},
    }
    response = auth_client.post(TEST_EVAL_URL, payload, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert "gpt-4o-mini" in str(response.data)


def test_llm_missing_provider_key_returns_400_naming_provider(auth_client):
    payload = {
        "name": "missing-key-judge",
        "template_type": "Llm",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "criteria": "Grade {{input}}",
        "model": "gpt-4o-mini",
        "config": {"mapping": {"input": "Synthetic content"}},
    }
    response = auth_client.post(TEST_EVAL_URL, payload, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert "openai" in str(response.data).lower()


def test_llm_custom_model_saved_in_org_resolves_and_succeeds(
    auth_client, organization, workspace, user
):
    CustomAIModel.objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        user_model_id="selfhost-custom-judge",
        provider="openai",
        key_config={"api_key": "sk-test-custom-judge"},
        input_token_cost=0.0,
        output_token_cost=0.0,
    )
    payload = {
        "name": "custom-judge-fixture",
        "template_type": "Llm",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "criteria": "Grade {{input}}",
        "model": "selfhost-custom-judge",
        "config": {"mapping": {"input": "Synthetic content"}},
    }
    expected = {
        "output": "Passed",
        "reason": "ok",
        "metadata": {},
        "log_id": uuid.uuid4(),
    }
    with patch(RUNNER, return_value=expected) as run_mock:
        response = auth_client.post(TEST_EVAL_URL, payload, format="json")

    assert response.status_code == status.HTTP_200_OK, response.data
    run_mock.assert_called_once()
    assert run_mock.call_args.args[0]["config"]["model"] == "selfhost-custom-judge"
    assert run_mock.call_args.args[0]["config"]["provider"] == "openai"


def test_function_eval_with_default_model_skips_turing_oss_gate(auth_client):
    payload = {
        "name": "function-no-eval-type",
        "template_type": "Function",
        "eval_type_id": "contains",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "config": {
            "mapping": {"input": "hello world"},
            "config": {"keywords": ["hello"]},
        },
    }
    expected = {
        "output": "Passed",
        "reason": "contains keyword",
        "metadata": {},
        "log_id": uuid.uuid4(),
    }
    with (
        patch("tfc.ee_gates._turing_denied_off_cloud", return_value=True),
        patch(RUNNER, return_value=expected) as run_mock,
    ):
        response = auth_client.post(TEST_EVAL_URL, payload, format="json")

    assert response.status_code == status.HTTP_200_OK, response.data
    run_mock.assert_called_once()


def test_non_object_config_returns_clean_400(auth_client):
    payload = {
        "name": "bad-config-type",
        "template_type": "Llm",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "criteria": "Grade {{input}}",
        "model": "gpt-4o-mini",
        "config": [],
    }
    response = auth_client.post(TEST_EVAL_URL, payload, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert "config must be a JSON object" in str(response.data)
