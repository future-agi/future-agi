import time
from collections import defaultdict
from types import SimpleNamespace

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from agentic_eval.core_evals.run_prompt.model_pricing import (
    _has_numeric_pricing,
    get_model_pricing,
)
from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import (
    response_formatter,
)

ResponseFormatter = response_formatter.ResponseFormatter
resolve_pricing_model = response_formatter.resolve_pricing_model


def _fake_llm_response(response_model: str, prompt_tokens: int, completion_tokens: int):
    return SimpleNamespace(
        model=response_model,
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="ok", tool_calls=None),
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def test_resolve_pricing_model_preserves_requested_provider_prefix():
    assert (
        resolve_pricing_model("mistral/mistral-large-latest", "mistral-large-latest")
        == "mistral/mistral-large-latest"
    )
    assert (
        resolve_pricing_model("azure/mistral-large-latest", "mistral-large-latest")
        == "azure/mistral-large-latest"
    )
    assert (
        resolve_pricing_model(
            "mistral/mistral-large-latest", "mistral/mistral-large-latest"
        )
        == "mistral/mistral-large-latest"
    )
    assert resolve_pricing_model("gpt-4o", "gpt-4o-2024-08-06") == "gpt-4o-2024-08-06"
    assert (
        resolve_pricing_model("mistral/mistral-large-latest", "")
        == "mistral/mistral-large-latest"
    )


def test_format_llm_response_and_streaming_use_requested_provider_for_bare_response():
    usage_dict = {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 1_000_000,
        "total_tokens": 2_000_000,
    }
    expected_mistral = calculate_total_cost("mistral/mistral-large-latest", usage_dict)
    expected_azure = calculate_total_cost("azure/mistral-large-latest", usage_dict)
    assert expected_mistral["total_cost"] < expected_azure["total_cost"]

    resp = _fake_llm_response("mistral-large-latest", 1_000_000, 1_000_000)
    _, value_info = ResponseFormatter.format_llm_response(
        response=resp,
        model="mistral/mistral-large-latest",
        start_time=time.time(),
    )
    assert value_info["metadata"]["cost"]["total_cost"] == pytest.approx(
        expected_mistral["total_cost"]
    )

    chunk_usage = dict(usage_dict)
    chunk = SimpleNamespace(
        model="mistral-large-latest",
        usage=type(
            "_Usage",
            (dict,),
            {
                "prompt_tokens": 1_000_000,
                "completion_tokens": 1_000_000,
                "total_tokens": 2_000_000,
            },
        )(chunk_usage),
    )
    stream_meta = ResponseFormatter.build_streaming_metadata(
        chunk,
        time.time(),
        model="mistral/mistral-large-latest",
    )
    assert stream_meta["cost"]["total_cost"] == pytest.approx(
        expected_mistral["total_cost"]
    )


def test_multi_provider_bare_models_price_under_requested_provider():
    """Each bare model listed by multiple providers uses the requested provider."""
    by_bare: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
    for entry in AVAILABLE_MODELS:
        model_id = entry.get("model_name") if isinstance(entry, dict) else None
        if not isinstance(model_id, str) or "/" not in model_id:
            continue
        pricing = get_model_pricing(model_id)
        if not isinstance(pricing, dict) or not _has_numeric_pricing(pricing):
            continue
        in_rate = pricing.get("input_per_1M_tokens")
        out_rate = pricing.get("output_per_1M_tokens")
        if not isinstance(in_rate, (int, float)) or not isinstance(
            out_rate, (int, float)
        ):
            continue
        _, bare = model_id.split("/", 1)
        if "/" in bare:
            continue
        by_bare[bare].append((model_id, float(in_rate), float(out_rate)))

    divergent = [
        (bare, entries)
        for bare, entries in by_bare.items()
        if len({(in_r, out_r) for _, in_r, out_r in entries}) > 1
    ]
    assert divergent, "Expected multi-provider models with divergent pricing"

    for bare, entries in divergent:
        for qualified, _, _ in entries:
            resp = _fake_llm_response(bare, 1_000_000, 1_000_000)
            _, value_info = ResponseFormatter.format_llm_response(
                response=resp,
                model=qualified,
                start_time=time.time(),
            )
            expected = calculate_total_cost(
                qualified,
                {
                    "prompt_tokens": 1_000_000,
                    "completion_tokens": 1_000_000,
                    "total_tokens": 2_000_000,
                },
            )
            assert value_info["metadata"]["cost"]["total_cost"] == pytest.approx(
                expected["total_cost"]
            ), f"{qualified} priced as bare {bare!r}"
