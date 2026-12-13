"""
OTEL GenAI adapter — handles spans using standard OpenTelemetry GenAI semantic
conventions (gen_ai.* namespace) WITHOUT traceloop.* markers.

This covers the traceai SDK and any other SDK emitting plain OTEL GenAI attributes.

Unlike the OpenLLMetry adapter, this adapter preserves the gen_ai.* keys as-is
(they are already the standard convention) and only adds the legacy llm.* aliases
that downstream code expects.

Detection: any gen_ai.* attribute present AND no traceloop.* attribute.
(Spans with traceloop.* go through the OpenLLMetry adapter instead.)
"""

import json
import math
import re
from typing import Any

from tracer.utils.adapters.base import (
    BaseTraceAdapter,
    extract_query,
    first_finite_not_none,
    first_not_none,
    flatten_input_messages,
    flatten_output_messages,
    parse_json_attr,
    register_adapter,
    set_io_value,
)
from tracer.utils.adapters.skill_reads import otel_genai_skill_read
from tracer.utils.attribute_text import text_attribute
from tracer.utils.content_attributes import has_io_alias
from tracer.utils.nonfinite_floats import (
    DROPPED_TOKEN_COUNT_KEY,
    sanitize_nonfinite_floats,
)
from tracer.utils.normalization import uses_content_presence
from tracer.utils.otel import SpanAttributes, _as_count
from tracer.utils.semantic_conventions import AttributeRegistry

# gen_ai.operation.name → span kind
_OPERATION_KIND_MAP = {
    "chat": "LLM",
    "completion": "LLM",
    "embedding": "EMBEDDING",
    "embeddings": "EMBEDDING",
    "rerank": "RERANKER",
    "execute_tool": "TOOL",
    "invoke_agent": "AGENT",
}

# gen_ai.system values → normalized provider name
_SYSTEM_PROVIDER_MAP = {
    "openai": "openai",
    "anthropic": "anthropic",
    "cohere": "cohere",
    "mistralai": "mistralai",
    "google": "google",
    "ollama": "ollama",
    "groq": "groq",
    "deepseek": "deepseek",
    "meta": "meta",
    "bedrock": "aws_bedrock",
    "azure": "azure_openai",
}

# Regex for indexed prompt/completion attributes
_PROMPT_RE = re.compile(r"^gen_ai\.prompt\.(\d+)\.(.+)$")
_COMPLETION_RE = re.compile(r"^gen_ai\.completion\.(\d+)\.(.+)$")

# Tool span input/output sources, first present key first
_TOOL_INPUT_KEYS = ("gen_ai.tool.call.arguments",)
_TOOL_OUTPUT_KEYS = ("gen_ai.tool.call.result", "anthropic.tool_result.content")


def _extract_indexed_messages(
    attributes: dict[Any, Any], prefix_re: re.Pattern
) -> list[dict[str, Any]]:
    """Extract indexed message attributes into a list of message dicts."""
    messages: dict[int, dict[str, Any]] = {}
    for key, val in attributes.items():
        if not isinstance(key, str):
            continue
        m = prefix_re.match(key)
        if not m:
            continue
        idx = int(m.group(1))
        field = m.group(2)
        if idx not in messages:
            messages[idx] = {}
        if field == "content" and isinstance(val, str):
            parsed = parse_json_attr(val, allow_nonfinite=False)
            messages[idx][field] = parsed
        else:
            messages[idx][field] = val

    if not messages:
        return []

    result = []
    for idx in sorted(messages.keys()):
        msg = messages[idx]
        result.append(
            {
                "role": msg.get("role", "user"),
                "content": msg.get("content", ""),
                **{k: v for k, v in msg.items() if k not in ("role", "content")},
            }
        )
    return result


def _content_part(part: Any) -> Any:
    """A text part's ``content`` is also given as ``text``; other parts are kept."""
    if (
        isinstance(part, dict)
        and part.get("type") == "text"
        and "content" in part
        and "text" not in part
    ):
        return {**part, "text": part["content"]}
    return part


def _native_messages(value: Any) -> list[Any] | None:
    """Modern ``gen_ai.*.messages`` as adapter messages, or None if not a list.

    Each message's ``parts`` become its ``content``; non-text parts are kept as
    sent.
    """
    parsed = parse_json_attr(value)
    if not isinstance(parsed, list):
        return None
    messages = []
    for message in parsed:
        if isinstance(message, dict) and "parts" in message:
            message = dict(message)
            parts = message.pop("parts")
            if isinstance(parts, list):
                parts = [_content_part(part) for part in parts]
            message["content"] = parts
        messages.append(message)
    return messages


def _system_message(value: Any) -> dict[str, Any] | None:
    """``gen_ai.system_instructions`` (a part list) as a system message."""
    parsed = parse_json_attr(value)
    if not isinstance(parsed, list) or not parsed:
        return None
    return {"role": "system", "content": [_content_part(part) for part in parsed]}


