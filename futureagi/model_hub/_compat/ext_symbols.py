"""Compatibility fallbacks for symbols added in sibling parity PRs."""  # noqa: FORMAT

from __future__ import annotations

from datetime import timedelta
from typing import Any


# --- accounts.authentication ---
def workspace_read_only_when(predicate: Any):
    try:
        from accounts.authentication import workspace_read_only_when as _fn

        return _fn(predicate)
    except ImportError:

        def _decorator(view_fn: Any):
            view_fn._workspace_read_only_when = predicate
            return view_fn

        return _decorator


# --- agentic_eval ---
class ServingRequestRefusedError(RuntimeError):
    pass


class CodeEvalSandboxPolicyError(RuntimeError):
    pass


class ModelNotInCatalog(ValueError):
    pass


def find_custom_model_endpoint_error(exc: BaseException):
    try:
        from agentic_eval.core.llm.llm import find_custom_model_endpoint_error as _fn

        return _fn(exc)
    except ImportError:
        return None


try:
    from agentic_eval.core_evals.run_prompt.available_models import (
        AVAILABLE_MODELS,  # type: ignore[attr-defined]
    )
except ImportError:
    AVAILABLE_MODELS: dict[str, Any] = {}


# --- evaluations.engine.instance ---
MANAGED_JUDGE_SINGLE_METER = "managed_judge_single_meter"
PIN_SOURCE_AUTO = "auto"
PIN_SOURCE_EXPLICIT = "explicit"


def _get_api_key(*args: Any, **kwargs: Any):
    try:
        from evaluations.engine.instance import _get_api_key as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def charged_model_for_metric(metric: Any, *args: Any, **kwargs: Any) -> str | None:
    try:
        from evaluations.engine.instance import charged_model_for_metric as _fn

        return _fn(metric, *args, **kwargs)
    except ImportError:
        cfg = getattr(metric, "config", None) or {}
        return cfg.get("model") if isinstance(cfg, dict) else None


def choice_score_override(*args: Any, **kwargs: Any):
    try:
        from evaluations.engine.instance import choice_score_override as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def mark_pin_source(
    config: dict[str, Any], source: str, *args: Any, **kwargs: Any
) -> dict[str, Any]:
    try:
        from evaluations.engine.instance import mark_pin_source as _fn

        return _fn(config, source, *args, **kwargs)
    except ImportError:
        out = dict(config or {})
        out["pin_source"] = source
        return out


def pin_source_for_metric(metric: Any, *args: Any, **kwargs: Any) -> str | None:
    try:
        from evaluations.engine.instance import pin_source_for_metric as _fn

        return _fn(metric, *args, **kwargs)
    except ImportError:
        cfg = getattr(metric, "config", None) or {}
        return cfg.get("pin_source") if isinstance(cfg, dict) else None


def pinned_run_choice(*args: Any, **kwargs: Any):
    try:
        from evaluations.engine.instance import pinned_run_choice as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return (None, None)


def refuse_pinned_model_without_key(*args: Any, **kwargs: Any):
    try:
        from evaluations.engine.instance import refuse_pinned_model_without_key as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def resolve_choice_scores(
    eval_template: Any = None,
    runtime_config: Any = None,
    *,
    base_scores: Any = None,
    **kwargs: Any,
):
    try:
        from evaluations.engine.instance import resolve_choice_scores as _fn

        return _fn(eval_template, runtime_config, base_scores=base_scores, **kwargs)
    except ImportError:
        if isinstance(runtime_config, dict):
            nested = runtime_config.get("config")
            nested_dict = nested if isinstance(nested, dict) else {}
            for candidate in (
                runtime_config.get("choice_scores"),
                nested_dict.get("choice_scores"),
            ):
                if isinstance(candidate, dict) and candidate:
                    return candidate
        if isinstance(base_scores, dict) and base_scores:
            return base_scores
        tpl_scores = getattr(eval_template, "choice_scores", None)
        return tpl_scores if isinstance(tpl_scores, dict) and tpl_scores else None


# --- simulate ---
class EndedReasonSource:
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


def call_metadata_for_answer(
    metadata: Any = None, *args: Any, **kwargs: Any
) -> dict[str, Any]:
    try:
        from simulate.utils.ended_reason import call_metadata_for_answer as _fn

        return _fn(metadata, *args, **kwargs)
    except ImportError:
        return dict(metadata) if isinstance(metadata, dict) else {}


def end_calls_with_reason(*args: Any, **kwargs: Any):
    try:
        from simulate.utils.ended_reason import end_calls_with_reason as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return 0


def check_usage(*args: Any, **kwargs: Any):
    try:
        from simulate.services.test_executor import check_usage as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return True


# --- tfc ---
def publish_worker_message(*args: Any, **kwargs: Any):
    try:
        from tfc.channel_layers import publish_worker_message as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def workspace_scope_is_empty(*args: Any, **kwargs: Any) -> bool:
    try:
        from tfc.middleware.workspace_context import workspace_scope_is_empty as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        from tfc.middleware import workspace_context as _wc

        req = getattr(_wc, "_workspace_scope_required", None)
        cur = getattr(_wc, "_current_workspace", None)
        return bool(  # noqa: I001
            req is not None and req.get() and cur is not None and cur.get() is None
        )


def _cleanup_native_execution_sync(*args: Any, **kwargs: Any):
    try:
        from tfc.temporal.experiments.activities import (
            _cleanup_native_execution_sync as _fn,
        )

        return _fn(*args, **kwargs)
    except ImportError:
        return None


SOFT_DELETE_RETENTION = timedelta(days=30)

MANAGED_REFUSAL_CONTRACT: dict[str, Any] = {}


def classify_managed_refusal(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.error_codes import classify_managed_refusal as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def managed_gateway_display(*args: Any, **kwargs: Any) -> str:
    try:
        from tfc.utils.error_codes import managed_gateway_display as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return "AI Gateway"


def managed_refusal_metadata(*args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        from tfc.utils.error_codes import managed_refusal_metadata as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return {}


def managed_refusal_parts(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.error_codes import managed_refusal_parts as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return ("", "", None)


def positive_retry_after(value: Any) -> int | None:
    try:
        from tfc.utils.error_codes import positive_retry_after as _fn

        return _fn(value)
    except ImportError:
        try:
            v = int(float(value))
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None


def emit_image_usage(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.storage import emit_image_usage as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def prepare_image_upload(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.storage import prepare_image_upload as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def put_image_bytes(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.storage import put_image_bytes as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


# --- tracer ---
class EvalTaskCost:
    pass


def span_notes_readable_in(qs: Any, *args: Any, **kwargs: Any):
    try:
        from tracer.models.span_notes import span_notes_readable_in as _fn

        return _fn(qs, *args, **kwargs)
    except ImportError:
        return qs


try:
    from tracer.serializers.shared_link import SharedLinkMutationResponseSerializer
except ImportError:
    from rest_framework import serializers as _drf_serializers

    class SharedLinkMutationResponseSerializer(_drf_serializers.Serializer):
        status = _drf_serializers.BooleanField(default=True)
        result = _drf_serializers.DictField(required=False)


def engine_entry_run(*args: Any, **kwargs: Any):
    try:
        from tracer.services.eval_tasks.entries import engine_entry_run as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return None


def _session_rows_for_request(*args: Any, **kwargs: Any):
    try:
        from tracer.views.dataset import _session_rows_for_request as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return []


def create_new_session_cells(*args: Any, **kwargs: Any):
    try:
        from tracer.views.dataset import create_new_session_cells as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return []
