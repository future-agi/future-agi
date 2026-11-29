from decimal import Decimal

import pytest

from simulate.services.agent_fix_model_budget import ModelBudgetError, plan


def test_quote_includes_text_bytes_framing_and_markup():
    request = {
        "model": "engine",
        "messages": [{"role": "user", "content": "é"}],
        "max_completion_tokens": 2,
        "max_tokens": 8,
        "temperature": 0.5,
    }
    bounded, hold = plan(request, Decimal("1"), Decimal("1.25"))
    assert hold == Decimal("0.0030")  # (70 input * $30 + 2 output * $150) / 1M * 1.25
    assert bounded == {
        "model": "engine",
        "messages": request["messages"],
        "max_tokens": 2,
        "temperature": 0.5,
    }
    assert request["max_tokens"] == 8


def test_local_function_schemas_and_structured_replies_remain_part_of_the_quote():
    request = {
        "model": "engine",
        "messages": [
            {
                "role": "assistant",
                "content": None,
                "reasoning_content": "Checking.",
                "thinking_blocks": [{"type": "thinking", "thinking": "Checking."}],
                "tool_calls": [
                    {
                        "id": "sample",
                        "type": "function",
                        "function": {"name": "sample", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "sample", "content": "done"},
        ],
        "tools": [{"type": "function", "function": {"name": "sample"}}],
        "response_format": {"type": "json_object"},
        "max_tokens": 16,
    }
    bounded, hold = plan(request, Decimal("1"), Decimal(1))
    assert bounded == request
    _, smaller_hold = plan({**request, "tools": []}, Decimal("1"), Decimal(1))
    assert hold > smaller_hold


def test_fractional_room_rounds_down_and_hold_rounds_up():
    request = {"model": "engine", "messages": []}
    # One output token costs .00111 including framing; two would cost .00126.
    bounded, hold = plan(request, Decimal("0.001299"), Decimal(1))
    assert bounded["max_tokens"] == 1
    assert hold == Decimal("0.0012")
    with pytest.raises(ModelBudgetError) as error:
        plan(request, Decimal("0.001199"), Decimal(1))
    assert error.value.status_code == 402


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_invalid_output_limit_is_not_forwarded(limit):
    with pytest.raises(ModelBudgetError) as error:
        plan(
            {"model": "engine", "messages": [], "max_tokens": limit},
            Decimal(1),
            Decimal(1),
        )
    assert error.value.status_code == 400


@pytest.mark.parametrize(
    "available, markup", [("NaN", "1"), ("1", "Infinity"), ("1", "0")]
)
def test_unusable_pricing_is_not_quoted(available, markup):
    with pytest.raises(ModelBudgetError) as error:
        plan({"model": "engine", "messages": []}, Decimal(available), Decimal(markup))
    assert error.value.status_code == 503
