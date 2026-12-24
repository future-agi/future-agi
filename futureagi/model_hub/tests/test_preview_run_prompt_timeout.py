"""Regression tests for bounded per-row and total timeouts in prompt preview."""

from unittest.mock import MagicMock

import litellm
import pytest

from agentic_eval.core_evals.run_prompt.runprompt_handlers.base_handler import (
    ModelHandlerContext,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.custom_model_handler import (
    CustomModelHandler,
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
    first, last = mock_completion.call_args_list
    total = run_prompt_views.PREVIEW_RUN_PROMPT_TOTAL_TIMEOUT_SECONDS
    assert (
        0
        < first.kwargs["timeout"]
        <= run_prompt_views.PREVIEW_RUN_PROMPT_ROW_TIMEOUT_SECONDS
    )
    # The last row may use what the first one left.
    assert first.kwargs["timeout"] < last.kwargs["timeout"] <= total
    for call in mock_completion.call_args_list:
        assert call.kwargs.get("num_retries") == 0


def test_preview_of_one_row_may_use_the_whole_time(
    auth_client, organization, workspace, monkeypatch
):
    dataset = _seed_dataset_and_key(organization, workspace, row_count=1)
    # Deadline = 100 + 50 = 150; the row starts at once.
    clock_values = iter([100.0, 100.0])
    monkeypatch.setattr(
        run_prompt_views, "_preview_monotonic", lambda: next(clock_values)
    )
    mock_completion = MagicMock(return_value=_completion("slow answer"))
    monkeypatch.setattr(litellm, "completion", mock_completion)

    response = auth_client.post(URL, _payload(dataset, rows=1), format="json")

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["responses"] == ["slow answer"]
    assert mock_completion.call_args.kwargs["timeout"] == 50.0


@pytest.mark.parametrize("failed_at, timed_out", [(150.0, True), (103.0, False)])
def test_preview_names_a_timeout_and_keeps_other_errors(
    auth_client, organization, workspace, monkeypatch, failed_at, timed_out
):
    dataset = _seed_dataset_and_key(organization, workspace, row_count=1)
    clock_values = iter([100.0, 100.0, failed_at])
    monkeypatch.setattr(
        run_prompt_views, "_preview_monotonic", lambda: next(clock_values)
    )
    monkeypatch.setattr(
        litellm, "completion", MagicMock(side_effect=RuntimeError("provider failed"))
    )

    response = auth_client.post(URL, _payload(dataset, rows=1), format="json")

    assert response.status_code == 200, response.json()
    [answer] = response.json()["result"]["responses"]
    assert (
        answer == run_prompt_views.PREVIEW_RUN_PROMPT_TIMEOUT_MESSAGE
    ) is timed_out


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


def test_custom_model_payload_strips_timeout_and_forwards_http_timeout(monkeypatch):
    ctx = ModelHandlerContext(
        model="custom-endpoint-model",
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="org-1",
        timeout=25.0,
        num_retries=0,
    )
    handler = CustomModelHandler.__new__(CustomModelHandler)
    handler.context = ctx
    handler._custom_model_config = {
        "endpoint_url": "https://example.com/v1/chat/completions",
        "headers": {"Authorization": "Bearer test"},
        "input_token_cost": 0.0,
        "output_token_cost": 0.0,
        "provider": "custom",
    }

    body = handler._build_request_payload()
    assert "timeout" not in body
    assert "num_retries" not in body
    assert body["stream"] is False

    captured = {}

    class _FakeResp:
        status_code = 200
        text = "Custom ok"

    def fake_post(*, url, headers, payload, timeout=None):
        captured["payload"] = payload
        captured["timeout"] = timeout
        return _FakeResp()

    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.custom_model_handler.post_custom_endpoint",
        fake_post,
    )
    handler._make_custom_api_request(body, start_time=0.0)
    assert "timeout" not in captured["payload"]
    assert captured["timeout"] == 25.0


def test_preview_caps_second_row_timeout_to_remaining_total_budget(
    auth_client, organization, workspace, monkeypatch
):
    dataset = _seed_dataset_and_key(organization, workspace, row_count=2)
    # Deadline = 100 + 50 = 150. Row 1 sees 45s left -> 25s; Row 2 sees 10s left -> 10s.
    clock_values = iter([100.0, 105.0, 140.0])
    monkeypatch.setattr(
        run_prompt_views, "_preview_monotonic", lambda: next(clock_values)
    )
    mock_completion = MagicMock(return_value=_completion("ok"))
    monkeypatch.setattr(litellm, "completion", mock_completion)

    response = auth_client.post(URL, _payload(dataset, rows=2), format="json")

    assert response.status_code == 200, response.json()
    assert mock_completion.call_count == 2
    assert mock_completion.call_args_list[0].kwargs["timeout"] == 25.0
    assert mock_completion.call_args_list[0].kwargs["num_retries"] == 0
    assert mock_completion.call_args_list[1].kwargs["timeout"] == 10.0
    assert mock_completion.call_args_list[1].kwargs["num_retries"] == 0


def test_gateway_completion_disables_retries_and_does_not_fallback_on_timeout(
    monkeypatch,
):
    ctx = ModelHandlerContext(
        model=MODEL,
        messages=[{"role": "user", "content": "Hello"}],
        organization_id="org-1",
        uses_gateway_provider_key=True,
        timeout=12.0,
        num_retries=0,
    )
    handler = LLMHandler(ctx)

    with_options_calls = []
    inner_client = MagicMock()
    inner_client.chat.completions.create.side_effect = TimeoutError("request timed out")

    outer_client = MagicMock()

    def fake_with_options(**kwargs):
        with_options_calls.append(kwargs)
        return inner_client

    outer_client.with_options.side_effect = fake_with_options

    monkeypatch.setattr(
        "agentcc.services.platform_key.get_org_gateway_client",
        lambda *_a, **_kw: (outer_client, None),
    )
    monkeypatch.setattr(
        "agentcc.services.platform_key.is_gateway_policy_refusal",
        lambda _e: False,
    )
    monkeypatch.setattr(handler, "_gateway_extra_headers", lambda: {})

    with pytest.raises(TimeoutError):
        handler._try_gateway_completion(
            {"model": MODEL, "messages": ctx.messages, "timeout": 12.0}
        )

    assert with_options_calls == [{"max_retries": 0}]
