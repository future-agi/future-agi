"""Regression tests for bounded per-row and total timeouts in prompt preview."""

from unittest.mock import MagicMock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.llm_handler import (
    LLMHandler,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.views import run_prompt as run_prompt_views

pytestmark = pytest.mark.django_db

URL = "/model-hub/develops/preview_run_prompt_column/"
MODEL = "gpt-4o-mini"


def _completion(text="Preview ok"):
    return litellm.ModelResponse(
        id="preview-timeout-completion",
        model=MODEL,
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }
        ],
        usage={"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    )


def _seed_dataset_and_key(organization, workspace, row_count=3):
    dataset = Dataset.objects.create(
        name="Preview timeout fixture",
        organization=organization,
        workspace=workspace,
    )
    Row.objects.bulk_create([Row(dataset=dataset, order=i) for i in range(row_count)])
    ApiKey.objects.create(
        organization=organization,
        workspace=workspace,
        provider="openai",
        key="synthetic-preview-timeout-key",
    )
    return dataset


def _payload(dataset, rows=3):
    return {
        "dataset_id": str(dataset.id),
        "name": "Preview timeout test",
        "first_n_rows": rows,
        "config": {
            "model": MODEL,
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "output_format": "string",
        },
    }


def test_preview_passes_bounded_timeout_to_litellm_completion(
    auth_client, organization, workspace, monkeypatch
):
    dataset = _seed_dataset_and_key(organization, workspace, row_count=2)
    mock_completion = MagicMock(return_value=_completion())
    monkeypatch.setattr(litellm, "completion", mock_completion)

    response = auth_client.post(URL, _payload(dataset, rows=2), format="json")

    assert response.status_code == 200, response.json()
    assert mock_completion.call_count == 2
    for call in mock_completion.call_args_list:
        timeout = call.kwargs.get("timeout")
        assert timeout is not None
        assert 0 < timeout <= run_prompt_views.PREVIEW_RUN_PROMPT_ROW_TIMEOUT_SECONDS


def test_preview_stops_early_when_total_timeout_budget_exhausted(
    auth_client, organization, workspace, monkeypatch
):
    dataset = _seed_dataset_and_key(organization, workspace, row_count=3)
    clock_values = iter([100.0, 105.0, 160.0])
    monkeypatch.setattr(
        run_prompt_views, "_preview_monotonic", lambda: next(clock_values)
    )
    mock_completion = MagicMock(return_value=_completion("Row 1 output"))
    monkeypatch.setattr(litellm, "completion", mock_completion)

    response = auth_client.post(URL, _payload(dataset, rows=3), format="json")

    assert response.status_code == 200, response.json()
    assert mock_completion.call_count == 1
    result = response.json()["result"]
    assert result["responses"] == [
        "Row 1 output",
        run_prompt_views.PREVIEW_RUN_PROMPT_TIMEOUT_MESSAGE,
        run_prompt_views.PREVIEW_RUN_PROMPT_TIMEOUT_MESSAGE,
    ]
    assert result["token_usage"]["total_tokens"] == 7


def test_gateway_kwargs_forwards_timeout_only_when_present():
    ctx = ModelHandlerContext(
        model=MODEL,
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="org-1",
    )
    handler = LLMHandler(ctx)

    with_timeout = handler._build_gateway_kwargs(
        {"model": MODEL, "messages": ctx.messages, "timeout": 15.0}
    )
    without_timeout = handler._build_gateway_kwargs(
        {"model": MODEL, "messages": ctx.messages}
    )

    assert with_timeout["timeout"] == 15.0
    assert "timeout" not in without_timeout
