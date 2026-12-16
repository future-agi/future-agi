"""
Trace adapter registry, base class, and shared utilities.

Adapters detect foreign OTLP attribute formats (OpenInference, OTel GenAI, etc.)
and normalize them to FutureAGI's fi.* convention before downstream processing.

Follows the same registry pattern as integrations/services/base.py.
"""

import json
import math
from abc import ABC, abstractmethod
from typing import Any

import structlog

from tracer.utils.adapters.langfuse_skills import normalize_langfuse_skills
from tracer.utils.attribute_text import text_attribute
from tracer.utils.nonfinite_floats import (
    DROPPED_TOKEN_COUNT_KEY,
    sanitize_nonfinite_floats,
)
from tracer.utils.normalization import normalize_span
from tracer.utils.skill_attributes import NATIVE_AVAILABILITY, drop_skill_read_markers

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

# Registry: list of (priority, name, adapter) tuples, sorted by priority on insert
_ADAPTER_REGISTRY: list[tuple[int, str, "BaseTraceAdapter"]] = []


def register_adapter(name: str, adapter: "BaseTraceAdapter", priority: int = 50):
    """Register a trace adapter with a given priority (lower = checked first)."""
    _ADAPTER_REGISTRY.append((priority, name, adapter))
    _ADAPTER_REGISTRY.sort(key=lambda x: x[0])


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------


