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
        return (cfg.get("model") if isinstance(cfg, dict) else None) or getattr(
            metric, "model", None
        )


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


_IMAGE_CONTENT_TYPES = {
    "jpeg": "image/jpeg",
    "jpg": "image/jpg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
}


def _image_bytes_of(value: Any) -> Any:
    """The raw bytes of an image cell value (PIL image, bytes, a
    ``{"bytes": ...}`` mapping, an http(s) URL or base64 text). Raises
    ValueError for empty or unreadable input."""
    import base64
    import binascii
    from io import BytesIO
    from urllib.parse import urlparse

    from PIL import Image

    from tfc.utils import storage
    from tfc.utils.error_codes import get_error_message

    if value is None or (isinstance(value, (str, bytes, bytearray)) and not value):
        raise ValueError(get_error_message("EMPTY_DATA"))
    if isinstance(value, Image.Image):
        buffer = BytesIO()
        value.save(buffer, format=value.format or "PNG")
        return buffer.getvalue()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, dict) and value.get("bytes"):
        return bytes(value["bytes"])
    if not isinstance(value, str):
        raise ValueError(get_error_message("INVALID_IMAGE"))
    if urlparse(value).scheme in ("http", "https"):
        if not storage.is_valid_url(value):
            raise ValueError(storage.get_storage_error_message("INVALID_URL"))
        try:
            return storage.download_image_from_url(value)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(
                get_error_message("ERROR_IMAGE_UPLOAD").format(str(exc))
            ) from exc
    text = value.split(",", 1)[1] if value.startswith("data:") else value
    try:
        return base64.b64decode(text)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(get_error_message("INVALID_BASE64_STRING")) from exc


def _prepare_image_upload(value: Any) -> Any:
    """``(None, url)`` for one of our own stored objects (nothing to store),
    else ``(bytes, content_type)`` of a supported image; other formats are
    converted to JPEG. Raises ValueError for input that is not an image."""
    from io import BytesIO

    from PIL import Image

    from tfc.utils import storage
    from tfc.utils.error_codes import get_error_message

    if isinstance(value, str) and storage.is_own_storage_url(
        value, storage.UPLOAD_BUCKET_NAME
    ):
        return None, value
    img_bytes = _image_bytes_of(value)
    try:
        image = Image.open(BytesIO(img_bytes))
        kind = (image.format or "").lower()
    except Exception as exc:
        raise ValueError(get_error_message("INVALID_IMAGE")) from exc
    if kind not in _IMAGE_CONTENT_TYPES:
        buffer = BytesIO()
        image.convert("RGB").save(buffer, format="JPEG")
        img_bytes, kind = buffer.getvalue(), "jpeg"
    return img_bytes, _IMAGE_CONTENT_TYPES[kind]


def _put_image_bytes(img_bytes: Any, content_type: Any, key: Any) -> Any:
    """Store the bytes under exactly ``key`` and return the object's URL."""
    from io import BytesIO

    from tfc.utils import storage
    from tfc.utils.error_codes import get_error_message

    bucket = storage.UPLOAD_BUCKET_NAME
    try:
        client = storage.get_storage_client()
        storage.ensure_bucket(client, bucket)
        client.put_object(
            bucket_name=bucket,
            object_name=key,
            data=BytesIO(img_bytes),
            length=len(img_bytes),
            content_type=content_type,
        )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            get_error_message("ERROR_IMAGE_UPLOAD").format(str(exc))
        ) from exc
    return storage.get_object_url(bucket, key)


def _emit_image_usage(org_id: Any, amount: Any, event_id: Any) -> Any:
    """One storage usage event for the stored bytes, idempotent on
    ``event_id``. Nothing is emitted where usage billing is not installed."""
    try:
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.schemas.events import UsageEvent
        from ee.usage.services.emitter import emit
    except ImportError:
        return None
    return emit(
        UsageEvent(
            event_id=str(event_id),
            org_id=str(org_id),
            event_type=BillingEventType.OBSERVE_ADD,
            amount=amount,
            properties={"source": "trace_image"},
        )
    )


def emit_image_usage(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.storage import emit_image_usage as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return _emit_image_usage(*args, **kwargs)


def prepare_image_upload(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.storage import prepare_image_upload as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return _prepare_image_upload(*args, **kwargs)


def put_image_bytes(*args: Any, **kwargs: Any):
    try:
        from tfc.utils.storage import put_image_bytes as _fn

        return _fn(*args, **kwargs)
    except ImportError:
        return _put_image_bytes(*args, **kwargs)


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
