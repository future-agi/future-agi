"""
Let traceai-litellm stream wrappers pass chunks that carry no choices.

traceai-litellm releases before 0.1.12 read ``chunk["choices"][0]`` on every
streamed chunk to build the span output. LiteLLM passes some chunks through
with an empty ``choices`` list, for example the prompt-filter chunk Azure
sends before any content, and some providers' usage-only chunks. On those
chunks the wrapper raised ``IndexError: list index out of range`` and the
caller's whole stream failed.

``patch_traceai_litellm_stream_wrappers`` wraps the two iterator wrappers so
such a chunk is handed to the caller unchanged (with any usage it carries), which is what
traceai-litellm 0.1.12 does. Any other exception still propagates. On
releases that already handle empty choices the wrapper never raises, so the
patch does nothing there.
"""

import json
from functools import wraps
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_PATCHED_ATTR = "_fi_empty_choices_patched"
_COMPLETION_ATTRS_PATCHED_ATTR = "_fi_safe_completion_attrs_patched"
_ACOMPLETION_EXIT_PATCHED_ATTR = "_fi_acompletion_exit_patched"


def _has_empty_choices(chunk: Any) -> bool:
    """True when the chunk's dict form has an empty ``choices`` list."""
    try:
        if hasattr(chunk, "to_dict"):
            chunk_dict = chunk.to_dict()
        elif hasattr(chunk, "__dict__"):
            chunk_dict = chunk.__dict__
        else:
            chunk_dict = chunk
    except Exception:  # noqa: BLE001 - a chunk that cannot be read is not the empty-choices case
        return False
    if not isinstance(chunk_dict, dict):
        return False
    choices = chunk_dict.get("choices", [{}])
    return isinstance(choices, (list, tuple)) and len(choices) == 0


class _LastChunkIterator:
    """Iterator proxy that remembers the chunk it most recently produced."""

    def __init__(self, iterator: Any):
        self._iterator = iterator
        self.last = None
        self.fresh = False

    def __iter__(self):
        return self

    def __next__(self):
        chunk = next(self._iterator)
        self.last = chunk
        self.fresh = True
        return chunk

    def __getattr__(self, name: str) -> Any:
        if name == "_iterator":
            raise AttributeError(name)
        return getattr(self._iterator, name)


class _LastChunkAsyncIterator:
    """Async iterator proxy that remembers the chunk it most recently produced."""

    def __init__(self, iterator: Any):
        self._iterator = iterator
        self.last = None
        self.fresh = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        chunk = await self._iterator.__anext__()
        self.last = chunk
        self.fresh = True
        return chunk

    def __getattr__(self, name: str) -> Any:
        if name == "_iterator":
            raise AttributeError(name)
        return getattr(self._iterator, name)


def _patch_sync_wrapper(wrapper_cls: Any) -> None:
    original_next = wrapper_cls.__next__

    def __next__(self):
        tracker = getattr(self, "iterator", None)
        if tracker is None:
            return original_next(self)
        if not isinstance(tracker, _LastChunkIterator):
            tracker = _LastChunkIterator(tracker)
            self.iterator = tracker
        tracker.fresh = False
        try:
            return original_next(self)
        except IndexError:
            if tracker.fresh and _has_empty_choices(tracker.last):
                return tracker.last
            raise

    wrapper_cls.__next__ = __next__
    setattr(wrapper_cls, _PATCHED_ATTR, True)


def _patch_async_wrapper(wrapper_cls: Any) -> None:
    original_anext = wrapper_cls.__anext__

    async def __anext__(self):
        tracker = getattr(self, "async_iterator", None)
        if tracker is None:
            return await original_anext(self)
        if not isinstance(tracker, _LastChunkAsyncIterator):
            tracker = _LastChunkAsyncIterator(tracker)
            self.async_iterator = tracker
        tracker.fresh = False
        try:
            return await original_anext(self)
        except IndexError:
            if tracker.fresh and _has_empty_choices(tracker.last):
                return tracker.last
            raise

    wrapper_cls.__anext__ = __anext__
    setattr(wrapper_cls, _PATCHED_ATTR, True)