class BaseTraceAdapter(ABC):
    """Base class for trace format adapters."""

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Identifier for the source format, e.g. 'openinference', 'fi_native'."""
        ...

    @abstractmethod
    def detect(self, attributes: dict[str, Any]) -> bool:
        """Return True if this span's attributes match this adapter's format."""
        ...

    @abstractmethod
    def normalize(self, attributes: dict[str, Any]) -> dict[str, Any]:
        """Remap foreign attribute keys to fi.* convention. Returns modified dict."""
        ...

    def normalize_span_data(self, span_data: dict[str, Any]) -> dict[str, Any]:
        """Normalize one parsed span; override when its name or status matters."""
        return self.normalize(span_data["attributes"])


# ---------------------------------------------------------------------------
# Shared utilities — used by multiple adapters
# ---------------------------------------------------------------------------

# Model prefix → provider name (matches fi_instrumentation FiLLMProviderValues).
# Shared across Langfuse adapter (which must guess provider from model name)
# and integrations/transformers/langfuse_transformer.py.
MODEL_PROVIDER_MAP: dict[str, str] = {
    "gpt-": "openai",
    "o1": "openai",
    "o3": "openai",
    "o4": "openai",
    "chatgpt-": "openai",
    "claude-": "anthropic",
    "gemini-": "google",
    "command-": "cohere",
    "mistral": "mistralai",
    "mixtral": "mistralai",
    "llama": "meta",
    "deepseek": "deepseek",
}


def _finite_json_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("JSON number is not finite")
    return number


def _reject_json_constant(text: str) -> Any:
    raise ValueError(f"JSON constant {text} is not finite")


def parse_json_attr(value: Any, *, allow_nonfinite: bool = True) -> Any:
    """Parse a JSON string attribute, returning the original value if not parseable.

    When ``allow_nonfinite`` is False, JSON strings carrying bare ``NaN`` /
    ``Infinity`` tokens or overflowing floats stay text.
    """
    if isinstance(value, str):
        try:
            if allow_nonfinite:
                return json.loads(value)
            return json.loads(
                value,
                parse_float=_finite_json_float,
                parse_constant=_reject_json_constant,
            )
        except (ValueError, TypeError, RecursionError):
            return value
    return value


def first_not_none(*values: Any) -> Any:
    """Return the first value that is not None."""
    for v in values:
        if v is not None:
            return v
    return None


def first_finite_not_none(*values: Any) -> Any:
    """Return the first value that is neither None nor a non-finite float."""
    for v in values:
        if v is None:
            continue
        if isinstance(v, float) and not math.isfinite(v):
            continue
        return v
    return None


def guess_provider(model: Any) -> str:
    """Guess LLM provider from model name using MODEL_PROVIDER_MAP. A model name
    that is not text (``text_attribute``) has no provider."""
    model_lower = text_attribute(model).lower()
    for prefix, provider in MODEL_PROVIDER_MAP.items():
        if model_lower.startswith(prefix):
            return provider
    return ""


def strip_keys(attributes: dict[str, Any], *prefixes: str) -> None:
    """Remove all keys from attributes that start with any of the given prefixes."""
    to_remove = [
        k
        for k in attributes
        if isinstance(k, str) and any(k.startswith(p) for p in prefixes)
    ]
    for k in to_remove:
        del attributes[k]


def set_io_value(
    attributes: dict[str, Any],
    key: str,
    value: Any,
) -> None:
    """
    Set input.value or output.value with appropriate MIME type.

    A dict or list is written as JSON text with null for each float in it that
    is not finite (``sanitize_nonfinite_floats``): ``json.dumps`` writes such a
    float as a bare ``NaN`` or ``Infinity`` token, which is not JSON, so the
    stored input or output would be that text instead of the object. A whole
    float that is not finite is kept as a float with ``text/plain`` MIME type
    so downstream write paths store JSON null rather than ``"nan"`` or
    ``"inf"``.

    Args:
        attributes: The attributes dict to modify.
        key: Either "input" or "output".
        value: The parsed value (dict, list, or scalar).
    """
    if value is None:
        return
    if isinstance(value, (dict, list)):
        attributes[f"{key}.value"] = json.dumps(
            sanitize_nonfinite_floats(value), default=str
        )
        attributes[f"{key}.mime_type"] = "application/json"
    elif isinstance(value, float) and not math.isfinite(value):
        attributes[f"{key}.value"] = value
        attributes[f"{key}.mime_type"] = "text/plain"
    else:
        attributes[f"{key}.value"] = str(value)
        attributes[f"{key}.mime_type"] = "text/plain"


def _flatten_tool_calls(
    msg: dict[str, Any], msg_prefix: str, attrs: dict[str, Any]
) -> None:
    """Flatten tool calls from a message dict into dotted attributes.

    Handles both structured ``tool_calls`` lists and indexed key format
    (e.g. ``tool_calls.0.function.name``).
    """
    # Structured list format (e.g. tool call messages)
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        for ti, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            tc_pfx = f"{msg_prefix}.tool_calls.{ti}.tool_call"
            if tc.get("id"):
                attrs[f"{tc_pfx}.id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                attrs[f"{tc_pfx}.function.name"] = fn["name"]
            if fn.get("arguments"):
                attrs[f"{tc_pfx}.function.arguments"] = fn["arguments"]

    # Indexed key format (e.g. from gen_ai.prompt.{i}.tool_calls.{j}.*)
    for mk, mv in msg.items():
        if mk.startswith("tool_calls."):
            parts = mk.split(".")
            if len(parts) >= 3:
                ti_idx, field = parts[1], ".".join(parts[2:])
                attrs[f"{msg_prefix}.tool_calls.{ti_idx}.tool_call.{field}"] = mv


def flatten_input_messages(messages: Any, attrs: dict[str, Any]) -> None:
    """
    Flatten input messages into llm.input_messages.{i}.message.* format.

    Handles:
      - Standard message dicts with role/content
      - Multi-part content blocks
      - Tool calls (both structured and indexed)
    """
    if not isinstance(messages, list):
        return
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if "role" not in msg and "text" in msg:
            role = "user"
            content = msg["text"]
        msg_pfx = f"llm.input_messages.{i}.message"
        attrs[f"{msg_pfx}.role"] = role
        attrs[f"{msg_pfx}.content"] = content

        # Multi-part content blocks
        if isinstance(content, list):
            for ci, block in enumerate(content):
                if isinstance(block, dict):
                    btype = block.get("type", "text")
                    pfx = f"{msg_pfx}.contents.{ci}.message_content"
                    attrs[f"{pfx}.type"] = btype
                    if btype == "text":
                        attrs[f"{pfx}.text"] = block.get("text", "")

        _flatten_tool_calls(msg, msg_pfx, attrs)


def flatten_output_messages(messages: Any, attrs: dict[str, Any]) -> None:
    """
    Flatten output into llm.output_messages.{i}.message.* format.

    Handles string, dict (single message), or list of message dicts.
    Also sets the ``response`` attribute from the first assistant content.
    """
    if isinstance(messages, str):
        attrs["llm.output_messages.0.message.role"] = "assistant"
        attrs["llm.output_messages.0.message.content"] = messages
        attrs["response"] = messages
        return

    if isinstance(messages, dict):
        content = messages.get("content") or messages.get("text") or ""
        has_tool_calls = "tool_calls" in messages
        if content or has_tool_calls:
            attrs["llm.output_messages.0.message.role"] = messages.get(
                "role", "assistant"
            )
            attrs["llm.output_messages.0.message.content"] = content
            if content:
                attrs["response"] = (
                    content
                    if isinstance(content, str)
                    else json.dumps(content, default=str)
                )
            _flatten_tool_calls(messages, "llm.output_messages.0.message", attrs)
        return

    if not isinstance(messages, list):
        return

    response_set = False
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "assistant")
        content = msg.get("content", "")
        attrs[f"llm.output_messages.{i}.message.role"] = role
        attrs[f"llm.output_messages.{i}.message.content"] = content

        # Set response from first non-empty content
        if not response_set and content:
            attrs["response"] = (
                content
                if isinstance(content, str)
                else json.dumps(content, default=str)
            )
            response_set = True

        _flatten_tool_calls(msg, f"llm.output_messages.{i}.message", attrs)


def extract_query(messages: Any, attrs: dict[str, Any]) -> None:
    """Extract the last user message content as the ``query`` attribute."""
    if not isinstance(messages, list):
        return
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            c = msg.get("content", "")
            attrs["query"] = c if isinstance(c, str) else json.dumps(c, default=str)
            break


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _detect_adapter(attributes: dict[str, Any]) -> BaseTraceAdapter | None:
    """Find the first adapter whose marker matches the span attributes."""
    for _priority, _name, adapter in _ADAPTER_REGISTRY:
        if adapter.detect(attributes):
            return adapter
    return None


# Producer scopes whose non-LLM spans report an aggregate of the LLM usage
# below them. traceai_crewai puts crew.usage_metrics on the Crew.kickoff CHAIN
# span; the LLM spans under it carry the same tokens again.
_SUMMARY_USAGE_SCOPES = frozenset({"traceai_crewai"})
_LLM_KINDS = frozenset({"LLM", "llm"})


def _mark_summary_usage(span_data: dict[str, Any]) -> None:
    """Mark a producer's aggregate usage as non-additive (a turn summary).

    normalize_span then moves the usage keys under ``fi.source.summary.*``,
    exactly as for a qualified profile's summary operation. An explicit
    ``fi.usage.contribution`` from the producer always wins.
    """
    if (span_data.get("scope") or {}).get("name") not in _SUMMARY_USAGE_SCOPES:
        return
    attributes = span_data.get("attributes") or {}
    kind = attributes.get("gen_ai.span.kind") or attributes.get("fi.span.kind")
    if kind in _LLM_KINDS or "fi.usage.contribution" in attributes:
        return
    if any(key.startswith(("gen_ai.usage.", "llm.token_count.")) for key in attributes):
        attributes["fi.usage.contribution"] = "none"
        attributes["fi.usage.scope"] = "turn"


def normalize_span_attributes(otel_data_list: list[dict[str, Any]]) -> None:
    """
    Normalize span attributes in-place for a batch of parsed OTLP spans.

    Iterates each span, detects its source format, and remaps attributes
    to the fi.* convention. Spans with no matching adapter pass through unchanged.

    After normalization, propagates well-known attributes to top-level span_data
    fields that the bulk converter reads from (e.g. metadata, session_name).
    """
    for span_data in otel_data_list:
        if not span_data.get("attributes"):
            continue
        _mark_summary_usage(span_data)
        attributes = normalize_span(span_data)
        drop_skill_read_markers(attributes)

        # Availability can decorate an OTel execution without making it a
        # Langfuse observation. Keep the metadata but dispatch on the execution.
        if (
            NATIVE_AVAILABILITY in attributes
            and "gen_ai.tool.name" in attributes
            and not any(
                isinstance(k, str)
                and k.startswith("langfuse.")
                and k != NATIVE_AVAILABILITY
                for k in attributes
            )
        ):
            native = attributes.pop(NATIVE_AVAILABILITY)
            attributes.update(normalize_langfuse_skills({NATIVE_AVAILABILITY: native}))

        adapter = _detect_adapter(attributes)
        if adapter is not None:
            span_data["attributes"] = adapter.normalize_span_data(span_data)
            if span_data["attributes"].pop(DROPPED_TOKEN_COUNT_KEY, False):
                span_data["_dropped_token_count"] = True

        normalize_span(span_data)  # legacy adapters must not restore summary aliases

        # Propagate adapter-set attributes to top-level fields that the bulk
        # converter reads from otel_span (not from attributes).
        _propagate_to_span_data(span_data)


def _propagate_to_span_data(span_data: dict[str, Any]) -> None:
    """
    Copy well-known attributes to top-level span_data fields.

    The bulk converter (_convert_single_span) reads some fields from the top-level
    span_data dict rather than from span attributes. For foreign formats where these
    values only exist in span attributes after adapter normalization, we need to
    propagate them up.
    """
    attributes = span_data.get("attributes", {})

    # metadata: bulk converter reads otel_span["metadata"], not attributes["metadata"]
    if not span_data.get("metadata") and attributes.get("metadata"):
        span_data["metadata"] = attributes["metadata"]

    # status: propagate adapter-mapped status without downgrading an existing ERROR
    status_code = attributes.get("otel.status_code")
    if status_code in ("OK", "ERROR", "UNSET"):
        current_status = span_data.get("status")
        if not current_status or current_status == "UNSET" or status_code == "ERROR":
            span_data["status"] = status_code

    # status_message: propagate adapter-mapped status message when unset on span
    status_description = attributes.get("otel.status_description")
    if (
        not span_data.get("status_message")
        and isinstance(status_description, str)
        and status_description
    ):
        span_data["status_message"] = status_description
