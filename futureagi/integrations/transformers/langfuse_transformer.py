import logging
import math
import uuid
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from integrations.transformers.base import BaseTraceTransformer, register_transformer
from tracer.services.clickhouse.v2 import adapter as _ch_adapter_mod
from tracer.utils.adapters.base import (
    extract_query,
    flatten_input_messages,
    flatten_output_messages,
    set_io_value,
)
from tracer.utils.adapters.base import guess_provider as _guess_provider
from tracer.utils.otel import SpanAttributes, calculate_cost_from_tokens

_MAX_DIMENSION_LEN = 256


def _format_float(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    text = format(Decimal(repr(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


def explicit_observation_cost(
    obs: dict[str, Any], usage: dict[str, Any]
) -> float | int | None:
    """The cost the event supplies itself, or ``None`` when it supplies none."""
    cost = obs.get("calculatedTotalCost")
    if cost is not None:
        return cost or 0

    cost_details = obs.get("costDetails")
    if isinstance(cost_details, dict) and cost_details:
        if cost_details.get("total") is not None:
            return cost_details["total"] or 0
        parts = [
            num
            for val in cost_details.values()
            if (num := _finite_number(val)) is not None
        ]
        if parts:
            return sum(parts)

    for usage_source in (obs.get("usage"), usage):
        if not isinstance(usage_source, dict):
            continue
        total_cost = _finite_number(usage_source.get("totalCost"))
        if total_cost is not None:
            return total_cost
        input_cost = _finite_number(usage_source.get("inputCost"))
        output_cost = _finite_number(usage_source.get("outputCost"))
        if input_cost is not None or output_cost is not None:
            return (input_cost or 0.0) + (output_cost or 0.0)

    return None


def estimated_observation_cost(
    model_name: str | None, prompt_tokens: Any, completion_tokens: Any
) -> float | None:
    """The cost priced from token counts, or ``None`` when it cannot be priced."""
    if not (model_name and (prompt_tokens or completion_tokens)):
        return None
    try:
        cost: float | None = calculate_cost_from_tokens(
            prompt_tokens,
            completion_tokens,
            model_name,
            project_type="observe",
            unavailable=None,
        )
    except (TypeError, ValueError, LookupError, AttributeError):
        return None
    return cost


def _extract_observation_cost(
    obs: dict[str, Any],
    usage: dict[str, Any],
    model_name: str | None,
    prompt_tokens: Any,
    completion_tokens: Any,
) -> tuple[float | int, bool]:
    """Resolve observation cost from explicit fields or token pricing.

    Returns ``(cost, estimated)`` where ``estimated`` is True when cost was
    computed from token counts rather than supplied on the event.
    """
    explicit = explicit_observation_cost(obs, usage)
    if explicit is not None:
        return explicit, False

    estimated = estimated_observation_cost(model_name, prompt_tokens, completion_tokens)
    if estimated is not None:
        return estimated, True

    return 0, False


def _fallback_dimension_value(value: Any) -> str:
    if value is None or isinstance(value, (dict, list, tuple)):
        return ""
    if isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, float):
        text = _format_float(value)
    else:
        text = str(value)
    return text[:_MAX_DIMENSION_LEN]


dimension_value = getattr(_ch_adapter_mod, "dimension_value", _fallback_dimension_value)

# Langfuse observation type -> FutureAGI observation_type
OBSERVATION_TYPE_MAP = {
    "SPAN": "chain",
    "GENERATION": "llm",
    "EVENT": "unknown",
}

# Langfuse observation type -> FutureAGI fi.span.kind
SPAN_KIND_MAP = {
    "GENERATION": "LLM",
    "SPAN": "CHAIN",
    "EVENT": "UNKNOWN",
}

# Attribute set when the cost was priced from token counts.
COST_KIND_KEY = "fi.cost.kind"
# Raw observation keys the cost is derived from: explicit cost fields, or the
# model and the token counts it is priced from.
COST_SOURCES = ("calculatedTotalCost", "costDetails", "usage", "usageDetails", "model")
# Each span column ``transform_observations`` emits and the raw observation keys
# it is derived from.
OBS_COLUMN_SOURCES: dict[str, tuple[str, ...]] = {
    "name": ("name",),
    "observation_type": ("type",),
    "start_time": ("startTime",),
    "end_time": ("endTime",),
    "input": ("input",),
    "output": ("output",),
    "model": ("model",),
    "provider": ("model",),
    "model_parameters": ("modelParameters",),
    "metadata": ("metadata",),
    "status": ("level",),
    "parent_span_id": ("parentObservationId",),
    "prompt_tokens": ("usageDetails",),
    "completion_tokens": ("usageDetails",),
    "total_tokens": ("usageDetails",),
    "cost": COST_SOURCES,
}
# Each span attribute family ``transform_observations`` emits: the raw
# observation keys and raw trace keys it is derived from, its attribute keys and
# its key prefixes.
SPAN_ATTRIBUTE_FAMILIES: tuple[
    tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...
] = (
    (("type",), (), (SpanAttributes.FI_SPAN_KIND,), ()),
    (
        ("input",),
        (),
        (
            SpanAttributes.INPUT_VALUE,
            SpanAttributes.INPUT_MIME_TYPE,
            SpanAttributes.QUERY,
            SpanAttributes.RAW_INPUT,
        ),
        ("llm.input_messages.",),
    ),
    (
        ("output",),
        (),
        (
            SpanAttributes.OUTPUT_VALUE,
            SpanAttributes.OUTPUT_MIME_TYPE,
            SpanAttributes.RESPONSE,
            SpanAttributes.RAW_OUTPUT,
        ),
        ("llm.output_messages.",),
    ),
    (
        ("model",),
        (),
        (
            SpanAttributes.LLM_MODEL_NAME,
            SpanAttributes.LLM_PROVIDER,
            SpanAttributes.LLM_SYSTEM,
        ),
        (),
    ),
    (("modelParameters",), (), (SpanAttributes.LLM_INVOCATION_PARAMETERS,), ()),
    (
        ("usageDetails",),
        (),
        (
            SpanAttributes.LLM_TOKEN_COUNT_PROMPT,
            SpanAttributes.LLM_TOKEN_COUNT_COMPLETION,
            SpanAttributes.LLM_TOKEN_COUNT_TOTAL,
        ),
        (),
    ),
    (COST_SOURCES, (), (COST_KIND_KEY,), ()),
    ((), ("tags",), (SpanAttributes.TAG_TAGS,), ()),
    ((), ("metadata",), (SpanAttributes.METADATA,), ()),
    ((), ("sessionId",), (SpanAttributes.SESSION_ID,), ()),
    ((), ("userId",), (SpanAttributes.USER_ID,), ()),
    (("environment",), ("environment",), ("langfuse.environment",), ()),
    (("release",), ("release",), ("langfuse.release",), ()),
)
# Metadata keys only the connector writes; dropped from any posted metadata.
CONNECTOR_ATTESTATION_KEYS = ("fi.external.langfuse", "fi.external.langfuse.status")


def _score_number(value: Any) -> float | None:
    """A score's ``value`` as a finite number, or ``None`` when it is not one.

    Categorical scores carry text in ``value``; stored as a number it would fail
    the whole trace's write, so text that does not read as a number is kept as
    the score's text instead."""
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


class LangfuseTransformer(BaseTraceTransformer):
    """Transforms Langfuse data into FutureAGI model field dicts."""

    def transform_trace(
        self,
        raw_trace: dict[str, Any],
        project_id: str,
    ) -> dict[str, Any]:
        """Transform a Langfuse trace into FutureAGI Trace fields."""
        if "id" not in raw_trace:
            raise ValueError("Trace missing required 'id' field")

        metadata = raw_trace.get("metadata") or {}
        if isinstance(metadata, dict):
            metadata = {**metadata, "integration_source": "langfuse"}
        else:
            metadata = {"integration_source": "langfuse", "original_metadata": metadata}

        for key in CONNECTOR_ATTESTATION_KEYS:
            metadata.pop(key, None)
        tags = list(raw_trace.get("tags") or [])
        if "langfuse" not in tags:
            tags.append("langfuse")

        # Trace name: Langfuse OTEL integration sometimes absorbs the root
        # span into the trace record, leaving the trace name empty.
        # Fall back to: root observation name (no parent) → earliest observation.
        trace_name = raw_trace.get("name") or ""
        if not trace_name:
            observations = raw_trace.get("observations") or []
            # Try root observation first (no parentObservationId)
            for obs in observations:
                if not obs.get("parentObservationId"):
                    trace_name = obs.get("name") or ""
                    if trace_name:
                        break
            # If still empty, use earliest observation by startTime
            if not trace_name and observations:
                sorted_obs = sorted(
                    observations,
                    key=lambda o: o.get("startTime") or "",
                )
                trace_name = sorted_obs[0].get("name") or ""

        return {
            "external_id": raw_trace["id"],
            "project_id": project_id,
            "name": trace_name,
            "input": raw_trace.get("input"),
            "output": raw_trace.get("output"),
            "metadata": metadata,
            "tags": tags,
            "user_id": raw_trace.get("userId"),
            "session_id": raw_trace.get("sessionId"),
        }

    def transform_observations(
        self,
        raw_trace: dict[str, Any],
        trace_id: str,
        project_id: str,
        *,
        source_origin: str | None = None,
        source_project_id: str | None = None,
        redacted_observation_ids: Iterable[str] = (),
    ) -> list[dict[str, Any]]:
        """Transform observations; only connector-owned inputs attest external lineage."""
        observations = raw_trace.get("observations") or []
        redacted_obs_ids = frozenset(redacted_observation_ids)
        result = []

        for obs in observations:
            if "id" not in obs:
                continue  # Skip observations without an ID

            obs_type = OBSERVATION_TYPE_MAP.get(obs.get("type", "").upper(), "unknown")

            # Provider detection from model name
            model_name = obs.get("model") or ""
            provider = _guess_provider(model_name) if model_name else ""

            # Parse timestamps
            start_time = self._parse_timestamp(obs.get("startTime"))
            end_time = self._parse_timestamp(obs.get("endTime"))

            # Token counts from usageDetails
            # Note: use `is None` checks because 0 is a valid token count
            usage = obs.get("usageDetails") or {}
            prompt_tokens = usage.get("input")
            if prompt_tokens is None:
                prompt_tokens = usage.get("promptTokens")
            if prompt_tokens is None:
                prompt_tokens = 0

            completion_tokens = usage.get("output")
            if completion_tokens is None:
                completion_tokens = usage.get("completionTokens")
            if completion_tokens is None:
                completion_tokens = 0

            total_tokens = usage.get("total")
            if total_tokens is None:
                total_tokens = usage.get("totalTokens")
            if total_tokens is None:
                total_tokens = prompt_tokens + completion_tokens

            # Latency: Langfuse uses seconds, FutureAGI uses milliseconds
            latency_seconds = obs.get("latency") or 0
            latency_ms = int(latency_seconds * 1000) if latency_seconds else 0

            # Cost: calculatedTotalCost -> costDetails -> legacy usage -> tokens
            cost, cost_estimated = _extract_observation_cost(
                obs,
                usage,
                model_name,
                prompt_tokens,
                completion_tokens,
            )

            # Build eval_attributes matching traceAI SDK convention
            eval_attrs = self._build_eval_attributes(
                obs,
                obs_type,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                trace_metadata=raw_trace.get("metadata"),
                trace_tags=raw_trace.get("tags"),
                trace_user_id=raw_trace.get("userId"),
                trace_session_id=raw_trace.get("sessionId"),
            )
            if cost_estimated:
                eval_attrs[COST_KIND_KEY] = "estimated"

            # Langfuse environment / release become the hot ``environment`` /
            # ``release`` span columns (the CH adapter reads these keys first).
            # The observation's own environment wins over its trace's.
            # Rendered like the adapter / collector derivation (no ".0" on
            # integral floats, maps/lists skipped, capped at 256 chars).
            environment = dimension_value(obs.get("environment")) or dimension_value(
                raw_trace.get("environment")
            )
            if environment:
                eval_attrs["langfuse.environment"] = environment
            release = dimension_value(obs.get("release")) or dimension_value(
                raw_trace.get("release")
            )
            if release:
                eval_attrs["langfuse.release"] = release

            raw_metadata = obs.get("metadata") or {}
            metadata = (
                dict(raw_metadata)
                if isinstance(raw_metadata, dict)
                else {"original_metadata": raw_metadata}
            )
            # A posted metadata field is not a connector attestation. The real
            # connector supplies its configured host and provider-returned project ID.
            for key in CONNECTOR_ATTESTATION_KEYS:
                metadata.pop(key, None)
            if (
                source_origin is not None
                and source_project_id is not None
                and str(obs["id"]) in redacted_obs_ids
            ):
                # Redaction replaced the provider's observation ID, so the
                # stored ID is not an upstream Langfuse link target.
                metadata["fi.external.langfuse.status"] = "redacted_source_identity"
            elif source_origin is not None and source_project_id is not None:
                from model_hub.services.skills_hub.r3.external_trace_capture import (
                    retained_external_lineage,
                )

                try:
                    metadata["fi.external.langfuse"] = retained_external_lineage(
                        origin=source_origin,
                        project_id=source_project_id,
                        trace_id=raw_trace["id"],
                        observation_id=obs["id"],
                    )
                except ValueError:
                    # Fail closed on provenance, not on existing trace ingestion.
                    logging.getLogger(__name__).warning(
                        "Langfuse source identity cannot supply a navigation link",
                        exc_info=True,
                    )
                    metadata["fi.external.langfuse.status"] = (
                        "unsupported_source_identity"
                    )

            span_dict = {
                "id": obs["id"],
                "trace_id": trace_id,
                "project_id": project_id,
                "parent_span_id": obs.get("parentObservationId") or None,
                "observation_type": obs_type,
                "name": obs.get("name") or "",
                "start_time": start_time,
                "end_time": end_time,
                "input": obs.get("input"),
                "output": obs.get("output"),
                "metadata": metadata,
                "model": model_name,
                "provider": provider,
                "model_parameters": obs.get("modelParameters") or {},
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "latency_ms": latency_ms,
                "cost": cost,
                "status": self._map_level_to_status(obs.get("level")),
                "span_attributes": eval_attrs,
                "eval_attributes": eval_attrs,
            }
            result.append(span_dict)

        return result

    def transform_scores(
        self,
        raw_trace: dict[str, Any],
        trace_id: str,
    ) -> list[dict[str, Any]]:
        """Transform Langfuse scores into FutureAGI EvalLogger dicts."""
        scores = raw_trace.get("scores") or []
        result = []

        for score in scores:
            data_type = (score.get("dataType") or "").upper()
            value = score.get("value")
            text = score.get("stringValue") or ""
            if data_type == "CATEGORICAL" and isinstance(value, str):
                number = None
                text = value
            else:
                number = _score_number(value)
                if not text and number is None and isinstance(value, str):
                    text = value

            eval_dict = {
                "langfuse_score_id": score.get("id", str(uuid.uuid4())),
                "trace_id": trace_id,
                "observation_id": score.get("observationId"),
                "eval_type_id": score.get("name") or "",
                "output_float": number,
                "output_str": text,
                "eval_explanation": score.get("comment") or "",
                "output_bool": (
                    score.get("value") == 1 if data_type == "BOOLEAN" else None
                ),
            }
            result.append(eval_dict)

        return result

    @staticmethod
    def _build_eval_attributes(
        obs: dict,
        obs_type: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        *,
        trace_metadata: dict | None = None,
        trace_tags: list | None = None,
        trace_user_id: str | None = None,
        trace_session_id: str | None = None,
    ) -> dict:
        """Build eval_attributes matching traceAI SDK convention.

        Uses shared utilities from tracer.utils.adapters.base for message
        flattening, IO value setting, and query extraction (DRY).
        """
        attrs: dict[str, Any] = {}
        raw_type = obs.get("type", "").upper()
        obs_input = obs.get("input")
        obs_output = obs.get("output")

        # -- fi.span.kind (all span types) --
        attrs[SpanAttributes.FI_SPAN_KIND] = SPAN_KIND_MAP.get(raw_type, "UNKNOWN")

        # -- Context attributes (all span types) --
        if trace_session_id:
            attrs[SpanAttributes.SESSION_ID] = trace_session_id
        if trace_user_id:
            attrs[SpanAttributes.USER_ID] = trace_user_id
        if trace_tags:
            attrs[SpanAttributes.TAG_TAGS] = trace_tags
        if trace_metadata:
            attrs[SpanAttributes.METADATA] = trace_metadata

        # -- input.value / output.value + mime types (all span types) --
        set_io_value(attrs, "input", obs_input)
        set_io_value(attrs, "output", obs_output)

        # -- LLM-specific attributes --
        if obs_type == "llm":
            model = obs.get("model") or ""

            if model:
                attrs[SpanAttributes.LLM_MODEL_NAME] = model
                provider = _guess_provider(model)
                if provider:
                    attrs[SpanAttributes.LLM_PROVIDER] = provider
                    attrs[SpanAttributes.LLM_SYSTEM] = provider

            attrs[SpanAttributes.LLM_TOKEN_COUNT_PROMPT] = prompt_tokens
            attrs[SpanAttributes.LLM_TOKEN_COUNT_COMPLETION] = completion_tokens
            attrs[SpanAttributes.LLM_TOKEN_COUNT_TOTAL] = total_tokens

            model_params = obs.get("modelParameters") or {}
            if model_params:
                attrs[SpanAttributes.LLM_INVOCATION_PARAMETERS] = model_params

            # Flatten messages using shared utilities
            flatten_input_messages(obs_input, attrs)
            flatten_output_messages(obs_output, attrs)
            extract_query(obs_input, attrs)

            if obs_input is not None:
                attrs[SpanAttributes.RAW_INPUT] = obs_input
            if obs_output is not None:
                attrs[SpanAttributes.RAW_OUTPUT] = obs_output

        return attrs

    @staticmethod
    def _parse_timestamp(ts):
        """Parse an ISO 8601 timestamp string.

        Delegates to the shared ``parse_langfuse_timestamp`` utility.
        """
        # Imported here: langfuse_upsert imports this module's source tables.
        from tracer.utils.langfuse_upsert import parse_langfuse_timestamp

        return parse_langfuse_timestamp(ts)

    @staticmethod
    def _map_level_to_status(level: str | None) -> str:
        """Map Langfuse observation level to FutureAGI status.

        Langfuse observations that complete without errors may omit the
        ``level`` field entirely.  Default to ``OK`` since their presence
        in the trace response implies successful completion.
        """
        if not level:
            return "OK"
        level = level.upper()
        if level == "ERROR":
            return "ERROR"
        if level in ("DEFAULT", "DEBUG", "WARNING"):
            return "OK"
        return "UNSET"


# Self-register on module import
_langfuse_transformer = LangfuseTransformer()
register_transformer("langfuse", _langfuse_transformer)