def _sanitize_json_value(value: Any) -> Any:
    """Return a JSON-serializable copy of ``value`` using ``str`` as fallback."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(v) for v in value]
    try:
        json.dumps(value)
        return value
    except TypeError:
        return str(value)


def _patch_completion_attributes(traceai_litellm: Any) -> bool:
    """Guard ``_instrument_func_type_completion`` against non-JSON kwargs."""
    original = getattr(traceai_litellm, "_instrument_func_type_completion", None)
    if not callable(original):
        return False
    if getattr(original, _COMPLETION_ATTRS_PATCHED_ATTR, False):
        return True

    @wraps(original)
    def _safe_instrument_completion(span: Any, kwargs: dict[str, Any]) -> None:
        try:
            original(span, kwargs)
        except TypeError:
            try:
                original(span, _sanitize_json_value(kwargs))
            except Exception as exc:  # noqa: BLE001 - telemetry must not break calls
                logger.warning(
                    "traceai_litellm_completion_attrs_failed", error=str(exc)
                )

    setattr(_safe_instrument_completion, _COMPLETION_ATTRS_PATCHED_ATTR, True)
    traceai_litellm._instrument_func_type_completion = _safe_instrument_completion
    return True


def _rebind_active_acompletion(instrumentor_cls: Any) -> None:
    """Rebind ``litellm.acompletion`` if already bound to an unpatched method."""
    try:
        import litellm
    except ImportError:
        return
    current = getattr(litellm, "acompletion", None)
    bound_self = getattr(current, "__self__", None)
    if isinstance(bound_self, instrumentor_cls):
        rebound = bound_self._acompletion_wrapper
        litellm.acompletion = rebound
        set_wrapper_attr = getattr(bound_self, "_set_wrapper_attr", None)
        if callable(set_wrapper_attr):
            set_wrapper_attr(rebound)


def _patch_acompletion_error_exit(traceai_litellm: Any) -> bool:
    """Fix swapped ``span_cm.__exit__`` args in streaming ``_acompletion_wrapper``."""
    instrumentor_cls = getattr(traceai_litellm, "LiteLLMInstrumentor", None)
    if instrumentor_cls is None:
        return False
    original = getattr(instrumentor_cls, "_acompletion_wrapper", None)
    if not callable(original):
        return False
    if getattr(original, _ACOMPLETION_EXIT_PATCHED_ATTR, False):
        _rebind_active_acompletion(instrumentor_cls)
        return True

    @wraps(original)
    async def _safe_acompletion_wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("stream", False):
            return await original(self, *args, **kwargs)
        context_api = getattr(traceai_litellm, "context_api", None)
        suppress_key = getattr(traceai_litellm, "_SUPPRESS_INSTRUMENTATION_KEY", None)
        if (
            context_api is not None
            and suppress_key is not None
            and context_api.get_value(suppress_key)
        ):
            return await self.original_litellm_funcs["acompletion"](*args, **kwargs)

        get_ctx_attrs = getattr(traceai_litellm, "get_attributes_from_context", None)
        attrs = dict(get_ctx_attrs()) if callable(get_ctx_attrs) else {}
        span_cm = self._tracer.start_as_current_span(
            name="acompletion", attributes=attrs
        )
        span = span_cm.__enter__()
        try:
            traceai_litellm._instrument_func_type_completion(span, kwargs)
            original_async_iterator = await self.original_litellm_funcs["acompletion"](
                *args, **kwargs
            )
            return traceai_litellm.AsyncStreamingIteratorWrapper(
                original_async_iterator, span, span_cm
            )
        except BaseException as exc:
            span.set_status(
                traceai_litellm.trace_api.StatusCode.ERROR,
                description=f"{exc.__class__.__name__}: {exc}",
            )
            if isinstance(exc, Exception):
                span.record_exception(exc)
            span_cm.__exit__(type(exc), exc, exc.__traceback__)
            raise

    setattr(_safe_acompletion_wrapper, _ACOMPLETION_EXIT_PATCHED_ATTR, True)
    instrumentor_cls._acompletion_wrapper = _safe_acompletion_wrapper
    _rebind_active_acompletion(instrumentor_cls)
    return True


def patch_traceai_litellm_stream_wrappers() -> bool:
    """
    Patch traceai-litellm's stream wrappers and completion error paths.

    Safe to call more than once. Returns True when all compat patches succeed.
    """
    try:
        import traceai_litellm
    except ImportError:
        return False

    patched = True
    for class_name, patcher in (
        ("StreamingIteratorWrapper", _patch_sync_wrapper),
        ("AsyncStreamingIteratorWrapper", _patch_async_wrapper),
    ):
        wrapper_cls = getattr(traceai_litellm, class_name, None)
        if wrapper_cls is None:
            patched = False
            continue
        if getattr(wrapper_cls, _PATCHED_ATTR, False):
            continue
        try:
            patcher(wrapper_cls)
        except Exception as exc:  # noqa: BLE001 - tracing must never block startup
            patched = False
            logger.warning(
                "traceai_litellm_stream_patch_failed",
                wrapper=class_name,
                error=str(exc),
            )

    for patch_name, patch_fn in (
        ("_instrument_func_type_completion", _patch_completion_attributes),
        ("_acompletion_wrapper", _patch_acompletion_error_exit),
    ):
        try:
            if not patch_fn(traceai_litellm):
                patched = False
        except Exception as exc:  # noqa: BLE001 - tracing must never block startup
            patched = False
            logger.warning(
                "traceai_litellm_compat_patch_failed",
                target=patch_name,
                error=str(exc),
            )
    return patched
