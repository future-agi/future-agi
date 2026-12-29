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


def _futureagi_test_payload(model):
    return {
        "name": "futureagi-judge-model-check",
        "template_type": "Futureagi",
        "output_type": "Pass/Fail",
        "required_keys": ["input"],
        "criteria": "Grade {{input}}",
        "model": model,
        "config": {"mapping": {"input": "Synthetic content"}},
    }


@pytest.mark.parametrize(
    "model",
    [
        "turing_large",
        "turing_large_xl",
        "turing_small",
        "turing_flash",
        "protect",
        "protect_flash",
    ],
)
def test_test_evaluation_accepts_every_turing_model(model):
    from model_hub.utils.evals import prepare_user_eval_config

    prepared = prepare_user_eval_config(_futureagi_test_payload(model), True)

    assert prepared["config"]["model_type"] == model


def test_test_evaluation_rejects_non_turing_futureagi_model():
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        UnavailableModelError,
    )
    from model_hub.utils.evals import prepare_user_eval_config

    with pytest.raises(UnavailableModelError):
        prepare_user_eval_config(_futureagi_test_payload("gpt-4o-mini"), True)


def test_saving_futureagi_template_does_not_apply_the_test_only_model_check():
    from model_hub.utils.evals import prepare_user_eval_config

    prepared = prepare_user_eval_config(_futureagi_test_payload("gpt-4o-mini"), False)

    assert prepared["config"]["eval_type_id"] == "DeterministicEvaluator"
