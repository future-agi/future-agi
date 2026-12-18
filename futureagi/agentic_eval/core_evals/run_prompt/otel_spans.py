"""OpenTelemetry span and trace-context helpers for RunPrompt executions."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

NATIVE_PROMPT_TRIAL_SPAN = "native.prompt.trial"
RUN_PROMPT_SPAN = "run_prompt.execute"
_EXC_TRACE_ID_ATTR = "_fi_run_prompt_trace_id"
_EXC_ROOT_SPAN_ID_ATTR = "_fi_run_prompt_root_span_id"


@dataclass
class RunPromptSpanContext:
    """Captured span and trace identifiers for one RunPrompt execution."""

    span: Any = None
    trace_id: str | None = None
    root_span_id: str | None = None


def canonical_trace_id(raw: Any) -> str | None:
    """Return canonical dashed UUID string when raw is a valid 32-hex/UUID trace id."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return text


def canonical_span_id(raw: Any) -> str | None:
    """Return canonical 16-hex span id string when non-empty."""
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        if raw <= 0:
            return None
        return f"{raw:016x}"
    text = str(raw).strip()
    return text or None


def attach_span_context_to_exception(
    exc: BaseException,
    span_ctx: RunPromptSpanContext,
) -> None:
    """Attach canonical trace_id/root_span_id onto an exception before leaving span scope."""
    try:
        if span_ctx.trace_id:
            setattr(exc, _EXC_TRACE_ID_ATTR, span_ctx.trace_id)
        if span_ctx.root_span_id:
            setattr(exc, _EXC_ROOT_SPAN_ID_ATTR, span_ctx.root_span_id)
    except (AttributeError, TypeError) as err:
        logger.debug("run_prompt_span_exception_attach_skipped: %s", err)


def extract_span_context_from_exception(
    exc: BaseException | None,
) -> tuple[str | None, str | None]:
    """Return (trace_id, root_span_id) captured on an exception raised inside run_prompt_span."""
    if exc is None:
        return None, None
    trace_id = canonical_trace_id(getattr(exc, _EXC_TRACE_ID_ATTR, None))
    root_span_id = canonical_span_id(getattr(exc, _EXC_ROOT_SPAN_ID_ATTR, None))
    return trace_id, root_span_id


def _build_span_attributes(
    *,
    model: str | None,
    organization_id: Any,
    workspace_id: Any,
    run_prompt_config: Mapping[str, Any] | None,
    streaming: bool,
    run_type: str | None,
) -> tuple[str, dict[str, Any]]:
    cfg = run_prompt_config if isinstance(run_prompt_config, Mapping) else {}
    attrs: dict[str, Any] = {
        "gen_ai.span.kind": "LLM",
        "gen_ai.operation.name": "chat",
        "fi.run_prompt.streaming": bool(streaming),
    }
    if model:
        attrs["gen_ai.request.model"] = str(model)
        attrs["llm.model_name"] = str(model)
    if organization_id is not None:
        attrs["fi.organization.id"] = str(organization_id)
    if workspace_id is not None:
        attrs["fi.workspace.id"] = str(workspace_id)
    if run_type:
        attrs["fi.run_prompt.run_type"] = str(run_type)

    exp_run_id = cfg.get("run_id") or cfg.get("experiment_run_id")
    exp_id = cfg.get("experiment_id")
    row_id = cfg.get("row_id")
    example_id = cfg.get("example_id")
    column_id = cfg.get("column_id")
    execution_id = cfg.get("execution_id")
    trial_number = cfg.get("trial_number")
    if trial_number is None:
        trial_number = cfg.get("trial")

    if exp_run_id not in (None, ""):
        attrs["fi.experiment.run_id"] = str(exp_run_id)
    if exp_id not in (None, ""):
        attrs["fi.experiment.id"] = str(exp_id)
    if row_id not in (None, ""):
        attrs["fi.experiment.row_id"] = str(row_id)
    if example_id not in (None, ""):
        attrs["fi.experiment.example_id"] = str(example_id)
    if column_id not in (None, ""):
        attrs["fi.experiment.column_id"] = str(column_id)
    if execution_id not in (None, ""):
        attrs["fi.experiment.execution_id"] = str(execution_id)
    if isinstance(trial_number, int) and not isinstance(trial_number, bool):
        attrs["fi.experiment.trial_number"] = trial_number
        attrs["fi.experiment.trial"] = trial_number

    is_experiment = any(
        val not in (None, "") for val in (exp_run_id, exp_id, row_id, example_id)
    )
    span_name = NATIVE_PROMPT_TRIAL_SPAN if is_experiment else RUN_PROMPT_SPAN
    return span_name, attrs


def _get_otel_tracer() -> Any:
    try:
        from opentelemetry import trace as otel_trace

        return otel_trace.get_tracer("agentic_eval.run_prompt")
    except Exception as exc:  # noqa: BLE001
        logger.debug("run_prompt_otel_tracer_unavailable: %s", exc)
        return None


