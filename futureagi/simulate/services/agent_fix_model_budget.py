"""Admission pricing for the fix engine's single, text-only chat completion."""

import json
from decimal import Decimal
from fractions import Fraction
from math import ceil

# Flat customer quote before markup, in USD per million tokens. These exceed
# the engine catalog's standard text rates, but are NOT a provider price
# guarantee: settlement must cap the customer's charge at the returned hold.
_INPUT_RATE = 30
_OUTPUT_RATE = 150
_MAX_OUTPUT = 16384


class ModelBudgetError(ValueError):
    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _invalid(message: str) -> ModelBudgetError:
    return ModelBudgetError("fix_model_request_invalid", message, 400)


def _money(value: Decimal) -> Fraction:
    # Ledger amounts and markup are short fixed-point decimals. Bound the
    # representation before conversion to avoid expanding arbitrary exponents.
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ModelBudgetError("fix_model_pricing_invalid", "invalid pricing", 503)
    parts = value.as_tuple()
    if len(parts.digits) > 38 or abs(int(parts.exponent)) > 38:
        raise ModelBudgetError("fix_model_pricing_invalid", "invalid pricing", 503)
    return Fraction(value)


def _text_bytes(text: str) -> int:
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise _invalid("invalid message text") from exc


def plan(request: dict, available: Decimal, markup: Decimal) -> tuple[dict, Decimal]:
    """Quote a bounded request without changing it. The caller authorizes model IDs."""
    if not isinstance(request, dict) or not isinstance(request.get("model"), str):
        raise _invalid("a model is required")
    # The coding engine can return structured JSON and call its own local functions.
    # Their schemas and transcripts are text input; gateway-hosted tools and image,
    # audio or document inputs do not have a byte-to-text-token bound.
    allowed = {
        "model",
        "messages",
        "n",
        "stream",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "response_format",
        "seed",
        "stop",
        "frequency_penalty",
        "presence_penalty",
        "reasoning_effort",
    }
    if request.keys() - allowed:
        raise _invalid("unsupported engine request option")
    n = request.get("n", 1)
    if type(n) is not int or n != 1 or request.get("stream", False) is not False:
        raise _invalid("the engine supports one non-streamed completion")
    tools = request.get("tools", [])
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools
    ):
        raise _invalid("only engine-local function tools are priced")
    messages = request.get("messages")
    if not isinstance(messages, list):
        raise _invalid("messages must be a list")
    input_tokens = 32
    for msg in messages:
        if not isinstance(msg, dict) or msg.keys() - {
            "role",
            "content",
            "name",
            "tool_calls",
            "tool_call_id",
            "function_call",
            "reasoning_content",
            "thinking_blocks",
        }:
            raise _invalid("only text messages are priced")
        if msg.get("role") not in (
            "system",
            "developer",
            "user",
            "assistant",
            "tool",
            "function",
        ):
            raise _invalid("unknown message role")
        content = msg.get("content")
        if isinstance(content, list):
            if any(
                not isinstance(part, dict)
                or part.get("type") != "text"
                or not isinstance(part.get("text"), str)
                for part in content
            ):
                raise _invalid("only text messages are priced")
        elif content is not None and not isinstance(content, str):
            raise _invalid("only text messages are priced")
        if isinstance(content, str) and msg.keys() == {"role", "content"}:
            input_tokens += 32 + len(msg["role"]) + _text_bytes(content)
        else:
            input_tokens += 32 + len(json.dumps(msg).encode())
    bounded = dict(request)
    for key in ("tools", "tool_choice", "response_format", "stop"):
        if key in request:
            input_tokens += len(json.dumps(request[key]).encode())
    for key, upper in (("temperature", 2), ("top_p", 1)):
        if key in request:
            value = request[key]
            if type(value) not in (int, float) or not 0 <= value <= upper:
                raise _invalid(f"invalid {key}")
            bounded[key] = value

    limit = _MAX_OUTPUT
    for key in ("max_tokens", "max_completion_tokens"):
        if key in request:
            value = request[key]
            if type(value) is not int or value <= 0:
                raise _invalid(f"{key} must be a positive integer")
            limit = min(value, limit)

    # Work in exact fractions of a ledger tick ($0.0001). Round spendable
    # room down *before* deriving the output limit, and the final hold up.
    room = _money(available) * 10000 // 1
    factor = _money(markup) / 100  # per-million USD -> ledger ticks
    if factor <= 0:
        raise ModelBudgetError("fix_model_pricing_invalid", "invalid markup", 503)
    prompt = input_tokens * _INPUT_RATE * factor
    per_token = _OUTPUT_RATE * factor
    output = min(limit, (room - prompt) // per_token)
    if output < 1:
        raise ModelBudgetError(
            "fix_budget_exhausted", "insufficient budget for a completion", 402
        )
    bounded.pop("max_completion_tokens", None)
    bounded["max_tokens"] = output
    ticks = ceil(prompt + output * per_token)
    return bounded, Decimal(f"{ticks}e-4")
