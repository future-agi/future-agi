"""Stored tool-call input shared by Observe preview and trace eval execution."""

import json

from agentic_eval.metrics.tool_call_loop_repetition import validate_loop_window
from model_hub.utils.function_eval_params import normalize_eval_runtime_config
from tracer.services.trajectdb.eval_loader import (
    EvalTelemetryReadError,
    observation_span_from,
)
from tracer.services.trajectdb.span_reader import get_reader


def is_tool_call_loop_eval(template):
    return (template.config or {}).get("eval_type_id") == "ToolCallLoopRepetition"


def _decode(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def trace_tool_call_input(trace, template, runtime_config):
    """Read the last configured window of the trace's tool spans.

    A missing/incomplete recording is not evidence of healthy tool execution.
    Inputs with no JSON object shape are preserved under an ``input`` argument.
    Only completed tool spans are supported, not LLM tool-call proposals.
    """
    config = normalize_eval_runtime_config(template.config, runtime_config)
    params = config.get("params", {})
    window = validate_loop_window(
        params.get("window_size", 100), params.get("min_repeats", 3)
    )
    try:
        with get_reader() as reader:
            spans = [
                observation_span_from(row)
                for row in reader.recent_tool_spans(
                    str(trace.id), project_id=str(trace.project_id), limit=window
                )
            ]
    except Exception as exc:
        raise EvalTelemetryReadError(
            "Tool-call telemetry could not be loaded. Please retry."
        ) from exc
    if not spans:
        raise ValueError("This trace has no recorded tool calls to evaluate.")

    calls = []
    for span in spans:
        if (
            span.end_time is None
            or span.start_time is None
            or span.end_time < span.start_time
        ):
            raise ValueError(
                "Tool-call recording is incomplete. Wait for the trace to finish."
            )
        attrs = span.span_attributes or {}
        name = attrs.get("tool.name") or attrs.get("gen_ai.tool.name") or span.name
        arguments = _decode(attrs.get("gen_ai.tool.call.arguments", span.input))
        result = _decode(span.output)
        if arguments is None or result is None:
            raise ValueError(
                "Tool-call evaluation requires recorded inputs and outputs."
            )
        if not isinstance(arguments, dict):
            arguments = {"input": arguments}
        calls.append({"name": name, "arguments": arguments, "result": result})
    return {"output": calls}