def _extract_ids_from_span(span: Any) -> tuple[str | None, str | None]:
    if span is None or not hasattr(span, "get_span_context"):
        return None, None
    try:
        ctx = span.get_span_context()
    except Exception as exc:  # noqa: BLE001
        logger.debug("run_prompt_otel_span_context_unavailable: %s", exc)
        return None, None
    if ctx is None or not getattr(ctx, "is_valid", False):
        return None, None
    raw_tid = getattr(ctx, "trace_id", 0)
    raw_sid = getattr(ctx, "span_id", 0)
    tid = str(uuid.UUID(int=int(raw_tid))) if raw_tid else None
    sid = f"{int(raw_sid):016x}" if raw_sid else None
    return tid, sid


def _mark_span_error(span: Any, exc: BaseException) -> None:
    if hasattr(span, "record_exception"):
        try:
            span.record_exception(exc)
        except Exception as err:  # noqa: BLE001
            logger.debug("run_prompt_span_record_exception_failed: %s", err)
    if hasattr(span, "set_status"):
        try:
            from opentelemetry.trace.status import Status, StatusCode

            span.set_status(Status(StatusCode.ERROR, str(exc)))
        except Exception as err:  # noqa: BLE001
            logger.debug("run_prompt_span_set_status_failed: %s", err)


@contextmanager
def run_prompt_span(
    *,
    model: str | None,
    organization_id: Any = None,
    workspace_id: Any = None,
    run_prompt_config: Mapping[str, Any] | None = None,
    streaming: bool = False,
    run_type: str | None = None,
) -> Iterator[RunPromptSpanContext]:
    """Open an OTel span around RunPrompt execution and expose trace/span IDs."""
    cfg = run_prompt_config if isinstance(run_prompt_config, Mapping) else {}
    fallback_tid = canonical_trace_id(cfg.get("trace_id"))
    span_name, attrs = _build_span_attributes(
        model=model,
        organization_id=organization_id,
        workspace_id=workspace_id,
        run_prompt_config=cfg,
        streaming=streaming,
        run_type=run_type,
    )
    tracer = _get_otel_tracer()
    if tracer is None:
        state = RunPromptSpanContext(
            span=None, trace_id=fallback_tid, root_span_id=None
        )
        try:
            yield state
        except Exception as exc:
            attach_span_context_to_exception(exc, state)
            raise
        return

    with tracer.start_as_current_span(span_name, attributes=attrs) as span:
        span_tid, span_sid = _extract_ids_from_span(span)
        state = RunPromptSpanContext(
            span=span,
            trace_id=span_tid or fallback_tid,
            root_span_id=span_sid,
        )
        try:
            yield state
        except Exception as exc:
            # Capture the active span identity BEFORE exiting the context so failed
            # callers persist the actual opened span rather than a synthetic fallback
            # or an outer worker parent span.
            active_tid, active_sid = _extract_ids_from_span(span)
            if active_tid:
                state.trace_id = active_tid
            if active_sid:
                state.root_span_id = active_sid
            _mark_span_error(span, exc)
            attach_span_context_to_exception(exc, state)
            raise


def record_run_prompt_result_on_span(
    span_ctx: RunPromptSpanContext,
    value_info: Any,
) -> Any:
    """Stamp token/cost usage on the span and attach trace_id/root_span_id to value_info."""
    span = span_ctx.span
    if isinstance(value_info, dict):
        if span is not None and hasattr(span, "set_attribute"):
            meta = value_info.get("metadata")
            if isinstance(meta, Mapping):
                for src_key, attr_key in (
                    ("prompt_tokens", "gen_ai.usage.input_tokens"),
                    ("completion_tokens", "gen_ai.usage.output_tokens"),
                    ("total_tokens", "gen_ai.usage.total_tokens"),
                    ("cost", "fi.llm.cost_usd"),
                ):
                    val = meta.get(src_key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        try:
                            span.set_attribute(attr_key, val)
                        except Exception as err:  # noqa: BLE001
                            logger.debug(
                                "run_prompt_span_set_attribute_failed: %s=%s (%s)",
                                attr_key,
                                val,
                                err,
                            )

        existing_tid = canonical_trace_id(value_info.get("trace_id"))
        resolved_tid = existing_tid or span_ctx.trace_id
        if resolved_tid:
            value_info["trace_id"] = resolved_tid
            if isinstance(value_info.get("metadata"), dict):
                value_info["metadata"].setdefault("trace_id", resolved_tid)

        existing_sid = canonical_span_id(value_info.get("root_span_id"))
        resolved_sid = existing_sid or span_ctx.root_span_id
        if resolved_sid:
            value_info["root_span_id"] = resolved_sid
            if isinstance(value_info.get("metadata"), dict):
                value_info["metadata"].setdefault("root_span_id", resolved_sid)
    return value_info