def _set_tool_io(attributes: dict[str, Any], key: str, value: Any) -> None:
    """Tool arguments or result as ``{key}.value``. Non-strings, such as
    ``false`` or ``0``, are JSON-encoded so they decode to the same value. A
    float that is not finite inside a structure is encoded as null
    (``sanitize_nonfinite_floats``), as the bare ``NaN``/``Infinity`` token
    ``json.dumps`` writes is not JSON. A whole non-finite float is kept as a
    float so every write path stores JSON null rather than SQL NULL."""
    if value is None:
        return
    if isinstance(value, float) and not math.isfinite(value):
        attributes[f"{key}.value"] = value
        attributes[f"{key}.mime_type"] = "text/plain"
        return
    text = (
        value
        if isinstance(value, str)
        else json.dumps(sanitize_nonfinite_floats(value), default=str)
    )
    is_json = isinstance(parse_json_attr(text), dict | list)
    attributes[f"{key}.value"] = text
    attributes[f"{key}.mime_type"] = "application/json" if is_json else "text/plain"


def _native_content(
    attributes: dict[str, Any],
    span_kind: str,
    input_messages: list[dict[str, Any]],
    output_messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Input and output messages from modern ``gen_ai.*.messages``, system
    instructions and tool IO, for a span that uses content presence.

    An explicit input/output alias wins, even when empty, so no indexed or
    modern messages are applied to that side. A present modern message value
    replaces indexed messages; when it is redacted or broken that side stays
    empty and nothing falls back to other content.
    """
    has_input = has_io_alias(attributes, "input")
    has_output = has_io_alias(attributes, "output")
    if has_input:
        input_messages = []
    if has_output:
        output_messages = []
    native_input = "gen_ai.input.messages" in attributes
    native_output = "gen_ai.output.messages" in attributes
    add_system = not has_input and not input_messages
    if native_input:
        native = (
            None if has_input else _native_messages(attributes["gen_ai.input.messages"])
        )
        input_messages = native or []
        add_system = native is not None
    if native_output:
        native = (
            None
            if has_output
            else _native_messages(attributes["gen_ai.output.messages"])
        )
        output_messages = native or []
    system_message = _system_message(attributes.get("gen_ai.system_instructions"))
    if span_kind == "LLM" and add_system and system_message:
        input_messages = [system_message, *input_messages]

    if span_kind == "TOOL" and not has_input and not native_input:
        for key in _TOOL_INPUT_KEYS:
            if key in attributes:
                _set_tool_io(attributes, "input", attributes[key])
                break
    if span_kind == "TOOL" and not has_output and not native_output:
        # The first present key wins: an explicit null result is not replaced
        # by the vendor key.
        for key in _TOOL_OUTPUT_KEYS:
            if key in attributes:
                _set_tool_io(attributes, "output", attributes[key])
                break
    return input_messages, output_messages


class OtelGenAIAdapter(BaseTraceAdapter):
    @property
    def source_name(self) -> str:
        return "traceai"

    def detect(self, attributes: dict[str, Any]) -> bool:
        # Match standard OTEL GenAI spans (gen_ai.*) that are NOT OpenLLMetry
        for key in attributes:
            if isinstance(key, str) and key.startswith("gen_ai."):
                return True
        return False

    def normalize_span_data(self, span_data: dict[str, Any]) -> dict[str, Any]:
        """normalize(), plus the unverified skill-read marker for a tool read.

        The marker needs the resolved span kind, so it is computed after
        normalize(). A marker the span arrived with is dropped: only the adapter
        sets one.
        """
        attributes = self.normalize(span_data["attributes"])
        read = otel_genai_skill_read(
            attributes, span_name=span_data.get("name"), status=span_data.get("status")
        )
        attributes.update(read)
        return attributes

    def normalize(self, attributes: dict[str, Any]) -> dict[str, Any]:
        # --- Extract values (gen_ai.* keys are PRESERVED, not stripped) ---

        operation_name = text_attribute(attributes.get("gen_ai.operation.name")).lower()

        # Model (response model takes priority)
        model = first_not_none(
            attributes.get("gen_ai.response.model"),
            attributes.get("gen_ai.request.model"),
        )

        # Provider
        system = text_attribute(
            first_not_none(
                attributes.get("gen_ai.system"),
                attributes.get("gen_ai.provider.name"),
            )
        )
        if system:
            system = system.lower()

        # Token counts: capture raw aliases before clearing non-finite doubles
        # on preserved gen_ai.usage.* keys so dropped counts stay visible to
        # pricing and valid fallback aliases still win.
        prompt_candidates = (
            attributes.get("gen_ai.usage.input_tokens"),
            attributes.get("gen_ai.usage.prompt_tokens"),
        )
        comp_candidates = (
            attributes.get("gen_ai.usage.output_tokens"),
            attributes.get("gen_ai.usage.completion_tokens"),
        )
        total_raw = attributes.get("gen_ai.usage.total_tokens")
        for usage_key in (
            "gen_ai.usage.input_tokens",
            "gen_ai.usage.prompt_tokens",
            "gen_ai.usage.output_tokens",
            "gen_ai.usage.completion_tokens",
            "gen_ai.usage.total_tokens",
        ):
            raw_count = attributes.get(usage_key)
            if isinstance(raw_count, float) and not math.isfinite(raw_count):
                attributes[usage_key] = None

        prompt_tokens = first_finite_not_none(*prompt_candidates)
        completion_tokens = first_finite_not_none(*comp_candidates)
        total_tokens = first_finite_not_none(total_raw)
        saw_prompt = any(v is not None for v in prompt_candidates)
        saw_comp = any(v is not None for v in comp_candidates)

        # Extract indexed messages (if present)
        input_messages = _extract_indexed_messages(attributes, _PROMPT_RE)
        output_messages = _extract_indexed_messages(attributes, _COMPLETION_RE)

        # --- Determine span kind ---
        span_kind = next(
            (
                value
                for k in (
                    "fi.span.kind",
                    "gen_ai.span.kind",
                    "llm.request.type",
                    "openinference.span.kind",
                )
                if (value := text_attribute(attributes.get(k)))
            ),
            "",
        )
        if not span_kind and operation_name in _OPERATION_KIND_MAP:
            span_kind = _OPERATION_KIND_MAP[operation_name]
        elif not span_kind and model:
            span_kind = "LLM"

        # Use the same alias/case rules as downstream observation conversion.
        # An explicit non-LLM (including an unknown kind) still beats the model.
        normalized_kind = AttributeRegistry.normalize_span_kind(span_kind)
        if normalized_kind != "unknown":
            span_kind = normalized_kind.upper()
        else:
            span_kind = _OPERATION_KIND_MAP.get(span_kind.lower().strip(), span_kind)
        if span_kind:
            attributes[SpanAttributes.SPAN_KIND] = span_kind
        is_llm = span_kind == "LLM"

        # --- Native content, for profiles that opt in to content presence ---
        if uses_content_presence(attributes):
            input_messages, output_messages = _native_content(
                attributes, span_kind, input_messages, output_messages
            )

        # --- input.value / output.value ---
        if is_llm and input_messages:
            set_io_value(attributes, "input", input_messages)
        if is_llm and output_messages:
            obs_output = (
                output_messages[0] if len(output_messages) == 1 else output_messages
            )
            set_io_value(attributes, "output", obs_output)

        # --- Add legacy llm.* aliases for downstream compat ---
        if is_llm:
            if model:
                attributes[SpanAttributes.LLM_MODEL_NAME] = model
            provider = _SYSTEM_PROVIDER_MAP.get(system, system or "")
            if provider:
                attributes[SpanAttributes.LLM_PROVIDER] = provider
                attributes[SpanAttributes.LLM_SYSTEM] = provider

            prompt = _as_count("prompt_tokens", prompt_tokens)
            if prompt is not None:
                attributes[SpanAttributes.LLM_TOKEN_COUNT_PROMPT] = prompt
            comp = _as_count("completion_tokens", completion_tokens)
            if comp is not None:
                attributes[SpanAttributes.LLM_TOKEN_COUNT_COMPLETION] = comp
            total = _as_count("total_tokens", total_tokens)
            if total is not None:
                attributes[SpanAttributes.LLM_TOKEN_COUNT_TOTAL] = total
            elif prompt is not None and comp is not None:
                computed_total = _as_count("total_tokens", prompt + comp)
                if computed_total is not None:
                    attributes[SpanAttributes.LLM_TOKEN_COUNT_TOTAL] = computed_total
            if (saw_prompt and prompt is None) or (saw_comp and comp is None):
                attributes[DROPPED_TOKEN_COUNT_KEY] = True

            # Flatten messages for downstream
            if input_messages:
                flatten_input_messages(input_messages, attributes)
                extract_query(input_messages, attributes)
                attributes[SpanAttributes.RAW_INPUT] = input_messages

            if output_messages:
                flatten_output_messages(output_messages, attributes)
                raw = (
                    output_messages[0] if len(output_messages) == 1 else output_messages
                )
                attributes[SpanAttributes.RAW_OUTPUT] = raw
        elif (saw_prompt and prompt_tokens is None) or (
            saw_comp and completion_tokens is None
        ):
            attributes[DROPPED_TOKEN_COUNT_KEY] = True

        attributes["gen_ai.trace.source"] = self.source_name
        return attributes


# Priority 9: after OpenLLMetry (8) so traceloop.* spans go to OpenLLMetry first,
# but OpenLLMetry now only matches traceloop.*, so this catches remaining gen_ai.* spans.
register_adapter("otel_genai", OtelGenAIAdapter(), priority=9)
